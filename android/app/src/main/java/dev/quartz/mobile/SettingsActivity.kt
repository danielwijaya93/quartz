package dev.quartz.mobile

import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.res.ColorStateList
import android.graphics.Color
import android.graphics.Typeface
import android.net.Uri
import android.os.Bundle
import android.text.InputType
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.widget.EditText
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import com.google.mlkit.vision.barcode.common.Barcode
import com.google.mlkit.vision.codescanner.GmsBarcodeScannerOptions
import com.google.mlkit.vision.codescanner.GmsBarcodeScanning
import okhttp3.Request
import org.json.JSONObject

data class ParsedPair(
    val url: String,
    val token: String,
    val name: String,
)

object PairingUri {
    fun parse(raw: String?): ParsedPair? {
        val text = raw?.trim().orEmpty()
        if (text.isBlank()) return null
        val uri = try {
            Uri.parse(text)
        } catch (_: Exception) {
            return null
        }
        if (uri.scheme.equals("quartz", ignoreCase = true) && uri.host.equals("pair", ignoreCase = true)) {
            val url = Prefs.normalizeUrl(uri.getQueryParameter("url").orEmpty())
            if (!url.startsWith("http://") && !url.startsWith("https://")) return null
            val token = uri.getQueryParameter("token").orEmpty().trim()
            val name = uri.getQueryParameter("name").orEmpty().trim()
                .ifBlank { Prefs.defaultNameForUrl(url) }
            return ParsedPair(url = url, token = token, name = name)
        }
        return null
    }
}

/**
 * Add or edit a Quartz machine profile.
 * Styled identically to CentralSettingsActivity with light/dark theme support
 * and grouped 6dp industrial card sections.
 */
class SettingsActivity : AppCompatActivity() {

    companion object {
        const val EXTRA_MACHINE_ID = "machine_id"
        const val EXTRA_RESULT_MACHINE_ID = "result_machine_id"
    }

    private var editingId: String? = null
    private lateinit var nameInput: EditText
    private lateinit var urlInput: EditText
    private lateinit var tokenInput: EditText
    private lateinit var statusLabel: TextView
    private lateinit var saveBtn: TextView

    private lateinit var palette: QuartzPalette

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        WindowCompat.setDecorFitsSystemWindows(window, false)

        val dark = QuartzTheme.isDark(this)
        palette = QuartzTheme.palette(this, dark)

        val controller = WindowInsetsControllerCompat(window, window.decorView)
        controller.isAppearanceLightStatusBars = !dark
        controller.isAppearanceLightNavigationBars = !dark

        editingId = intent.getStringExtra(EXTRA_MACHINE_ID)
        val existing = Prefs.getMachineById(this, editingId)

        val scroll = ScrollView(this).apply {
            setBackgroundColor(palette.bg)
            isFillViewport = true
        }

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(16), dp(12), dp(16), dp(28))
        }
        scroll.addView(root)

        ViewCompat.setOnApplyWindowInsetsListener(scroll) { v, insets ->
            val sys = insets.getInsets(WindowInsetsCompat.Type.systemBars())
            val ime = insets.getInsets(WindowInsetsCompat.Type.ime())
            v.setPadding(sys.left, sys.top, sys.right, maxOf(sys.bottom, ime.bottom))
            WindowInsetsCompat.CONSUMED
        }

        // Top Bar: <- Add machine / Edit machine
        val header = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(0, dp(4), 0, dp(10))
        }
        if (Prefs.getMachines(this).isNotEmpty()) {
            val backBtn = ImageView(this).apply {
                setImageResource(R.drawable.ic_back)
                imageTintList = ColorStateList.valueOf(palette.fg)
                scaleType = ImageView.ScaleType.CENTER_INSIDE
                setPadding(dp(4), dp(6), dp(12), dp(6))
                contentDescription = "Back"
                setOnClickListener { finish() }
            }
            header.addView(backBtn, LinearLayout.LayoutParams(dp(36), dp(36)))
        }
        val title = TextView(this).apply {
            text = if (existing != null) "Edit machine" else "Add machine"
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 19f)
            setTextColor(palette.fg)
        }
        header.addView(title, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        root.addView(header)

        // Section 1: Quick Pair card
        root.addView(sectionLabel("Quick pair", palette.muted))
        val pairCard = makeCard(palette.surface, palette.border)
        pairCard.addView(
            makeActionRow(
                iconRes = R.drawable.ic_dir_add_host,
                iconTint = palette.accent,
                label = "Scan QR code",
                hint = "quartz serve --qr",
            ) { startQrScan() },
        )
        pairCard.addView(hairline(palette.border))
        pairCard.addView(
            makeActionRow(
                iconRes = R.drawable.ic_rail_attach,
                iconTint = palette.fg,
                label = "Paste pair link",
                hint = "quartz://pair",
            ) { pastePairingLink() },
        )
        pairCard.addView(hairline(palette.border))
        pairCard.addView(
            makeActionRow(
                iconRes = R.drawable.ic_spaces,
                iconTint = palette.fg,
                label = "Termux local",
                hint = "127.0.0.1:8765",
            ) {
                nameInput.setText("termux")
                urlInput.setText("http://127.0.0.1:8765")
                showStatus("Filled Termux localhost. Add token or tap Connect.", palette.muted)
            },
        )
        root.addView(pairCard)

        // Section 2: Connection card
        root.addView(sectionLabel("Connection", palette.muted))
        val connCard = makeCard(palette.surface, palette.border)

        fun addGroupedField(labelText: String, hintText: String, inputTypeFlags: Int): EditText {
            val fieldBox = LinearLayout(this).apply {
                orientation = LinearLayout.VERTICAL
                setPadding(dp(14), dp(10), dp(14), dp(10))
            }
            fieldBox.addView(
                TextView(this).apply {
                    text = labelText.uppercase()
                    typeface = Typeface.MONOSPACE
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 10f)
                    setTextColor(palette.muted)
                },
            )
            val et = EditText(this).apply {
                hint = hintText
                typeface = Typeface.MONOSPACE
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
                setTextColor(palette.fg)
                setHintTextColor(palette.muted)
                inputType = inputTypeFlags
                background = null
                maxLines = 1
                isSingleLine = true
                setPadding(0, dp(4), 0, dp(2))
            }
            fieldBox.addView(et, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT))
            connCard.addView(fieldBox)
            return et
        }

        nameInput = addGroupedField(
            "Machine name",
            "dw-yoga / mac-mini / vps",
            InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS,
        )
        connCard.addView(hairline(palette.border))
        urlInput = addGroupedField(
            "Server URL",
            "http://100.x.y.z:8765",
            InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI,
        )
        connCard.addView(hairline(palette.border))
        tokenInput = addGroupedField(
            "Bearer token",
            "optional if --no-auth",
            InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD,
        )
        root.addView(connCard)

        if (existing != null) {
            nameInput.setText(existing.name)
            urlInput.setText(existing.url)
            tokenInput.setText(existing.token)
        }

        statusLabel = TextView(this).apply {
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
            setTextColor(palette.muted)
            setPadding(dp(2), dp(12), dp(2), dp(4))
            visibility = View.GONE
        }
        root.addView(statusLabel)

        saveBtn = makeActionButton(
            label = if (existing != null) "Save Changes" else "Test & Connect",
            bgColor = palette.accent,
            fgColor = palette.accentFg,
            strokeColor = null,
            bold = true,
        ) { verifyAndSave() }
        root.addView(
            saveBtn,
            LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, dp(44)).apply {
                topMargin = dp(16)
            },
        )

        if (existing != null) {
            val deleteBtn = makeActionButton(
                label = "Remove Machine",
                bgColor = Color.TRANSPARENT,
                fgColor = palette.danger,
                strokeColor = palette.danger,
                bold = false,
            ) {
                Prefs.deleteMachine(this, existing.id)
                MachineStatusMonitor.refresh(this)
                setResult(RESULT_OK)
                finish()
            }
            root.addView(
                deleteBtn,
                LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, dp(42)).apply {
                    topMargin = dp(10)
                },
            )
        }

        setContentView(scroll)
    }

    override fun onResume() {
        super.onResume()
        MachineStatusMonitor.onForeground(this)
    }

    override fun onPause() {
        MachineStatusMonitor.onBackground(this)
        super.onPause()
    }

    private fun startQrScan() {
        val options = GmsBarcodeScannerOptions.Builder()
            .setBarcodeFormats(Barcode.FORMAT_QR_CODE)
            .enableAutoZoom()
            .build()
        val scanner = GmsBarcodeScanning.getClient(this, options)
        scanner.startScan()
            .addOnSuccessListener { barcode ->
                val raw = barcode.rawValue
                val parsed = PairingUri.parse(raw)
                if (parsed == null) {
                    showStatus("Not a Quartz pairing QR code.", palette.danger)
                    return@addOnSuccessListener
                }
                applyParsedPair(parsed)
            }
            .addOnFailureListener { exc ->
                showStatus(
                    "QR scanner unavailable (${exc.localizedMessage ?: "error"}). Use Paste pair link.",
                    palette.warn,
                )
            }
    }

    private fun pastePairingLink() {
        val cm = getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager
        val text = cm?.primaryClip?.getItemAt(0)?.coerceToText(this)?.toString()
        val parsed = PairingUri.parse(text)
        if (parsed == null) {
            Toast.makeText(this, "No quartz://pair link found in clipboard", Toast.LENGTH_SHORT).show()
            return
        }
        applyParsedPair(parsed)
    }

    private fun applyParsedPair(parsed: ParsedPair) {
        nameInput.setText(parsed.name)
        urlInput.setText(parsed.url)
        tokenInput.setText(parsed.token)
        showStatus("Paired ${parsed.name} — verifying connection…", palette.accent)
        verifyAndSave()
    }

    private fun verifyAndSave() {
        val url = Prefs.normalizeUrl(urlInput.text.toString())
        val token = tokenInput.text.toString().trim()
        val rawNameInput = nameInput.text.toString().trim()
        val name = rawNameInput.ifBlank { Prefs.defaultNameForUrl(url) }

        if (!url.startsWith("http://") && !url.startsWith("https://")) {
            showStatus("URL must start with http:// or https://", palette.danger)
            return
        }

        saveBtn.isEnabled = false
        showStatus("Checking $url…", palette.muted)
        val appCtx = applicationContext

        QuartzHttp.ioExecutor.execute {
            var verifiedName = name
            var warningMsg: String? = null
            try {
                val reqBuilder = Request.Builder().url("$url/api/info")
                if (token.isNotBlank()) reqBuilder.header("Authorization", "Bearer $token")
                QuartzHttp.testClient.newCall(reqBuilder.build()).execute().use { resp ->
                    when {
                        resp.isSuccessful -> {
                            val body = resp.body?.string().orEmpty()
                            val host = runCatching { JSONObject(body).optString("hostname") }.getOrDefault("")
                            if (rawNameInput.isBlank() && host.isNotBlank()) {
                                verifiedName = host
                            }
                        }
                        resp.code == 401 -> {
                            runOnUiThread {
                                if (isFinishing || isDestroyed) return@runOnUiThread
                                saveBtn.isEnabled = true
                                showStatus("Unauthorized (401) — check bearer token.", palette.danger)
                            }
                            return@execute
                        }
                        else -> warningMsg = "Server returned HTTP ${resp.code}; saved anyway."
                    }
                }
            } catch (exc: Exception) {
                warningMsg = "Saved offline (${exc.javaClass.simpleName})."
            }

            val saved = Prefs.upsertMachine(
                appCtx,
                id = editingId,
                name = verifiedName,
                url = url,
                token = token,
                makeActive = true,
            )
            runOnUiThread {
                if (isFinishing || isDestroyed) return@runOnUiThread
                if (warningMsg != null) {
                    Toast.makeText(this, warningMsg, Toast.LENGTH_SHORT).show()
                }
                val result = Intent().putExtra(EXTRA_RESULT_MACHINE_ID, saved.id)
                setResult(RESULT_OK, result)
                finish()
            }
        }
    }

    private fun showStatus(msg: String, color: Int) {
        statusLabel.text = msg
        statusLabel.setTextColor(color)
        statusLabel.visibility = View.VISIBLE
    }

    private fun makeActionRow(
        iconRes: Int,
        iconTint: Int,
        label: String,
        hint: String,
        onClick: () -> Unit,
    ): LinearLayout {
        return LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(12), dp(11), dp(14), dp(11))
            setOnClickListener { onClick() }

            val badge = ImageView(context).apply {
                setImageResource(iconRes)
                imageTintList = ColorStateList.valueOf(iconTint)
                scaleType = ImageView.ScaleType.CENTER_INSIDE
                setPadding(dp(6), dp(6), dp(6), dp(6))
                background = sharpBox(palette.surface2, null, 4f)
            }
            addView(badge, LinearLayout.LayoutParams(dp(28), dp(28)).apply { marginEnd = dp(12) })

            addView(
                TextView(context).apply {
                    text = label
                    typeface = Typeface.MONOSPACE
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
                    setTextColor(palette.fg)
                },
                LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f),
            )

            addView(TextView(context).apply {
                text = hint
                typeface = Typeface.MONOSPACE
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                setTextColor(palette.muted)
            })

            addView(
                ImageView(context).apply {
                    setImageResource(R.drawable.ic_rail_expand)
                    imageTintList = ColorStateList.valueOf(palette.muted)
                },
                LinearLayout.LayoutParams(dp(14), dp(14)).apply { marginStart = dp(6) },
            )
        }
    }

    private fun makeActionButton(
        label: String,
        bgColor: Int,
        fgColor: Int,
        strokeColor: Int?,
        bold: Boolean,
        onClick: () -> Unit,
    ): TextView {
        return TextView(this).apply {
            text = label
            gravity = Gravity.CENTER
            typeface = Typeface.MONOSPACE
            if (bold) setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setTextColor(fgColor)
            background = sharpBox(bgColor, strokeColor, 4f)
            setOnClickListener { onClick() }
        }
    }
}
