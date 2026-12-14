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
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat
import java.util.concurrent.atomic.AtomicBoolean

internal fun formatConnectionSummary(
    machines: List<MachineProfile>,
    statusOf: (String) -> MachineStatus,
): String {
    if (machines.isEmpty()) return "No machines configured"
    val online = machines.count { statusOf(it.id) == MachineStatus.ONLINE }
    val reconnecting = machines.count {
        val s = statusOf(it.id)
        s == MachineStatus.RECONNECTING || s == MachineStatus.UNKNOWN
    }
    if (machines.size == 1) {
        val m = machines[0]
        return when (statusOf(m.id)) {
            MachineStatus.ONLINE -> "Connected · ${m.name}"
            MachineStatus.RECONNECTING, MachineStatus.UNKNOWN -> "Reconnecting · ${m.name}"
            MachineStatus.OFFLINE -> "Offline · ${m.name}"
        }
    }
    return when {
        online == machines.size -> "$online/${machines.size} connected"
        reconnecting > 0 -> "$online/${machines.size} connected · reconnecting"
        else -> "$online/${machines.size} connected"
    }
}

/**
 * Opt-in foreground service ("Keep connected") that prevents Android from
 * freezing the process and dropping SSE machine connections while locked.
 */
class QuartzConnectionService : Service() {

    companion object {
        const val CHANNEL_CONNECTION = "quartz_connection"
        private const val NOTIFICATION_ID = 1001
        private const val ACTION_STOP = "dev.quartz.mobile.ACTION_STOP_KEEP_CONNECTED"

        private val running = AtomicBoolean(false)

        fun isRunning(): Boolean = running.get()

        fun shouldRun(ctx: Context): Boolean =
            Prefs.isKeepConnectedEnabled(ctx) && Prefs.getMachines(ctx).isNotEmpty()

        /** Start or stop the service to match the current preference and machine list. */
        fun sync(ctx: Context) {
            val appCtx = ctx.applicationContext
            if (shouldRun(appCtx)) {
                if (!running.get()) {
                    runCatching {
                        ContextCompat.startForegroundService(
                            appCtx,
                            Intent(appCtx, QuartzConnectionService::class.java),
                        )
                    }
                } else {
                    // Refresh notification text in case machines changed.
                    runCatching {
                        val nm = appCtx.getSystemService(NotificationManager::class.java) ?: return
                        nm.notify(NOTIFICATION_ID, buildNotification(appCtx))
                    }
                }
            } else if (running.get()) {
                runCatching {
                    appCtx.stopService(Intent(appCtx, QuartzConnectionService::class.java))
                }
            }
        }

        private fun ensureChannel(ctx: Context) {
            if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
            val nm = ctx.getSystemService(NotificationManager::class.java) ?: return
            nm.createNotificationChannel(
                NotificationChannel(
                    CHANNEL_CONNECTION,
                    "Background Connection",
                    NotificationManager.IMPORTANCE_LOW,
                ).apply {
                    description = "Keeps Quartz connected to your machines while the screen is locked"
                    setShowBadge(false)
                },
            )
        }

        private fun buildNotification(ctx: Context): Notification {
            ensureChannel(ctx)
            val openIntent = Intent(ctx, MainActivity::class.java).apply {
                flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            }
            val openPi = PendingIntent.getActivity(
                ctx,
                1001,
                openIntent,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
            val stopIntent = Intent(ctx, QuartzConnectionService::class.java).apply {
                action = ACTION_STOP
            }
            val stopPi = PendingIntent.getService(
                ctx,
                1002,
                stopIntent,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
            val summary = formatConnectionSummary(
                machines = Prefs.getMachines(ctx),
                statusOf = { MachineStatusMonitor.statusOf(it) },
            )
            return NotificationCompat.Builder(ctx, CHANNEL_CONNECTION)
                .setSmallIcon(R.drawable.ic_notify)
                .setContentTitle("Quartz")
                .setContentText(summary)
                .setOngoing(true)
                .setSilent(true)
                .setOnlyAlertOnce(true)
                .setCategory(NotificationCompat.CATEGORY_SERVICE)
                .setPriority(NotificationCompat.PRIORITY_LOW)
                .setContentIntent(openPi)
                .addAction(0, "Turn off", stopPi)
                .build()
        }
    }

    private val statusListener = MachineStatusMonitor.StatusListener { _, _ ->
        if (!running.get()) return@StatusListener
        runCatching {
            val nm = getSystemService(NotificationManager::class.java) ?: return@StatusListener
            nm.notify(NOTIFICATION_ID, buildNotification(this))
        }
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        MachineStatusMonitor.addStatusListener(statusListener)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP) {
            Prefs.setKeepConnectedEnabled(this, false)
            running.set(false)
            MachineStatusMonitor.refresh(this)
            stopSelf()
            return START_NOT_STICKY
        }
        if (!shouldRun(this)) {
            running.set(false)
            stopSelf()
            return START_NOT_STICKY
        }

        val notif = buildNotification(this)
        val fgType = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            ServiceInfo.FOREGROUND_SERVICE_TYPE_REMOTE_MESSAGING
        } else {
            0
        }
        ServiceCompat.startForeground(this, NOTIFICATION_ID, notif, fgType)
        running.set(true)
        MachineStatusMonitor.ensureBackgroundStreams(this)
        return START_STICKY
    }

    override fun onDestroy() {
        running.set(false)
        MachineStatusMonitor.removeStatusListener(statusListener)
        ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
        super.onDestroy()
    }
}
