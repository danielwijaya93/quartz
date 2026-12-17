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
import okhttp3.RequestBody.Companion.asRequestBody
import okio.Buffer
import okio.BufferedSink
import okio.ForwardingSink
import okio.buffer
import okio.source
import java.io.File
import java.io.IOException

/**
 * Streams shared or in-app captured files (images, audio, video, PDFs, docs) to the
 * active Quartz terminal's `/upload?inject=1` endpoint with optional determinate progress.
 */
object ShareUploadHelper {

    fun handleIncomingShareIntent(
        activity: Activity,
        intent: Intent?,
        machine: MachineProfile?,
        activeTermId: String?,
        httpClient: OkHttpClient,
        onProgress: ((Int?) -> Unit)? = null,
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
        uploadUris(activity, uris, machine, activeTermId, httpClient, onProgress)
    }

    fun uploadUris(
        activity: Activity,
        uris: List<Uri>,
        machine: MachineProfile?,
        activeTermId: String?,
        httpClient: OkHttpClient,
        onProgress: ((Int?) -> Unit)? = null,
    ) {
        if (uris.isEmpty()) return
        val targetMachine = machine ?: Prefs.getActiveMachine(activity) ?: return
        val baseUrl = targetMachine.url
        val token = targetMachine.token
        val appCtx = activity.applicationContext
        val resolver = appCtx.contentResolver

        Toast.makeText(activity, "Uploading ${uris.size} file(s) to ${targetMachine.name}…", Toast.LENGTH_SHORT).show()
        reportProgress(activity, onProgress, 0)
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
                executeUpload(activity, httpClient, baseUrl, token, termId, multipart.build(), onProgress)
            } catch (exc: Exception) {
                showToastSafe(activity, "Upload failed: ${exc.message}", Toast.LENGTH_LONG)
            } finally {
                reportProgress(activity, onProgress, null)
            }
        }
    }

    fun uploadFile(
        activity: Activity,
        file: File,
        mimeType: String,
        machine: MachineProfile?,
        activeTermId: String?,
        httpClient: OkHttpClient,
        onProgress: ((Int?) -> Unit)? = null,
        deleteAfter: Boolean = false,
    ) {
        if (!file.isFile) return
        val targetMachine = machine ?: Prefs.getActiveMachine(activity) ?: return
        val baseUrl = targetMachine.url
        val token = targetMachine.token

        Toast.makeText(activity, "Uploading ${file.name}…", Toast.LENGTH_SHORT).show()
        reportProgress(activity, onProgress, 0)
        QuartzHttp.ioExecutor.execute {
            try {
                val termId = activeTermId ?: QuartzApiClient.resolveFirstAliveTerminalId(httpClient, baseUrl, token)
                if (termId == null) {
                    showToastSafe(activity, "No active Quartz terminal yet", Toast.LENGTH_SHORT)
                    return@execute
                }
                val body = MultipartBody.Builder()
                    .setType(MultipartBody.FORM)
                    .addFormDataPart("files", file.name, file.asRequestBody(mimeType.toMediaTypeOrNull()))
                    .build()
                executeUpload(activity, httpClient, baseUrl, token, termId, body, onProgress)
            } catch (exc: Exception) {
                showToastSafe(activity, "Upload failed: ${exc.message}", Toast.LENGTH_LONG)
            } finally {
                if (deleteAfter) runCatching { file.delete() }
                reportProgress(activity, onProgress, null)
            }
        }
    }

    private fun executeUpload(
        activity: Activity,
        httpClient: OkHttpClient,
        baseUrl: String,
        token: String,
        termId: String,
        body: RequestBody,
        onProgress: ((Int?) -> Unit)?,
    ) {
        val trackedBody = if (onProgress != null) {
            ProgressRequestBody(body) { pct -> reportProgress(activity, onProgress, pct) }
        } else {
            body
        }
        val encodedTermId = QuartzApiClient.encodePathSegment(termId)
        val reqBuilder = Request.Builder()
            .url("$baseUrl/api/terminals/$encodedTermId/upload?inject=1")
            .post(trackedBody)
        if (token.isNotBlank()) reqBuilder.header("Authorization", "Bearer $token")
        httpClient.newCall(reqBuilder.build()).execute().use { resp ->
            val msg = if (resp.isSuccessful) "Attached to Quartz prompt" else "Upload failed (${resp.code})"
            showToastSafe(activity, msg, Toast.LENGTH_SHORT)
        }
    }

    private fun reportProgress(activity: Activity, onProgress: ((Int?) -> Unit)?, pct: Int?) {
        if (onProgress == null || activity.isFinishing || activity.isDestroyed) return
        activity.runOnUiThread {
            if (!activity.isFinishing && !activity.isDestroyed) onProgress(pct)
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
        override fun contentLength(): Long = if (knownLength >= 0L) knownLength else -1L
        override fun writeTo(sink: BufferedSink) {
            val stream = resolver.openInputStream(uri) ?: throw IOException("Cannot open $uri")
            stream.source().use { source ->
                sink.writeAll(source)
            }
        }
    }

    private class ProgressRequestBody(
        private val delegate: RequestBody,
        private val onProgress: (Int) -> Unit,
    ) : RequestBody() {
        override fun contentType(): MediaType? = delegate.contentType()
        override fun contentLength(): Long = delegate.contentLength()
        override fun writeTo(sink: BufferedSink) {
            val total = contentLength()
            var written = 0L
            var lastPct = -1
            val counting = object : ForwardingSink(sink) {
                override fun write(source: Buffer, byteCount: Long) {
                    super.write(source, byteCount)
                    written += byteCount
                    if (total > 0L) {
                        val pct = ((written * 100L) / total).toInt().coerceIn(0, 100)
                        if (pct != lastPct) {
                            lastPct = pct
                            onProgress(pct)
                        }
                    }
                }
            }
            val buffered = counting.buffer()
            delegate.writeTo(buffered)
            buffered.flush()
        }
    }
}
