package dev.quartz.mobile

import android.text.InputType
import android.view.KeyEvent
import okhttp3.OkHttpClient
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class QuartzMobileUnitTest {

    @Test
    fun shortPathAbbreviatesHomePrefix() {
        assertEquals("~", QuartzFormat.shortPath("/home/dw", "/home/dw"))
        assertEquals("~/repo", QuartzFormat.shortPath("/home/dw/repo", "/home/dw"))
        assertEquals("/home/dw2/repo", QuartzFormat.shortPath("/home/dw2/repo", "/home/dw"))
        assertEquals("/tmp/work", QuartzFormat.shortPath("/tmp/work", ""))
    }

    @Test
    fun friendlyOfflineReasonMapsCommonNetworkErrors() {
        assertEquals("Connection refused", QuartzFormat.friendlyOfflineReason("net::ERR_CONNECTION_REFUSED"))
        assertEquals("Connection timed out", QuartzFormat.friendlyOfflineReason("ERR_CONNECTION_TIMED_OUT"))
        assertEquals("Host unreachable", QuartzFormat.friendlyOfflineReason("net::ERR_NAME_NOT_RESOLVED"))
        assertEquals("No network connection", QuartzFormat.friendlyOfflineReason("net::ERR_INTERNET_DISCONNECTED"))
        assertEquals("Address unreachable", QuartzFormat.friendlyOfflineReason("net::ERR_ADDRESS_UNREACHABLE"))
        assertEquals("CUSTOM_ERR", QuartzFormat.friendlyOfflineReason("net::CUSTOM_ERR"))
        assertEquals("Connection failed", QuartzFormat.friendlyOfflineReason(""))
    }

    @Test
    fun resolveTerminalTitleDisambiguatesUnnamedDuplicates() {
        val unnamedCounts = mapOf("/home/dw/repo" to 2, "/home/dw/other" to 1)
        val seen = mutableMapOf<String, Int>()

        val explicit = RemoteTerminal("t1", "/home/dw/repo", alive = true, title = "Fix SSE")
        val unnamed1 = RemoteTerminal("t2", "/home/dw/repo", alive = true, title = null)
        val unnamed2 = RemoteTerminal("t3", "/home/dw/repo", alive = true, title = "   ")
        val single = RemoteTerminal("t4", "/home/dw/other", alive = true, title = null)

        assertEquals("Fix SSE", QuartzFormat.resolveTerminalTitle(explicit, unnamedCounts, seen))
        assertEquals("repo #1", QuartzFormat.resolveTerminalTitle(unnamed1, unnamedCounts, seen))
        assertEquals("repo #2", QuartzFormat.resolveTerminalTitle(unnamed2, unnamedCounts, seen))
        assertEquals("other", QuartzFormat.resolveTerminalTitle(single, unnamedCounts, seen))
    }

    @Test
    fun parseTerminalsJsonFiltersDeadAndExcludedKeys() {
        val json = JSONObject(
            """
            {
              "terminals": [
                {"term_id": "t1", "cwd": "/home/dw/a", "alive": true, "title": "Auth tests", "session_id": "s1", "status": "done", "status_message": "Completed in 3.2s", "status_updated_at": 1700.5, "in_inbox": true},
                {"term_id": "t2", "cwd": "/home/dw/b", "alive": false, "title": "Dead"},
                {"term_id": "t3", "cwd": "/home/dw/c", "alive": true, "title": null, "session_id": null}
              ]
            }
            """.trimIndent(),
        )
        val excluded = setOf(QuartzFormat.sessionKey("m1", "t3"))
        val parsed = QuartzApiClient.parseTerminalsJson(json, machineId = "m1", excludedKeys = excluded)
        assertEquals(1, parsed.size)
        assertEquals("t1", parsed[0].termId)
        assertEquals("Auth tests", parsed[0].title)
        assertEquals("s1", parsed[0].sessionId)
        assertEquals("done", parsed[0].status)
        assertEquals("Completed in 3.2s", parsed[0].statusMessage)
        assertEquals(1700.5, parsed[0].statusUpdatedAt, 0.001)
        assertTrue(parsed[0].inInbox)
    }

    @Test
    fun dismissFromInboxPostsDismissEndpoint() {
        MockWebServer().use { server ->
            server.enqueue(MockResponse().setResponseCode(200).setBody("""{"ok":true}"""))
            server.enqueue(MockResponse().setResponseCode(500))
            server.start()

            val machine = MachineProfile(
                id = "m1",
                name = "devbox",
                url = server.url("").toString().trimEnd('/'),
                token = "tok",
            )
            val client = OkHttpClient()
            assertTrue(QuartzApiClient.dismissFromInbox(client, machine, "term-1"))
            val req = server.takeRequest()
            assertEquals("POST", req.method)
            assertEquals("/api/terminals/term-1/dismiss", req.path)
            assertEquals("Bearer tok", req.getHeader("Authorization"))

            assertFalse(QuartzApiClient.dismissFromInbox(client, machine, "term-err"))
        }
    }

    @Test
    fun fetchMachineSnapshotAndDeleteTerminalAgainstMockServer() {
        MockWebServer().use { server ->
            server.enqueue(
                MockResponse()
                    .setResponseCode(200)
                    .setBody(
                        """{"terminals":[{"term_id":"term-1","cwd":"/home/dw/app","alive":true,"title":"Main"}]}""",
                    ),
            )
            server.enqueue(
                MockResponse()
                    .setResponseCode(200)
                    .setBody("""{"home":"/home/dw"}"""),
            )
            server.enqueue(MockResponse().setResponseCode(200))
            server.enqueue(MockResponse().setResponseCode(404))
            server.enqueue(MockResponse().setResponseCode(500))
            server.start()

            val machine = MachineProfile(
                id = "m1",
                name = "devbox",
                url = server.url("").toString().trimEnd('/'),
                token = "secret-tok",
            )
            val client = OkHttpClient()

            val snap = QuartzApiClient.fetchMachineSnapshot(client, machine)
            assertTrue(snap.online)
            assertEquals("/home/dw", snap.homeDir)
            assertEquals(1, snap.terminals.size)
            assertEquals("term-1", snap.terminals[0].termId)
            assertEquals("Bearer secret-tok", server.takeRequest().getHeader("Authorization"))
            server.takeRequest() // /api/info

            assertTrue(QuartzApiClient.deleteTerminal(client, machine, "term-1"))
            assertTrue(QuartzApiClient.deleteTerminal(client, machine, "term-gone"))
            assertFalse(QuartzApiClient.deleteTerminal(client, machine, "term-err"))
        }
    }

    @Test
    fun fetchMachineSnapshotReportsOfflineStatusOnHttpError() {
        MockWebServer().use { server ->
            server.enqueue(MockResponse().setResponseCode(500))
            server.start()
            val machine = MachineProfile(
                id = "m3",
                name = "down",
                url = server.url("").toString().trimEnd('/'),
                token = "",
            )
            val snap = QuartzApiClient.fetchMachineSnapshot(OkHttpClient(), machine)
            assertFalse(snap.online)
            assertEquals(MachineStatus.OFFLINE, snap.status)
        }
    }

    @Test
    fun fetchMachineSnapshotReportsOnlineStatusOnSuccess() {
        MockWebServer().use { server ->
            server.enqueue(MockResponse().setResponseCode(200).setBody("{\"terminals\":[]}"))
            server.enqueue(MockResponse().setResponseCode(200).setBody("{\"home\":\"/home/dw\"}"))
            server.start()
            val machine = MachineProfile(
                id = "m4",
                name = "up",
                url = server.url("").toString().trimEnd('/'),
                token = "",
            )
            val snap = QuartzApiClient.fetchMachineSnapshot(OkHttpClient(), machine)
            assertTrue(snap.online)
            assertEquals(MachineStatus.ONLINE, snap.status)
        }
    }

    @Test
    fun snapshotStatusDefaultsFromOnlineFlag() {
        val onlineSnap = MachineSnapshot(
            machine = MachineProfile("m5", "x", "http://127.0.0.1:8765", ""),
            online = true,
            homeDir = "",
            terminals = emptyList(),
        )
        assertEquals(MachineStatus.ONLINE, onlineSnap.status)
    }

    @Test
    fun fetchMachineSnapshotReportsOfflineOnHttpError() {
        MockWebServer().use { server ->
            server.enqueue(MockResponse().setResponseCode(401))
            server.enqueue(MockResponse().setResponseCode(401))
            server.start()

            val machine = MachineProfile(
                id = "m2",
                name = "locked",
                url = server.url("").toString().trimEnd('/'),
                token = "wrong",
            )
            val snap = QuartzApiClient.fetchMachineSnapshot(OkHttpClient(), machine)
            assertFalse(snap.online)
            assertEquals("HTTP 401", snap.errorDetail)
            assertTrue(snap.terminals.isEmpty())
            assertNull(QuartzApiClient.resolveFirstAliveTerminalId(OkHttpClient(), machine.url, machine.token))
        }
    }

    @Test
    fun sseFailureHysteresisAvoidsFlickerOnSingleDropAndMarksOfflineImmediatelyOnAuthError() {
        // Single transient drop while ONLINE -> immediate retry without flipping OFFLINE
        val firstDrop = decideSseFailure(MachineStatus.ONLINE, consecutiveFailures = 1)
        assertFalse(firstDrop.markOffline)
        assertTrue(firstDrop.immediateRetry)

        // Second consecutive failure while ONLINE -> mark OFFLINE and back off
        val secondDrop = decideSseFailure(MachineStatus.ONLINE, consecutiveFailures = 2)
        assertTrue(secondDrop.markOffline)
        assertFalse(secondDrop.immediateRetry)

        // Initial connect failure from UNKNOWN -> mark OFFLINE immediately
        val initialFail = decideSseFailure(MachineStatus.UNKNOWN, consecutiveFailures = 1)
        assertTrue(initialFail.markOffline)
        assertFalse(initialFail.immediateRetry)

        // Auth failure (401/403) while ONLINE -> mark OFFLINE immediately without fast retry
        val authFail401 = decideSseFailure(MachineStatus.ONLINE, consecutiveFailures = 1, httpStatusCode = 401)
        assertTrue(authFail401.markOffline)
        assertFalse(authFail401.immediateRetry)
        val authFail403 = decideSseFailure(MachineStatus.ONLINE, consecutiveFailures = 1, httpStatusCode = 403)
        assertTrue(authFail403.markOffline)
        assertFalse(authFail403.immediateRetry)
    }

    @Test
    fun resolveNewSessionMachinesDeduplicatesAndIncludesInitialMachine() {
        val m1 = MachineProfile("m1", "mac-mini", "http://100.64.0.1:8765", "t1")
        val m2 = MachineProfile("m2", "laptop", "http://100.64.0.2:8765", "t2")
        val m3 = MachineProfile("m3", "termux", "http://127.0.0.1:8765", "")

        // Preserves order and selects initialMachine when present
        val (list1, init1) = resolveNewSessionMachines(listOf(m1, m2, m1), initialMachine = m2)
        assertEquals(listOf(m1, m2), list1)
        assertEquals(m2, init1)

        // Appends initialMachine when not already in list
        val (list2, init2) = resolveNewSessionMachines(listOf(m1, m2), initialMachine = m3)
        assertEquals(listOf(m1, m2, m3), list2)
        assertEquals(m3, init2)
    }

    @Test
    fun pollClientRetriesOnStaleKeepAliveConnectionFailure() {
        assertTrue(QuartzHttp.pollClient.retryOnConnectionFailure)
        assertTrue(QuartzHttp.pollClient.connectTimeoutMillis >= 5_000)
        assertTrue(QuartzHttp.pollClient.readTimeoutMillis >= 5_000)
    }

    @Test
    fun effectiveStatusIsOffWheneverMachineOffline() {
        assertEquals("off", QuartzFormat.effectiveStatus("working", online = false))
        assertEquals("off", QuartzFormat.effectiveStatus("done", online = false))
        assertEquals("off", QuartzFormat.effectiveStatus("error", online = false))
        assertEquals("off", QuartzFormat.effectiveStatus("idle", online = false))
        assertEquals("working", QuartzFormat.effectiveStatus("working", online = true))
        assertEquals("done", QuartzFormat.effectiveStatus("done", online = true))
    }

    @Test
    fun mergeFetchedFiltersPendingCloseAndMasksPendingDismiss() {
        val fetched = listOf(
            RemoteTerminal("t1", "/home/dw/a", alive = true, title = "Keep", status = "done", statusUpdatedAt = 100.0, inInbox = true),
            RemoteTerminal("t2", "/home/dw/b", alive = true, title = "ClosedOffline", status = "working", statusUpdatedAt = 100.0),
            RemoteTerminal("t3", "/home/dw/c", alive = true, title = "Working", status = "working", statusUpdatedAt = 100.0),
        )
        val merged = QuartzFormat.mergeFetchedTerminals(
            fetched = fetched,
            machineId = "m1",
            pendingCloseKeys = setOf("m1:t2", "m2:other"),
            pendingDismissUpdatedAt = mapOf("m1:t1" to 100.0, "m2:other" to 5.0),
        )
        assertEquals(listOf("t1", "t3"), merged.terminals.map { it.termId })
        assertFalse(merged.terminals[0].inInbox)
        // Still awaiting replay, so both m1 entries survive; m2 entries untouched.
        assertEquals(setOf("m1:t2", "m2:other"), merged.pendingCloseKeys)
        assertEquals(mapOf("m1:t1" to 100.0, "m2:other" to 5.0), merged.pendingDismissUpdatedAt)
    }

    @Test
    fun mergeFetchedPrunesAbsentAndSupersededPendingEntries() {
        val fetched = listOf(
            // Newer done event than the one dismissed offline: must show in Inbox again.
            RemoteTerminal("t1", "/home/dw/a", alive = true, status = "done", statusUpdatedAt = 200.0, inInbox = true),
        )
        val merged = QuartzFormat.mergeFetchedTerminals(
            fetched = fetched,
            machineId = "m1",
            pendingCloseKeys = setOf("m1:gone"),
            pendingDismissUpdatedAt = mapOf("m1:t1" to 100.0, "m1:gone" to 100.0),
        )
        assertEquals(listOf("t1"), merged.terminals.map { it.termId })
        assertTrue(merged.terminals[0].inInbox)
        assertTrue(merged.pendingCloseKeys.isEmpty())
        assertTrue(merged.pendingDismissUpdatedAt.isEmpty())
    }

    @Test
    fun lastKnownCacheJsonRoundTrips() {
        val cache = mapOf(
            "m1" to CachedMachineTerminals(
                homeDir = "/home/dw",
                terminals = listOf(
                    RemoteTerminal(
                        termId = "t1",
                        cwd = "/home/dw/repo",
                        alive = true,
                        title = "Fix SSE",
                        sessionId = "s1",
                        status = "done",
                        statusMessage = "Completed in 3.2s",
                        statusUpdatedAt = 1700.5,
                        inInbox = true,
                    ),
                    RemoteTerminal("t2", "/home/dw/other", alive = true, title = null, status = "working", statusUpdatedAt = 0.0),
                ),
            ),
            "m2" to CachedMachineTerminals(homeDir = "", terminals = emptyList()),
        )
        val decoded = QuartzFormat.decodeLastKnown(QuartzFormat.encodeLastKnown(cache))
        assertEquals(cache, decoded)
        assertTrue(QuartzFormat.decodeLastKnown("").isEmpty())
        assertTrue(QuartzFormat.decodeLastKnown("not json").isEmpty())
    }

    @Test
    fun terminalTextareaDetectionDistinguishesTerminalFromOtherInputs() {
        val xtermTextarea = InputType.TYPE_CLASS_TEXT or
            InputType.TYPE_TEXT_FLAG_MULTI_LINE or
            InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
        assertTrue(isTerminalTextareaInputType(xtermTextarea))
        assertFalse(isTerminalTextareaInputType(InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_WEB_EDIT_TEXT))
        assertFalse(isTerminalTextareaInputType(InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_MULTI_LINE or InputType.TYPE_TEXT_VARIATION_WEB_PASSWORD))
    }

    @Test
    fun terminalInputTypeWithSuggestionsClearsAutoCorrectNoSuggestionsAndCaps() {
        val raw = InputType.TYPE_CLASS_TEXT or
            InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS or
            InputType.TYPE_TEXT_FLAG_AUTO_CORRECT or
            InputType.TYPE_TEXT_FLAG_CAP_SENTENCES or
            InputType.TYPE_TEXT_FLAG_CAP_WORDS or
            InputType.TYPE_TEXT_FLAG_CAP_CHARACTERS
        val out = terminalInputTypeWithSuggestions(raw)
        assertEquals(InputType.TYPE_CLASS_TEXT, out and InputType.TYPE_MASK_CLASS)
        assertTrue((out and InputType.TYPE_TEXT_FLAG_MULTI_LINE) != 0)
        assertEquals(0, out and InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS)
        assertEquals(0, out and InputType.TYPE_TEXT_FLAG_AUTO_CORRECT)
        assertEquals(0, out and InputType.TYPE_TEXT_FLAG_CAP_SENTENCES)
        assertEquals(0, out and InputType.TYPE_TEXT_FLAG_CAP_WORDS)
        assertEquals(0, out and InputType.TYPE_TEXT_FLAG_CAP_CHARACTERS)

        val zeroOut = terminalInputTypeWithSuggestions(0)
        assertEquals(InputType.TYPE_CLASS_TEXT, zeroOut and InputType.TYPE_MASK_CLASS)
        assertTrue((zeroOut and InputType.TYPE_TEXT_FLAG_MULTI_LINE) != 0)
    }

    @Test
    fun computeDeleteOverflowGuardsUtf16SelectionCursorAndSentinels() {
        // Emoji "👍" is 2 UTF-16 code units: beforeLength=2 with availableBefore=2 -> 0 overflow
        assertEquals(0, computeDeleteOverflow(beforeLength = 2, availableBefore = 2, selStart = 2, selEnd = 2, bufferLength = 2))
        // Non-collapsed selection -> 0 overflow
        assertEquals(0, computeDeleteOverflow(beforeLength = 5, availableBefore = 1, selStart = 1, selEnd = 3, bufferLength = 3))
        // Cursor not at end of buffer -> 0 overflow
        assertEquals(0, computeDeleteOverflow(beforeLength = 3, availableBefore = 1, selStart = 1, selEnd = 1, bufferLength = 4))
        // Sentinel clear-field request (> MAX_OVERFLOW_DELETES) -> 0 overflow
        assertEquals(0, computeDeleteOverflow(beforeLength = 100, availableBefore = 0, selStart = 0, selEnd = 0, bufferLength = 0))
        // Single backspace on empty buffer -> 1 overflow
        assertEquals(1, computeDeleteOverflow(beforeLength = 1, availableBefore = 0, selStart = 0, selEnd = 0, bufferLength = 0))
        // Swipe-delete of 5 chars on empty buffer -> 5 overflow
        assertEquals(5, computeDeleteOverflow(beforeLength = 5, availableBefore = 0, selStart = 0, selEnd = 0, bufferLength = 0))
    }

    @Test
    fun computeForwardDeleteCountHandlesEmptyEndAndSentinels() {
        assertEquals(1, computeForwardDeleteCount(beforeLength = 0, afterLength = 1, selStart = 0, selEnd = 0, bufferLength = 0))
        assertEquals(3, computeForwardDeleteCount(beforeLength = 0, afterLength = 3, selStart = 4, selEnd = 4, bufferLength = 4))
        // Non-zero beforeLength -> 0
        assertEquals(0, computeForwardDeleteCount(beforeLength = 1, afterLength = 1, selStart = 0, selEnd = 0, bufferLength = 0))
        // Cursor not at end -> 0
        assertEquals(0, computeForwardDeleteCount(beforeLength = 0, afterLength = 1, selStart = 1, selEnd = 1, bufferLength = 4))
        // Non-collapsed selection -> 0
        assertEquals(0, computeForwardDeleteCount(beforeLength = 0, afterLength = 1, selStart = 2, selEnd = 4, bufferLength = 4))
        // Sentinel afterLength -> 0
        assertEquals(0, computeForwardDeleteCount(beforeLength = 0, afterLength = 100, selStart = 0, selEnd = 0, bufferLength = 0))
    }

    @Test
    fun computeTerminalSyncSequenceHandlesCursorMovesMidBufferEditsPasteAndEmoji() {
        // Pure cursor move left / right
        assertEquals("\u001b[D\u001b[D", computeTerminalSyncSequence("abcd", 0, "abcd", 2))
        assertEquals("\u001b[C", computeTerminalSyncSequence("abcd", 2, "abcd", 1))
        assertEquals("", computeTerminalSyncSequence("abcd", 1, "abcd", 1))

        // Mid-buffer insert preserving cursor offset
        assertEquals(
            "\u001b[C\u001b[C\u007f\u007fXcd\u001b[D\u001b[D",
            computeTerminalSyncSequence("abcd", 2, "abXcd", 2),
        )

        // Single trailing newline -> \r without bracketed paste or trailing cursor move
        val singleNl = computeTerminalSync("ls", 0, "ls\n", 0)
        assertFalse(singleNl.usedBracketedPaste)
        assertEquals("\r", singleNl.sequence)

        val singleNlMidCursor = computeTerminalSync("ls", 0, "ls\n", 1)
        assertFalse(singleNlMidCursor.usedBracketedPaste)
        assertEquals("\r", singleNlMidCursor.sequence)

        // Multiline paste -> wrapped in bracketed paste markers
        val paste = computeTerminalSync("echo ", 0, "echo a\nb\r\nc", 0)
        assertTrue(paste.usedBracketedPaste)
        assertEquals("\u001b[200~a\nb\nc\u001b[201~", paste.sequence)

        // Emoji diff + cursor restore
        assertEquals("\u001b[C\u007f\u007f😎!\u001b[D", computeTerminalSyncSequence("hi 👍!", 1, "hi 😎!", 1))
    }

    @Test
    fun encodeKeyCodeAndModifiedTextHandleModifiersAndSpecialKeys() {
        // Modified text
        assertEquals("\u0003", QuartzWebView.encodeModifiedText("c", ctrl = true, alt = false))
        assertEquals("\u001bx", QuartzWebView.encodeModifiedText("x", ctrl = false, alt = true))
        assertEquals("\u001b\u0003", QuartzWebView.encodeModifiedText("c", ctrl = true, alt = true))
        assertEquals("\u001b👍!", QuartzWebView.encodeModifiedText("👍!", ctrl = false, alt = true))
        assertEquals("👍!", QuartzWebView.encodeModifiedText("👍!", ctrl = true, alt = false))

        // CSI helpers with shift
        assertEquals("\u001b[1;2D", QuartzWebView.encodeCsiCursorKey('D', ctrl = false, alt = false, shift = true))
        assertEquals("\u001b[1;5C", QuartzWebView.encodeCsiCursorKey('C', ctrl = true, alt = false, shift = false))
        assertEquals("\u001b[3;5~", QuartzWebView.encodeCsiTildeKey(3, ctrl = true, alt = false, shift = false))
        assertEquals("\u001b[3;2~", QuartzWebView.encodeCsiTildeKey(3, ctrl = false, alt = false, shift = true))

        // Key codes
        assertEquals("\u0017", QuartzWebView.encodeKeyCode(KeyEvent.KEYCODE_DEL, 0, ctrl = true, alt = false))
        assertEquals("\u001b\u007f", QuartzWebView.encodeKeyCode(KeyEvent.KEYCODE_DEL, 0, ctrl = false, alt = true))
        assertEquals("\u001b[3~", QuartzWebView.encodeKeyCode(KeyEvent.KEYCODE_FORWARD_DEL, 0, ctrl = false, alt = false))
        assertEquals("\u001b[3;5~", QuartzWebView.encodeKeyCode(KeyEvent.KEYCODE_FORWARD_DEL, 0, ctrl = true, alt = false))
        assertEquals("\u001b[Z", QuartzWebView.encodeKeyCode(KeyEvent.KEYCODE_TAB, 0, ctrl = false, alt = false, shift = true))
        assertEquals("\u001b\u001b[Z", QuartzWebView.encodeKeyCode(KeyEvent.KEYCODE_TAB, 0, ctrl = false, alt = true, shift = true))
        assertEquals("\u001b\t", QuartzWebView.encodeKeyCode(KeyEvent.KEYCODE_TAB, 0, ctrl = false, alt = true, shift = false))
        assertEquals("\n", QuartzWebView.encodeKeyCode(KeyEvent.KEYCODE_ENTER, 0, ctrl = true, alt = false))
        assertEquals("\n", QuartzWebView.encodeKeyCode(KeyEvent.KEYCODE_ENTER, 0, ctrl = false, alt = false, shift = true))
        assertEquals("\u001b\r", QuartzWebView.encodeKeyCode(KeyEvent.KEYCODE_ENTER, 0, ctrl = false, alt = true))
    }

    @Test
    fun computeTerminalDiffHandlesTypingBackspaceAutocorrectAndEmoji() {
        assertEquals("es", computeTerminalDiff("issu", "issues"))
        assertEquals("\u007f\u007f", computeTerminalDiff("issues", "issu"))
        assertEquals("\u007f\u007fhe ", computeTerminalDiff("teh", "the "))
        assertEquals("\u007f😎", computeTerminalDiff("hi 👍", "hi 😎"))
        assertEquals("\r", computeTerminalDiff("ls", "ls\n"))
    }

    @Test
    fun quartzThemeAccentPresetsFallbackAndCycle() {
        assertEquals("teal", QuartzTheme.presetFor(null).id)
        assertEquals("teal", QuartzTheme.presetFor("unknown").id)
        assertEquals("violet", QuartzTheme.presetFor("VIOLET").id)
        assertEquals("blue", QuartzTheme.nextAccentId("teal"))
        assertEquals("teal", QuartzTheme.nextAccentId("mono"))
        assertEquals(7, QuartzTheme.ACCENTS.size)
    }

    @Test
    fun sameOriginValidatesSchemeHostAndEffectivePort() {
        assertTrue(QuartzFormat.sameOrigin("http://100.64.0.1:8765/api/files/a.txt", "http://100.64.0.1:8765"))
        assertTrue(QuartzFormat.sameOrigin("https://host.example/dl", "https://host.example:443"))
        assertTrue(QuartzFormat.sameOrigin("http://host.example:80/dl", "http://host.example"))
        assertFalse(QuartzFormat.sameOrigin("https://evil.example/dl", "https://host.example"))
        assertFalse(QuartzFormat.sameOrigin("http://host.example:8765/dl", "https://host.example:8765"))
        assertFalse(QuartzFormat.sameOrigin("http://host.example:9000/dl", "http://host.example:8765"))
        assertFalse(QuartzFormat.sameOrigin("not a url", "http://host.example"))
    }

    @Test
    fun stripSchemeAndEncodePathSegment() {
        assertEquals("100.1.2.3:8765", QuartzFormat.stripScheme("http://100.1.2.3:8765"))
        assertEquals("box.ts.net", QuartzFormat.stripScheme("https://box.ts.net"))
        assertEquals("term%201%2F2", QuartzApiClient.encodePathSegment("term 1/2"))
    }

    @Test
    fun fetchMachineSnapshotSkipsInfoCallWhenHomeDirKnown() {
        MockWebServer().use { server ->
            server.enqueue(
                MockResponse()
                    .setResponseCode(200)
                    .setBody("""{"terminals":[{"term_id":"t1","cwd":"/home/dw/app","alive":true}]}"""),
            )
            server.start()
            val machine = MachineProfile(
                id = "m7",
                name = "cached",
                url = server.url("").toString().trimEnd('/'),
                token = "",
            )
            val snap = QuartzApiClient.fetchMachineSnapshot(
                client = OkHttpClient(),
                machine = machine,
                knownHomeDir = "/home/dw",
            )
            assertTrue(snap.online)
            assertEquals("/home/dw", snap.homeDir)
            assertEquals(1, snap.terminals.size)
            assertEquals(1, server.requestCount)
        }
    }

    @Test
    fun sseFailureHysteresisGivesReconnectingOneImmediateRetry() {
        val firstDrop = decideSseFailure(MachineStatus.RECONNECTING, consecutiveFailures = 1)
        assertFalse(firstDrop.markOffline)
        assertTrue(firstDrop.immediateRetry)

        val secondDrop = decideSseFailure(MachineStatus.RECONNECTING, consecutiveFailures = 2)
        assertTrue(secondDrop.markOffline)
        assertFalse(secondDrop.immediateRetry)

        val authFail = decideSseFailure(MachineStatus.RECONNECTING, consecutiveFailures = 1, httpStatusCode = 401)
        assertTrue(authFail.markOffline)
        assertFalse(authFail.immediateRetry)
    }

    @Test
    fun formatConnectionSummaryReflectsSingleAndMultipleMachines() {
        val m1 = MachineProfile("m1", "mac-mini", "http://100.64.0.1:8765", "t1")
        val m2 = MachineProfile("m2", "laptop", "http://100.64.0.2:8765", "t2")

        assertEquals("No machines configured", formatConnectionSummary(emptyList()) { MachineStatus.OFFLINE })
        assertEquals("Connected · mac-mini", formatConnectionSummary(listOf(m1)) { MachineStatus.ONLINE })
        assertEquals("Reconnecting · mac-mini", formatConnectionSummary(listOf(m1)) { MachineStatus.RECONNECTING })
        assertEquals("Offline · mac-mini", formatConnectionSummary(listOf(m1)) { MachineStatus.OFFLINE })

        assertEquals("2/2 connected", formatConnectionSummary(listOf(m1, m2)) { MachineStatus.ONLINE })
        assertEquals(
            "1/2 connected · reconnecting",
            formatConnectionSummary(listOf(m1, m2)) { if (it == "m1") MachineStatus.ONLINE else MachineStatus.RECONNECTING },
        )
        assertEquals(
            "1/2 connected",
            formatConnectionSummary(listOf(m1, m2)) { if (it == "m1") MachineStatus.ONLINE else MachineStatus.OFFLINE },
        )
    }
}
