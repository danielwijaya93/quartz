package dev.quartz.mobile

import android.app.Activity
import android.content.ContentResolver
import android.content.Intent
import android.net.Uri
import android.provider.OpenableColumns
import android.widget.Toast
import okhttp3.MediaType
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody
import okio.BufferedSink
import okio.source
import java.io.IOException

/**
 * Handles incoming Android ACTION_SEND / ACTION_SEND_MULTIPLE share intents by
 * streaming the shared files to the active Quartz terminal with `@mention` injection.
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
        val appCtx = activity.applicationContext
        val resolver = appCtx.contentResolver

        Toast.makeText(activity, "Uploading ${uris.size} file(s) to ${targetMachine.name}…", Toast.LENGTH_SHORT).show()
        QuartzHttp.ioExecutor.execute {
            try {
                val termId = activeTermId ?: QuartzApiClient.resolveFirstAliveTerminalId(httpClient, baseUrl, token)
                if (termId == null) {
                    showToastSafe(activity, "No active Quartz terminal yet", Toast.LENGTH_SHORT)
                    return@execute
                }
                val multipart = MultipartBody.Builder().setType(MultipartBody.FORM)
                var partCount = 0
                for (uri in uris) {
                    val meta = queryFileMeta(resolver, uri)
                    val name = meta.first ?: "shared_file.bin"
                    val size = meta.second
                    val mime = resolver.getType(uri) ?: "application/octet-stream"
                    multipart.addFormDataPart(
                        "files",
                        name,
                        ContentUriRequestBody(resolver, uri, mime.toMediaTypeOrNull(), size),
                    )
                    partCount++
                }
                if (partCount == 0) return@execute
                val encodedTermId = QuartzApiClient.encodePathSegment(termId)
                val reqBuilder = Request.Builder()
                    .url("$baseUrl/api/terminals/$encodedTermId/upload?inject=1")
                    .post(multipart.build())
                if (token.isNotBlank()) reqBuilder.header("Authorization", "Bearer $token")
                httpClient.newCall(reqBuilder.build()).execute().use { resp ->
                    val msg = if (resp.isSuccessful) "Attached to Quartz prompt" else "Upload failed (${resp.code})"
                    showToastSafe(activity, msg, Toast.LENGTH_SHORT)
                }
            } catch (exc: Exception) {
                showToastSafe(activity, "Share upload failed: ${exc.message}", Toast.LENGTH_LONG)
            }
        }
    }

    private fun showToastSafe(activity: Activity, msg: String, duration: Int) {
        if (activity.isFinishing || activity.isDestroyed) return
        activity.runOnUiThread {
            if (!activity.isFinishing && !activity.isDestroyed) {
                Toast.makeText(activity, msg, duration).show()
            }
        }
    }

    private fun queryFileMeta(resolver: ContentResolver, uri: Uri): Pair<String?, Long> {
        var name: String? = null
        var size: Long = -1L
        resolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE), null, null, null)?.use { c ->
            if (c.moveToFirst()) {
                if (!c.isNull(0)) name = c.getString(0)
                if (!c.isNull(1)) size = c.getLong(1)
            }
        }
        return (name ?: uri.lastPathSegment) to size
    }

    private class ContentUriRequestBody(
        private val resolver: ContentResolver,
        private val uri: Uri,
        private val mediaType: MediaType?,
        private val knownLength: Long,
    ) : RequestBody() {
        override fun contentType(): MediaType? = mediaType
        override fun contentLength(): Long = knownLength
        override fun writeTo(sink: BufferedSink) {
            val stream = resolver.openInputStream(uri) ?: throw IOException("Cannot open $uri")
            stream.source().use { source ->
                sink.writeAll(source)
            }
        }
    }
}
