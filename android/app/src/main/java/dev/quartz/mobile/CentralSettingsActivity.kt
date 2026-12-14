package dev.quartz.mobile

import android.app.Dialog
import android.content.Intent
import android.content.res.ColorStateList
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.text.TextUtils
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.Window
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import kotlin.math.roundToInt

/**
 * Central Settings screen: Machines list + Add machine, Look (Appearance, Font size),
 * and More (Notifications, About).
 */
class CentralSettingsActivity : AppCompatActivity() {

    private lateinit var scroll: ScrollView
    private lateinit var content: LinearLayout
    private var changedMachineId: String? = null

    private val statusListener = MachineStatusMonitor.StatusListener { _, _ ->
        if (!isFinishing && !isDestroyed) render()
    }

    private val machineEditorLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        if (result.resultCode == RESULT_OK) {
            val id = result.data?.getStringExtra(SettingsActivity.EXTRA_RESULT_MACHINE_ID)
            if (!id.isNullOrBlank()) changedMachineId = id
            publishResult()
            render()
        }
    }

    private fun publishResult() {
        val data = Intent().apply {
            val id = changedMachineId
            if (!id.isNullOrBlank()) putExtra(SettingsActivity.EXTRA_RESULT_MACHINE_ID, id)
        }
        setResult(RESULT_OK, data)
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        WindowCompat.setDecorFitsSystemWindows(window, false)

        scroll = ScrollView(this).apply { isFillViewport = true }
        content = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(16), dp(12), dp(16), dp(28))
        }
        scroll.addView(content)

        ViewCompat.setOnApplyWindowInsetsListener(scroll) { v, insets ->
            val sys = insets.getInsets(WindowInsetsCompat.Type.systemBars())
            v.setPadding(sys.left, sys.top, sys.right, sys.bottom)
            WindowInsetsCompat.CONSUMED
        }

        setContentView(scroll)
        render()
    }

    override fun onResume() {
        super.onResume()
        MachineStatusMonitor.addStatusListener(statusListener)
        MachineStatusMonitor.onForeground(this)
        render()
    }

    override fun onPause() {
        MachineStatusMonitor.removeStatusListener(statusListener)
        MachineStatusMonitor.onBackground(this)
        super.onPause()
    }

    private fun render() {
        val dark = QuartzTheme.isDark(this)
        val p = QuartzTheme.palette(this, dark)
        val resolvedAccent = QuartzTheme.resolveAccent(this, dark)

        scroll.setBackgroundColor(p.bg)
        val controller = WindowInsetsControllerCompat(window, window.decorView)
        controller.isAppearanceLightStatusBars = !dark
        controller.isAppearanceLightNavigationBars = !dark

        content.removeAllViews()

        // Top Bar: <- Settings
        val header = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(0, dp(4), 0, dp(16))
        }
        val backBtn = ImageView(this).apply {
            setImageResource(R.drawable.ic_back)
            imageTintList = ColorStateList.valueOf(p.fg)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
            setPadding(dp(4), dp(6), dp(12), dp(6))
            contentDescription = "Back"
            setOnClickListener { finish() }
        }
        val title = TextView(this).apply {
            text = "Settings"
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 19f)
            setTextColor(p.fg)
        }
        header.addView(backBtn, LinearLayout.LayoutParams(dp(36), dp(36)))
        header.addView(title)
        content.addView(header)

        // Section 1: Machines
        content.addView(sectionLabel("Machines", p.muted))
        val machinesCard = makeCard(p.surface, p.border)
        val machines = Prefs.getMachines(this)
        for (m in machines) {
            val cleanHost = QuartzFormat.stripScheme(m.url)
            val status = MachineStatusMonitor.statusOf(m.id)
            val row = makeMachineRow(
                name = m.name,
                sub = when (status) {
                    MachineStatus.ONLINE -> cleanHost
                    MachineStatus.RECONNECTING -> "reconnecting · $cleanHost"
                    MachineStatus.OFFLINE -> "offline · $cleanHost"
                    MachineStatus.UNKNOWN -> "checking · $cleanHost"
                },
                status = status,
                p = p,
            ) {
                val i = Intent(this, SettingsActivity::class.java)
                    .putExtra(SettingsActivity.EXTRA_MACHINE_ID, m.id)
                machineEditorLauncher.launch(i)
            }
            machinesCard.addView(row)
            machinesCard.addView(hairline(p.border))
        }
        val addRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(14), dp(13), dp(14), dp(13))
            setOnClickListener {
                machineEditorLauncher.launch(Intent(this@CentralSettingsActivity, SettingsActivity::class.java))
            }
        }
        val plusIcon = ImageView(this).apply {
            setImageResource(R.drawable.ic_dir_plus)
            imageTintList = ColorStateList.valueOf(p.accent)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
        }
        val addLabel = TextView(this).apply {
            text = "Add machine"
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
            setTextColor(p.accent)
        }
        addRow.addView(plusIcon, LinearLayout.LayoutParams(dp(16), dp(16)).apply { marginEnd = dp(10) })
        addRow.addView(addLabel)
        machinesCard.addView(addRow)
        content.addView(machinesCard)

        // Section 2: Look
        content.addView(sectionLabel("Look", p.muted))
        val lookCard = makeCard(p.surface, p.border)

        val themeLabel = when (Prefs.getThemeChoice(this)) {
            "dark" -> "Dark"
            "light" -> "Light"
            else -> "System"
        }
        lookCard.addView(
            makeSettingRow(
                iconRes = R.drawable.ic_rail_theme,
                iconTint = p.accent,
                label = "Appearance",
                value = themeLabel,
                p = p,
            ) {
                val modes = listOf("system", "dark", "light")
                val cur = Prefs.getThemeChoice(this)
                val next = modes[(modes.indexOf(cur).coerceAtLeast(0) + 1) % modes.size]
                Prefs.setThemeChoice(this, next)
                publishResult()
                render()
            },
        )
        lookCard.addView(hairline(p.border))

        lookCard.addView(
            makeAccentRow(
                value = resolvedAccent.label,
                p = p,
            ) {
                showAccentPickerDialog(dark, p)
            },
        )
        lookCard.addView(hairline(p.border))

        val fontSize = Prefs.getTermFontSize(this)
        lookCard.addView(
            makeSettingRow(
                iconRes = R.drawable.ic_font,
                iconTint = p.fg,
                label = "Font size",
                value = "${fontSize}pt",
                p = p,
            ) {
                val sizes = listOf(11, 12, 13, 14, 15, 16)
                val next = sizes[(sizes.indexOf(fontSize).let { if (it < 0) 1 else it } + 1) % sizes.size]
                Prefs.setTermFontSize(this, next)
                publishResult()
                render()
            },
        )
        content.addView(lookCard)

        // Section 3: More
        content.addView(sectionLabel("More", p.muted))
        val moreCard = makeCard(p.surface, p.border)

        val notifyOn = Prefs.isNotificationsEnabled(this)
        moreCard.addView(
            makeSettingRow(
                iconRes = if (notifyOn) R.drawable.ic_dir_bell else R.drawable.ic_dir_bell_off,
                iconTint = if (notifyOn) p.ok else p.muted,
                label = "Notifications",
                value = if (notifyOn) "On" else "Off",
                p = p,
            ) {
                val next = !notifyOn
                Prefs.setNotificationsEnabled(this, next)
                MachineStatusMonitor.refresh(this)
                publishResult()
                render()
            },
        )
        moreCard.addView(hairline(p.border))

        val keepConnectedOn = Prefs.isKeepConnectedEnabled(this)
        moreCard.addView(
            makeSettingRow(
                iconRes = R.drawable.ic_keep_connected,
                iconTint = if (keepConnectedOn) p.ok else p.muted,
                label = "Keep connected",
                value = if (keepConnectedOn) "On" else "Off",
                p = p,
            ) {
                val next = !keepConnectedOn
                Prefs.setKeepConnectedEnabled(this, next)
                MachineStatusMonitor.refresh(this)
                publishResult()
                render()
            },
        )
        moreCard.addView(hairline(p.border))

        val versionName = runCatching {
            packageManager.getPackageInfo(packageName, 0).versionName
        }.getOrNull() ?: "dev"
        moreCard.addView(
            makeSettingRow(
                iconRes = R.drawable.ic_spaces,
                iconTint = p.muted,
                label = "Version",
                value = "v$versionName",
                p = p,
                showChevron = false,
                onClick = null,
            ),
        )
        content.addView(moreCard)
    }

    private fun makeMachineRow(
        name: String,
        sub: String,
        status: MachineStatus,
        p: QuartzPalette,
        onClick: () -> Unit,
    ): LinearLayout {
        return LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(14), dp(12), dp(14), dp(12))
            setOnClickListener { onClick() }

            val sq = View(context).apply {
                background = GradientDrawable().apply {
                    shape = GradientDrawable.RECTANGLE
                    cornerRadius = dpF(1.5f)
                    setColor(if (status == MachineStatus.ONLINE) p.ok else Color.TRANSPARENT)
                    if (status != MachineStatus.ONLINE) setStroke(dp(1), p.muted)
                }
            }
            addView(sq, LinearLayout.LayoutParams(dp(7), dp(7)).apply { marginEnd = dp(10) })

            val col = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
            col.addView(TextView(context).apply {
                text = name
                typeface = Typeface.MONOSPACE
                setTypeface(typeface, Typeface.BOLD)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
                setTextColor(p.fg)
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
            })
            col.addView(TextView(context).apply {
                text = sub
                typeface = Typeface.MONOSPACE
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                setTextColor(p.muted)
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
            })
            addView(col, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))

            addView(
                ImageView(context).apply {
                    setImageResource(R.drawable.ic_rail_expand)
                    imageTintList = ColorStateList.valueOf(p.muted)
                },
                LinearLayout.LayoutParams(dp(14), dp(14)),
            )
        }
    }

    private fun makeSettingRow(
        iconRes: Int,
        iconTint: Int,
        label: String,
        value: String,
        p: QuartzPalette,
        showChevron: Boolean = true,
        onClick: (() -> Unit)?,
    ): LinearLayout {
        return LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(12), dp(11), dp(14), dp(11))
            if (onClick != null) setOnClickListener { onClick() }

            val badge = ImageView(context).apply {
                setImageResource(iconRes)
                imageTintList = ColorStateList.valueOf(iconTint)
                scaleType = ImageView.ScaleType.CENTER_INSIDE
                setPadding(dp(6), dp(6), dp(6), dp(6))
                background = sharpBox(p.surface2, null, 4f)
            }
            addView(badge, LinearLayout.LayoutParams(dp(28), dp(28)).apply { marginEnd = dp(12) })

            addView(
                TextView(context).apply {
                    text = label
                    typeface = Typeface.MONOSPACE
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
                    setTextColor(p.fg)
                },
                LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f),
            )

            addView(TextView(context).apply {
                text = value
                typeface = Typeface.MONOSPACE
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
                setTextColor(p.muted)
            })

            if (showChevron) {
                addView(
                    ImageView(context).apply {
                        setImageResource(R.drawable.ic_rail_expand)
                        imageTintList = ColorStateList.valueOf(p.muted)
                    },
                    LinearLayout.LayoutParams(dp(14), dp(14)).apply { marginStart = dp(6) },
                )
            }
        }
    }

    private fun makeAccentRow(
        value: String,
        p: QuartzPalette,
        onClick: () -> Unit,
    ): LinearLayout {
        return LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(12), dp(11), dp(14), dp(11))
            setOnClickListener { onClick() }

            val badgeWrap = LinearLayout(context).apply {
                gravity = Gravity.CENTER
                background = sharpBox(p.surface2, null, 4f)
            }
            val swatch = View(context).apply {
                background = sharpBox(p.accent, null, 3f)
            }
            badgeWrap.addView(swatch, LinearLayout.LayoutParams(dp(14), dp(14)))
            addView(badgeWrap, LinearLayout.LayoutParams(dp(28), dp(28)).apply { marginEnd = dp(12) })

            addView(
                TextView(context).apply {
                    text = "Accent"
                    typeface = Typeface.MONOSPACE
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
                    setTextColor(p.fg)
                },
                LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f),
            )

            addView(TextView(context).apply {
                text = value
                typeface = Typeface.MONOSPACE
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
                setTextColor(p.muted)
            })

            addView(
                ImageView(context).apply {
                    setImageResource(R.drawable.ic_rail_expand)
                    imageTintList = ColorStateList.valueOf(p.muted)
                },
                LinearLayout.LayoutParams(dp(14), dp(14)).apply { marginStart = dp(6) },
            )
        }
    }

    private fun showAccentPickerDialog(dark: Boolean, p: QuartzPalette) {
        val currentId = QuartzTheme.presetFor(Prefs.getAccentChoice(this)).id
        val dialog = Dialog(this).apply {
            requestWindowFeature(Window.FEATURE_NO_TITLE)
            setCancelable(true)
            setCanceledOnTouchOutside(true)
        }
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(16), dp(14), dp(16), dp(14))
            background = sharpBox(p.bg, p.border, 8f)
        }
        root.addView(
            TextView(this).apply {
                text = "Accent color"
                typeface = Typeface.MONOSPACE
                setTypeface(typeface, Typeface.BOLD)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
                setTextColor(p.fg)
                setPadding(dp(2), 0, dp(2), dp(10))
            },
        )
        val listCard = makeCard(p.surface, p.border)
        QuartzTheme.ACCENTS.forEachIndexed { idx, preset ->
            val resolved = QuartzTheme.resolveAccent(preset.id, dark)
            val isSelected = preset.id == currentId
            val row = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                setPadding(dp(14), dp(12), dp(14), dp(12))
                if (isSelected) setBackgroundColor(resolved.accentSoft)
                setOnClickListener {
                    Prefs.setAccentChoice(this@CentralSettingsActivity, preset.id)
                    publishResult()
                    dialog.dismiss()
                    render()
                }
            }
            val sq = View(this).apply {
                background = sharpBox(resolved.accent, null, 3f)
            }
            row.addView(sq, LinearLayout.LayoutParams(dp(16), dp(16)).apply { marginEnd = dp(12) })
            row.addView(
                TextView(this).apply {
                    text = preset.label
                    typeface = Typeface.MONOSPACE
                    setTypeface(typeface, if (isSelected) Typeface.BOLD else Typeface.NORMAL)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
                    setTextColor(if (isSelected) resolved.accent else p.fg)
                },
                LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f),
            )
            if (isSelected) {
                row.addView(
                    TextView(this).apply {
                        text = "active"
                        typeface = Typeface.MONOSPACE
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                        setTextColor(p.muted)
                    },
                )
            }
            listCard.addView(row)
            if (idx < QuartzTheme.ACCENTS.lastIndex) listCard.addView(hairline(p.border))
        }
        root.addView(listCard)
        dialog.setContentView(root)
        dialog.window?.setBackgroundDrawableResource(android.R.color.transparent)
        dialog.window?.setLayout(
            (resources.displayMetrics.widthPixels * 0.86f).roundToInt(),
            ViewGroup.LayoutParams.WRAP_CONTENT,
        )
        dialog.show()
    }
}
