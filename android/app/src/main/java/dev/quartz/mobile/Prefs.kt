package dev.quartz.mobile

import android.content.Context

object Prefs {
    private const val FILE = "quartz_mobile_prefs"
    private const val KEY_URL = "server_url"
    private const val KEY_TOKEN = "bearer_token"
    private const val KEY_NOTIFY = "notifications_enabled"

    fun getServerUrl(ctx: Context): String {
        val raw = ctx.getSharedPreferences(FILE, Context.MODE_PRIVATE)
            .getString(KEY_URL, "")
            ?.trim()
            .orEmpty()
        return raw.trimEnd('/')
    }

    fun getToken(ctx: Context): String =
        ctx.getSharedPreferences(FILE, Context.MODE_PRIVATE)
            .getString(KEY_TOKEN, "")
            ?.trim()
            .orEmpty()

    fun isNotificationsEnabled(ctx: Context): Boolean =
        ctx.getSharedPreferences(FILE, Context.MODE_PRIVATE)
            .getBoolean(KEY_NOTIFY, true)

    fun save(ctx: Context, serverUrl: String, token: String, notificationsEnabled: Boolean) {
        val cleanUrl = serverUrl.trim().trimEnd('/')
        ctx.getSharedPreferences(FILE, Context.MODE_PRIVATE)
            .edit()
            .putString(KEY_URL, cleanUrl)
            .putString(KEY_TOKEN, token.trim())
            .putBoolean(KEY_NOTIFY, notificationsEnabled)
            .apply()
    }
}
