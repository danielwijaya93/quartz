package dev.quartz.mobile

import android.content.Context
import android.content.res.ColorStateList
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.os.Handler
import android.os.Looper
import android.text.Editable
import android.text.TextUtils
import android.text.TextWatcher
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.HorizontalScrollView
import android.widget.ImageView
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
    val title: String? = null,
    val sessionId: String? = null,
)

data class MachineSnapshot(
    val machine: MachineProfile,
    val online: Boolean,
    val homeDir: String,
    val terminals: List<RemoteTerminal>,
    val errorDetail: String? = null,
)

/**
 * Icon-first Multi-Machine Session Directory overlay.
 * Scales cleanly to 20-50+ sessions with instant search filtering,
 * machine tabs, 1-tap Pin-to-Rail, and bulk Close Idle.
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
        fun onPinsChanged()
    }

    var listener: Listener? = null

    private var activeMachineId: String? = null
    private var activeTermId: String? = null
    private var filterMachineId: String? = null
    private var searchQuery: String = ""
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
    private val header: LinearLayout
    private val headerTitle: TextView
    private val refreshBtn: ImageView
    private val addMachineBtn: ImageView
    private val closeBtn: ImageView
    private val searchBox: LinearLayout
    private val searchIcon: ImageView
    private val searchInput: EditText
    private val machineChipsRow: LinearLayout
    private val sessionsContainer: LinearLayout
    private val footer: LinearLayout
    private val themeAutoBtn: ImageView
    private val themeDarkBtn: ImageView
    private val themeLightBtn: ImageView
    private val notifyToggleBtn: ImageView
    private val headerDivider: View
    private val footerDivider: View

    private var bg = Color.parseColor("#0C0E11")
    private var railBg = Color.parseColor("#111419")
    private var surface = Color.parseColor("#151920")
    private var surfaceActive = Color.parseColor("#1C212B")
    private var border = Color.parseColor("#252B36")
    private var textPrimary = Color.parseColor("#E4E7EC")
    private var textMuted = Color.parseColor("#8B93A1")
    private var accent = Color.parseColor("#2DD4BF")
    private var accentFg = Color.parseColor("#051816")
    private var okColor = Color.parseColor("#34D399")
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
            isClickable = true
        }
        addView(sheet, LayoutParams(sheetWidth, LayoutParams.MATCH_PARENT, Gravity.START))

        // Header: "quartz" + [sync] [+ host] [close] icons
        header = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(14), dp(10), dp(10), dp(10))
        }
        headerTitle = TextView(context).apply {
            text = "quartz"
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
        }
        refreshBtn = makeIconSquare(R.drawable.ic_dir_sync, "Sync machines") { refreshAllMachines() }
        addMachineBtn = makeIconSquare(R.drawable.ic_dir_add_host, "Add host") {
            close()
            listener?.onAddMachine()
        }
        closeBtn = makeIconSquare(R.drawable.ic_dir_close, "Close") { close() }

        header.addView(headerTitle, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        header.addView(refreshBtn, LinearLayout.LayoutParams(dp(30), dp(30)))
        header.addView(addMachineBtn, LinearLayout.LayoutParams(dp(30), dp(30)).apply { marginStart = dp(5) })
        header.addView(closeBtn, LinearLayout.LayoutParams(dp(30), dp(30)).apply { marginStart = dp(5) })
        sheet.addView(header)

        headerDivider = View(context)
        sheet.addView(headerDivider, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, dp(1)))

        // Compact Search Bar with icon
        val searchWrap = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(12), dp(10), dp(12), dp(4))
        }
        searchBox = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(9), dp(0), dp(9), dp(0))
        }
        searchIcon = ImageView(context).apply {
            setImageResource(R.drawable.ic_dir_search)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
        }
        searchInput = EditText(context).apply {
            hint = "Filter…"
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            maxLines = 1
            isSingleLine = true
            background = null
            setPadding(dp(8), dp(7), dp(4), dp(7))
            addTextChangedListener(object : TextWatcher {
                override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) {}
                override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) {
                    searchQuery = s?.toString().orEmpty().trim()
                    renderSnapshots(lastSnapshots)
                }
                override fun afterTextChanged(s: Editable?) {}
            })
        }
        searchBox.addView(searchIcon, LinearLayout.LayoutParams(dp(14), dp(14)))
        searchBox.addView(searchInput, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        searchWrap.addView(searchBox, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT))
        sheet.addView(searchWrap)

        // Machine filter tabs
        val railScroll = HorizontalScrollView(context).apply {
            isHorizontalScrollBarEnabled = false
            setPadding(dp(12), dp(6), dp(12), dp(6))
            clipToPadding = false
        }
        machineChipsRow = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        railScroll.addView(machineChipsRow)
        sheet.addView(railScroll)

        // Scrollable sessions list (redundant heading removed)
        val sessionsScroll = ScrollView(context)
        sessionsContainer = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(12), dp(2), dp(12), dp(14))
        }
        sessionsScroll.addView(sessionsContainer)
        sheet.addView(sessionsScroll, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f))

        // Icon-first footer: [auto | dark | light] icons + [bell] icon
        footerDivider = View(context)
        sheet.addView(footerDivider, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, dp(1)))

        footer = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(12), dp(8), dp(12), dp(10))
        }
        val themeGroup = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        themeAutoBtn = makeThemeIconBtn(R.drawable.ic_rail_theme, "Auto theme", "system")
        themeDarkBtn = makeThemeIconBtn(R.drawable.ic_dir_moon, "Dark theme", "dark")
        themeLightBtn = makeThemeIconBtn(R.drawable.ic_dir_sun, "Light theme", "light")
        themeGroup.addView(themeAutoBtn, LinearLayout.LayoutParams(dp(34), dp(30)))
        themeGroup.addView(themeDarkBtn, LinearLayout.LayoutParams(dp(34), dp(30)).apply { marginStart = dp(4) })
        themeGroup.addView(themeLightBtn, LinearLayout.LayoutParams(dp(34), dp(30)).apply { marginStart = dp(4) })

        notifyToggleBtn = ImageView(context).apply {
            scaleType = ImageView.ScaleType.CENTER_INSIDE
            setPadding(dp(7), dp(6), dp(7), dp(6))
            contentDescription = "Toggle alerts"
            setOnClickListener {
                val next = !Prefs.isNotificationsEnabled(context)
                Prefs.setNotificationsEnabled(context, next)
                refreshFooterStyles()
                listener?.onNotificationsToggled(next)
            }
        }
        footer.addView(themeGroup, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        footer.addView(notifyToggleBtn, LinearLayout.LayoutParams(dp(34), dp(30)))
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
            bg = Color.parseColor("#0C0E11")
            railBg = Color.parseColor("#111419")
            surface = Color.parseColor("#151920")
            surfaceActive = Color.parseColor("#1C212B")
            border = Color.parseColor("#252B36")
            textPrimary = Color.parseColor("#E4E7EC")
            textMuted = Color.parseColor("#8B93A1")
            accent = Color.parseColor("#2DD4BF")
            accentFg = Color.parseColor("#051816")
            okColor = Color.parseColor("#34D399")
            dangerColor = Color.parseColor("#F87171")
        } else {
            bg = Color.parseColor("#F7F7F5")
            railBg = Color.parseColor("#EEEFE9")
            surface = Color.parseColor("#FFFFFF")
            surfaceActive = Color.parseColor("#E5E6DF")
            border = Color.parseColor("#D2D4CC")
            textPrimary = Color.parseColor("#141619")
            textMuted = Color.parseColor("#555B65")
            accent = Color.parseColor("#0A7E8C")
            accentFg = Color.parseColor("#FFFFFF")
            okColor = Color.parseColor("#157A3C")
            dangerColor = Color.parseColor("#C62828")
        }

        sheet.setBackgroundColor(bg)
        header.setBackgroundColor(railBg)
        footer.setBackgroundColor(railBg)
        headerTitle.setTextColor(textPrimary)
        headerDivider.setBackgroundColor(border)
        footerDivider.setBackgroundColor(border)

        refreshBtn.imageTintList = ColorStateList.valueOf(textMuted)
        refreshBtn.background = sharpDrawable(surface, border, 4f)

        addMachineBtn.imageTintList = ColorStateList.valueOf(accentFg)
        addMachineBtn.background = sharpDrawable(accent, accent, 4f)

        closeBtn.imageTintList = ColorStateList.valueOf(textMuted)
        closeBtn.background = sharpDrawable(Color.TRANSPARENT, null, 4f)

        searchBox.background = sharpDrawable(surface, border, 4f)
        searchIcon.imageTintList = ColorStateList.valueOf(textMuted)
        searchInput.setTextColor(textPrimary)
        searchInput.setHintTextColor(textMuted)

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
        val pinned = Prefs.getPinnedSessions(context)
        val q = searchQuery.lowercase()

        // Machine filter tabs
        machineChipsRow.removeAllViews()
        if (snapshots.size > 1) {
            machineChipsRow.addView(
                makeMachineTab(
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
            val chip = makeMachineTab(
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
                    text = "No hosts"
                    typeface = Typeface.MONOSPACE
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                    setTextColor(textMuted)
                    setPadding(dp(4), dp(12), dp(4), dp(12))
                },
            )
            return
        }

        for (snap in visibleSnaps) {
            val matchingTerms = if (q.isEmpty()) {
                snap.terminals
            } else {
                snap.terminals.filter {
                    snap.machine.name.lowercase().contains(q) ||
                        it.cwd.lowercase().contains(q) ||
                        shortPath(it.cwd, snap.homeDir).lowercase().contains(q)
                }
            }
            if (q.isNotEmpty() && matchingTerms.isEmpty() && !snap.machine.name.lowercase().contains(q)) {
                continue
            }

            // Machine group header with icon actions
            val groupHeader = LinearLayout(context).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                setPadding(dp(2), dp(8), dp(2), dp(6))
            }
            val sq = View(context).apply {
                background = GradientDrawable().apply {
                    shape = GradientDrawable.RECTANGLE
                    cornerRadius = dpF(1f)
                    setColor(if (snap.online) okColor else Color.TRANSPARENT)
                    if (!snap.online) setStroke(dp(1), textMuted)
                }
            }
            groupHeader.addView(sq, LinearLayout.LayoutParams(dp(6), dp(6)).apply { marginEnd = dp(7) })

            val mTitle = TextView(context).apply {
                text = "${snap.machine.name.uppercase()} · ${snap.terminals.size}"
                typeface = Typeface.MONOSPACE
                setTypeface(typeface, Typeface.BOLD)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                setTextColor(textMuted)
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
            }
            groupHeader.addView(mTitle, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))

            val prunable = snap.terminals.filter { t ->
                val isCurrent = snap.machine.id == activeMachineId && t.termId == activeTermId
                !isCurrent && !pinned.contains(Prefs.pinKey(snap.machine.id, t.termId))
            }
            if (snap.online && prunable.size >= 2) {
                val closeIdleBtn = TextView(context).apply {
                    text = "×${prunable.size}"
                    typeface = Typeface.MONOSPACE
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 10.5f)
                    setTextColor(textMuted)
                    setPadding(dp(6), dp(3), dp(6), dp(3))
                    background = sharpDrawable(surface, border, 3f)
                    contentDescription = "Close ${prunable.size} idle sessions"
                    setOnClickListener { killMany(snap.machine, prunable.map { it.termId }) }
                }
                groupHeader.addView(
                    closeIdleBtn,
                    LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT)
                        .apply { marginEnd = dp(4) },
                )
            }

            val editBtn = makeIconSquare(R.drawable.ic_dir_edit, "Edit ${snap.machine.name}") {
                close()
                listener?.onEditMachine(snap.machine)
            }.apply {
                imageTintList = ColorStateList.valueOf(textMuted)
                background = sharpDrawable(Color.TRANSPARENT, border, 4f)
            }
            groupHeader.addView(editBtn, LinearLayout.LayoutParams(dp(26), dp(26)).apply { marginEnd = dp(4) })

            val newBtn = makeIconSquare(R.drawable.ic_dir_plus, "New session on ${snap.machine.name}") {
                listener?.onOpenNewSession(snap.machine)
            }.apply {
                imageTintList = ColorStateList.valueOf(accent)
                background = sharpDrawable(surface, accent, 4f)
            }
            groupHeader.addView(newBtn, LinearLayout.LayoutParams(dp(26), dp(26)))
            sessionsContainer.addView(groupHeader)

            if (!snap.online) {
                val cleanHost = snap.machine.url.removePrefix("http://").removePrefix("https://")
                sessionsContainer.addView(
                    TextView(context).apply {
                        text = "offline · $cleanHost"
                        typeface = Typeface.MONOSPACE
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                        setTextColor(textMuted)
                        setPadding(dp(10), dp(2), dp(8), dp(8))
                    },
                )
                continue
            }

            if (matchingTerms.isEmpty()) {
                sessionsContainer.addView(
                    TextView(context).apply {
                        text = if (q.isNotEmpty()) "no match" else "empty"
                        typeface = Typeface.MONOSPACE
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                        setTextColor(textMuted)
                        setPadding(dp(10), dp(2), dp(8), dp(8))
                    },
                )
                continue
            }

            val countsByCwd = matchingTerms.groupingBy { it.cwd }.eachCount()
            val seenByCwd = mutableMapOf<String, Int>()
            for (t in matchingTerms) {
                val idx = (seenByCwd[t.cwd] ?: 0) + 1
                seenByCwd[t.cwd] = idx
                val baseName = t.cwd.trimEnd('/').substringAfterLast('/').ifBlank { t.cwd }
                val label = if ((countsByCwd[t.cwd] ?: 0) > 1) "$baseName #$idx" else baseName
                val shortCwd = shortPath(t.cwd, snap.homeDir)
                val isCurrent = snap.machine.id == activeMachineId && t.termId == activeTermId
                val isPinned = pinned.contains(Prefs.pinKey(snap.machine.id, t.termId))
                sessionsContainer.addView(makeSessionRow(snap.machine, t, label, shortCwd, isCurrent, isPinned))
            }
        }
    }

    private fun makeMachineTab(
        label: String,
        count: Int,
        dotColor: Int?,
        selected: Boolean,
        onClick: () -> Unit,
    ): LinearLayout {
        return LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(9), dp(5), dp(9), dp(5))
            background = sharpDrawable(
                fill = if (selected) surfaceActive else surface,
                stroke = if (selected) accent else border,
                radiusDp = 4f,
            )
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { marginEnd = dp(5) }

            if (dotColor != null) {
                addView(
                    View(context).apply {
                        background = GradientDrawable().apply {
                            shape = GradientDrawable.RECTANGLE
                            cornerRadius = dpF(1f)
                            setColor(dotColor)
                        }
                    },
                    LinearLayout.LayoutParams(dp(5), dp(5)).apply { marginEnd = dp(6) },
                )
            }
            addView(TextView(context).apply {
                text = if (count > 0) "$label · $count" else label
                typeface = Typeface.MONOSPACE
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
                setTextColor(if (selected) accent else textPrimary)
                maxLines = 1
            })
            setOnClickListener { onClick() }
        }
    }

    private fun makeSessionRow(
        machine: MachineProfile,
        term: RemoteTerminal,
        title: String,
        sub: String,
        isCurrent: Boolean,
        isPinned: Boolean,
    ): LinearLayout {
        val row = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = dp(4) }
        }

        val card = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            background = sharpDrawable(
                fill = if (isCurrent) surfaceActive else surface,
                stroke = if (isCurrent) accent else border,
                radiusDp = 4f,
            )
            setPadding(dp(9), dp(7), dp(8), dp(7))
            setOnClickListener {
                close()
                listener?.onSelectSession(machine, term.termId)
            }
        }

        val textCol = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
        textCol.addView(TextView(context).apply {
            text = title
            typeface = Typeface.MONOSPACE
            if (isCurrent) setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
            setTextColor(textPrimary)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        })
        textCol.addView(TextView(context).apply {
            text = sub
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 10.5f)
            setTextColor(textMuted)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        })
        card.addView(textCol, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))

        val pinBtn = makeIconSquare(
            if (isPinned) R.drawable.ic_dir_pin_filled else R.drawable.ic_dir_pin,
            if (isPinned) "Unpin" else "Pin to rail",
        ) {
            Prefs.togglePinnedSession(context, machine.id, term.termId)
            renderSnapshots(lastSnapshots)
            listener?.onPinsChanged()
        }.apply {
            imageTintList = ColorStateList.valueOf(if (isPinned) accent else textMuted)
            background = sharpDrawable(
                fill = if (isPinned) bg else Color.TRANSPARENT,
                stroke = if (isPinned) accent else border,
                radiusDp = 4f,
            )
        }

        val killBtn = makeIconSquare(R.drawable.ic_dir_close, "Close session") {
            killTerminal(machine, term.termId)
        }.apply {
            imageTintList = ColorStateList.valueOf(textMuted)
            background = sharpDrawable(Color.TRANSPARENT, border, 4f)
        }

        row.addView(card, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        row.addView(pinBtn, LinearLayout.LayoutParams(dp(30), dp(30)).apply { marginStart = dp(4) })
        row.addView(killBtn, LinearLayout.LayoutParams(dp(30), dp(30)).apply { marginStart = dp(4) })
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

    private fun killMany(machine: MachineProfile, termIds: List<String>) {
        Thread {
            for (tid in termIds) {
                try {
                    val req = Request.Builder()
                        .url("${machine.url}/api/terminals/$tid")
                        .delete()
                        .apply {
                            if (machine.token.isNotBlank()) header("Authorization", "Bearer ${machine.token}")
                        }
                        .build()
                    pollClient.newCall(req).execute().close()
                } catch (_: Exception) {
                }
            }
            mainHandler.post {
                for (tid in termIds) listener?.onSessionClosed(machine, tid)
                refreshAllMachines()
            }
        }.start()
    }

    private fun makeIconSquare(resId: Int, desc: String, onClick: () -> Unit): ImageView {
        return ImageView(context).apply {
            setImageResource(resId)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
            setPadding(dp(7), dp(7), dp(7), dp(7))
            contentDescription = desc
            setOnClickListener { onClick() }
        }
    }

    private fun makeThemeIconBtn(resId: Int, desc: String, choice: String): ImageView {
        return ImageView(context).apply {
            setImageResource(resId)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
            setPadding(dp(8), dp(6), dp(8), dp(6))
            contentDescription = desc
            setOnClickListener {
                Prefs.setThemeChoice(context, choice)
                refreshFooterStyles()
                listener?.onThemeChoiceChanged(choice)
            }
        }
    }

    private fun refreshFooterStyles() {
        val current = Prefs.getThemeChoice(context)
        fun style(iv: ImageView, active: Boolean) {
            iv.imageTintList = ColorStateList.valueOf(if (active) accentFg else textMuted)
            iv.background = sharpDrawable(
                fill = if (active) accent else surface,
                stroke = if (active) accent else border,
                radiusDp = 4f,
            )
        }
        style(themeAutoBtn, current == "system")
        style(themeDarkBtn, current == "dark")
        style(themeLightBtn, current == "light")

        val notifyOn = Prefs.isNotificationsEnabled(context)
        notifyToggleBtn.setImageResource(if (notifyOn) R.drawable.ic_dir_bell else R.drawable.ic_dir_bell_off)
        notifyToggleBtn.imageTintList = ColorStateList.valueOf(if (notifyOn) okColor else textMuted)
        notifyToggleBtn.background = sharpDrawable(surface, if (notifyOn) okColor else border, 4f)
    }

    private fun shortPath(p: String, home: String): String {
        if (home.isNotEmpty() && p == home) return "~"
        if (home.isNotEmpty() && p.startsWith("$home/")) return "~" + p.substring(home.length)
        return p
    }

    private fun sharpDrawable(fill: Int, stroke: Int?, radiusDp: Float): GradientDrawable {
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
