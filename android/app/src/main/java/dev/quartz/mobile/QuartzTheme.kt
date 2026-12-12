package dev.quartz.mobile

import android.content.Context
import android.graphics.Color

data class AccentPreset(
    val id: String,
    val label: String,
    val lightHex: String,
    val darkHex: String,
    val lightFgHex: String = "#FFFFFF",
    val darkFgHex: String = "#051816",
)

data class ResolvedAccent(
    val id: String,
    val label: String,
    val accent: Int,
    val accentFg: Int,
    val accentSoft: Int,
    val accentHex: String,
    val accentFgHex: String,
)

object QuartzTheme {
    const val DEFAULT_ACCENT = "teal"

    val ACCENTS: List<AccentPreset> = listOf(
        AccentPreset("teal", "Teal", "#0A7E8C", "#2DD4BF", "#FFFFFF", "#051816"),
        AccentPreset("blue", "Blue", "#2563EB", "#60A5FA", "#FFFFFF", "#061326"),
        AccentPreset("violet", "Violet", "#7C3AED", "#A78BFA", "#FFFFFF", "#160A2E"),
        AccentPreset("rose", "Rose", "#E11D48", "#FB7185", "#FFFFFF", "#2A0610"),
        AccentPreset("amber", "Amber", "#B45309", "#FBBF24", "#FFFFFF", "#241403"),
        AccentPreset("emerald", "Emerald", "#059669", "#34D399", "#FFFFFF", "#041C13"),
        AccentPreset("mono", "Mono", "#27272A", "#E4E7EC", "#FFFFFF", "#0C0E11"),
    )

    fun presetFor(id: String?): AccentPreset {
        val norm = id?.trim()?.lowercase().orEmpty()
        return ACCENTS.firstOrNull { it.id == norm } ?: ACCENTS.first()
    }

    fun nextAccentId(current: String?): String {
        val cur = presetFor(current)
        val idx = ACCENTS.indexOfFirst { it.id == cur.id }.coerceAtLeast(0)
        return ACCENTS[(idx + 1) % ACCENTS.size].id
    }

    fun resolveAccent(ctx: Context, dark: Boolean): ResolvedAccent =
        resolveAccent(Prefs.getAccentChoice(ctx), dark)

    fun resolveAccent(accentId: String?, dark: Boolean): ResolvedAccent {
        val preset = presetFor(accentId)
        val accentHex = if (dark) preset.darkHex else preset.lightHex
        val accentFgHex = if (dark) preset.darkFgHex else preset.lightFgHex
        val accentInt = Color.parseColor(accentHex)
        val accentFgInt = Color.parseColor(accentFgHex)
        val alpha = if (dark) 0x26 else 0x1A
        val accentSoftInt = (accentInt and 0x00FFFFFF) or (alpha shl 24)
        return ResolvedAccent(
            id = preset.id,
            label = preset.label,
            accent = accentInt,
            accentFg = accentFgInt,
            accentSoft = accentSoftInt,
            accentHex = accentHex,
            accentFgHex = accentFgHex,
        )
    }
}
