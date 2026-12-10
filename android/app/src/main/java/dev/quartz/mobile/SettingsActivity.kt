package dev.quartz.mobile

import android.graphics.Color
import android.graphics.Typeface
import android.os.Bundle
import android.text.InputType
import android.view.Gravity
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity

class SettingsActivity : AppCompatActivity() {

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        val pad = (20 * resources.displayMetrics.density).toInt()
        val gap = (12 * resources.displayMetrics.density).toInt()

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(pad, pad * 2, pad, pad)
            setBackgroundColor(Color.parseColor("#0B0D12"))
        }

        val title = TextView(this).apply {
            text = "quartz · connection"
            textSize = 20f
            typeface = Typeface.MONOSPACE
            setTextColor(Color.parseColor("#22D3EE"))
        }
        root.addView(title)

        fun label(text: String): TextView = TextView(this).apply {
            this.text = text
            textSize = 13f
            typeface = Typeface.MONOSPACE
            setTextColor(Color.parseColor("#7D879B"))
            setPadding(0, gap, 0, gap / 3)
        }

        val urlInput = EditText(this).apply {
            hint = "http://100.x.x.x:8765"
            setText(Prefs.getServerUrl(this@SettingsActivity))
            typeface = Typeface.MONOSPACE
            setTextColor(Color.parseColor("#E6EBF4"))
            setHintTextColor(Color.parseColor("#6B7280"))
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
        }
        root.addView(label("Server URL (Tailscale or Termux)"))
        root.addView(urlInput)

        val termuxBtn = Button(this).apply {
            text = "Use Termux localhost (127.0.0.1:8765)"
            typeface = Typeface.MONOSPACE
            isAllCaps = false
            setOnClickListener {
                urlInput.setText("http://127.0.0.1:8765")
            }
        }
        root.addView(termuxBtn)

        val tokenInput = EditText(this).apply {
            hint = "Bearer token (from quartz serve)"
            setText(Prefs.getToken(this@SettingsActivity))
            typeface = Typeface.MONOSPACE
            setTextColor(Color.parseColor("#E6EBF4"))
            setHintTextColor(Color.parseColor("#6B7280"))
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
        }
        root.addView(label("Bearer Token"))
        root.addView(tokenInput)

        val notifyCheck = CheckBox(this).apply {
            text = "Background notifications (Foreground Service)"
            isChecked = Prefs.isNotificationsEnabled(this@SettingsActivity)
            setTextColor(Color.parseColor("#E6EBF4"))
            setPadding(0, gap, 0, gap)
        }
        root.addView(notifyCheck)

        val saveBtn = Button(this).apply {
            text = "Save & Connect"
            typeface = Typeface.MONOSPACE
            isAllCaps = false
            setBackgroundColor(Color.parseColor("#22D3EE"))
            setTextColor(Color.parseColor("#071318"))
            gravity = Gravity.CENTER
            setOnClickListener {
                val url = urlInput.text.toString().trim()
                if (!url.startsWith("http://") && !url.startsWith("https://")) {
                    Toast.makeText(
                        this@SettingsActivity,
                        "URL must start with http:// or https://",
                        Toast.LENGTH_SHORT
                    ).show()
                    return@setOnClickListener
                }
                Prefs.save(
                    this@SettingsActivity,
                    serverUrl = url,
                    token = tokenInput.text.toString(),
                    notificationsEnabled = notifyCheck.isChecked
                )
                setResult(RESULT_OK)
                finish()
            }
        }
        root.addView(saveBtn)

        val scroll = ScrollView(this).apply {
            setBackgroundColor(Color.parseColor("#0B0D12"))
            addView(root)
        }
        setContentView(scroll)
    }
}
