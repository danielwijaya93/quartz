package dev.quartz.mobile

import android.content.Context
import android.util.AttributeSet
import android.view.KeyEvent
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputConnection
import android.view.inputmethod.InputConnectionWrapper
import android.view.inputmethod.InputMethodManager
import android.webkit.WebView

/**
 * WebView subclass that intercepts soft-keyboard (IME) text and key events while
 * Ctrl or Alt is latched on [TerminalAccessoryBar].
 *
 * Intercepting at the [InputConnection] layer is essential on Android because
 * keyboards like Gboard/SwiftKey buffer letters in IME composition
 * (`setComposingText`) before xterm.js ever fires `onData`.
 */
class QuartzWebView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
) : WebView(context, attrs) {

    var ctrlArmed: Boolean = false
    var altArmed: Boolean = false

    /** Called with the resolved terminal escape sequence when an armed modifier consumes a key. */
    var onModifiedSequence: ((String) -> Unit)? = null

    /** Called after a one-shot modifier is consumed so the accessory bar can un-highlight. */
    var onModifiersCleared: (() -> Unit)? = null

    private var activeInputConnection: InputConnection? = null
    private var swallowedKeyCode: Int = KeyEvent.KEYCODE_UNKNOWN

    /**
     * Commit any in-progress IME composition and reset the IME's composing buffer
     * (without dismissing the keyboard) so the next keypress arrives cleanly as a
     * single character rather than appended to a composing word.
     */
    fun flushImeComposition() {
        activeInputConnection?.finishComposingText()
        restartImeInput()
    }

    private fun restartImeInput() {
        post {
            val imm = context.getSystemService(Context.INPUT_METHOD_SERVICE) as? InputMethodManager
            imm?.restartInput(this)
        }
    }

    private fun consumeModifiersAndEmit(seq: String) {
        ctrlArmed = false
        altArmed = false
        post {
            onModifiersCleared?.invoke()
            onModifiedSequence?.invoke(seq)
        }
        restartImeInput()
    }

    override fun onCreateInputConnection(outAttrs: EditorInfo): InputConnection? {
        val base = super.onCreateInputConnection(outAttrs) ?: return null
        val wrapped = object : InputConnectionWrapper(base, true) {
            override fun setComposingText(text: CharSequence?, newCursorPosition: Int): Boolean {
                if ((ctrlArmed || altArmed) && !text.isNullOrEmpty()) {
                    val seq = encodeModifiedText(text.toString(), ctrlArmed, altArmed)
                    consumeModifiersAndEmit(seq)
                    return true
                }
                return super.setComposingText(text, newCursorPosition)
            }

            override fun commitText(text: CharSequence?, newCursorPosition: Int): Boolean {
                if ((ctrlArmed || altArmed) && !text.isNullOrEmpty()) {
                    val seq = encodeModifiedText(text.toString(), ctrlArmed, altArmed)
                    consumeModifiersAndEmit(seq)
                    return true
                }
                return super.commitText(text, newCursorPosition)
            }

            override fun deleteSurroundingText(beforeLength: Int, afterLength: Int): Boolean {
                if ((ctrlArmed || altArmed) && beforeLength > 0) {
                    var seq = if (ctrlArmed) "\u0008" else "\u007f"
                    if (altArmed) seq = "\u001b$seq"
                    consumeModifiersAndEmit(seq)
                    return true
                }
                return super.deleteSurroundingText(beforeLength, afterLength)
            }

            override fun deleteSurroundingTextInCodePoints(beforeLength: Int, afterLength: Int): Boolean {
                if ((ctrlArmed || altArmed) && beforeLength > 0) {
                    var seq = if (ctrlArmed) "\u0008" else "\u007f"
                    if (altArmed) seq = "\u001b$seq"
                    consumeModifiersAndEmit(seq)
                    return true
                }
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
        activeInputConnection = wrapped
        return wrapped
    }

    override fun dispatchKeyEvent(event: KeyEvent): Boolean {
        if ((ctrlArmed || altArmed) && event.action == KeyEvent.ACTION_DOWN) {
            val seq = encodeModifiedKeyEvent(event, ctrlArmed, altArmed)
            if (seq != null) {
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
                    if (u > 0) encodeModifiedText(u.toChar().toString(), ctrl, alt) else null
                }
            }
        }
    }
}
