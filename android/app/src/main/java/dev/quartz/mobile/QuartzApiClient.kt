package dev.quartz.mobile

import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject

/**
 * Shared HTTP & JSON client helpers for talking to `quartz serve` instances.
 */
object QuartzApiClient {

    fun parseTerminalsJson(
        json: JSONObject,
        machineId: String,
        excludedKeys: Set<String> = emptySet(),
    ): List<RemoteTerminal> {
        val arr = json.optJSONArray("terminals") ?: return emptyList()
        val list = mutableListOf<RemoteTerminal>()
        for (i in 0 until arr.length()) {
            val item = arr.optJSONObject(i) ?: continue
            if (!item.optBoolean("alive", false)) continue
            val id = item.optString("term_id")
            val cwd = item.optString("cwd")
            if (id.isBlank() || excludedKeys.contains(QuartzFormat.sessionKey(machineId, id))) continue
            val rawTitle = if (item.isNull("title")) "" else item.optString("title", "")
            val rawSessionId = if (item.isNull("session_id")) "" else item.optString("session_id", "")
            val rawStatus = if (item.isNull("status")) "idle" else item.optString("status", "idle")
            val rawStatusMsg = if (item.isNull("status_message")) "" else item.optString("status_message", "")
            val statusUpdatedAt = item.optDouble("status_updated_at", 0.0)
            val inInbox = item.optBoolean("in_inbox", false)
            list.add(
                RemoteTerminal(
                    termId = id,
                    cwd = cwd,
                    alive = true,
                    title = rawTitle.trim().takeIf { it.isNotEmpty() },
                    sessionId = rawSessionId.trim().takeIf { it.isNotEmpty() },
                    status = rawStatus.trim().ifEmpty { "idle" },
                    statusMessage = rawStatusMsg.trim().takeIf { it.isNotEmpty() },
                    statusUpdatedAt = if (statusUpdatedAt.isNaN()) 0.0 else statusUpdatedAt,
                    inInbox = inInbox,
                ),
            )
        }
        return list
    }

    fun fetchMachineSnapshot(
        client: OkHttpClient,
        machine: MachineProfile,
        excludedKeys: Set<String> = emptySet(),
    ): MachineSnapshot {
        fun getJson(path: String): Pair<Int, JSONObject?> {
            val req = Request.Builder()
                .url("${machine.url}$path")
                .header("Connection", "close")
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
        val infoJson = runCatching { getJson("/api/info").second }.getOrNull()
        val homeDir = infoJson?.optString("home").orEmpty()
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
            .url("${machine.url}/api/terminals/$termId")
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
            .url("${machine.url}/api/terminals/$termId/dismiss")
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
