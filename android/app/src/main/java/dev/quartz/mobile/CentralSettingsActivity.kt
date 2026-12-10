package dev.quartz.mobile

import android.content.Intent
import android.content.res.ColorStateList
import android.content.res.Configuration
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.text.TextUtils
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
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
import okhttp3.ConnectionPool
import okhttp3.OkHttpClient
import okhttp3.Request
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlin.math.roundToInt

/**
 * Central Settings screen: Machines list + Add machine, Look (Appearance, Font size),
 * and More (Notifications, About).
 */
class CentralSettingsActivity : AppCompatActivity() {

    companion object {
        const val EXTRA_ONLINE_IDS = "online_machine_ids"
    }

    private lateinit var scroll: ScrollView
    private lateinit var content: LinearLayout
    private var changedMachineId: String? = null
    private var onlineIds: Set<String> = emptySet()
    private val mainHandler = Handler(Looper.getMainLooper())
    private val healthClient = OkHttpClient.Builder()
        .connectTimeout(4, TimeUnit.SECONDS)
        .readTimeout(4, TimeUnit.SECONDS)
        .connectionPool(ConnectionPool(0, 1, TimeUnit.NANOSECONDS))
        .build()

    private val machineEditorLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        if (result.resultCode == RESULT_OK) {
            changedMachineId = result.data?.getStringExtra(SettingsActivity.EXTRA_RESULT_MACHINE_ID)
            setResult(
                RESULT_OK,
                Intent().apply {
                    if (!changedMachineId.isNullOrBlank()) {
                        putExtra(SettingsActivity.EXTRA_RESULT_MACHINE_ID, changedMachineId)
                    }
                },
            )
            render()
            probeMachinesHealth()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        WindowCompat.setDecorFitsSystemWindows(window, false)
        onlineIds = intent.getStringArrayListExtra(EXTRA_ONLINE_IDS)?.toSet() ?: emptySet()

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
        probeMachinesHealth()
    }

    private fun probeMachinesHealth() {
        val machines = Prefs.getMachines(this)
        if (machines.isEmpty()) return
        Thread {
            val foundOnline = ConcurrentHashMap.newKeySet<String>()
            val latch = CountDownLatch(machines.size)
            for (m in machines) {
                Thread {
                    try {
                        val req = Request.Builder()
                            .url("${m.url}/api/health")
                            .header("Connection", "close")
                            .apply {
                                if (m.token.isNotBlank()) header("Authorization", "Bearer ${m.token}")
                            }
                            .build()
                        healthClient.newCall(req).execute().use { resp ->
                            if (resp.isSuccessful) foundOnline.add(m.id)
                        }
                    } catch (_: Exception) {
                    } finally {
                        latch.countDown()
                    }
                }.start()
            }
            latch.await(5, TimeUnit.SECONDS)
            mainHandler.post {
                if (!isFinishing && !isDestroyed) {
                    onlineIds = foundOnline.toSet()
                    render()
                }
            }
        }.start()
    }

    private fun isDark(): Boolean {
        val choice = Prefs.getThemeChoice(this)
        val sysDark = (resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK) ==
            Configuration.UI_MODE_NIGHT_YES
        return when (choice) {
            "dark" -> true
            "light" -> false
            else -> sysDark
        }
    }

    private fun render() {
        val dark = isDark()
        val bg = if (dark) Color.parseColor("#0C0E11") else Color.parseColor("#F7F7F5")
        val cardBg = if (dark) Color.parseColor("#151920") else Color.parseColor("#FFFFFF")
        val badgeBg = if (dark) Color.parseColor("#1C212B") else Color.parseColor("#EEEFE9")
        val border = if (dark) Color.parseColor("#252B36") else Color.parseColor("#D2D4CC")
        val fg = if (dark) Color.parseColor("#E4E7EC") else Color.parseColor("#141619")
        val muted = if (dark) Color.parseColor("#8B93A1") else Color.parseColor("#555B65")
        val accent = if (dark) Color.parseColor("#2DD4BF") else Color.parseColor("#0A7E8C")
        val ok = if (dark) Color.parseColor("#34D399") else Color.parseColor("#157A3C")

        scroll.setBackgroundColor(bg)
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
            imageTintList = ColorStateList.valueOf(fg)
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
            setTextColor(fg)
        }
        header.addView(backBtn, LinearLayout.LayoutParams(dp(36), dp(36)))
        header.addView(title)
        content.addView(header)

        // Section 1: Machines
        content.addView(sectionLabel("Machines", muted))
        val machinesCard = makeCard(cardBg, border)
        val machines = Prefs.getMachines(this)
        for (m in machines) {
            val cleanHost = m.url.removePrefix("http://").removePrefix("https://")
            val isOnline = onlineIds.contains(m.id)
            val row = makeMachineRow(
                name = m.name,
                sub = if (isOnline) cleanHost else "offline · $cleanHost",
                online = isOnline,
                okColor = ok,
                fg = fg,
                muted = muted,
            ) {
                val i = Intent(this, SettingsActivity::class.java)
                    .putExtra(SettingsActivity.EXTRA_MACHINE_ID, m.id)
                machineEditorLauncher.launch(i)
            }
            machinesCard.addView(row)
            machinesCard.addView(hairline(border))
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
            imageTintList = ColorStateList.valueOf(accent)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
        }
        val addLabel = TextView(this).apply {
            text = "Add machine"
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
            setTextColor(accent)
        }
        addRow.addView(plusIcon, LinearLayout.LayoutParams(dp(16), dp(16)).apply { marginEnd = dp(10) })
        addRow.addView(addLabel)
        machinesCard.addView(addRow)
        content.addView(machinesCard)

        // Section 2: Look
        content.addView(sectionLabel("Look", muted))
        val lookCard = makeCard(cardBg, border)

        val themeLabel = when (Prefs.getThemeChoice(this)) {
            "dark" -> "Dark"
            "light" -> "Light"
            else -> "System"
        }
        lookCard.addView(
            makeSettingRow(
                iconRes = R.drawable.ic_rail_theme,
                iconTint = accent,
                badgeBg = badgeBg,
                label = "Appearance",
                value = themeLabel,
                fg = fg,
                muted = muted,
            ) {
                val modes = listOf("system", "dark", "light")
                val cur = Prefs.getThemeChoice(this)
                val next = modes[(modes.indexOf(cur).coerceAtLeast(0) + 1) % modes.size]
                Prefs.setThemeChoice(this, next)
                setResult(RESULT_OK)
                render()
            },
        )
        lookCard.addView(hairline(border))

        val fontSize = Prefs.getTermFontSize(this)
        lookCard.addView(
            makeSettingRow(
                iconRes = R.drawable.ic_font,
                iconTint = fg,
                badgeBg = badgeBg,
                label = "Font size",
                value = "${fontSize}pt",
                fg = fg,
                muted = muted,
            ) {
                val sizes = listOf(11, 12, 13, 14, 15, 16)
                val next = sizes[(sizes.indexOf(fontSize).let { if (it < 0) 1 else it } + 1) % sizes.size]
                Prefs.setTermFontSize(this, next)
                setResult(RESULT_OK)
                render()
            },
        )
        content.addView(lookCard)

        // Section 3: More
        content.addView(sectionLabel("More", muted))
        val moreCard = makeCard(cardBg, border)

        val notifyOn = Prefs.isNotificationsEnabled(this)
        moreCard.addView(
            makeSettingRow(
                iconRes = if (notifyOn) R.drawable.ic_dir_bell else R.drawable.ic_dir_bell_off,
                iconTint = if (notifyOn) ok else muted,
                badgeBg = badgeBg,
                label = "Notifications",
                value = if (notifyOn) "On" else "Off",
                fg = fg,
                muted = muted,
            ) {
                val next = !notifyOn
                Prefs.setNotificationsEnabled(this, next)
                if (next) NotificationService.start(this) else NotificationService.stop(this)
                setResult(RESULT_OK)
                render()
            },
        )
        moreCard.addView(hairline(border))

        val versionName = runCatching {
            packageManager.getPackageInfo(packageName, 0).versionName
        }.getOrNull() ?: "dev"
        moreCard.addView(
            makeSettingRow(
                iconRes = R.drawable.ic_spaces,
                iconTint = muted,
                badgeBg = badgeBg,
                label = "Version",
                value = "v$versionName",
                fg = fg,
                muted = muted,
                showChevron = false,
                onClick = null,
            ),
        )
        content.addView(moreCard)
    }

    private fun sectionLabel(text: String, color: Int): TextView = TextView(this).apply {
        this.text = text.uppercase()
        typeface = Typeface.MONOSPACE
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 10.5f)
        setTextColor(color)
        setPadding(dp(2), dp(14), dp(2), dp(6))
    }

    private fun makeCard(bg: Int, border: Int): LinearLayout = LinearLayout(this).apply {
        orientation = LinearLayout.VERTICAL
        background = GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = dpF(6f)
            setColor(bg)
            setStroke(dp(1), border)
        }
    }

    private fun hairline(color: Int): View = View(this).apply {
        setBackgroundColor(color)
        layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(1))
    }

    private fun makeMachineRow(
        name: String,
        sub: String,
        online: Boolean,
        okColor: Int,
        fg: Int,
        muted: Int,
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
                    setColor(if (online) okColor else Color.TRANSPARENT)
                    if (!online) setStroke(dp(1), muted)
                }
            }
            addView(sq, LinearLayout.LayoutParams(dp(7), dp(7)).apply { marginEnd = dp(10) })

            val col = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
            col.addView(TextView(context).apply {
                text = name
                typeface = Typeface.MONOSPACE
                setTypeface(typeface, Typeface.BOLD)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
                setTextColor(fg)
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
            })
            col.addView(TextView(context).apply {
                text = sub
                typeface = Typeface.MONOSPACE
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                setTextColor(muted)
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
            })
            addView(col, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))

            addView(
                ImageView(context).apply {
                    setImageResource(R.drawable.ic_rail_expand)
                    imageTintList = ColorStateList.valueOf(muted)
                },
                LinearLayout.LayoutParams(dp(14), dp(14)),
            )
        }
    }

    private fun makeSettingRow(
        iconRes: Int,
        iconTint: Int,
        badgeBg: Int,
        label: String,
        value: String,
        fg: Int,
        muted: Int,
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
                background = GradientDrawable().apply {
                    shape = GradientDrawable.RECTANGLE
                    cornerRadius = dpF(4f)
                    setColor(badgeBg)
                }
            }
            addView(badge, LinearLayout.LayoutParams(dp(28), dp(28)).apply { marginEnd = dp(12) })

            addView(
                TextView(context).apply {
                    text = label
                    typeface = Typeface.MONOSPACE
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
                    setTextColor(fg)
                },
                LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f),
            )

            addView(TextView(context).apply {
                text = value
                typeface = Typeface.MONOSPACE
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
                setTextColor(muted)
            })

            if (showChevron) {
                addView(
                    ImageView(context).apply {
                        setImageResource(R.drawable.ic_rail_expand)
                        imageTintList = ColorStateList.valueOf(muted)
                    },
                    LinearLayout.LayoutParams(dp(14), dp(14)).apply { marginStart = dp(6) },
                )
            }
        }
    }

    private fun dp(value: Int): Int =
        TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value.toFloat(), resources.displayMetrics)
            .roundToInt()

    private fun dpF(value: Float): Float =
        TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value, resources.displayMetrics)
}
