package dev.quartz.mobile

import android.text.InputType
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
                {"term_id": "t1", "cwd": "/home/dw/a", "alive": true, "title": "Auth tests", "session_id": "s1"},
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
    fun terminalTextareaDetectionDistinguishesTerminalFromOtherInputs() {
        val xtermTextarea = InputType.TYPE_CLASS_TEXT or
            InputType.TYPE_TEXT_FLAG_MULTI_LINE or
            InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
        assertTrue(isTerminalTextareaInputType(xtermTextarea))

        val searchBox = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_WEB_EDIT_TEXT
        assertFalse(isTerminalTextareaInputType(searchBox))

        val passwordField = InputType.TYPE_CLASS_TEXT or
            InputType.TYPE_TEXT_FLAG_MULTI_LINE or
            InputType.TYPE_TEXT_VARIATION_WEB_PASSWORD
        assertFalse(isTerminalTextareaInputType(passwordField))

        assertFalse(isTerminalTextareaInputType(InputType.TYPE_CLASS_NUMBER))
    }

    @Test
    fun terminalInputTypeEnablesSuggestionsWithoutAutoCaps() {
        val textMultiline = InputType.TYPE_CLASS_TEXT or
            InputType.TYPE_TEXT_FLAG_MULTI_LINE or
            InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS or
            InputType.TYPE_TEXT_FLAG_CAP_SENTENCES
        val flagged = terminalInputTypeWithSuggestions(textMultiline)
        assertEquals(flagged, terminalInputTypeWithSuggestions(flagged))
        assertFalse(flagged and InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS != 0)
        assertFalse(flagged and InputType.TYPE_TEXT_FLAG_CAP_SENTENCES != 0)
        assertTrue(flagged and InputType.TYPE_TEXT_FLAG_AUTO_CORRECT != 0)
        assertTrue(flagged and InputType.TYPE_CLASS_TEXT != 0)
        assertTrue(flagged and InputType.TYPE_TEXT_FLAG_MULTI_LINE != 0)

        val fromZero = terminalInputTypeWithSuggestions(0)
        assertTrue(fromZero and InputType.TYPE_CLASS_TEXT != 0)
        assertTrue(fromZero and InputType.TYPE_TEXT_FLAG_AUTO_CORRECT != 0)
        assertTrue(fromZero and InputType.TYPE_TEXT_FLAG_MULTI_LINE != 0)
    }

    @Test
    fun computeTerminalDiffHandlesTypingBackspaceAndAutocorrect() {
        assertEquals("", computeTerminalDiff("issue", "issue"))
        assertEquals("s", computeTerminalDiff("issue", "issues"))
        assertEquals("abc", computeTerminalDiff("", "abc"))
        // Suggestion tap extending composing word.
        assertEquals("es", computeTerminalDiff("issu", "issues"))
        // Backspace during composition sends exact DELs.
        assertEquals("\u007f\u007f", computeTerminalDiff("issues", "issu"))
        assertEquals("\u007f\u007f\u007f", computeTerminalDiff("abc", ""))
        // Autocorrect / typo fix erases diverging suffix then writes replacement.
        assertEquals("\u007f\u007fhe ", computeTerminalDiff("teh", "the "))
        assertEquals("\u007f\u007fit", computeTerminalDiff("tI", "it"))
        // Completely different suggestion word erases old word first.
        assertEquals("\u007f\u007f\u007f\u007f\u007fproblem", computeTerminalDiff("issue", "problem"))
    }

    @Test
    fun computeTerminalDiffHandlesSurrogatePairsAndNewlines() {
        // Deleting a 2-char UTF-16 emoji sends 1 backspace (1 Unicode code point).
        assertEquals("\u007f", computeTerminalDiff("hi 👍", "hi "))
        // Replacing an emoji sharing the same high surrogate does not split the pair.
        assertEquals("\u007f😎", computeTerminalDiff("hi 👍", "hi 😎"))
        // Newlines map to CR for PTY input.
        assertEquals("\r", computeTerminalDiff("ls", "ls\n"))
        assertEquals("echo hi\r", computeTerminalDiff("", "echo hi\r\n"))
    }
}
