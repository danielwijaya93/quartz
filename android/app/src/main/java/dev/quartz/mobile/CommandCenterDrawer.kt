package dev.quartz.mobile

import android.content.Context
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.os.Handler
import android.os.Looper
import android.text.TextUtils
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.FrameLayout
import android.widget.HorizontalScrollView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import okhttp3.ConnectionPool
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONObject
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlin.math.min
import kotlin.math.roundToInt

data class RemoteTerminal(
    val termId: String,
    val cwd: String,
    val alive: Boolean,
)

data class MachineSnapshot(
    val machine: MachineProfile,
    val online: Boolean,
    val homeDir: String,
    val terminals: List<RemoteTerminal>,
    val errorDetail: String? = null,
)

/**
 * Native Multi-Machine Command Center drawer overlay.
 * Polls all saved [MachineProfile]s in parallel to show live online status and
 * every concurrent session across every machine in one clean, scannable view.
 */
class CommandCenterDrawer(
    context: Context,
) : FrameLayout(context) {

    interface Listener {
        fun onSelectSession(machine: MachineProfile, termId: String)
        fun onSessionClosed(machine: MachineProfile, termId: String)
        fun onOpenNewSession(machine: MachineProfile)
        fun onAddMachine()
        fun onEditMachine(machine: MachineProfile)
        fun onThemeChoiceChanged(choice: String)
        fun onNotificationsToggled(enabled: Boolean)
        fun onSnapshotsUpdated(snapshots: List<MachineSnapshot>)
    }

    var listener: Listener? = null

    private var activeMachineId: String? = null
    private var activeTermId: String? = null
    private var filterMachineId: String? = null // null = show all machines
    private var isDarkTheme: Boolean = true
    private var lastSnapshots: List<MachineSnapshot> = emptyList()

    private val mainHandler = Handler(Looper.getMainLooper())
    private val pollClient = OkHttpClient.Builder()
        .connectTimeout(5, TimeUnit.SECONDS)
        .readTimeout(6, TimeUnit.SECONDS)
        .retryOnConnectionFailure(true)
        .connectionPool(ConnectionPool(0, 1, TimeUnit.NANOSECONDS))
        .build()

    private val scrim: View
    private val sheet: LinearLayout
    private val headerTitle: TextView
    private val refreshBtn: TextView
    private val addMachineBtn: TextView
    private val closeBtn: TextView
    private val machineChipsRow: LinearLayout
    private val sessionsHeader: TextView
    private val sessionsContainer: LinearLayout
    private val themeAutoBtn: TextView
    private val themeDarkBtn: TextView
    private val themeLightBtn: TextView
    private val notifyToggleBtn: TextView
    private val headerDivider: View
    private val footerDivider: View

    private var bg = Color.parseColor("#0B0D12")
    private var surface = Color.parseColor("#131823")
    private var surfaceActive = Color.parseColor("#1A2232")
    private var border = Color.parseColor("#263042")
    private var textPrimary = Color.parseColor("#E6EBF4")
    private var textMuted = Color.parseColor("#7D879B")
    private var accent = Color.parseColor("#22D3EE")
    private var accentFg = Color.parseColor("#071318")
    private var okColor = Color.parseColor("#4ADE80")
    private var dangerColor = Color.parseColor("#F87171")

    init {
        visibility = GONE
        isClickable = true
        isFocusable = true

        scrim = View(context).apply {
            setBackgroundColor(Color.parseColor("#88000000"))
            setOnClickListener { close() }
        }
        addView(scrim, LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.MATCH_PARENT))

        val sheetWidth = min((resources.displayMetrics.widthPixels * 0.86f).roundToInt(), dp(360))
        sheet = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            elevation = dpF(8f)
            isClickable = true
        }
        addView(sheet, LayoutParams(sheetWidth, LayoutParams.MATCH_PARENT, Gravity.START))

        // Header
        val header = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(16), dp(14), dp(12), dp(12))
        }
        headerTitle = TextView(context).apply {
            text = "quartz"
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
        }
        refreshBtn = TextView(context).apply {
            text = "↻"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 17f)
            setPadding(dp(8), dp(4), dp(8), dp(4))
            setOnClickListener { refreshAllMachines() }
        }
        addMachineBtn = TextView(context).apply {
            text = "+ machine"
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setPadding(dp(10), dp(5), dp(10), dp(5))
            setOnClickListener {
                close()
                listener?.onAddMachine()
            }
        }
        closeBtn = TextView(context).apply {
            text = "✕"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
            setPadding(dp(10), dp(4), dp(6), dp(4))
            setOnClickListener { close() }
        }
        header.addView(headerTitle, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        header.addView(refreshBtn)
        header.addView(addMachineBtn)
        header.addView(closeBtn)
        sheet.addView(header)

        headerDivider = View(context)
        sheet.addView(headerDivider, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, dp(1)))

        // Machine chips rail
        val railScroll = HorizontalScrollView(context).apply {
            isHorizontalScrollBarEnabled = false
            setPadding(dp(14), dp(10), dp(14), dp(8))
            clipToPadding = false
        }
        machineChipsRow = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        railScroll.addView(machineChipsRow)
        sheet.addView(railScroll)

        // Sessions heading
        sessionsHeader = TextView(context).apply {
            text = "ACTIVE SESSIONS"
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            setPadding(dp(16), dp(4), dp(16), dp(6))
        }
        sheet.addView(sessionsHeader)

        // Scrollable sessions list
        val sessionsScroll = ScrollView(context)
        sessionsContainer = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(14), dp(2), dp(14), dp(14))
        }
        sessionsScroll.addView(sessionsContainer)
        sheet.addView(sessionsScroll, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f))

        // Compact footer: Theme segmented control + Notifications toggle
        footerDivider = View(context)
        sheet.addView(footerDivider, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, dp(1)))

        val footer = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(14), dp(10), dp(14), dp(12))
        }
        val themeGroup = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        themeAutoBtn = makeThemeBtn("auto", "system")
        themeDarkBtn = makeThemeBtn("dark", "dark")
        themeLightBtn = makeThemeBtn("light", "light")
        themeGroup.addView(themeAutoBtn)
        themeGroup.addView(themeDarkBtn, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { marginStart = dp(4) })
        themeGroup.addView(themeLightBtn, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { marginStart = dp(4) })

        notifyToggleBtn = TextView(context).apply {
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
            setPadding(dp(10), dp(6), dp(10), dp(6))
            setOnClickListener {
                val next = !Prefs.isNotificationsEnabled(context)
                Prefs.setNotificationsEnabled(context, next)
                refreshFooterStyles()
                listener?.onNotificationsToggled(next)
            }
        }
        footer.addView(themeGroup, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        footer.addView(notifyToggleBtn)
        sheet.addView(footer)

        applyTheme(dark = true)
    }

    fun isOpen(): Boolean = visibility == VISIBLE

    fun setActiveSession(machineId: String?, termId: String?) {
        activeMachineId = machineId
        activeTermId = termId
        if (isOpen()) renderSnapshots(lastSnapshots)
    }

    fun open() {
        visibility = VISIBLE
        refreshFooterStyles()
        refreshAllMachines()
    }

    fun close() {
        visibility = GONE
    }

    fun applyTheme(dark: Boolean) {
        isDarkTheme = dark
        if (dark) {
            bg = Color.parseColor("#0B0D12")
            surface = Color.parseColor("#131823")
            surfaceActive = Color.parseColor("#1A2232")
            border = Color.parseColor("#263042")
            textPrimary = Color.parseColor("#E6EBF4")
            textMuted = Color.parseColor("#7D879B")
            accent = Color.parseColor("#22D3EE")
            accentFg = Color.parseColor("#071318")
            okColor = Color.parseColor("#4ADE80")
            dangerColor = Color.parseColor("#F87171")
        } else {
            bg = Color.parseColor("#FAFAFA")
            surface = Color.parseColor("#F1F3F6")
            surfaceActive = Color.parseColor("#E5E9F0")
            border = Color.parseColor("#D5DAE3")
            textPrimary = Color.parseColor("#111827")
            textMuted = Color.parseColor("#6B7280")
            accent = Color.parseColor("#0891B2")
            accentFg = Color.parseColor("#FFFFFF")
            okColor = Color.parseColor("#16A34A")
            dangerColor = Color.parseColor("#DC2626")
        }

        sheet.setBackgroundColor(bg)
        headerTitle.setTextColor(textPrimary)
        refreshBtn.setTextColor(textMuted)
        closeBtn.setTextColor(textMuted)
        sessionsHeader.setTextColor(textMuted)
        headerDivider.setBackgroundColor(border)
        footerDivider.setBackgroundColor(border)
        addMachineBtn.setTextColor(accent)
        addMachineBtn.background = pillDrawable(surface, accent, 14f)

        refreshFooterStyles()
        if (lastSnapshots.isNotEmpty()) renderSnapshots(lastSnapshots)
    }

    fun refreshAllMachines() {
        val machines = Prefs.getMachines(context)
        if (machines.isEmpty()) {
            lastSnapshots = emptyList()
            renderSnapshots(emptyList())
            listener?.onSnapshotsUpdated(emptyList())
            return
        }

        // Render cached/skeleton state immediately while polling
        if (lastSnapshots.isEmpty()) {
            renderSnapshots(machines.map { MachineSnapshot(it, online = true, homeDir = "", terminals = emptyList()) })
        }

        Thread {
            val results = ConcurrentHashMap<String, MachineSnapshot>()
            val latch = CountDownLatch(machines.size)
            for (m in machines) {
                Thread {
                    try {
                        results[m.id] = fetchMachineSnapshot(m)
                    } catch (exc: Exception) {
                        results[m.id] = MachineSnapshot(
                            machine = m,
                            online = false,
                            homeDir = "",
                            terminals = emptyList(),
                            errorDetail = exc.javaClass.simpleName,
                        )
                    } finally {
                        latch.countDown()
                    }
                }.start()
            }
            latch.await(7, TimeUnit.SECONDS)
            val ordered = machines.map {
                results[it.id] ?: MachineSnapshot(it, false, "", emptyList(), errorDetail = "timeout")
            }
            mainHandler.post {
                lastSnapshots = ordered
                listener?.onSnapshotsUpdated(ordered)
                if (isOpen()) renderSnapshots(ordered)
            }
        }.start()
    }

    private fun fetchMachineSnapshot(machine: MachineProfile): MachineSnapshot {
        fun getJson(path: String): Pair<Int, JSONObject?> {
            val req = Request.Builder()
                .url("${machine.url}$path")
                .header("Connection", "close")
                .apply {
                    if (machine.token.isNotBlank()) header("Authorization", "Bearer ${machine.token}")
                }
                .build()
            pollClient.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return resp.code to null
                return resp.code to JSONObject(resp.body?.string().orEmpty())
            }
        }

        val (statusCode, termsJson) = getJson("/api/terminals")
        if (termsJson == null) {
            return MachineSnapshot(
                machine = machine,
                online = false,
                homeDir = "",
                terminals = emptyList(),
                errorDetail = "HTTP $statusCode",
            )
        }
        val infoJson = runCatching { getJson("/api/info").second }.getOrNull()
        val homeDir = infoJson?.optString("home").orEmpty()
        val arr = termsJson.optJSONArray("terminals")
        val list = mutableListOf<RemoteTerminal>()
        if (arr != null) {
            for (i in 0 until arr.length()) {
                val item = arr.optJSONObject(i) ?: continue
                if (!item.optBoolean("alive", false)) continue
                val id = item.optString("term_id")
                val cwd = item.optString("cwd")
                if (id.isNotBlank()) list.add(RemoteTerminal(termId = id, cwd = cwd, alive = true))
            }
        }
        return MachineSnapshot(machine = machine, online = true, homeDir = homeDir, terminals = list)
    }

    private fun renderSnapshots(snapshots: List<MachineSnapshot>) {
        val total = snapshots.sumOf { it.terminals.size }
        sessionsHeader.text = if (total > 0) "ACTIVE SESSIONS ($total)" else "ACTIVE SESSIONS"

        // Machine chips rail
        machineChipsRow.removeAllViews()
        if (snapshots.size > 1) {
            machineChipsRow.addView(
                makeMachineChip(
                    label = "all",
                    count = total,
                    dotColor = null,
                    selected = filterMachineId == null,
                ) {
                    filterMachineId = null
                    renderSnapshots(lastSnapshots)
                },
            )
        } else {
            filterMachineId = null
        }

        for (snap in snapshots) {
            val selected = filterMachineId == snap.machine.id ||
                (snapshots.size == 1 && snap.machine.id == activeMachineId)
            val chip = makeMachineChip(
                label = snap.machine.name,
                count = snap.terminals.size,
                dotColor = if (snap.online) okColor else textMuted,
                selected = selected,
            ) {
                filterMachineId = if (snapshots.size > 1 && filterMachineId == snap.machine.id) null else snap.machine.id
                renderSnapshots(lastSnapshots)
            }
            chip.setOnLongClickListener {
                close()
                listener?.onEditMachine(snap.machine)
                true
            }
            machineChipsRow.addView(chip)
        }

        // Grouped sessions list
        sessionsContainer.removeAllViews()
        val visibleSnaps = if (filterMachineId != null) {
            snapshots.filter { it.machine.id == filterMachineId }
        } else {
            snapshots
        }

        if (visibleSnaps.isEmpty()) {
            sessionsContainer.addView(
                TextView(context).apply {
                    text = "No machines configured yet. Tap + machine to scan a QR code."
                    typeface = Typeface.MONOSPACE
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
                    setTextColor(textMuted)
                    setPadding(dp(4), dp(12), dp(4), dp(12))
                },
            )
            return
        }

        for (snap in visibleSnaps) {
            // Machine group header
            val groupHeader = LinearLayout(context).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                setPadding(dp(2), dp(8), dp(2), dp(6))
            }
            val dot = View(context).apply {
                background = GradientDrawable().apply {
                    shape = GradientDrawable.OVAL
                    setColor(if (snap.online) okColor else textMuted)
                }
            }
            groupHeader.addView(dot, LinearLayout.LayoutParams(dp(7), dp(7)).apply { marginEnd = dp(7) })

            val mTitle = TextView(context).apply {
                text = snap.machine.name.uppercase()
                typeface = Typeface.MONOSPACE
                setTypeface(typeface, Typeface.BOLD)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
                setTextColor(textMuted)
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
            }
            groupHeader.addView(mTitle, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))

            val editBtn = TextView(context).apply {
                text = "edit"
                typeface = Typeface.MONOSPACE
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                setTextColor(textMuted)
                setPadding(dp(8), dp(4), dp(8), dp(4))
                setOnClickListener {
                    close()
                    listener?.onEditMachine(snap.machine)
                }
            }
            groupHeader.addView(editBtn)

            val newBtn = TextView(context).apply {
                text = "+ new"
                typeface = Typeface.MONOSPACE
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
                setTextColor(accent)
                setPadding(dp(9), dp(4), dp(9), dp(4))
                background = pillDrawable(surface, accent, 10f)
                setOnClickListener {
                    listener?.onOpenNewSession(snap.machine)
                }
            }
            groupHeader.addView(newBtn)
            sessionsContainer.addView(groupHeader)

            if (!snap.online) {
                val reason = snap.errorDetail?.let { " ($it)" }.orEmpty()
                sessionsContainer.addView(
                    TextView(context).apply {
                        text = "offline$reason · ${snap.machine.url}"
                        typeface = Typeface.MONOSPACE
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
                        setTextColor(textMuted)
                        setPadding(dp(12), dp(6), dp(8), dp(10))
                    },
                )
                continue
            }

            if (snap.terminals.isEmpty()) {
                sessionsContainer.addView(
                    TextView(context).apply {
                        text = "no active sessions — tap + new"
                        typeface = Typeface.MONOSPACE
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
                        setTextColor(textMuted)
                        setPadding(dp(12), dp(6), dp(8), dp(10))
                    },
                )
                continue
            }

            // Number concurrent sessions in the same folder (#1, #2, ...)
            val countsByCwd = snap.terminals.groupingBy { it.cwd }.eachCount()
            val seenByCwd = mutableMapOf<String, Int>()
            for (t in snap.terminals) {
                val idx = (seenByCwd[t.cwd] ?: 0) + 1
                seenByCwd[t.cwd] = idx
                val baseName = t.cwd.trimEnd('/').substringAfterLast('/').ifBlank { t.cwd }
                val label = if ((countsByCwd[t.cwd] ?: 0) > 1) "$baseName #$idx" else baseName
                val shortCwd = shortPath(t.cwd, snap.homeDir)
                val isCurrent = snap.machine.id == activeMachineId && t.termId == activeTermId
                sessionsContainer.addView(makeSessionCard(snap.machine, t, label, shortCwd, isCurrent))
            }
        }
    }

    private fun makeMachineChip(
        label: String,
        count: Int,
        dotColor: Int?,
        selected: Boolean,
        onClick: () -> Unit,
    ): LinearLayout {
        return LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(10), dp(6), dp(10), dp(6))
            background = pillDrawable(
                fill = if (selected) surfaceActive else surface,
                stroke = if (selected) accent else border,
                radiusDp = 16f,
            )
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { marginEnd = dp(6) }

            if (dotColor != null) {
                addView(
                    View(context).apply {
                        background = GradientDrawable().apply {
                            shape = GradientDrawable.OVAL
                            setColor(dotColor)
                        }
                    },
                    LinearLayout.LayoutParams(dp(6), dp(6)).apply { marginEnd = dp(6) },
                )
            }
            addView(TextView(context).apply {
                text = if (count > 0) "$label · $count" else label
                typeface = Typeface.MONOSPACE
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                setTextColor(if (selected) accent else textPrimary)
                maxLines = 1
            })
            setOnClickListener { onClick() }
        }
    }

    private fun makeSessionCard(
        machine: MachineProfile,
        term: RemoteTerminal,
        title: String,
        sub: String,
        isCurrent: Boolean,
    ): LinearLayout {
        val row = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = dp(6) }
        }

        val card = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            background = GradientDrawable().apply {
                shape = GradientDrawable.RECTANGLE
                cornerRadius = dpF(10f)
                setColor(if (isCurrent) surfaceActive else surface)
                if (isCurrent) setStroke(dp(1), accent)
            }
            setPadding(0, dp(9), dp(10), dp(9))
            setOnClickListener {
                close()
                listener?.onSelectSession(machine, term.termId)
            }
        }

        val bar = View(context).apply {
            background = GradientDrawable().apply {
                shape = GradientDrawable.RECTANGLE
                cornerRadius = dpF(2f)
                setColor(if (isCurrent) accent else Color.TRANSPARENT)
            }
        }
        card.addView(bar, LinearLayout.LayoutParams(dp(3), dp(28)).apply {
            marginStart = dp(4)
            marginEnd = dp(10)
        })

        val textCol = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
        textCol.addView(TextView(context).apply {
            text = title
            typeface = Typeface.MONOSPACE
            if (isCurrent) setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setTextColor(textPrimary)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        })
        textCol.addView(TextView(context).apply {
            text = sub
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            setTextColor(textMuted)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        })
        card.addView(textCol, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))

        val killBtn = TextView(context).apply {
            text = "×"
            gravity = Gravity.CENTER
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
            setTextColor(textMuted)
            background = pillDrawable(Color.TRANSPARENT, border, 8f)
            setOnClickListener { killTerminal(machine, term.termId) }
        }

        row.addView(card, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        row.addView(killBtn, LinearLayout.LayoutParams(dp(34), dp(34)).apply { marginStart = dp(6) })
        return row
    }

    private fun killTerminal(machine: MachineProfile, termId: String) {
        Thread {
            try {
                val req = Request.Builder()
                    .url("${machine.url}/api/terminals/$termId")
                    .delete()
                    .apply {
                        if (machine.token.isNotBlank()) header("Authorization", "Bearer ${machine.token}")
                    }
                    .build()
                pollClient.newCall(req).execute().close()
            } catch (_: Exception) {
            }
            mainHandler.post {
                listener?.onSessionClosed(machine, termId)
                refreshAllMachines()
            }
        }.start()
    }

    private fun makeThemeBtn(label: String, choice: String): TextView = TextView(context).apply {
        text = label
        typeface = Typeface.MONOSPACE
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
        setPadding(dp(9), dp(6), dp(9), dp(6))
        setOnClickListener {
            Prefs.setThemeChoice(context, choice)
            refreshFooterStyles()
            listener?.onThemeChoiceChanged(choice)
        }
    }

    private fun refreshFooterStyles() {
        val current = Prefs.getThemeChoice(context)
        fun style(tv: TextView, active: Boolean) {
            tv.setTextColor(if (active) accent else textMuted)
            tv.background = pillDrawable(
                fill = if (active) surfaceActive else surface,
                stroke = if (active) accent else border,
                radiusDp = 8f,
            )
        }
        style(themeAutoBtn, current == "system")
        style(themeDarkBtn, current == "dark")
        style(themeLightBtn, current == "light")

        val notifyOn = Prefs.isNotificationsEnabled(context)
        notifyToggleBtn.text = if (notifyOn) "alerts: on" else "alerts: off"
        notifyToggleBtn.setTextColor(if (notifyOn) okColor else textMuted)
        notifyToggleBtn.background = pillDrawable(surface, if (notifyOn) okColor else border, 8f)
    }

    private fun shortPath(p: String, home: String): String {
        if (home.isNotEmpty() && p == home) return "~"
        if (home.isNotEmpty() && p.startsWith("$home/")) return "~" + p.substring(home.length)
        return p
    }

    private fun pillDrawable(fill: Int, stroke: Int?, radiusDp: Float): GradientDrawable {
        return GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = dpF(radiusDp)
            setColor(fill)
            if (stroke != null) setStroke(dp(1), stroke)
        }
    }

    private fun dp(value: Int): Int =
        TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value.toFloat(), resources.displayMetrics)
            .roundToInt()

    private fun dpF(value: Float): Float =
        TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value, resources.displayMetrics)
}
