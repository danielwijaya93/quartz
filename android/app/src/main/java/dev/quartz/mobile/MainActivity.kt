package dev.quartz.mobile

import android.Manifest
import android.annotation.SuppressLint
import android.app.DownloadManager
import android.content.ActivityNotFoundException
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.ColorStateList
import android.content.res.Configuration
import android.graphics.Typeface
import android.media.MediaRecorder
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.os.Handler
import android.os.Looper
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
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.ActivityResultLauncher
import androidx.activity.result.PickVisualMediaRequest
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import org.json.JSONObject
import java.io.File

class MainActivity : AppCompatActivity() {

    private lateinit var outerContainer: FrameLayout
    private lateinit var rootLayout: LinearLayout
    private lateinit var termHeader: LinearLayout
    private lateinit var termHeaderDivider: View
    private lateinit var uploadProgressBar: ProgressBar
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
    private var pendingCameraFile: File? = null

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

    private val audioPermLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        if (granted) {
            showVoiceNoteDialog()
        } else {
            Toast.makeText(this, "Microphone permission is required for voice notes", Toast.LENGTH_SHORT).show()
        }
    }

    private val photoPickerLauncher = registerForActivityResult(
        ActivityResultContracts.PickMultipleVisualMedia()
    ) { uris ->
        if (uris.isNotEmpty()) {
            ShareUploadHelper.uploadUris(
                activity = this,
                uris = uris,
                machine = activeMachine,
                activeTermId = activeTermId,
                httpClient = QuartzHttp.apiClient,
                onProgress = ::updateUploadProgress,
            )
        }
    }

    private val cameraLauncher = registerForActivityResult(
        ActivityResultContracts.TakePicture()
    ) { ok ->
        val file = pendingCameraFile
        pendingCameraFile = null
        if (ok && file != null && file.isFile) {
            ShareUploadHelper.uploadFile(
                activity = this,
                file = file,
                mimeType = "image/jpeg",
                machine = activeMachine,
                activeTermId = activeTermId,
                httpClient = QuartzHttp.apiClient,
                onProgress = ::updateUploadProgress,
                deleteAfter = true,
            )
        } else if (file != null) {
            runCatching { file.delete() }
        }
    }

    private val directFilesLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        if (result.resultCode != RESULT_OK || result.data == null) return@registerForActivityResult
        val data = result.data!!
        val uris = mutableListOf<Uri>()
        val clip = data.clipData
        if (clip != null) {
            for (i in 0 until clip.itemCount) uris.add(clip.getItemAt(i).uri)
        } else {
            data.data?.let { uris.add(it) }
        }
        if (uris.isNotEmpty()) {
            ShareUploadHelper.uploadUris(
                activity = this,
                uris = uris,
                machine = activeMachine,
                activeTermId = activeTermId,
                httpClient = QuartzHttp.apiClient,
                onProgress = ::updateUploadProgress,
            )
        }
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
                webView.clearArmedModifiers()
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
                webView.clearArmedModifiers()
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
            contentDescription = "Attach media or file"
            setOnClickListener { showAttachMenu(it) }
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
        uploadProgressBar = ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal).apply {
            max = 100
            progress = 0
            visibility = View.GONE
        }

        webView.onModifiedSequence = { seq, termId -> sendToTerminal(seq, termId) }
        webView.onModifiersCleared = { accessoryBar.setModifiers(false, false) }

        accessoryBar = TerminalAccessoryBar(this).apply {
            visibility = View.GONE
            listener = object : TerminalAccessoryBar.Listener {
                override fun onSendInput(data: String) {
                    if (data.length == 1 && data[0].code in 0x20..0x7e && webView.commitLiteralText(data)) {
                        return
                    }
                    webView.resetImeBuffer()
                    webView.flushPendingOutputNow()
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
        rootLayout.addView(uploadProgressBar, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, dp(3)))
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
                        if (!homeHub.isOpen()) {
                            webView.clearArmedModifiers()
                            homeHub.open("inbox")
                        }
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
            onOpenInbox = {
                webView.clearArmedModifiers()
                homeHub.open("inbox")
            },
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
            if (!imeVisible) {
                webView.clearArmedModifiers()
            }
            WindowInsetsCompat.CONSUMED
        }
        ViewCompat.requestApplyInsets(outerContainer)

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                when {
                    homeHub.isOpen() -> finish()
                    webView.canGoBack() -> webView.goBack()
                    else -> {
                        webView.clearArmedModifiers()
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

    private fun showAttachMenu(anchor: View) {
        val menu = PopupMenu(this, anchor)
        menu.menu.add(0, 1, 0, "Photos & videos")
        menu.menu.add(0, 2, 1, "Camera")
        menu.menu.add(0, 3, 2, "Voice note")
        menu.menu.add(0, 4, 3, "Files (PDF, docs)")
        menu.setOnMenuItemClickListener { item ->
            when (item.itemId) {
                1 -> {
                    photoPickerLauncher.launch(
                        PickVisualMediaRequest(ActivityResultContracts.PickVisualMedia.ImageAndVideo)
                    )
                    true
                }
                2 -> {
                    launchCameraCapture()
                    true
                }
                3 -> {
                    launchVoiceNote()
                    true
                }
                4 -> {
                    val pick = Intent(Intent.ACTION_GET_CONTENT).apply {
                        addCategory(Intent.CATEGORY_OPENABLE)
                        type = "*/*"
                        putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true)
                    }
                    directFilesLauncher.launch(Intent.createChooser(pick, "Attach files"))
                    true
                }
                else -> false
            }
        }
        menu.show()
    }

    private fun launchCameraCapture() {
        val dir = File(cacheDir, "captures").apply { mkdirs() }
        val photoFile = File(dir, "photo_${System.currentTimeMillis()}.jpg")
        pendingCameraFile = photoFile
        val uri = FileProvider.getUriForFile(this, "$packageName.fileprovider", photoFile)
        cameraLauncher.launch(uri)
    }

    private fun launchVoiceNote() {
        val granted = ContextCompat.checkSelfPermission(
            this,
            Manifest.permission.RECORD_AUDIO
        ) == PackageManager.PERMISSION_GRANTED
        if (granted) {
            showVoiceNoteDialog()
        } else {
            audioPermLauncher.launch(Manifest.permission.RECORD_AUDIO)
        }
    }

    private fun showVoiceNoteDialog() {
        val dir = File(cacheDir, "captures").apply { mkdirs() }
        val audioFile = File(dir, "voice_${System.currentTimeMillis()}.m4a")
        val recorder = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            MediaRecorder(this)
        } else {
            @Suppress("DEPRECATION")
            MediaRecorder()
        }
        try {
            recorder.setAudioSource(MediaRecorder.AudioSource.MIC)
            recorder.setOutputFormat(MediaRecorder.OutputFormat.MPEG_4)
            recorder.setAudioEncoder(MediaRecorder.AudioEncoder.AAC)
            recorder.setAudioEncodingBitRate(96000)
            recorder.setAudioSamplingRate(44100)
            recorder.setOutputFile(audioFile.absolutePath)
            recorder.prepare()
            recorder.start()
        } catch (exc: Exception) {
            runCatching { recorder.release() }
            runCatching { audioFile.delete() }
            Toast.makeText(this, "Could not start recording: ${exc.message}", Toast.LENGTH_SHORT).show()
            return
        }

        val handler = Handler(Looper.getMainLooper())
        val startedAt = System.currentTimeMillis()
        val timerView = TextView(this).apply {
            text = "Recording  0:00"
            typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
            setPadding(dp(24), dp(16), dp(24), dp(8))
        }
        val ticker = object : Runnable {
            override fun run() {
                val secs = ((System.currentTimeMillis() - startedAt) / 1000L).coerceAtLeast(0L)
                timerView.text = String.format("Recording  %d:%02d", secs / 60L, secs % 60L)
                handler.postDelayed(this, 500L)
            }
        }
        handler.postDelayed(ticker, 500L)

        fun stopRecorder(): Boolean {
            handler.removeCallbacks(ticker)
            return try {
                recorder.stop()
                recorder.release()
                true
            } catch (_: Exception) {
                runCatching { recorder.release() }
                false
            }
        }

        AlertDialog.Builder(this)
            .setTitle("Voice note")
            .setView(timerView)
            .setCancelable(false)
            .setNegativeButton("Cancel") { _, _ ->
                stopRecorder()
                runCatching { audioFile.delete() }
            }
            .setPositiveButton("Stop & Attach") { _, _ ->
                if (stopRecorder() && audioFile.isFile && audioFile.length() > 0L) {
                    ShareUploadHelper.uploadFile(
                        activity = this,
                        file = audioFile,
                        mimeType = "audio/m4a",
                        machine = activeMachine,
                        activeTermId = activeTermId,
                        httpClient = QuartzHttp.apiClient,
                        onProgress = ::updateUploadProgress,
                        deleteAfter = true,
                    )
                } else {
                    runCatching { audioFile.delete() }
                    Toast.makeText(this, "Recording was too short", Toast.LENGTH_SHORT).show()
                }
            }
            .show()
    }

    private fun updateUploadProgress(pct: Int?) {
        if (pct == null) {
            uploadProgressBar.visibility = View.GONE
            uploadProgressBar.progress = 0
        } else {
            uploadProgressBar.visibility = View.VISIBLE
            uploadProgressBar.progress = pct.coerceIn(0, 100)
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
                    webView.clearArmedModifiers()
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
        val hostStr = QuartzFormat.stripScheme(m?.url.orEmpty())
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
            webView.resetImeBuffer()
            webView.flushPendingOutputNow(activeTermId)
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
        webView.onResume()
        MachineStatusMonitor.onForeground(this)
        homeHub.attachMonitor()
    }

    override fun onPause() {
        homeHub.detachMonitor()
        MachineStatusMonitor.onBackground(this)
        webView.onPause()
        super.onPause()
    }

    override fun onDestroy() {
        homeHub.detachMonitor()
        webView.stopLoading()
        webView.removeJavascriptInterface("AndroidQuartz")
        webView.destroy()
        super.onDestroy()
    }

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        if (Prefs.getThemeChoice(this) == "system") {
            applyAppThemeChoice()
        }
    }

    private fun openNewSessionFor(machine: MachineProfile) {
        val onlineMachines = Prefs.getMachines(this).filter { MachineStatusMonitor.isOnline(it.id) }
        val knownHomes = lastSnapshots.associate { it.machine.id to it.homeDir }
        NewSessionDialog(
            ctx = this,
            initialMachine = machine,
            machines = if (onlineMachines.isNotEmpty()) onlineMachines else listOf(machine),
            knownHomeDirs = knownHomes,
            httpClient = QuartzHttp.apiClient,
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
        } else {
            cm.setCookie(machine.url, "quartz_token=; Path=/; Max-Age=0; SameSite=Lax")
        }
        cm.flush()
        val target = if (!termId.isNullOrBlank()) {
            "${machine.url}/?term=${QuartzApiClient.encodePathSegment(termId)}"
        } else {
            "${machine.url}/"
        }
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
                window.QuartzBridge.sendInput = function(data, _applyMods, termId) {
                  var tid = termId || (window.QuartzBridge.getCurrentTerminalId && window.QuartzBridge.getCurrentTerminalId());
                  if (!tid || !data) return;
                  var chain = window.__quartzInputChain || Promise.resolve();
                  window.__quartzInputChain = chain.then(function() {
                    return fetch('/api/terminals/' + encodeURIComponent(tid) + '/input', {
                      method: 'POST',
                      credentials: 'same-origin',
                      headers: { 'Content-Type': 'application/json' },
                      body: JSON.stringify({ data: data })
                    }).catch(function(){});
                  });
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
            val machine = activeMachine ?: Prefs.getActiveMachine(this@MainActivity)
            val token = machine?.token.orEmpty()
            if (token.isNotBlank() && machine != null && QuartzFormat.sameOrigin(url, machine.url)) {
                addRequestHeader("Authorization", "Bearer $token")
            }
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
            httpClient = QuartzHttp.apiClient,
            onProgress = ::updateUploadProgress,
        )
    }

    private fun sendToTerminal(data: String, termId: String? = null) {
        val quoted = JSONObject.quote(data)
        val js = if (!termId.isNullOrBlank()) {
            "window.QuartzBridge && typeof window.QuartzBridge.sendInput === 'function' && window.QuartzBridge.sendInput($quoted, false, ${JSONObject.quote(termId)});"
        } else {
            "window.QuartzBridge && typeof window.QuartzBridge.sendInput === 'function' && window.QuartzBridge.sendInput($quoted);"
        }
        webView.evaluateJavascript(js, null)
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
        applyNativeTheme(QuartzTheme.isDark(this))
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

    private fun applyNativeTheme(dark: Boolean) {
        isDarkTheme = dark
        val p = QuartzTheme.palette(this, dark)

        outerContainer.setBackgroundColor(p.bg)
        rootLayout.setBackgroundColor(p.bg)
        termHeader.setBackgroundColor(p.bg)
        termHeaderDivider.setBackgroundColor(p.border)
        uploadProgressBar.progressTintList = ColorStateList.valueOf(p.accent)
        uploadProgressBar.progressBackgroundTintList = ColorStateList.valueOf(p.border)
        termTitle.setTextColor(p.fg)
        termSub.setTextColor(p.muted)
        inboxBtn.imageTintList = ColorStateList.valueOf(p.fg)
        inboxBadge.setTextColor(p.accentFg)
        inboxBadge.background = inboxBadge.sharpBox(p.accent, null, 3f)
        attachBtn.imageTintList = ColorStateList.valueOf(p.muted)
        filesBtn.imageTintList = ColorStateList.valueOf(p.muted)
        moreBtn.imageTintList = ColorStateList.valueOf(p.muted)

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
                webView.clearArmedModifiers()
                hideSoftKeyboard()
                homeHub.open("inbox")
            }
        }

        @JavascriptInterface
        fun onActiveTerminalChanged(termId: String) {
            runOnUiThread {
                val prevTermId = if (activeTermId != null && activeTermId != termId) activeTermId else null
                webView.resetImeBuffer()
                if (prevTermId != null) {
                    webView.flushPendingOutputNow(prevTermId)
                }
                activeTermId = termId
                webView.clearArmedModifiers()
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
                webView.ctrlArmed = ctrl
                webView.altArmed = alt
                accessoryBar.setModifiers(ctrl, alt)
            }
        }

        @JavascriptInterface
        fun openExternal(url: String) {
            val trimmed = url.trim()
            if (trimmed.isEmpty()) return
            val uri = Uri.parse(trimmed)
            val scheme = uri.scheme?.lowercase().orEmpty()
            if (scheme != "http" && scheme != "https") return
            runOnUiThread {
                try {
                    val intent = Intent(Intent.ACTION_VIEW, uri).apply {
                        addCategory(Intent.CATEGORY_BROWSABLE)
                    }
                    startActivity(intent)
                } catch (_: ActivityNotFoundException) {
                    Toast.makeText(this@MainActivity, "No browser app found", Toast.LENGTH_SHORT).show()
                }
            }
        }

        @JavascriptInterface
        fun onThemeChanged(theme: String) {
            // Theme is owned by Android Prefs.
        }
    }
}
