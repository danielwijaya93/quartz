package dev.quartz.mobile

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationCompat
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger

class NotificationService : Service() {

    companion object {
        const val CHANNEL_STATUS = "quartz_connection"
        const val CHANNEL_ALERTS = "quartz_alerts"
        private const val FOREGROUND_ID = 1001
        private val alertIdCounter = AtomicInteger(2000)

        fun start(ctx: Context) {
            if (!Prefs.isNotificationsEnabled(ctx) || Prefs.getServerUrl(ctx).isBlank()) {
                stop(ctx)
                return
            }
            val intent = Intent(ctx, NotificationService::class.java)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                ctx.startForegroundService(intent)
            } else {
                ctx.startService(intent)
            }
        }

        fun stop(ctx: Context) {
            ctx.stopService(Intent(ctx, NotificationService::class.java))
        }
    }

    private val running = AtomicBoolean(false)
    private var worker: Thread? = null
    private val client = OkHttpClient.Builder()
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.SECONDS)
        .retryOnConnectionFailure(true)
        .build()

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        ensureChannels()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val statusNotif = buildStatusNotification("Connecting to Quartz…")
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(FOREGROUND_ID, statusNotif, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
        } else {
            startForeground(FOREGROUND_ID, statusNotif)
        }
        startStreamLoop()
        return START_STICKY
    }

    override fun onDestroy() {
        running.set(false)
        worker?.interrupt()
        client.dispatcher.cancelAll()
        super.onDestroy()
    }

    private fun ensureChannels() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
        val nm = getSystemService(NotificationManager::class.java) ?: return
        nm.createNotificationChannel(
            NotificationChannel(CHANNEL_STATUS, "Quartz Connection", NotificationManager.IMPORTANCE_MIN).apply {
                description = "Keeps Quartz notifications connected over Tailscale"
                setShowBadge(false)
            }
        )
        nm.createNotificationChannel(
            NotificationChannel(CHANNEL_ALERTS, "Quartz Alerts", NotificationManager.IMPORTANCE_HIGH).apply {
                description = "Alerts when Quartz finishes a turn or hits an error"
                enableVibration(true)
            }
        )
    }

    private fun buildStatusNotification(text: String): Notification {
        val openIntent = PendingIntent.getActivity(
            this,
            0,
            Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        return NotificationCompat.Builder(this, CHANNEL_STATUS)
            .setSmallIcon(R.drawable.ic_notify)
            .setContentTitle("Quartz")
            .setContentText(text)
            .setOngoing(true)
            .setSilent(true)
            .setContentIntent(openIntent)
            .build()
    }

    private fun updateStatus(text: String) {
        val nm = getSystemService(NotificationManager::class.java) ?: return
        nm.notify(FOREGROUND_ID, buildStatusNotification(text))
    }

    private fun postAlert(title: String, body: String, termId: String?) {
        val openIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            if (!termId.isNullOrBlank()) putExtra("term_id", termId)
        }
        val pi = PendingIntent.getActivity(
            this,
            alertIdCounter.incrementAndGet(),
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val notif = NotificationCompat.Builder(this, CHANNEL_ALERTS)
            .setSmallIcon(R.drawable.ic_notify)
            .setContentTitle(title)
            .setContentText(body)
            .setStyle(NotificationCompat.BigTextStyle().bigText(body))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setAutoCancel(true)
            .setContentIntent(pi)
            .build()
        val nm = getSystemService(NotificationManager::class.java) ?: return
        nm.notify(alertIdCounter.incrementAndGet(), notif)
    }

    private fun startStreamLoop() {
        if (!running.compareAndSet(false, true)) return
        worker = Thread {
            var backoffMs = 2000L
            while (running.get()) {
                val baseUrl = Prefs.getServerUrl(this)
                val token = Prefs.getToken(this)
                if (baseUrl.isBlank()) {
                    try { Thread.sleep(3000L) } catch (_: InterruptedException) { break }
                    continue
                }
                val reqBuilder = Request.Builder()
                    .url("$baseUrl/api/notifications/stream")
                    .header("Accept", "text/event-stream")
                if (token.isNotBlank()) {
                    reqBuilder.header("Authorization", "Bearer $token")
                }
                try {
                    client.newCall(reqBuilder.build()).execute().use { resp ->
                        if (!resp.isSuccessful) {
                            updateStatus("Auth/HTTP ${resp.code} — retrying…")
                        } else {
                            backoffMs = 2000L
                            updateStatus("Connected to $baseUrl")
                            val body = resp.body ?: return@use
                            BufferedReader(InputStreamReader(body.byteStream())).use { reader ->
                                var evName = ""
                                val dataBuf = StringBuilder()
                                while (running.get()) {
                                    val line = reader.readLine() ?: break
                                    when {
                                        line.startsWith("event:") -> evName = line.substring(6).trim()
                                        line.startsWith("data:") -> {
                                            if (dataBuf.isNotEmpty()) dataBuf.append('\n')
                                            dataBuf.append(line.substring(5).trim())
                                        }
                                        line.isEmpty() -> {
                                            if (evName == "turn_done" || evName == "turn_error") {
                                                handleEvent(dataBuf.toString())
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
                    updateStatus("Reconnecting…")
                }
                if (!running.get()) break
                try {
                    Thread.sleep(backoffMs)
                } catch (_: InterruptedException) {
                    break
                }
                backoffMs = (backoffMs * 2).coerceAtMost(15000L)
            }
        }.apply {
            name = "quartz-sse-notifications"
            isDaemon = true
            start()
        }
    }

    private fun handleEvent(rawJson: String) {
        try {
            val obj = JSONObject(rawJson)
            val title = obj.optString("title", "Quartz")
            val body = obj.optString("body", "Task update")
            val termId = obj.optString("term_id", "").ifBlank { null }
            postAlert(title, body, termId)
        } catch (_: Exception) {
        }
    }
}
