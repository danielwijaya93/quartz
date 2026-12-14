package dev.quartz.mobile

import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.net.URLEncoder
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

data class RemoteTerminal(
    val termId: String,
    val cwd: String,
    val alive: Boolean,
    val title: String? = null,
    val sessionId: String? = null,
    val status: String = "idle",
    val statusMessage: String? = null,
    val statusUpdatedAt: Double = 0.0,
    val inInbox: Boolean = false,
) {
    companion object {
        fun fromJson(item: JSONObject, requireAlive: Boolean = true): RemoteTerminal? {
            if (requireAlive && !item.optBoolean("alive", false)) return null
            val id = item.optString("term_id")
            if (id.isBlank()) return null
            val cwd = item.optString("cwd")
            val rawTitle = if (item.isNull("title")) "" else item.optString("title", "")
            val rawSessionId = if (item.isNull("session_id")) "" else item.optString("session_id", "")
            val rawStatus = if (item.isNull("status")) "idle" else item.optString("status", "idle")
            val rawStatusMsg = if (item.isNull("status_message")) "" else item.optString("status_message", "")
            val statusUpdatedAt = item.optDouble("status_updated_at", 0.0)
            val inInbox = item.optBoolean("in_inbox", false)
            return RemoteTerminal(
                termId = id,
                cwd = cwd,
                alive = true,
                title = rawTitle.trim().takeIf { it.isNotEmpty() },
                sessionId = rawSessionId.trim().takeIf { it.isNotEmpty() },
                status = rawStatus.trim().ifEmpty { "idle" },
                statusMessage = rawStatusMsg.trim().takeIf { it.isNotEmpty() },
                statusUpdatedAt = if (statusUpdatedAt.isNaN()) 0.0 else statusUpdatedAt,
                inInbox = inInbox,
            )
        }
    }
}

data class MachineSnapshot(
    val machine: MachineProfile,
    val online: Boolean,
    val homeDir: String,
    val terminals: List<RemoteTerminal>,
    val errorDetail: String? = null,
    val status: MachineStatus = if (online) MachineStatus.ONLINE else MachineStatus.OFFLINE,
)

/**
 * Shared OkHttp clients (all sharing a single ConnectionPool & Dispatcher) and
 * bounded background I/O executor.
 */
object QuartzHttp {
    private val ioThreadCounter = AtomicInteger(1)

    val ioExecutor: ExecutorService = Executors.newFixedThreadPool(4) { r ->
        Thread(r, "quartz-io-${ioThreadCounter.getAndIncrement()}").apply { isDaemon = true }
    }

    private val baseClient: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(30, TimeUnit.SECONDS)
        .writeTimeout(30, TimeUnit.SECONDS)
        .build()

    /** Standard API calls (uploads, spawning sessions, browsing folders). */
    val apiClient: OkHttpClient = baseClient.newBuilder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .writeTimeout(60, TimeUnit.SECONDS)
        .readTimeout(60, TimeUnit.SECONDS)
        .build()

    /** Fast polling & optimistic close/dismiss calls. */
    val pollClient: OkHttpClient = baseClient.newBuilder()
        .connectTimeout(1500, TimeUnit.MILLISECONDS)
        .readTimeout(2, TimeUnit.SECONDS)
        .callTimeout(3, TimeUnit.SECONDS)
        .retryOnConnectionFailure(false)
        .build()

    /** Short reachability probe against `/api/info`. */
    val probeClient: OkHttpClient = baseClient.newBuilder()
        .connectTimeout(1500, TimeUnit.MILLISECONDS)
        .readTimeout(2, TimeUnit.SECONDS)
        .retryOnConnectionFailure(false)
        .build()

    /** Long-lived SSE stream client (`: ping` arrives every 20s). */
    val sseClient: OkHttpClient = baseClient.newBuilder()
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(35, TimeUnit.SECONDS)
        .retryOnConnectionFailure(true)
        .build()

    /** Settings connection test client. */
    val testClient: OkHttpClient = baseClient.newBuilder()
        .connectTimeout(5, TimeUnit.SECONDS)
        .readTimeout(5, TimeUnit.SECONDS)
        .build()
}

/**
 * Shared HTTP & JSON client helpers for talking to `quartz serve` instances.
 */
object QuartzApiClient {

    fun encodePathSegment(segment: String): String =
        URLEncoder.encode(segment, Charsets.UTF_8.name()).replace("+", "%20")

    fun parseTerminalsJson(
        json: JSONObject,
        machineId: String,
        excludedKeys: Set<String> = emptySet(),
    ): List<RemoteTerminal> {
        val arr = json.optJSONArray("terminals") ?: return emptyList()
        val list = mutableListOf<RemoteTerminal>()
        for (i in 0 until arr.length()) {
            val item = arr.optJSONObject(i) ?: continue
            val term = RemoteTerminal.fromJson(item, requireAlive = true) ?: continue
            if (excludedKeys.contains(QuartzFormat.sessionKey(machineId, term.termId))) continue
            list.add(term)
        }
        return list
    }

    fun fetchMachineSnapshot(
        client: OkHttpClient,
        machine: MachineProfile,
        excludedKeys: Set<String> = emptySet(),
        knownHomeDir: String = "",
    ): MachineSnapshot {
        fun getJson(path: String): Pair<Int, JSONObject?> {
            val req = Request.Builder()
                .url("${machine.url}$path")
                .apply {
                    if (machine.token.isNotBlank()) header("Authorization", "Bearer ${machine.token}")
                }
                .build()
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return resp.code to null
                return resp.code to JSONObject(resp.body?.string().orEmpty())
            }
        }

        val (statusCode, termsJson) = getJson("/api/terminals")
        if (termsJson == null) {
            return MachineSnapshot(
                machine = machine,
                online = false,
                status = MachineStatus.OFFLINE,
                homeDir = "",
                terminals = emptyList(),
                errorDetail = "HTTP $statusCode",
            )
        }
        val homeDir = knownHomeDir.ifBlank {
            runCatching { getJson("/api/info").second?.optString("home").orEmpty() }.getOrDefault("")
        }
        val terminals = parseTerminalsJson(termsJson, machine.id, excludedKeys)
        return MachineSnapshot(
            machine = machine,
            online = true,
            status = MachineStatus.ONLINE,
            homeDir = homeDir,
            terminals = terminals,
        )
    }

    fun deleteTerminal(
        client: OkHttpClient,
        machine: MachineProfile,
        termId: String,
    ): Boolean {
        val req = Request.Builder()
            .url("${machine.url}/api/terminals/${encodePathSegment(termId)}")
            .delete()
            .apply {
                if (machine.token.isNotBlank()) header("Authorization", "Bearer ${machine.token}")
            }
            .build()
        return try {
            client.newCall(req).execute().use { resp ->
                resp.isSuccessful || resp.code == 404
            }
        } catch (_: Exception) {
            false
        }
    }

    fun dismissFromInbox(
        client: OkHttpClient,
        machine: MachineProfile,
        termId: String,
    ): Boolean {
        val req = Request.Builder()
            .url("${machine.url}/api/terminals/${encodePathSegment(termId)}/dismiss")
            .post("".toRequestBody(null))
            .apply {
                if (machine.token.isNotBlank()) header("Authorization", "Bearer ${machine.token}")
            }
            .build()
        return try {
            client.newCall(req).execute().use { resp ->
                resp.isSuccessful || resp.code == 404
            }
        } catch (_: Exception) {
            false
        }
    }

    fun resolveFirstAliveTerminalId(
        client: OkHttpClient,
        baseUrl: String,
        token: String,
    ): String? {
        val reqBuilder = Request.Builder().url("$baseUrl/api/terminals")
        if (token.isNotBlank()) reqBuilder.header("Authorization", "Bearer $token")
        client.newCall(reqBuilder.build()).execute().use { resp ->
            if (!resp.isSuccessful) return null
            val terminals = parseTerminalsJson(JSONObject(resp.body?.string().orEmpty()), machineId = "")
            return terminals.firstOrNull()?.termId
        }
    }
}
