package dev.quartz.mobile

import android.content.Context
import android.text.Editable
import android.text.InputType
import android.text.Selection
import android.text.SpannableStringBuilder
import android.util.AttributeSet
import android.view.KeyEvent
import android.view.inputmethod.BaseInputConnection
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.ExtractedText
import android.view.inputmethod.ExtractedTextRequest
import android.view.inputmethod.InputConnection
import android.view.inputmethod.InputMethodManager
import android.webkit.WebView
import androidx.core.view.inputmethod.EditorInfoCompat

internal const val MAX_OVERFLOW_DELETES = 8

/**
 * Returns true if [rawInputType] populated by Chromium's WebView corresponds to
 * the xterm.js helper `<textarea>` (multiline text, not a password or single-line
 * search/text input such as `#files-filter`).
 */
internal fun isTerminalTextareaInputType(rawInputType: Int): Boolean {
    val inputClass = rawInputType and InputType.TYPE_MASK_CLASS
    if (inputClass != InputType.TYPE_CLASS_TEXT) return false
    val variation = rawInputType and InputType.TYPE_MASK_VARIATION
    val isPassword = variation == InputType.TYPE_TEXT_VARIATION_PASSWORD ||
        variation == InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD ||
        variation == InputType.TYPE_TEXT_VARIATION_WEB_PASSWORD
    if (isPassword) return false
    return (rawInputType and InputType.TYPE_TEXT_FLAG_MULTI_LINE) != 0
}

/**
 * IME flags for the terminal field: multiline text with suggestions enabled
 * (NO_SUGGESTIONS cleared), while disabling aggressive auto-correction and
 * auto-capitalization so shell commands, flags, and paths aren't rewritten.
 */
internal fun terminalInputTypeWithSuggestions(currentInputType: Int): Int {
    val base = if ((currentInputType and InputType.TYPE_MASK_CLASS) == 0) {
        InputType.TYPE_CLASS_TEXT
    } else {
        currentInputType
    }
    return (base and
        InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS.inv() and
        InputType.TYPE_TEXT_FLAG_AUTO_CORRECT.inv() and
        InputType.TYPE_TEXT_FLAG_CAP_SENTENCES.inv() and
        InputType.TYPE_TEXT_FLAG_CAP_WORDS.inv() and
        InputType.TYPE_TEXT_FLAG_CAP_CHARACTERS.inv()) or
        InputType.TYPE_TEXT_FLAG_MULTI_LINE
}

/**
 * Computes the minimal terminal byte sequence to transform [from] into [to]
 * assuming the terminal cursor sits at the end of [from].
 *
 * Uses a surrogate-pair-safe common prefix so emoji and supplementary Unicode
 * characters are never split, and counts deletions in Unicode code points
 * (one `\u007f` per code point) rather than UTF-16 code units.
 * Newlines (`\n`) in the inserted suffix are converted to `\r` for PTY input.
 */
internal fun computeTerminalDiff(from: String, to: String): String {
    if (from == to) return ""
    var prefix = 0
    val maxLen = minOf(from.length, to.length)
    while (prefix < maxLen) {
        val cpFrom = from.codePointAt(prefix)
        val cpTo = to.codePointAt(prefix)
        if (cpFrom != cpTo) break
        prefix += Character.charCount(cpFrom)
    }
    val deleteCount = from.codePointCount(prefix, from.length)
    val inserted = to.substring(prefix).replace("\r\n", "\r").replace('\n', '\r')
    if (deleteCount == 0 && inserted.isEmpty()) return ""
    return buildString(deleteCount + inserted.length) {
        repeat(deleteCount) { append('\u007f') }
        append(inserted)
    }
}

/**
 * Computes how many extra `\u007f` backspace bytes should be forwarded to the
 * PTY when an IME deletes past the start of the local line buffer.
 *
 * Returns 0 if the cursor is not collapsed at the end of [bufferLength], or if
 * the overflow exceeds [maxOverflow] (sentinel clear-field requests).
 */
internal fun computeDeleteOverflow(
    beforeLength: Int,
    availableBefore: Int,
    selStart: Int,
    selEnd: Int,
    bufferLength: Int,
    maxOverflow: Int = MAX_OVERFLOW_DELETES,
): Int {
    if (selStart != selEnd || selStart != bufferLength) return 0
    val rawOverflow = beforeLength - availableBefore
    return if (rawOverflow in 1..maxOverflow) rawOverflow else 0
}

/**
 * Computes how many forward-delete (`\u001b[3~`) sequences to emit when an IME
 * requests deleting strictly after a collapsed cursor at the end of the buffer.
 */
internal fun computeForwardDeleteCount(
    beforeLength: Int,
    afterLength: Int,
    selStart: Int,
    selEnd: Int,
    bufferLength: Int,
    maxOverflow: Int = MAX_OVERFLOW_DELETES,
): Int {
    if (beforeLength != 0) return 0
    if (selStart != selEnd || selEnd != bufferLength) return 0
    return if (afterLength in 1..maxOverflow) afterLength else 0
}

internal data class TerminalSyncResult(
    val sequence: String,
    val usedBracketedPaste: Boolean,
)

/**
 * Computes the minimal terminal escape/text sequence to transition both line
 * contents and cursor position (measured in code points from the end).
 *
 * Embedded newlines in the inserted suffix are wrapped in bracketed paste
 * markers so multiline pastes don't prematurely submit commands.
 */
internal fun computeTerminalSync(
    from: String,
    fromCursorFromEnd: Int,
    to: String,
    toCursorFromEnd: Int,
): TerminalSyncResult {
    if (from == to) {
        val delta = toCursorFromEnd - fromCursorFromEnd
        val move = when {
            delta > 0 -> "\u001b[D".repeat(delta)
            delta < 0 -> "\u001b[C".repeat(-delta)
            else -> ""
        }
        return TerminalSyncResult(move, usedBracketedPaste = false)
    }

    var prefix = 0
    val maxLen = minOf(from.length, to.length)
    while (prefix < maxLen) {
        val cpFrom = from.codePointAt(prefix)
        val cpTo = to.codePointAt(prefix)
        if (cpFrom != cpTo) break
        prefix += Character.charCount(cpFrom)
    }

    val deleteCount = from.codePointCount(prefix, from.length)
    val rawInserted = to.substring(prefix).replace("\r\n", "\n").replace('\r', '\n')
    val firstNl = rawInserted.indexOf('\n')
    val hasEmbeddedNewline = firstNl >= 0 && firstNl < rawInserted.length - 1
    val inserted = if (hasEmbeddedNewline) {
        "\u001b[200~$rawInserted\u001b[201~"
    } else {
        rawInserted.replace('\n', '\r')
    }

    val seq = buildString {
        if (fromCursorFromEnd > 0) repeat(fromCursorFromEnd) { append("\u001b[C") }
        if (deleteCount > 0) repeat(deleteCount) { append('\u007f') }
        append(inserted)
        val endsWithLineSubmit = !hasEmbeddedNewline && (to.endsWith('\n') || to.endsWith('\r'))
        if (toCursorFromEnd > 0 && !endsWithLineSubmit) {
            repeat(toCursorFromEnd) { append("\u001b[D") }
        }
    }
    return TerminalSyncResult(seq, usedBracketedPaste = hasEmbeddedNewline)
}

internal fun computeTerminalSyncSequence(
    from: String,
    fromCursorFromEnd: Int,
    to: String,
    toCursorFromEnd: Int,
): String = computeTerminalSync(from, fromCursorFromEnd, to, toCursorFromEnd).sequence

/**
 * WebView subclass that owns the terminal's soft-keyboard (IME) connection so
 * Gboard/SwiftKey suggestions, autocorrect, and swipe typing work cleanly
 * without xterm.js's hidden textarea fighting Chromium's composition state,
 * while also handling Ctrl/Alt modifiers latched on [TerminalAccessoryBar].
 */
class QuartzWebView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
) : WebView(context, attrs) {

    var ctrlArmed: Boolean = false
    var altArmed: Boolean = false

    /** Called with the resolved terminal escape sequence or text diff and optional target terminal ID. */
    var onModifiedSequence: ((seq: String, targetTermId: String?) -> Unit)? = null

    /** Called after a one-shot modifier is consumed so the accessory bar can un-highlight. */
    var onModifiersCleared: (() -> Unit)? = null

    private var activeTerminalConnection: TerminalInputConnection? = null
    private var swallowedKeyCode: Int = KeyEvent.KEYCODE_UNKNOWN

    private val imm: InputMethodManager? by lazy {
        context.getSystemService(Context.INPUT_METHOD_SERVICE) as? InputMethodManager
    }

    private val pendingOutput = StringBuilder()
    private var flushOutputScheduled: Boolean = false
    private val flushOutputRunnable = Runnable {
        flushPendingOutputNow()
    }
    private var restartImeScheduled: Boolean = false
    private val restartImeRunnable = Runnable {
        restartImeScheduled = false
        imm?.restartInput(this)
    }

    /**
     * Synchronously flushes any queued IME diff to [onModifiedSequence] so
     * out-of-band inputs (accessory bar keys, session switches, etc.) never
     * overtake typed text or leak into another terminal.
     */
    fun flushPendingOutputNow(targetTermId: String? = null) {
        val seq = synchronized(pendingOutput) {
            flushOutputScheduled = false
            if (pendingOutput.isEmpty()) return
            val s = pendingOutput.toString()
            pendingOutput.setLength(0)
            s
        }
        onModifiedSequence?.invoke(seq, targetTermId)
    }

    /**
     * Clears any armed one-shot Ctrl/Alt modifiers and notifies the accessory bar.
     */
    fun clearArmedModifiers() {
        if (!ctrlArmed && !altArmed) return
        ctrlArmed = false
        altArmed = false
        post { onModifiersCleared?.invoke() }
    }

    /**
     * Commits printable literal text directly into the active terminal IME buffer
     * without calling `restartInput`, preserving word context and suggestions.
     */
    fun commitLiteralText(text: String): Boolean {
        val termConn = activeTerminalConnection ?: return false
        if (ctrlArmed || altArmed || text.isEmpty()) return false
        return termConn.commitLiteral(text)
    }

    /**
     * Commit/clear any in-progress IME composition and reset the IME's composing
     * buffer (without dismissing the keyboard) so the next keypress arrives
     * cleanly as a single character rather than appended to a composing word.
     */
    fun flushImeComposition() {
        val termConn = activeTerminalConnection
        if (termConn != null) {
            termConn.flushAndReset(restartIme = true)
        } else {
            restartImeInput()
        }
    }

    /**
     * Clear the local IME line buffer after an out-of-band terminal action
     * (accessory bar key, session switch, etc.) so Gboard does not assume
     * previous text is still before the cursor.
     */
    fun resetImeBuffer() {
        val termConn = activeTerminalConnection ?: return
        if (termConn.hasBufferedText()) {
            termConn.flushAndReset(restartIme = true)
        }
    }

    private fun restartImeInput() {
        if (!restartImeScheduled) {
            restartImeScheduled = true
            post(restartImeRunnable)
        }
    }

    private fun emitTerminalSequence(seq: String) {
        if (seq.isEmpty()) return
        synchronized(pendingOutput) {
            pendingOutput.append(seq)
            if (!flushOutputScheduled) {
                flushOutputScheduled = true
                post(flushOutputRunnable)
            }
        }
    }

    private fun consumeModifiersAndEmit(seq: String) {
        ctrlArmed = false
        altArmed = false
        emitTerminalSequence(seq)
        post { onModifiersCleared?.invoke() }
        restartImeInput()
    }

    override fun onCreateInputConnection(outAttrs: EditorInfo): InputConnection? {
        val base = super.onCreateInputConnection(outAttrs) ?: run {
            activeTerminalConnection?.detach()
            activeTerminalConnection = null
            return null
        }
        val rawInputType = outAttrs.inputType

        if (!isTerminalTextareaInputType(rawInputType)) {
            activeTerminalConnection?.detach()
            activeTerminalConnection = null
            return base
        }

        outAttrs.inputType = terminalInputTypeWithSuggestions(rawInputType)
        outAttrs.imeOptions = (outAttrs.imeOptions and EditorInfo.IME_MASK_ACTION.inv()) or
            EditorInfo.IME_ACTION_NONE or
            EditorInfo.IME_FLAG_NO_FULLSCREEN or
            EditorInfo.IME_FLAG_NO_EXTRACT_UI
        outAttrs.initialSelStart = 0
        outAttrs.initialSelEnd = 0
        outAttrs.initialCapsMode = 0
        EditorInfoCompat.setInitialSurroundingText(outAttrs, "")

        removeCallbacks(restartImeRunnable)
        restartImeScheduled = false
        activeTerminalConnection?.detach()
        val conn = TerminalInputConnection()
        activeTerminalConnection = conn
        return conn
    }

    private fun handleModifiedText(text: CharSequence?, resetTerminalBuffer: Boolean): Boolean {
        if ((!ctrlArmed && !altArmed) || text.isNullOrEmpty()) return false
        val seq = encodeModifiedText(text.toString(), ctrlArmed, altArmed)
        if (resetTerminalBuffer) activeTerminalConnection?.resetBuffer(restartIme = false)
        consumeModifiersAndEmit(seq)
        return true
    }

    private fun handleModifiedDelete(beforeLength: Int, resetTerminalBuffer: Boolean): Boolean {
        if ((!ctrlArmed && !altArmed) || beforeLength <= 0) return false
        val seq = if (altArmed) "\u001b\u007f" else if (ctrlArmed) "\u0017" else "\u007f"
        if (resetTerminalBuffer) activeTerminalConnection?.resetBuffer(restartIme = false)
        consumeModifiersAndEmit(seq)
        return true
    }

    /**
     * [BaseInputConnection] backed by a local [SpannableStringBuilder] that
     * represents the current terminal input line.
     *
     * Gboard/SwiftKey query this buffer via `getTextBeforeCursor`,
     * `getSurroundingText`, `getExtractedText`, etc., so suggestions,
     * swipe typing, and re-composing previous words work natively.
     * On every edit (coalesced across `beginBatchEdit`/`endBatchEdit`), we
     * compute the minimal codepoint-safe diff + cursor delta against
     * [lastSyncedText] / [lastSyncedCursorFromEnd] and emit it atomically.
     */
    private inner class TerminalInputConnection : BaseInputConnection(this@QuartzWebView, true) {
        private val buffer = SpannableStringBuilder()
        private var lastSyncedText: String = ""
        private var lastSyncedCursorFromEnd: Int = 0
        private var batchDepth: Int = 0
        private var pendingExtraDeletes: Int = 0
        private var detached: Boolean = false
        private var updateSelectionScheduled: Boolean = false
        private val updateSelectionRunnable = Runnable {
            updateSelectionScheduled = false
            if (detached) return@Runnable
            val selStart = Selection.getSelectionStart(buffer).coerceIn(0, buffer.length)
            val selEnd = Selection.getSelectionEnd(buffer).coerceIn(0, buffer.length)
            val compStart = getComposingSpanStart(buffer)
            val compEnd = getComposingSpanEnd(buffer)
            imm?.updateSelection(this@QuartzWebView, selStart, selEnd, compStart, compEnd)
        }

        init {
            Selection.setSelection(buffer, 0, 0)
        }

        override fun getEditable(): Editable = buffer

        fun hasBufferedText(): Boolean = buffer.isNotEmpty() || lastSyncedText.isNotEmpty()

        fun detach() {
            detached = true
            removeCallbacks(updateSelectionRunnable)
            updateSelectionScheduled = false
        }

        fun flushAndReset(restartIme: Boolean) {
            if (detached) return
            syncBufferToTerminal(force = true)
            resetBuffer(restartIme)
        }

        fun commitLiteral(text: String): Boolean {
            if (detached || text.isEmpty()) return false
            super.finishComposingText()
            val ok = super.commitText(text, 1)
            syncBufferToTerminal(force = true)
            return ok
        }

        fun resetBuffer(restartIme: Boolean) {
            removeCallbacks(updateSelectionRunnable)
            updateSelectionScheduled = false
            removeComposingSpans(buffer)
            buffer.clear()
            lastSyncedText = ""
            lastSyncedCursorFromEnd = 0
            pendingExtraDeletes = 0
            Selection.setSelection(buffer, 0, 0)
            if (restartIme && !detached) {
                restartImeInput()
            }
        }

        private fun updateImmSelection() {
            if (detached) return
            if (!updateSelectionScheduled) {
                updateSelectionScheduled = true
                post(updateSelectionRunnable)
            }
        }

        private fun syncBufferToTerminal(force: Boolean = false) {
            if (detached) return
            if (!force && batchDepth > 0) return
            val current = buffer.toString()
            val rawStart = Selection.getSelectionStart(buffer).coerceIn(0, buffer.length)
            val rawEnd = Selection.getSelectionEnd(buffer).coerceIn(0, buffer.length)
            val selEnd = maxOf(rawStart, rawEnd)
            val toCursorFromEnd = Character.codePointCount(buffer, selEnd, buffer.length)
            val syncResult = computeTerminalSync(
                from = lastSyncedText,
                fromCursorFromEnd = lastSyncedCursorFromEnd,
                to = current,
                toCursorFromEnd = toCursorFromEnd,
            )
            val extraDeletes = pendingExtraDeletes
            pendingExtraDeletes = 0
            lastSyncedText = current
            lastSyncedCursorFromEnd = toCursorFromEnd

            val payload = if (extraDeletes > 0) {
                "\u007f".repeat(extraDeletes) + syncResult.sequence
            } else {
                syncResult.sequence
            }

            if (payload.isNotEmpty()) {
                emitTerminalSequence(payload)
            }

            if (!syncResult.usedBracketedPaste && (current.endsWith('\n') || current.endsWith('\r'))) {
                resetBuffer(restartIme = true)
            } else {
                updateImmSelection()
            }
        }

        override fun beginBatchEdit(): Boolean {
            if (detached) return false
            batchDepth++
            return super.beginBatchEdit()
        }

        override fun endBatchEdit(): Boolean {
            if (detached) return false
            super.endBatchEdit()
            if (batchDepth > 0) batchDepth--
            if (batchDepth == 0) {
                syncBufferToTerminal()
            }
            return batchDepth > 0
        }

        override fun setComposingText(text: CharSequence?, newCursorPosition: Int): Boolean {
            if (detached) return false
            if (handleModifiedText(text, resetTerminalBuffer = true)) return true
            val ok = super.setComposingText(text, newCursorPosition)
            syncBufferToTerminal()
            return ok
        }

        override fun setComposingRegion(start: Int, end: Int): Boolean {
            if (detached) return false
            val ok = super.setComposingRegion(start, end)
            if (batchDepth == 0) updateImmSelection()
            return ok
        }

        override fun setSelection(start: Int, end: Int): Boolean {
            if (detached) return false
            val ok = super.setSelection(start, end)
            if (batchDepth == 0) {
                syncBufferToTerminal()
            }
            return ok
        }

        override fun commitText(text: CharSequence?, newCursorPosition: Int): Boolean {
            if (detached) return false
            if (handleModifiedText(text, resetTerminalBuffer = true)) return true
            if (!ctrlArmed && !altArmed && text != null && (text == "\n" || text == "\r" || text == "\r\n")) {
                syncBufferToTerminal(force = true)
                emitTerminalSequence("\r")
                resetBuffer(restartIme = true)
                return true
            }
            val ok = super.commitText(text, newCursorPosition)
            syncBufferToTerminal()
            return ok
        }

        override fun finishComposingText(): Boolean {
            if (detached) return false
            val ok = super.finishComposingText()
            syncBufferToTerminal()
            return ok
        }

        override fun deleteSurroundingText(beforeLength: Int, afterLength: Int): Boolean {
            if (detached) return false
            if (handleModifiedDelete(beforeLength, resetTerminalBuffer = true)) return true
            val rawStart = Selection.getSelectionStart(buffer).coerceIn(0, buffer.length)
            val rawEnd = Selection.getSelectionEnd(buffer).coerceIn(0, buffer.length)
            val selStart = minOf(rawStart, rawEnd)
            val selEnd = maxOf(rawStart, rawEnd)
            val forwardDeletes = computeForwardDeleteCount(beforeLength, afterLength, selStart, selEnd, buffer.length)
            if (forwardDeletes > 0) {
                syncBufferToTerminal(force = true)
                emitTerminalSequence("\u001b[3~".repeat(forwardDeletes))
                return true
            }
            val overflow = computeDeleteOverflow(
                beforeLength = beforeLength,
                availableBefore = selStart,
                selStart = selStart,
                selEnd = selEnd,
                bufferLength = buffer.length,
            )
            val ok = super.deleteSurroundingText(beforeLength, afterLength)
            if (overflow > 0) {
                pendingExtraDeletes += overflow
            }
            syncBufferToTerminal()
            return ok
        }

        override fun deleteSurroundingTextInCodePoints(beforeLength: Int, afterLength: Int): Boolean {
            if (detached) return false
            if (handleModifiedDelete(beforeLength, resetTerminalBuffer = true)) return true
            val rawStart = Selection.getSelectionStart(buffer).coerceIn(0, buffer.length)
            val rawEnd = Selection.getSelectionEnd(buffer).coerceIn(0, buffer.length)
            val selStart = minOf(rawStart, rawEnd)
            val selEnd = maxOf(rawStart, rawEnd)
            val forwardDeletes = computeForwardDeleteCount(beforeLength, afterLength, selStart, selEnd, buffer.length)
            if (forwardDeletes > 0) {
                syncBufferToTerminal(force = true)
                emitTerminalSequence("\u001b[3~".repeat(forwardDeletes))
                return true
            }
            val availableCodePoints = Character.codePointCount(buffer, 0, selStart)
            val overflow = computeDeleteOverflow(
                beforeLength = beforeLength,
                availableBefore = availableCodePoints,
                selStart = selStart,
                selEnd = selEnd,
                bufferLength = buffer.length,
            )
            val ok = super.deleteSurroundingTextInCodePoints(beforeLength, afterLength)
            if (overflow > 0) {
                pendingExtraDeletes += overflow
            }
            syncBufferToTerminal()
            return ok
        }

        override fun getExtractedText(request: ExtractedTextRequest?, flags: Int): ExtractedText {
            return ExtractedText().apply {
                text = buffer.toString()
                startOffset = 0
                selectionStart = Selection.getSelectionStart(buffer).coerceIn(0, buffer.length)
                selectionEnd = Selection.getSelectionEnd(buffer).coerceIn(0, buffer.length)
            }
        }

        override fun performEditorAction(editorAction: Int): Boolean {
            if (detached) return false
            syncBufferToTerminal(force = true)
            emitTerminalSequence("\r")
            resetBuffer(restartIme = true)
            return true
        }

        override fun sendKeyEvent(event: KeyEvent): Boolean {
            if (detached) return false
            if (event.action == KeyEvent.ACTION_UP && event.keyCode == swallowedKeyCode) {
                swallowedKeyCode = KeyEvent.KEYCODE_UNKNOWN
                return true
            }

            val useCtrl = ctrlArmed || event.isCtrlPressed
            val useAlt = altArmed || event.isAltPressed
            val useShift = event.isShiftPressed
            val consumeLatched = ctrlArmed || altArmed

            if (event.action == KeyEvent.ACTION_MULTIPLE) {
                @Suppress("DEPRECATION")
                val chars = event.characters
                if (!chars.isNullOrEmpty()) {
                    if (useCtrl || useAlt) {
                        val seq = encodeModifiedText(chars, useCtrl, useAlt)
                        syncBufferToTerminal(force = true)
                        if (consumeLatched) {
                            resetBuffer(restartIme = false)
                            consumeModifiersAndEmit(seq)
                        } else {
                            emitTerminalSequence(seq)
                            resetBuffer(restartIme = true)
                        }
                    } else {
                        super.commitText(chars, 1)
                        syncBufferToTerminal()
                    }
                    return true
                }
            }

            if (event.action == KeyEvent.ACTION_DOWN) {
                if (useCtrl || useAlt) {
                    val seq = encodeModifiedKeyEvent(event, useCtrl, useAlt, useShift)
                    if (seq != null) {
                        swallowedKeyCode = event.keyCode
                        syncBufferToTerminal(force = true)
                        if (consumeLatched) {
                            resetBuffer(restartIme = false)
                            consumeModifiersAndEmit(seq)
                        } else {
                            emitTerminalSequence(seq)
                            resetBuffer(restartIme = true)
                        }
                        return true
                    }
                }

                when (event.keyCode) {
                    KeyEvent.KEYCODE_DEL -> {
                        swallowedKeyCode = event.keyCode
                        val rawStart = Selection.getSelectionStart(buffer).coerceIn(0, buffer.length)
                        val rawEnd = Selection.getSelectionEnd(buffer).coerceIn(0, buffer.length)
                        val selStart = minOf(rawStart, rawEnd)
                        val selEnd = maxOf(rawStart, rawEnd)
                        if (selStart != selEnd) {
                            buffer.delete(selStart, selEnd)
                        } else if (selStart > 0) {
                            val prev = Character.offsetByCodePoints(buffer, selStart, -1)
                            buffer.delete(prev, selStart)
                        } else {
                            pendingExtraDeletes += 1
                        }
                        syncBufferToTerminal()
                        return true
                    }

                    KeyEvent.KEYCODE_ENTER, KeyEvent.KEYCODE_NUMPAD_ENTER -> {
                        swallowedKeyCode = event.keyCode
                        syncBufferToTerminal(force = true)
                        emitTerminalSequence(if (useShift) "\n" else "\r")
                        resetBuffer(restartIme = true)
                        return true
                    }

                    KeyEvent.KEYCODE_FORWARD_DEL -> {
                        swallowedKeyCode = event.keyCode
                        syncBufferToTerminal(force = true)
                        emitTerminalSequence("\u001b[3~")
                        resetBuffer(restartIme = true)
                        return true
                    }

                    KeyEvent.KEYCODE_DPAD_LEFT -> {
                        if (!useShift) {
                            val rawStart = Selection.getSelectionStart(buffer).coerceIn(0, buffer.length)
                            val rawEnd = Selection.getSelectionEnd(buffer).coerceIn(0, buffer.length)
                            if (rawStart == rawEnd && rawStart > 0) {
                                swallowedKeyCode = event.keyCode
                                val prev = Character.offsetByCodePoints(buffer, rawStart, -1)
                                Selection.setSelection(buffer, prev, prev)
                                syncBufferToTerminal(force = true)
                                return true
                            }
                        }
                        val seq = encodeModifiedKeyEvent(event, ctrl = false, alt = false, shift = useShift)
                        if (seq != null) {
                            swallowedKeyCode = event.keyCode
                            syncBufferToTerminal(force = true)
                            emitTerminalSequence(seq)
                            resetBuffer(restartIme = true)
                            return true
                        }
                    }

                    KeyEvent.KEYCODE_DPAD_RIGHT -> {
                        if (!useShift) {
                            val rawStart = Selection.getSelectionStart(buffer).coerceIn(0, buffer.length)
                            val rawEnd = Selection.getSelectionEnd(buffer).coerceIn(0, buffer.length)
                            if (rawStart == rawEnd && rawEnd < buffer.length) {
                                swallowedKeyCode = event.keyCode
                                val next = Character.offsetByCodePoints(buffer, rawEnd, 1)
                                Selection.setSelection(buffer, next, next)
                                syncBufferToTerminal(force = true)
                                return true
                            }
                        }
                        val seq = encodeModifiedKeyEvent(event, ctrl = false, alt = false, shift = useShift)
                        if (seq != null) {
                            swallowedKeyCode = event.keyCode
                            syncBufferToTerminal(force = true)
                            emitTerminalSequence(seq)
                            resetBuffer(restartIme = true)
                            return true
                        }
                    }

                    KeyEvent.KEYCODE_TAB,
                    KeyEvent.KEYCODE_ESCAPE,
                    KeyEvent.KEYCODE_DPAD_UP,
                    KeyEvent.KEYCODE_DPAD_DOWN,
                    KeyEvent.KEYCODE_MOVE_HOME,
                    KeyEvent.KEYCODE_MOVE_END,
                    KeyEvent.KEYCODE_PAGE_UP,
                    KeyEvent.KEYCODE_PAGE_DOWN -> {
                        val seq = encodeModifiedKeyEvent(event, ctrl = false, alt = false, shift = useShift)
                        if (seq != null) {
                            swallowedKeyCode = event.keyCode
                            syncBufferToTerminal(force = true)
                            emitTerminalSequence(seq)
                            resetBuffer(restartIme = true)
                            return true
                        }
                    }

                    else -> {
                        val u = event.unicodeChar
                        if (u > 0 && !useCtrl && !useAlt) {
                            swallowedKeyCode = event.keyCode
                            val text = String(Character.toChars(u))
                            super.commitText(text, 1)
                            syncBufferToTerminal()
                            return true
                        }
                    }
                }
            }

            return super.sendKeyEvent(event)
        }
    }

    override fun dispatchKeyEvent(event: KeyEvent): Boolean {
        if (event.action == KeyEvent.ACTION_UP && event.keyCode == swallowedKeyCode) {
            swallowedKeyCode = KeyEvent.KEYCODE_UNKNOWN
            return true
        }
        val termConn = activeTerminalConnection
        if (termConn != null && (ctrlArmed || altArmed) && event.action == KeyEvent.ACTION_DOWN) {
            val seq = encodeModifiedKeyEvent(event, ctrlArmed, altArmed, event.isShiftPressed)
            if (seq != null) {
                swallowedKeyCode = event.keyCode
                termConn.flushAndReset(restartIme = false)
                consumeModifiersAndEmit(seq)
                return true
            }
        }
        return super.dispatchKeyEvent(event)
    }

    companion object {
        fun toCtrlChar(ch: Char): String {
            val code = ch.code
            return when {
                code in 0x61..0x7a -> (code - 0x60).toChar().toString() // a-z -> 0x01..0x1a
                code in 0x40..0x5f -> (code - 0x40).toChar().toString() // @, A-Z, [ \ ] ^ _ -> 0x00..0x1f
                ch == ' ' -> "\u0000"
                ch == '-' || ch == '/' -> "\u001f"
                ch == '?' -> "\u007f"
                ch == '2' -> "\u0000"
                ch == '3' -> "\u001b"
                ch == '4' -> "\u001c"
                ch == '5' -> "\u001d"
                ch == '6' -> "\u001e"
                ch == '7' -> "\u001f"
                ch == '8' -> "\u007f"
                else -> ch.toString()
            }
        }

        fun encodeModifiedText(text: String, ctrl: Boolean, alt: Boolean): String {
            if (text.isEmpty() || (!ctrl && !alt)) return text
            val firstCp = text.codePointAt(0)
            val firstLen = Character.charCount(firstCp)
            var head = text.substring(0, firstLen)
            val rest = text.substring(firstLen)
            if (ctrl && firstLen == 1) head = toCtrlChar(text[0])
            if (alt) head = "\u001b$head"
            return head + rest
        }

        fun encodeCsiCursorKey(
            finalByte: Char,
            ctrl: Boolean,
            alt: Boolean,
            shift: Boolean = false,
        ): String {
            val mod = 1 + (if (shift) 1 else 0) + (if (alt) 2 else 0) + (if (ctrl) 4 else 0)
            return if (mod == 1) "\u001b[$finalByte" else "\u001b[1;${mod}$finalByte"
        }

        fun encodeCsiTildeKey(
            code: Int,
            ctrl: Boolean,
            alt: Boolean,
            shift: Boolean = false,
        ): String {
            val mod = 1 + (if (shift) 1 else 0) + (if (alt) 2 else 0) + (if (ctrl) 4 else 0)
            return if (mod == 1) "\u001b[${code}~" else "\u001b[${code};${mod}~"
        }

        internal fun encodeKeyCode(
            keyCode: Int,
            unicodeChar: Int,
            ctrl: Boolean,
            alt: Boolean,
            shift: Boolean = false,
        ): String? {
            return when (keyCode) {
                KeyEvent.KEYCODE_ENTER, KeyEvent.KEYCODE_NUMPAD_ENTER -> {
                    var s = if (ctrl || shift) "\n" else "\r"
                    if (alt) s = "\u001b$s"
                    s
                }
                KeyEvent.KEYCODE_DEL -> when {
                    alt -> "\u001b\u007f"
                    ctrl -> "\u0017"
                    else -> "\u007f"
                }
                KeyEvent.KEYCODE_FORWARD_DEL -> encodeCsiTildeKey(3, ctrl, alt, shift)
                KeyEvent.KEYCODE_TAB -> when {
                    shift && !ctrl -> if (alt) "\u001b\u001b[Z" else "\u001b[Z"
                    alt -> "\u001b\t"
                    else -> "\t"
                }
                KeyEvent.KEYCODE_ESCAPE -> "\u001b"
                KeyEvent.KEYCODE_SPACE -> encodeModifiedText(" ", ctrl, alt)
                KeyEvent.KEYCODE_DPAD_UP -> encodeCsiCursorKey('A', ctrl, alt, shift)
                KeyEvent.KEYCODE_DPAD_DOWN -> encodeCsiCursorKey('B', ctrl, alt, shift)
                KeyEvent.KEYCODE_DPAD_RIGHT -> encodeCsiCursorKey('C', ctrl, alt, shift)
                KeyEvent.KEYCODE_DPAD_LEFT -> encodeCsiCursorKey('D', ctrl, alt, shift)
                KeyEvent.KEYCODE_MOVE_HOME -> encodeCsiCursorKey('H', ctrl, alt, shift)
                KeyEvent.KEYCODE_MOVE_END -> encodeCsiCursorKey('F', ctrl, alt, shift)
                KeyEvent.KEYCODE_PAGE_UP -> encodeCsiTildeKey(5, ctrl, alt, shift)
                KeyEvent.KEYCODE_PAGE_DOWN -> encodeCsiTildeKey(6, ctrl, alt, shift)
                else -> {
                    if (unicodeChar > 0) encodeModifiedText(String(Character.toChars(unicodeChar)), ctrl, alt) else null
                }
            }
        }

        fun encodeModifiedKeyEvent(
            event: KeyEvent,
            ctrl: Boolean,
            alt: Boolean,
            shift: Boolean = false,
        ): String? = encodeKeyCode(event.keyCode, event.unicodeChar, ctrl, alt, shift)
    }
}
