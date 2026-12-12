package dev.quartz.mobile

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.os.Build
import android.os.Handler
import android.os.Looper
import androidx.core.app.NotificationCompat
import okhttp3.Call
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger

enum class MachineStatus { UNKNOWN, ONLINE, OFFLINE }

/**
 * Lightweight authenticated reachability probe against `/api/info`.
 * Using `/api/info` (rather than unauthenticated `/api/health`) ensures probe
 * results agree with `/api/notifications/stream` when a token is invalid, while
 * still succeeding when the server runs with `--no-auth`.
 */
internal fun probeMachineInfo(client: OkHttpClient, machine: MachineProfile): Boolean {
    val req = Request.Builder()
        .url("${machine.url}/api/info")
        .header("Connection", "close")
        .apply {
            if (machine.token.isNotBlank()) header("Authorization", "Bearer ${machine.token}")
        }
        .build()
    return try {
        client.newCall(req).execute().use { resp -> resp.isSuccessful }
    } catch (_: Exception) {
        false
    }
}

/**
 * Single source of truth for per-machine connection status.
 *
 * One SSE stream per machine (`GET /api/notifications/stream`) drives status:
 * the server `"connected"` event marks `ONLINE` at once; stream end/error marks
 * `OFFLINE` at once. While any Activity is in the foreground (`foregroundCount > 0`),
 * a single parallel off-main-thread `/api/info` probe runs every 5 s as a fast
 * liveness check, and all machines are probed immediately on resume or network
 * return. In the background, all polling stops; SSE streams remain open only if
 * turn alerts are enabled. No persistent connection notification is posted.
 */
object MachineStatusMonitor {

    const val CHANNEL_ALERTS = "quartz_alerts"
    private const val VISIBLE_PROBE_INTERVAL_MS = 5_000L
    private const val BACKOFF_START_MS = 2_000L
    private const val BACKOFF_MAX_MS = 15_000L
    private const val SSE_CONNECT_TIMEOUT_S = 10L
    private const val SSE_READ_TIMEOUT_S = 35L // server sends `: ping` every 20s
    private const val PROBE_CONNECT_TIMEOUT_MS = 1_500L
    private const val PROBE_READ_TIMEOUT_MS = 2_000L

    fun interface StatusListener {
        fun onMachineStatusChanged(machineId: String, status: MachineStatus)
    }

    fun interface AlertListener {
        fun onAlert(machine: MachineProfile, title: String, body: String, termId: String?)
    }

    fun interface TerminalStatusListener {
        fun onTerminalStatusChanged(machineId: String, payload: JSONObject)
    }

    private class WorkerEntry(
        val url: String,
        val token: String,
    ) {
        val stopped = AtomicBoolean(false)
        val wakeLock = Object()
        @Volatile var activeCall: Call? = null
        @Volatile var thread: Thread? = null

        fun wakeIfSleeping() {
            synchronized(wakeLock) {
                wakeLock.notifyAll()
            }
        }

        fun sleepBackoff(ms: Long) {
            if (stopped.get()) return
            synchronized(wakeLock) {
                if (!stopped.get()) {
                    wakeLock.wait(ms)
                }
            }
        }

        fun stop() {
            stopped.set(true)
            activeCall?.cancel()
            wakeIfSleeping()
            thread?.interrupt()
        }
    }

    private val mainHandler = Handler(Looper.getMainLooper())
    private val statuses = ConcurrentHashMap<String, MachineStatus>()
    private val listeners = ConcurrentHashMap.newKeySet<StatusListener>()
    private val terminalStatusListeners = ConcurrentHashMap.newKeySet<TerminalStatusListener>()
    private val workers = ConcurrentHashMap<String, WorkerEntry>()
    private val running = AtomicBoolean(false)
    private val foregroundCount = AtomicInteger(0)
    private val probeInFlight = AtomicBoolean(false)
    private val alertIdCounter = AtomicInteger(2000)

    @Volatile private var appContext: Context? = null
    @Volatile private var alertListener: AlertListener? = null
    @Volatile private var networkCallback: ConnectivityManager.NetworkCallback? = null

    private val probeExecutor = Executors.newFixedThreadPool(4) { r ->
        Thread(r, "quartz-probe").apply { isDaemon = true }
    }

    private val sseClient = OkHttpClient.Builder()
        .connectTimeout(SSE_CONNECT_TIMEOUT_S, TimeUnit.SECONDS)
        .readTimeout(SSE_READ_TIMEOUT_S, TimeUnit.SECONDS)
        .retryOnConnectionFailure(true)
        .build()

    private val probeClient = OkHttpClient.Builder()
        .connectTimeout(PROBE_CONNECT_TIMEOUT_MS, TimeUnit.MILLISECONDS)
        .readTimeout(PROBE_READ_TIMEOUT_MS, TimeUnit.MILLISECONDS)
        .retryOnConnectionFailure(false)
        .build()

    private val visibleProbeRunnable = object : Runnable {
        override fun run() {
            if (foregroundCount.get() <= 0) return
            val ctx = appContext ?: return
            probeAllAsync(ctx)
            mainHandler.postDelayed(this, VISIBLE_PROBE_INTERVAL_MS)
        }
    }

    fun statusOf(machineId: String): MachineStatus =
        statuses[machineId] ?: MachineStatus.UNKNOWN

    fun isOnline(machineId: String): Boolean = statusOf(machineId) == MachineStatus.ONLINE

    fun setAlertListener(listener: AlertListener?) {
        alertListener = listener
    }

    fun addStatusListener(listener: StatusListener) {
        listeners.add(listener)
    }

    fun removeStatusListener(listener: StatusListener) {
        listeners.remove(listener)
    }

    fun addTerminalStatusListener(listener: TerminalStatusListener) {
        terminalStatusListeners.add(listener)
    }

    fun removeTerminalStatusListener(listener: TerminalStatusListener) {
        terminalStatusListeners.remove(listener)
    }

    fun isRunning(): Boolean = running.get()

    /**
     * Call from every visible Activity's `onResume()`.
     * Uses a reference count so navigating between MainActivity and
     * CentralSettingsActivity keeps monitoring active without tearing down streams.
     */
    fun onForeground(ctx: Context) {
        val appCtx = ctx.applicationContext
        appContext = appCtx
        val count = foregroundCount.incrementAndGet()
        ensureAlertChannel(appCtx)
        registerNetworkCallback(appCtx)
        reconcileStreams(appCtx)
        probeAllAsync(appCtx)
        if (count == 1) {
            mainHandler.removeCallbacks(visibleProbeRunnable)
            mainHandler.postDelayed(visibleProbeRunnable, VISIBLE_PROBE_INTERVAL_MS)
        }
    }

    /**
     * Call from every visible Activity's `onPause()`.
     * When the last Activity leaves foreground (`count == 0`), all polling stops
     * immediately; SSE streams also stop if alerts are disabled.
     */
    fun onBackground(ctx: Context) {
        val count = foregroundCount.updateAndGet { if (it > 0) it - 1 else 0 }
        if (count == 0) {
            mainHandler.removeCallbacks(visibleProbeRunnable)
            if (!Prefs.isNotificationsEnabled(ctx)) {
                stopStreams()
                unregisterNetworkCallback(ctx.applicationContext)
            }
        }
    }

    fun stop(ctx: Context) {
        foregroundCount.set(0)
        mainHandler.removeCallbacks(visibleProbeRunnable)
        stopStreams()
        unregisterNetworkCallback(ctx.applicationContext)
    }

    /** Rebuild streams after machine list changes (add/edit/delete, notify toggle). */
    fun refresh(ctx: Context) {
        val appCtx = ctx.applicationContext
        appContext = appCtx
        ensureAlertChannel(appCtx)
        if (foregroundCount.get() > 0 || Prefs.isNotificationsEnabled(appCtx)) {
            registerNetworkCallback(appCtx)
            reconcileStreams(appCtx)
            probeAllAsync(appCtx)
        } else {
            stopStreams()
            unregisterNetworkCallback(appCtx)
        }
    }

    @Synchronized
    private fun reconcileStreams(ctx: Context) {
        val machines = Prefs.getMachines(ctx)
        val byId = machines.associateBy { it.id }

        // Stop workers for deleted machines or machines whose URL/token changed.
        for ((id, entry) in workers.entries.toList()) {
            val current = byId[id]
            if (current == null) {
                workers.remove(id)?.stop()
                statuses.remove(id)
            } else if (entry.url != current.url || entry.token != current.token) {
                workers.remove(id)?.stop()
                setStatus(id, MachineStatus.UNKNOWN)
            }
        }

        running.set(true)

        for (machine in machines) {
            statuses.putIfAbsent(machine.id, MachineStatus.UNKNOWN)
            if (workers.containsKey(machine.id)) continue
            val entry = WorkerEntry(url = machine.url, token = machine.token)
            val thread = Thread({ streamLoopFor(machine, entry) }, "quartz-sse-${machine.name}").apply {
                isDaemon = true
            }
            entry.thread = thread
            workers[machine.id] = entry
            thread.start()
        }
    }

    @Synchronized
    private fun stopStreams() {
        running.set(false)
        for ((_, entry) in workers) {
            entry.stop()
        }
        workers.clear()
    }

    private fun setStatus(machineId: String, status: MachineStatus) {
        val prev = statuses.put(machineId, status)
        if (prev == status) return
        mainHandler.post {
            for (l in listeners) {
                runCatching { l.onMachineStatusChanged(machineId, status) }
            }
        }
    }

    private fun streamLoopFor(machine: MachineProfile, entry: WorkerEntry) {
        var backoffMs = BACKOFF_START_MS
        while (running.get() && !entry.stopped.get() && !Thread.currentThread().isInterrupted) {
            val reqBuilder = Request.Builder()
                .url("${machine.url}/api/notifications/stream")
                .header("Accept", "text/event-stream")
            if (machine.token.isNotBlank()) {
                reqBuilder.header("Authorization", "Bearer ${machine.token}")
            }
            val call = sseClient.newCall(reqBuilder.build())
            entry.activeCall = call
            try {
                call.execute().use { resp ->
                    if (!resp.isSuccessful) {
                        if (!entry.stopped.get()) setStatus(machine.id, MachineStatus.OFFLINE)
                    } else {
                        backoffMs = BACKOFF_START_MS
                        val body = resp.body ?: return@use
                        BufferedReader(InputStreamReader(body.byteStream())).use { reader ->
                            var evName = ""
                            val dataBuf = StringBuilder()
                            while (running.get() && !entry.stopped.get() && !Thread.currentThread().isInterrupted) {
                                val line = reader.readLine() ?: break
                                when {
                                    line.startsWith("event:") -> evName = line.substring(6).trim()
                                    line.startsWith("data:") -> {
                                        if (dataBuf.isNotEmpty()) dataBuf.append('\n')
                                        dataBuf.append(line.substring(5).trim())
                                    }
                                    line.isEmpty() -> {
                                        when (evName) {
                                            "connected" -> setStatus(machine.id, MachineStatus.ONLINE)
                                            "turn_done", "turn_error" -> handleAlertEvent(machine, dataBuf.toString())
                                            "terminal_status" -> handleTerminalStatusEvent(machine.id, dataBuf.toString())
                                        }
                                        evName = ""
                                        dataBuf.setLength(0)
                                    }
                                }
                            }
                        }
                    }
                }
            } catch (_: InterruptedException) {
                break
            } catch (_: Exception) {
                if (!entry.stopped.get()) setStatus(machine.id, MachineStatus.OFFLINE)
            } finally {
                if (entry.activeCall === call) entry.activeCall = null
            }

            if (!running.get() || entry.stopped.get() || Thread.currentThread().isInterrupted) break
            setStatus(machine.id, MachineStatus.OFFLINE)
            try {
                entry.sleepBackoff(backoffMs)
            } catch (_: InterruptedException) {
                break
            }
            backoffMs = (backoffMs * 2).coerceAtMost(BACKOFF_MAX_MS)
        }
    }

    private fun handleTerminalStatusEvent(machineId: String, rawJson: String) {
        try {
            val obj = JSONObject(rawJson)
            mainHandler.post {
                for (l in terminalStatusListeners) {
                    runCatching { l.onTerminalStatusChanged(machineId, obj) }
                }
            }
        } catch (_: Exception) {
        }
    }

    private fun handleAlertEvent(machine: MachineProfile, rawJson: String) {
        try {
            val obj = JSONObject(rawJson)
            val title = obj.optString("title", "Quartz")
            val body = obj.optString("body", "Task update")
            val termId = obj.optString("term_id", "").ifBlank { null }
            val listener = alertListener
            if (listener != null) {
                listener.onAlert(machine, title, body, termId)
            } else {
                val ctx = appContext ?: return
                postAlertNotification(ctx, machine, title, body, termId)
            }
        } catch (_: Exception) {
        }
    }

    private fun ensureAlertChannel(ctx: Context) {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
        val nm = ctx.getSystemService(NotificationManager::class.java) ?: return
        nm.createNotificationChannel(
            NotificationChannel(CHANNEL_ALERTS, "Quartz Alerts", NotificationManager.IMPORTANCE_HIGH).apply {
                description = "Alerts when Quartz finishes a turn or hits an error"
                enableVibration(true)
            },
        )
    }

    private fun postAlertNotification(ctx: Context, machine: MachineProfile, title: String, body: String, termId: String?) {
        ensureAlertChannel(ctx)
        val openIntent = Intent(ctx, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            putExtra("machine_id", machine.id)
            if (!termId.isNullOrBlank()) putExtra("term_id", termId)
        }
        val pi = PendingIntent.getActivity(
            ctx,
            alertIdCounter.incrementAndGet(),
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val total = Prefs.getMachines(ctx).size
        val displayTitle = if (total > 1) "[${machine.name}] $title" else title
        val notif = NotificationCompat.Builder(ctx, CHANNEL_ALERTS)
            .setSmallIcon(R.drawable.ic_notify)
            .setContentTitle(displayTitle)
            .setContentText(body)
            .setStyle(NotificationCompat.BigTextStyle().bigText(body))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setAutoCancel(true)
            .setContentIntent(pi)
            .build()
        val nm = ctx.getSystemService(NotificationManager::class.java) ?: return
        nm.notify(alertIdCounter.incrementAndGet(), notif)
    }

    /** Probe all configured machines in parallel off the main thread. */
    fun probeAllAsync(ctx: Context) {
        val machines = Prefs.getMachines(ctx)
        if (machines.isEmpty()) return
        if (!probeInFlight.compareAndSet(false, true)) return
        val remaining = AtomicInteger(machines.size)
        for (machine in machines) {
            probeExecutor.execute {
                try {
                    if (foregroundCount.get() > 0 || running.get()) {
                        val online = probeMachineInfo(probeClient, machine)
                        if (statuses.containsKey(machine.id)) {
                            setStatus(machine.id, if (online) MachineStatus.ONLINE else MachineStatus.OFFLINE)
                        }
                    }
                } finally {
                    if (remaining.decrementAndGet() == 0) {
                        probeInFlight.set(false)
                    }
                }
            }
        }
    }

    private fun hasActiveNetwork(ctx: Context): Boolean {
        val cm = ctx.getSystemService(ConnectivityManager::class.java) ?: return false
        val network = cm.activeNetwork ?: return false
        val caps = cm.getNetworkCapabilities(network) ?: return false
        return caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
    }

    private fun registerNetworkCallback(ctx: Context) {
        if (networkCallback != null) return
        val cm = ctx.getSystemService(ConnectivityManager::class.java) ?: return
        val callback = object : ConnectivityManager.NetworkCallback() {
            override fun onLost(network: Network) {
                val appCtx = appContext ?: ctx
                if (!hasActiveNetwork(appCtx)) {
                    for (id in statuses.keys.toList()) setStatus(id, MachineStatus.OFFLINE)
                } else {
                    probeAllAsync(appCtx)
                }
            }

            override fun onAvailable(network: Network) {
                val appCtx = appContext ?: ctx
                if (foregroundCount.get() > 0 || Prefs.isNotificationsEnabled(appCtx)) {
                    if (!running.get()) {
                        reconcileStreams(appCtx)
                    } else {
                        for (entry in workers.values) entry.wakeIfSleeping()
                    }
                    probeAllAsync(appCtx)
                }
            }
        }
        val request = NetworkRequest.Builder()
            .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
            .build()
        try {
            cm.registerNetworkCallback(request, callback)
            networkCallback = callback
        } catch (_: Exception) {
        }
    }

    private fun unregisterNetworkCallback(ctx: Context) {
        val callback = networkCallback ?: return
        networkCallback = null
        val cm = ctx.getSystemService(ConnectivityManager::class.java) ?: return
        try {
            cm.unregisterNetworkCallback(callback)
        } catch (_: Exception) {
        }
    }
}
