package dev.quartz.mobile

import android.content.Context
import android.content.res.ColorStateList
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.text.Editable
import android.text.TextUtils
import android.text.TextWatcher
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import okhttp3.ConnectionPool
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONObject
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicLong
import kotlin.math.roundToInt

/**
 * Full-screen Inbox + Spaces home hub.
 * - Inbox tab: instant "Jump to a terminal..." search + live sessions across all machines.
 * - Spaces tab: machines grouped with online/offline status and "+ New Session" actions.
 * - Top-right gear icon opens CentralSettingsActivity.
 */
class HomeHubView(context: Context) : LinearLayout(context) {

    interface Listener {
        fun onSelectSession(machine: MachineProfile, termId: String)
        fun onSessionClosed(machine: MachineProfile, termId: String)
        fun onOpenNewSession(machine: MachineProfile)
        fun onOpenSettings()
        fun onEditMachine(machine: MachineProfile)
        fun onSnapshotsUpdated(snapshots: List<MachineSnapshot>)
    }

    var listener: Listener? = null

    private var activeMachineId: String? = null
    private var activeTermId: String? = null
    private var currentTab: String = "inbox" // "inbox" | "spaces"
    private var searchQuery: String = ""
    private var isDarkTheme: Boolean = true
    private var lastSnapshots: List<MachineSnapshot> = emptyList()
    private val closingKeys: MutableSet<String> = ConcurrentHashMap.newKeySet()
    private val closedAtByKey = ConcurrentHashMap<String, Long>()
    private val machineFetchSeq = ConcurrentHashMap<String, AtomicLong>()

    private val mainHandler = Handler(Looper.getMainLooper())
    private val pollClient = OkHttpClient.Builder()
        .connectTimeout(2500, TimeUnit.MILLISECONDS)
        .readTimeout(4, TimeUnit.SECONDS)
        .retryOnConnectionFailure(false)
        .connectionPool(ConnectionPool(0, 1, TimeUnit.NANOSECONDS))
        .build()

    private val headerTitle: TextView
    private val syncBtn: ImageView
    private val settingsBtn: ImageView
    private val searchWrap: LinearLayout
    private val searchBox: LinearLayout
    private val searchIcon: ImageView
    private val searchInput: EditText
    private val listContainer: LinearLayout
    private val bottomDivider: View
    private val bottomBar: LinearLayout
    private val tabInboxBtn: LinearLayout
    private val tabInboxIconWrap: FrameLayout
    private val tabInboxIcon: ImageView
    private val tabInboxLabel: TextView
    private val tabSpacesBtn: LinearLayout
    private val tabSpacesIconWrap: FrameLayout
    private val tabSpacesIcon: ImageView
    private val tabSpacesLabel: TextView

    private var bg = Color.parseColor("#0C0E11")
    private var surface = Color.parseColor("#151920")
    private var surface2 = Color.parseColor("#1C212B")
    private var border = Color.parseColor("#252B36")
    private var fg = Color.parseColor("#E4E7EC")
    private var muted = Color.parseColor("#8B93A1")
    private var accent = Color.parseColor("#2DD4BF")
    private var accentFg = Color.parseColor("#051816")
    private var accentSoft = Color.parseColor("#222DD4BF")
    private var okColor = Color.parseColor("#34D399")

    init {
        orientation = VERTICAL
        visibility = GONE
        isClickable = true
        isFocusable = true

        // Top Bar: Bold "Inbox" / "Spaces" + [sync] [settings gear]
        val header = LinearLayout(context).apply {
            orientation = HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(18), dp(14), dp(14), dp(10))
        }
        headerTitle = TextView(context).apply {
            text = "Inbox"
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 21f)
        }
        syncBtn = ImageView(context).apply {
            setImageResource(R.drawable.ic_dir_sync)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
            setPadding(dp(8), dp(8), dp(8), dp(8))
            contentDescription = "Refresh"
            setOnClickListener { refreshAllMachines() }
        }
        settingsBtn = ImageView(context).apply {
            setImageResource(R.drawable.ic_settings)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
            setPadding(dp(8), dp(8), dp(8), dp(8))
            contentDescription = "Settings"
            setOnClickListener { listener?.onOpenSettings() }
        }
        header.addView(headerTitle, LayoutParams(0, LayoutParams.WRAP_CONTENT, 1f))
        header.addView(syncBtn, LayoutParams(dp(36), dp(36)))
        header.addView(settingsBtn, LayoutParams(dp(36), dp(36)).apply { marginStart = dp(4) })
        addView(header)

        // Search Bar ("Jump to a terminal...")
        searchWrap = LinearLayout(context).apply {
            orientation = VERTICAL
            setPadding(dp(16), dp(2), dp(16), dp(10))
        }
        searchBox = LinearLayout(context).apply {
            orientation = HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(12), dp(0), dp(12), dp(0))
        }
        searchIcon = ImageView(context).apply {
            setImageResource(R.drawable.ic_dir_search)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
        }
        searchInput = EditText(context).apply {
            hint = "Jump to a terminal…"
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            maxLines = 1
            isSingleLine = true
            background = null
            setPadding(dp(10), dp(10), dp(4), dp(10))
            addTextChangedListener(object : TextWatcher {
                override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) {}
                override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) {
                    searchQuery = s?.toString().orEmpty().trim()
                    renderCurrentTab()
                }
                override fun afterTextChanged(s: Editable?) {}
            })
        }
        searchBox.addView(searchIcon, LayoutParams(dp(15), dp(15)))
        searchBox.addView(searchInput, LayoutParams(0, LayoutParams.WRAP_CONTENT, 1f))
        searchWrap.addView(searchBox, LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT))
        addView(searchWrap)

        // Scrollable Body
        val scroll = ScrollView(context)
        listContainer = LinearLayout(context).apply {
            orientation = VERTICAL
            setPadding(dp(16), dp(4), dp(16), dp(20))
        }
        scroll.addView(listContainer)
        addView(scroll, LayoutParams(LayoutParams.MATCH_PARENT, 0, 1f))

        // Bottom 2-Tab Navigation Bar: Inbox | Spaces
        bottomDivider = View(context)
        addView(bottomDivider, LayoutParams(LayoutParams.MATCH_PARENT, dp(1)))

        bottomBar = LinearLayout(context).apply {
            orientation = HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(16), dp(8), dp(16), dp(10))
        }

        tabInboxIcon = ImageView(context).apply {
            setImageResource(R.drawable.ic_inbox)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
        }
        tabInboxIconWrap = FrameLayout(context).apply {
            addView(tabInboxIcon, FrameLayout.LayoutParams(dp(18), dp(18), Gravity.CENTER))
        }
        tabInboxLabel = TextView(context).apply {
            text = "Inbox"
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            gravity = Gravity.CENTER
            setPadding(0, dp(3), 0, 0)
        }
        tabInboxBtn = LinearLayout(context).apply {
            orientation = VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            addView(tabInboxIconWrap, LayoutParams(dp(48), dp(28)))
            addView(tabInboxLabel)
            setOnClickListener { switchTab("inbox") }
        }

        tabSpacesIcon = ImageView(context).apply {
            setImageResource(R.drawable.ic_spaces)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
        }
        tabSpacesIconWrap = FrameLayout(context).apply {
            addView(tabSpacesIcon, FrameLayout.LayoutParams(dp(18), dp(18), Gravity.CENTER))
        }
        tabSpacesLabel = TextView(context).apply {
            text = "Spaces"
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            gravity = Gravity.CENTER
            setPadding(0, dp(3), 0, 0)
        }
        tabSpacesBtn = LinearLayout(context).apply {
            orientation = VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            addView(tabSpacesIconWrap, LayoutParams(dp(48), dp(28)))
            addView(tabSpacesLabel)
            setOnClickListener { switchTab("spaces") }
        }

        bottomBar.addView(tabInboxBtn, LayoutParams(0, LayoutParams.WRAP_CONTENT, 1f))
        bottomBar.addView(tabSpacesBtn, LayoutParams(0, LayoutParams.WRAP_CONTENT, 1f))
        addView(bottomBar)

        applyTheme(dark = true)
    }

    fun isOpen(): Boolean = visibility == VISIBLE

    fun setActiveSession(machineId: String?, termId: String?) {
        activeMachineId = machineId
        activeTermId = termId
        if (isOpen()) renderCurrentTab()
    }

    fun open(tab: String = currentTab) {
        currentTab = tab
        visibility = VISIBLE
        updateTabStyles()
        renderCurrentTab()
        refreshAllMachines()
    }

    fun close() {
        visibility = GONE
    }

    private fun switchTab(tab: String) {
        currentTab = tab
        updateTabStyles()
        renderCurrentTab()
    }

    fun applyTheme(dark: Boolean) {
        isDarkTheme = dark
        if (dark) {
            bg = Color.parseColor("#0C0E11")
            surface = Color.parseColor("#151920")
            surface2 = Color.parseColor("#1C212B")
            border = Color.parseColor("#252B36")
            fg = Color.parseColor("#E4E7EC")
            muted = Color.parseColor("#8B93A1")
            accent = Color.parseColor("#2DD4BF")
            accentFg = Color.parseColor("#051816")
            accentSoft = Color.parseColor("#222DD4BF")
            okColor = Color.parseColor("#34D399")
        } else {
            bg = Color.parseColor("#F7F7F5")
            surface = Color.parseColor("#FFFFFF")
            surface2 = Color.parseColor("#EEEFE9")
            border = Color.parseColor("#D2D4CC")
            fg = Color.parseColor("#141619")
            muted = Color.parseColor("#555B65")
            accent = Color.parseColor("#0A7E8C")
            accentFg = Color.parseColor("#FFFFFF")
            accentSoft = Color.parseColor("#1A0A7E8C")
            okColor = Color.parseColor("#157A3C")
        }

        setBackgroundColor(bg)
        headerTitle.setTextColor(fg)
        syncBtn.imageTintList = ColorStateList.valueOf(muted)
        settingsBtn.imageTintList = ColorStateList.valueOf(fg)
        searchBox.background = sharpBox(surface, border, 6f)
        searchIcon.imageTintList = ColorStateList.valueOf(muted)
        searchInput.setTextColor(fg)
        searchInput.setHintTextColor(muted)
        bottomDivider.setBackgroundColor(border)
        bottomBar.setBackgroundColor(bg)

        updateTabStyles()
        if (lastSnapshots.isNotEmpty() || isOpen()) renderCurrentTab()
    }

    private fun updateTabStyles() {
        val isInbox = currentTab == "inbox"
        headerTitle.text = if (isInbox) "Inbox" else "Spaces"
        searchWrap.visibility = if (isInbox) VISIBLE else GONE

        tabInboxIconWrap.background = if (isInbox) sharpBox(accentSoft, null, 4f) else null
        tabInboxIcon.imageTintList = ColorStateList.valueOf(if (isInbox) accent else muted)
        tabInboxLabel.setTextColor(if (isInbox) accent else muted)
        tabInboxLabel.setTypeface(Typeface.MONOSPACE, if (isInbox) Typeface.BOLD else Typeface.NORMAL)

        tabSpacesIconWrap.background = if (!isInbox) sharpBox(accentSoft, null, 4f) else null
        tabSpacesIcon.imageTintList = ColorStateList.valueOf(if (!isInbox) accent else muted)
        tabSpacesLabel.setTextColor(if (!isInbox) accent else muted)
        tabSpacesLabel.setTypeface(Typeface.MONOSPACE, if (!isInbox) Typeface.BOLD else Typeface.NORMAL)
    }

    fun addTerminalOptimistically(machine: MachineProfile, term: RemoteTerminal) {
        val key = sessionKey(machine.id, term.termId)
        closingKeys.remove(key)
        closedAtByKey.remove(key)
        val base = reconciledSnapshots(Prefs.getMachines(context))
        val updated = base.map { snap ->
            if (snap.machine.id != machine.id) {
                snap
            } else {
                val existing = snap.terminals.filterNot { it.termId == term.termId }
                snap.copy(online = true, terminals = existing + term)
            }
        }
        lastSnapshots = updated
        listener?.onSnapshotsUpdated(updated)
        if (isOpen()) renderCurrentTab()
    }

    fun onRemoteTerminalExited(machine: MachineProfile, termId: String) {
        val key = sessionKey(machine.id, termId)
        closedAtByKey[key] = SystemClock.elapsedRealtime()
        removeTerminalOptimistically(machine.id, termId)
        refreshSingleMachine(machine)
    }

    private fun reconciledSnapshots(machines: List<MachineProfile>): List<MachineSnapshot> {
        val byId = lastSnapshots.associateBy { it.machine.id }
        return machines.map { m ->
            val prev = byId[m.id]
            prev?.copy(machine = m) ?: MachineSnapshot(m, online = true, homeDir = "", terminals = emptyList())
        }
    }

    fun refreshAllMachines() {
        val machines = Prefs.getMachines(context)
        if (machines.isEmpty()) {
            lastSnapshots = emptyList()
            if (isOpen()) renderCurrentTab()
            listener?.onSnapshotsUpdated(emptyList())
            return
        }

        lastSnapshots = reconciledSnapshots(machines)
        if (isOpen()) renderCurrentTab()

        for (m in machines) {
            fetchAndApplyMachine(m)
        }
    }

    private fun isSuppressedTerminal(machineId: String, termId: String, fetchStartedAt: Long): Boolean {
        val key = sessionKey(machineId, termId)
        if (closingKeys.contains(key)) return true
        val closedAt = closedAtByKey[key] ?: return false
        val ageMs = SystemClock.elapsedRealtime() - closedAt
        if (ageMs > 10_000L) {
            closedAtByKey.remove(key, closedAt)
            return false
        }
        return fetchStartedAt <= closedAt || ageMs < 3_500L
    }

    private fun fetchAndApplyMachine(machine: MachineProfile) {
        val seq = machineFetchSeq.computeIfAbsent(machine.id) { AtomicLong(0L) }.incrementAndGet()
        val fetchStartedAt = SystemClock.elapsedRealtime()
        Thread {
            val snap = try {
                fetchMachineSnapshot(machine)
            } catch (exc: Exception) {
                MachineSnapshot(
                    machine = machine,
                    online = false,
                    homeDir = "",
                    terminals = emptyList(),
                    errorDetail = exc.javaClass.simpleName,
                )
            }
            mainHandler.post {
                val latestSeq = machineFetchSeq[machine.id]?.get() ?: seq
                if (seq < latestSeq) return@post
                val filteredSnap = snap.copy(
                    terminals = snap.terminals.filterNot { isSuppressedTerminal(machine.id, it.termId, fetchStartedAt) },
                )
                val base = reconciledSnapshots(Prefs.getMachines(context))
                val updated = base.map { if (it.machine.id == machine.id) filteredSnap else it }
                lastSnapshots = updated
                listener?.onSnapshotsUpdated(updated)
                if (isOpen()) renderCurrentTab()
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
            return MachineSnapshot(machine, false, "", emptyList(), errorDetail = "HTTP $statusCode")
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
                if (id.isBlank() || closingKeys.contains(sessionKey(machine.id, id))) continue
                val rawTitle = if (item.isNull("title")) "" else item.optString("title", "")
                val rawSessionId = if (item.isNull("session_id")) "" else item.optString("session_id", "")
                list.add(
                    RemoteTerminal(
                        termId = id,
                        cwd = cwd,
                        alive = true,
                        title = rawTitle.trim().takeIf { it.isNotEmpty() },
                        sessionId = rawSessionId.trim().takeIf { it.isNotEmpty() },
                    ),
                )
            }
        }
        return MachineSnapshot(machine, true, homeDir, list)
    }

    private fun renderCurrentTab() {
        listContainer.removeAllViews()
        if (currentTab == "inbox") renderInbox() else renderSpaces()
    }

    private fun renderInbox() {
        val q = searchQuery.lowercase()
        data class Item(
            val machine: MachineProfile,
            val term: RemoteTerminal,
            val title: String,
            val shortCwd: String,
            val isCurrent: Boolean,
        )

        val items = mutableListOf<Item>()
        for (snap in lastSnapshots) {
            if (!snap.online) continue
            val unnamedCountsByCwd = snap.terminals
                .filter { it.title.isNullOrBlank() }
                .groupingBy { it.cwd }
                .eachCount()
            val seenUnnamedByCwd = mutableMapOf<String, Int>()
            for (t in snap.terminals) {
                val label = resolveTerminalTitle(t, unnamedCountsByCwd, seenUnnamedByCwd)
                val shortCwd = shortPath(t.cwd, snap.homeDir)
                if (
                    q.isNotEmpty() &&
                    !label.lowercase().contains(q) &&
                    !shortCwd.lowercase().contains(q) &&
                    !snap.machine.name.lowercase().contains(q) &&
                    !(t.sessionId?.lowercase()?.contains(q) == true)
                ) {
                    continue
                }
                val isCurrent = snap.machine.id == activeMachineId && t.termId == activeTermId
                items.add(Item(snap.machine, t, label, shortCwd, isCurrent))
            }
        }

        if (items.isEmpty()) {
            val onlineMachine = lastSnapshots.firstOrNull { it.online }?.machine
            listContainer.addView(
                TextView(context).apply {
                    text = if (q.isNotEmpty()) "No matching terminals" else "No active terminals"
                    typeface = Typeface.MONOSPACE
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                    setTextColor(muted)
                    gravity = Gravity.CENTER
                    setPadding(0, dp(36), 0, dp(14))
                },
            )
            if (q.isEmpty() && onlineMachine != null) {
                val newBtn = TextView(context).apply {
                    text = "+ New Session"
                    typeface = Typeface.MONOSPACE
                    setTypeface(typeface, Typeface.BOLD)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
                    setTextColor(accentFg)
                    gravity = Gravity.CENTER
                    setPadding(dp(18), dp(10), dp(18), dp(10))
                    background = sharpBox(accent, accent, 4f)
                    setOnClickListener { listener?.onOpenNewSession(onlineMachine) }
                }
                listContainer.addView(
                    newBtn,
                    LayoutParams(LayoutParams.WRAP_CONTENT, LayoutParams.WRAP_CONTENT).apply {
                        gravity = Gravity.CENTER_HORIZONTAL
                    },
                )
            }
            return
        }

        listContainer.addView(
            TextView(context).apply {
                text = "ACTIVE (${items.size})"
                typeface = Typeface.MONOSPACE
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 10.5f)
                setTextColor(muted)
                setPadding(dp(2), dp(4), dp(2), dp(8))
            },
        )

        for (it in items) {
            listContainer.addView(makeInboxCard(it.machine, it.term, it.title, it.shortCwd, it.isCurrent))
        }
    }

    private fun renderSpaces() {
        if (lastSnapshots.isEmpty()) {
            listContainer.addView(
                TextView(context).apply {
                    text = "No machines configured yet."
                    typeface = Typeface.MONOSPACE
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                    setTextColor(muted)
                    setPadding(dp(4), dp(24), dp(4), dp(12))
                },
            )
            return
        }

        for (snap in lastSnapshots) {
            val groupHead = LinearLayout(context).apply {
                orientation = HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                setPadding(dp(2), dp(10), dp(2), dp(6))
            }
            val sq = View(context).apply {
                background = GradientDrawable().apply {
                    shape = GradientDrawable.RECTANGLE
                    cornerRadius = dpF(1.5f)
                    setColor(if (snap.online) okColor else Color.TRANSPARENT)
                    if (!snap.online) setStroke(dp(1), muted)
                }
            }
            groupHead.addView(sq, LayoutParams(dp(7), dp(7)).apply { marginEnd = dp(8) })
            groupHead.addView(
                TextView(context).apply {
                    text = "${snap.machine.name.uppercase()} · ${snap.terminals.size}"
                    typeface = Typeface.MONOSPACE
                    setTypeface(typeface, Typeface.BOLD)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
                    setTextColor(muted)
                },
                LayoutParams(0, LayoutParams.WRAP_CONTENT, 1f),
            )

            val editBtn = ImageView(context).apply {
                setImageResource(R.drawable.ic_dir_edit)
                imageTintList = ColorStateList.valueOf(muted)
                scaleType = ImageView.ScaleType.CENTER_INSIDE
                setPadding(dp(6), dp(6), dp(6), dp(6))
                background = sharpBox(Color.TRANSPARENT, border, 4f)
                contentDescription = "Edit ${snap.machine.name}"
                setOnClickListener { listener?.onEditMachine(snap.machine) }
            }
            groupHead.addView(editBtn, LayoutParams(dp(28), dp(28)).apply { marginEnd = dp(5) })

            val addBtn = ImageView(context).apply {
                setImageResource(R.drawable.ic_dir_plus)
                imageTintList = ColorStateList.valueOf(accent)
                scaleType = ImageView.ScaleType.CENTER_INSIDE
                setPadding(dp(6), dp(6), dp(6), dp(6))
                background = sharpBox(surface, accent, 4f)
                contentDescription = "New session on ${snap.machine.name}"
                setOnClickListener { listener?.onOpenNewSession(snap.machine) }
            }
            groupHead.addView(addBtn, LayoutParams(dp(28), dp(28)))
            listContainer.addView(groupHead)

            if (!snap.online) {
                val cleanHost = snap.machine.url.removePrefix("http://").removePrefix("https://")
                listContainer.addView(
                    TextView(context).apply {
                        text = "offline · $cleanHost"
                        typeface = Typeface.MONOSPACE
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
                        setTextColor(muted)
                        setPadding(dp(10), dp(4), dp(8), dp(10))
                    },
                )
                continue
            }

            if (snap.terminals.isEmpty()) {
                listContainer.addView(
                    TextView(context).apply {
                        text = "no active sessions"
                        typeface = Typeface.MONOSPACE
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
                        setTextColor(muted)
                        setPadding(dp(10), dp(4), dp(8), dp(10))
                    },
                )
                continue
            }

            val unnamedCountsByCwd = snap.terminals
                .filter { it.title.isNullOrBlank() }
                .groupingBy { it.cwd }
                .eachCount()
            val seenUnnamedByCwd = mutableMapOf<String, Int>()
            for (t in snap.terminals) {
                val label = resolveTerminalTitle(t, unnamedCountsByCwd, seenUnnamedByCwd)
                val shortCwd = shortPath(t.cwd, snap.homeDir)
                val isCurrent = snap.machine.id == activeMachineId && t.termId == activeTermId
                listContainer.addView(makeInboxCard(snap.machine, t, label, shortCwd, isCurrent))
            }
        }
    }

    private fun makeInboxCard(
        machine: MachineProfile,
        term: RemoteTerminal,
        title: String,
        shortCwd: String,
        isCurrent: Boolean,
    ): LinearLayout {
        val card = LinearLayout(context).apply {
            orientation = HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(11), dp(10), dp(10), dp(10))
            background = sharpBox(
                fill = if (isCurrent) surface2 else surface,
                stroke = if (isCurrent) accent else border,
                radiusDp = 6f,
            )
            layoutParams = LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT).apply {
                bottomMargin = dp(8)
            }
            setOnClickListener {
                close()
                listener?.onSelectSession(machine, term.termId)
            }
        }

        // Sharp 4dp Monogram Avatar (like Herdr's "U" badge)
        val letter = title.firstOrNull { it.isLetterOrDigit() }?.uppercaseChar()?.toString() ?: "Q"
        val avatar = TextView(context).apply {
            text = letter
            gravity = Gravity.CENTER
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            setTextColor(if (isCurrent) accentFg else accent)
            background = sharpBox(if (isCurrent) accent else accentSoft, null, 4f)
        }
        card.addView(avatar, LayoutParams(dp(34), dp(34)).apply { marginEnd = dp(11) })

        val col = LinearLayout(context).apply { orientation = VERTICAL }
        col.addView(TextView(context).apply {
            text = title
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
            setTextColor(fg)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        })
        col.addView(TextView(context).apply {
            text = "${machine.name} · $shortCwd"
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            setTextColor(muted)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        })
        card.addView(col, LayoutParams(0, LayoutParams.WRAP_CONTENT, 1f))

        if (isCurrent) {
            val dot = View(context).apply {
                background = GradientDrawable().apply {
                    shape = GradientDrawable.RECTANGLE
                    cornerRadius = dpF(1.5f)
                    setColor(accent)
                }
            }
            card.addView(dot, LayoutParams(dp(6), dp(6)).apply { marginEnd = dp(8) })
        }

        val closeBtn = ImageView(context).apply {
            setImageResource(R.drawable.ic_dir_close)
            imageTintList = ColorStateList.valueOf(muted)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
            setPadding(dp(7), dp(7), dp(7), dp(7))
            contentDescription = "Close session"
            setOnClickListener { btn -> killTerminal(machine, term.termId, card, btn) }
        }
        card.addView(closeBtn, LayoutParams(dp(28), dp(28)))
        return card
    }

    private fun sessionKey(machineId: String, termId: String): String = "$machineId:$termId"

    private fun resolveTerminalTitle(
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

    private fun removeTerminalOptimistically(machineId: String, termId: String) {
        val updated = lastSnapshots.map { snap ->
            if (snap.machine.id != machineId) {
                snap
            } else {
                snap.copy(terminals = snap.terminals.filterNot { it.termId == termId })
            }
        }
        lastSnapshots = updated
        listener?.onSnapshotsUpdated(updated)
        if (isOpen()) renderCurrentTab()
    }

    private fun refreshSingleMachine(machine: MachineProfile) {
        fetchAndApplyMachine(machine)
    }

    private fun killTerminal(machine: MachineProfile, termId: String, card: View, closeBtn: View) {
        val key = sessionKey(machine.id, termId)
        if (!closingKeys.add(key)) return
        closedAtByKey[key] = SystemClock.elapsedRealtime()

        card.isEnabled = false
        card.isClickable = false
        closeBtn.isEnabled = false
        closeBtn.isClickable = false

        card.animate()
            .alpha(0f)
            .translationX(dpF(36f))
            .scaleY(0.92f)
            .setDuration(180L)
            .withEndAction {
                removeTerminalOptimistically(machine.id, termId)
                listener?.onSessionClosed(machine, termId)
            }
            .start()

        Thread {
            var ok = false
            try {
                val req = Request.Builder()
                    .url("${machine.url}/api/terminals/$termId")
                    .delete()
                    .apply {
                        if (machine.token.isNotBlank()) header("Authorization", "Bearer ${machine.token}")
                    }
                    .build()
                pollClient.newCall(req).execute().use { resp ->
                    ok = resp.isSuccessful || resp.code == 404
                }
            } catch (_: Exception) {
                ok = false
            }
            mainHandler.post {
                closingKeys.remove(key)
                if (!ok) {
                    closedAtByKey.remove(key)
                    Toast.makeText(context, "Failed to close session", Toast.LENGTH_SHORT).show()
                } else {
                    closedAtByKey[key] = SystemClock.elapsedRealtime()
                }
                refreshSingleMachine(machine)
            }
        }.start()
    }

    private fun shortPath(p: String, home: String): String {
        if (home.isNotEmpty() && p == home) return "~"
        if (home.isNotEmpty() && p.startsWith("$home/")) return "~" + p.substring(home.length)
        return p
    }

    private fun sharpBox(fill: Int, stroke: Int?, radiusDp: Float): GradientDrawable {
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
