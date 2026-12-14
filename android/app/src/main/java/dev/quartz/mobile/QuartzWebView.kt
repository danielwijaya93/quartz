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
import android.view.inputmethod.InputConnectionWrapper
import android.view.inputmethod.InputMethodManager
import android.webkit.WebView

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
 * IME flags for the terminal field: multiline text with suggestions &
 * autocorrect enabled, NO_SUGGESTIONS cleared, and auto-capitalization off
 * so shell commands aren't capitalized.
 */
internal fun terminalInputTypeWithSuggestions(currentInputType: Int): Int {
    val base = if ((currentInputType and InputType.TYPE_MASK_CLASS) == 0) {
        InputType.TYPE_CLASS_TEXT
    } else {
        currentInputType
    }
    return (base and
        InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS.inv() and
        InputType.TYPE_TEXT_FLAG_CAP_SENTENCES.inv() and
        InputType.TYPE_TEXT_FLAG_CAP_WORDS.inv() and
        InputType.TYPE_TEXT_FLAG_CAP_CHARACTERS.inv()) or
        InputType.TYPE_TEXT_FLAG_AUTO_CORRECT or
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

    /** Called with the resolved terminal escape sequence or text diff to send to the PTY. */
    var onModifiedSequence: ((String) -> Unit)? = null

    /** Called after a one-shot modifier is consumed so the accessory bar can un-highlight. */
    var onModifiersCleared: (() -> Unit)? = null

    private var activeTerminalConnection: TerminalInputConnection? = null
    private var activeFallbackConnection: InputConnection? = null
    private var swallowedKeyCode: Int = KeyEvent.KEYCODE_UNKNOWN

    private val imm: InputMethodManager? by lazy {
        context.getSystemService(Context.INPUT_METHOD_SERVICE) as? InputMethodManager
    }

    private val pendingOutput = StringBuilder()
    private var flushOutputScheduled: Boolean = false
    private val flushOutputRunnable = Runnable {
        flushPendingOutputNow()
    }

    /**
     * Synchronously flushes any queued IME diff to [onModifiedSequence] so
     * out-of-band inputs (accessory bar keys, etc.) never overtake typed text.
     */
    fun flushPendingOutputNow() {
        val seq = synchronized(pendingOutput) {
            flushOutputScheduled = false
            if (pendingOutput.isEmpty()) return
            val s = pendingOutput.toString()
            pendingOutput.setLength(0)
            s
        }
        onModifiedSequence?.invoke(seq)
    }

    /**
     * Commit/clear any in-progress IME composition and reset the IME's composing
     * buffer (without dismissing the keyboard) so the next keypress arrives
     * cleanly as a single character rather than appended to a composing word.
     */
    fun flushImeComposition() {
        val termConn = activeTerminalConnection
        if (termConn != null) {
            termConn.resetBuffer(restartIme = true)
        } else {
            activeFallbackConnection?.finishComposingText()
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
            termConn.resetBuffer(restartIme = true)
        }
    }

    private fun restartImeInput() {
        post {
            imm?.restartInput(this)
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
        val base = super.onCreateInputConnection(outAttrs) ?: return null
        val rawInputType = outAttrs.inputType

        if (!isTerminalTextareaInputType(rawInputType)) {
            activeTerminalConnection = null
            val fallback = createModifierOnlyWrapper(base)
            activeFallbackConnection = fallback
            return fallback
        }

        outAttrs.inputType = terminalInputTypeWithSuggestions(rawInputType)
        outAttrs.imeOptions = (outAttrs.imeOptions and EditorInfo.IME_MASK_ACTION.inv()) or
            EditorInfo.IME_ACTION_NONE or
            EditorInfo.IME_FLAG_NO_FULLSCREEN or
            EditorInfo.IME_FLAG_NO_EXTRACT_UI
        outAttrs.initialSelStart = 0
        outAttrs.initialSelEnd = 0
        outAttrs.initialCapsMode = 0

        activeFallbackConnection = null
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
        var seq = if (ctrlArmed) "\u0008" else "\u007f"
        if (altArmed) seq = "\u001b$seq"
        if (resetTerminalBuffer) activeTerminalConnection?.resetBuffer(restartIme = false)
        consumeModifiersAndEmit(seq)
        return true
    }

    private fun createModifierOnlyWrapper(base: InputConnection): InputConnection =
        object : InputConnectionWrapper(base, true) {
            override fun setComposingText(text: CharSequence?, newCursorPosition: Int): Boolean {
                if (handleModifiedText(text, resetTerminalBuffer = false)) return true
                return super.setComposingText(text, newCursorPosition)
            }

            override fun commitText(text: CharSequence?, newCursorPosition: Int): Boolean {
                if (handleModifiedText(text, resetTerminalBuffer = false)) return true
                return super.commitText(text, newCursorPosition)
            }

            override fun deleteSurroundingText(beforeLength: Int, afterLength: Int): Boolean {
                if (handleModifiedDelete(beforeLength, resetTerminalBuffer = false)) return true
                return super.deleteSurroundingText(beforeLength, afterLength)
            }

            override fun deleteSurroundingTextInCodePoints(beforeLength: Int, afterLength: Int): Boolean {
                if (handleModifiedDelete(beforeLength, resetTerminalBuffer = false)) return true
                return super.deleteSurroundingTextInCodePoints(beforeLength, afterLength)
            }

            override fun sendKeyEvent(event: KeyEvent): Boolean {
                if ((ctrlArmed || altArmed) && event.action == KeyEvent.ACTION_DOWN) {
                    val seq = encodeModifiedKeyEvent(event, ctrlArmed, altArmed)
                    if (seq != null) {
                        swallowedKeyCode = event.keyCode
                        consumeModifiersAndEmit(seq)
                        return true
                    }
                }
                if (event.action == KeyEvent.ACTION_UP && event.keyCode == swallowedKeyCode) {
                    swallowedKeyCode = KeyEvent.KEYCODE_UNKNOWN
                    return true
                }
                return super.sendKeyEvent(event)
            }
        }

    /**
     * [BaseInputConnection] backed by a local [SpannableStringBuilder] that
     * represents the current terminal input line.
     *
     * Gboard/SwiftKey query this buffer via `getTextBeforeCursor`,
     * `getSurroundingText`, `getExtractedText`, etc., so suggestions,
     * autocorrect, swipe typing, and re-composing previous words work natively.
     * On every edit (coalesced across `beginBatchEdit`/`endBatchEdit`), we
     * compute the minimal codepoint-safe diff against [lastSyncedText] and
     * emit it atomically to the terminal.
     */
    private inner class TerminalInputConnection : BaseInputConnection(this@QuartzWebView, true) {
        private val buffer = SpannableStringBuilder()
        private var lastSyncedText: String = ""
        private var batchDepth: Int = 0
        private var pendingExtraDeletes: Int = 0
        private var updateSelectionScheduled: Boolean = false
        private val updateSelectionRunnable = Runnable {
            updateSelectionScheduled = false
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

        fun resetBuffer(restartIme: Boolean) {
            removeCallbacks(updateSelectionRunnable)
            updateSelectionScheduled = false
            removeComposingSpans(buffer)
            buffer.clear()
            lastSyncedText = ""
            pendingExtraDeletes = 0
            batchDepth = 0
            Selection.setSelection(buffer, 0, 0)
            if (restartIme) {
                restartImeInput()
            }
        }

        private fun updateImmSelection() {
            if (!updateSelectionScheduled) {
                updateSelectionScheduled = true
                post(updateSelectionRunnable)
            }
        }

        private fun syncBufferToTerminal() {
            if (batchDepth > 0) return
            val current = buffer.toString()
            val diff = computeTerminalDiff(lastSyncedText, current)
            val extraDeletes = pendingExtraDeletes
            pendingExtraDeletes = 0
            lastSyncedText = current

            val payload = if (extraDeletes > 0) {
                "\u007f".repeat(extraDeletes) + diff
            } else {
                diff
            }

            if (payload.isNotEmpty()) {
                emitTerminalSequence(payload)
            }

            if (current.endsWith('\n') || current.endsWith('\r')) {
                resetBuffer(restartIme = true)
            } else {
                updateImmSelection()
            }
        }

        override fun beginBatchEdit(): Boolean {
            batchDepth++
            return super.beginBatchEdit()
        }

        override fun endBatchEdit(): Boolean {
            val ok = super.endBatchEdit()
            if (batchDepth > 0) batchDepth--
            if (batchDepth == 0) {
                syncBufferToTerminal()
            }
            return ok
        }

        override fun setComposingText(text: CharSequence?, newCursorPosition: Int): Boolean {
            if (handleModifiedText(text, resetTerminalBuffer = true)) return true
            val ok = super.setComposingText(text, newCursorPosition)
            syncBufferToTerminal()
            return ok
        }

        override fun setComposingRegion(start: Int, end: Int): Boolean {
            val ok = super.setComposingRegion(start, end)
            if (batchDepth == 0) updateImmSelection()
            return ok
        }

        override fun commitText(text: CharSequence?, newCursorPosition: Int): Boolean {
            if (handleModifiedText(text, resetTerminalBuffer = true)) return true
            val ok = super.commitText(text, newCursorPosition)
            syncBufferToTerminal()
            return ok
        }

        override fun finishComposingText(): Boolean {
            val ok = super.finishComposingText()
            syncBufferToTerminal()
            return ok
        }

        override fun deleteSurroundingText(beforeLength: Int, afterLength: Int): Boolean {
            if (handleModifiedDelete(beforeLength, resetTerminalBuffer = true)) return true
            val selStart = Selection.getSelectionStart(buffer).coerceIn(0, buffer.length)
            val availableCodePoints = Character.codePointCount(buffer, 0, selStart)
            // Cap overflow so IMEs that pass a large beforeLength to clear a field
            // cannot flood the PTY with dozens of DEL bytes.
            val overflow = (beforeLength - availableCodePoints).coerceIn(0, MAX_OVERFLOW_DELETES)
            val ok = super.deleteSurroundingText(beforeLength, afterLength)
            if (overflow > 0) {
                pendingExtraDeletes += overflow
            }
            syncBufferToTerminal()
            return ok
        }

        override fun deleteSurroundingTextInCodePoints(beforeLength: Int, afterLength: Int): Boolean {
            if (handleModifiedDelete(beforeLength, resetTerminalBuffer = true)) return true
            val selStart = Selection.getSelectionStart(buffer).coerceIn(0, buffer.length)
            val availableCodePoints = Character.codePointCount(buffer, 0, selStart)
            val overflow = (beforeLength - availableCodePoints).coerceIn(0, MAX_OVERFLOW_DELETES)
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
            syncBufferToTerminal()
            emitTerminalSequence("\r")
            resetBuffer(restartIme = true)
            return true
        }

        override fun sendKeyEvent(event: KeyEvent): Boolean {
            if (event.action == KeyEvent.ACTION_UP && event.keyCode == swallowedKeyCode) {
                swallowedKeyCode = KeyEvent.KEYCODE_UNKNOWN
                return true
            }

            if (event.action == KeyEvent.ACTION_MULTIPLE) {
                @Suppress("DEPRECATION")
                val chars = event.characters
                if (!chars.isNullOrEmpty()) {
                    if (ctrlArmed || altArmed) {
                        val seq = encodeModifiedText(chars, ctrlArmed, altArmed)
                        resetBuffer(restartIme = false)
                        consumeModifiersAndEmit(seq)
                    } else {
                        super.commitText(chars, 1)
                        syncBufferToTerminal()
                    }
                    return true
                }
            }

            if (event.action == KeyEvent.ACTION_DOWN) {
                if (ctrlArmed || altArmed) {
                    val seq = encodeModifiedKeyEvent(event, ctrlArmed, altArmed)
                    if (seq != null) {
                        swallowedKeyCode = event.keyCode
                        resetBuffer(restartIme = false)
                        consumeModifiersAndEmit(seq)
                        return true
                    }
                }

                when (event.keyCode) {
                    KeyEvent.KEYCODE_DEL -> {
                        swallowedKeyCode = event.keyCode
                        val selStart = Selection.getSelectionStart(buffer).coerceIn(0, buffer.length)
                        val selEnd = Selection.getSelectionEnd(buffer).coerceIn(0, buffer.length)
                        if (selStart != selEnd) {
                            buffer.delete(minOf(selStart, selEnd), maxOf(selStart, selEnd))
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
                        syncBufferToTerminal()
                        emitTerminalSequence("\r")
                        resetBuffer(restartIme = true)
                        return true
                    }

                    KeyEvent.KEYCODE_FORWARD_DEL -> {
                        swallowedKeyCode = event.keyCode
                        syncBufferToTerminal()
                        emitTerminalSequence("\u001b[3~")
                        resetBuffer(restartIme = true)
                        return true
                    }

                    KeyEvent.KEYCODE_TAB,
                    KeyEvent.KEYCODE_ESCAPE,
                    KeyEvent.KEYCODE_DPAD_UP,
                    KeyEvent.KEYCODE_DPAD_DOWN,
                    KeyEvent.KEYCODE_DPAD_LEFT,
                    KeyEvent.KEYCODE_DPAD_RIGHT,
                    KeyEvent.KEYCODE_MOVE_HOME,
                    KeyEvent.KEYCODE_MOVE_END,
                    KeyEvent.KEYCODE_PAGE_UP,
                    KeyEvent.KEYCODE_PAGE_DOWN -> {
                        val seq = encodeModifiedKeyEvent(event, ctrl = false, alt = false)
                        if (seq != null) {
                            swallowedKeyCode = event.keyCode
                            syncBufferToTerminal()
                            emitTerminalSequence(seq)
                            resetBuffer(restartIme = true)
                            return true
                        }
                    }

                    else -> {
                        val u = event.unicodeChar
                        if (u > 0 && !event.isCtrlPressed && !event.isAltPressed) {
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
        if ((ctrlArmed || altArmed) && event.action == KeyEvent.ACTION_DOWN) {
            val seq = encodeModifiedKeyEvent(event, ctrlArmed, altArmed)
            if (seq != null) {
                swallowedKeyCode = event.keyCode
                activeTerminalConnection?.resetBuffer(restartIme = false)
                consumeModifiersAndEmit(seq)
                return true
            }
        }
        return super.dispatchKeyEvent(event)
    }

    companion object {
        private const val MAX_OVERFLOW_DELETES = 8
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
            var head = text[0].toString()
            val rest = text.substring(1)
            if (ctrl) head = toCtrlChar(text[0])
            if (alt) head = "\u001b$head"
            return head + rest
        }

        fun encodeCsiCursorKey(finalByte: Char, ctrl: Boolean, alt: Boolean): String {
            val mod = 1 + (if (alt) 2 else 0) + (if (ctrl) 4 else 0)
            return if (mod == 1) "\u001b[$finalByte" else "\u001b[1;${mod}$finalByte"
        }

        fun encodeCsiTildeKey(code: Int, ctrl: Boolean, alt: Boolean): String {
            val mod = 1 + (if (alt) 2 else 0) + (if (ctrl) 4 else 0)
            return if (mod == 1) "\u001b[${code}~" else "\u001b[${code};${mod}~"
        }

        fun encodeModifiedKeyEvent(event: KeyEvent, ctrl: Boolean, alt: Boolean): String? {
            return when (event.keyCode) {
                KeyEvent.KEYCODE_ENTER, KeyEvent.KEYCODE_NUMPAD_ENTER -> {
                    var s = if (ctrl) "\n" else "\r"
                    if (alt) s = "\u001b$s"
                    s
                }
                KeyEvent.KEYCODE_DEL -> {
                    var s = if (ctrl) "\u0008" else "\u007f"
                    if (alt) s = "\u001b$s"
                    s
                }
                KeyEvent.KEYCODE_TAB -> if (alt) "\u001b\t" else "\t"
                KeyEvent.KEYCODE_ESCAPE -> "\u001b"
                KeyEvent.KEYCODE_SPACE -> encodeModifiedText(" ", ctrl, alt)
                KeyEvent.KEYCODE_DPAD_UP -> encodeCsiCursorKey('A', ctrl, alt)
                KeyEvent.KEYCODE_DPAD_DOWN -> encodeCsiCursorKey('B', ctrl, alt)
                KeyEvent.KEYCODE_DPAD_RIGHT -> encodeCsiCursorKey('C', ctrl, alt)
                KeyEvent.KEYCODE_DPAD_LEFT -> encodeCsiCursorKey('D', ctrl, alt)
                KeyEvent.KEYCODE_MOVE_HOME -> encodeCsiCursorKey('H', ctrl, alt)
                KeyEvent.KEYCODE_MOVE_END -> encodeCsiCursorKey('F', ctrl, alt)
                KeyEvent.KEYCODE_PAGE_UP -> encodeCsiTildeKey(5, ctrl, alt)
                KeyEvent.KEYCODE_PAGE_DOWN -> encodeCsiTildeKey(6, ctrl, alt)
                else -> {
                    val u = event.unicodeChar
                    if (u > 0) encodeModifiedText(String(Character.toChars(u)), ctrl, alt) else null
                }
            }
        }
    }
}
