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
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.util.concurrent.atomic.AtomicLong
import kotlin.math.roundToInt

/**
 * Dedicated modal sheet for spawning a new concurrent Quartz session on any
 * saved [MachineProfile].
 */
class NewSessionDialog(
    private val ctx: Context,
    private val machine: MachineProfile,
    private val httpClient: OkHttpClient,
    private val dark: Boolean,
    private val onSessionCreated: (MachineProfile, String, String) -> Unit,
) {
    private val mainHandler = Handler(Looper.getMainLooper())
    private var dialog: Dialog? = null
    @Volatile private var homeDir: String = ""
    private var browsePath: String = ""
    private var browseParent: String = ""
    private var spawning: Boolean = false
    private val browseSeq = AtomicLong(0L)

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
        val title = TextView(ctx).apply {
            text = "new session · ${machine.name}"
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
        header.addView(title, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        header.addView(closeBtn)
        root.addView(header)
        root.addView(ctx.hairline(p.border))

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
            if (browseParent.isNotEmpty()) loadBrowse(browseParent)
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

        loadInitialData()
    }

    private fun loadInitialData() {
        QuartzHttp.ioExecutor.execute {
            try {
                val infoJson = getJson("/api/info")
                val resolvedHome = infoJson?.optString("home").orEmpty()
                homeDir = resolvedHome
                val defaultCwd = infoJson?.optString("default_cwd").orEmpty()

                val recentJson = getJson("/api/workspaces/recent")
                val recents = recentJson?.optJSONArray("workspaces")
                mainHandler.post {
                    if (!isShowing()) return@post
                    recentContainer.removeAllViews()
                    if (recents == null || recents.length() == 0) {
                        recentContainer.addView(mutedPlaceholder("no recent workspaces"))
                    } else {
                        for (i in 0 until recents.length()) {
                            val item = recents.optJSONObject(i) ?: continue
                            val name = item.optString("name")
                            val path = item.optString("path")
                            recentContainer.addView(
                                makeWorkspaceRow(name, QuartzFormat.shortPath(path, resolvedHome)) {
                                    spawnSession(path)
                                },
                            )
                        }
                    }
                }
                loadBrowse(defaultCwd.ifBlank { resolvedHome })
            } catch (exc: Exception) {
                mainHandler.post {
                    if (!isShowing()) return@post
                    recentContainer.removeAllViews()
                    recentContainer.addView(mutedPlaceholder("Cannot reach ${machine.name}: ${exc.message}"))
                }
            }
        }
    }

    private fun loadBrowse(dirPath: String) {
        val seq = browseSeq.incrementAndGet()
        QuartzHttp.ioExecutor.execute {
            try {
                val qs = if (dirPath.isNotBlank()) "?path=${android.net.Uri.encode(dirPath)}" else ""
                val data = getJson("/api/workspaces/browse$qs") ?: return@execute
                val path = data.optString("path")
                val parent = data.optString("parent")
                val dirs = data.optJSONArray("dirs")
                val currentHome = homeDir
                mainHandler.post {
                    if (!isShowing() || seq != browseSeq.get()) return@post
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
                            dirsContainer.addView(makeDirRow("▸ $dName/") { loadBrowse(dPath) })
                        }
                    }
                }
            } catch (_: Exception) {
            }
        }
    }

    private fun spawnSession(cwd: String) {
        if (spawning) return
        spawning = true
        Toast.makeText(ctx, "Starting session on ${machine.name}…", Toast.LENGTH_SHORT).show()
        QuartzHttp.ioExecutor.execute {
            try {
                val payload = JSONObject().apply {
                    put("cwd", cwd)
                    put("cols", 80)
                    put("rows", 24)
                }.toString()
                val reqBuilder = Request.Builder()
                    .url("${machine.url}/api/terminals")
                    .post(payload.toRequestBody("application/json".toMediaType()))
                if (machine.token.isNotBlank()) {
                    reqBuilder.header("Authorization", "Bearer ${machine.token}")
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
                        if (termId.isNotBlank()) onSessionCreated(machine, termId, resolvedCwd)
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

    private fun getJson(path: String): JSONObject? {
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
