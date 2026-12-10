package dev.quartz.mobile

import android.Manifest
import android.annotation.SuppressLint
import android.app.DownloadManager
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.ColorStateList
import android.content.res.Configuration
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.provider.OpenableColumns
import android.text.TextUtils
import android.util.TypedValue
import android.view.Gravity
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
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.PopupMenu
import android.widget.TextView
import android.widget.Toast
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
import kotlin.math.roundToInt

class MainActivity : AppCompatActivity() {

    private lateinit var outerContainer: FrameLayout
    private lateinit var rootLayout: LinearLayout
    private lateinit var termHeader: LinearLayout
    private lateinit var termHeaderDivider: View
    private lateinit var inboxBtn: ImageView
    private lateinit var termTitle: TextView
    private lateinit var termSub: TextView
    private lateinit var attachBtn: ImageView
    private lateinit var filesBtn: ImageView
    private lateinit var moreBtn: ImageView
    private lateinit var webView: QuartzWebView
    private lateinit var accessoryBar: TerminalAccessoryBar
    private lateinit var homeHub: HomeHubView
    private lateinit var offlineOverlay: LinearLayout
    private lateinit var offlineInboxBtn: ImageView
    private lateinit var offlineSettingsBtn: ImageView
    private lateinit var offlineCard: LinearLayout
    private lateinit var offlineStatusDot: View
    private lateinit var offlineStatusBadge: TextView
    private lateinit var offlineTitle: TextView
    private lateinit var offlineSub: TextView
    private lateinit var offlineCmdBox: LinearLayout
    private lateinit var offlineCmdLabel: TextView
    private lateinit var offlineCmdText: TextView
    private lateinit var offlineRetryBtn: TextView
    private lateinit var offlineSwitchBtn: TextView
    private var mainFrameFailed: Boolean = false

    private var activeMachine: MachineProfile? = null
    private var activeTermId: String? = null
    private var isDarkTheme: Boolean = true
    private var lastSnapshots: List<MachineSnapshot> = emptyList()
    private var overlayMode: String = "none" // "none" | "offline"

    private var filePathCallback: ValueCallback<Array<Uri>>? = null
    private val httpClient = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .writeTimeout(60, TimeUnit.SECONDS)
        .readTimeout(60, TimeUnit.SECONDS)
        .build()

    private val settingsLauncher: ActivityResultLauncher<Intent> = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        applyAppThemeChoice()
        pushFontSizeToWeb()
        if (result.resultCode == RESULT_OK) {
            NotificationService.start(this)
            val resultId = result.data?.getStringExtra(SettingsActivity.EXTRA_RESULT_MACHINE_ID)
            val target = Prefs.getMachineById(this, resultId) ?: Prefs.getActiveMachine(this)
            if (target != null && (resultId != null || activeMachine == null)) {
                loadMachine(target, termId = null)
            } else if (target == null) {
                settingsLauncher.launch(Intent(this, SettingsActivity::class.java))
            }
            homeHub.refreshAllMachines()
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
            settings.cacheMode = WebSettings.LOAD_DEFAULT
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
                        webView.visibility = View.INVISIBLE
                        val desc = error?.description?.toString().orEmpty().ifBlank { "Connection failed" }
                        showOfflineOverlay(desc)
                    }
                }

                override fun onPageFinished(view: WebView?, url: String?) {
                    super.onPageFinished(view, url)
                    if (mainFrameFailed) return
                    if (url.isNullOrBlank() || url == "about:blank" || url.startsWith("chrome-error://")) return
                    webView.visibility = View.VISIBLE
                    if (overlayMode == "offline") hideStatusOverlay()
                    injectNativeCompatibilityShim()
                    pushAppThemeToWeb()
                    pushFontSizeToWeb()
                    updateTerminalHeader()
                    homeHub.refreshAllMachines()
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

        // Compact Native Terminal Top Bar: [Inbox]  [title / machine·host]  [Attach] [Files] [More]
        termHeader = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(8), dp(6), dp(6), dp(6))
        }
        inboxBtn = ImageView(this).apply {
            setImageResource(R.drawable.ic_inbox)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
            setPadding(dp(8), dp(8), dp(8), dp(8))
            contentDescription = "Inbox"
            setOnClickListener {
                hideSoftKeyboard()
                homeHub.open("inbox")
            }
        }
        val titleCol = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            setPadding(dp(4), 0, dp(4), 0)
            setOnClickListener {
                hideSoftKeyboard()
                homeHub.open("inbox")
            }
        }
        termTitle = TextView(this).apply {
            text = "quartz"
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
            gravity = Gravity.CENTER
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        }
        termSub = TextView(this).apply {
            text = ""
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 10.5f)
            gravity = Gravity.CENTER
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        }
        titleCol.addView(termTitle)
        titleCol.addView(termSub)

        attachBtn = ImageView(this).apply {
            setImageResource(R.drawable.ic_rail_attach)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
            setPadding(dp(8), dp(8), dp(8), dp(8))
            contentDescription = "Attach file"
            setOnClickListener {
                webView.evaluateJavascript(
                    "(function(){var b=document.getElementById('btn-term-attach');if(b)b.click();})();",
                    null
                )
            }
        }
        filesBtn = ImageView(this).apply {
            setImageResource(R.drawable.ic_rail_files)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
            setPadding(dp(8), dp(8), dp(8), dp(8))
            contentDescription = "Workspace files"
            setOnClickListener {
                webView.evaluateJavascript(
                    "(function(){var b=document.getElementById('btn-term-files');if(b)b.click();})();",
                    null
                )
            }
        }
        moreBtn = ImageView(this).apply {
            setImageResource(R.drawable.ic_more_vert)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
            setPadding(dp(8), dp(8), dp(8), dp(8))
            contentDescription = "More options"
            setOnClickListener { showTerminalOverflowMenu(it) }
        }

        termHeader.addView(inboxBtn, LinearLayout.LayoutParams(dp(36), dp(36)))
        termHeader.addView(titleCol, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        termHeader.addView(attachBtn, LinearLayout.LayoutParams(dp(34), dp(34)))
        termHeader.addView(filesBtn, LinearLayout.LayoutParams(dp(34), dp(34)))
        termHeader.addView(moreBtn, LinearLayout.LayoutParams(dp(34), dp(34)))

        termHeaderDivider = View(this)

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

        rootLayout.addView(termHeader, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT))
        rootLayout.addView(termHeaderDivider, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, dp(1)))
        rootLayout.addView(webView, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f))
        rootLayout.addView(accessoryBar, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT))

        // Full-Screen Native Inbox + Spaces Home Hub
        homeHub = HomeHubView(this).apply {
            listener = object : HomeHubView.Listener {
                override fun onSelectSession(machine: MachineProfile, termId: String) {
                    switchToSession(machine, termId)
                }

                override fun onSessionClosed(machine: MachineProfile, termId: String) {
                    if (activeMachine?.id == machine.id && activeTermId == termId) {
                        activeTermId = null
                        homeHub.setActiveSession(activeMachine?.id, null)
                    }
                }

                override fun onOpenNewSession(machine: MachineProfile) {
                    openNewSessionFor(machine)
                }

                override fun onOpenSettings() {
                    openCentralSettings()
                }

                override fun onEditMachine(machine: MachineProfile) {
                    val i = Intent(this@MainActivity, SettingsActivity::class.java)
                        .putExtra(SettingsActivity.EXTRA_MACHINE_ID, machine.id)
                    settingsLauncher.launch(i)
                }

                override fun onSnapshotsUpdated(snapshots: List<MachineSnapshot>) {
                    lastSnapshots = snapshots
                    updateTerminalHeader()
                    if (overlayMode == "offline") return

                    val total = snapshots.sumOf { it.terminals.size }
                    if (total == 0) {
                        activeTermId = null
                        homeHub.setActiveSession(activeMachine?.id, null)
                        if (!homeHub.isOpen()) homeHub.open("inbox")
                        return
                    }

                    val activeStillAlive = snapshots.any { snap ->
                        snap.machine.id == activeMachine?.id &&
                            snap.terminals.any { it.termId == activeTermId }
                    }
                    if (!activeStillAlive && activeTermId == null && !homeHub.isOpen()) {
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
            FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT),
        )
        outerContainer.addView(
            offlineOverlay,
            FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT),
        )
        outerContainer.addView(
            homeHub,
            FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT),
        )
        setContentView(outerContainer)

        applyAppThemeChoice()

        ViewCompat.setOnApplyWindowInsetsListener(outerContainer) { _, insets ->
            val sysBars = insets.getInsets(WindowInsetsCompat.Type.systemBars())
            val ime = insets.getInsets(WindowInsetsCompat.Type.ime())
            val imeVisible = insets.isVisible(WindowInsetsCompat.Type.ime()) || ime.bottom > 0
            rootLayout.setPadding(sysBars.left, sysBars.top, sysBars.right, maxOf(sysBars.bottom, ime.bottom))
            offlineOverlay.setPadding(sysBars.left, sysBars.top, sysBars.right, sysBars.bottom)
            homeHub.setPadding(sysBars.left, sysBars.top, sysBars.right, sysBars.bottom)
            accessoryBar.visibility = if (imeVisible && !homeHub.isOpen()) View.VISIBLE else View.GONE
            WindowInsetsCompat.CONSUMED
        }
        ViewCompat.requestApplyInsets(outerContainer)

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                when {
                    homeHub.isOpen() -> finish()
                    webView.canGoBack() -> webView.goBack()
                    else -> {
                        hideSoftKeyboard()
                        homeHub.open("inbox")
                    }
                }
            }
        })

        requestNotificationPermissionIfNeeded()

        if (handlePairingDeepLink(intent)) return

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

    private fun showTerminalOverflowMenu(anchor: View) {
        val menu = PopupMenu(this, anchor)
        menu.menu.add(0, 1, 0, "New session")
        menu.menu.add(0, 2, 1, "Spaces")
        menu.menu.add(0, 3, 2, "Settings")
        menu.setOnMenuItemClickListener { item ->
            when (item.itemId) {
                1 -> {
                    val m = activeMachine ?: Prefs.getActiveMachine(this)
                    if (m != null) openNewSessionFor(m)
                    true
                }
                2 -> {
                    hideSoftKeyboard()
                    homeHub.open("spaces")
                    true
                }
                3 -> {
                    openCentralSettings()
                    true
                }
                else -> false
            }
        }
        menu.show()
    }

    private fun openCentralSettings() {
        val onlineIds = ArrayList(lastSnapshots.filter { it.online }.map { it.machine.id })
        val intent = Intent(this, CentralSettingsActivity::class.java)
            .putStringArrayListExtra(CentralSettingsActivity.EXTRA_ONLINE_IDS, onlineIds)
        settingsLauncher.launch(intent)
    }

    private fun updateTerminalHeader() {
        val m = activeMachine
        val snap = lastSnapshots.firstOrNull { it.machine.id == m?.id }
        val term = snap?.terminals?.firstOrNull { it.termId == activeTermId }
        val titleText = if (term != null) {
            term.title?.takeIf { it.isNotBlank() } ?: run {
                val base = term.cwd.trimEnd('/').substringAfterLast('/').ifBlank { "~" }
                if (snap.homeDir.isNotEmpty() && term.cwd == snap.homeDir) "~" else base
            }
        } else {
            m?.name ?: "quartz"
        }
        val hostStr = m?.url?.removePrefix("http://")?.removePrefix("https://").orEmpty()
        termTitle.text = titleText
        termSub.text = if (m != null) "${m.name} · $hostStr" else ""
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        if (handlePairingDeepLink(intent)) return

        val machineId = intent.getStringExtra("machine_id")
        val termId = intent.getStringExtra("term_id")
        val targetMachine = Prefs.getMachineById(this, machineId) ?: activeMachine ?: Prefs.getActiveMachine(this)
        if (targetMachine != null && (!machineId.isNullOrBlank() || !termId.isNullOrBlank())) {
            homeHub.close()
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
        homeHub.close()
        loadMachine(saved, termId = null)
        homeHub.refreshAllMachines()
        return true
    }

    private fun switchToSession(machine: MachineProfile, termId: String?) {
        val sameMachine = activeMachine?.id == machine.id && activeMachine?.url == machine.url
        if (sameMachine && !termId.isNullOrBlank() && overlayMode != "offline") {
            if (termId == activeTermId) {
                updateTerminalHeader()
                return
            }
            activeTermId = termId
            homeHub.setActiveSession(machine.id, termId)
            webView.evaluateJavascript(
                "window.QuartzBridge && window.QuartzBridge.openTerminal(${JSONObject.quote(termId)});",
                null
            )
            updateTerminalHeader()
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
        ) { targetMachine, newTermId, newCwd ->
            homeHub.addTerminalOptimistically(
                targetMachine,
                RemoteTerminal(termId = newTermId, cwd = newCwd, alive = true),
            )
            homeHub.close()
            hideStatusOverlay()
            switchToSession(targetMachine, newTermId)
        }.show()
    }

    private fun loadMachine(machine: MachineProfile, termId: String? = null) {
        if (overlayMode == "offline") {
            setOfflineConnecting(machine)
            webView.visibility = View.INVISIBLE
        } else {
            hideStatusOverlay()
            webView.visibility = View.VISIBLE
        }
        activeMachine = machine
        activeTermId = termId
        Prefs.setActiveMachine(this, machine.id)
        homeHub.setActiveSession(machine.id, termId)
        updateTerminalHeader()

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
     * Hides web chrome (.TopBar / .Rail) inside the Android WebView so the native
     * Terminal Top Bar + Inbox/Spaces Hub work cleanly across all server versions.
     */
    private fun injectNativeCompatibilityShim() {
        val shim = """
            (function() {
              if (!document.getElementById('quartz-native-chrome-hide')) {
                var st = document.createElement('style');
                st.id = 'quartz-native-chrome-hide';
                st.textContent = '.TopBar, .Rail, .RailReopen { display: none !important; } .TermShell { grid-template-columns: 1fr !important; grid-template-rows: 1fr !important; }';
                (document.head || document.documentElement).appendChild(st);
              }
              if (window.__quartzNativeHooked) return;
              window.__quartzNativeHooked = true;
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
            })();
        """.trimIndent()
        webView.evaluateJavascript(shim, null)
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
                    runOnUiThread { Toast.makeText(this, "No active Quartz terminal yet", Toast.LENGTH_SHORT).show() }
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
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            visibility = View.GONE
            isClickable = true
            isFocusable = true
        }

        // Top Bar matching Inbox / Spaces header
        val topBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(14), dp(14), dp(14), dp(10))
        }
        offlineInboxBtn = ImageView(this).apply {
            setImageResource(R.drawable.ic_inbox)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
            setPadding(dp(8), dp(8), dp(8), dp(8))
            contentDescription = "Inbox"
            setOnClickListener { homeHub.open("inbox") }
        }
        offlineSettingsBtn = ImageView(this).apply {
            setImageResource(R.drawable.ic_settings)
            scaleType = ImageView.ScaleType.CENTER_INSIDE
            setPadding(dp(8), dp(8), dp(8), dp(8))
            contentDescription = "Settings"
            setOnClickListener { openCentralSettings() }
        }
        topBar.addView(offlineInboxBtn, LinearLayout.LayoutParams(dp(36), dp(36)))
        topBar.addView(View(this), LinearLayout.LayoutParams(0, 1, 1f))
        topBar.addView(offlineSettingsBtn, LinearLayout.LayoutParams(dp(36), dp(36)))
        root.addView(topBar, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT))

        // Centered sharp Ink + Teal card
        val body = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setPadding(dp(20), dp(12), dp(20), dp(48))
        }
        offlineCard = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(20), dp(20), dp(20), dp(20))
        }

        val statusRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(0, 0, 0, dp(10))
        }
        offlineStatusDot = View(this)
        offlineStatusBadge = TextView(this).apply {
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        }
        statusRow.addView(offlineStatusDot, LinearLayout.LayoutParams(dp(7), dp(7)).apply { marginEnd = dp(8) })
        statusRow.addView(offlineStatusBadge, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))

        offlineTitle = TextView(this).apply {
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 17f)
            maxLines = 2
            ellipsize = TextUtils.TruncateAt.END
        }
        offlineSub = TextView(this).apply {
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setPadding(0, dp(6), 0, dp(16))
        }

        offlineCmdBox = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(12), dp(10), dp(12), dp(10))
        }
        offlineCmdLabel = TextView(this).apply {
            text = "START ON HOST"
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 10f)
            setPadding(0, 0, 0, dp(4))
        }
        offlineCmdText = TextView(this).apply {
            text = "quartz serve --tailscale"
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
        }
        offlineCmdBox.addView(offlineCmdLabel)
        offlineCmdBox.addView(offlineCmdText)

        val btnRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(0, dp(18), 0, 0)
        }
        offlineRetryBtn = TextView(this).apply {
            text = "Retry"
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            gravity = Gravity.CENTER
            setPadding(dp(16), dp(11), dp(16), dp(11))
            setOnClickListener {
                val m = activeMachine ?: Prefs.getActiveMachine(this@MainActivity)
                if (m != null) loadMachine(m, activeTermId)
            }
        }
        offlineSwitchBtn = TextView(this).apply {
            text = "Inbox"
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            gravity = Gravity.CENTER
            setPadding(dp(16), dp(11), dp(16), dp(11))
            setOnClickListener { homeHub.open("inbox") }
        }
        btnRow.addView(offlineRetryBtn, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        btnRow.addView(
            offlineSwitchBtn,
            LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f).apply { marginStart = dp(10) },
        )

        offlineCard.addView(statusRow)
        offlineCard.addView(offlineTitle)
        offlineCard.addView(offlineSub)
        offlineCard.addView(offlineCmdBox, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT))
        offlineCard.addView(btnRow, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT))

        body.addView(offlineCard, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT))
        root.addView(body, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f))
        return root
    }

    private fun friendlyOfflineReason(raw: String): String = when {
        raw.contains("ERR_CONNECTION_REFUSED", ignoreCase = true) -> "Connection refused"
        raw.contains("ERR_CONNECTION_TIMED_OUT", ignoreCase = true) || raw.contains("TIMED_OUT", ignoreCase = true) -> "Connection timed out"
        raw.contains("ERR_NAME_NOT_RESOLVED", ignoreCase = true) -> "Host unreachable"
        raw.contains("ERR_INTERNET_DISCONNECTED", ignoreCase = true) -> "No network connection"
        raw.contains("ERR_ADDRESS_UNREACHABLE", ignoreCase = true) -> "Address unreachable"
        else -> raw.removePrefix("net::").ifBlank { "Connection failed" }
    }

    private fun setOfflineConnecting(machine: MachineProfile) {
        val cleanHost = machine.url.removePrefix("http://").removePrefix("https://")
        offlineStatusBadge.text = "CONNECTING · ${machine.name.uppercase()}"
        offlineTitle.text = "Connecting to ${machine.name}…"
        offlineSub.text = cleanHost
        offlineRetryBtn.text = "Connecting…"
        offlineRetryBtn.isEnabled = false
        offlineRetryBtn.alpha = 0.65f
    }

    private fun showOfflineOverlay(reason: String) {
        overlayMode = "offline"
        val m = activeMachine
        val cleanHost = m?.url?.removePrefix("http://")?.removePrefix("https://").orEmpty()
        val isLocal = cleanHost.startsWith("127.0.0.1") || cleanHost.startsWith("localhost")
        offlineStatusBadge.text = if (m != null) "OFFLINE · ${m.name.uppercase()}" else "OFFLINE"
        offlineTitle.text = if (m != null) "Cannot reach ${m.name}" else "Server offline"
        offlineSub.text = if (cleanHost.isNotEmpty()) "$cleanHost · ${friendlyOfflineReason(reason)}" else friendlyOfflineReason(reason)
        offlineCmdText.text = if (isLocal) "quartz serve" else "quartz serve --tailscale"
        offlineRetryBtn.text = "Retry"
        offlineRetryBtn.isEnabled = true
        offlineRetryBtn.alpha = 1f
        offlineOverlay.visibility = View.VISIBLE
        hideSoftKeyboard()
    }

    private fun hideStatusOverlay() {
        overlayMode = "none"
        if (::offlineOverlay.isInitialized) offlineOverlay.visibility = View.GONE
        if (::webView.isInitialized) webView.visibility = View.VISIBLE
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

    private fun pushFontSizeToWeb() {
        val size = Prefs.getTermFontSize(this)
        webView.evaluateJavascript(
            "window.QuartzBridge && typeof window.QuartzBridge.setFontSize === 'function' && window.QuartzBridge.setFontSize($size);",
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
        val bgColor = if (dark) Color.parseColor("#0C0E11") else Color.parseColor("#F7F7F5")
        val textPrimary = if (dark) Color.parseColor("#E4E7EC") else Color.parseColor("#141619")
        val textMuted = if (dark) Color.parseColor("#8B93A1") else Color.parseColor("#555B65")
        val surface = if (dark) Color.parseColor("#151920") else Color.parseColor("#FFFFFF")
        val surface2 = if (dark) Color.parseColor("#1C212B") else Color.parseColor("#EEEFE9")
        val border = if (dark) Color.parseColor("#252B36") else Color.parseColor("#D2D4CC")
        val accent = if (dark) Color.parseColor("#2DD4BF") else Color.parseColor("#0A7E8C")
        val accentFg = if (dark) Color.parseColor("#051816") else Color.parseColor("#FFFFFF")

        outerContainer.setBackgroundColor(bgColor)
        rootLayout.setBackgroundColor(bgColor)
        termHeader.setBackgroundColor(bgColor)
        termHeaderDivider.setBackgroundColor(border)
        termTitle.setTextColor(textPrimary)
        termSub.setTextColor(textMuted)
        inboxBtn.imageTintList = ColorStateList.valueOf(textPrimary)
        attachBtn.imageTintList = ColorStateList.valueOf(textMuted)
        filesBtn.imageTintList = ColorStateList.valueOf(textMuted)
        moreBtn.imageTintList = ColorStateList.valueOf(textMuted)

        offlineOverlay.setBackgroundColor(bgColor)
        offlineInboxBtn.imageTintList = ColorStateList.valueOf(textPrimary)
        offlineSettingsBtn.imageTintList = ColorStateList.valueOf(textMuted)
        offlineCard.background = GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = dpF(6f)
            setColor(surface)
            setStroke(dp(1), border)
        }
        offlineStatusDot.background = GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = dpF(1.5f)
            setColor(Color.TRANSPARENT)
            setStroke(dp(1), textMuted)
        }
        offlineStatusBadge.setTextColor(textMuted)
        offlineTitle.setTextColor(textPrimary)
        offlineSub.setTextColor(textMuted)
        offlineCmdBox.background = GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = dpF(4f)
            setColor(surface2)
            setStroke(dp(1), border)
        }
        offlineCmdLabel.setTextColor(textMuted)
        offlineCmdText.setTextColor(accent)
        offlineRetryBtn.setTextColor(accentFg)
        offlineRetryBtn.background = GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = dpF(6f)
            setColor(accent)
        }
        offlineSwitchBtn.setTextColor(textPrimary)
        offlineSwitchBtn.background = GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = dpF(6f)
            setColor(surface2)
            setStroke(dp(1), border)
        }
        accessoryBar.applyTheme(dark)
        homeHub.applyTheme(dark)
        val controller = WindowInsetsControllerCompat(window, window.decorView)
        controller.isAppearanceLightStatusBars = !dark
        controller.isAppearanceLightNavigationBars = !dark
    }

    private inner class AndroidBridge {
        @JavascriptInterface
        fun openSettings() {
            runOnUiThread {
                openCentralSettings()
            }
        }

        @JavascriptInterface
        fun openCommandCenter() {
            runOnUiThread {
                hideSoftKeyboard()
                homeHub.open("inbox")
            }
        }

        @JavascriptInterface
        fun onActiveTerminalChanged(termId: String) {
            runOnUiThread {
                activeTermId = termId
                hideStatusOverlay()
                homeHub.setActiveSession(activeMachine?.id, termId)
                updateTerminalHeader()
            }
        }

        @JavascriptInterface
        fun onTerminalExited(termId: String) {
            runOnUiThread {
                val m = activeMachine
                if (activeTermId == termId) {
                    activeTermId = null
                    homeHub.setActiveSession(m?.id, null)
                }
                if (m != null) {
                    homeHub.onRemoteTerminalExited(m, termId)
                } else {
                    homeHub.refreshAllMachines()
                }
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
            // Theme is owned by Android Prefs.
        }
    }
}
