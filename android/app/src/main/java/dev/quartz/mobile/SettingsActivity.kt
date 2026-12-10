package dev.quartz.mobile

import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.net.Uri
import android.os.Bundle
import android.text.InputType
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.widget.EditText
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
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONObject
import java.util.concurrent.TimeUnit
import kotlin.math.roundToInt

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
 * Supports 1-tap QR code scanning (Google Code Scanner), Paste Pairing Link,
 * Termux localhost shortcut, and manual configuration with live connection test.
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

    private val testClient = OkHttpClient.Builder()
        .connectTimeout(5, TimeUnit.SECONDS)
        .readTimeout(5, TimeUnit.SECONDS)
        .build()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        WindowCompat.setDecorFitsSystemWindows(window, false)
        val controller = WindowInsetsControllerCompat(window, window.decorView)
        controller.isAppearanceLightStatusBars = false
        controller.isAppearanceLightNavigationBars = false

        editingId = intent.getStringExtra(EXTRA_MACHINE_ID)
        val existing = Prefs.getMachineById(this, editingId)

        val bgDark = Color.parseColor("#0B0D12")
        val surface = Color.parseColor("#131823")
        val border = Color.parseColor("#263042")
        val textPrimary = Color.parseColor("#E6EBF4")
        val textMuted = Color.parseColor("#7D879B")
        val accent = Color.parseColor("#22D3EE")
        val accentFg = Color.parseColor("#071318")
        val danger = Color.parseColor("#F87171")

        val scroll = ScrollView(this).apply {
            setBackgroundColor(bgDark)
            isFillViewport = true
        }

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(20), dp(16), dp(20), dp(24))
        }
        scroll.addView(root)

        ViewCompat.setOnApplyWindowInsetsListener(scroll) { v, insets ->
            val sys = insets.getInsets(WindowInsetsCompat.Type.systemBars())
            val ime = insets.getInsets(WindowInsetsCompat.Type.ime())
            v.setPadding(sys.left, sys.top, sys.right, maxOf(sys.bottom, ime.bottom))
            WindowInsetsCompat.CONSUMED
        }

        // Top header row
        val header = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        val title = TextView(this).apply {
            text = if (existing != null) "edit machine" else "add machine"
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 18f)
            setTextColor(textPrimary)
        }
        header.addView(title, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))

        if (Prefs.getMachines(this).isNotEmpty()) {
            val closeBtn = TextView(this).apply {
                text = "✕"
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 18f)
                setTextColor(textMuted)
                setPadding(dp(12), dp(6), dp(4), dp(6))
                setOnClickListener { finish() }
            }
            header.addView(closeBtn)
        }
        root.addView(header)

        val subtitle = TextView(this).apply {
            text = "Run `quartz serve --tailscale` (or `--qr`) on any machine, then scan."
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
            setTextColor(textMuted)
            setPadding(0, dp(6), 0, dp(16))
        }
        root.addView(subtitle)

        // Primary CTA: Scan QR Code
        val scanBtn = makePillButton(
            label = "Scan QR Code",
            bgColor = accent,
            fgColor = accentFg,
            strokeColor = null,
            bold = true,
        ) { startQrScan() }
        root.addView(scanBtn, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, dp(48)))

        // Secondary quick actions row: Paste Pair Link + Termux
        val quickRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            setPadding(0, dp(10), 0, dp(18))
        }
        val pasteBtn = makePillButton(
            label = "Paste pair link",
            bgColor = surface,
            fgColor = textPrimary,
            strokeColor = border,
            bold = false,
        ) { pastePairingLink() }
        val termuxBtn = makePillButton(
            label = "Termux local",
            bgColor = surface,
            fgColor = textPrimary,
            strokeColor = border,
            bold = false,
        ) {
            nameInput.setText("termux")
            urlInput.setText("http://127.0.0.1:8765")
            showStatus("Filled Termux localhost. Add token or tap Connect.", textMuted)
        }
        quickRow.addView(pasteBtn, LinearLayout.LayoutParams(0, dp(42), 1f))
        quickRow.addView(
            termuxBtn,
            LinearLayout.LayoutParams(0, dp(42), 1f).apply { marginStart = dp(8) },
        )
        root.addView(quickRow)

        // Divider label
        val manualHeading = TextView(this).apply {
            text = "OR CONFIGURE MANUALLY"
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            setTextColor(textMuted)
            setPadding(0, 0, 0, dp(6))
        }
        root.addView(manualHeading)

        fun addFieldLabel(labelText: String) {
            root.addView(
                TextView(this).apply {
                    text = labelText
                    typeface = Typeface.MONOSPACE
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                    setTextColor(textMuted)
                    setPadding(0, dp(10), 0, dp(4))
                },
            )
        }

        fun makeInput(hintText: String, inputTypeFlags: Int): EditText {
            return EditText(this).apply {
                hint = hintText
                typeface = Typeface.MONOSPACE
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
                setTextColor(textPrimary)
                setHintTextColor(Color.parseColor("#546075"))
                inputType = inputTypeFlags
                setPadding(dp(12), dp(10), dp(12), dp(10))
                background = GradientDrawable().apply {
                    shape = GradientDrawable.RECTANGLE
                    cornerRadius = dpF(10f)
                    setColor(surface)
                    setStroke(dp(1), border)
                }
            }
        }

        addFieldLabel("Machine name")
        nameInput = makeInput(
            "desktop / mac-mini / vps",
            InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS,
        )
        root.addView(nameInput)

        addFieldLabel("Server URL")
        urlInput = makeInput(
            "http://100.x.y.z:8765",
            InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI,
        )
        root.addView(urlInput)

        addFieldLabel("Bearer token")
        tokenInput = makeInput(
            "optional if --no-auth",
            InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD,
        )
        root.addView(tokenInput)

        if (existing != null) {
            nameInput.setText(existing.name)
            urlInput.setText(existing.url)
            tokenInput.setText(existing.token)
        }

        statusLabel = TextView(this).apply {
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setTextColor(textMuted)
            setPadding(0, dp(12), 0, dp(6))
            visibility = View.GONE
        }
        root.addView(statusLabel)

        saveBtn = makePillButton(
            label = if (existing != null) "Save Changes" else "Test & Connect",
            bgColor = accent,
            fgColor = accentFg,
            strokeColor = null,
            bold = true,
        ) { verifyAndSave() }
        root.addView(
            saveBtn,
            LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, dp(46)).apply {
                topMargin = dp(12)
            },
        )

        if (existing != null) {
            val deleteBtn = makePillButton(
                label = "Remove Machine",
                bgColor = Color.TRANSPARENT,
                fgColor = danger,
                strokeColor = danger,
                bold = false,
            ) {
                Prefs.deleteMachine(this, existing.id)
                NotificationService.start(this)
                setResult(RESULT_OK)
                finish()
            }
            root.addView(
                deleteBtn,
                LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, dp(42)).apply {
                    topMargin = dp(12)
                },
            )
        }

        setContentView(scroll)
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
                    showStatus("Not a Quartz pairing QR code.", Color.parseColor("#F87171"))
                    return@addOnSuccessListener
                }
                applyParsedPair(parsed)
            }
            .addOnFailureListener { exc ->
                showStatus(
                    "QR scanner unavailable (${exc.localizedMessage ?: "error"}). Use Paste Pair Link.",
                    Color.parseColor("#FBBF24"),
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
        showStatus("Paired ${parsed.name} — verifying connection…", Color.parseColor("#22D3EE"))
        verifyAndSave()
    }

    private fun verifyAndSave() {
        val url = Prefs.normalizeUrl(urlInput.text.toString())
        val token = tokenInput.text.toString().trim()
        val name = nameInput.text.toString().trim().ifBlank { Prefs.defaultNameForUrl(url) }

        if (!url.startsWith("http://") && !url.startsWith("https://")) {
            showStatus("URL must start with http:// or https://", Color.parseColor("#F87171"))
            return
        }

        saveBtn.isEnabled = false
        showStatus("Checking $url…", Color.parseColor("#7D879B"))

        Thread {
            var verifiedName = name
            var warningMsg: String? = null
            try {
                val reqBuilder = Request.Builder().url("$url/api/info")
                if (token.isNotBlank()) reqBuilder.header("Authorization", "Bearer $token")
                testClient.newCall(reqBuilder.build()).execute().use { resp ->
                    when {
                        resp.isSuccessful -> {
                            val body = resp.body?.string().orEmpty()
                            val host = runCatching { JSONObject(body).optString("hostname") }.getOrDefault("")
                            if (nameInput.text.toString().isBlank() && host.isNotBlank()) {
                                verifiedName = host
                            }
                        }
                        resp.code == 401 -> {
                            runOnUiThread {
                                saveBtn.isEnabled = true
                                showStatus("Unauthorized (401) — check bearer token.", Color.parseColor("#F87171"))
                            }
                            return@Thread
                        }
                        else -> warningMsg = "Server returned HTTP ${resp.code}; saved anyway."
                    }
                }
            } catch (exc: Exception) {
                warningMsg = "Saved offline (${exc.javaClass.simpleName})."
            }

            val saved = Prefs.upsertMachine(
                this,
                id = editingId,
                name = verifiedName,
                url = url,
                token = token,
                makeActive = true,
            )
            runOnUiThread {
                if (warningMsg != null) {
                    Toast.makeText(this, warningMsg, Toast.LENGTH_SHORT).show()
                }
                val result = Intent().putExtra(EXTRA_RESULT_MACHINE_ID, saved.id)
                setResult(RESULT_OK, result)
                finish()
            }
        }.start()
    }

    private fun showStatus(msg: String, color: Int) {
        statusLabel.text = msg
        statusLabel.setTextColor(color)
        statusLabel.visibility = View.VISIBLE
    }

    private fun makePillButton(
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
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
            setTextColor(fgColor)
            background = GradientDrawable().apply {
                shape = GradientDrawable.RECTANGLE
                cornerRadius = dpF(12f)
                setColor(bgColor)
                if (strokeColor != null) setStroke(dp(1), strokeColor)
            }
            setOnClickListener { onClick() }
        }
    }

    private fun dp(value: Int): Int =
        TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value.toFloat(), resources.displayMetrics)
            .roundToInt()

    private fun dpF(value: Float): Float =
        TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value, resources.displayMetrics)
}
