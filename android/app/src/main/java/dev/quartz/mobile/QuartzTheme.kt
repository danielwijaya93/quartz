package dev.quartz.mobile

import android.content.Context
import android.content.res.Configuration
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

data class QuartzPalette(
    val bg: Int,
    val surface: Int,
    val surface2: Int,
    val border: Int,
    val fg: Int,
    val muted: Int,
    val accent: Int,
    val accentFg: Int,
    val accentSoft: Int,
    val ok: Int,
    val working: Int,
    val danger: Int,
    val warn: Int,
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

    fun isDark(ctx: Context): Boolean {
        val choice = Prefs.getThemeChoice(ctx)
        val sysDark = (ctx.resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK) ==
            Configuration.UI_MODE_NIGHT_YES
        return when (choice) {
            "dark" -> true
            "light" -> false
            else -> sysDark
        }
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

    fun palette(ctx: Context, dark: Boolean): QuartzPalette {
        val resolved = resolveAccent(ctx, dark)
        return if (dark) {
            QuartzPalette(
                bg = Color.parseColor("#0C0E11"),
                surface = Color.parseColor("#151920"),
                surface2 = Color.parseColor("#1C212B"),
                border = Color.parseColor("#252B36"),
                fg = Color.parseColor("#E4E7EC"),
                muted = Color.parseColor("#8B93A1"),
                accent = resolved.accent,
                accentFg = resolved.accentFg,
                accentSoft = resolved.accentSoft,
                ok = Color.parseColor("#34D399"),
                working = Color.parseColor("#FBBF24"),
                danger = Color.parseColor("#F87171"),
                warn = Color.parseColor("#EAB308"),
            )
        } else {
            QuartzPalette(
                bg = Color.parseColor("#F7F7F5"),
                surface = Color.parseColor("#FFFFFF"),
                surface2 = Color.parseColor("#EEEFE9"),
                border = Color.parseColor("#D2D4CC"),
                fg = Color.parseColor("#141619"),
                muted = Color.parseColor("#555B65"),
                accent = resolved.accent,
                accentFg = resolved.accentFg,
                accentSoft = resolved.accentSoft,
                ok = Color.parseColor("#157A3C"),
                working = Color.parseColor("#D97706"),
                danger = Color.parseColor("#DC2626"),
                warn = Color.parseColor("#A16207"),
            )
        }
    }
}
