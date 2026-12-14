package dev.quartz.mobile

import android.content.Context
import android.net.Uri
import org.json.JSONArray
import org.json.JSONObject
import java.util.UUID

data class MachineProfile(
    val id: String,
    val name: String,
    val url: String,
    val token: String,
)

object Prefs {
    private const val FILE = "quartz_mobile_prefs"
    private const val KEY_URL = "server_url"
    private const val KEY_TOKEN = "bearer_token"
    private const val KEY_NOTIFY = "notifications_enabled"
    private const val KEY_KEEP_CONNECTED = "keep_connected_enabled"
    private const val KEY_MACHINES = "machines_json"
    private const val KEY_ACTIVE_ID = "active_machine_id"
    private const val KEY_THEME = "theme_choice"
    private const val KEY_ACCENT = "accent_choice"
    private const val KEY_FONT_SIZE = "term_font_size"
    private const val KEY_LAST_KNOWN = "last_known_terminals_json"
    private const val KEY_PENDING_CLOSE = "pending_close_json"
    private const val KEY_PENDING_DISMISS = "pending_dismiss_json"

    @Volatile private var cachedMachines: List<MachineProfile>? = null

    private fun prefs(ctx: Context) = ctx.getSharedPreferences(FILE, Context.MODE_PRIVATE)

    fun normalizeUrl(raw: String): String = raw.trim().trimEnd('/')

    fun defaultNameForUrl(url: String): String {
        val host = Uri.parse(url).host.orEmpty()
        return when {
            host == "127.0.0.1" || host == "localhost" -> "termux"
            host.isNotBlank() -> host
            else -> "machine"
        }
    }

    private fun migrateLegacyIfNeeded(ctx: Context) {
        val p = prefs(ctx)
        if (p.contains(KEY_MACHINES)) return
        val legacyUrl = normalizeUrl(p.getString(KEY_URL, "").orEmpty())
        if (legacyUrl.isBlank()) return
        val legacyToken = p.getString(KEY_TOKEN, "").orEmpty().trim()
        val id = UUID.randomUUID().toString()
        val profile = MachineProfile(
            id = id,
            name = defaultNameForUrl(legacyUrl),
            url = legacyUrl,
            token = legacyToken,
        )
        saveMachinesInternal(ctx, listOf(profile), id)
    }

    fun getMachines(ctx: Context): List<MachineProfile> {
        cachedMachines?.let { return it }
        migrateLegacyIfNeeded(ctx)
        val raw = prefs(ctx).getString(KEY_MACHINES, "").orEmpty()
        val parsed = if (raw.isBlank()) {
            emptyList()
        } else {
            try {
                val arr = JSONArray(raw)
                buildList(arr.length()) {
                    for (i in 0 until arr.length()) {
                        val obj = arr.optJSONObject(i) ?: continue
                        val id = obj.optString("id").trim()
                        val url = normalizeUrl(obj.optString("url"))
                        if (id.isBlank() || url.isBlank()) continue
                        val name = obj.optString("name").trim().ifBlank { defaultNameForUrl(url) }
                        val token = obj.optString("token").trim()
                        add(MachineProfile(id = id, name = name, url = url, token = token))
                    }
                }
            } catch (_: Exception) {
                emptyList()
            }
        }
        cachedMachines = parsed
        return parsed
    }

    fun getActiveMachine(ctx: Context): MachineProfile? {
        val list = getMachines(ctx)
        if (list.isEmpty()) return null
        val activeId = prefs(ctx).getString(KEY_ACTIVE_ID, "").orEmpty()
        return list.firstOrNull { it.id == activeId } ?: list.first()
    }

    fun getMachineById(ctx: Context, id: String?): MachineProfile? {
        if (id.isNullOrBlank()) return null
        return getMachines(ctx).firstOrNull { it.id == id }
    }

    fun setActiveMachine(ctx: Context, id: String) {
        prefs(ctx).edit().putString(KEY_ACTIVE_ID, id).apply()
    }

    fun upsertMachine(
        ctx: Context,
        id: String? = null,
        name: String,
        url: String,
        token: String,
        makeActive: Boolean = true,
    ): MachineProfile {
        val cleanUrl = normalizeUrl(url)
        val cleanName = name.trim().ifBlank { defaultNameForUrl(cleanUrl) }
        val cleanToken = token.trim()
        val current = getMachines(ctx).toMutableList()

        val existingIdx = when {
            !id.isNullOrBlank() -> current.indexOfFirst { it.id == id }
            else -> current.indexOfFirst { it.url.equals(cleanUrl, ignoreCase = true) }
        }

        val saved = if (existingIdx >= 0) {
            val old = current[existingIdx]
            val updated = MachineProfile(
                id = old.id,
                name = cleanName,
                url = cleanUrl,
                token = cleanToken,
            )
            current[existingIdx] = updated
            updated
        } else {
            val created = MachineProfile(
                id = id?.takeIf { it.isNotBlank() } ?: UUID.randomUUID().toString(),
                name = cleanName,
                url = cleanUrl,
                token = cleanToken,
            )
            current.add(created)
            created
        }

        val nextActive = if (makeActive) saved.id else (getActiveMachine(ctx)?.id ?: saved.id)
        saveMachinesInternal(ctx, current, nextActive)
        return saved
    }

    fun deleteMachine(ctx: Context, id: String) {
        val current = getMachines(ctx).filterNot { it.id == id }
        val activeId = prefs(ctx).getString(KEY_ACTIVE_ID, "").orEmpty()
        val nextActive = if (activeId == id) current.firstOrNull()?.id.orEmpty() else activeId
        saveMachinesInternal(ctx, current, nextActive)

        // Prune orphaned per-machine cached state.
        val prefix = "$id:"
        val lastKnown = getLastKnownTerminals(ctx)
        if (id in lastKnown) {
            saveLastKnownTerminals(ctx, lastKnown - id)
        }
        val pendingClose = getPendingClose(ctx)
        if (pendingClose.any { it.startsWith(prefix) }) {
            savePendingClose(ctx, pendingClose.filterNot { it.startsWith(prefix) }.toSet())
        }
        val pendingDismiss = getPendingDismiss(ctx)
        if (pendingDismiss.keys.any { it.startsWith(prefix) }) {
            savePendingDismiss(ctx, pendingDismiss.filterKeys { !it.startsWith(prefix) })
        }
    }

    private fun saveMachinesInternal(ctx: Context, list: List<MachineProfile>, activeId: String) {
        val snapshot = list.toList()
        cachedMachines = snapshot
        val arr = JSONArray()
        for (m in snapshot) {
            arr.put(
                JSONObject().apply {
                    put("id", m.id)
                    put("name", m.name)
                    put("url", m.url)
                    put("token", m.token)
                },
            )
        }
        prefs(ctx).edit()
            .putString(KEY_MACHINES, arr.toString())
            .putString(KEY_ACTIVE_ID, activeId)
            .apply()
    }

    fun getServerUrl(ctx: Context): String = getActiveMachine(ctx)?.url.orEmpty()

    fun getToken(ctx: Context): String = getActiveMachine(ctx)?.token.orEmpty()

    fun isNotificationsEnabled(ctx: Context): Boolean =
        prefs(ctx).getBoolean(KEY_NOTIFY, true)

    fun setNotificationsEnabled(ctx: Context, enabled: Boolean) {
        prefs(ctx).edit().putBoolean(KEY_NOTIFY, enabled).apply()
    }

    fun isKeepConnectedEnabled(ctx: Context): Boolean =
        prefs(ctx).getBoolean(KEY_KEEP_CONNECTED, false)

    fun setKeepConnectedEnabled(ctx: Context, enabled: Boolean) {
        prefs(ctx).edit().putBoolean(KEY_KEEP_CONNECTED, enabled).apply()
    }

    fun getThemeChoice(ctx: Context): String =
        prefs(ctx).getString(KEY_THEME, "system").orEmpty().ifBlank { "system" }

    fun setThemeChoice(ctx: Context, choice: String) {
        prefs(ctx).edit().putString(KEY_THEME, choice).apply()
    }

    fun getAccentChoice(ctx: Context): String =
        prefs(ctx).getString(KEY_ACCENT, QuartzTheme.DEFAULT_ACCENT).orEmpty().ifBlank { QuartzTheme.DEFAULT_ACCENT }

    fun setAccentChoice(ctx: Context, choice: String) {
        prefs(ctx).edit().putString(KEY_ACCENT, QuartzTheme.presetFor(choice).id).apply()
    }

    fun getTermFontSize(ctx: Context): Int =
        prefs(ctx).getInt(KEY_FONT_SIZE, 12).coerceIn(10, 18)

    fun setTermFontSize(ctx: Context, size: Int) {
        prefs(ctx).edit().putInt(KEY_FONT_SIZE, size.coerceIn(10, 18)).apply()
    }

    // Last-known terminals per machine (keyed by machine id), shown greyed while
    // the machine is disconnected. Written only when the snapshot actually changes.
    fun getLastKnownTerminals(ctx: Context): Map<String, CachedMachineTerminals> =
        QuartzFormat.decodeLastKnown(prefs(ctx).getString(KEY_LAST_KNOWN, "").orEmpty())

    fun saveLastKnownTerminals(ctx: Context, cache: Map<String, CachedMachineTerminals>) {
        prefs(ctx).edit().putString(KEY_LAST_KNOWN, QuartzFormat.encodeLastKnown(cache)).apply()
    }

    // Sessions the user closed while their machine was unreachable. Replayed
    // (DELETE) on the next successful fetch; keys are session keys ("machine:term").
    fun getPendingClose(ctx: Context): Set<String> {
        val raw = prefs(ctx).getString(KEY_PENDING_CLOSE, "").orEmpty()
        if (raw.isBlank()) return emptySet()
        return try {
            val arr = JSONArray(raw)
            buildSet(arr.length()) {
                for (i in 0 until arr.length()) {
                    val v = arr.optString(i).trim()
                    if (v.isNotBlank()) add(v)
                }
            }
        } catch (_: Exception) {
            emptySet()
        }
    }

    fun savePendingClose(ctx: Context, keys: Set<String>) {
        val arr = JSONArray()
        for (k in keys) arr.put(k)
        prefs(ctx).edit().putString(KEY_PENDING_CLOSE, arr.toString()).apply()
    }

    // Sessions the user dismissed from Inbox while unreachable, mapped to the
    // status_updated_at of the done/error event that was dismissed.
    fun getPendingDismiss(ctx: Context): Map<String, Double> {
        val raw = prefs(ctx).getString(KEY_PENDING_DISMISS, "").orEmpty()
        if (raw.isBlank()) return emptyMap()
        return try {
            val obj = JSONObject(raw)
            buildMap(obj.length()) {
                val keys = obj.keys()
                while (keys.hasNext()) {
                    val k = keys.next()
                    val v = obj.optDouble(k, Double.NaN)
                    if (k.isNotBlank() && !v.isNaN()) put(k, v)
                }
            }
        } catch (_: Exception) {
            emptyMap()
        }
    }

    fun savePendingDismiss(ctx: Context, entries: Map<String, Double>) {
        val obj = JSONObject()
        for ((k, v) in entries) obj.put(k, v)
        prefs(ctx).edit().putString(KEY_PENDING_DISMISS, obj.toString()).apply()
    }
}
