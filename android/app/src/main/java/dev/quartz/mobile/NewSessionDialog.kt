package dev.quartz.mobile

import android.app.Dialog
import android.content.Context
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.ColorDrawable
import android.os.Handler
import android.os.Looper
import android.text.TextUtils
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.Window
import android.widget.EditText
import android.widget.HorizontalScrollView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.util.concurrent.CompletableFuture
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicLong
import kotlin.math.roundToInt

/**
 * Deduplicates [machines] by id (preserving order) and guarantees [initialMachine]
 * is included and returned as the initial selection.
 */
internal fun resolveNewSessionMachines(
    machines: List<MachineProfile>,
    initialMachine: MachineProfile,
): Pair<List<MachineProfile>, MachineProfile> {
    val byId = LinkedHashMap<String, MachineProfile>()
    for (m in machines) byId[m.id] = m
    byId.putIfAbsent(initialMachine.id, initialMachine)
    val resolvedList = byId.values.toList()
    val resolvedInitial = byId[initialMachine.id] ?: resolvedList.first()
    return resolvedList to resolvedInitial
}

/**
 * Dedicated modal sheet for spawning a new concurrent Quartz session on any
 * online [MachineProfile]. When multiple machines are available, a compact
 * machine selector bar lets the user switch targets in one tap.
 */
class NewSessionDialog(
    private val ctx: Context,
    initialMachine: MachineProfile,
    machines: List<MachineProfile> = listOf(initialMachine),
    private val knownHomeDirs: Map<String, String> = emptyMap(),
    private val httpClient: OkHttpClient,
    private val dark: Boolean,
    private val onSessionCreated: (MachineProfile, String, String) -> Unit,
) {
    private data class CachedMachineData(
        val homeDir: String,
        val defaultCwd: String,
        val recents: List<Pair<String, String>>,
    )

    private val selectableMachines: List<MachineProfile>
    private var selectedMachine: MachineProfile

    init {
        val (list, initial) = resolveNewSessionMachines(machines, initialMachine)
        selectableMachines = list
        selectedMachine = initial
    }

    private val mainHandler = Handler(Looper.getMainLooper())
    private var dialog: Dialog? = null
    @Volatile private var homeDir: String = ""
    private var browsePath: String = ""
    private var browseParent: String = ""
    private var spawning: Boolean = false
    private val machineLoadSeq = AtomicLong(0L)
    private val browseSeq = AtomicLong(0L)
    private val machineCache = ConcurrentHashMap<String, CachedMachineData>()

    private lateinit var titleView: TextView
    private val machineChips = LinkedHashMap<String, Pair<LinearLayout, TextView>>()
    private lateinit var recentContainer: LinearLayout
    private lateinit var pathInput: EditText
    private lateinit var upBtn: TextView
    private lateinit var browsePathLabel: TextView
    private lateinit var dirsContainer: LinearLayout

    private val p: QuartzPalette = QuartzTheme.palette(ctx, dark)

    private fun isShowing(): Boolean = dialog?.isShowing == true

    fun show() {
        val d = Dialog(ctx).apply {
            requestWindowFeature(Window.FEATURE_NO_TITLE)
            setCancelable(true)
            setCanceledOnTouchOutside(true)
        }
        dialog = d

        val root = LinearLayout(ctx).apply {
            orientation = LinearLayout.VERTICAL
            background = ctx.sharpBox(p.bg, p.border, 6f)
        }

        // Header
        val header = LinearLayout(ctx).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(ctx.dp(16), ctx.dp(14), ctx.dp(12), ctx.dp(12))
        }
        titleView = TextView(ctx).apply {
            text = if (selectableMachines.size == 1) "new session · ${selectedMachine.name}" else "new session"
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14.5f)
            setTextColor(p.fg)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        }
        val closeBtn = TextView(ctx).apply {
            text = "✕"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
            setTextColor(p.muted)
            setPadding(ctx.dp(10), ctx.dp(4), ctx.dp(6), ctx.dp(4))
            setOnClickListener { d.dismiss() }
        }
        header.addView(titleView, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        header.addView(closeBtn)
        root.addView(header)
        root.addView(ctx.hairline(p.border))

        // Machine selector bar (only shown when 2+ machines are selectable)
        if (selectableMachines.size > 1) {
            val chipScroll = HorizontalScrollView(ctx).apply {
                isHorizontalScrollBarEnabled = false
                setPadding(ctx.dp(16), ctx.dp(10), ctx.dp(16), ctx.dp(10))
                clipToPadding = false
            }
            val chipRow = LinearLayout(ctx).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
            }
            selectableMachines.forEachIndexed { idx, m ->
                val chip = LinearLayout(ctx).apply {
                    orientation = LinearLayout.HORIZONTAL
                    gravity = Gravity.CENTER_VERTICAL
                    setPadding(ctx.dp(10), ctx.dp(6), ctx.dp(12), ctx.dp(6))
                    setOnClickListener { selectMachine(m) }
                }
                val dot = View(ctx).apply {
                    background = ctx.sharpBox(p.ok, null, 1.5f)
                }
                val label = TextView(ctx).apply {
                    text = m.name
                    typeface = Typeface.MONOSPACE
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                    maxLines = 1
                }
                chip.addView(dot, LinearLayout.LayoutParams(ctx.dp(6), ctx.dp(6)).apply { marginEnd = ctx.dp(7) })
                chip.addView(label)
                chipRow.addView(
                    chip,
                    LinearLayout.LayoutParams(
                        LinearLayout.LayoutParams.WRAP_CONTENT,
                        LinearLayout.LayoutParams.WRAP_CONTENT,
                    ).apply {
                        if (idx < selectableMachines.lastIndex) marginEnd = ctx.dp(8)
                    },
                )
                machineChips[m.id] = chip to label
            }
            chipScroll.addView(chipRow)
            root.addView(chipScroll, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT))
            root.addView(ctx.hairline(p.border))
            updateMachineChipStyles()
        }

        // Scrollable body
        val scroll = ScrollView(ctx)
        val body = LinearLayout(ctx).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(ctx.dp(16), ctx.dp(12), ctx.dp(16), ctx.dp(16))
        }
        scroll.addView(body)
        root.addView(scroll, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f))

        // Recent workspaces section
        body.addView(sectionHeading("RECENT WORKSPACES"))
        recentContainer = LinearLayout(ctx).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(0, ctx.dp(6), 0, ctx.dp(14))
        }
        recentContainer.addView(mutedPlaceholder("loading…"))
        body.addView(recentContainer)

        // Browse folders section
        body.addView(sectionHeading("BROWSE FOLDERS"))

        val pathRow = LinearLayout(ctx).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(0, ctx.dp(8), 0, ctx.dp(8))
        }
        pathInput = EditText(ctx).apply {
            hint = "/path/to/workspace"
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
            setTextColor(p.fg)
            setHintTextColor(p.muted)
            maxLines = 1
            isSingleLine = true
            setPadding(ctx.dp(10), ctx.dp(8), ctx.dp(10), ctx.dp(8))
            background = ctx.sharpBox(p.surface, p.border, 4f)
        }
        val openPathBtn = makeChip("start", p.accent, p.accentFg, null) {
            val target = pathInput.text.toString().trim()
            if (target.isNotEmpty()) spawnSession(target)
        }
        pathRow.addView(pathInput, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        pathRow.addView(
            openPathBtn,
            LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT)
                .apply { marginStart = ctx.dp(8) },
        )
        body.addView(pathRow)

        val browseBar = LinearLayout(ctx).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(0, 0, 0, ctx.dp(8))
        }
        upBtn = makeChip("← up", p.surface, p.fg, p.border) {
            if (browseParent.isNotEmpty()) loadBrowse(selectedMachine, browseParent, machineLoadSeq.get())
        }.apply { visibility = View.GONE }
        browsePathLabel = TextView(ctx).apply {
            text = "~"
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setTextColor(p.muted)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.START
            setPadding(ctx.dp(4), 0, ctx.dp(6), 0)
        }
        val openHereBtn = makeChip("+ start here", p.surface, p.accent, p.accent) {
            if (browsePath.isNotEmpty()) spawnSession(browsePath)
        }
        browseBar.addView(upBtn)
        browseBar.addView(
            browsePathLabel,
            LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginStart = ctx.dp(4)
            },
        )
        browseBar.addView(openHereBtn)
        body.addView(browseBar)

        dirsContainer = LinearLayout(ctx).apply { orientation = LinearLayout.VERTICAL }
        body.addView(dirsContainer)

        d.setContentView(root)
        val dm = ctx.resources.displayMetrics
        d.window?.apply {
            setBackgroundDrawable(ColorDrawable(Color.TRANSPARENT))
            setLayout((dm.widthPixels * 0.92f).roundToInt(), (dm.heightPixels * 0.78f).roundToInt())
        }
        d.show()

        loadMachineData(selectedMachine)
    }

    private fun updateMachineChipStyles() {
        for ((id, pair) in machineChips) {
            val (chip, label) = pair
            val active = id == selectedMachine.id
            chip.background = ctx.sharpBox(
                if (active) p.accentSoft else p.surface,
                if (active) p.accent else p.border,
                6f,
            )
            label.setTextColor(if (active) p.accent else p.fg)
            label.setTypeface(Typeface.MONOSPACE, if (active) Typeface.BOLD else Typeface.NORMAL)
        }
    }

    private fun selectMachine(machine: MachineProfile) {
        if (spawning || machine.id == selectedMachine.id) return
        selectedMachine = machine
        updateMachineChipStyles()
        loadMachineData(machine)
    }

    private fun renderRecentWorkspaces(recents: List<Pair<String, String>>, resolvedHome: String) {
        recentContainer.removeAllViews()
        if (recents.isEmpty()) {
            recentContainer.addView(mutedPlaceholder("no recent workspaces"))
            return
        }
        for ((name, path) in recents) {
            recentContainer.addView(
                makeWorkspaceRow(name, QuartzFormat.shortPath(path, resolvedHome)) {
                    spawnSession(path)
                },
            )
        }
    }

    private fun loadMachineData(machine: MachineProfile) {
        val seq = machineLoadSeq.incrementAndGet()
        browseSeq.incrementAndGet()
        homeDir = knownHomeDirs[machine.id].orEmpty()
        browsePath = ""
        browseParent = ""
        pathInput.setText("")
        browsePathLabel.text = "~"
        upBtn.visibility = View.GONE
        dirsContainer.removeAllViews()

        val cached = machineCache[machine.id]
        if (cached != null) {
            homeDir = cached.homeDir
            renderRecentWorkspaces(cached.recents, cached.homeDir)
            loadBrowse(machine, cached.defaultCwd.ifBlank { cached.homeDir }, seq)
            return
        }

        recentContainer.removeAllViews()
        recentContainer.addView(mutedPlaceholder("loading…"))

        val infoFuture = CompletableFuture.supplyAsync({ getJson(machine, "/api/info") }, QuartzHttp.ioExecutor)
        val recentFuture = CompletableFuture.supplyAsync({ getJson(machine, "/api/workspaces/recent") }, QuartzHttp.ioExecutor)

        QuartzHttp.ioExecutor.execute {
            try {
                val infoJson = infoFuture.join()
                val resolvedHome = infoJson?.optString("home").orEmpty().ifBlank { knownHomeDirs[machine.id].orEmpty() }
                val defaultCwd = infoJson?.optString("default_cwd").orEmpty()
                if (seq == machineLoadSeq.get()) {
                    homeDir = resolvedHome
                }
                // Start browsing as soon as /api/info resolves (don't wait for recents).
                loadBrowse(machine, defaultCwd.ifBlank { resolvedHome }, seq)

                val recentJson = recentFuture.join()
                val recentsArr = recentJson?.optJSONArray("workspaces")
                val recents = buildList {
                    if (recentsArr != null) {
                        for (i in 0 until recentsArr.length()) {
                            val item = recentsArr.optJSONObject(i) ?: continue
                            add(item.optString("name") to item.optString("path"))
                        }
                    }
                }
                if (infoJson != null || recentJson != null) {
                    machineCache[machine.id] = CachedMachineData(
                        homeDir = resolvedHome,
                        defaultCwd = defaultCwd,
                        recents = recents,
                    )
                }
                mainHandler.post {
                    if (!isShowing() || seq != machineLoadSeq.get()) return@post
                    renderRecentWorkspaces(recents, resolvedHome)
                }
            } catch (exc: Exception) {
                val cause = exc.cause ?: exc
                mainHandler.post {
                    if (!isShowing() || seq != machineLoadSeq.get()) return@post
                    recentContainer.removeAllViews()
                    recentContainer.addView(mutedPlaceholder("Cannot reach ${machine.name}: ${cause.message}"))
                }
            }
        }
    }

    private fun loadBrowse(machine: MachineProfile, dirPath: String, loadSeq: Long) {
        val seq = browseSeq.incrementAndGet()
        QuartzHttp.ioExecutor.execute {
            try {
                val qs = if (dirPath.isNotBlank()) "?path=${android.net.Uri.encode(dirPath)}" else ""
                val data = getJson(machine, "/api/workspaces/browse$qs") ?: return@execute
                val path = data.optString("path")
                val parent = data.optString("parent")
                val dirs = data.optJSONArray("dirs")
                val currentHome = homeDir
                mainHandler.post {
                    if (!isShowing() || loadSeq != machineLoadSeq.get() || seq != browseSeq.get()) return@post
                    browsePath = path
                    browseParent = parent
                    browsePathLabel.text = QuartzFormat.shortPath(path, currentHome)
                    pathInput.setText(path)
                    upBtn.visibility = if (parent.isNotEmpty()) View.VISIBLE else View.GONE
                    dirsContainer.removeAllViews()
                    if (dirs != null) {
                        for (i in 0 until dirs.length()) {
                            val dObj = dirs.optJSONObject(i) ?: continue
                            val dName = dObj.optString("name")
                            val dPath = dObj.optString("path")
                            dirsContainer.addView(makeDirRow("▸ $dName/") { loadBrowse(machine, dPath, loadSeq) })
                        }
                    }
                }
            } catch (_: Exception) {
            }
        }
    }

    private fun spawnSession(cwd: String) {
        if (spawning) return
        val targetMachine = selectedMachine
        spawning = true
        Toast.makeText(ctx, "Starting session on ${targetMachine.name}…", Toast.LENGTH_SHORT).show()
        QuartzHttp.ioExecutor.execute {
            try {
                val payload = JSONObject().apply {
                    put("cwd", cwd)
                    put("cols", 80)
                    put("rows", 24)
                }.toString()
                val reqBuilder = Request.Builder()
                    .url("${targetMachine.url}/api/terminals")
                    .post(payload.toRequestBody("application/json".toMediaType()))
                if (targetMachine.token.isNotBlank()) {
                    reqBuilder.header("Authorization", "Bearer ${targetMachine.token}")
                }
                httpClient.newCall(reqBuilder.build()).execute().use { resp ->
                    val body = resp.body?.string().orEmpty()
                    if (!resp.isSuccessful) {
                        mainHandler.post {
                            spawning = false
                            if (isShowing()) {
                                Toast.makeText(ctx, "Failed (${resp.code})", Toast.LENGTH_SHORT).show()
                            }
                        }
                        return@execute
                    }
                    val json = JSONObject(body)
                    val termId = json.optString("term_id")
                    val resolvedCwd = json.optString("cwd").ifBlank { cwd }
                    mainHandler.post {
                        spawning = false
                        if (!isShowing()) return@post
                        dialog?.dismiss()
                        if (termId.isNotBlank()) onSessionCreated(targetMachine, termId, resolvedCwd)
                    }
                }
            } catch (exc: Exception) {
                mainHandler.post {
                    spawning = false
                    if (isShowing()) {
                        Toast.makeText(ctx, "Error: ${exc.message}", Toast.LENGTH_SHORT).show()
                    }
                }
            }
        }
    }

    private fun getJson(machine: MachineProfile, path: String): JSONObject? {
        val reqBuilder = Request.Builder().url("${machine.url}$path")
        if (machine.token.isNotBlank()) {
            reqBuilder.header("Authorization", "Bearer ${machine.token}")
        }
        httpClient.newCall(reqBuilder.build()).execute().use { resp ->
            if (!resp.isSuccessful) return null
            return JSONObject(resp.body?.string().orEmpty())
        }
    }

    private fun sectionHeading(label: String): TextView = TextView(ctx).apply {
        text = label
        typeface = Typeface.MONOSPACE
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
        setTextColor(p.muted)
    }

    private fun mutedPlaceholder(label: String): TextView = TextView(ctx).apply {
        text = label
        typeface = Typeface.MONOSPACE
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
        setTextColor(p.muted)
        setPadding(ctx.dp(4), ctx.dp(6), ctx.dp(4), ctx.dp(6))
    }

    private fun makeWorkspaceRow(title: String, sub: String, onClick: () -> Unit): LinearLayout {
        return LinearLayout(ctx).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(ctx.dp(12), ctx.dp(9), ctx.dp(12), ctx.dp(9))
            background = ctx.sharpBox(p.surface, null, 4f)
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = ctx.dp(6) }
            addView(TextView(ctx).apply {
                text = title
                typeface = Typeface.MONOSPACE
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                setTextColor(p.fg)
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
            })
            addView(TextView(ctx).apply {
                text = sub
                typeface = Typeface.MONOSPACE
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                setTextColor(p.muted)
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
            })
            setOnClickListener { onClick() }
        }
    }

    private fun makeDirRow(label: String, onClick: () -> Unit): TextView {
        return TextView(ctx).apply {
            text = label
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setTextColor(p.fg)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
            setPadding(ctx.dp(10), ctx.dp(8), ctx.dp(10), ctx.dp(8))
            background = ctx.sharpBox(p.surface, null, 4f)
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = ctx.dp(5) }
            setOnClickListener { onClick() }
        }
    }

    private fun makeChip(
        label: String,
        bg: Int,
        fg: Int,
        stroke: Int?,
        onClick: () -> Unit,
    ): TextView = TextView(ctx).apply {
        text = label
        typeface = Typeface.MONOSPACE
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
        setTextColor(fg)
        setPadding(ctx.dp(10), ctx.dp(6), ctx.dp(10), ctx.dp(6))
        background = ctx.sharpBox(bg, stroke, 8f)
        setOnClickListener { onClick() }
    }
}
