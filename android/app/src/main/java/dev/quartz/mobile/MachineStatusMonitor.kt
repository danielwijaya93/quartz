package dev.quartz.mobile

import android.Manifest
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.os.Build
import android.os.Handler
import android.os.Looper
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import okhttp3.Call
import okhttp3.Request
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger

enum class MachineStatus { UNKNOWN, RECONNECTING, ONLINE, OFFLINE }

internal data class SseFailureDecision(
    val markOffline: Boolean,
    val immediateRetry: Boolean,
)

/**
 * Pure hysteresis policy for SSE stream drops.
 * - Auth failures (401/403) mark OFFLINE immediately without a fast retry.
 * - A single transient drop while ONLINE or RECONNECTING triggers one immediate
 *   reconnect before marking OFFLINE, avoiding flicker from Tailscale rekeys,
 *   brief radio blips, or stale pre-lock sockets failing on unlock.
 * - Any second consecutive failure (or initial failure from UNKNOWN) marks OFFLINE.
 */
internal fun decideSseFailure(
    currentStatus: MachineStatus,
    consecutiveFailures: Int,
    httpStatusCode: Int? = null,
): SseFailureDecision {
    if (httpStatusCode == 401 || httpStatusCode == 403) {
        return SseFailureDecision(markOffline = true, immediateRetry = false)
    }
    if ((currentStatus == MachineStatus.ONLINE || currentStatus == MachineStatus.RECONNECTING) && consecutiveFailures <= 1) {
        return SseFailureDecision(markOffline = false, immediateRetry = true)
    }
    return SseFailureDecision(markOffline = true, immediateRetry = false)
}

/**
 * Single source of truth for per-machine connection status.
 *
 * One authenticated SSE stream per machine (`GET /api/notifications/stream`)
 * drives status: the server `"connected"` event marks `ONLINE` at once; a single
 * transient drop while `ONLINE` performs one immediate reconnect before marking
 * `OFFLINE`, eliminating UI flicker from Tailscale rekeys or brief radio blips.
 * In the background, SSE streams remain open only if turn alerts are enabled.
 * No persistent connection notification is posted.
 */
object MachineStatusMonitor {

    const val CHANNEL_ALERTS = "quartz_alerts"
    private const val BACKOFF_START_MS = 2_000L
    private const val BACKOFF_MAX_MS = 15_000L
    private const val NETWORK_LOST_DEBOUNCE_MS = 1_500L

    fun interface StatusListener {
        fun onMachineStatusChanged(machineId: String, status: MachineStatus)
    }

    fun interface TerminalStatusListener {
        fun onTerminalStatusChanged(machineId: String, payload: JSONObject)
    }

    private class WorkerEntry(
        val url: String,
        val token: String,
    ) {
        val stopped = AtomicBoolean(false)
        val resetFailuresOnWake = AtomicBoolean(false)
        val wakeLock = Object()
        @Volatile var activeCall: Call? = null
        @Volatile var thread: Thread? = null

        fun wakeIfSleeping(resetFailures: Boolean = false) {
            if (resetFailures) resetFailuresOnWake.set(true)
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
    private val alertIdCounter = AtomicInteger(2000)

    @Volatile private var appContext: Context? = null
    @Volatile private var networkCallback: ConnectivityManager.NetworkCallback? = null

    private val networkLostRunnable = Runnable {
        val appCtx = appContext ?: return@Runnable
        if (!hasActiveNetwork(appCtx)) {
            for (id in statuses.keys.toList()) setStatus(id, MachineStatus.OFFLINE)
        }
    }

    fun statusOf(machineId: String): MachineStatus =
        statuses[machineId] ?: MachineStatus.UNKNOWN

    fun isOnline(machineId: String): Boolean = statusOf(machineId) == MachineStatus.ONLINE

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

    private fun shouldRunInBackground(ctx: Context): Boolean =
        Prefs.isNotificationsEnabled(ctx) || Prefs.isKeepConnectedEnabled(ctx)

    /**
     * Call from every visible Activity's `onResume()`.
     * Uses a reference count so navigating between MainActivity,
     * CentralSettingsActivity, and SettingsActivity keeps monitoring active
     * without tearing down streams.
     */
    fun onForeground(ctx: Context) {
        val appCtx = ctx.applicationContext
        appContext = appCtx
        val wasBackground = foregroundCount.getAndIncrement() == 0
        ensureAlertChannel(appCtx)
        registerNetworkCallback(appCtx)
        reconcileStreams(appCtx)
        if (wasBackground && hasActiveNetwork(appCtx)) {
            markOfflineMachinesReconnecting(appCtx)
        }
        wakeSleepingWorkers(resetFailures = wasBackground)
        QuartzConnectionService.sync(appCtx)
    }

    /**
     * Call from every visible Activity's `onPause()`.
     * When the last Activity leaves foreground (`count == 0`), SSE streams stop
     * unless notifications or Keep connected are enabled.
     */
    fun onBackground(ctx: Context) {
        val count = foregroundCount.updateAndGet { if (it > 0) it - 1 else 0 }
        if (count == 0) {
            if (!shouldRunInBackground(ctx)) {
                stopStreams()
                unregisterNetworkCallback(ctx.applicationContext)
            }
        }
    }

    /** Called by QuartzConnectionService to keep SSE streams running in the background. */
    fun ensureBackgroundStreams(ctx: Context) {
        val appCtx = ctx.applicationContext
        appContext = appCtx
        ensureAlertChannel(appCtx)
        registerNetworkCallback(appCtx)
        reconcileStreams(appCtx)
        wakeSleepingWorkers(resetFailures = false)
    }

    fun stop(ctx: Context) {
        foregroundCount.set(0)
        mainHandler.removeCallbacks(networkLostRunnable)
        stopStreams()
        unregisterNetworkCallback(ctx.applicationContext)
    }

    /** Rebuild streams after machine list changes (add/edit/delete, notify/keep-connected toggle). */
    fun refresh(ctx: Context) {
        val appCtx = ctx.applicationContext
        appContext = appCtx
        ensureAlertChannel(appCtx)
        if (foregroundCount.get() > 0 || shouldRunInBackground(appCtx)) {
            registerNetworkCallback(appCtx)
            reconcileStreams(appCtx)
            wakeSleepingWorkers(resetFailures = false)
        } else {
            stopStreams()
            unregisterNetworkCallback(appCtx)
        }
        QuartzConnectionService.sync(appCtx)
    }

    private fun markOfflineMachinesReconnecting(ctx: Context) {
        for (machine in Prefs.getMachines(ctx)) {
            if (statusOf(machine.id) == MachineStatus.OFFLINE) {
                setStatus(machine.id, MachineStatus.RECONNECTING)
            }
        }
    }

    private fun wakeSleepingWorkers(resetFailures: Boolean = false) {
        for (entry in workers.values) entry.wakeIfSleeping(resetFailures)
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
        var consecutiveFailures = 0
        while (running.get() && !entry.stopped.get() && !Thread.currentThread().isInterrupted) {
            if (entry.resetFailuresOnWake.getAndSet(false)) {
                backoffMs = BACKOFF_START_MS
                consecutiveFailures = 0
            }
            val reqBuilder = Request.Builder()
                .url("${machine.url}/api/notifications/stream")
                .header("Accept", "text/event-stream")
            if (machine.token.isNotBlank()) {
                reqBuilder.header("Authorization", "Bearer ${machine.token}")
            }
            val call = QuartzHttp.sseClient.newCall(reqBuilder.build())
            entry.activeCall = call
            var httpStatusCode: Int? = null
            try {
                call.execute().use { resp ->
                    if (!resp.isSuccessful) {
                        httpStatusCode = resp.code
                    } else {
                        backoffMs = BACKOFF_START_MS
                        val body = resp.body ?: return@use
                        BufferedReader(InputStreamReader(body.byteStream(), Charsets.UTF_8)).use { reader ->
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
                                            "connected" -> {
                                                consecutiveFailures = 0
                                                backoffMs = BACKOFF_START_MS
                                                setStatus(machine.id, MachineStatus.ONLINE)
                                            }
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
                // Handled below via decideSseFailure() hysteresis.
            } finally {
                if (entry.activeCall === call) entry.activeCall = null
            }

            if (!running.get() || entry.stopped.get() || Thread.currentThread().isInterrupted) break
            if (entry.resetFailuresOnWake.getAndSet(false)) {
                backoffMs = BACKOFF_START_MS
                consecutiveFailures = 0
            }
            consecutiveFailures += 1
            val decision = decideSseFailure(
                currentStatus = statusOf(machine.id),
                consecutiveFailures = consecutiveFailures,
                httpStatusCode = httpStatusCode,
            )
            if (decision.markOffline) {
                setStatus(machine.id, MachineStatus.OFFLINE)
            }
            if (decision.immediateRetry) {
                continue
            }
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
        val ctx = appContext ?: return
        if (!Prefs.isNotificationsEnabled(ctx)) return
        try {
            val obj = JSONObject(rawJson)
            val title = obj.optString("title", "Quartz")
            val body = obj.optString("body", "Task update")
            val termId = obj.optString("term_id", "").ifBlank { null }
            postAlertNotification(ctx, machine, title, body, termId)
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
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val granted = ContextCompat.checkSelfPermission(
                ctx,
                Manifest.permission.POST_NOTIFICATIONS,
            ) == PackageManager.PERMISSION_GRANTED
            if (!granted) return
        }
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
                    mainHandler.removeCallbacks(networkLostRunnable)
                    mainHandler.postDelayed(networkLostRunnable, NETWORK_LOST_DEBOUNCE_MS)
                }
            }

            override fun onAvailable(network: Network) {
                mainHandler.removeCallbacks(networkLostRunnable)
                val appCtx = appContext ?: ctx
                val inForeground = foregroundCount.get() > 0
                if (inForeground || shouldRunInBackground(appCtx)) {
                    if (inForeground) markOfflineMachinesReconnecting(appCtx)
                    if (!running.get()) {
                        reconcileStreams(appCtx)
                    } else {
                        wakeSleepingWorkers(resetFailures = inForeground)
                    }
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
        mainHandler.removeCallbacks(networkLostRunnable)
        val callback = networkCallback ?: return
        networkCallback = null
        val cm = ctx.getSystemService(ConnectivityManager::class.java) ?: return
        try {
            cm.unregisterNetworkCallback(callback)
        } catch (_: Exception) {
        }
    }
}
