package dev.quartz.mobile

import android.app.Activity
import android.content.Intent
import android.net.Uri
import android.provider.OpenableColumns
import android.widget.Toast
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody

/**
 * Handles incoming Android ACTION_SEND / ACTION_SEND_MULTIPLE share intents by
 * uploading the shared files to the active Quartz terminal with `@mention` injection.
 */
object ShareUploadHelper {

    fun handleIncomingShareIntent(
        activity: Activity,
        intent: Intent?,
        machine: MachineProfile?,
        activeTermId: String?,
        httpClient: OkHttpClient,
    ) {
        if (intent == null) return
        val uris = mutableListOf<Uri>()
        when (intent.action) {
            Intent.ACTION_SEND -> {
                @Suppress("DEPRECATION")
                val uri = intent.getParcelableExtra<Uri>(Intent.EXTRA_STREAM)
                if (uri != null) uris.add(uri)
            }
            Intent.ACTION_SEND_MULTIPLE -> {
                @Suppress("DEPRECATION")
                val list = intent.getParcelableArrayListExtra<Uri>(Intent.EXTRA_STREAM)
                if (list != null) uris.addAll(list)
            }
            else -> return
        }
        if (uris.isEmpty()) return

        val targetMachine = machine ?: Prefs.getActiveMachine(activity) ?: return
        val baseUrl = targetMachine.url
        val token = targetMachine.token

        Toast.makeText(activity, "Uploading ${uris.size} file(s) to ${targetMachine.name}…", Toast.LENGTH_SHORT).show()
        Thread {
            try {
                val termId = activeTermId ?: QuartzApiClient.resolveFirstAliveTerminalId(httpClient, baseUrl, token)
                if (termId == null) {
                    activity.runOnUiThread {
                        Toast.makeText(activity, "No active Quartz terminal yet", Toast.LENGTH_SHORT).show()
                    }
                    return@Thread
                }
                val multipart = MultipartBody.Builder().setType(MultipartBody.FORM)
                for (uri in uris) {
                    val name = queryDisplayName(activity, uri) ?: "shared_file.bin"
                    val mime = activity.contentResolver.getType(uri) ?: "application/octet-stream"
                    val bytes = activity.contentResolver.openInputStream(uri)?.use { it.readBytes() } ?: continue
                    multipart.addFormDataPart("files", name, bytes.toRequestBody(mime.toMediaTypeOrNull()))
                }
                val reqBuilder = Request.Builder()
                    .url("$baseUrl/api/terminals/$termId/upload?inject=1")
                    .post(multipart.build())
                if (token.isNotBlank()) reqBuilder.header("Authorization", "Bearer $token")
                httpClient.newCall(reqBuilder.build()).execute().use { resp ->
                    val msg = if (resp.isSuccessful) "Attached to Quartz prompt" else "Upload failed (${resp.code})"
                    activity.runOnUiThread { Toast.makeText(activity, msg, Toast.LENGTH_SHORT).show() }
                }
            } catch (exc: Exception) {
                activity.runOnUiThread {
                    Toast.makeText(activity, "Share upload failed: ${exc.message}", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
    }

    private fun queryDisplayName(activity: Activity, uri: Uri): String? {
        activity.contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { c ->
            if (c.moveToFirst()) return c.getString(0)
        }
        return uri.lastPathSegment
    }
}
