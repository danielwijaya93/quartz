package dev.quartz.mobile

import android.content.Context
import android.content.res.ColorStateList
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.text.TextUtils
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView

/**
 * Full-screen connecting / offline status overlay shown when a host cannot be reached.
 */
class OfflineOverlayView(
    context: Context,
    private val onOpenInbox: () -> Unit,
    private val onOpenSettings: () -> Unit,
    private val onRetry: () -> Unit,
) : LinearLayout(context) {

    private val inboxBtn: ImageView
    private val settingsBtn: ImageView
    private val card: LinearLayout
    private val statusDot: View
    private val statusBadge: TextView
    private val titleView: TextView
    private val subView: TextView
    private val cmdBox: LinearLayout
    private val cmdLabel: TextView
    private val cmdText: TextView
    private val retryBtn: TextView
    private val switchBtn: TextView

    init {
        orientation = VERTICAL
        visibility = GONE
        isClickable = true
        isFocusable = true

        val topBar = LinearLayout(context).apply {
            orientation = HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(14), dp(14), dp(14), dp(10))
        }
        inboxBtn = ImageView(context).apply {
            setImageResource(R.drawable.ic_inbox)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
            setPadding(dp(8), dp(8), dp(8), dp(8))
            contentDescription = "Inbox"
            setOnClickListener { onOpenInbox() }
        }
        settingsBtn = ImageView(context).apply {
            setImageResource(R.drawable.ic_settings)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
            setPadding(dp(8), dp(8), dp(8), dp(8))
            contentDescription = "Settings"
            setOnClickListener { onOpenSettings() }
        }
        topBar.addView(inboxBtn, LayoutParams(dp(36), dp(36)))
        topBar.addView(View(context), LayoutParams(0, 1, 1f))
        topBar.addView(settingsBtn, LayoutParams(dp(36), dp(36)))
        addView(topBar, LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT))

        val body = LinearLayout(context).apply {
            orientation = VERTICAL
            gravity = Gravity.CENTER
            setPadding(dp(20), dp(12), dp(20), dp(48))
        }
        card = LinearLayout(context).apply {
            orientation = VERTICAL
            setPadding(dp(20), dp(20), dp(20), dp(20))
        }

        val statusRow = LinearLayout(context).apply {
            orientation = HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(0, 0, 0, dp(10))
        }
        statusDot = View(context)
        statusBadge = TextView(context).apply {
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        }
        statusRow.addView(statusDot, LayoutParams(dp(7), dp(7)).apply { marginEnd = dp(8) })
        statusRow.addView(statusBadge, LayoutParams(0, LayoutParams.WRAP_CONTENT, 1f))

        titleView = TextView(context).apply {
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 17f)
            maxLines = 2
            ellipsize = TextUtils.TruncateAt.END
        }
        subView = TextView(context).apply {
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setPadding(0, dp(6), 0, dp(16))
        }

        cmdBox = LinearLayout(context).apply {
            orientation = VERTICAL
            setPadding(dp(12), dp(10), dp(12), dp(10))
        }
        cmdLabel = TextView(context).apply {
            text = "START ON HOST"
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 10f)
            setPadding(0, 0, 0, dp(4))
        }
        cmdText = TextView(context).apply {
            text = "quartz serve --tailscale"
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
        }
        cmdBox.addView(cmdLabel)
        cmdBox.addView(cmdText)

        val btnRow = LinearLayout(context).apply {
            orientation = HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(0, dp(18), 0, 0)
        }
        retryBtn = TextView(context).apply {
            text = "Retry"
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            gravity = Gravity.CENTER
            setPadding(dp(16), dp(11), dp(16), dp(11))
            setOnClickListener { onRetry() }
        }
        switchBtn = TextView(context).apply {
            text = "Inbox"
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            gravity = Gravity.CENTER
            setPadding(dp(16), dp(11), dp(16), dp(11))
            setOnClickListener { onOpenInbox() }
        }
        btnRow.addView(retryBtn, LayoutParams(0, LayoutParams.WRAP_CONTENT, 1f))
        btnRow.addView(
            switchBtn,
            LayoutParams(0, LayoutParams.WRAP_CONTENT, 1f).apply { marginStart = dp(10) },
        )

        card.addView(statusRow)
        card.addView(titleView)
        card.addView(subView)
        card.addView(cmdBox, LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT))
        card.addView(btnRow, LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT))

        body.addView(card, LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT))
        addView(body, LayoutParams(LayoutParams.MATCH_PARENT, 0, 1f))
    }

    fun setConnecting(machine: MachineProfile) {
        val cleanHost = machine.url.removePrefix("http://").removePrefix("https://")
        statusBadge.text = "CONNECTING · ${machine.name.uppercase()}"
        titleView.text = "Connecting to ${machine.name}…"
        subView.text = cleanHost
        retryBtn.text = "Connecting…"
        retryBtn.isEnabled = false
        retryBtn.alpha = 0.65f
    }

    fun showOffline(machine: MachineProfile?, reason: String) {
        val cleanHost = machine?.url?.removePrefix("http://")?.removePrefix("https://").orEmpty()
        val isLocal = cleanHost.startsWith("127.0.0.1") || cleanHost.startsWith("localhost")
        val friendly = QuartzFormat.friendlyOfflineReason(reason)
        statusBadge.text = if (machine != null) "OFFLINE · ${machine.name.uppercase()}" else "OFFLINE"
        titleView.text = if (machine != null) "Cannot reach ${machine.name}" else "Server offline"
        subView.text = if (cleanHost.isNotEmpty()) "$cleanHost · $friendly" else friendly
        cmdText.text = if (isLocal) "quartz serve" else "quartz serve --tailscale"
        retryBtn.text = "Retry"
        retryBtn.isEnabled = true
        retryBtn.alpha = 1f
        visibility = VISIBLE
    }

    fun applyTheme(dark: Boolean) {
        val bgColor = if (dark) Color.parseColor("#0C0E11") else Color.parseColor("#F7F7F5")
        val textPrimary = if (dark) Color.parseColor("#E4E7EC") else Color.parseColor("#141619")
        val textMuted = if (dark) Color.parseColor("#8B93A1") else Color.parseColor("#555B65")
        val surface = if (dark) Color.parseColor("#151920") else Color.parseColor("#FFFFFF")
        val surface2 = if (dark) Color.parseColor("#1C212B") else Color.parseColor("#EEEFE9")
        val border = if (dark) Color.parseColor("#252B36") else Color.parseColor("#D2D4CC")
        val accent = if (dark) Color.parseColor("#2DD4BF") else Color.parseColor("#0A7E8C")
        val accentFg = if (dark) Color.parseColor("#051816") else Color.parseColor("#FFFFFF")

        setBackgroundColor(bgColor)
        inboxBtn.imageTintList = ColorStateList.valueOf(textPrimary)
        settingsBtn.imageTintList = ColorStateList.valueOf(textMuted)
        card.background = sharpBox(surface, border, 6f)
        statusDot.background = GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = dpF(1.5f)
            setColor(Color.TRANSPARENT)
            setStroke(dp(1), textMuted)
        }
        statusBadge.setTextColor(textMuted)
        titleView.setTextColor(textPrimary)
        subView.setTextColor(textMuted)
        cmdBox.background = sharpBox(surface2, border, 4f)
        cmdLabel.setTextColor(textMuted)
        cmdText.setTextColor(accent)
        retryBtn.setTextColor(accentFg)
        retryBtn.background = sharpBox(accent, null, 6f)
        switchBtn.setTextColor(textPrimary)
        switchBtn.background = sharpBox(surface2, border, 6f)
    }
}
