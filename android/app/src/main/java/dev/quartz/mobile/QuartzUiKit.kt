package dev.quartz.mobile

import android.content.Context
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.util.TypedValue
import android.view.View
import android.view.ViewGroup
import android.widget.LinearLayout
import android.widget.TextView
import org.json.JSONArray
import org.json.JSONObject
import java.net.URI
import kotlin.math.abs
import kotlin.math.roundToInt

/**
 * Pure formatting helpers shared across HomeHubView, OfflineOverlayView,
 * and MainActivity. Kept free of Android framework calls so they can be
 * unit-tested directly on the JVM.
 */
object QuartzFormat {

    fun sessionKey(machineId: String, termId: String): String = "$machineId:$termId"

    fun stripScheme(url: String): String =
        url.removePrefix("http://").removePrefix("https://")

    /** Returns true when [urlA] and [urlB] share the same scheme, host, and effective port. */
    fun sameOrigin(urlA: String, urlB: String): Boolean {
        return try {
            val a = URI(urlA)
            val b = URI(urlB)
            val schemeA = a.scheme?.lowercase() ?: return false
            val schemeB = b.scheme?.lowercase() ?: return false
            val hostA = a.host?.lowercase() ?: return false
            val hostB = b.host?.lowercase() ?: return false
            val portA = if (a.port != -1) a.port else defaultPort(schemeA)
            val portB = if (b.port != -1) b.port else defaultPort(schemeB)
            schemeA == schemeB && hostA == hostB && portA == portB
        } catch (_: Exception) {
            false
        }
    }

    private fun defaultPort(scheme: String): Int = when (scheme) {
        "http" -> 80
        "https" -> 443
        else -> -1
    }

    fun shortPath(path: String, home: String): String {
        if (home.isNotEmpty() && path == home) return "~"
        if (home.isNotEmpty() && path.startsWith("$home/")) return "~" + path.substring(home.length)
        return path
    }

    fun friendlyOfflineReason(raw: String): String = when {
        raw.contains("ERR_CONNECTION_REFUSED", ignoreCase = true) -> "Connection refused"
        raw.contains("ERR_CONNECTION_TIMED_OUT", ignoreCase = true) ||
            raw.contains("TIMED_OUT", ignoreCase = true) -> "Connection timed out"
        raw.contains("ERR_NAME_NOT_RESOLVED", ignoreCase = true) -> "Host unreachable"
        raw.contains("ERR_INTERNET_DISCONNECTED", ignoreCase = true) -> "No network connection"
        raw.contains("ERR_ADDRESS_UNREACHABLE", ignoreCase = true) -> "Address unreachable"
        else -> raw.removePrefix("net::").ifBlank { "Connection failed" }
    }

    fun resolveTerminalTitle(
        term: RemoteTerminal,
        unnamedCountsByCwd: Map<String, Int>,
        seenUnnamedByCwd: MutableMap<String, Int>,
    ): String {
        val explicit = term.title?.trim()
        if (!explicit.isNullOrEmpty()) return explicit
        val idx = (seenUnnamedByCwd[term.cwd] ?: 0) + 1
        seenUnnamedByCwd[term.cwd] = idx
        val baseName = term.cwd.trimEnd('/').substringAfterLast('/').ifBlank { "~" }
        return if ((unnamedCountsByCwd[term.cwd] ?: 0) > 1) "$baseName #$idx" else baseName
    }

    /** Display status: a disconnected machine's sessions are always "off", whatever their last real status was. */
    fun effectiveStatus(status: String, online: Boolean): String = if (online) status else "off"

    /**
     * Merge a successful (online) fetch with locally-recorded dismiss/close intent.
     * Pending-close terminals are filtered out; pending-dismiss terminals stay but leave the Inbox.
     * Pending entries are pruned when the fetched list shows they are no longer needed:
     * the terminal is absent server-side, or its status_updated_at moved on (a newer
     * done/error event supersedes the dismissal the user recorded while offline).
     * Entries belonging to other machines pass through untouched.
     */
    fun mergeFetchedTerminals(
        fetched: List<RemoteTerminal>,
        machineId: String,
        pendingCloseKeys: Set<String>,
        pendingDismissUpdatedAt: Map<String, Double>,
    ): MergedTerminals {
        val prefix = "$machineId:"
        val closeForMachine = pendingCloseKeys.filter { it.startsWith(prefix) }.toSet()
        val dismissForMachine = pendingDismissUpdatedAt.filterKeys { it.startsWith(prefix) }
        val fetchedByKey = fetched.associateBy { sessionKey(machineId, it.termId) }

        val remainingClose = closeForMachine.filter { it in fetchedByKey }.toSet()
        val remainingDismiss = mutableMapOf<String, Double>()
        for ((key, ts) in dismissForMachine) {
            val term = fetchedByKey[key] ?: continue
            if (abs(term.statusUpdatedAt - ts) <= 0.001) {
                remainingDismiss[key] = ts
            }
        }

        val terminals = fetched
            .filterNot { sessionKey(machineId, it.termId) in closeForMachine }
            .map { t ->
                if (t.inInbox && sessionKey(machineId, t.termId) in remainingDismiss) {
                    t.copy(inInbox = false)
                } else {
                    t
                }
            }

        val outClose = pendingCloseKeys.toMutableSet().apply {
            removeAll(closeForMachine)
            addAll(remainingClose)
        }
        val outDismiss = mutableMapOf<String, Double>()
        outDismiss.putAll(pendingDismissUpdatedAt)
        for (key in dismissForMachine.keys) outDismiss.remove(key)
        outDismiss.putAll(remainingDismiss)
        return MergedTerminals(
            terminals = terminals,
            pendingCloseKeys = outClose,
            pendingDismissUpdatedAt = outDismiss,
        )
    }

    fun encodeLastKnown(cache: Map<String, CachedMachineTerminals>): String {
        val root = JSONObject()
        for ((machineId, cached) in cache) {
            val arr = JSONArray()
            for (t in cached.terminals) {
                arr.put(
                    JSONObject().apply {
                        put("term_id", t.termId)
                        put("cwd", t.cwd)
                        put("alive", true)
                        put("title", t.title ?: JSONObject.NULL)
                        put("session_id", t.sessionId ?: JSONObject.NULL)
                        put("status", t.status)
                        put("status_message", t.statusMessage ?: JSONObject.NULL)
                        put("status_updated_at", t.statusUpdatedAt)
                        put("in_inbox", t.inInbox)
                    },
                )
            }
            root.put(
                machineId,
                JSONObject().apply {
                    put("home", cached.homeDir)
                    put("terminals", arr)
                },
            )
        }
        return root.toString()
    }

    fun decodeLastKnown(raw: String): Map<String, CachedMachineTerminals> {
        if (raw.isBlank()) return emptyMap()
        return try {
            val root = JSONObject(raw)
            val out = mutableMapOf<String, CachedMachineTerminals>()
            val keys = root.keys()
            while (keys.hasNext()) {
                val machineId = keys.next()
                val obj = root.optJSONObject(machineId) ?: continue
                val arr = obj.optJSONArray("terminals") ?: JSONArray()
                val terminals = mutableListOf<RemoteTerminal>()
                for (i in 0 until arr.length()) {
                    val item = arr.optJSONObject(i) ?: continue
                    val parsed = RemoteTerminal.fromJson(item, requireAlive = false) ?: continue
                    terminals.add(parsed)
                }
                out[machineId] = CachedMachineTerminals(homeDir = obj.optString("home"), terminals = terminals)
            }
            out
        } catch (_: Exception) {
            emptyMap()
        }
    }
}

data class CachedMachineTerminals(
    val homeDir: String,
    val terminals: List<RemoteTerminal>,
)

data class MergedTerminals(
    val terminals: List<RemoteTerminal>,
    val pendingCloseKeys: Set<String>,
    val pendingDismissUpdatedAt: Map<String, Double>,
)

internal fun Context.dp(value: Int): Int =
    TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value.toFloat(), resources.displayMetrics)
        .roundToInt()

internal fun Context.dpF(value: Float): Float =
    TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value, resources.displayMetrics)

internal fun Context.sharpBox(fill: Int, stroke: Int?, radiusDp: Float): GradientDrawable =
    GradientDrawable().apply {
        shape = GradientDrawable.RECTANGLE
        cornerRadius = dpF(radiusDp)
        setColor(fill)
        if (stroke != null) setStroke(dp(1), stroke)
    }

internal fun View.dp(value: Int): Int = context.dp(value)

internal fun View.dpF(value: Float): Float = context.dpF(value)

internal fun View.sharpBox(fill: Int, stroke: Int?, radiusDp: Float): GradientDrawable =
    context.sharpBox(fill, stroke, radiusDp)

internal fun Context.sectionLabel(text: String, color: Int): TextView = TextView(this).apply {
    this.text = text.uppercase()
    typeface = Typeface.MONOSPACE
    setTextSize(TypedValue.COMPLEX_UNIT_SP, 10.5f)
    setTextColor(color)
    setPadding(dp(2), dp(14), dp(2), dp(6))
}

internal fun Context.makeCard(bg: Int, border: Int): LinearLayout = LinearLayout(this).apply {
    orientation = LinearLayout.VERTICAL
    background = sharpBox(bg, border, 6f)
}

internal fun Context.hairline(color: Int): View = View(this).apply {
    setBackgroundColor(color)
    layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(1))
}
