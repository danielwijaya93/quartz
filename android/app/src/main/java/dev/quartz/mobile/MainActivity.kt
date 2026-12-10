package dev.quartz.mobile

import android.Manifest
import android.annotation.SuppressLint
import android.app.DownloadManager
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.Configuration
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.provider.OpenableColumns
import android.view.View
import android.view.inputmethod.InputMethodManager
import android.webkit.CookieManager
import android.webkit.JavascriptInterface
import android.webkit.URLUtil
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.util.TypedValue
import android.view.Gravity
import kotlin.math.roundToInt
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.ActivityResultLauncher
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.util.concurrent.TimeUnit

class MainActivity : AppCompatActivity() {

    private lateinit var outerContainer: FrameLayout
    private lateinit var rootLayout: LinearLayout
    private lateinit var webView: QuartzWebView
    private lateinit var accessoryBar: TerminalAccessoryBar
    private lateinit var commandCenter: CommandCenterDrawer
    private lateinit var offlineOverlay: LinearLayout
    private lateinit var offlineTitle: TextView
    private lateinit var offlineSub: TextView
    private lateinit var offlineHint: TextView
    private lateinit var offlineRetryBtn: TextView
    private lateinit var offlineSwitchBtn: TextView
    private var mainFrameFailed: Boolean = false

    private var activeMachine: MachineProfile? = null
    private var activeTermId: String? = null
    private var totalSessionsCount: Int = 0
    private var isDarkTheme: Boolean = true
    private var lastSnapshots: List<MachineSnapshot> = emptyList()
    private var overlayMode: String = "none" // "none" | "offline" | "empty"

    private var filePathCallback: ValueCallback<Array<Uri>>? = null
    private val httpClient = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .writeTimeout(60, TimeUnit.SECONDS)
        .readTimeout(60, TimeUnit.SECONDS)
        .build()

    private val settingsLauncher: ActivityResultLauncher<Intent> = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        if (result.resultCode == RESULT_OK) {
            NotificationService.start(this)
            val resultId = result.data?.getStringExtra(SettingsActivity.EXTRA_RESULT_MACHINE_ID)
            val target = Prefs.getMachineById(this, resultId) ?: Prefs.getActiveMachine(this)
            if (target != null) {
                loadMachine(target, termId = null)
            } else {
                // All machines removed; prompt to add one
                settingsLauncher.launch(Intent(this, SettingsActivity::class.java))
            }
            commandCenter.refreshAllMachines()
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
        WindowCompat.setDecorFitsSystemWindows(window, false)

        webView = QuartzWebView(this).apply {
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.databaseEnabled = true
            settings.allowFileAccess = false
            settings.cacheMode = WebSettings.LOAD_NO_CACHE
            settings.mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
            webViewClient = object : WebViewClient() {
                override fun onPageStarted(view: WebView?, url: String?, favicon: android.graphics.Bitmap?) {
                    super.onPageStarted(view, url, favicon)
                    mainFrameFailed = false
                }

                override fun onReceivedError(
                    view: WebView?,
                    request: WebResourceRequest?,
                    error: WebResourceError?,
                ) {
                    super.onReceivedError(view, request, error)
                    if (request?.isForMainFrame == true) {
                        mainFrameFailed = true
                        val desc = error?.description?.toString().orEmpty().ifBlank { "Connection failed" }
                        showOfflineOverlay(desc)
                    }
                }

                override fun onPageFinished(view: WebView?, url: String?) {
                    super.onPageFinished(view, url)
                    if (mainFrameFailed) return
                    if (overlayMode == "offline") hideStatusOverlay()
                    injectNativeCompatibilityShim()
                    pushAppThemeToWeb()
                    syncAndroidHeaderToWeb()
                    commandCenter.refreshAllMachines()
                }
            }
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

        outerContainer = FrameLayout(this)

        rootLayout = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
        }

        webView.onModifiedSequence = { seq -> sendToTerminal(seq) }
        webView.onModifiersCleared = { accessoryBar.setModifiers(false, false) }

        accessoryBar = TerminalAccessoryBar(this).apply {
            visibility = View.GONE
            listener = object : TerminalAccessoryBar.Listener {
                override fun onSendInput(data: String) {
                    sendToTerminal(data)
                }

                override fun onModifiersChanged(ctrl: Boolean, alt: Boolean) {
                    val newlyArmed = (ctrl && !webView.ctrlArmed) || (alt && !webView.altArmed)
                    webView.ctrlArmed = ctrl
                    webView.altArmed = alt
                    if (newlyArmed) webView.flushImeComposition()
                }

                override fun onHideKeyboard() {
                    hideSoftKeyboard()
                }
            }
        }

        rootLayout.addView(
            webView,
            LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                0,
                1f
            )
        )
        rootLayout.addView(
            accessoryBar,
            LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            )
        )

        commandCenter = CommandCenterDrawer(this).apply {
            listener = object : CommandCenterDrawer.Listener {
                override fun onSelectSession(machine: MachineProfile, termId: String) {
                    hideStatusOverlay()
                    switchToSession(machine, termId)
                }

                override fun onSessionClosed(machine: MachineProfile, termId: String) {
                    if (activeMachine?.id == machine.id && activeTermId == termId) {
                        activeTermId = null
                        commandCenter.setActiveSession(activeMachine?.id, null)
                    }
                }

                override fun onOpenNewSession(machine: MachineProfile) {
                    openNewSessionFor(machine)
                }

                override fun onAddMachine() {
                    settingsLauncher.launch(Intent(this@MainActivity, SettingsActivity::class.java))
                }

                override fun onEditMachine(machine: MachineProfile) {
                    val i = Intent(this@MainActivity, SettingsActivity::class.java)
                        .putExtra(SettingsActivity.EXTRA_MACHINE_ID, machine.id)
                    settingsLauncher.launch(i)
                }

                override fun onThemeChoiceChanged(choice: String) {
                    Prefs.setThemeChoice(this@MainActivity, choice)
                    applyAppThemeChoice()
                }

                override fun onNotificationsToggled(enabled: Boolean) {
                    if (enabled) NotificationService.start(this@MainActivity)
                    else NotificationService.stop(this@MainActivity)
                }

                override fun onSnapshotsUpdated(snapshots: List<MachineSnapshot>) {
                    lastSnapshots = snapshots
                    val total = snapshots.sumOf { it.terminals.size }
                    totalSessionsCount = total
                    syncAndroidHeaderToWeb()

                    if (overlayMode == "offline") return

                    if (total == 0) {
                        activeTermId = null
                        commandCenter.setActiveSession(activeMachine?.id, null)
                        showEmptySessionsOverlay()
                        return
                    }

                    // If the active session was just closed/exited, auto-switch to the next live session
                    val activeStillAlive = snapshots.any { snap ->
                        snap.machine.id == activeMachine?.id &&
                            snap.terminals.any { it.termId == activeTermId }
                    }
                    if (!activeStillAlive && activeTermId == null) {
                        val sameMachine = snapshots.firstOrNull { it.machine.id == activeMachine?.id }
                        val nextPair = sameMachine?.terminals?.firstOrNull()?.let { sameMachine.machine to it.termId }
                            ?: snapshots.firstOrNull { it.terminals.isNotEmpty() }
                                ?.let { it.machine to it.terminals.first().termId }
                        if (nextPair != null) {
                            hideStatusOverlay()
                            switchToSession(nextPair.first, nextPair.second)
                        }
                    }
                }
            }
        }

        offlineOverlay = buildOfflineOverlay()

        outerContainer.addView(
            rootLayout,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
            )
        )
        outerContainer.addView(
            offlineOverlay,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
            )
        )
        outerContainer.addView(
            commandCenter,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
            )
        )
        setContentView(outerContainer)

        applyAppThemeChoice()

        ViewCompat.setOnApplyWindowInsetsListener(outerContainer) { _, insets ->
            val sysBars = insets.getInsets(WindowInsetsCompat.Type.systemBars())
            val ime = insets.getInsets(WindowInsetsCompat.Type.ime())
            val imeVisible = insets.isVisible(WindowInsetsCompat.Type.ime()) || ime.bottom > 0
            rootLayout.setPadding(
                sysBars.left,
                sysBars.top,
                sysBars.right,
                maxOf(sysBars.bottom, ime.bottom)
            )
            offlineOverlay.setPadding(sysBars.left + dp(28), sysBars.top, sysBars.right + dp(28), sysBars.bottom)
            commandCenter.setPadding(sysBars.left, sysBars.top, sysBars.right, sysBars.bottom)
            accessoryBar.visibility = if (imeVisible) View.VISIBLE else View.GONE
            WindowInsetsCompat.CONSUMED
        }
        ViewCompat.requestApplyInsets(outerContainer)

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                when {
                    commandCenter.isOpen() -> commandCenter.close()
                    webView.canGoBack() -> webView.goBack()
                    else -> finish()
                }
            }
        })

        requestNotificationPermissionIfNeeded()

        if (handlePairingDeepLink(intent)) {
            return
        }

        val targetMachine = Prefs.getMachineById(this, intent?.getStringExtra("machine_id"))
            ?: Prefs.getActiveMachine(this)
        if (targetMachine == null) {
            settingsLauncher.launch(Intent(this, SettingsActivity::class.java))
        } else {
            NotificationService.start(this)
            loadMachine(targetMachine, intent?.getStringExtra("term_id"))
            handleIncomingShareIntent(intent)
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        if (handlePairingDeepLink(intent)) return

        val machineId = intent.getStringExtra("machine_id")
        val termId = intent.getStringExtra("term_id")
        val targetMachine = Prefs.getMachineById(this, machineId) ?: activeMachine ?: Prefs.getActiveMachine(this)
        if (targetMachine != null && (!machineId.isNullOrBlank() || !termId.isNullOrBlank())) {
            switchToSession(targetMachine, termId)
        }
        handleIncomingShareIntent(intent)
    }

    private fun handlePairingDeepLink(intent: Intent?): Boolean {
        if (intent?.action != Intent.ACTION_VIEW) return false
        val parsed = PairingUri.parse(intent.dataString) ?: return false
        val saved = Prefs.upsertMachine(
            this,
            name = parsed.name,
            url = parsed.url,
            token = parsed.token,
            makeActive = true,
        )
        Toast.makeText(this, "Paired ${saved.name}", Toast.LENGTH_SHORT).show()
        NotificationService.start(this)
        loadMachine(saved, termId = null)
        commandCenter.refreshAllMachines()
        return true
    }

    private fun switchToSession(machine: MachineProfile, termId: String?) {
        val sameMachine = activeMachine?.id == machine.id && activeMachine?.url == machine.url
        if (sameMachine && !termId.isNullOrBlank()) {
            activeTermId = termId
            commandCenter.setActiveSession(machine.id, termId)
            webView.evaluateJavascript(
                "window.QuartzBridge && window.QuartzBridge.openTerminal(${JSONObject.quote(termId)});",
                null
            )
            syncAndroidHeaderToWeb()
            return
        }
        loadMachine(machine, termId)
    }

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        if (Prefs.getThemeChoice(this) == "system") {
            applyAppThemeChoice()
        }
    }

    private fun openNewSessionFor(machine: MachineProfile) {
        NewSessionDialog(
            ctx = this,
            machine = machine,
            httpClient = httpClient,
            dark = isDarkTheme,
        ) { targetMachine, newTermId ->
            commandCenter.close()
            hideStatusOverlay()
            switchToSession(targetMachine, newTermId)
        }.show()
    }

    private fun loadMachine(machine: MachineProfile, termId: String? = null) {
        hideStatusOverlay()
        activeMachine = machine
        activeTermId = termId
        Prefs.setActiveMachine(this, machine.id)
        commandCenter.setActiveSession(machine.id, termId)

        val cm = CookieManager.getInstance()
        cm.setAcceptCookie(true)
        cm.setAcceptThirdPartyCookies(webView, true)
        if (machine.token.isNotBlank()) {
            cm.setCookie(machine.url, "quartz_token=${machine.token}; Path=/; SameSite=Lax")
            cm.flush()
        }
        val target = if (!termId.isNullOrBlank()) "${machine.url}/?term=$termId" else "${machine.url}/"
        webView.loadUrl(target)
    }

    /**
     * Ensures the native Command Center drawer, top-bar machine header, and
     * keyboard helper bar work even when connected to a machine running an
     * older `quartz-agent` server version (e.g. 0.65.0 on Termux).
     */
    private fun injectNativeCompatibilityShim() {
        val shim = """
            (function() {
              if (window.__quartzNativeHooked) return;
              window.__quartzNativeHooked = true;
              function interceptMenu(el) {
                if (!el) return;
                el.addEventListener('click', function(ev) {
                  if (window.AndroidQuartz && typeof window.AndroidQuartz.openCommandCenter === 'function') {
                    ev.preventDefault();
                    ev.stopImmediatePropagation();
                    window.AndroidQuartz.openCommandCenter();
                  }
                }, true);
              }
              interceptMenu(document.getElementById('drawer-open'));
              interceptMenu(document.getElementById('btn-cwd-trigger'));
              interceptMenu(document.getElementById('btn-session-badge'));
              if (window.QuartzBridge && typeof window.QuartzBridge.sendInput !== 'function') {
                window.QuartzBridge.sendInput = function(data) {
                  var tid = window.QuartzBridge.getCurrentTerminalId && window.QuartzBridge.getCurrentTerminalId();
                  if (!tid || !data) return;
                  fetch('/api/terminals/' + encodeURIComponent(tid) + '/input', {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ data: data })
                  }).catch(function(){});
                };
              }
              if (window.QuartzBridge && typeof window.QuartzBridge.setAndroidHeader !== 'function') {
                window.QuartzBridge.setAndroidHeader = function(machineName) {
                  var b = document.getElementById('term-brand') || document.querySelector('.Brand');
                  if (b && machineName) b.textContent = machineName;
                };
              }
            })();
        """.trimIndent()
        webView.evaluateJavascript(shim, null)
    }

    private fun syncAndroidHeaderToWeb() {
        val name = activeMachine?.name ?: return
        webView.evaluateJavascript(
            "window.QuartzBridge && typeof window.QuartzBridge.setAndroidHeader === 'function' && window.QuartzBridge.setAndroidHeader(${JSONObject.quote(name)}, $totalSessionsCount);",
            null
        )
    }

    private fun hideSoftKeyboard() {
        val imm = getSystemService(INPUT_METHOD_SERVICE) as InputMethodManager
        imm.hideSoftInputFromWindow(webView.windowToken, 0)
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
            val token = activeMachine?.token ?: Prefs.getToken(this@MainActivity)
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

        val machine = activeMachine ?: Prefs.getActiveMachine(this) ?: return
        val baseUrl = machine.url
        val token = machine.token

        Toast.makeText(this, "Uploading ${uris.size} file(s) to ${machine.name}…", Toast.LENGTH_SHORT).show()
        Thread {
            try {
                val termId = activeTermId ?: resolveActiveTerminalId(baseUrl, token)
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

    private fun sendToTerminal(data: String) {
        val quoted = JSONObject.quote(data)
        webView.evaluateJavascript(
            "window.QuartzBridge && typeof window.QuartzBridge.sendInput === 'function' && window.QuartzBridge.sendInput($quoted);",
            null
        )
    }

    private fun buildOfflineOverlay(): LinearLayout {
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            visibility = View.GONE
            isClickable = true
        }
        offlineTitle = TextView(this).apply {
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 18f)
            gravity = Gravity.CENTER
        }
        offlineSub = TextView(this).apply {
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
            gravity = Gravity.CENTER
            setPadding(0, dp(8), 0, dp(10))
        }
        offlineHint = TextView(this).apply {
            text = "Start `quartz serve --tailscale` (or `quartz serve` in Termux), or switch to another machine."
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            gravity = Gravity.CENTER
            setPadding(0, 0, 0, dp(24))
        }
        val btnRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER
        }
        offlineRetryBtn = TextView(this).apply {
            text = "Retry"
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
            setPadding(dp(22), dp(11), dp(22), dp(11))
            setOnClickListener {
                if (overlayMode == "empty") {
                    val onlineMachine = lastSnapshots.firstOrNull { it.online && it.machine.id == activeMachine?.id }?.machine
                        ?: lastSnapshots.firstOrNull { it.online }?.machine
                        ?: activeMachine
                        ?: Prefs.getActiveMachine(this@MainActivity)
                    if (onlineMachine != null) openNewSessionFor(onlineMachine)
                    else commandCenter.open()
                } else {
                    val m = activeMachine ?: Prefs.getActiveMachine(this@MainActivity)
                    if (m != null) loadMachine(m, activeTermId)
                }
            }
        }
        offlineSwitchBtn = TextView(this).apply {
            text = "Switch Machine"
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
            setPadding(dp(18), dp(11), dp(18), dp(11))
            setOnClickListener { commandCenter.open() }
        }
        btnRow.addView(offlineRetryBtn)
        btnRow.addView(
            offlineSwitchBtn,
            LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { marginStart = dp(10) },
        )

        box.addView(offlineTitle)
        box.addView(offlineSub)
        box.addView(offlineHint)
        box.addView(btnRow)
        return box
    }

    private fun showOfflineOverlay(reason: String) {
        overlayMode = "offline"
        val m = activeMachine
        offlineTitle.text = if (m != null) "${m.name} is offline" else "Server offline"
        offlineSub.text = if (m != null) "${m.url}\n$reason" else reason
        offlineHint.text = "Start `quartz serve --tailscale` (or `quartz serve` in Termux), or switch to another machine."
        offlineRetryBtn.text = "Retry"
        offlineSwitchBtn.text = "Switch Machine"
        offlineOverlay.visibility = View.VISIBLE
        hideSoftKeyboard()
    }

    private fun showEmptySessionsOverlay() {
        overlayMode = "empty"
        val onlineCount = lastSnapshots.count { it.online }
        offlineTitle.text = "No active sessions"
        offlineSub.text = when {
            onlineCount > 1 -> "$onlineCount machines online"
            onlineCount == 1 -> "${lastSnapshots.first { it.online }.machine.name} is online"
            else -> "No machines online"
        }
        offlineHint.text = "Start a new Quartz session on any connected machine."
        offlineRetryBtn.text = "+ New Session"
        offlineSwitchBtn.text = "Machines"
        offlineOverlay.visibility = View.VISIBLE
        hideSoftKeyboard()
    }

    private fun hideStatusOverlay() {
        overlayMode = "none"
        if (::offlineOverlay.isInitialized) {
            offlineOverlay.visibility = View.GONE
        }
    }

    private fun applyAppThemeChoice() {
        val choice = Prefs.getThemeChoice(this)
        val systemDark = (resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK) ==
            Configuration.UI_MODE_NIGHT_YES
        val resolvedDark = when (choice) {
            "dark" -> true
            "light" -> false
            else -> systemDark
        }
        applyNativeTheme(resolvedDark)
        pushAppThemeToWeb()
    }

    private fun pushAppThemeToWeb() {
        val choice = Prefs.getThemeChoice(this)
        webView.evaluateJavascript(
            "window.QuartzBridge && typeof window.QuartzBridge.setTheme === 'function' && window.QuartzBridge.setTheme(${JSONObject.quote(choice)});",
            null
        )
    }

    private fun dp(value: Int): Int =
        TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value.toFloat(), resources.displayMetrics)
            .roundToInt()

    private fun dpF(value: Float): Float =
        TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value, resources.displayMetrics)

    private fun applyNativeTheme(dark: Boolean) {
        isDarkTheme = dark
        val bgColor = if (dark) Color.parseColor("#0B0D12") else Color.parseColor("#FAFAFA")
        val textPrimary = if (dark) Color.parseColor("#E6EBF4") else Color.parseColor("#111827")
        val textMuted = if (dark) Color.parseColor("#7D879B") else Color.parseColor("#6B7280")
        val surface = if (dark) Color.parseColor("#131823") else Color.parseColor("#F1F3F6")
        val border = if (dark) Color.parseColor("#263042") else Color.parseColor("#D5DAE3")
        val accent = if (dark) Color.parseColor("#22D3EE") else Color.parseColor("#0891B2")
        val accentFg = if (dark) Color.parseColor("#071318") else Color.parseColor("#FFFFFF")

        outerContainer.setBackgroundColor(bgColor)
        rootLayout.setBackgroundColor(bgColor)
        offlineOverlay.setBackgroundColor(bgColor)
        offlineTitle.setTextColor(textPrimary)
        offlineSub.setTextColor(textMuted)
        offlineHint.setTextColor(textMuted)
        offlineRetryBtn.setTextColor(accentFg)
        offlineRetryBtn.background = GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = dpF(12f)
            setColor(accent)
        }
        offlineSwitchBtn.setTextColor(textPrimary)
        offlineSwitchBtn.background = GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = dpF(12f)
            setColor(surface)
            setStroke(dp(1), border)
        }
        accessoryBar.applyTheme(dark)
        commandCenter.applyTheme(dark)
        val controller = WindowInsetsControllerCompat(window, window.decorView)
        controller.isAppearanceLightStatusBars = !dark
        controller.isAppearanceLightNavigationBars = !dark
    }

    private inner class AndroidBridge {
        @JavascriptInterface
        fun openSettings() {
            runOnUiThread {
                settingsLauncher.launch(Intent(this@MainActivity, SettingsActivity::class.java))
            }
        }

        @JavascriptInterface
        fun openCommandCenter() {
            runOnUiThread {
                hideSoftKeyboard()
                commandCenter.open()
            }
        }

        @JavascriptInterface
        fun onActiveTerminalChanged(termId: String) {
            runOnUiThread {
                activeTermId = termId
                hideStatusOverlay()
                commandCenter.setActiveSession(activeMachine?.id, termId)
            }
        }

        @JavascriptInterface
        fun onTerminalExited(termId: String) {
            runOnUiThread {
                if (activeTermId == termId) {
                    activeTermId = null
                    commandCenter.setActiveSession(activeMachine?.id, null)
                }
                commandCenter.refreshAllMachines()
            }
        }

        @JavascriptInterface
        fun onModifiersChanged(ctrl: Boolean, alt: Boolean) {
            runOnUiThread {
                accessoryBar.setModifiers(ctrl, alt)
            }
        }

        @JavascriptInterface
        fun onThemeChanged(theme: String) {
            // Theme is owned by the Android app (Prefs.getThemeChoice); ignore per-origin web localStorage overrides.
        }
    }
}
