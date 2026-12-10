package dev.quartz.mobile

import android.graphics.drawable.GradientDrawable
import android.util.TypedValue
import android.view.View
import kotlin.math.roundToInt

/**
 * Pure formatting helpers shared across HomeHubView, CommandCenterDrawer,
 * OfflineOverlayView, and MainActivity. Kept free of Android framework calls
 * so they can be unit-tested directly on the JVM.
 */
object QuartzFormat {

    fun sessionKey(machineId: String, termId: String): String = "$machineId:$termId"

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
}

internal fun View.dp(value: Int): Int =
    TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value.toFloat(), resources.displayMetrics)
        .roundToInt()

internal fun View.dpF(value: Float): Float =
    TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value, resources.displayMetrics)

internal fun View.sharpBox(fill: Int, stroke: Int?, radiusDp: Float): GradientDrawable =
    GradientDrawable().apply {
        shape = GradientDrawable.RECTANGLE
        cornerRadius = dpF(radiusDp)
        setColor(fill)
        if (stroke != null) setStroke(dp(1), stroke)
    }
