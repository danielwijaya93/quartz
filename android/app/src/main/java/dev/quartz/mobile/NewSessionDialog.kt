package dev.quartz.mobile

import android.app.Dialog
import android.content.Context
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.ColorDrawable
import android.graphics.drawable.GradientDrawable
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
import kotlin.math.roundToInt

/**
 * Dedicated modal sheet for spawning a new concurrent Quartz session on any
 * saved [MachineProfile], keeping Recent Workspaces and Folder Browser out of
 * the main Command Center drawer.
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
    private var homeDir: String = ""
    private var browsePath: String = ""
    private var browseParent: String = ""

    private lateinit var recentContainer: LinearLayout
    private lateinit var pathInput: EditText
    private lateinit var upBtn: TextView
    private lateinit var browsePathLabel: TextView
    private lateinit var dirsContainer: LinearLayout

    private val bgColor = if (dark) Color.parseColor("#0C0E11") else Color.parseColor("#F7F7F5")
    private val surface = if (dark) Color.parseColor("#151920") else Color.parseColor("#FFFFFF")
    private val border = if (dark) Color.parseColor("#252B36") else Color.parseColor("#D2D4CC")
    private val textPrimary = if (dark) Color.parseColor("#E4E7EC") else Color.parseColor("#141619")
    private val textMuted = if (dark) Color.parseColor("#8B93A1") else Color.parseColor("#555B65")
    private val accent = if (dark) Color.parseColor("#2DD4BF") else Color.parseColor("#0A7E8C")
    private val accentFg = if (dark) Color.parseColor("#051816") else Color.parseColor("#FFFFFF")

    fun show() {
        val d = Dialog(ctx).apply {
            requestWindowFeature(Window.FEATURE_NO_TITLE)
            setCancelable(true)
            setCanceledOnTouchOutside(true)
        }
        dialog = d

        val root = LinearLayout(ctx).apply {
            orientation = LinearLayout.VERTICAL
            background = GradientDrawable().apply {
                shape = GradientDrawable.RECTANGLE
                cornerRadius = dpF(6f)
                setColor(bgColor)
                setStroke(dp(1), border)
            }
        }

        // Header
        val header = LinearLayout(ctx).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(16), dp(14), dp(12), dp(12))
        }
        val title = TextView(ctx).apply {
            text = "new session · ${machine.name}"
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14.5f)
            setTextColor(textPrimary)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        }
        val closeBtn = TextView(ctx).apply {
            text = "✕"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
            setTextColor(textMuted)
            setPadding(dp(10), dp(4), dp(6), dp(4))
            setOnClickListener { d.dismiss() }
        }
        header.addView(title, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        header.addView(closeBtn)
        root.addView(header)
        root.addView(dividerView())

        // Scrollable body
        val scroll = ScrollView(ctx)
        val body = LinearLayout(ctx).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(16), dp(12), dp(16), dp(16))
        }
        scroll.addView(body)
        root.addView(scroll, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f))

        // Recent workspaces section
        body.addView(sectionHeading("RECENT WORKSPACES"))
        recentContainer = LinearLayout(ctx).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(0, dp(6), 0, dp(14))
        }
        recentContainer.addView(mutedPlaceholder("loading…"))
        body.addView(recentContainer)

        // Browse folders section
        body.addView(sectionHeading("BROWSE FOLDERS"))

        val pathRow = LinearLayout(ctx).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(0, dp(8), 0, dp(8))
        }
        pathInput = EditText(ctx).apply {
            hint = "/path/to/workspace"
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
            setTextColor(textPrimary)
            setHintTextColor(textMuted)
            maxLines = 1
            isSingleLine = true
            setPadding(dp(10), dp(8), dp(10), dp(8))
            background = GradientDrawable().apply {
                shape = GradientDrawable.RECTANGLE
                cornerRadius = dpF(4f)
                setColor(surface)
                setStroke(dp(1), border)
            }
        }
        val openPathBtn = makeChip("start", accent, accentFg, null) {
            val target = pathInput.text.toString().trim()
            if (target.isNotEmpty()) spawnSession(target)
        }
        pathRow.addView(pathInput, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        pathRow.addView(
            openPathBtn,
            LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT)
                .apply { marginStart = dp(8) },
        )
        body.addView(pathRow)

        val browseBar = LinearLayout(ctx).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(0, 0, 0, dp(8))
        }
        upBtn = makeChip("← up", surface, textPrimary, border) {
            if (browseParent.isNotEmpty()) loadBrowse(browseParent)
        }.apply { visibility = View.GONE }
        browsePathLabel = TextView(ctx).apply {
            text = "~"
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setTextColor(textMuted)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.START
            setPadding(dp(4), 0, dp(6), 0)
        }
        val openHereBtn = makeChip("+ start here", surface, accent, accent) {
            if (browsePath.isNotEmpty()) spawnSession(browsePath)
        }
        browseBar.addView(upBtn)
        browseBar.addView(
            browsePathLabel,
            LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginStart = dp(4)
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
        Thread {
            try {
                // Info for home dir + default cwd
                val infoJson = getJson("/api/info")
                homeDir = infoJson?.optString("home").orEmpty()
                val defaultCwd = infoJson?.optString("default_cwd").orEmpty()

                val recentJson = getJson("/api/workspaces/recent")
                val recents = recentJson?.optJSONArray("workspaces")
                mainHandler.post {
                    recentContainer.removeAllViews()
                    if (recents == null || recents.length() == 0) {
                        recentContainer.addView(mutedPlaceholder("no recent workspaces"))
                    } else {
                        for (i in 0 until recents.length()) {
                            val item = recents.optJSONObject(i) ?: continue
                            val name = item.optString("name")
                            val path = item.optString("path")
                            recentContainer.addView(makeWorkspaceRow(name, shortPath(path)) {
                                spawnSession(path)
                            })
                        }
                    }
                }
                loadBrowse(defaultCwd.ifBlank { homeDir })
            } catch (exc: Exception) {
                mainHandler.post {
                    recentContainer.removeAllViews()
                    recentContainer.addView(mutedPlaceholder("Cannot reach ${machine.name}: ${exc.message}"))
                }
            }
        }.start()
    }

    private fun loadBrowse(dirPath: String) {
        Thread {
            try {
                val qs = if (dirPath.isNotBlank()) "?path=${android.net.Uri.encode(dirPath)}" else ""
                val data = getJson("/api/workspaces/browse$qs") ?: return@Thread
                val path = data.optString("path")
                val parent = data.optString("parent")
                val dirs = data.optJSONArray("dirs")
                mainHandler.post {
                    browsePath = path
                    browseParent = parent
                    browsePathLabel.text = shortPath(path)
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
        }.start()
    }

    private fun spawnSession(cwd: String) {
        Toast.makeText(ctx, "Starting session on ${machine.name}…", Toast.LENGTH_SHORT).show()
        Thread {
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
                            Toast.makeText(ctx, "Failed (${resp.code})", Toast.LENGTH_SHORT).show()
                        }
                        return@Thread
                    }
                    val json = JSONObject(body)
                    val termId = json.optString("term_id")
                    val resolvedCwd = json.optString("cwd").ifBlank { cwd }
                    mainHandler.post {
                        dialog?.dismiss()
                        if (termId.isNotBlank()) onSessionCreated(machine, termId, resolvedCwd)
                    }
                }
            } catch (exc: Exception) {
                mainHandler.post {
                    Toast.makeText(ctx, "Error: ${exc.message}", Toast.LENGTH_SHORT).show()
                }
            }
        }.start()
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

    private fun shortPath(p: String): String {
        if (homeDir.isNotEmpty() && p == homeDir) return "~"
        if (homeDir.isNotEmpty() && p.startsWith("$homeDir/")) return "~" + p.substring(homeDir.length)
        return p
    }

    private fun sectionHeading(label: String): TextView = TextView(ctx).apply {
        text = label
        typeface = Typeface.MONOSPACE
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
        setTextColor(textMuted)
    }

    private fun mutedPlaceholder(label: String): TextView = TextView(ctx).apply {
        text = label
        typeface = Typeface.MONOSPACE
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
        setTextColor(textMuted)
        setPadding(dp(4), dp(6), dp(4), dp(6))
    }

    private fun makeWorkspaceRow(title: String, sub: String, onClick: () -> Unit): LinearLayout {
        return LinearLayout(ctx).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(12), dp(9), dp(12), dp(9))
            background = GradientDrawable().apply {
                shape = GradientDrawable.RECTANGLE
                cornerRadius = dpF(4f)
                setColor(surface)
            }
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = dp(6) }
            addView(TextView(ctx).apply {
                text = title
                typeface = Typeface.MONOSPACE
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                setTextColor(textPrimary)
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
            })
            addView(TextView(ctx).apply {
                text = sub
                typeface = Typeface.MONOSPACE
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                setTextColor(textMuted)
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
            setTextColor(textPrimary)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
            setPadding(dp(10), dp(8), dp(10), dp(8))
            background = GradientDrawable().apply {
                shape = GradientDrawable.RECTANGLE
                cornerRadius = dpF(4f)
                setColor(surface)
            }
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = dp(5) }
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
        setPadding(dp(10), dp(6), dp(10), dp(6))
        background = GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = dpF(8f)
            setColor(bg)
            if (stroke != null) setStroke(dp(1), stroke)
        }
        setOnClickListener { onClick() }
    }

    private fun dividerView(): View = View(ctx).apply {
        setBackgroundColor(border)
        layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(1))
    }

    private fun dp(value: Int): Int =
        TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value.toFloat(), ctx.resources.displayMetrics)
            .roundToInt()

    private fun dpF(value: Float): Float =
        TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value, ctx.resources.displayMetrics)
}
