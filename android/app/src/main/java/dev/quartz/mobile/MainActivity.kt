package dev.quartz.mobile

import android.Manifest
import android.annotation.SuppressLint
import android.app.DownloadManager
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.provider.OpenableColumns
import android.webkit.CookieManager
import android.webkit.JavascriptInterface
import android.webkit.URLUtil
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.util.concurrent.TimeUnit

class MainActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private var filePathCallback: ValueCallback<Array<Uri>>? = null
    private val httpClient = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .writeTimeout(60, TimeUnit.SECONDS)
        .readTimeout(60, TimeUnit.SECONDS)
        .build()

    private val settingsLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        if (result.resultCode == RESULT_OK) {
            NotificationService.start(this)
            loadQuartz()
        }
    }

    private val fileChooserLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        val cb = filePathCallback ?: return@registerForActivityResult
        filePathCallback = null
        if (result.resultCode != RESULT_OK || result.data == null) {
            cb.onReceiveValue(null)
            return@registerForActivityResult
        }
        val data = result.data!!
        val clip = data.clipData
        val uris = if (clip != null) {
            Array(clip.itemCount) { i -> clip.getItemAt(i).uri }
        } else {
            data.data?.let { arrayOf(it) }
        }
        cb.onReceiveValue(uris)
    }

    private val notifPermLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        if (granted) NotificationService.start(this)
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        webView = WebView(this).apply {
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.databaseEnabled = true
            settings.allowFileAccess = false
            settings.mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
            webViewClient = WebViewClient()
            webChromeClient = object : WebChromeClient() {
                override fun onShowFileChooser(
                    view: WebView?,
                    callback: ValueCallback<Array<Uri>>?,
                    params: FileChooserParams?
                ): Boolean {
                    filePathCallback?.onReceiveValue(null)
                    filePathCallback = callback
                    val pick = Intent(Intent.ACTION_GET_CONTENT).apply {
                        addCategory(Intent.CATEGORY_OPENABLE)
                        type = "*/*"
                        putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true)
                    }
                    fileChooserLauncher.launch(Intent.createChooser(pick, "Attach files"))
                    return true
                }
            }
            addJavascriptInterface(AndroidBridge(), "AndroidQuartz")
            setDownloadListener { url, userAgent, contentDisposition, mimeType, _ ->
                enqueueDownload(url, userAgent, contentDisposition, mimeType)
            }
        }
        setContentView(webView)

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (webView.canGoBack()) webView.goBack() else finish()
            }
        })

        requestNotificationPermissionIfNeeded()

        if (Prefs.getServerUrl(this).isBlank()) {
            settingsLauncher.launch(Intent(this, SettingsActivity::class.java))
        } else {
            NotificationService.start(this)
            loadQuartz(intent?.getStringExtra("term_id"))
            handleIncomingShareIntent(intent)
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        val termId = intent.getStringExtra("term_id")
        if (!termId.isNullOrBlank()) {
            webView.evaluateJavascript(
                "window.QuartzBridge && window.QuartzBridge.openTerminal(${JSONObject.quote(termId)});",
                null
            )
        }
        handleIncomingShareIntent(intent)
    }

    private fun requestNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) return
        val granted = ContextCompat.checkSelfPermission(
            this,
            Manifest.permission.POST_NOTIFICATIONS
        ) == PackageManager.PERMISSION_GRANTED
        if (!granted) {
            notifPermLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
        }
    }

    private fun loadQuartz(termId: String? = null) {
        val baseUrl = Prefs.getServerUrl(this)
        if (baseUrl.isBlank()) return
        val token = Prefs.getToken(this)
        val cm = CookieManager.getInstance()
        cm.setAcceptCookie(true)
        cm.setAcceptThirdPartyCookies(webView, true)
        if (token.isNotBlank()) {
            cm.setCookie(baseUrl, "quartz_token=$token; Path=/; SameSite=Lax")
            cm.flush()
        }
        val target = if (!termId.isNullOrBlank()) "$baseUrl/?term=$termId" else "$baseUrl/"
        webView.loadUrl(target)
    }

    private fun enqueueDownload(
        url: String,
        userAgent: String,
        contentDisposition: String,
        mimeType: String
    ) {
        val fileName = URLUtil.guessFileName(url, contentDisposition, mimeType)
        val req = DownloadManager.Request(Uri.parse(url)).apply {
            setMimeType(mimeType)
            setTitle(fileName)
            setDescription("Downloaded from Quartz")
            setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
            setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, fileName)
            addRequestHeader("User-Agent", userAgent)
            val cookie = CookieManager.getInstance().getCookie(url)
            if (!cookie.isNullOrBlank()) addRequestHeader("Cookie", cookie)
            val token = Prefs.getToken(this@MainActivity)
            if (token.isNotBlank()) addRequestHeader("Authorization", "Bearer $token")
        }
        val dm = getSystemService(DOWNLOAD_SERVICE) as DownloadManager
        dm.enqueue(req)
        Toast.makeText(this, "Downloading $fileName…", Toast.LENGTH_SHORT).show()
    }

    private fun handleIncomingShareIntent(intent: Intent?) {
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

        val baseUrl = Prefs.getServerUrl(this)
        val token = Prefs.getToken(this)
        if (baseUrl.isBlank()) return

        Toast.makeText(this, "Uploading ${uris.size} file(s) to Quartz…", Toast.LENGTH_SHORT).show()
        Thread {
            try {
                val termId = resolveActiveTerminalId(baseUrl, token)
                if (termId == null) {
                    runOnUiThread {
                        Toast.makeText(this, "No active Quartz terminal yet", Toast.LENGTH_SHORT).show()
                    }
                    return@Thread
                }
                val multipart = MultipartBody.Builder().setType(MultipartBody.FORM)
                for (uri in uris) {
                    val name = queryDisplayName(uri) ?: "shared_file.bin"
                    val mime = contentResolver.getType(uri) ?: "application/octet-stream"
                    val bytes = contentResolver.openInputStream(uri)?.use { it.readBytes() } ?: continue
                    multipart.addFormDataPart("files", name, bytes.toRequestBody(mime.toMediaTypeOrNull()))
                }
                val reqBuilder = Request.Builder()
                    .url("$baseUrl/api/terminals/$termId/upload?inject=1")
                    .post(multipart.build())
                if (token.isNotBlank()) reqBuilder.header("Authorization", "Bearer $token")
                httpClient.newCall(reqBuilder.build()).execute().use { resp ->
                    val msg = if (resp.isSuccessful) "Attached to Quartz prompt" else "Upload failed (${resp.code})"
                    runOnUiThread { Toast.makeText(this, msg, Toast.LENGTH_SHORT).show() }
                }
            } catch (exc: Exception) {
                runOnUiThread {
                    Toast.makeText(this, "Share upload failed: ${exc.message}", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
    }

    private fun resolveActiveTerminalId(baseUrl: String, token: String): String? {
        val reqBuilder = Request.Builder().url("$baseUrl/api/terminals")
        if (token.isNotBlank()) reqBuilder.header("Authorization", "Bearer $token")
        httpClient.newCall(reqBuilder.build()).execute().use { resp ->
            if (!resp.isSuccessful) return null
            val arr = JSONObject(resp.body?.string().orEmpty()).optJSONArray("terminals") ?: return null
            for (i in 0 until arr.length()) {
                val item = arr.optJSONObject(i) ?: continue
                if (item.optBoolean("alive", false)) return item.optString("term_id")
            }
        }
        return null
    }

    private fun queryDisplayName(uri: Uri): String? {
        contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { c ->
            if (c.moveToFirst()) return c.getString(0)
        }
        return uri.lastPathSegment
    }

    private inner class AndroidBridge {
        @JavascriptInterface
        fun openSettings() {
            runOnUiThread {
                settingsLauncher.launch(Intent(this@MainActivity, SettingsActivity::class.java))
            }
        }
    }
}
