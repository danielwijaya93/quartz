package dev.quartz.mobile

import android.animation.Animator
import android.animation.AnimatorListenerAdapter
import android.animation.AnimatorSet
import android.animation.ObjectAnimator
import android.animation.ValueAnimator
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
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import org.json.JSONObject
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicLong
import kotlin.math.abs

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

    companion object {
        // Fallback reconcile poll while HomeHub is visible; SSE already pushes
        // real-time terminal_status updates and online transitions trigger immediate fetches.
        private const val HUB_POLL_INTERVAL_MS = 15_000L
    }

    private var activeMachineId: String? = null
    private var activeTermId: String? = null
    private var currentTab: String = "inbox" // "inbox" | "spaces"
    private var searchQuery: String = ""
    private var isDarkTheme: Boolean = true
    private var lastSnapshots: List<MachineSnapshot> = emptyList()
    private val closingKeys: MutableSet<String> = ConcurrentHashMap.newKeySet()
    private val closedAtByKey = ConcurrentHashMap<String, Long>()
    private val dismissingKeys: MutableSet<String> = ConcurrentHashMap.newKeySet()
    private val dismissedAtByKey = ConcurrentHashMap<String, Long>()
    // User dismiss/close intent recorded while a machine was unreachable,
    // persisted so it survives restart and is replayed on the next successful fetch.
    private val pendingCloseKeys: MutableSet<String> = ConcurrentHashMap.newKeySet()
    private val pendingDismissUpdatedAt = ConcurrentHashMap<String, Double>()
    private var pendingLoaded = false
    private val replayInFlightKeys: MutableSet<String> = ConcurrentHashMap.newKeySet()
    private var knownCacheLoaded: Map<String, CachedMachineTerminals>? = null
    private val machineFetchSeq = ConcurrentHashMap<String, AtomicLong>()

    private val mainHandler = Handler(Looper.getMainLooper())

    private var hubPollRunning = false
    private val hubPollRunnable = object : Runnable {
        override fun run() {
            if (!isOpen()) {
                hubPollRunning = false
                return
            }
            refreshAllMachines()
            mainHandler.postDelayed(this, HUB_POLL_INTERVAL_MS)
        }
    }

    private val statusListener = MachineStatusMonitor.StatusListener { machineId, status ->
        onMonitorStatusChanged(machineId, status)
    }
    private val terminalStatusListener = MachineStatusMonitor.TerminalStatusListener { machineId, payload ->
        onTerminalStatusEvent(machineId, payload)
    }

    private val activePulseAnimators = mutableListOf<AnimatorSet>()
    private val headerTitle: TextView
    private val settingsBtn: ImageView
    private val searchWrap: LinearLayout
    private val searchBox: LinearLayout
    private val searchIcon: ImageView
    private val searchInput: EditText
    private val listContainer: LinearLayout
    private val legendDivider: View
    private val legendBar: LinearLayout
    private val legendWorkingDot: View
    private val legendDoneDot: View
    private val legendErrorDot: View
    private val legendOffDot: View
    private val legendLabels = mutableListOf<TextView>()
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
    private var workingColor = Color.parseColor("#FBBF24")
    private var dangerColor = Color.parseColor("#F87171")

    init {
        orientation = VERTICAL
        visibility = GONE
        isClickable = true
        isFocusable = true

        // Top Bar: Bold "Inbox" / "Spaces" + [settings gear]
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
        settingsBtn = ImageView(context).apply {
            setImageResource(R.drawable.ic_settings)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
            setPadding(dp(8), dp(8), dp(8), dp(8))
            contentDescription = "Settings"
            setOnClickListener { listener?.onOpenSettings() }
        }
        header.addView(headerTitle, LayoutParams(0, LayoutParams.WRAP_CONTENT, 1f))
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

        // Subtle status legend bar
        legendDivider = View(context)
        addView(legendDivider, LayoutParams(LayoutParams.MATCH_PARENT, dp(1)))

        legendWorkingDot = View(context)
        legendDoneDot = View(context)
        legendErrorDot = View(context)
        legendOffDot = View(context)
        legendBar = LinearLayout(context).apply {
            orientation = HORIZONTAL
            gravity = Gravity.CENTER
            setPadding(dp(12), dp(7), dp(12), dp(7))
            fun addLegendItem(dot: View, label: String, addGap: Boolean) {
                val item = LinearLayout(context).apply {
                    orientation = HORIZONTAL
                    gravity = Gravity.CENTER_VERTICAL
                    addView(dot, LayoutParams(dp(6), dp(6)).apply { marginEnd = dp(5) })
                    val tv = TextView(context).apply {
                        text = label
                        typeface = Typeface.MONOSPACE
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 10f)
                    }
                    legendLabels.add(tv)
                    addView(tv)
                }
                addView(
                    item,
                    LayoutParams(LayoutParams.WRAP_CONTENT, LayoutParams.WRAP_CONTENT).apply {
                        if (addGap) marginEnd = dp(16)
                    },
                )
            }
            addLegendItem(legendWorkingDot, "working", addGap = true)
            addLegendItem(legendDoneDot, "done", addGap = true)
            addLegendItem(legendErrorDot, "error", addGap = true)
            addLegendItem(legendOffDot, "off", addGap = false)
        }
        addView(legendBar, LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT))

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
        if (!hubPollRunning) {
            hubPollRunning = true
            mainHandler.postDelayed(hubPollRunnable, HUB_POLL_INTERVAL_MS)
        }
    }

    fun close() {
        visibility = GONE
        hubPollRunning = false
        mainHandler.removeCallbacks(hubPollRunnable)
        cancelPulseAnimators()
    }

    override fun onDetachedFromWindow() {
        cancelPulseAnimators()
        super.onDetachedFromWindow()
    }

    private fun cancelPulseAnimators() {
        for (anim in activePulseAnimators) {
            anim.cancel()
        }
        activePulseAnimators.clear()
    }

    /** Call from Activity onResume so SSE status updates dots and polling resumes when hub is open. */
    fun attachMonitor() {
        MachineStatusMonitor.addStatusListener(statusListener)
        MachineStatusMonitor.addTerminalStatusListener(terminalStatusListener)
        syncMonitorStatusesOnAttach()
        if (isOpen() && !hubPollRunning) {
            hubPollRunning = true
            mainHandler.postDelayed(hubPollRunnable, HUB_POLL_INTERVAL_MS)
        }
    }

    /**
     * Reconcile cached snapshots immediately against MachineStatusMonitor when
     * re-attaching (e.g. returning from Settings or background), catching any
     * ONLINE/OFFLINE transitions that occurred while detached.
     */
    private fun syncMonitorStatusesOnAttach() {
        val machines = Prefs.getMachines(context)
        if (machines.isEmpty()) return
        val prevOnlineIds = lastSnapshots.filter { it.online }.map { it.machine.id }.toSet()
        val reconciled = reconciledSnapshots(machines)
        val changed = reconciled != lastSnapshots
        lastSnapshots = reconciled
        if (changed) {
            updateTabStyles()
            listener?.onSnapshotsUpdated(reconciled)
        }
        if (isOpen()) renderCurrentTab()
        for (snap in reconciled) {
            if (snap.online && snap.machine.id !in prevOnlineIds) {
                fetchAndApplyMachine(snap.machine)
            }
        }
    }

    /** Call from Activity onPause/onDestroy so zero polling runs in the background. */
    fun detachMonitor() {
        MachineStatusMonitor.removeStatusListener(statusListener)
        MachineStatusMonitor.removeTerminalStatusListener(terminalStatusListener)
        hubPollRunning = false
        mainHandler.removeCallbacks(hubPollRunnable)
    }

    fun inboxCount(): Int = lastSnapshots.sumOf { snap ->
        snap.terminals.count { it.inInbox }
    }

    private fun onTerminalStatusEvent(machineId: String, payload: JSONObject) {
        val termId = payload.optString("term_id", "").ifBlank { return }
        ensurePendingLoaded()
        val alive = payload.optBoolean("alive", true)
        val parsed = if (alive) RemoteTerminal.fromJson(payload, requireAlive = false) else null

        var found = false
        val updated = lastSnapshots.map { snap ->
            if (snap.machine.id != machineId) {
                snap
            } else if (!alive) {
                found = true
                clearPendingForKey(sessionKey(machineId, termId))
                snap.copy(terminals = snap.terminals.filterNot { it.termId == termId })
            } else if (parsed != null) {
                val idx = snap.terminals.indexOfFirst { it.termId == termId }
                if (idx >= 0) {
                    found = true
                    val prev = snap.terminals[idx]
                    val effectiveStatusUpdatedAt = if (parsed.statusUpdatedAt <= 0.0) prev.statusUpdatedAt else parsed.statusUpdatedAt
                    val pendingDismissTs = pendingDismissUpdatedAt[sessionKey(machineId, termId)]
                    val pendingDismissMatches = pendingDismissTs != null && abs(effectiveStatusUpdatedAt - pendingDismissTs) <= 0.001
                    if (pendingDismissTs != null && !pendingDismissMatches) {
                        // A newer terminal event supersedes the offline dismissal.
                        clearPendingForKey(sessionKey(machineId, termId))
                    }
                    val nextTerm = prev.copy(
                        cwd = parsed.cwd.ifBlank { prev.cwd },
                        title = parsed.title,
                        sessionId = parsed.sessionId ?: prev.sessionId,
                        status = parsed.status.ifEmpty { prev.status },
                        statusMessage = parsed.statusMessage,
                        statusUpdatedAt = effectiveStatusUpdatedAt,
                        inInbox = parsed.inInbox && !pendingDismissMatches && !isSuppressedDismiss(machineId, termId, SystemClock.elapsedRealtime()),
                    )
                    val nextList = snap.terminals.toMutableList()
                    nextList[idx] = nextTerm
                    snap.copy(online = true, status = MachineStatus.ONLINE, terminals = nextList)
                } else {
                    snap
                }
            } else {
                snap
            }
        }
        if (found) {
            val changed = updated != lastSnapshots
            lastSnapshots = updated
            if (changed) {
                persistLastKnownIfChanged()
                updateTabStyles()
                listener?.onSnapshotsUpdated(updated)
                if (isOpen()) renderCurrentTab()
            }
        } else if (alive) {
            val machine = Prefs.getMachineById(context, machineId)
            if (machine != null) fetchAndApplyMachine(machine)
        }
    }

    private fun onMonitorStatusChanged(machineId: String, status: MachineStatus) {
        val nextSnapshots = if (lastSnapshots.any { it.machine.id == machineId }) {
            lastSnapshots.map { snap ->
                if (snap.machine.id != machineId) {
                    snap
                } else {
                    // Retention: disconnect changes connectivity only, never the session list.
                    snap.copy(
                        online = status == MachineStatus.ONLINE,
                        status = status,
                    )
                }
            }
        } else {
            if (Prefs.getMachineById(context, machineId) == null) return
            reconciledSnapshots(Prefs.getMachines(context)).map {
                if (it.machine.id == machineId) {
                    it.copy(online = status == MachineStatus.ONLINE, status = status)
                } else {
                    it
                }
            }
        }
        val changed = nextSnapshots != lastSnapshots
        lastSnapshots = nextSnapshots
        if (changed) {
            listener?.onSnapshotsUpdated(lastSnapshots)
            if (isOpen()) renderCurrentTab()
        }
        if (status == MachineStatus.ONLINE) {
            val machine = Prefs.getMachineById(context, machineId)
            if (machine != null) fetchAndApplyMachine(machine)
        }
    }

    private fun switchTab(tab: String) {
        currentTab = tab
        updateTabStyles()
        renderCurrentTab()
    }

    fun applyTheme(dark: Boolean) {
        isDarkTheme = dark
        val p = QuartzTheme.palette(context, dark)
        bg = p.bg
        surface = p.surface
        surface2 = p.surface2
        border = p.border
        fg = p.fg
        muted = p.muted
        accent = p.accent
        accentFg = p.accentFg
        accentSoft = p.accentSoft
        okColor = p.ok
        workingColor = p.working
        dangerColor = p.danger

        setBackgroundColor(bg)
        headerTitle.setTextColor(fg)
        settingsBtn.imageTintList = ColorStateList.valueOf(fg)
        searchBox.background = sharpBox(surface, border, 6f)
        searchIcon.imageTintList = ColorStateList.valueOf(muted)
        searchInput.setTextColor(fg)
        searchInput.setHintTextColor(muted)
        legendDivider.setBackgroundColor(border)
        legendBar.setBackgroundColor(bg)
        legendWorkingDot.background = sharpBox(workingColor, null, 1.5f)
        legendDoneDot.background = sharpBox(okColor, null, 1.5f)
        legendErrorDot.background = sharpBox(dangerColor, null, 1.5f)
        legendOffDot.background = sharpBox(Color.TRANSPARENT, muted, 1.5f)
        for (tv in legendLabels) tv.setTextColor(muted)
        bottomDivider.setBackgroundColor(border)
        bottomBar.setBackgroundColor(bg)

        updateTabStyles()
        if (lastSnapshots.isNotEmpty() || isOpen()) renderCurrentTab()
    }

    private fun updateTabStyles() {
        val isInbox = currentTab == "inbox"
        val pending = inboxCount()
        headerTitle.text = if (isInbox) "Inbox" else "Spaces"
        searchWrap.visibility = if (isInbox) VISIBLE else GONE

        tabInboxLabel.text = if (pending > 0) "Inbox · $pending" else "Inbox"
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
                snap.copy(online = true, status = MachineStatus.ONLINE, terminals = existing + term)
            }
        }
        lastSnapshots = updated
        persistLastKnownIfChanged()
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
            val monitorStatus = MachineStatusMonitor.statusOf(m.id)
            if (prev != null) {
                prev.copy(
                    machine = m,
                    status = monitorStatus,
                    online = monitorStatus == MachineStatus.ONLINE,
                )
            } else {
                val cached = knownCache()[m.id]
                MachineSnapshot(
                    machine = m,
                    online = monitorStatus == MachineStatus.ONLINE,
                    status = monitorStatus,
                    homeDir = cached?.homeDir.orEmpty(),
                    terminals = cached?.terminals.orEmpty(),
                )
            }
        }
    }

    fun refreshAllMachines() {
        val machines = Prefs.getMachines(context)
        if (machines.isEmpty()) {
            val changed = lastSnapshots.isNotEmpty()
            lastSnapshots = emptyList()
            if (changed) {
                if (isOpen()) renderCurrentTab()
                listener?.onSnapshotsUpdated(emptyList())
            }
            return
        }

        val reconciled = reconciledSnapshots(machines)
        val changed = reconciled != lastSnapshots
        lastSnapshots = reconciled
        if (changed && isOpen()) renderCurrentTab()

        for (m in machines) {
            if (MachineStatusMonitor.statusOf(m.id) == MachineStatus.OFFLINE) continue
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

    private fun isSuppressedDismiss(machineId: String, termId: String, fetchStartedAt: Long): Boolean {
        val key = sessionKey(machineId, termId)
        if (dismissingKeys.contains(key)) return true
        val dismissedAt = dismissedAtByKey[key] ?: return false
        val ageMs = SystemClock.elapsedRealtime() - dismissedAt
        if (ageMs > 10_000L) {
            dismissedAtByKey.remove(key, dismissedAt)
            return false
        }
        return fetchStartedAt <= dismissedAt || ageMs < 3_500L
    }

    private fun ensurePendingLoaded() {
        if (pendingLoaded) return
        pendingLoaded = true
        pendingCloseKeys.addAll(Prefs.getPendingClose(context))
        pendingDismissUpdatedAt.putAll(Prefs.getPendingDismiss(context))
    }

    private fun savePendingClose() {
        Prefs.savePendingClose(context, pendingCloseKeys.toSet())
    }

    private fun savePendingDismiss() {
        Prefs.savePendingDismiss(context, pendingDismissUpdatedAt.toMap())
    }

    private fun clearPendingForKey(key: String) {
        var changed = false
        if (pendingCloseKeys.remove(key)) changed = true
        if (pendingDismissUpdatedAt.remove(key) != null) changed = true
        if (!changed) return
        savePendingClose()
        savePendingDismiss()
    }

    private fun applyPendingMerge(merged: MergedTerminals) {
        if (pendingCloseKeys != merged.pendingCloseKeys) {
            pendingCloseKeys.clear()
            pendingCloseKeys.addAll(merged.pendingCloseKeys)
            savePendingClose()
        }
        if (pendingDismissUpdatedAt != merged.pendingDismissUpdatedAt) {
            pendingDismissUpdatedAt.clear()
            pendingDismissUpdatedAt.putAll(merged.pendingDismissUpdatedAt)
            savePendingDismiss()
        }
    }

    private fun knownCache(): Map<String, CachedMachineTerminals> {
        knownCacheLoaded?.let { return it }
        val loaded = Prefs.getLastKnownTerminals(context)
        knownCacheLoaded = loaded
        return loaded
    }

    /** Persist the retained snapshot, but only when it actually changed (polls stay write-free). */
    private fun persistLastKnownIfChanged() {
        val current = lastSnapshots.associate {
            it.machine.id to CachedMachineTerminals(homeDir = it.homeDir, terminals = it.terminals)
        }
        if (current == knownCache()) return
        knownCacheLoaded = current
        Prefs.saveLastKnownTerminals(context, current)
    }

    private fun isMachineOnline(machineId: String): Boolean =
        MachineStatusMonitor.isOnline(machineId)

    /** Replay offline-recorded dismiss/close intent after a successful fetch. One attempt per key at a time. */
    private fun replayPendingForMachine(machine: MachineProfile) {
        ensurePendingLoaded()
        val prefix = "${machine.id}:"
        pendingCloseKeys.filter { it.startsWith(prefix) }.forEach { key ->
            val termId = key.substringAfter(':')
            if (!replayInFlightKeys.add(key)) return@forEach
            QuartzHttp.ioExecutor.execute {
                val ok = QuartzApiClient.deleteTerminal(QuartzHttp.pollClient, machine, termId)
                mainHandler.post {
                    replayInFlightKeys.remove(key)
                    if (ok) {
                        if (pendingCloseKeys.remove(key)) savePendingClose()
                        closedAtByKey[key] = SystemClock.elapsedRealtime()
                    }
                }
            }
        }
        pendingDismissUpdatedAt.keys.filter { it.startsWith(prefix) }.forEach { key ->
            val termId = key.substringAfter(':')
            if (!replayInFlightKeys.add(key)) return@forEach
            QuartzHttp.ioExecutor.execute {
                val ok = QuartzApiClient.dismissFromInbox(QuartzHttp.pollClient, machine, termId)
                mainHandler.post {
                    replayInFlightKeys.remove(key)
                    if (ok) {
                        if (pendingDismissUpdatedAt.remove(key) != null) savePendingDismiss()
                        dismissedAtByKey[key] = SystemClock.elapsedRealtime()
                    }
                }
            }
        }
    }

    private fun fetchAndApplyMachine(machine: MachineProfile) {
        val seq = machineFetchSeq.computeIfAbsent(machine.id) { AtomicLong(0L) }.incrementAndGet()
        val fetchStartedAt = SystemClock.elapsedRealtime()
        val cachedHome = lastSnapshots.firstOrNull { it.machine.id == machine.id }?.homeDir.orEmpty()
            .ifBlank { knownCache()[machine.id]?.homeDir.orEmpty() }
        QuartzHttp.ioExecutor.execute {
            val snap = try {
                QuartzApiClient.fetchMachineSnapshot(
                    client = QuartzHttp.pollClient,
                    machine = machine,
                    excludedKeys = closingKeys,
                    knownHomeDir = cachedHome,
                )
            } catch (exc: Exception) {
                MachineSnapshot(
                    machine = machine,
                    online = false,
                    status = MachineStatus.OFFLINE,
                    homeDir = "",
                    terminals = emptyList(),
                    errorDetail = exc.javaClass.simpleName,
                )
            }
            mainHandler.post {
                val latestSeq = machineFetchSeq[machine.id]?.get() ?: seq
                if (seq < latestSeq) return@post
                val base = reconciledSnapshots(Prefs.getMachines(context))
                if (!snap.online) {
                    // Single source of truth: MachineStatusMonitor owns connectivity status.
                    // A failed poll retains the last known terminals without overriding online state.
                    return@post
                }
                ensurePendingLoaded()
                val prevHome = base.firstOrNull { it.machine.id == machine.id }?.homeDir.orEmpty()
                val suppressed = snap.terminals
                    .filterNot { isSuppressedTerminal(machine.id, it.termId, fetchStartedAt) }
                    .map { t ->
                        if (t.inInbox && isSuppressedDismiss(machine.id, t.termId, fetchStartedAt)) {
                            t.copy(inInbox = false)
                        } else {
                            t
                        }
                    }
                val merged = QuartzFormat.mergeFetchedTerminals(
                    fetched = suppressed,
                    machineId = machine.id,
                    pendingCloseKeys = pendingCloseKeys.toSet(),
                    pendingDismissUpdatedAt = pendingDismissUpdatedAt.toMap(),
                )
                applyPendingMerge(merged)
                val filteredSnap = snap.copy(
                    homeDir = snap.homeDir.ifBlank { prevHome },
                    terminals = merged.terminals,
                )
                val updated = base.map { if (it.machine.id == machine.id) filteredSnap else it }
                val changed = updated != lastSnapshots
                lastSnapshots = updated
                if (changed) {
                    persistLastKnownIfChanged()
                    updateTabStyles()
                    listener?.onSnapshotsUpdated(updated)
                    if (isOpen()) renderCurrentTab()
                }
                replayPendingForMachine(machine)
            }
        }
    }

    private fun renderCurrentTab() {
        cancelPulseAnimators()
        listContainer.removeAllViews()
        if (currentTab == "inbox") renderInbox() else renderSpaces()
    }

    private fun renderInbox() {
        val q = searchQuery.lowercase()
        val isSearching = q.isNotEmpty()
        data class Item(
            val machine: MachineProfile,
            val term: RemoteTerminal,
            val title: String,
            val shortCwd: String,
            val isCurrent: Boolean,
            val status: MachineStatus,
        )

        val items = mutableListOf<Item>()
        var totalLive = 0
        for (snap in lastSnapshots) {
            val machineStatus = MachineStatusMonitor.statusOf(snap.machine.id)
            totalLive += snap.terminals.size
            val unnamedCountsByCwd = snap.terminals
                .filter { it.title.isNullOrBlank() }
                .groupingBy { it.cwd }
                .eachCount()
            val seenUnnamedByCwd = mutableMapOf<String, Int>()
            for (t in snap.terminals) {
                val label = resolveTerminalTitle(t, unnamedCountsByCwd, seenUnnamedByCwd)
                val shortCwd = shortPath(t.cwd, snap.homeDir)
                if (!isSearching && !t.inInbox) continue
                if (
                    isSearching &&
                    !label.lowercase().contains(q) &&
                    !shortCwd.lowercase().contains(q) &&
                    !snap.machine.name.lowercase().contains(q) &&
                    !(t.sessionId?.lowercase()?.contains(q) == true)
                ) {
                    continue
                }
                val isCurrent = snap.machine.id == activeMachineId && t.termId == activeTermId
                items.add(Item(snap.machine, t, label, shortCwd, isCurrent, machineStatus))
            }
        }

        if (!isSearching) {
            items.sortByDescending { it.term.statusUpdatedAt }
        }

        if (items.isEmpty()) {
            val onlineMachines = lastSnapshots
                .filter { MachineStatusMonitor.isOnline(it.machine.id) }
                .map { it.machine }
            val onlineMachine = onlineMachines.firstOrNull { it.id == activeMachineId }
                ?: onlineMachines.firstOrNull()
            listContainer.addView(
                TextView(context).apply {
                    text = if (isSearching) "No matching terminals" else "All caught up"
                    typeface = Typeface.MONOSPACE
                    setTypeface(typeface, Typeface.BOLD)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
                    setTextColor(fg)
                    gravity = Gravity.CENTER
                    setPadding(0, dp(40), 0, dp(6))
                },
            )
            if (!isSearching) {
                listContainer.addView(
                    TextView(context).apply {
                        text = if (totalLive > 0) {
                            "Finished sessions appear here · $totalLive running in Spaces"
                        } else {
                            "Finished sessions appear here"
                        }
                        typeface = Typeface.MONOSPACE
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
                        setTextColor(muted)
                        gravity = Gravity.CENTER
                        setPadding(dp(12), 0, dp(12), dp(18))
                    },
                )
                if (totalLive > 0) {
                    val spacesBtn = TextView(context).apply {
                        text = "View Spaces"
                        typeface = Typeface.MONOSPACE
                        setTypeface(typeface, Typeface.BOLD)
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                        setTextColor(accent)
                        gravity = Gravity.CENTER
                        setPadding(dp(16), dp(9), dp(16), dp(9))
                        background = sharpBox(surface, accent, 4f)
                        setOnClickListener { switchTab("spaces") }
                    }
                    listContainer.addView(
                        spacesBtn,
                        LayoutParams(LayoutParams.WRAP_CONTENT, LayoutParams.WRAP_CONTENT).apply {
                            gravity = Gravity.CENTER_HORIZONTAL
                        },
                    )
                } else if (onlineMachine != null) {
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
            }
            return
        }

        listContainer.addView(
            TextView(context).apply {
                text = if (isSearching) "MATCHES (${items.size})" else "DONE (${items.size})"
                typeface = Typeface.MONOSPACE
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 10.5f)
                setTextColor(muted)
                setPadding(dp(2), dp(4), dp(2), dp(8))
            },
        )

        for (it in items) {
            listContainer.addView(
                makeSessionCard(
                    machine = it.machine,
                    term = it.term,
                    title = it.title,
                    shortCwd = it.shortCwd,
                    isCurrent = it.isCurrent,
                    isInboxMode = !isSearching,
                    disconnected = it.status != MachineStatus.ONLINE,
                    reconnecting = it.status == MachineStatus.RECONNECTING || it.status == MachineStatus.UNKNOWN,
                ),
            )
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
            val liveStatus = MachineStatusMonitor.statusOf(snap.machine.id)
            val isOnline = liveStatus == MachineStatus.ONLINE
            val groupHead = LinearLayout(context).apply {
                orientation = HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                setPadding(dp(2), dp(10), dp(2), dp(6))
            }
            val sq = View(context).apply {
                background = GradientDrawable().apply {
                    shape = GradientDrawable.RECTANGLE
                    cornerRadius = dpF(1.5f)
                    setColor(if (isOnline) okColor else Color.TRANSPARENT)
                    if (!isOnline) setStroke(dp(1), muted)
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
                imageTintList = ColorStateList.valueOf(if (isOnline) accent else muted)
                scaleType = ImageView.ScaleType.CENTER_INSIDE
                setPadding(dp(6), dp(6), dp(6), dp(6))
                background = sharpBox(surface, if (isOnline) accent else border, 4f)
                contentDescription = "New session on ${snap.machine.name}"
                if (isOnline) {
                    setOnClickListener { listener?.onOpenNewSession(snap.machine) }
                }
            }
            groupHead.addView(addBtn, LayoutParams(dp(28), dp(28)))
            listContainer.addView(groupHead)

            if (!isOnline) {
                val cleanHost = QuartzFormat.stripScheme(snap.machine.url)
                val label = when (liveStatus) {
                    MachineStatus.RECONNECTING -> "reconnecting · $cleanHost"
                    MachineStatus.UNKNOWN -> "checking · $cleanHost"
                    else -> "offline · $cleanHost"
                }
                listContainer.addView(
                    TextView(context).apply {
                        text = label
                        typeface = Typeface.MONOSPACE
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
                        setTextColor(muted)
                        setPadding(dp(10), dp(4), dp(8), dp(10))
                    },
                )
                if (snap.terminals.isEmpty()) continue
            } else if (snap.terminals.isEmpty()) {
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
                listContainer.addView(
                    makeSessionCard(
                        machine = snap.machine,
                        term = t,
                        title = label,
                        shortCwd = shortCwd,
                        isCurrent = isCurrent,
                        isInboxMode = false,
                        disconnected = !isOnline,
                        reconnecting = liveStatus == MachineStatus.RECONNECTING || liveStatus == MachineStatus.UNKNOWN,
                    ),
                )
            }
        }
    }

    /** Triple of (color, shouldPulse, hollow). Disconnected sessions always report "off". */
    private fun statusDotInfo(term: RemoteTerminal, online: Boolean): Triple<Int, Boolean, Boolean>? =
        when (QuartzFormat.effectiveStatus(term.status, online)) {
            "working" -> Triple(workingColor, true, false)
            "error" -> Triple(dangerColor, false, false)
            "done" -> if (term.inInbox) Triple(okColor, false, false) else null
            "off" -> Triple(muted, false, true)
            else -> null
        }

    private fun startPulseAnimation(target: View) {
        val alpha = ObjectAnimator.ofFloat(target, View.ALPHA, 1f, 0.28f).apply {
            duration = 700L
            repeatMode = ValueAnimator.REVERSE
            repeatCount = ValueAnimator.INFINITE
        }
        val scaleX = ObjectAnimator.ofFloat(target, View.SCALE_X, 1f, 0.76f).apply {
            duration = 700L
            repeatMode = ValueAnimator.REVERSE
            repeatCount = ValueAnimator.INFINITE
        }
        val scaleY = ObjectAnimator.ofFloat(target, View.SCALE_Y, 1f, 0.76f).apply {
            duration = 700L
            repeatMode = ValueAnimator.REVERSE
            repeatCount = ValueAnimator.INFINITE
        }
        val set = AnimatorSet().apply {
            playTogether(alpha, scaleX, scaleY)
            start()
        }
        activePulseAnimators.add(set)
    }

    private fun makeSessionCard(
        machine: MachineProfile,
        term: RemoteTerminal,
        title: String,
        shortCwd: String,
        isCurrent: Boolean,
        isInboxMode: Boolean,
        disconnected: Boolean = false,
        reconnecting: Boolean = false,
    ): LinearLayout {
        val card = LinearLayout(context).apply {
            orientation = HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(8), dp(10), dp(6), dp(10))
            background = if (isCurrent && !disconnected) sharpBox(accentSoft, null, 7f) else null
            layoutParams = LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT).apply {
                bottomMargin = dp(2)
            }
            if (!disconnected) {
                setOnClickListener {
                    close()
                    listener?.onSelectSession(machine, term.termId)
                }
            }
        }

        // Sharp 5dp Monogram Avatar
        val letter = title.firstOrNull { it.isLetterOrDigit() }?.uppercaseChar()?.toString() ?: "Q"
        val avatar = TextView(context).apply {
            text = letter
            gravity = Gravity.CENTER
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            setTextColor(when { disconnected -> muted; isCurrent -> accentFg; else -> accent })
            background = sharpBox(if (disconnected) surface2 else if (isCurrent) accent else accentSoft, if (disconnected) border else null, 5f)
        }
        card.addView(avatar, LayoutParams(dp(34), dp(34)).apply { marginEnd = dp(11) })

        val col = LinearLayout(context).apply { orientation = VERTICAL }
        col.addView(TextView(context).apply {
            text = title
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
            setTextColor(if (disconnected) muted else fg)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        })
        val subText = when {
            disconnected && reconnecting && isInboxMode -> "${machine.name} · reconnecting…"
            disconnected && isInboxMode -> "${machine.name} · disconnected"
            disconnected -> "${machine.name} · $shortCwd"
            isInboxMode && !term.statusMessage.isNullOrBlank() -> "${machine.name} · ${term.statusMessage}"
            else -> "${machine.name} · $shortCwd"
        }
        col.addView(TextView(context).apply {
            text = subText
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            setTextColor(if (!disconnected && isInboxMode && term.status == "error") dangerColor else muted)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        })
        card.addView(col, LayoutParams(0, LayoutParams.WRAP_CONTENT, 1f))

        val statusDot = statusDotInfo(term, online = !disconnected)
        if (statusDot != null) {
            val (dotColor, shouldPulse, hollow) = statusDot
            val dot = View(context).apply {
                background = GradientDrawable().apply {
                    shape = GradientDrawable.RECTANGLE
                    cornerRadius = dpF(2f)
                    if (hollow) {
                        setColor(Color.TRANSPARENT)
                        setStroke(dp(1), dotColor)
                    } else {
                        setColor(dotColor)
                    }
                }
                contentDescription = QuartzFormat.effectiveStatus(term.status, !disconnected)
            }
            card.addView(dot, LayoutParams(dp(8), dp(8)).apply { marginStart = dp(8); marginEnd = dp(6) })
            if (shouldPulse) startPulseAnimation(dot)
        }

        val actionBtn = ImageView(context).apply {
            setImageResource(R.drawable.ic_dir_close)
            imageTintList = ColorStateList.valueOf(muted)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
            setPadding(dp(7), dp(7), dp(7), dp(7))
            contentDescription = if (isInboxMode) "Clear from Inbox" else "Close session"
            setOnClickListener { btn ->
                if (isInboxMode) {
                    dismissFromInbox(machine, term.termId, card, btn)
                } else {
                    killTerminal(machine, term.termId, card, btn)
                }
            }
        }
        card.addView(actionBtn, LayoutParams(dp(28), dp(28)))
        return card
    }

    private fun sessionKey(machineId: String, termId: String): String =
        QuartzFormat.sessionKey(machineId, termId)

    private fun resolveTerminalTitle(
        term: RemoteTerminal,
        unnamedCountsByCwd: Map<String, Int>,
        seenUnnamedByCwd: MutableMap<String, Int>,
    ): String = QuartzFormat.resolveTerminalTitle(term, unnamedCountsByCwd, seenUnnamedByCwd)

    private fun dismissOptimistically(machineId: String, termId: String) {
        val updated = lastSnapshots.map { snap ->
            if (snap.machine.id != machineId) {
                snap
            } else {
                snap.copy(
                    terminals = snap.terminals.map { t ->
                        if (t.termId == termId) t.copy(inInbox = false) else t
                    },
                )
            }
        }
        lastSnapshots = updated
        persistLastKnownIfChanged()
        updateTabStyles()
        listener?.onSnapshotsUpdated(updated)
        if (isOpen()) renderCurrentTab()
    }

    /**
     * Animates a session card out and guarantees [onFinish] runs exactly once
     * even if a concurrent render detaches the view and cancels the animation.
     */
    private fun animateCardOut(card: View, actionBtn: View, onFinish: () -> Unit) {
        card.isEnabled = false
        card.isClickable = false
        actionBtn.isEnabled = false
        actionBtn.isClickable = false
        var finished = false
        fun finishOnce() {
            if (finished) return
            finished = true
            onFinish()
        }
        card.animate()
            .alpha(0f)
            .translationX(dpF(36f))
            .scaleY(0.92f)
            .setDuration(180L)
            .setListener(object : AnimatorListenerAdapter() {
                override fun onAnimationEnd(animation: Animator) = finishOnce()
                override fun onAnimationCancel(animation: Animator) = finishOnce()
            })
            .start()
    }

    private fun dismissFromInbox(machine: MachineProfile, termId: String, card: View, clearBtn: View) {
        val key = sessionKey(machine.id, termId)
        if (!isMachineOnline(machine.id)) {
            // Local-only dismiss while disconnected; replayed on the next successful fetch.
            ensurePendingLoaded()
            val term = lastSnapshots.firstOrNull { it.machine.id == machine.id }
                ?.terminals?.firstOrNull { it.termId == termId }
            pendingDismissUpdatedAt[key] = term?.statusUpdatedAt ?: 0.0
            savePendingDismiss()
            animateCardOut(card, clearBtn) { dismissOptimistically(machine.id, termId) }
            return
        }
        if (!dismissingKeys.add(key)) return
        dismissedAtByKey[key] = SystemClock.elapsedRealtime()

        animateCardOut(card, clearBtn) { dismissOptimistically(machine.id, termId) }

        QuartzHttp.ioExecutor.execute {
            val ok = QuartzApiClient.dismissFromInbox(QuartzHttp.pollClient, machine, termId)
            mainHandler.post {
                dismissingKeys.remove(key)
                if (!ok) {
                    dismissedAtByKey.remove(key)
                    Toast.makeText(context, "Failed to clear from Inbox", Toast.LENGTH_SHORT).show()
                } else {
                    dismissedAtByKey[key] = SystemClock.elapsedRealtime()
                }
                refreshSingleMachine(machine)
            }
        }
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
        persistLastKnownIfChanged()
        updateTabStyles()
        listener?.onSnapshotsUpdated(updated)
        if (isOpen()) renderCurrentTab()
    }

    private fun refreshSingleMachine(machine: MachineProfile) {
        fetchAndApplyMachine(machine)
    }

    private fun killTerminal(machine: MachineProfile, termId: String, card: View, closeBtn: View) {
        val key = sessionKey(machine.id, termId)
        if (!isMachineOnline(machine.id)) {
            // Local-only close while disconnected; DELETE replayed on the next successful fetch.
            ensurePendingLoaded()
            pendingCloseKeys.add(key)
            pendingDismissUpdatedAt.remove(key)
            savePendingClose()
            savePendingDismiss()
            animateCardOut(card, closeBtn) {
                removeTerminalOptimistically(machine.id, termId)
                listener?.onSessionClosed(machine, termId)
            }
            return
        }
        if (!closingKeys.add(key)) return
        closedAtByKey[key] = SystemClock.elapsedRealtime()

        animateCardOut(card, closeBtn) {
            removeTerminalOptimistically(machine.id, termId)
            listener?.onSessionClosed(machine, termId)
        }

        QuartzHttp.ioExecutor.execute {
            val ok = QuartzApiClient.deleteTerminal(QuartzHttp.pollClient, machine, termId)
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
        }
    }

    private fun shortPath(p: String, home: String): String = QuartzFormat.shortPath(p, home)
}
