package com.vcam.android

import android.Manifest
import android.content.Context
import android.content.pm.ActivityInfo
import android.net.ConnectivityManager
import android.content.pm.ApplicationInfo
import android.content.pm.PackageManager
import android.content.res.ColorStateList
import android.content.res.Configuration
import android.graphics.SurfaceTexture
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
import android.hardware.display.DisplayManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.util.Log
import android.util.TypedValue
import android.view.GestureDetector
import android.view.Gravity
import android.view.MotionEvent
import android.view.ScaleGestureDetector
import android.view.Surface
import android.view.TextureView
import android.view.View
import android.view.WindowManager
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputMethodManager
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import com.journeyapps.barcodescanner.ScanContract
import com.journeyapps.barcodescanner.ScanOptions
import com.vcam.android.camera.Camera2StreamEngine
import com.vcam.android.camera.CameraCapabilities
import com.vcam.android.camera.CameraCapabilityProfile
import com.vcam.android.camera.CodecCapabilities
import com.vcam.android.camera.DeviceOrientationTracker
import com.vcam.android.camera.H264Encoder
import com.vcam.android.data.PrefsRepository
import com.vcam.android.databinding.ActivityMainBinding
import com.vcam.android.net.AdaptiveBitrateController
import com.vcam.android.net.StreamClient
import com.vcam.android.protocol.VcamProtocol
import com.vcam.android.security.ClientCertGenerator
import com.vcam.android.security.TrustedHostStore
import com.vcam.android.ui.ScreenLayoutMath
import com.vcam.android.ui.UiOrientationPolicy
import com.vcam.android.ui.ZoomArcDialView
import org.json.JSONObject
import java.io.File
import java.util.concurrent.atomic.AtomicInteger
import kotlin.math.abs

class MainActivity : AppCompatActivity() {

    private lateinit var binding: ActivityMainBinding
    private lateinit var prefs: PrefsRepository
    private lateinit var cameraEngine: Camera2StreamEngine
    private lateinit var streamClient: StreamClient
    private lateinit var orientationTracker: DeviceOrientationTracker
    private lateinit var sensorManager: SensorManager
    private lateinit var displayManager: DisplayManager
    private lateinit var clientIdentity: ClientCertGenerator.Identity
    private lateinit var trustedHostStore: TrustedHostStore
    private val abrController = AdaptiveBitrateController()

    // Ephemeral encryption policy: ALWAYS defaults to true on every launch (never persisted OFF!)
    private var encryptionEnabled = true
    private var allowAutoSyncRetry = true
    private var pendingQrFingerprint: String? = null
    private var pendingQrToken: String? = null

    private var gyroSensor: Sensor? = null
    private var gyroActive = false
    private var lastGyroTs = 0L
    private var gyroPanDegX = 0f
    private var gyroPanDegY = 0f

    private var encoder: H264Encoder? = null
    private var currentProfile: CameraCapabilityProfile? = null

    private val mainHandler = Handler(Looper.getMainLooper())
    private val sentFrameCounter = AtomicInteger(0)
    private var telemetryTickCount = 0

    private var isStreaming = false
    private var cameraPreempted = false
    private var drawerExpanded = true
    private var activeDrawerTab = 0 // 0 = Link, 1 = Video
    private var hudHidden = false
    private var zoomDialOpen = false
    private var minimapIsLive = false

    private var selectedWidth = 1920
    private var selectedHeight = 1080
    private var selectedFps = 30
    private var selectedBitrateKbps = 6000
    private var activeBitrateKbps = 6000
    private var bitrateMode = "auto" // "auto" | "manual"
    private var transportMode = "auto" // "auto" | "udp" | "tcp"
    private var codecMode = "auto" // "auto" | "manual"
    private var selectedCodec = "h264" // "h264" | "hevc" | "av1"
    private val rejectedCodecs = mutableSetOf<String>()
    private var rotationMode = "auto" // "auto" | "manual"
    private var manualRotationDeg = 0
    private var manualUiRotate = false
    private var currentUiIconAngle = 0f
    private var currentDisplayRotationDeg = 0

    // Keyboard orientation follow & cutout-safe inset state
    private var keyboardEditingActive = false
    private var keyboardChromeHidden = false
    private var imeWasShownDuringEdit = false
    private var isImeCurrentlyVisible = false
    private var pendingShowImeTarget: EditText? = null
    private var currentImeBottomPx = 0
    private var currentCutout = ScreenLayoutMath.InsetsI()
    private var currentStageRect = ScreenLayoutMath.RectI(0, 0, 0, 0)
    private var lastStatusVisualRect: ScreenLayoutMath.RectI? = null
    private var safeTopInsetPx = 0
    private var safeBottomInsetPx = 0
    private var safeLeftInsetPx = 0
    private var safeRightInsetPx = 0

    private var lastZoomSyncMs = 0L
    private var lastWideSnapshotMs = 0L
    private var prePeekZoom: Float = 1.0f
    private var minimapPositionApplied = false

    private var savedBrightness = WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE

    private val zoomChipViews = mutableListOf<TextView>()

    private val autoCollapseDialRunnable = Runnable {
        if (zoomDialOpen) {
            setZoomDialOpen(false)
        }
    }

    private val imeDismissRestoreRunnable = Runnable {
        if (UiOrientationPolicy.shouldExitKeyboardOnImeHidden(
                keyboardEditingActive = keyboardEditingActive,
                imeWasShownDuringEdit = imeWasShownDuringEdit,
                isImeCurrentlyVisible = isImeCurrentlyVisible,
            )
        ) {
            exitKeyboardEditingMode(hideIme = false)
        }
    }

    private val displayListener = object : DisplayManager.DisplayListener {
        override fun onDisplayAdded(displayId: Int) {}
        override fun onDisplayRemoved(displayId: Int) {}
        override fun onDisplayChanged(displayId: Int) {
            val nextRot = readCurrentDisplayRotationDeg()
            if (nextRot != currentDisplayRotationDeg) {
                currentDisplayRotationDeg = nextRot
                syncPreviewAspectForDisplayRotation()
                syncKeyboardEditChromeVisibility()
                applyCurrentUiRotation(immediate = true)
                updateAdaptiveLayoutGeometry()
                applyImmersiveSystemBars()
            }
        }
    }

    private val gyroListener = object : SensorEventListener {
        override fun onSensorChanged(event: SensorEvent) {
            if (!gyroActive || minimapIsLive || binding.zoomMinimap.visibility != View.VISIBLE) return
            val ts = event.timestamp
            if (lastGyroTs == 0L) {
                lastGyroTs = ts
                return
            }
            val dt = (ts - lastGyroTs) * 1e-9f
            lastGyroTs = ts
            if (dt <= 0f || dt > 0.25f) return

            val wx = event.values[0]
            val wy = event.values[1]
            gyroPanDegX -= Math.toDegrees((wy * dt).toDouble()).toFloat()
            gyroPanDegY -= Math.toDegrees((wx * dt).toDouble()).toFloat()

            val profile = currentProfile
            val portraitFovW = (profile?.fovVerticalDeg ?: 40f).coerceAtLeast(20f)
            val portraitFovH = (profile?.fovHorizontalDeg ?: 65f).coerceAtLeast(30f)
            binding.zoomMinimap.setGyroPanOffset(
                gyroPanDegX / portraitFovW,
                gyroPanDegY / portraitFovH,
            )
        }

        override fun onAccuracyChanged(sensor: Sensor?, accuracy: Int) {}
    }

    private val telemetryRunnable = object : Runnable {
        override fun run() {
            if (isStreaming) {
                val fps = sentFrameCounter.getAndSet(0) / 1.5
                if (bitrateMode == "auto" && !cameraPreempted) {
                    val nextKbps = abrController.onMetrics(
                        rttMs = streamClient.latestRttMs,
                        lossPct = streamClient.latestLossPct,
                        queueFillRatio = streamClient.queueFillRatio,
                        nowMs = System.currentTimeMillis(),
                    )
                    if (nextKbps != null) {
                        activeBitrateKbps = nextKbps
                        encoder?.updateBitrateBps(nextKbps * 1000)
                    }
                }
                val brStr = String.format("%.1fM", activeBitrateKbps / 1000.0)
                binding.tvTelemetry.text = if (cameraPreempted) {
                    getString(R.string.status_standby)
                } else {
                    String.format("%.1f FPS · %s", fps, brStr)
                }
                binding.tvTelemetry.visibility = View.VISIBLE
                positionStatusPillForOrientation(currentUiIconAngle)
                pushStatusToPc(fps)
                telemetryTickCount += 1
                if (telemetryTickCount % 3 == 1) {
                    Log.i(
                        "VCamField",
                        "TX res=${selectedWidth}x${selectedHeight}@${selectedFps}fps actualFps=${String.format("%.1f", fps)} " +
                            "codec=$selectedCodec($codecMode) br=${activeBitrateKbps}kbps transport=${streamClient.activeTransport} " +
                            "rtt=${streamClient.latestRttMs}ms loss=${String.format("%.1f", streamClient.latestLossPct)}% " +
                            "preempted=$cameraPreempted",
                    )
                }
                mainHandler.postDelayed(this, 1500L)
            }
        }
    }

    private val cameraPermLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { granted ->
        if (granted) {
            attachTextureIfReady()
        } else {
            Toast.makeText(this, R.string.perm_camera_required, Toast.LENGTH_LONG).show()
        }
    }

    private val qrScanLauncher = registerForActivityResult(ScanContract()) { result ->
        val raw = result.contents ?: return@registerForActivityResult
        val target = VcamProtocol.parseConnectTarget(raw)
        if (target == null) {
            Toast.makeText(this, getString(R.string.toast_qr_invalid, raw), Toast.LENGTH_SHORT).show()
            return@registerForActivityResult
        }
        binding.etHost.setText(target.host)
        binding.etPort.setText(target.port.toString())
        binding.etPairingCode.setText("")
        prefs.host = target.host
        prefs.port = target.port
        encryptionEnabled = target.encrypted
        updateEncryptionToggleUi()
        pendingQrFingerprint = if (target.encrypted) target.fingerprint.ifEmpty { null } else null
        pendingQrToken = if (target.encrypted) target.token.ifEmpty { null } else null
        if (!target.encrypted) {
            Toast.makeText(this, R.string.toast_sync_plain_qr, Toast.LENGTH_LONG).show()
        } else {
            Toast.makeText(this, getString(R.string.toast_qr_filled, target.host, target.port), Toast.LENGTH_SHORT).show()
        }
        mainHandler.postDelayed({ startStreaming() }, 250L)
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        WindowCompat.setDecorFitsSystemWindows(window, false)
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)

        binding = ActivityMainBinding.inflate(layoutInflater)
        setContentView(binding.root)
        applyImmersiveSystemBars()

        prefs = PrefsRepository(this)
        val identityDir = File(filesDir, "vcam_identity")
        val devLabel = "${Build.MANUFACTURER} ${Build.MODEL}".trim().ifEmpty { "FrameVCam Android" }
        clientIdentity = ClientCertGenerator.loadOrCreate(identityDir, devLabel)
        trustedHostStore = TrustedHostStore(File(identityDir, "trusted_hosts.json"))
        sensorManager = getSystemService(Context.SENSOR_SERVICE) as SensorManager
        displayManager = getSystemService(Context.DISPLAY_SERVICE) as DisplayManager
        gyroSensor = sensorManager.getDefaultSensor(Sensor.TYPE_GYROSCOPE)
        currentDisplayRotationDeg = readCurrentDisplayRotationDeg()

        selectedWidth = prefs.streamWidth
        selectedHeight = prefs.streamHeight
        selectedFps = prefs.streamFps
        selectedBitrateKbps = CameraCapabilities.clampBitrateKbps(prefs.streamBitrateKbps)
        activeBitrateKbps = selectedBitrateKbps
        bitrateMode = prefs.bitrateMode
        transportMode = prefs.transportMode
        codecMode = prefs.codecMode
        selectedCodec = prefs.preferredCodec
        rotationMode = prefs.rotationMode
        manualRotationDeg = prefs.manualRotationDeg
        manualUiRotate = prefs.manualUiRotate

        abrController.configureBounds(
            minKbps = (selectedBitrateKbps / 4).coerceIn(800, 4000),
            maxKbps = selectedBitrateKbps,
            resetCurrent = true,
        )

        binding.etHost.setText(prefs.host)
        binding.etPort.setText(prefs.port.toString())

        // Debug-only field-test intent extras (ignored in non-debuggable builds)
        val isDebuggable = (applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) != 0
        if (isDebuggable && intent != null) {
            val extraHost = intent.getStringExtra("vcam_host")?.trim().orEmpty()
            val extraPort = intent.getIntExtra("vcam_port", 0)
            if (extraHost.isNotEmpty()) {
                binding.etHost.setText(extraHost)
                prefs.host = extraHost
            }
            if (extraPort in 1..65535) {
                binding.etPort.setText(extraPort.toString())
                prefs.port = extraPort
            }
            if (intent.getBooleanExtra("vcam_auto_start", false)) {
                Log.i("VCamField", "Debug intent auto-start scheduled -> ${binding.etHost.text}:${binding.etPort.text}")
                mainHandler.postDelayed({
                    if (!isStreaming && hasCameraPermission()) {
                        startStreaming()
                    }
                }, 1500L)
            }
        }

        cameraEngine = Camera2StreamEngine(
            context = this,
            onCapabilitiesReady = { profile, _ ->
                runOnUiThread { onCameraCapabilitiesReady(profile) }
            },
            onPreviewSizeChanged = { chosenSize ->
                runOnUiThread {
                    binding.previewSurface.setSensorOrientation(cameraEngine.sensorOrientation)
                    binding.previewSurface.setDisplayRotation(currentDisplayRotationDeg)
                    binding.previewSurface.setBufferSize(chosenSize.width, chosenSize.height)
                }
            },
            onMinimapModeChanged = { liveAvailable, bufSize ->
                runOnUiThread {
                    minimapIsLive = liveAvailable
                    binding.zoomMinimap.setLiveMode(liveAvailable, bufSize)
                    updateGyroTrackingState()
                }
            },
            onCameraError = { err ->
                runOnUiThread { Toast.makeText(this, err, Toast.LENGTH_SHORT).show() }
            },
            onCameraPreempted = { reason ->
                runOnUiThread { handleCameraPreempted(reason) }
            },
            onCameraRecovered = {
                runOnUiThread { handleCameraRecovered() }
            },
            onHighSpeedFallback = { fallbackFps, cameraReopening ->
                runOnUiThread {
                    currentProfile = cameraEngine.capabilities ?: currentProfile?.withoutHighSpeed()
                    selectedFps = fallbackFps
                    prefs.streamFps = fallbackFps
                    currentProfile?.let { rebuildSettingsPills(it) }
                    updateSpecPillText()
                    Toast.makeText(
                        this,
                        getString(R.string.toast_high_speed_fallback, fallbackFps),
                        Toast.LENGTH_LONG,
                    ).show()
                    if (isStreaming && !cameraPreempted && !cameraReopening) {
                        hotReconfigureStream(selectedWidth, selectedHeight, fallbackFps, activeBitrateKbps)
                    } else if (isStreaming) {
                        pushStatusToPc(0.0)
                    }
                }
            },
        )
        cameraEngine.setBackCamera(prefs.useBackCamera)
        cameraEngine.desiredStreamWidth = selectedWidth
        cameraEngine.desiredStreamHeight = selectedHeight
        cameraEngine.targetFps = selectedFps

        streamClient = StreamClient(
            onConnected = { runOnUiThread { onStreamConnected() } },
            onDisconnected = { reason -> runOnUiThread { onStreamDisconnected(reason) } },
            onControlCommand = { cmd, json -> runOnUiThread { handlePcControlCommand(cmd, json) } },
            onLinkMetrics = { rttMs, lossPct -> runOnUiThread { updateLinkMetricsUi(rttMs, lossPct) } },
            onTransportChanged = { _ ->
                runOnUiThread {
                    updateSpecPillText()
                    if (isStreaming) pushStatusToPc(0.0)
                }
            },
            onPendingApproval = { sas -> runOnUiThread { showPendingApprovalUi(sas) } },
            onSecurityStateChanged = { info -> runOnUiThread { updateSecurityStatusUi(info) } },
            onEncryptionSyncRequested = { targetEnc, needsConfirm, _ ->
                runOnUiThread { handleEncryptionSyncRequested(targetEnc, needsConfirm) }
            },
            connectivityManager = getSystemService(ConnectivityManager::class.java),
        )
        streamClient.setTransportMode(transportMode)

        orientationTracker = DeviceOrientationTracker(this) { _ ->
            runOnUiThread { applyCurrentUiRotation() }
        }

        setupWindowInsets()
        setupListeners()
        setupMinimap()
        setupTextureView()
        selectDrawerTab(0)
        setStatusUi(getString(R.string.status_idle), R.color.vcam_text_muted)
        updateEncryptionToggleUi()
        updateRotationModeUi()
        updateSpecPillText()
        setDrawerExpanded(true)
        ensureCameraPermission()
    }

    override fun onResume() {
        super.onResume()
        applyImmersiveSystemBars()
        displayManager.registerDisplayListener(displayListener, mainHandler)
        orientationTracker.enable()
        updateGyroTrackingState()
        if (cameraPreempted && hasCameraPermission()) {
            cameraEngine.reacquireCamera()
        }
    }

    override fun onPause() {
        super.onPause()
        displayManager.unregisterDisplayListener(displayListener)
        orientationTracker.disable()
        stopGyroTracking()
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus) {
            applyImmersiveSystemBars()
        }
    }

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        currentDisplayRotationDeg = readCurrentDisplayRotationDeg()
        syncPreviewAspectForDisplayRotation()
        syncKeyboardEditChromeVisibility()
        applyCurrentUiRotation(immediate = true)
        updateAdaptiveLayoutGeometry()
        applyImmersiveSystemBars()

        if (keyboardEditingActive) {
            val target = pendingShowImeTarget
                ?: (if (binding.etPort.hasFocus()) binding.etPort else binding.etHost)
            pendingShowImeTarget = null
            target.postDelayed(
                {
                    if (keyboardEditingActive && drawerExpanded) {
                        target.requestFocus()
                        showSoftKeyboard(target)
                    }
                },
                70L,
            )
        }
    }

    // ------------------------------------------------------------------ Permanent Immersive System Bars
    private fun applyImmersiveSystemBars() {
        val controller = WindowCompat.getInsetsController(window, window.decorView)
        controller.systemBarsBehavior =
            WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
        controller.hide(WindowInsetsCompat.Type.systemBars())
    }

    private fun readCurrentDisplayRotationDeg(): Int {
        val rot = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            display?.rotation ?: Surface.ROTATION_0
        } else {
            @Suppress("DEPRECATION")
            windowManager.defaultDisplay?.rotation ?: Surface.ROTATION_0
        }
        return UiOrientationPolicy.surfaceRotationToDegrees(rot)
    }

    private fun syncPreviewAspectForDisplayRotation() {
        binding.previewSurface.setDisplayRotation(currentDisplayRotationDeg)
        if (UiOrientationPolicy.isLandscapeDisplayRotation(currentDisplayRotationDeg)) {
            binding.previewSurface.setAspectRatio(selectedWidth, selectedHeight)
        } else {
            binding.previewSurface.setAspectRatio(selectedHeight, selectedWidth)
        }
        updateAdaptiveLayoutGeometry()
    }

    // ------------------------------------------------------------------ Keyboard Orientation Follow
    private fun syncKeyboardEditChromeVisibility() {
        val hideForKb = UiOrientationPolicy.shouldHideChromeForKeyboard(
            keyboardEditingActive = keyboardEditingActive,
            displayRotationDeg = currentDisplayRotationDeg,
        )
        if (hideForKb) {
            keyboardChromeHidden = true
            binding.topBar.visibility = View.GONE
            binding.statusPill.visibility = View.GONE
            binding.bottomHudContainer.visibility = View.GONE
            binding.btnRestoreHud.visibility = View.GONE
            binding.zoomMinimap.visibility = View.GONE
        } else if (keyboardChromeHidden) {
            keyboardChromeHidden = false
            if (!hudHidden) {
                binding.topBar.visibility = View.VISIBLE
                binding.topBar.alpha = 1f
                binding.bottomHudContainer.visibility = View.VISIBLE
                binding.bottomHudContainer.alpha = 1f
                binding.statusPill.visibility = if (drawerExpanded) View.GONE else View.VISIBLE
                binding.statusPill.alpha = 1f
                binding.btnRestoreHud.visibility = View.GONE
            } else {
                binding.btnRestoreHud.visibility = View.VISIBLE
                binding.btnRestoreHud.alpha = 0.65f
            }
            updateMinimapVisibility(cameraEngine.currentZoom)
            binding.rootContainer.post { updateAdaptiveLayoutGeometry() }
        }
    }

    private fun enterKeyboardEditingMode(target: EditText) {
        if (isStreaming) return
        mainHandler.removeCallbacks(imeDismissRestoreRunnable)
        keyboardEditingActive = true
        val desired = UiOrientationPolicy.resolveRequestedOrientation(
            isStreaming = isStreaming,
            keyboardEditingActive = true,
            shouldRotateUi = shouldRotateUi(),
            deviceTiltDeg = orientationTracker.deviceTiltDeg,
        )
        if (requestedOrientation != desired) {
            imeWasShownDuringEdit = false
            pendingShowImeTarget = target
            hideSoftKeyboard()
            requestedOrientation = desired
        } else {
            syncKeyboardEditChromeVisibility()
            updateAdaptiveLayoutGeometry()
        }
    }

    private fun syncActivityOrientationForKeyboard() {
        val desired = UiOrientationPolicy.resolveRequestedOrientation(
            isStreaming = isStreaming,
            keyboardEditingActive = keyboardEditingActive,
            shouldRotateUi = shouldRotateUi(),
            deviceTiltDeg = orientationTracker.deviceTiltDeg,
        )
        if (requestedOrientation != desired) {
            if (keyboardEditingActive) {
                pendingShowImeTarget = if (binding.etPort.hasFocus()) binding.etPort else binding.etHost
            }
            requestedOrientation = desired
        }
    }

    private fun exitKeyboardEditingMode(hideIme: Boolean) {
        mainHandler.removeCallbacks(imeDismissRestoreRunnable)
        val wasActive = keyboardEditingActive
        keyboardEditingActive = false
        imeWasShownDuringEdit = false
        pendingShowImeTarget = null

        if (binding.etHost.hasFocus()) binding.etHost.clearFocus()
        if (binding.etPort.hasFocus()) binding.etPort.clearFocus()
        if (binding.etPairingCode.hasFocus()) binding.etPairingCode.clearFocus()
        if (hideIme) {
            hideSoftKeyboard()
        }
        syncKeyboardEditChromeVisibility()
        if (requestedOrientation != ActivityInfo.SCREEN_ORIENTATION_PORTRAIT) {
            requestedOrientation = ActivityInfo.SCREEN_ORIENTATION_PORTRAIT
        } else if (wasActive) {
            applyCurrentUiRotation(immediate = true)
            updateAdaptiveLayoutGeometry()
        }
        mainHandler.post { applyImmersiveSystemBars() }
    }

    private fun showSoftKeyboard(view: View) {
        val imm = getSystemService(Context.INPUT_METHOD_SERVICE) as? InputMethodManager
        imm?.showSoftInput(view, InputMethodManager.SHOW_IMPLICIT)
    }

    private fun hideSoftKeyboard() {
        val imm = getSystemService(Context.INPUT_METHOD_SERVICE) as? InputMethodManager
        imm?.hideSoftInputFromWindow(binding.root.windowToken, 0)
    }

    // ------------------------------------------------------------------ Collapsible App HUD (Clean Viewfinder)
    private fun setHudHidden(hidden: Boolean) {
        if (hidden == hudHidden) return
        hudHidden = hidden
        if (hidden) {
            if (drawerExpanded) setDrawerExpanded(false)
            if (zoomDialOpen) setZoomDialOpen(false)
            animateFadeOut(binding.topBar)
            animateFadeOut(binding.statusPill)
            animateFadeOut(binding.bottomHudContainer)
            binding.btnRestoreHud.visibility = View.VISIBLE
            binding.btnRestoreHud.alpha = 0f
            binding.btnRestoreHud.post { positionRestoreHudChip(currentUiIconAngle) }
            binding.btnRestoreHud.animate().alpha(0.65f).setDuration(180L).start()
        } else {
            animateFadeOut(binding.btnRestoreHud)
            animateFadeIn(binding.topBar)
            animateFadeIn(binding.bottomHudContainer)
            if (!drawerExpanded && !keyboardChromeHidden) {
                animateFadeIn(binding.statusPill)
                binding.statusPill.post { positionStatusPillForOrientation(currentUiIconAngle) }
            }
        }
        updateMinimapVisibility(cameraEngine.currentZoom)
    }

    private fun animateFadeOut(view: View) {
        view.animate().cancel()
        if (view.visibility != View.VISIBLE) return
        view.animate().alpha(0f).setDuration(160L).withEndAction {
            view.visibility = View.GONE
            view.alpha = 1f
        }.start()
    }

    private fun animateFadeIn(view: View) {
        view.animate().cancel()
        view.alpha = 0f
        view.visibility = View.VISIBLE
        view.animate().alpha(1f).setDuration(180L).start()
    }

    private fun positionRestoreHudChip(targetUiAngle: Float, immediate: Boolean = false) {
        val dp = resources.displayMetrics.density
        val pw = binding.btnRestoreHud.width.toFloat()
        val ph = binding.btnRestoreHud.height.toFloat()
        val rootW = binding.rootContainer.width.toFloat()
        val rootH = binding.rootContainer.height.toFloat()
        if (pw <= 0f || ph <= 0f || rootW <= 0f || rootH <= 0f) return

        val m = 10f * dp
        val deg = ((targetUiAngle.toInt() % 360) + 360) % 360
        val tx: Float
        val ty: Float
        when (deg) {
            90 -> {
                tx = rootW - safeRightInsetPx.coerceAtLeast(m.toInt()) - (pw + ph) * 0.5f
                ty = safeTopInsetPx + (pw - ph) * 0.5f
            }
            270 -> {
                tx = safeLeftInsetPx.coerceAtLeast(m.toInt()) + (ph - pw) * 0.5f
                ty = rootH - safeBottomInsetPx - (pw + ph) * 0.5f
            }
            180 -> {
                tx = rootW - safeRightInsetPx - pw
                ty = rootH - safeBottomInsetPx - ph
            }
            else -> {
                tx = safeLeftInsetPx.toFloat().coerceAtLeast(m)
                ty = safeTopInsetPx.toFloat().coerceAtLeast(m)
            }
        }
        binding.btnRestoreHud.pivotX = pw * 0.5f
        binding.btnRestoreHud.pivotY = ph * 0.5f
        binding.btnRestoreHud.translationX = tx
        binding.btnRestoreHud.translationY = ty
        animateShortestRotation(binding.btnRestoreHud, deg.toFloat(), immediate)
    }

    // ------------------------------------------------------------------ Camera Preemption Recovery
    private fun handleCameraPreempted(reason: String) {
        cameraPreempted = true
        val oldEnc = encoder
        encoder = null
        oldEnc?.stop()

        binding.cameraPreemptedOverlay.visibility = View.VISIBLE
        binding.tvPreemptedTitle.text = reason
        binding.tvPreemptedAction.text = getString(R.string.preempted_action)
        binding.preemptedCard.rotation = currentUiIconAngle

        if (isStreaming) {
            setStatusUi(getString(R.string.status_preempted), R.color.vcam_warn)
            binding.tvTelemetry.text = getString(R.string.status_standby)
            binding.tvTelemetry.visibility = View.VISIBLE
            pushStatusToPc(0.0)
        }
    }

    private fun handleCameraRecovered() {
        cameraPreempted = false
        binding.cameraPreemptedOverlay.visibility = View.GONE
        if (isStreaming) {
            setStatusUi(getString(R.string.status_streaming), R.color.vcam_success)
            hotReconfigureStream(selectedWidth, selectedHeight, selectedFps, activeBitrateKbps)
        }
    }

    private fun triggerReacquireCamera() {
        if (!hasCameraPermission()) {
            ensureCameraPermission()
            return
        }
        binding.tvPreemptedAction.text = getString(R.string.preempted_reacquiring)
        cameraEngine.reacquireCamera()
    }

    // ------------------------------------------------------------------ Capabilities & Pill Builders
    private fun onCameraCapabilitiesReady(profile: CameraCapabilityProfile) {
        currentProfile = profile

        val matchedRes = profile.resolutions.firstOrNull {
            it.width == selectedWidth && it.height == selectedHeight
        } ?: profile.resolutions.firstOrNull { it.width == 1920 && it.height == 1080 }
            ?: profile.resolutions.firstOrNull { it.width == 1280 && it.height == 720 }
            ?: profile.resolutions.first()

        val specAdjusted = (selectedWidth != matchedRes.width || selectedHeight != matchedRes.height)
        selectedWidth = matchedRes.width
        selectedHeight = matchedRes.height

        val validFpsForRes = profile.fpsForResolution(selectedWidth, selectedHeight)
        if (selectedFps !in validFpsForRes) {
            selectedFps = validFpsForRes.firstOrNull { it == 30 } ?: validFpsForRes.last()
        }
        if (selectedBitrateKbps !in profile.bitrateKbpsOptions) {
            selectedBitrateKbps = CameraCapabilities.recommendedBitrateKbps(selectedWidth, selectedHeight, selectedFps)
        }
        activeBitrateKbps = selectedBitrateKbps
        abrController.configureBounds(
            minKbps = (selectedBitrateKbps / 4).coerceIn(800, 4000),
            maxKbps = selectedBitrateKbps,
            resetCurrent = true,
        )

        binding.previewSurface.setSensorOrientation(cameraEngine.sensorOrientation)
        syncPreviewAspectForDisplayRotation()
        binding.zoomArcDial.configure(profile.zoomMin, profile.zoomMax, cameraEngine.currentZoom)

        rebuildSettingsPills(profile)
        rebuildZoomCapsule(profile)
        updateMinimapVisibility(cameraEngine.currentZoom)
        updateTorchUi()
        updateSpecPillText()

        if (isStreaming && !cameraPreempted) {
            hotReconfigureStream(selectedWidth, selectedHeight, selectedFps, activeBitrateKbps)
        } else if (specAdjusted) {
            cameraEngine.reconfigureStreaming(selectedWidth, selectedHeight, selectedFps, null)
        }
    }

    private fun rebuildSettingsPills(profile: CameraCapabilityProfile) {
        binding.llResPills.clearPills()
        for (res in profile.resolutions) {
            val active = (res.width == selectedWidth && res.height == selectedHeight)
            val pill = makePillButton(res.label, active) {
                if (selectedWidth == res.width && selectedHeight == res.height) return@makePillButton
                val allowedFps = profile.fpsForResolution(res.width, res.height)
                val safeFps = if (selectedFps in allowedFps) {
                    selectedFps
                } else {
                    allowedFps.filter { it <= selectedFps }.maxOrNull() ?: allowedFps.last()
                }
                val nextBr = CameraCapabilities.resolveBitrateOnSpecChange(
                    bitrateMode = bitrateMode,
                    currentBitrateKbps = selectedBitrateKbps,
                    width = res.width,
                    height = res.height,
                    fps = safeFps,
                )
                applyStreamSpecSelection(res.width, res.height, safeFps, nextBr)
            }
            binding.llResPills.addPill(pill)
        }

        binding.llFpsPills.clearPills()
        for (fps in profile.fpsForResolution(selectedWidth, selectedHeight)) {
            val active = (fps == selectedFps)
            val pill = makePillButton("$fps FPS", active) {
                if (selectedFps == fps) return@makePillButton
                val nextBr = CameraCapabilities.resolveBitrateOnSpecChange(
                    bitrateMode = bitrateMode,
                    currentBitrateKbps = selectedBitrateKbps,
                    width = selectedWidth,
                    height = selectedHeight,
                    fps = fps,
                )
                applyStreamSpecSelection(selectedWidth, selectedHeight, fps, nextBr)
            }
            binding.llFpsPills.addPill(pill)
        }

        rebuildBitratePills(profile)
        rebuildTransportPills()
        rebuildCodecPills(profile)
        rebuildRotationPills()
    }

    private fun rebuildCodecPills(profile: CameraCapabilityProfile) {
        binding.llCodecPills.clearPills()
        binding.llCodecPills.addPill(
            makePillButton(getString(R.string.codec_auto), codecMode == "auto") {
                setCodecSelection("auto", selectedCodec)
            },
        )
        for (c in profile.codecs) {
            if (!c.hwEncode || c.name in rejectedCodecs) continue
            val label = when (c.name) {
                "hevc" -> "H.265"
                "av1" -> "AV1"
                else -> "H.264"
            }
            val active = (codecMode == "manual" && selectedCodec == c.name)
            binding.llCodecPills.addPill(
                makePillButton(label, active) {
                    setCodecSelection("manual", c.name)
                },
            )
        }
    }

    private fun rebuildBitratePills(profile: CameraCapabilityProfile) {
        binding.llBitratePills.clearPills()
        binding.llBitratePills.addPill(
            makePillButton(getString(R.string.bitrate_auto), bitrateMode == "auto") {
                setBitrateMode("auto", selectedBitrateKbps)
            },
        )
        for (br in profile.bitrateKbpsOptions) {
            val active = (bitrateMode == "manual" && br == selectedBitrateKbps)
            val label = if (br % 1000 == 0) "${br / 1000}M" else String.format("%.1fM", br / 1000.0)
            val pill = makePillButton(label, active) {
                setBitrateMode("manual", br)
            }
            binding.llBitratePills.addPill(pill)
        }
    }

    private fun rebuildTransportPills() {
        binding.llTransportPills.clearPills()
        val items = listOf(
            "auto" to getString(R.string.transport_auto),
            "udp" to getString(R.string.transport_udp),
            "tcp" to getString(R.string.transport_tcp),
        )
        for ((mode, label) in items) {
            binding.llTransportPills.addPill(
                makePillButton(label, transportMode == mode) {
                    setTransportMode(mode)
                },
            )
        }
    }

    private fun rebuildRotationPills() {
        binding.llRotationPills.clearPills()
        binding.llRotationPills.addPill(
            makePillButton(getString(R.string.rot_auto), rotationMode == "auto") {
                setRotationMode("auto", manualRotationDeg)
            },
        )
        binding.llRotationPills.addPill(
            makePillButton(getString(R.string.rot_manual), rotationMode == "manual") {
                setRotationMode("manual", effectiveStreamRotation())
            },
        )
        if (rotationMode == "manual") {
            binding.llRotationPills.addPill(
                makePillButton(
                    getString(if (manualUiRotate) R.string.rot_manual_ui_follow else R.string.rot_manual_ui_lock),
                    manualUiRotate,
                ) {
                    manualUiRotate = !manualUiRotate
                    prefs.manualUiRotate = manualUiRotate
                    rebuildRotationPills()
                    applyCurrentUiRotation()
                },
            )
            for (deg in listOf(0, 90, 180, 270)) {
                binding.llRotationPills.addPill(
                    makePillButton("${deg}°", manualRotationDeg == deg) {
                        setRotationMode("manual", deg)
                    },
                )
            }
        }
    }

    private fun makePillButton(text: String, selected: Boolean, onClick: () -> Unit): TextView {
        val dp = resources.displayMetrics.density
        return TextView(this).apply {
            this.text = text
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setTextColor(
                ContextCompat.getColor(
                    this@MainActivity,
                    if (selected) R.color.vcam_white else R.color.vcam_text_secondary,
                ),
            )
            setBackgroundResource(if (selected) R.drawable.bg_pill_selected else R.drawable.bg_pill_unselected)
            setPadding((12 * dp).toInt(), (6 * dp).toInt(), (12 * dp).toInt(), (6 * dp).toInt())
            gravity = Gravity.CENTER
            minHeight = (32 * dp).toInt()
            isClickable = true
            isFocusable = true
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply {
                marginEnd = (6 * dp).toInt()
            }
            setOnClickListener { onClick() }
        }
    }

    private fun selectDrawerTab(index: Int) {
        activeDrawerTab = if (index == 1) 1 else 0
        val isLink = activeDrawerTab == 0
        binding.tabLinkContent.visibility = if (isLink) View.VISIBLE else View.GONE
        binding.tabVideoContent.visibility = if (isLink) View.GONE else View.VISIBLE

        binding.tabBtnLink.setBackgroundResource(if (isLink) R.drawable.bg_tab_active else 0)
        binding.tabBtnLink.setTextColor(
            ContextCompat.getColor(this, if (isLink) R.color.vcam_white else R.color.vcam_text_secondary),
        )
        binding.tabBtnVideo.setBackgroundResource(if (isLink) 0 else R.drawable.bg_tab_active)
        binding.tabBtnVideo.setTextColor(
            ContextCompat.getColor(this, if (isLink) R.color.vcam_text_secondary else R.color.vcam_white),
        )
        binding.drawerScroll.scrollTo(0, 0)
        binding.drawerScroll.post {
            binding.llTransportPills.updateScrollHints()
            binding.llRotationPills.updateScrollHints()
            binding.llResPills.updateScrollHints()
            binding.llFpsPills.updateScrollHints()
            binding.llBitratePills.updateScrollHints()
            binding.llCodecPills.updateScrollHints()
        }
        if (!isLink && keyboardEditingActive) {
            exitKeyboardEditingMode(hideIme = true)
        }
    }

    // ------------------------------------------------------------------ Continuous Zoom & Minimap
    private fun rebuildZoomCapsule(profile: CameraCapabilityProfile) {
        binding.zoomCapsule.removeAllViews()
        zoomChipViews.clear()
        val dp = resources.displayMetrics.density
        val chipH = (30 * dp).toInt()
        val chipMinW = (32 * dp).toInt()

        for (preset in profile.zoomPresets) {
            val tv = TextView(this).apply {
                tag = preset
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                gravity = Gravity.CENTER
                minWidth = chipMinW
                setPadding((4 * dp).toInt(), 0, (4 * dp).toInt(), 0)
                rotation = currentUiIconAngle
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                    chipH,
                ).apply {
                    marginStart = (2 * dp).toInt()
                    marginEnd = (2 * dp).toInt()
                }
                setOnClickListener {
                    if (isSelectedZoom(preset)) {
                        setZoomDialOpen(!zoomDialOpen)
                    } else {
                        applyZoomFromUser(preset, isFinal = true)
                    }
                }
            }
            zoomChipViews.add(tv)
            binding.zoomCapsule.addView(tv)
        }
        refreshZoomCapsuleHighlight()
    }

    private fun isSelectedZoom(preset: Float): Boolean {
        val closest = zoomChipViews.minByOrNull { abs((it.tag as Float) - cameraEngine.currentZoom) }
        return closest != null && abs((closest.tag as Float) - preset) < 0.01f
    }

    private fun refreshZoomCapsuleHighlight() {
        val activeColor = ContextCompat.getColor(this, R.color.vcam_accent)
        val normalColor = ContextCompat.getColor(this, R.color.vcam_text_secondary)
        val cur = cameraEngine.currentZoom

        for (tv in zoomChipViews) {
            val preset = tv.tag as Float
            val selected = isSelectedZoom(preset)
            tv.text = if (selected) {
                ZoomArcDialView.formatZoomText(cur)
            } else {
                formatShortPreset(preset)
            }
            tv.setTextColor(if (selected) activeColor else normalColor)
            tv.setBackgroundResource(if (selected) R.drawable.bg_zoom_chip_active else 0)
        }
    }

    private fun formatShortPreset(value: Float): String {
        return if (abs(value - value.toInt()) < 0.05f) {
            value.toInt().toString()
        } else {
            String.format("%.1f", value)
        }
    }

    private fun setZoomDialOpen(open: Boolean) {
        if (open && cameraEngine.zoomMax <= cameraEngine.zoomMin + 0.05f) return
        mainHandler.removeCallbacks(autoCollapseDialRunnable)
        zoomDialOpen = open
        binding.zoomArcDial.visibility = if (open) View.VISIBLE else View.GONE
        binding.zoomCapsule.visibility = if (open) View.GONE else View.VISIBLE
        if (open) {
            binding.zoomArcDial.setZoom(cameraEngine.currentZoom)
            if (drawerExpanded) setDrawerExpanded(false)
            mainHandler.postDelayed(autoCollapseDialRunnable, 3000L)
        }
    }

    private fun applyZoomFromUser(ratio: Float, isFinal: Boolean) {
        if (zoomDialOpen) {
            mainHandler.removeCallbacks(autoCollapseDialRunnable)
            if (isFinal) {
                mainHandler.postDelayed(autoCollapseDialRunnable, 3000L)
            }
        }
        val prevZoom = cameraEngine.currentZoom
        if (prevZoom <= 1.6f && ratio > 1.6f) {
            captureWideReferenceSnapshot()
        }

        cameraEngine.setZoomRatio(ratio)
        binding.zoomArcDial.setZoom(cameraEngine.currentZoom)
        refreshZoomCapsuleHighlight()
        updateMinimapVisibility(cameraEngine.currentZoom)

        val now = System.currentTimeMillis()
        if (isStreaming && (isFinal || now - lastZoomSyncMs >= 80L)) {
            lastZoomSyncMs = now
            pushStatusToPc(0.0)
        }
    }

    private fun setupMinimap() {
        binding.zoomMinimap.onLiveTextureAvailable = { st ->
            if (binding.zoomMinimap.visibility == View.VISIBLE) {
                cameraEngine.setMinimapTexture(st)
            }
        }
        binding.zoomMinimap.onLiveTextureDestroyed = {
            cameraEngine.setMinimapTexture(null)
        }
        binding.zoomMinimap.onPositionChanged = { xf, yf ->
            prefs.minimapXFrac = xf
            prefs.minimapYFrac = yf
        }
        binding.zoomMinimap.onPeekWideChanged = { peeking ->
            if (peeking) {
                prePeekZoom = cameraEngine.currentZoom
                cameraEngine.setZoomRatio(1.0f)
            } else {
                captureWideReferenceSnapshot()
                cameraEngine.setZoomRatio(prePeekZoom)
                binding.zoomMinimap.setZoom(cameraEngine.currentZoom)
            }
        }
        binding.zoomMinimap.onDoubleTapReset = {
            refreshMinimapQuickReset()
        }
    }

    private fun refreshMinimapQuickReset() {
        val savedZoom = cameraEngine.currentZoom
        if (minimapIsLive) {
            gyroPanDegX = 0f
            gyroPanDegY = 0f
            binding.zoomMinimap.setGyroPanOffset(0f, 0f)
            binding.zoomMinimap.showRefreshedHint()
            return
        }
        cameraEngine.setZoomRatio(1.0f)
        mainHandler.postDelayed({
            captureWideReferenceSnapshot()
            cameraEngine.setZoomRatio(savedZoom)
            binding.zoomMinimap.setZoom(cameraEngine.currentZoom)
            binding.zoomMinimap.showRefreshedHint()
        }, 380L)
    }

    private fun restoreMinimapPositionIfSaved(safeBounds: ScreenLayoutMath.RectI) {
        val mw = binding.zoomMinimap.width
        val mh = binding.zoomMinimap.height
        if (mw <= 0 || mh <= 0) return

        val dp = resources.displayMetrics.density
        if (!minimapPositionApplied) {
            val xf = prefs.minimapXFrac
            val yf = prefs.minimapYFrac
            if (xf in 0f..1f && yf in 0f..1f) {
                val availW = (safeBounds.width - mw).coerceAtLeast(1)
                val availH = (safeBounds.height - mh).coerceAtLeast(1)
                binding.zoomMinimap.applySafePosition(
                    safeBounds.left + xf * availW,
                    safeBounds.top + yf * availH,
                    markCustom = true,
                )
            } else {
                val (dx, dy) = ScreenLayoutMath.computeDefaultMinimapOrigin(
                    safeBounds = safeBounds,
                    statusPillVisualRect = lastStatusVisualRect,
                    minimapW = mw,
                    minimapH = mh,
                    uiAngleDeg = currentUiIconAngle,
                    gapPx = (8 * dp).toInt(),
                )
                binding.zoomMinimap.applySafePosition(dx.toFloat(), dy.toFloat(), markCustom = false)
            }
            minimapPositionApplied = true
        } else if (!binding.zoomMinimap.hasCustomUserPosition) {
            val (dx, dy) = ScreenLayoutMath.computeDefaultMinimapOrigin(
                safeBounds = safeBounds,
                statusPillVisualRect = lastStatusVisualRect,
                minimapW = mw,
                minimapH = mh,
                uiAngleDeg = currentUiIconAngle,
                gapPx = (8 * dp).toInt(),
            )
            binding.zoomMinimap.applySafePosition(dx.toFloat(), dy.toFloat(), markCustom = false)
        } else {
            binding.zoomMinimap.clampCurrentPositionToSafeBounds()
        }
    }

    private fun updateMinimapVisibility(zoom: Float) {
        val hideForKb = UiOrientationPolicy.shouldHideChromeForKeyboard(keyboardEditingActive, currentDisplayRotationDeg)
        val suppressMinimap = hideForKb || drawerExpanded || hudHidden
        val shouldShow = !suppressMinimap && zoom >= 4.0f && cameraEngine.zoomMax >= 4.0f
        val shouldHide = suppressMinimap || zoom < 3.5f

        if (shouldShow) {
            if (binding.zoomMinimap.visibility != View.VISIBLE) {
                binding.zoomMinimap.visibility = View.VISIBLE
                binding.zoomMinimap.post { updateAdaptiveLayoutGeometry() }
                binding.zoomMinimap.getLiveSurfaceTexture()?.let { cameraEngine.setMinimapTexture(it) }
                updateGyroTrackingState()
            }
            binding.zoomMinimap.setZoom(zoom)
        } else if (shouldHide && binding.zoomMinimap.visibility == View.VISIBLE) {
            binding.zoomMinimap.visibility = View.GONE
            cameraEngine.setMinimapTexture(null)
            stopGyroTracking()
        }

        if (zoom <= 1.5f && System.currentTimeMillis() - lastWideSnapshotMs > 2000L) {
            captureWideReferenceSnapshot()
        }
    }

    private fun captureWideReferenceSnapshot() {
        if (!binding.previewSurface.isAvailable) return
        lastWideSnapshotMs = System.currentTimeMillis()
        try {
            val bmp = binding.previewSurface.getBitmap(180, 320) ?: return
            gyroPanDegX = 0f
            gyroPanDegY = 0f
            lastGyroTs = 0L
            binding.zoomMinimap.setReferenceBitmap(bmp)
        } catch (_: Exception) {
        }
    }

    private fun updateGyroTrackingState() {
        val needGyro = !minimapIsLive && binding.zoomMinimap.visibility == View.VISIBLE && gyroSensor != null
        if (needGyro && !gyroActive) {
            lastGyroTs = 0L
            sensorManager.registerListener(gyroListener, gyroSensor, SensorManager.SENSOR_DELAY_GAME)
            gyroActive = true
        } else if (!needGyro && gyroActive) {
            stopGyroTracking()
        }
    }

    private fun stopGyroTracking() {
        if (gyroActive) {
            sensorManager.unregisterListener(gyroListener)
            gyroActive = false
            lastGyroTs = 0L
        }
    }

    // ------------------------------------------------------------------ Cutout-Safe Edge & IME Insets
    private fun setupWindowInsets() {
        val dp = resources.displayMetrics.density
        ViewCompat.setOnApplyWindowInsetsListener(binding.root) { _, insets ->
            val cutout = insets.getInsets(WindowInsetsCompat.Type.displayCutout())
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars())
            val ime = insets.getInsets(WindowInsetsCompat.Type.ime())
            val imeVisible = insets.isVisible(WindowInsetsCompat.Type.ime())

            currentCutout = ScreenLayoutMath.InsetsI(cutout.left, cutout.top, cutout.right, cutout.bottom)
            isImeCurrentlyVisible = imeVisible
            currentImeBottomPx = if (imeVisible) ime.bottom else 0

            val transientBars = if (imeVisible) {
                ScreenLayoutMath.InsetsI(bars.left, 0, bars.right, 0)
            } else {
                ScreenLayoutMath.InsetsI()
            }
            val topPad = ScreenLayoutMath.computeTopBarSafePadding(currentCutout, transientBars, dp)
            val bottomEdge = UiOrientationPolicy.computeCutoutSafeInset(0, cutout.bottom, (14 * dp).toInt())

            safeTopInsetPx = topPad.top
            safeBottomInsetPx = bottomEdge
            safeLeftInsetPx = topPad.left
            safeRightInsetPx = topPad.right

            binding.topBar.setPadding(topPad.left, topPad.top, topPad.right, topPad.bottom)
            binding.bottomBar.setPadding(
                maxOf((32 * dp).toInt(), topPad.left + (12 * dp).toInt()),
                (4 * dp).toInt(),
                maxOf((32 * dp).toInt(), topPad.right + (12 * dp).toInt()),
                bottomEdge,
            )

            updateAdaptiveLayoutGeometry()
            positionRestoreHudChip(currentUiIconAngle)

            if (imeVisible) {
                mainHandler.removeCallbacks(imeDismissRestoreRunnable)
                if (keyboardEditingActive) {
                    imeWasShownDuringEdit = true
                }
            } else {
                if (keyboardEditingActive && imeWasShownDuringEdit) {
                    mainHandler.removeCallbacks(imeDismissRestoreRunnable)
                    mainHandler.postDelayed(imeDismissRestoreRunnable, 220L)
                }
                if (bars.top > 0 || bars.bottom > 0) {
                    mainHandler.post { applyImmersiveSystemBars() }
                }
            }
            insets
        }
    }

    /**
     * Recomputes all cutout-safe & anti-straddle geometry via ScreenLayoutMath:
     * viewfinderStage, drawerRotator, statusPill, and zoomMinimap safe drag/default bounds.
     */
    private fun updateAdaptiveLayoutGeometry(immediateRotation: Boolean = false) {
        val rootW = binding.rootContainer.width
        val rootH = binding.rootContainer.height
        if (rootW <= 0 || rootH <= 0) return

        val dp = resources.displayMetrics.density
        val topBarBottom = if (binding.topBar.height > 0) {
            binding.topBar.bottom
        } else {
            safeTopInsetPx + (48 * dp).toInt()
        }
        val bottomBarHeight = if (binding.bottomBar.height > 0) {
            binding.bottomBar.height
        } else {
            safeBottomInsetPx + (74 * dp).toInt()
        }
        val bottomBarTop = (rootH - bottomBarHeight).coerceAtLeast(topBarBottom + 1)

        val isNativeLand = UiOrientationPolicy.isLandscapeDisplayRotation(currentDisplayRotationDeg)
        val ratioW = if (isNativeLand) selectedWidth else selectedHeight
        val ratioH = if (isNativeLand) selectedHeight else selectedWidth

        val stage = ScreenLayoutMath.computeViewfinderStage(
            screenW = rootW,
            screenH = rootH,
            topBarBottom = topBarBottom,
            bottomBarTop = bottomBarTop,
            ratioW = ratioW,
            ratioH = ratioH,
        )
        currentStageRect = stage.rect

        val stageLp = binding.viewfinderStage.layoutParams as FrameLayout.LayoutParams
        if (stageLp.width != stage.rect.width ||
            stageLp.height != stage.rect.height ||
            stageLp.leftMargin != stage.rect.left ||
            stageLp.topMargin != stage.rect.top
        ) {
            stageLp.width = stage.rect.width
            stageLp.height = stage.rect.height
            stageLp.leftMargin = stage.rect.left
            stageLp.topMargin = stage.rect.top
            binding.viewfinderStage.layoutParams = stageLp
        }

        val bottomAvoidTop = if (!hudHidden && binding.bottomHudContainer.height > 0) {
            binding.bottomHudContainer.top
        } else {
            bottomBarTop
        }

        binding.drawerRotator.setLayoutMetrics(
            cutout = currentCutout,
            topBarBottom = topBarBottom,
            bottomClear = (rootH - bottomBarTop).coerceAtLeast(0),
            imeBottom = currentImeBottomPx,
            isImeVisible = isImeCurrentlyVisible || keyboardEditingActive,
        )

        positionStatusPillForOrientation(currentUiIconAngle, immediateRotation)

        val mw = binding.zoomMinimap.width.takeIf { it > 0 } ?: (96 * dp).toInt()
        val mh = binding.zoomMinimap.height.takeIf { it > 0 } ?: (170 * dp).toInt()
        val minimapBounds = ScreenLayoutMath.computeMinimapSafeBounds(
            screenW = rootW,
            screenH = rootH,
            stageRect = currentStageRect,
            topBarBottom = topBarBottom,
            bottomAvoidTop = bottomAvoidTop,
            cutout = currentCutout,
            minimapW = mw,
            minimapH = mh,
            marginPx = (8 * dp).toInt(),
        )
        binding.zoomMinimap.setSafeDragBounds(minimapBounds)
        if (binding.zoomMinimap.visibility == View.VISIBLE) {
            restoreMinimapPositionIfSaved(minimapBounds)
        }
    }

    // ------------------------------------------------------------------ Listeners & Gestures
    private fun setupListeners() {
        binding.btnStreamToggle.setOnClickListener {
            if (isStreaming || streamClient.isConnected) {
                stopStreaming(getString(R.string.status_disconnected_manual))
            } else {
                startStreaming()
            }
        }

        binding.btnDrawerToggle.setOnClickListener {
            setDrawerExpanded(!drawerExpanded)
        }

        binding.btnHideHud.setOnClickListener {
            setHudHidden(true)
        }

        binding.btnRestoreHud.setOnClickListener {
            setHudHidden(false)
        }

        binding.tabBtnLink.setOnClickListener { selectDrawerTab(0) }
        binding.tabBtnVideo.setOnClickListener { selectDrawerTab(1) }

        val focusListener = View.OnFocusChangeListener { v, hasFocus ->
            if (hasFocus && v is EditText) {
                enterKeyboardEditingMode(v)
            }
        }
        binding.etHost.onFocusChangeListener = focusListener
        binding.etPort.onFocusChangeListener = focusListener
        binding.etPairingCode.onFocusChangeListener = focusListener
        binding.etHost.setOnClickListener { enterKeyboardEditingMode(binding.etHost) }
        binding.etPort.setOnClickListener { enterKeyboardEditingMode(binding.etPort) }
        binding.etPairingCode.setOnClickListener { enterKeyboardEditingMode(binding.etPairingCode) }

        binding.etPairingCode.setOnEditorActionListener { _, actionId, _ ->
            if (actionId == EditorInfo.IME_ACTION_DONE) {
                exitKeyboardEditingMode(hideIme = true)
                true
            } else {
                false
            }
        }

        binding.btnToggleEncryption.setOnClickListener {
            if (isStreaming || streamClient.isConnected) return@setOnClickListener
            if (encryptionEnabled) {
                AlertDialog.Builder(this)
                    .setTitle(R.string.sec_warn_plain_title)
                    .setMessage(R.string.sec_warn_plain_body)
                    .setPositiveButton(R.string.btn_confirm_plain) { _, _ ->
                        encryptionEnabled = false
                        updateEncryptionToggleUi()
                    }
                    .setNegativeButton(R.string.btn_cancel, null)
                    .show()
            } else {
                encryptionEnabled = true
                updateEncryptionToggleUi()
            }
        }

        binding.btnCancelApproval.setOnClickListener {
            stopStreaming(getString(R.string.status_disconnected_manual))
        }

        binding.etPort.setOnEditorActionListener { _, actionId, _ ->
            if (actionId == EditorInfo.IME_ACTION_DONE) {
                val host = binding.etHost.text.toString().trim()
                val port = binding.etPort.text.toString().trim().toIntOrNull()
                if (host.isNotEmpty()) prefs.host = host
                if (port != null && port in 1..65535) prefs.port = port
                exitKeyboardEditingMode(hideIme = true)
                true
            } else {
                false
            }
        }

        binding.drawerRotator.onOutsideTap = {
            if (keyboardEditingActive) {
                exitKeyboardEditingMode(hideIme = true)
            } else if (drawerExpanded) {
                setDrawerExpanded(false)
            }
        }

        binding.cameraPreemptedOverlay.setOnClickListener {
            triggerReacquireCamera()
        }

        binding.zoomArcDial.onZoomChanged = { ratio, isFinal ->
            applyZoomFromUser(ratio, isFinal)
        }

        binding.zoomCapsule.onOpenDialRequested = {
            if (!zoomDialOpen) setZoomDialOpen(true)
        }

        binding.btnScanQr.setOnClickListener {
            if (!hasCameraPermission()) {
                ensureCameraPermission()
                return@setOnClickListener
            }
            exitKeyboardEditingMode(hideIme = true)
            if (isStreaming) {
                stopStreaming(getString(R.string.status_switched_qr))
            }
            val options = ScanOptions().apply {
                setCaptureActivity(QrScanActivity::class.java)
                setDesiredBarcodeFormats(ScanOptions.QR_CODE)
                setPrompt(getString(R.string.scan_prompt))
                setBeepEnabled(false)
                setOrientationLocked(true)
            }
            qrScanLauncher.launch(options)
        }

        binding.btnSwitchCam.setOnClickListener {
            if (isStreaming) {
                encoder?.stop()
                encoder = null
            }
            cameraPreempted = false
            binding.cameraPreemptedOverlay.visibility = View.GONE
            cameraEngine.switchCamera()
            prefs.useBackCamera = cameraEngine.useBackCamera
            setZoomDialOpen(false)
            updateTorchUi()
        }

        binding.btnTorch.setOnClickListener {
            if (!cameraEngine.hasFlash) {
                Toast.makeText(this, R.string.toast_no_flash, Toast.LENGTH_SHORT).show()
                return@setOnClickListener
            }
            cameraEngine.setTorch(!cameraEngine.torchEnabled)
            updateTorchUi()
            if (isStreaming) pushStatusToPc(0.0)
        }

        binding.btnRotMode.setOnClickListener {
            if (rotationMode == "auto") {
                setRotationMode("manual", effectiveStreamRotation())
                Toast.makeText(this, getString(R.string.toast_rot_manual, manualRotationDeg), Toast.LENGTH_SHORT).show()
            } else {
                setRotationMode("auto", manualRotationDeg)
                Toast.makeText(this, R.string.toast_rot_auto, Toast.LENGTH_SHORT).show()
            }
        }

        binding.btnBlackout.setOnClickListener { enterBlackoutMode() }

        val blackoutGesture = GestureDetector(
            this,
            object : GestureDetector.SimpleOnGestureListener() {
                override fun onDoubleTap(e: MotionEvent): Boolean {
                    exitBlackoutMode()
                    return true
                }
            },
        )
        binding.blackoutOverlay.setOnTouchListener { _, ev ->
            blackoutGesture.onTouchEvent(ev)
            true
        }

        val scaleDetector = ScaleGestureDetector(
            this,
            object : ScaleGestureDetector.SimpleOnScaleGestureListener() {
                override fun onScale(detector: ScaleGestureDetector): Boolean {
                    val next = (cameraEngine.currentZoom * detector.scaleFactor)
                        .coerceIn(cameraEngine.zoomMin, cameraEngine.zoomMax)
                    applyZoomFromUser(next, isFinal = false)
                    return true
                }

                override fun onScaleEnd(detector: ScaleGestureDetector) {
                    applyZoomFromUser(cameraEngine.currentZoom, isFinal = true)
                }
            },
        )

        val swipeThresholdPx = 68f * resources.displayMetrics.density
        val tapAndSwipeDetector = GestureDetector(
            this,
            object : GestureDetector.SimpleOnGestureListener() {
                override fun onSingleTapConfirmed(e: MotionEvent): Boolean {
                    if (cameraPreempted) {
                        triggerReacquireCamera()
                        return true
                    }
                    if (hudHidden) {
                        setHudHidden(false)
                        return true
                    }
                    if (drawerExpanded) {
                        setDrawerExpanded(false)
                        return true
                    }
                    if (zoomDialOpen) {
                        setZoomDialOpen(false)
                        return true
                    }
                    val w = binding.previewSurface.width.coerceAtLeast(1)
                    val h = binding.previewSurface.height.coerceAtLeast(1)
                    val nx = (e.x / w).coerceIn(0f, 1f)
                    val ny = (e.y / h).coerceIn(0f, 1f)
                    binding.viewfinderOverlay.showFocusAt(e.x, e.y)
                    cameraEngine.triggerTapFocus(nx, ny)
                    return true
                }

                override fun onFling(
                    e1: MotionEvent?,
                    e2: MotionEvent,
                    velocityX: Float,
                    velocityY: Float,
                ): Boolean {
                    if (e1 == null || drawerExpanded || zoomDialOpen || cameraPreempted) return false
                    val dx = e2.x - e1.x
                    val dy = e2.y - e1.y
                    if (abs(dy) > swipeThresholdPx && abs(dy) > abs(dx) * 1.8f && abs(velocityY) > 500f) {
                        if (dy < 0f && !hudHidden) {
                            setHudHidden(true)
                            return true
                        } else if (dy > 0f && hudHidden) {
                            setHudHidden(false)
                            return true
                        }
                    }
                    return false
                }
            },
        )

        binding.previewSurface.setOnTouchListener { _, ev ->
            scaleDetector.onTouchEvent(ev)
            if (!scaleDetector.isInProgress) {
                tapAndSwipeDetector.onTouchEvent(ev)
            }
            true
        }
    }

    private fun setupTextureView() {
        binding.rootContainer.addOnLayoutChangeListener { _, _, _, _, _, _, _, _, _ ->
            updateAdaptiveLayoutGeometry()
            positionRestoreHudChip(currentUiIconAngle)
        }
        binding.topBar.addOnLayoutChangeListener { _, _, _, _, _, _, _, _, _ ->
            updateAdaptiveLayoutGeometry()
        }
        binding.bottomHudContainer.addOnLayoutChangeListener { _, _, _, _, _, _, _, _, _ ->
            updateAdaptiveLayoutGeometry()
        }
        binding.statusPill.addOnLayoutChangeListener { _, _, _, _, _, _, _, _, _ ->
            positionStatusPillForOrientation(currentUiIconAngle)
        }
        binding.previewSurface.addOnLayoutChangeListener { v, _, _, _, _, _, _, _, _ ->
            val lp = binding.viewfinderOverlay.layoutParams
            if (lp.width != v.width || lp.height != v.height) {
                lp.width = v.width
                lp.height = v.height
                binding.viewfinderOverlay.layoutParams = lp
            }
            binding.previewSurface.enforceSurfaceBufferSize()
            binding.previewSurface.applyBufferTransform()
        }

        binding.previewSurface.surfaceTextureListener = object : TextureView.SurfaceTextureListener {
            override fun onSurfaceTextureAvailable(st: SurfaceTexture, width: Int, height: Int) {
                if (hasCameraPermission()) {
                    cameraEngine.attachPreview(st)
                }
            }

            override fun onSurfaceTextureSizeChanged(st: SurfaceTexture, width: Int, height: Int) {
                binding.previewSurface.enforceSurfaceBufferSize()
                binding.previewSurface.applyBufferTransform()
            }

            override fun onSurfaceTextureDestroyed(st: SurfaceTexture): Boolean {
                stopStreaming(getString(R.string.status_surface_closed))
                cameraEngine.detachPreview()
                return true
            }

            override fun onSurfaceTextureUpdated(st: SurfaceTexture) {}
        }
    }

    // ------------------------------------------------------------------ Full Cinema HUD Orientation Handling
    private fun shouldRotateUi(): Boolean {
        return rotationMode == "auto" || manualUiRotate
    }

    private fun applyCurrentUiRotation(immediate: Boolean = false) {
        syncActivityOrientationForKeyboard()

        val targetUiAngle = UiOrientationPolicy.computeResidualUiAngle(
            deviceTiltDeg = orientationTracker.deviceTiltDeg,
            displayRotationDeg = currentDisplayRotationDeg,
            shouldRotateUi = shouldRotateUi(),
        )
        currentUiIconAngle = targetUiAngle

        binding.drawerRotator.setRotationAngle(targetUiAngle.toInt())
        updateSpecPillText()

        val rotatableViews = buildList<View> {
            add(binding.btnTorch)
            add(binding.btnHideHud)
            add(binding.llSpecText)
            add(binding.btnRotMode)
            add(binding.btnBlackout)
            add(binding.btnScanQr)
            add(binding.btnSwitchCam)
            add(binding.ivStreamAction)
            add(binding.preemptedCard)
            add(binding.approvalCard)
            add(binding.tvBlackoutHint)
            addAll(zoomChipViews)
        }
        for (view in rotatableViews) {
            animateShortestRotation(view, targetUiAngle, immediate)
        }
        updateDrawerArrowDirection(immediate)
        updateAdaptiveLayoutGeometry(immediateRotation = immediate)
        positionRestoreHudChip(targetUiAngle, immediate)
        binding.zoomArcDial.labelRotationDeg = targetUiAngle
        binding.zoomMinimap.setBadgeRotation(targetUiAngle)

        if (isStreaming && rotationMode == "auto") {
            pushStatusToPc(0.0)
        }
    }

    /**
     * Positions the unified flat obsidian telemetry strip strictly inside the HUD-clear,
     * cutout-safe viewfinder region via ScreenLayoutMath.
     */
    private fun positionStatusPillForOrientation(targetUiAngle: Float, immediate: Boolean = false) {
        val hostW = binding.rootContainer.width
        val hostH = binding.rootContainer.height
        val pw = binding.statusPill.width
        val ph = binding.statusPill.height
        if (hostW <= 0 || hostH <= 0 || pw <= 0 || ph <= 0) return

        val dp = resources.displayMetrics.density
        val topBarBottom = if (binding.topBar.height > 0) binding.topBar.bottom else safeTopInsetPx + (48 * dp).toInt()
        val bottomAvoidTop = if (!hudHidden && binding.bottomHudContainer.height > 0) {
            binding.bottomHudContainer.top
        } else {
            hostH - safeBottomInsetPx - (72 * dp).toInt()
        }
        val stage = if (currentStageRect.width > 0) currentStageRect else ScreenLayoutMath.RectI(0, 0, hostW, hostH)

        val placement = ScreenLayoutMath.computeStatusPillAnchor(
            screenW = hostW,
            screenH = hostH,
            stageRect = stage,
            topBarBottom = topBarBottom,
            bottomAvoidTop = bottomAvoidTop,
            cutout = currentCutout,
            pillW = pw,
            pillH = ph,
            uiAngleDeg = targetUiAngle,
            marginPx = (10 * dp).toInt(),
        )
        lastStatusVisualRect = placement.visualRect

        val deg = ((targetUiAngle.toInt() % 360) + 360) % 360
        binding.statusPill.pivotX = pw * 0.5f
        binding.statusPill.pivotY = ph * 0.5f
        binding.statusPill.translationX = placement.translationX
        binding.statusPill.translationY = placement.translationY
        animateShortestRotation(binding.statusPill, deg.toFloat(), immediate)
    }

    private fun animateShortestRotation(view: View, targetDeg: Float, immediate: Boolean = false) {
        view.animate().cancel()
        if (immediate) {
            view.rotation = targetDeg
            return
        }
        val current = view.rotation
        val delta = ((targetDeg - current) % 360f + 540f) % 360f - 180f
        if (abs(delta) < 0.5f) {
            view.rotation = targetDeg
            return
        }
        view.animate().rotation(current + delta).setDuration(220L).start()
    }

    private fun effectiveStreamRotation(): Int {
        if (rotationMode == "manual") {
            return manualRotationDeg
        }
        return DeviceOrientationTracker.computeAutoStreamRotation(
            sensorOrientation = cameraEngine.sensorOrientation,
            deviceTiltDeg = orientationTracker.deviceTiltDeg,
            isFrontCamera = !cameraEngine.useBackCamera,
        )
    }

    private fun setRotationMode(mode: String, manualDeg: Int) {
        rotationMode = if (mode == "manual") "manual" else "auto"
        manualRotationDeg = ((manualDeg % 360) + 360) % 360
        prefs.rotationMode = rotationMode
        prefs.manualRotationDeg = manualRotationDeg
        updateRotationModeUi()
        rebuildRotationPills()
        applyCurrentUiRotation()
        if (isStreaming) {
            pushStatusToPc(0.0)
        }
    }

    private fun setTransportMode(mode: String) {
        val safe = if (mode in listOf("auto", "udp", "tcp")) mode else "auto"
        transportMode = safe
        prefs.transportMode = safe
        streamClient.setTransportMode(safe)
        rebuildTransportPills()
        updateSpecPillText()
        if (isStreaming) {
            pushStatusToPc(0.0)
        }
    }

    private fun setCodecSelection(mode: String, requestedCodec: String) {
        val safeMode = if (mode == "manual") "manual" else "auto"
        val norm = CodecCapabilities.normalizeCodecName(requestedCodec)
        val supportedNames = currentProfile?.codecs
            ?.filter { it.hwEncode && it.name !in rejectedCodecs }
            ?.map { it.name }
            .orEmpty()
        val chosen = if (norm in supportedNames) norm else "h264"
        val changed = (chosen != selectedCodec || safeMode != codecMode)
        val codecChanged = (chosen != selectedCodec)
        codecMode = safeMode
        selectedCodec = chosen
        prefs.codecMode = safeMode
        prefs.preferredCodec = chosen
        currentProfile?.let { rebuildCodecPills(it) }
        updateSpecPillText()
        if (isStreaming && !cameraPreempted && codecChanged) {
            hotReconfigureStream(selectedWidth, selectedHeight, selectedFps, activeBitrateKbps)
        } else if (isStreaming && changed) {
            pushStatusToPc(0.0)
        }
    }

    private fun setBitrateMode(mode: String, bitrateKbps: Int) {
        val safeMode = if (mode == "manual") "manual" else "auto"
        bitrateMode = safeMode
        selectedBitrateKbps = CameraCapabilities.clampBitrateKbps(bitrateKbps)
        activeBitrateKbps = selectedBitrateKbps
        prefs.bitrateMode = safeMode
        prefs.streamBitrateKbps = selectedBitrateKbps

        abrController.configureBounds(
            minKbps = (selectedBitrateKbps / 4).coerceIn(800, 4000),
            maxKbps = selectedBitrateKbps,
            resetCurrent = true,
        )
        currentProfile?.let { rebuildBitratePills(it) }
        if (isStreaming && !cameraPreempted) {
            encoder?.updateBitrateBps(activeBitrateKbps * 1000)
            pushStatusToPc(0.0)
        }
    }

    private fun updateRotationModeUi() {
        val isAuto = rotationMode == "auto"
        binding.btnRotMode.setImageResource(
            if (isAuto) R.drawable.ic_ms_screen_rotation else R.drawable.ic_ms_screen_lock_rotation,
        )
        binding.btnRotMode.setColorFilter(
            ContextCompat.getColor(
                this,
                if (isAuto) R.color.vcam_accent else R.color.vcam_warn,
            ),
        )
    }

    // ------------------------------------------------------------------ Streaming & Atomic Hot-Reconfig
    private fun applyStreamSpecSelection(width: Int, height: Int, fps: Int, bitrateKbps: Int) {
        val safeBitrateKbps = CameraCapabilities.clampBitrateKbps(bitrateKbps)
        val action = CameraCapabilities.decideStreamReconfig(
            isStreaming = isStreaming && !cameraPreempted && encoder != null,
            curWidth = selectedWidth,
            curHeight = selectedHeight,
            curFps = selectedFps,
            curBitrateKbps = selectedBitrateKbps,
            newWidth = width,
            newHeight = height,
            newFps = fps,
            newBitrateKbps = safeBitrateKbps,
        )

        selectedWidth = width
        selectedHeight = height
        selectedFps = fps
        selectedBitrateKbps = safeBitrateKbps
        activeBitrateKbps = safeBitrateKbps

        prefs.streamWidth = width
        prefs.streamHeight = height
        prefs.streamFps = fps
        prefs.streamBitrateKbps = safeBitrateKbps

        abrController.configureBounds(
            minKbps = (safeBitrateKbps / 4).coerceIn(800, 4000),
            maxKbps = safeBitrateKbps,
            resetCurrent = true,
        )

        syncPreviewAspectForDisplayRotation()
        currentProfile?.let { rebuildSettingsPills(it) }
        updateSpecPillText()

        when (action) {
            CameraCapabilities.StreamReconfigAction.NO_OP -> {
                Log.i("VCamField", "applyStreamSpecSelection NO_OP (already ${width}x${height}@${fps}fps ${safeBitrateKbps}kbps)")
                pushStatusToPc(0.0)
            }
            CameraCapabilities.StreamReconfigAction.BITRATE_ONLY -> {
                Log.i("VCamField", "applyStreamSpecSelection BITRATE_ONLY -> ${safeBitrateKbps}kbps (no session rebuild)")
                encoder?.updateBitrateBps(activeBitrateKbps * 1000)
                pushStatusToPc(0.0)
            }
            CameraCapabilities.StreamReconfigAction.FULL_RECONFIG -> {
                if (isStreaming && !cameraPreempted) {
                    hotReconfigureStream(width, height, fps, activeBitrateKbps)
                } else {
                    cameraEngine.reconfigureStreaming(width, height, fps, null)
                }
            }
        }
    }

    private fun hotReconfigureStream(width: Int, height: Int, fps: Int, bitrateKbps: Int) {
        val oldEncoder = encoder
        try {
            val newEnc = createEncoder(width, height, fps, bitrateKbps, selectedCodec)
            val newSurface = newEnc.start()
            encoder = newEnc

            cameraEngine.reconfigureStreaming(width, height, fps, newSurface) {
                oldEncoder?.stop()
            }

            streamClient.sendHello(buildHelloPayload())
            pushStatusToPc(0.0)
        } catch (e: Exception) {
            if (selectedCodec != "h264") {
                val failed = selectedCodec
                rejectedCodecs.add(failed)
                selectedCodec = "h264"
                prefs.preferredCodec = "h264"
                currentProfile?.let { rebuildCodecPills(it) }
                Toast.makeText(
                    this,
                    getString(R.string.toast_codec_fallback, failed.uppercase()),
                    Toast.LENGTH_LONG,
                ).show()
                try {
                    val fbEnc = createEncoder(width, height, fps, bitrateKbps, "h264")
                    val fbSurface = fbEnc.start()
                    encoder = fbEnc
                    cameraEngine.reconfigureStreaming(width, height, fps, fbSurface) {
                        oldEncoder?.stop()
                    }
                    streamClient.sendHello(buildHelloPayload())
                    pushStatusToPc(0.0)
                    return
                } catch (_: Exception) {
                }
            }
            Toast.makeText(
                this,
                getString(R.string.toast_spec_switch_failed, e.message ?: ""),
                Toast.LENGTH_LONG,
            ).show()
            oldEncoder?.stop()
            stopStreaming(getString(R.string.status_encoder_reconfig_failed))
        }
    }

    private fun createEncoder(
        width: Int,
        height: Int,
        fps: Int,
        bitrateKbps: Int,
        codec: String = selectedCodec,
    ): H264Encoder {
        return H264Encoder(
            width = width,
            height = height,
            fps = fps,
            bitrateBps = bitrateKbps * 1000,
            onConfig = { cfg -> streamClient.sendVideoConfig(cfg) },
            onFrame = { data, isKey ->
                sentFrameCounter.incrementAndGet()
                streamClient.sendVideoFrame(data, effectiveStreamRotation(), isKey)
            },
            onError = { err ->
                runOnUiThread { stopStreaming(err) }
            },
            codecName = codec,
        )
    }

    private fun buildHelloPayload(): ByteArray {
        return VcamProtocol.buildHelloPayload(
            device = "${Build.MANUFACTURER} ${Build.MODEL}".trim(),
            width = selectedWidth,
            height = selectedHeight,
            fps = selectedFps,
            bitrateKbps = selectedBitrateKbps,
            rotation = effectiveStreamRotation(),
            rotationMode = rotationMode,
            facing = if (cameraEngine.useBackCamera) "back" else "front",
            torch = cameraEngine.torchEnabled,
            zoom = cameraEngine.currentZoom,
            capabilities = currentProfile,
            transportMode = transportMode,
            activeTransport = streamClient.activeTransport,
            bitrateMode = bitrateMode,
            activeBitrateKbps = activeBitrateKbps,
            cameraState = if (cameraPreempted) "preempted" else "active",
            codec = selectedCodec,
            codecMode = codecMode,
        )
    }

    private fun pushStatusToPc(actualFps: Double) {
        val facing = if (cameraEngine.useBackCamera) "back" else "front"
        streamClient.sendStatus(
            fps = actualFps,
            targetFps = selectedFps,
            bitrateKbps = selectedBitrateKbps,
            facing = facing,
            torch = cameraEngine.torchEnabled,
            zoom = cameraEngine.currentZoom,
            rotationMode = rotationMode,
            rotation = effectiveStreamRotation(),
            width = selectedWidth,
            height = selectedHeight,
            cameraState = if (cameraPreempted) "preempted" else "active",
            bitrateMode = bitrateMode,
            activeBitrateKbps = activeBitrateKbps,
            codec = selectedCodec,
            codecMode = codecMode,
        )
    }

    private fun startStreaming(fromAutoSync: Boolean = false) {
        if (!hasCameraPermission()) {
            ensureCameraPermission()
            return
        }
        exitKeyboardEditingMode(hideIme = true)
        allowAutoSyncRetry = !fromAutoSync

        val host = binding.etHost.text.toString().trim()
        val port = binding.etPort.text.toString().trim().toIntOrNull()
        if (host.isEmpty() || port == null || port !in 1..65535) {
            if (hudHidden) setHudHidden(false)
            selectDrawerTab(0)
            setDrawerExpanded(true)
            Toast.makeText(this, R.string.toast_invalid_target, Toast.LENGTH_SHORT).show()
            return
        }

        prefs.host = host
        prefs.port = port

        setStatusUi(getString(R.string.status_connecting), R.color.vcam_warn)
        setStreamButtonState(StreamBtnState.CONNECTING)
        binding.etHost.isEnabled = false
        binding.etPort.isEnabled = false
        binding.etPairingCode.isEnabled = false
        binding.btnToggleEncryption.isEnabled = false

        val pinCode = binding.etPairingCode.text.toString().trim().takeIf { it.isNotEmpty() }
        val qrFp = pendingQrFingerprint
        val qrTok = pendingQrToken
        pendingQrFingerprint = null
        pendingQrToken = null

        val secConfig = StreamClient.SecurityConfig(
            encrypted = encryptionEnabled,
            clientIdentity = clientIdentity,
            deviceName = "${Build.MANUFACTURER} ${Build.MODEL}".trim().ifEmpty { "Android" },
            pinnedServerFingerprint = qrFp,
            qrToken = qrTok,
            pairingCode = pinCode,
            trustedHostStore = trustedHostStore,
        )

        if (!cameraPreempted) {
            encoder = createEncoder(selectedWidth, selectedHeight, selectedFps, activeBitrateKbps)
        }
        streamClient.connect(host, port, buildHelloPayload(), secConfig)
    }

    private fun handleEncryptionSyncRequested(targetEncrypted: Boolean, requiresConfirmation: Boolean) {
        val canRetry = allowAutoSyncRetry
        stopStreaming(reason = null)
        if (targetEncrypted) {
            encryptionEnabled = true
            updateEncryptionToggleUi()
            Toast.makeText(this, R.string.toast_sync_enc_on, Toast.LENGTH_SHORT).show()
            if (canRetry) {
                mainHandler.postDelayed({ startStreaming(fromAutoSync = true) }, 180L)
            }
            return
        }
        if (!requiresConfirmation) {
            encryptionEnabled = false
            updateEncryptionToggleUi()
            Toast.makeText(this, R.string.toast_sync_plain_auto, Toast.LENGTH_LONG).show()
            if (canRetry) {
                mainHandler.postDelayed({ startStreaming(fromAutoSync = true) }, 180L)
            }
            return
        }
        AlertDialog.Builder(this)
            .setTitle(R.string.sec_sync_plain_confirm_title)
            .setMessage(R.string.sec_sync_plain_confirm_body)
            .setPositiveButton(R.string.btn_sync_plain_connect) { _, _ ->
                encryptionEnabled = false
                updateEncryptionToggleUi()
                startStreaming(fromAutoSync = true)
            }
            .setNegativeButton(R.string.btn_cancel, null)
            .show()
    }

    private fun showPendingApprovalUi(sasCode: String) {
        binding.tvApprovalSas.text = sasCode
        binding.approvalCard.rotation = currentUiIconAngle
        binding.approvalWaitingOverlay.visibility = View.VISIBLE
        setStatusUi(getString(R.string.status_waiting_approval, sasCode), R.color.vcam_warn)
    }

    private fun updateEncryptionToggleUi() {
        val colorRes = if (encryptionEnabled) R.color.vcam_success else R.color.vcam_danger
        val iconRes = if (encryptionEnabled) R.drawable.ic_ms_lock_outline else R.drawable.ic_ms_lock_open_outline
        val textRes = if (encryptionEnabled) R.string.sec_encrypted_on else R.string.sec_encrypted_off
        val color = ContextCompat.getColor(this, colorRes)
        binding.ivEncryptToggle.setImageResource(iconRes)
        binding.ivEncryptToggle.setColorFilter(color)
        binding.tvEncryptToggle.setText(textRes)
        binding.tvEncryptToggle.setTextColor(color)
        binding.ivStatusLock.setImageResource(iconRes)
        binding.ivStatusLock.setColorFilter(color)
    }

    private fun updateSecurityStatusUi(info: StreamClient.SecuritySessionInfo) {
        val colorRes = if (info.encrypted) R.color.vcam_success else R.color.vcam_danger
        val iconRes = if (info.encrypted) R.drawable.ic_ms_lock_outline else R.drawable.ic_ms_lock_open_outline
        binding.ivStatusLock.setImageResource(iconRes)
        binding.ivStatusLock.setColorFilter(ContextCompat.getColor(this, colorRes))
    }

    private fun onStreamConnected() {
        binding.approvalWaitingOverlay.visibility = View.GONE
        binding.etPairingCode.setText("")
        try {
            if (!cameraPreempted) {
                val enc = encoder ?: createEncoder(selectedWidth, selectedHeight, selectedFps, activeBitrateKbps).also {
                    encoder = it
                }
                val encSurface = enc.start()
                cameraEngine.reconfigureStreaming(selectedWidth, selectedHeight, selectedFps, encSurface)
                setStatusUi(getString(R.string.status_streaming), R.color.vcam_success)
            } else {
                setStatusUi(getString(R.string.status_preempted), R.color.vcam_warn)
            }
            isStreaming = true
            exitKeyboardEditingMode(hideIme = true)
            sentFrameCounter.set(0)
            telemetryTickCount = 0
            Log.i(
                "VCamField",
                "StreamConnected res=${selectedWidth}x${selectedHeight}@${selectedFps}fps codec=$selectedCodec($codecMode) " +
                    "br=${activeBitrateKbps}kbps transport=${streamClient.activeTransport}",
            )
            setStreamButtonState(StreamBtnState.STREAMING)
            setDrawerExpanded(false)
            binding.tvLatency.visibility = View.VISIBLE
            binding.tvLoss.visibility = View.VISIBLE
            updateLinkMetricsUi(streamClient.latestRttMs, streamClient.latestLossPct)
            updateSpecPillText()
            pushStatusToPc(0.0)
            mainHandler.removeCallbacks(telemetryRunnable)
            mainHandler.postDelayed(telemetryRunnable, 1000L)
        } catch (e: Exception) {
            stopStreaming(getString(R.string.status_encoder_start_failed, e.message ?: ""))
        }
    }

    private fun onStreamDisconnected(reason: String) {
        stopStreaming(reason)
    }

    private fun stopStreaming(reason: String? = null) {
        if (isStreaming || reason != null) {
            Log.i("VCamField", "StreamStopped reason=${reason ?: "user"}")
        }
        isStreaming = false
        mainHandler.removeCallbacks(telemetryRunnable)
        val oldEnc = encoder
        encoder = null
        cameraEngine.reconfigureStreaming(selectedWidth, selectedHeight, selectedFps, null) {
            oldEnc?.stop()
        }
        streamClient.disconnect()

        setStreamButtonState(StreamBtnState.IDLE)
        binding.approvalWaitingOverlay.visibility = View.GONE
        binding.etHost.isEnabled = true
        binding.etPort.isEnabled = true
        binding.etPairingCode.isEnabled = true
        binding.btnToggleEncryption.isEnabled = true
        updateEncryptionToggleUi()
        setStatusUi(reason ?: getString(R.string.status_idle), R.color.vcam_text_muted)
        binding.tvTelemetry.text = ""
        binding.tvTelemetry.visibility = View.GONE
        binding.tvLatency.visibility = View.GONE
        binding.tvLoss.visibility = View.GONE
        updateSpecPillText()
    }

    private fun updateLinkMetricsUi(rttMs: Int, lossPct: Double) {
        if (!isStreaming) return
        if (rttMs >= 0) {
            binding.tvLatency.text = "${rttMs}ms"
            val rttColorRes = when {
                rttMs < 40 -> R.color.vcam_success
                rttMs <= 120 -> R.color.vcam_warn
                else -> R.color.vcam_danger
            }
            binding.tvLatency.setTextColor(ContextCompat.getColor(this, rttColorRes))
        } else {
            binding.tvLatency.text = "--ms"
            binding.tvLatency.setTextColor(ContextCompat.getColor(this, R.color.vcam_text_muted))
        }

        if (lossPct >= 0.0) {
            binding.tvLoss.text = String.format("%.1f%%", lossPct)
            val lossColorRes = when {
                lossPct < 1.0 -> R.color.vcam_success
                lossPct <= 5.0 -> R.color.vcam_warn
                else -> R.color.vcam_danger
            }
            binding.tvLoss.setTextColor(ContextCompat.getColor(this, lossColorRes))
        } else {
            binding.tvLoss.text = "--%"
            binding.tvLoss.setTextColor(ContextCompat.getColor(this, R.color.vcam_text_muted))
        }
        positionStatusPillForOrientation(currentUiIconAngle)
    }

    // ------------------------------------------------------------------ PC Remote Control Commands
    private fun handlePcControlCommand(cmd: String, json: JSONObject) {
        when (cmd) {
            "switch_camera" -> {
                if (isStreaming) {
                    encoder?.stop()
                    encoder = null
                }
                cameraPreempted = false
                binding.cameraPreemptedOverlay.visibility = View.GONE
                cameraEngine.switchCamera()
                prefs.useBackCamera = cameraEngine.useBackCamera
                setZoomDialOpen(false)
                updateTorchUi()
            }
            "set_torch" -> {
                cameraEngine.setTorch(json.optBoolean("enabled", false))
                updateTorchUi()
                if (isStreaming) pushStatusToPc(0.0)
            }
            "set_zoom" -> {
                val ratio = json.optDouble("ratio", 1.0).toFloat()
                if (cameraEngine.currentZoom <= 1.6f && ratio > 1.6f) {
                    captureWideReferenceSnapshot()
                }
                cameraEngine.setZoomRatio(ratio)
                binding.zoomArcDial.setZoom(cameraEngine.currentZoom)
                refreshZoomCapsuleHighlight()
                updateMinimapVisibility(cameraEngine.currentZoom)
                if (isStreaming) pushStatusToPc(0.0)
            }
            "request_keyframe" -> {
                encoder?.requestKeyFrame()
            }
            "set_stream_config" -> {
                val w = json.optInt("width", selectedWidth)
                val h = json.optInt("height", selectedHeight)
                val reqFps = json.optInt("fps", selectedFps)
                val allowedFps = currentProfile?.fpsForResolution(w, h)
                val safeFps = if (!allowedFps.isNullOrEmpty() && reqFps !in allowedFps) {
                    allowedFps.filter { it <= reqFps }.maxOrNull() ?: allowedFps.last()
                } else {
                    reqFps
                }
                val br = json.optInt("bitrate_kbps", selectedBitrateKbps)
                Log.i("VCamField", "PC cmd set_stream_config: ${w}x${h}@${reqFps}fps(safe=$safeFps) br=${br}kbps")
                applyStreamSpecSelection(w, h, safeFps, br)
            }
            "set_rotation_mode" -> {
                val mode = json.optString("mode", "auto")
                val rot = if (json.has("rotation")) json.optInt("rotation", manualRotationDeg) else manualRotationDeg
                setRotationMode(mode, rot)
            }
            "set_transport_mode" -> {
                val mode = json.optString("mode", "auto")
                setTransportMode(mode)
            }
            "set_bitrate_mode" -> {
                val mode = json.optString("mode", "auto")
                val br = json.optInt("bitrate_kbps", selectedBitrateKbps)
                setBitrateMode(mode, br)
            }
            "set_codec" -> {
                val mode = json.optString("mode", "auto")
                val codec = json.optString("codec", "h264")
                Log.i("VCamField", "PC cmd set_codec: mode=$mode codec=$codec")
                setCodecSelection(mode, codec)
            }
            "reacquire_camera" -> {
                triggerReacquireCamera()
            }
            "set_encryption_mode" -> {
                val targetEnc = json.optBoolean("encrypted", true)
                if (targetEnc != encryptionEnabled) {
                    encryptionEnabled = targetEnc
                    updateEncryptionToggleUi()
                    Toast.makeText(
                        this,
                        if (targetEnc) R.string.toast_sync_enc_on else R.string.toast_sync_plain_auto,
                        Toast.LENGTH_LONG,
                    ).show()
                    if (isStreaming) {
                        stopStreaming(reason = null)
                        mainHandler.postDelayed({ startStreaming(fromAutoSync = true) }, 220L)
                    }
                }
            }
        }
    }

    // ------------------------------------------------------------------ UI State Helpers
    private enum class StreamBtnState { IDLE, CONNECTING, STREAMING }

    private fun setStreamButtonState(state: StreamBtnState) {
        when (state) {
            StreamBtnState.IDLE -> {
                binding.btnStreamToggle.setBackgroundResource(R.drawable.bg_play_idle)
                binding.ivStreamAction.setImageResource(R.drawable.ic_ms_play_arrow)
            }
            StreamBtnState.CONNECTING -> {
                binding.btnStreamToggle.setBackgroundResource(R.drawable.bg_play_connecting)
                binding.ivStreamAction.setImageResource(R.drawable.ic_ms_wifi)
            }
            StreamBtnState.STREAMING -> {
                binding.btnStreamToggle.setBackgroundResource(R.drawable.bg_play_streaming)
                binding.ivStreamAction.setImageResource(R.drawable.ic_ms_stop)
            }
        }
    }

    private fun setDrawerExpanded(expanded: Boolean) {
        drawerExpanded = expanded
        if (!expanded && keyboardEditingActive) {
            exitKeyboardEditingMode(hideIme = true)
        }
        binding.drawerRotator.visibility = if (expanded) View.VISIBLE else View.GONE
        binding.statusPill.visibility = if (expanded || hudHidden || keyboardChromeHidden) View.GONE else View.VISIBLE
        updateDrawerArrowDirection()
        updateMinimapVisibility(cameraEngine.currentZoom)
        if (expanded) {
            binding.drawerScroll.post {
                binding.llTransportPills.updateScrollHints()
                binding.llRotationPills.updateScrollHints()
                binding.llResPills.updateScrollHints()
                binding.llFpsPills.updateScrollHints()
                binding.llBitratePills.updateScrollHints()
                binding.llCodecPills.updateScrollHints()
            }
        }
        if (!expanded && !hudHidden && !keyboardChromeHidden) {
            binding.statusPill.post { positionStatusPillForOrientation(currentUiIconAngle) }
        }
        if (expanded && zoomDialOpen) {
            setZoomDialOpen(false)
        }
    }

    private fun updateDrawerArrowDirection(immediate: Boolean = false) {
        val targetRot = UiOrientationPolicy.computeDrawerArrowScreenRotation(drawerExpanded)
        animateShortestRotation(binding.ivDrawerArrow, targetRot, immediate)
    }

    private fun updateSpecPillText() {
        val label = when {
            selectedWidth >= 3800 -> "4K"
            selectedWidth >= 2500 -> "2K"
            selectedWidth >= 1900 -> "1080p"
            selectedWidth >= 1200 -> "720p"
            else -> "480p"
        }
        val activeProto = if (isStreaming) streamClient.activeTransport.uppercase() else transportMode.uppercase()
        binding.tvTransportTag.text = activeProto
        val protoColor = when {
            isStreaming && streamClient.activeTransport == "udp" -> R.color.vcam_success
            isStreaming -> R.color.vcam_accent
            else -> R.color.vcam_text_secondary
        }
        binding.tvTransportTag.setTextColor(ContextCompat.getColor(this, protoColor))

        val dp = resources.displayMetrics.density
        val isLandscapeUi = (currentUiIconAngle.toInt() == 90 || currentUiIconAngle.toInt() == 270)
        val slotLp = binding.flSpecTextSlot.layoutParams as LinearLayout.LayoutParams
        val tagLp = binding.tvTransportTag.layoutParams as LinearLayout.LayoutParams
        val arrowLp = binding.ivDrawerArrow.layoutParams as LinearLayout.LayoutParams
        if (isLandscapeUi) {
            // Ultra-compact 3-line block (<= 30dp rotated height) + 13dp inward arrow -> stays strictly within 44dp topBarRow!
            binding.btnDrawerToggle.orientation = LinearLayout.VERTICAL
            binding.btnDrawerToggle.setPadding((6 * dp).toInt(), 0, (6 * dp).toInt(), 0)
            binding.llSpecText.orientation = LinearLayout.VERTICAL
            slotLp.width = (42 * dp).toInt()
            slotLp.height = (30 * dp).toInt()
            binding.tvTransportTag.setTextSize(TypedValue.COMPLEX_UNIT_SP, 7.5f)
            tagLp.marginEnd = 0
            tagLp.bottomMargin = 0
            binding.tvSpecPill.maxLines = 2
            binding.tvSpecPill.setTextSize(TypedValue.COMPLEX_UNIT_SP, 9f)
            binding.tvSpecPill.text = "$label\n${selectedFps}f"
            arrowLp.marginStart = 0
            arrowLp.topMargin = 0
            arrowLp.width = (13 * dp).toInt()
            arrowLp.height = (13 * dp).toInt()
        } else {
            // Borderless portrait: crisp horizontal typography + trailing chevron
            binding.btnDrawerToggle.orientation = LinearLayout.HORIZONTAL
            binding.btnDrawerToggle.setPadding((12 * dp).toInt(), (4 * dp).toInt(), (12 * dp).toInt(), (4 * dp).toInt())
            binding.llSpecText.orientation = LinearLayout.HORIZONTAL
            slotLp.width = LinearLayout.LayoutParams.WRAP_CONTENT
            slotLp.height = LinearLayout.LayoutParams.WRAP_CONTENT
            binding.tvTransportTag.setTextSize(TypedValue.COMPLEX_UNIT_SP, 10f)
            tagLp.marginEnd = (6 * dp).toInt()
            tagLp.bottomMargin = 0
            binding.tvSpecPill.maxLines = 1
            binding.tvSpecPill.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            binding.tvSpecPill.text = "$label · ${selectedFps}f"
            arrowLp.marginStart = (4 * dp).toInt()
            arrowLp.topMargin = 0
            arrowLp.width = (16 * dp).toInt()
            arrowLp.height = (16 * dp).toInt()
        }
        binding.flSpecTextSlot.layoutParams = slotLp
        binding.tvTransportTag.layoutParams = tagLp
        binding.ivDrawerArrow.layoutParams = arrowLp
        updateDrawerArrowDirection()
    }

    private fun updateTorchUi() {
        binding.btnTorch.alpha = if (cameraEngine.hasFlash) 1.0f else 0.35f
        binding.btnTorch.setImageResource(
            if (cameraEngine.torchEnabled) R.drawable.ic_ms_flash_on else R.drawable.ic_ms_flash_off,
        )
        binding.btnTorch.setColorFilter(
            ContextCompat.getColor(
                this,
                if (cameraEngine.torchEnabled) R.color.vcam_warn else R.color.vcam_white,
            ),
        )
    }

    private fun setStatusUi(text: String, dotColorRes: Int) {
        binding.tvStatus.text = text
        val tint = ColorStateList.valueOf(ContextCompat.getColor(this, dotColorRes))
        binding.vStatusDot.backgroundTintList = tint
        binding.vRestoreDot.backgroundTintList = tint
        binding.statusPill.post { positionStatusPillForOrientation(currentUiIconAngle) }
    }

    private fun enterBlackoutMode() {
        exitKeyboardEditingMode(hideIme = true)
        val lp = window.attributes
        savedBrightness = lp.screenBrightness
        lp.screenBrightness = 0.01f
        window.attributes = lp
        binding.blackoutOverlay.visibility = View.VISIBLE
    }

    private fun exitBlackoutMode() {
        val lp = window.attributes
        lp.screenBrightness = savedBrightness
        window.attributes = lp
        binding.blackoutOverlay.visibility = View.GONE
        applyImmersiveSystemBars()
    }

    private fun hasCameraPermission(): Boolean {
        return ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED
    }

    private fun ensureCameraPermission() {
        if (!hasCameraPermission()) {
            cameraPermLauncher.launch(Manifest.permission.CAMERA)
        } else {
            attachTextureIfReady()
        }
    }

    private fun attachTextureIfReady() {
        val st = binding.previewSurface.surfaceTexture
        if (binding.previewSurface.isAvailable && st != null) {
            cameraEngine.attachPreview(st)
        }
    }

    override fun onDestroy() {
        super.onDestroy()
        mainHandler.removeCallbacksAndMessages(null)
        orientationTracker.disable()
        stopGyroTracking()
        stopStreaming()
        cameraEngine.stopAll()
    }
}
