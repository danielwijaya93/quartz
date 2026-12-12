package dev.quartz.mobile

import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.res.ColorStateList
import android.content.res.Configuration
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.net.Uri
import android.os.Bundle
import android.text.InputType
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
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

    private var colorMuted = Color.parseColor("#8B93A1")
    private var colorAccent = Color.parseColor("#2DD4BF")
    private var colorDanger = Color.parseColor("#F87171")
    private var colorWarn = Color.parseColor("#EAB308")

    private val testClient = OkHttpClient.Builder()
        .connectTimeout(5, TimeUnit.SECONDS)
        .readTimeout(5, TimeUnit.SECONDS)
        .build()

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

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        WindowCompat.setDecorFitsSystemWindows(window, false)

        val dark = isDark()
        val bg = if (dark) Color.parseColor("#0C0E11") else Color.parseColor("#F7F7F5")
        val cardBg = if (dark) Color.parseColor("#151920") else Color.parseColor("#FFFFFF")
        val badgeBg = if (dark) Color.parseColor("#1C212B") else Color.parseColor("#EEEFE9")
        val border = if (dark) Color.parseColor("#252B36") else Color.parseColor("#D2D4CC")
        val fg = if (dark) Color.parseColor("#E4E7EC") else Color.parseColor("#141619")
        colorMuted = if (dark) Color.parseColor("#8B93A1") else Color.parseColor("#555B65")
        colorAccent = if (dark) Color.parseColor("#2DD4BF") else Color.parseColor("#0A7E8C")
        val accentFg = if (dark) Color.parseColor("#051816") else Color.parseColor("#FFFFFF")
        colorDanger = if (dark) Color.parseColor("#F87171") else Color.parseColor("#C62828")
        colorWarn = if (dark) Color.parseColor("#EAB308") else Color.parseColor("#A16207")

        val controller = WindowInsetsControllerCompat(window, window.decorView)
        controller.isAppearanceLightStatusBars = !dark
        controller.isAppearanceLightNavigationBars = !dark

        editingId = intent.getStringExtra(EXTRA_MACHINE_ID)
        val existing = Prefs.getMachineById(this, editingId)

        val scroll = ScrollView(this).apply {
            setBackgroundColor(bg)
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
                imageTintList = ColorStateList.valueOf(fg)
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
            setTextColor(fg)
        }
        header.addView(title, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        root.addView(header)

        // Section 1: Quick Pair card
        root.addView(sectionLabel("Quick pair", colorMuted))
        val pairCard = makeCard(cardBg, border)
        pairCard.addView(
            makeActionRow(
                iconRes = R.drawable.ic_dir_add_host,
                iconTint = colorAccent,
                badgeBg = badgeBg,
                label = "Scan QR code",
                hint = "quartz serve --qr",
                fg = fg,
                muted = colorMuted,
            ) { startQrScan() },
        )
        pairCard.addView(hairline(border))
        pairCard.addView(
            makeActionRow(
                iconRes = R.drawable.ic_rail_attach,
                iconTint = fg,
                badgeBg = badgeBg,
                label = "Paste pair link",
                hint = "quartz://pair",
                fg = fg,
                muted = colorMuted,
            ) { pastePairingLink() },
        )
        pairCard.addView(hairline(border))
        pairCard.addView(
            makeActionRow(
                iconRes = R.drawable.ic_spaces,
                iconTint = fg,
                badgeBg = badgeBg,
                label = "Termux local",
                hint = "127.0.0.1:8765",
                fg = fg,
                muted = colorMuted,
            ) {
                nameInput.setText("termux")
                urlInput.setText("http://127.0.0.1:8765")
                showStatus("Filled Termux localhost. Add token or tap Connect.", colorMuted)
            },
        )
        root.addView(pairCard)

        // Section 2: Connection card
        root.addView(sectionLabel("Connection", colorMuted))
        val connCard = makeCard(cardBg, border)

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
                    setTextColor(colorMuted)
                },
            )
            val et = EditText(this).apply {
                hint = hintText
                typeface = Typeface.MONOSPACE
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
                setTextColor(fg)
                setHintTextColor(colorMuted)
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
        connCard.addView(hairline(border))
        urlInput = addGroupedField(
            "Server URL",
            "http://100.x.y.z:8765",
            InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI,
        )
        connCard.addView(hairline(border))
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
            setTextColor(colorMuted)
            setPadding(dp(2), dp(12), dp(2), dp(4))
            visibility = View.GONE
        }
        root.addView(statusLabel)

        saveBtn = makeActionButton(
            label = if (existing != null) "Save Changes" else "Test & Connect",
            bgColor = colorAccent,
            fgColor = accentFg,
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
                fgColor = colorDanger,
                strokeColor = colorDanger,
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
                    showStatus("Not a Quartz pairing QR code.", colorDanger)
                    return@addOnSuccessListener
                }
                applyParsedPair(parsed)
            }
            .addOnFailureListener { exc ->
                showStatus(
                    "QR scanner unavailable (${exc.localizedMessage ?: "error"}). Use Paste pair link.",
                    colorWarn,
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
        showStatus("Paired ${parsed.name} — verifying connection…", colorAccent)
        verifyAndSave()
    }

    private fun verifyAndSave() {
        val url = Prefs.normalizeUrl(urlInput.text.toString())
        val token = tokenInput.text.toString().trim()
        val name = nameInput.text.toString().trim().ifBlank { Prefs.defaultNameForUrl(url) }

        if (!url.startsWith("http://") && !url.startsWith("https://")) {
            showStatus("URL must start with http:// or https://", colorDanger)
            return
        }

        saveBtn.isEnabled = false
        showStatus("Checking $url…", colorMuted)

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
                                showStatus("Unauthorized (401) — check bearer token.", colorDanger)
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

    private fun makeActionRow(
        iconRes: Int,
        iconTint: Int,
        badgeBg: Int,
        label: String,
        hint: String,
        fg: Int,
        muted: Int,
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
                text = hint
                typeface = Typeface.MONOSPACE
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                setTextColor(muted)
            })

            addView(
                ImageView(context).apply {
                    setImageResource(R.drawable.ic_rail_expand)
                    imageTintList = ColorStateList.valueOf(muted)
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
            background = GradientDrawable().apply {
                shape = GradientDrawable.RECTANGLE
                cornerRadius = dpF(4f)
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
