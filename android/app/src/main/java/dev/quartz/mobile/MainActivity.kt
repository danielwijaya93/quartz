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
    private lateinit var inboxBadge: TextView
    private lateinit var termTitle: TextView
    private lateinit var termSub: TextView
    private lateinit var attachBtn: ImageView
    private lateinit var filesBtn: ImageView
    private lateinit var moreBtn: ImageView
    private lateinit var webView: QuartzWebView
    private lateinit var accessoryBar: TerminalAccessoryBar
    private lateinit var homeHub: HomeHubView
    private lateinit var offlineOverlay: OfflineOverlayView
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
            MachineStatusMonitor.refresh(this)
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
        if (granted) MachineStatusMonitor.refresh(this)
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
                    pushAppAccentToWeb()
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
        val inboxWrap = FrameLayout(this)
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
        inboxBadge = TextView(this).apply {
            visibility = View.GONE
            typeface = Typeface.MONOSPACE
            setTypeface(typeface, Typeface.BOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 9f)
            gravity = Gravity.CENTER
            setPadding(dp(4), 0, dp(4), 0)
            minWidth = dp(15)
        }
        inboxWrap.addView(inboxBtn, FrameLayout.LayoutParams(dp(36), dp(36)))
        inboxWrap.addView(
            inboxBadge,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.WRAP_CONTENT,
                dp(15),
                Gravity.TOP or Gravity.END,
            ).apply {
                topMargin = dp(2)
                marginEnd = dp(1)
            },
        )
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

        termHeader.addView(inboxWrap, LinearLayout.LayoutParams(dp(36), dp(36)))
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
                    webView.resetImeBuffer()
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
                        val sameMachine = snapshots.firstOrNull { it.machine.id == activeMachine?.id && it.online }
                        val nextPair = sameMachine?.terminals?.firstOrNull()?.let { sameMachine.machine to it.termId }
                            ?: snapshots.firstOrNull { it.online && it.terminals.isNotEmpty() }
                                ?.let { it.machine to it.terminals.first().termId }
                        if (nextPair != null) {
                            hideStatusOverlay()
                            switchToSession(nextPair.first, nextPair.second)
                        }
                    }
                }
            }
        }

        offlineOverlay = OfflineOverlayView(
            context = this,
            onOpenInbox = { homeHub.open("inbox") },
            onOpenSettings = { openCentralSettings() },
            onRetry = {
                val m = activeMachine ?: Prefs.getActiveMachine(this@MainActivity)
                if (m != null) loadMachine(m, activeTermId)
            },
        )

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
            MachineStatusMonitor.refresh(this)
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
        val intent = Intent(this, CentralSettingsActivity::class.java)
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
        val pending = lastSnapshots.sumOf { s -> s.terminals.count { it.inInbox } }
        if (pending > 0) {
            inboxBadge.text = if (pending > 99) "99+" else pending.toString()
            inboxBadge.visibility = View.VISIBLE
        } else {
            inboxBadge.visibility = View.GONE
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
        MachineStatusMonitor.refresh(this)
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

    override fun onResume() {
        super.onResume()
        homeHub.attachMonitor()
        MachineStatusMonitor.onForeground(this)
    }

    override fun onPause() {
        homeHub.detachMonitor()
        MachineStatusMonitor.onBackground(this)
        super.onPause()
    }

    override fun onDestroy() {
        homeHub.detachMonitor()
        super.onDestroy()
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
        ShareUploadHelper.handleIncomingShareIntent(
            activity = this,
            intent = intent,
            machine = activeMachine,
            activeTermId = activeTermId,
            httpClient = httpClient,
        )
    }

    private fun sendToTerminal(data: String) {
        val quoted = JSONObject.quote(data)
        webView.evaluateJavascript(
            "window.QuartzBridge && typeof window.QuartzBridge.sendInput === 'function' && window.QuartzBridge.sendInput($quoted);",
            null
        )
    }

    private fun setOfflineConnecting(machine: MachineProfile) {
        offlineOverlay.setConnecting(machine)
    }

    private fun showOfflineOverlay(reason: String) {
        overlayMode = "offline"
        offlineOverlay.showOffline(activeMachine, reason)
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
        pushAppAccentToWeb()
    }

    private fun pushAppThemeToWeb() {
        val choice = Prefs.getThemeChoice(this)
        webView.evaluateJavascript(
            "window.QuartzBridge && typeof window.QuartzBridge.setTheme === 'function' && window.QuartzBridge.setTheme(${JSONObject.quote(choice)});",
            null
        )
    }

    private fun pushAppAccentToWeb() {
        val accentId = QuartzTheme.presetFor(Prefs.getAccentChoice(this)).id
        webView.evaluateJavascript(
            "window.QuartzBridge && typeof window.QuartzBridge.setAccent === 'function' && window.QuartzBridge.setAccent(${JSONObject.quote(accentId)});",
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
        val resolvedAccent = QuartzTheme.resolveAccent(this, dark)
        val accent = resolvedAccent.accent
        val accentFg = resolvedAccent.accentFg

        outerContainer.setBackgroundColor(bgColor)
        rootLayout.setBackgroundColor(bgColor)
        termHeader.setBackgroundColor(bgColor)
        termHeaderDivider.setBackgroundColor(border)
        termTitle.setTextColor(textPrimary)
        termSub.setTextColor(textMuted)
        inboxBtn.imageTintList = ColorStateList.valueOf(textPrimary)
        inboxBadge.setTextColor(accentFg)
        inboxBadge.background = inboxBadge.sharpBox(accent, null, 3f)
        attachBtn.imageTintList = ColorStateList.valueOf(textMuted)
        filesBtn.imageTintList = ColorStateList.valueOf(textMuted)
        moreBtn.imageTintList = ColorStateList.valueOf(textMuted)

        offlineOverlay.applyTheme(dark)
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
                webView.resetImeBuffer()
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
