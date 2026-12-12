package dev.quartz.mobile

import android.annotation.SuppressLint
import android.content.Context
import android.content.res.ColorStateList
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.RippleDrawable
import android.os.Handler
import android.os.Looper
import android.util.AttributeSet
import android.util.TypedValue
import android.view.Gravity
import android.view.HapticFeedbackConstants
import android.view.MotionEvent
import android.view.VelocityTracker
import android.view.View
import android.view.ViewConfiguration
import android.widget.FrameLayout
import android.widget.HorizontalScrollView
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView
import kotlin.math.abs
import kotlin.math.hypot
import kotlin.math.roundToInt

/**
 * Floating two-pill helper bar anchored above the user's soft keyboard.
 *
 * Left pill: 4-page swipeable carousel of terminal helper keys with dot indicators,
 * plus an inline 4-arrow row toggled by tapping the D-pad icon (which also supports
 * direct press-and-drag directional swipes with auto-repeat).
 *
 * Right pill: keyboard-dismiss button.
 */
class TerminalAccessoryBar @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
) : LinearLayout(context, attrs) {

    interface Listener {
        fun onSendInput(data: String)
        fun onModifiersChanged(ctrl: Boolean, alt: Boolean)
        fun onHideKeyboard()
    }

    var listener: Listener? = null

    private data class Palette(
        val pillFill: Int,
        val pillStroke: Int,
        val keyText: Int,
        val iconTint: Int,
        val accent: Int,
        val accentBg: Int,
        val ripple: Int,
        val dotActive: Int,
        val dotInactive: Int,
    )

    private val darkPalette = Palette(
        pillFill = Color.parseColor("#111419"),
        pillStroke = Color.parseColor("#252B36"),
        keyText = Color.parseColor("#E4E7EC"),
        iconTint = Color.parseColor("#E4E7EC"),
        accent = Color.parseColor("#2DD4BF"),
        accentBg = Color.parseColor("#262DD4BF"),
        ripple = Color.parseColor("#26FFFFFF"),
        dotActive = Color.parseColor("#E4E7EC"),
        dotInactive = Color.parseColor("#4B5568"),
    )

    private val lightPalette = Palette(
        pillFill = Color.parseColor("#EEEFE9"),
        pillStroke = Color.parseColor("#D2D4CC"),
        keyText = Color.parseColor("#141619"),
        iconTint = Color.parseColor("#141619"),
        accent = Color.parseColor("#0A7E8C"),
        accentBg = Color.parseColor("#1F0A7E8C"),
        ripple = Color.parseColor("#1A000000"),
        dotActive = Color.parseColor("#141619"),
        dotInactive = Color.parseColor("#B4B7AD"),
    )

    private var isDarkTheme = true
    private var palette = darkPalette

    private var ctrlArmed = false
    private var altArmed = false
    private var dpadExpanded = false

    private val mainHandler = Handler(Looper.getMainLooper())

    private val leftPill: FrameLayout
    private val pager: SnappingPager
    private val pagesRow: LinearLayout
    private val dotsRow: LinearLayout
    private val dots = mutableListOf<View>()
    private val inlineArrowRow: LinearLayout
    private val rightPill: FrameLayout
    private val hideKeyboardIcon: ImageView

    private lateinit var ctrlButton: TextView
    private lateinit var altButton: TextView
    private lateinit var dpadIcon: ImageView

    private val themedKeyTextViews = mutableListOf<TextView>()
    private val pageContainers = mutableListOf<LinearLayout>()

    init {
        orientation = HORIZONTAL
        gravity = Gravity.CENTER_VERTICAL
        isFocusable = false
        isFocusableInTouchMode = false
        clipChildren = false
        clipToPadding = false
        setPadding(dp(12), dp(6), dp(12), dp(8))

        // Left swipeable pill
        leftPill = FrameLayout(context).apply {
            isFocusable = false
            isFocusableInTouchMode = false
            elevation = dpF(2f)
            clipToOutline = true
        }
        val leftLp = LayoutParams(0, dp(48), 1f)
        addView(leftPill, leftLp)

        pagesRow = LinearLayout(context).apply {
            orientation = HORIZONTAL
            isFocusable = false
            isFocusableInTouchMode = false
        }

        pager = SnappingPager(context).apply {
            isHorizontalScrollBarEnabled = false
            isFillViewport = true
            overScrollMode = OVER_SCROLL_NEVER
            isFocusable = false
            isFocusableInTouchMode = false
            addView(
                pagesRow,
                FrameLayout.LayoutParams(
                    FrameLayout.LayoutParams.WRAP_CONTENT,
                    FrameLayout.LayoutParams.MATCH_PARENT,
                ),
            )
            onPageChanged = { idx -> updateDots(idx) }
        }
        leftPill.addView(
            pager,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
            ),
        )

        // Build the 4 pages matching the reference layout
        buildPage1()
        buildPage2()
        buildPage3()
        buildPage4()

        // 4 page-indicator dots centered near the bottom of the left pill
        dotsRow = LinearLayout(context).apply {
            orientation = HORIZONTAL
            gravity = Gravity.CENTER
            isFocusable = false
            isFocusableInTouchMode = false
        }
        val dotSize = dp(4)
        val dotGap = dp(4)
        repeat(4) { i ->
            val dot = View(context).apply {
                isFocusable = false
                isFocusableInTouchMode = false
            }
            val dlp = LayoutParams(dotSize, dotSize).apply {
                if (i > 0) marginStart = dotGap
            }
            dotsRow.addView(dot, dlp)
            dots.add(dot)
        }
        leftPill.addView(
            dotsRow,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.WRAP_CONTENT,
                FrameLayout.LayoutParams.WRAP_CONTENT,
                Gravity.BOTTOM or Gravity.CENTER_HORIZONTAL,
            ).apply {
                bottomMargin = dp(4)
            },
        )

        // Inline 4-arrow overlay (toggled by tapping the D-pad icon)
        inlineArrowRow = buildInlineArrowRow()
        inlineArrowRow.visibility = GONE
        leftPill.addView(
            inlineArrowRow,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
            ),
        )

        // Right keyboard-hide pill
        rightPill = FrameLayout(context).apply {
            isFocusable = false
            isFocusableInTouchMode = false
            elevation = dpF(2f)
            clipToOutline = true
            isClickable = true
            contentDescription = "Hide keyboard"
            setOnClickListener {
                performHaptic()
                listener?.onHideKeyboard()
            }
        }
        hideKeyboardIcon = ImageView(context).apply {
            setImageResource(R.drawable.ic_keyboard_hide)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
            isFocusable = false
            isFocusableInTouchMode = false
        }
        rightPill.addView(
            hideKeyboardIcon,
            FrameLayout.LayoutParams(dp(22), dp(22), Gravity.CENTER),
        )
        val rightLp = LayoutParams(dp(52), dp(48)).apply {
            marginStart = dp(8)
        }
        addView(rightPill, rightLp)

        applyTheme(dark = true)
        updateDots(0)
    }

    fun applyTheme(dark: Boolean) {
        isDarkTheme = dark
        val resolvedAccent = QuartzTheme.resolveAccent(context, dark)
        val base = if (dark) darkPalette else lightPalette
        palette = base.copy(accent = resolvedAccent.accent, accentBg = resolvedAccent.accentSoft)

        leftPill.background = makePillBackground(palette.pillFill, palette.pillStroke)
        rightPill.background = makeRipplePill(palette.pillFill, palette.pillStroke, palette.ripple)
        hideKeyboardIcon.imageTintList = ColorStateList.valueOf(palette.iconTint)
        dpadIcon.imageTintList = ColorStateList.valueOf(palette.iconTint)

        for (tv in themedKeyTextViews) {
            if (tv !== ctrlButton && tv !== altButton) {
                tv.setTextColor(palette.keyText)
                tv.background = makeKeyRipple(palette.ripple)
            }
        }
        refreshModifierStyles()
        updateDots(pager.currentPage)
    }

    fun setModifiers(ctrl: Boolean, alt: Boolean) {
        ctrlArmed = ctrl
        altArmed = alt
        refreshModifierStyles()
    }

    private fun refreshModifierStyles() {
        styleModifierButton(ctrlButton, ctrlArmed)
        styleModifierButton(altButton, altArmed)
    }

    private fun styleModifierButton(btn: TextView, armed: Boolean) {
        if (armed) {
            btn.setTextColor(palette.accent)
            btn.setTypeface(Typeface.MONOSPACE, Typeface.BOLD)
            val bg = GradientDrawable().apply {
                shape = GradientDrawable.RECTANGLE
                cornerRadius = dpF(4f)
                setColor(palette.accentBg)
            }
            btn.background = RippleDrawable(ColorStateList.valueOf(palette.ripple), bg, bg)
        } else {
            btn.setTextColor(palette.keyText)
            btn.setTypeface(Typeface.MONOSPACE, Typeface.NORMAL)
            btn.background = makeKeyRipple(palette.ripple)
        }
    }

    private fun createPageContainer(): LinearLayout {
        val page = LinearLayout(context).apply {
            orientation = HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            isFocusable = false
            isFocusableInTouchMode = false
            setPadding(dp(8), 0, dp(8), dp(6))
        }
        pageContainers.add(page)
        pagesRow.addView(page, LayoutParams(0, LayoutParams.MATCH_PARENT))
        return page
    }

    private fun clearArmedModifiers() {
        if (!ctrlArmed && !altArmed) return
        ctrlArmed = false
        altArmed = false
        refreshModifierStyles()
        listener?.onModifiersChanged(false, false)
    }

    private fun buildPage1() {
        val page = createPageContainer()
        page.addView(makeKeyButton("esc") {
            clearArmedModifiers()
            send("\u001b")
        }, slotLp())
        ctrlButton = makeKeyButton("ctrl") {
            ctrlArmed = !ctrlArmed
            refreshModifierStyles()
            listener?.onModifiersChanged(ctrlArmed, altArmed)
        }
        page.addView(ctrlButton, slotLp())
        altButton = makeKeyButton("alt") {
            altArmed = !altArmed
            refreshModifierStyles()
            listener?.onModifiersChanged(ctrlArmed, altArmed)
        }
        page.addView(altButton, slotLp())
        page.addView(makeKeyButton("tab") {
            val seq = if (altArmed) "\u001b\t" else "\t"
            clearArmedModifiers()
            send(seq)
        }, slotLp())
        page.addView(makeKeyButton("⇧tab") {
            clearArmedModifiers()
            send("\u001b[Z")
        }, slotLp())
    }

    private fun buildPage2() {
        val page = createPageContainer()
        page.addView(buildDpadKey(), slotLp())
        page.addView(makeKeyButton("^C") { clearArmedModifiers(); send("\u0003") }, slotLp())
        page.addView(makeKeyButton("^D") { clearArmedModifiers(); send("\u0004") }, slotLp())
        page.addView(makeKeyButton("^Z") { clearArmedModifiers(); send("\u001a") }, slotLp())
        page.addView(makeKeyButton("^L") { clearArmedModifiers(); send("\u000c") }, slotLp())
    }

    private fun buildPage3() {
        val page = createPageContainer()
        page.addView(makeKeyButton("|") { sendCharKey("|") }, slotLp())
        page.addView(makeKeyButton("~") { sendCharKey("~") }, slotLp())
        page.addView(makeKeyButton("/") { sendCharKey("/") }, slotLp())
        page.addView(makeKeyButton("-") { sendCharKey("-") }, slotLp())
        page.addView(makeKeyButton("home") { sendCsiCursor('H') }, slotLp())
    }

    private fun buildPage4() {
        val page = createPageContainer()
        page.addView(makeKeyButton("end") { sendCsiCursor('F') }, slotLp())
        page.addView(makeKeyButton("pgup") { sendCsiTilde(5) }, slotLp())
        page.addView(makeKeyButton("pgdn") { sendCsiTilde(6) }, slotLp())
        // Two empty slots keep the 3 keys aligned to the same 5-column grid
        repeat(2) {
            page.addView(View(context).apply {
                isFocusable = false
                isFocusableInTouchMode = false
            }, slotLp())
        }
    }

    private fun sendCharKey(ch: String) {
        val seq = QuartzWebView.encodeModifiedText(ch, ctrlArmed, altArmed)
        clearArmedModifiers()
        send(seq)
    }

    private fun sendCsiCursor(finalByte: Char) {
        val seq = QuartzWebView.encodeCsiCursorKey(finalByte, ctrlArmed, altArmed)
        clearArmedModifiers()
        send(seq)
    }

    private fun sendCsiTilde(code: Int) {
        val seq = QuartzWebView.encodeCsiTildeKey(code, ctrlArmed, altArmed)
        clearArmedModifiers()
        send(seq)
    }

    @SuppressLint("ClickableViewAccessibility")
    private fun buildDpadKey(): View {
        val container = FrameLayout(context).apply {
            isFocusable = false
            isFocusableInTouchMode = false
            contentDescription = "Arrow keys (drag or tap)"
        }
        dpadIcon = ImageView(context).apply {
            setImageResource(R.drawable.ic_dpad)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
            isFocusable = false
            isFocusableInTouchMode = false
        }
        container.addView(dpadIcon, FrameLayout.LayoutParams(dp(20), dp(20), Gravity.CENTER))

        val dragThresholdPx = dpF(16f)
        var downX = 0f
        var downY = 0f
        var isDragging = false
        var activeSeq: String? = null

        val repeatRunnable = object : Runnable {
            override fun run() {
                val seq = activeSeq ?: return
                performHaptic()
                send(seq)
                mainHandler.postDelayed(this, 130L)
            }
        }

        fun stopDrag() {
            mainHandler.removeCallbacks(repeatRunnable)
            activeSeq = null
            dpadIcon.imageTintList = ColorStateList.valueOf(palette.iconTint)
        }

        container.setOnTouchListener { v, ev ->
            when (ev.actionMasked) {
                MotionEvent.ACTION_DOWN -> {
                    v.parent?.requestDisallowInterceptTouchEvent(true)
                    downX = ev.x
                    downY = ev.y
                    isDragging = false
                    activeSeq = null
                    true
                }
                MotionEvent.ACTION_MOVE -> {
                    val dx = ev.x - downX
                    val dy = ev.y - downY
                    if (hypot(dx.toDouble(), dy.toDouble()) >= dragThresholdPx) {
                        isDragging = true
                        val dirFinal = if (abs(dx) >= abs(dy)) {
                            if (dx > 0) 'C' else 'D'
                        } else {
                            if (dy > 0) 'B' else 'A'
                        }
                        val nextSeq = QuartzWebView.encodeCsiCursorKey(dirFinal, ctrlArmed, altArmed)
                        if (nextSeq != activeSeq) {
                            activeSeq = nextSeq
                            clearArmedModifiers()
                            dpadIcon.imageTintList = ColorStateList.valueOf(palette.accent)
                            mainHandler.removeCallbacks(repeatRunnable)
                            performHaptic()
                            send(nextSeq)
                            mainHandler.postDelayed(repeatRunnable, 220L)
                        }
                    }
                    true
                }
                MotionEvent.ACTION_UP -> {
                    v.parent?.requestDisallowInterceptTouchEvent(false)
                    val wasDragging = isDragging
                    stopDrag()
                    if (!wasDragging) {
                        performHaptic()
                        setDpadExpanded(true)
                    }
                    true
                }
                MotionEvent.ACTION_CANCEL -> {
                    v.parent?.requestDisallowInterceptTouchEvent(false)
                    stopDrag()
                    true
                }
                else -> false
            }
        }

        return container
    }

    private fun buildInlineArrowRow(): LinearLayout {
        val row = LinearLayout(context).apply {
            orientation = HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            isFocusable = false
            isFocusableInTouchMode = false
            setPadding(dp(8), 0, dp(8), 0)
        }
        row.addView(makeRepeatableArrow("←", 'D'), slotLp())
        row.addView(makeRepeatableArrow("↓", 'B'), slotLp())
        row.addView(makeRepeatableArrow("↑", 'A'), slotLp())
        row.addView(makeRepeatableArrow("→", 'C'), slotLp())
        row.addView(makeKeyButton("✕") { setDpadExpanded(false) }, slotLp())
        return row
    }

    private fun setDpadExpanded(expanded: Boolean) {
        dpadExpanded = expanded
        pager.visibility = if (expanded) GONE else VISIBLE
        dotsRow.visibility = if (expanded) GONE else VISIBLE
        inlineArrowRow.visibility = if (expanded) VISIBLE else GONE
    }

    @SuppressLint("ClickableViewAccessibility")
    private fun makeRepeatableArrow(label: String, finalByte: Char): TextView {
        val tv = createBaseKeyTextView(label)
        var resolvedSeq = "\u001b[$finalByte"
        val repeatRunnable = object : Runnable {
            override fun run() {
                performHaptic()
                send(resolvedSeq)
                mainHandler.postDelayed(this, 75L)
            }
        }
        tv.setOnTouchListener { v, ev ->
            when (ev.actionMasked) {
                MotionEvent.ACTION_DOWN -> {
                    v.isPressed = true
                    resolvedSeq = QuartzWebView.encodeCsiCursorKey(finalByte, ctrlArmed, altArmed)
                    clearArmedModifiers()
                    performHaptic()
                    send(resolvedSeq)
                    mainHandler.removeCallbacks(repeatRunnable)
                    mainHandler.postDelayed(repeatRunnable, 300L)
                    true
                }
                MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                    v.isPressed = false
                    mainHandler.removeCallbacks(repeatRunnable)
                    true
                }
                else -> false
            }
        }
        return tv
    }

    private fun makeKeyButton(label: String, onClick: () -> Unit): TextView {
        val tv = createBaseKeyTextView(label)
        tv.setOnClickListener {
            performHaptic()
            onClick()
        }
        return tv
    }

    private fun createBaseKeyTextView(label: String): TextView {
        val tv = TextView(context).apply {
            text = label
            gravity = Gravity.CENTER
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
            maxLines = 1
            isClickable = true
            isFocusable = false
            isFocusableInTouchMode = false
        }
        themedKeyTextViews.add(tv)
        return tv
    }

    private fun slotLp(): LayoutParams = LayoutParams(0, LayoutParams.MATCH_PARENT, 1f)

    private fun send(data: String) {
        listener?.onSendInput(data)
    }

    private fun performHaptic() {
        performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP)
    }

    private fun updateDots(activeIndex: Int) {
        for (i in dots.indices) {
            val d = GradientDrawable().apply {
                shape = GradientDrawable.OVAL
                setColor(if (i == activeIndex) palette.dotActive else palette.dotInactive)
            }
            dots[i].background = d
        }
    }

    private fun makePillBackground(fill: Int, stroke: Int): GradientDrawable {
        return GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = dpF(4f)
            setColor(fill)
            setStroke(dp(1), stroke)
        }
    }

    private fun makeRipplePill(fill: Int, stroke: Int, rippleColor: Int): RippleDrawable {
        val content = makePillBackground(fill, stroke)
        val mask = GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = dpF(4f)
            setColor(Color.WHITE)
        }
        return RippleDrawable(ColorStateList.valueOf(rippleColor), content, mask)
    }

    private fun makeKeyRipple(rippleColor: Int): RippleDrawable {
        val mask = GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = dpF(4f)
            setColor(Color.WHITE)
        }
        return RippleDrawable(ColorStateList.valueOf(rippleColor), null, mask)
    }

    private fun dp(value: Int): Int =
        TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value.toFloat(), resources.displayMetrics)
            .roundToInt()

    private fun dpF(value: Float): Float =
        TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value, resources.displayMetrics)

    /**
     * Lightweight horizontal snapping pager with zero external dependencies.
     */
    private inner class SnappingPager(context: Context) : HorizontalScrollView(context) {
        var currentPage: Int = 0
            private set
        var onPageChanged: ((Int) -> Unit)? = null

        private var velocityTracker: VelocityTracker? = null
        private var dragStartPage: Int = 0
        private val minFlingVelocity = ViewConfiguration.get(context).scaledMinimumFlingVelocity * 2

        override fun onInterceptTouchEvent(ev: MotionEvent): Boolean {
            if (ev.actionMasked == MotionEvent.ACTION_DOWN) {
                dragStartPage = currentPage
            }
            return super.onInterceptTouchEvent(ev)
        }

        override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
            val w = MeasureSpec.getSize(widthMeasureSpec)
            val h = MeasureSpec.getSize(heightMeasureSpec)
            if (w > 0 && h > 0) {
                val totalW = w * pageContainers.size
                val rowLp = pagesRow.layoutParams
                if (rowLp.width != totalW || rowLp.height != h) {
                    rowLp.width = totalW
                    rowLp.height = h
                    pagesRow.layoutParams = rowLp
                }
                for (page in pageContainers) {
                    val lp = page.layoutParams
                    if (lp.width != w || lp.height != h) {
                        lp.width = w
                        lp.height = h
                        page.layoutParams = lp
                    }
                }
            }
            super.onMeasure(widthMeasureSpec, heightMeasureSpec)
        }

        override fun onSizeChanged(w: Int, h: Int, oldw: Int, oldh: Int) {
            super.onSizeChanged(w, h, oldw, oldh)
            if (w > 0 && w != oldw) {
                post { scrollTo(currentPage * w, 0) }
            }
        }

        override fun onScrollChanged(l: Int, t: Int, oldl: Int, oldt: Int) {
            super.onScrollChanged(l, t, oldl, oldt)
            if (width <= 0) return
            val nearest = (l.toFloat() / width.toFloat()).roundToInt().coerceIn(0, pageContainers.lastIndex)
            if (nearest != currentPage) {
                currentPage = nearest
                onPageChanged?.invoke(nearest)
            }
        }

        @SuppressLint("ClickableViewAccessibility")
        override fun onTouchEvent(ev: MotionEvent): Boolean {
            if (velocityTracker == null) velocityTracker = VelocityTracker.obtain()
            velocityTracker?.addMovement(ev)

            when (ev.actionMasked) {
                MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                    velocityTracker?.computeCurrentVelocity(1000)
                    val vx = velocityTracker?.xVelocity ?: 0f
                    velocityTracker?.recycle()
                    velocityTracker = null

                    val target = computeTargetPage(vx)
                    snapToPage(target)
                    return true
                }
            }
            return super.onTouchEvent(ev)
        }

        override fun fling(velocityX: Int) {
            // Suppress default free-scroll fling; snapping is handled in ACTION_UP.
        }

        private fun computeTargetPage(velocityX: Float): Int {
            if (width <= 0) return currentPage
            val maxIdx = pageContainers.lastIndex
            return when {
                velocityX < -minFlingVelocity -> (dragStartPage + 1).coerceAtMost(maxIdx)
                velocityX > minFlingVelocity -> (dragStartPage - 1).coerceAtLeast(0)
                else -> (scrollX.toFloat() / width.toFloat()).roundToInt().coerceIn(0, maxIdx)
            }
        }

        fun snapToPage(index: Int) {
            val clamped = index.coerceIn(0, pageContainers.lastIndex)
            currentPage = clamped
            onPageChanged?.invoke(clamped)
            smoothScrollTo(clamped * width, 0)
        }
    }
}
