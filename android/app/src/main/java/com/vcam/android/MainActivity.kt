package com.vcam.android

import android.Manifest
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.util.TypedValue
import android.view.GestureDetector
import android.view.Gravity
import android.view.MotionEvent
import android.view.PixelCopy
import android.view.ScaleGestureDetector
import android.view.SurfaceHolder
import android.view.View
import android.view.WindowManager
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import com.journeyapps.barcodescanner.ScanContract
import com.journeyapps.barcodescanner.ScanOptions
import com.vcam.android.camera.Camera2StreamEngine
import com.vcam.android.camera.CameraCapabilities
import com.vcam.android.camera.CameraCapabilityProfile
import com.vcam.android.camera.DeviceOrientationTracker
import com.vcam.android.camera.H264Encoder
import com.vcam.android.data.PrefsRepository
import com.vcam.android.databinding.ActivityMainBinding
import com.vcam.android.net.StreamClient
import com.vcam.android.protocol.VcamProtocol
import com.vcam.android.ui.ZoomArcDialView
import org.json.JSONObject
import java.util.concurrent.atomic.AtomicInteger
import kotlin.math.abs

class MainActivity : AppCompatActivity() {

    private lateinit var binding: ActivityMainBinding
    private lateinit var prefs: PrefsRepository
    private lateinit var cameraEngine: Camera2StreamEngine
    private lateinit var streamClient: StreamClient
    private lateinit var orientationTracker: DeviceOrientationTracker

    private var encoder: H264Encoder? = null
    private var currentProfile: CameraCapabilityProfile? = null

    private val mainHandler = Handler(Looper.getMainLooper())
    private val sentFrameCounter = AtomicInteger(0)

    private var isStreaming = false
    private var drawerExpanded = true
    private var zoomDialOpen = false

    private var selectedWidth = 1920
    private var selectedHeight = 1080
    private var selectedFps = 30
    private var selectedBitrateKbps = 6000
    private var rotationMode = "auto" // "auto" | "manual"
    private var manualRotationDeg = 0
    private var manualUiRotate = false
    private var currentUiIconAngle = 0f

    private var lastZoomSyncMs = 0L
    private var lastWideSnapshotMs = 0L
    private var prePeekZoom: Float = 1.0f
    private var minimapPositionApplied = false

    private var savedBrightness = WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE

    private val zoomChipViews = mutableListOf<TextView>()

    private val telemetryRunnable = object : Runnable {
        override fun run() {
            if (isStreaming) {
                val fps = sentFrameCounter.getAndSet(0) / 2.0
                binding.tvTelemetry.text = String.format("%.1f FPS", fps)
                pushStatusToPc(fps)
                mainHandler.postDelayed(this, 2000L)
            }
        }
    }

    private val cameraPermLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { granted ->
        if (granted) {
            attachSurfaceIfReady()
        } else {
            Toast.makeText(this, R.string.perm_camera_required, Toast.LENGTH_LONG).show()
        }
    }

    private val qrScanLauncher = registerForActivityResult(ScanContract()) { result ->
        val raw = result.contents ?: return@registerForActivityResult
        val parsed = VcamProtocol.parseConnectUri(raw)
        if (parsed == null) {
            Toast.makeText(this, "无法识别二维码地址: $raw", Toast.LENGTH_SHORT).show()
            return@registerForActivityResult
        }
        val (host, port) = parsed
        binding.etHost.setText(host)
        binding.etPort.setText(port.toString())
        prefs.host = host
        prefs.port = port
        Toast.makeText(this, "已扫码填入 $host:$port", Toast.LENGTH_SHORT).show()
        mainHandler.postDelayed({ startStreaming() }, 250L)
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)

        binding = ActivityMainBinding.inflate(layoutInflater)
        setContentView(binding.root)

        prefs = PrefsRepository(this)
        selectedWidth = prefs.streamWidth
        selectedHeight = prefs.streamHeight
        selectedFps = prefs.streamFps
        selectedBitrateKbps = prefs.streamBitrateKbps
        rotationMode = prefs.rotationMode
        manualRotationDeg = prefs.manualRotationDeg
        manualUiRotate = prefs.manualUiRotate

        binding.etHost.setText(prefs.host)
        binding.etPort.setText(prefs.port.toString())

        cameraEngine = Camera2StreamEngine(
            context = this,
            onCapabilitiesReady = { profile, _ ->
                runOnUiThread { onCameraCapabilitiesReady(profile) }
            },
            onMinimapModeChanged = { liveAvailable ->
                runOnUiThread { binding.zoomMinimap.setLiveMode(liveAvailable) }
            },
            onCameraError = { err ->
                runOnUiThread { Toast.makeText(this, err, Toast.LENGTH_SHORT).show() }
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
        )

        orientationTracker = DeviceOrientationTracker(this) { _ ->
            runOnUiThread { applyCurrentUiRotation() }
        }

        setupListeners()
        setupMinimap()
        setupSurface()
        updateRotationModeUi()
        updateSpecPillText()
        ensureCameraPermission()
    }

    override fun onResume() {
        super.onResume()
        orientationTracker.enable()
    }

    override fun onPause() {
        super.onPause()
        orientationTracker.disable()
    }

    // ------------------------------------------------------------------ Capabilities & Pill Builders
    private fun onCameraCapabilitiesReady(profile: CameraCapabilityProfile) {
        currentProfile = profile

        val matchedRes = profile.resolutions.firstOrNull {
            it.width == selectedWidth && it.height == selectedHeight
        } ?: profile.resolutions.firstOrNull { it.width == 1920 && it.height == 1080 }
            ?: profile.resolutions.firstOrNull { it.width == 1280 && it.height == 720 }
            ?: profile.resolutions.first()

        val resChanged = (matchedRes.width != selectedWidth || matchedRes.height != selectedHeight)
        selectedWidth = matchedRes.width
        selectedHeight = matchedRes.height

        if (selectedFps !in profile.fpsOptions) {
            selectedFps = profile.fpsOptions.firstOrNull { it == 30 } ?: profile.fpsOptions.last()
        }
        if (selectedBitrateKbps !in profile.bitrateKbpsOptions) {
            selectedBitrateKbps = CameraCapabilities.recommendedBitrateKbps(selectedWidth, selectedHeight, selectedFps)
        }

        cameraEngine.updateStreamGeometry(selectedWidth, selectedHeight, selectedFps)
        binding.previewSurface.setAspectRatio(selectedHeight, selectedWidth)
        binding.zoomArcDial.configure(profile.zoomMin, profile.zoomMax, cameraEngine.currentZoom)

        rebuildSettingsPills(profile)
        rebuildZoomCapsule(profile)
        updateMinimapVisibility(cameraEngine.currentZoom)
        updateTorchUi()
        updateSpecPillText()

        if (isStreaming) {
            if (resChanged) {
                hotReconfigureStream(selectedWidth, selectedHeight, selectedFps, selectedBitrateKbps)
            } else {
                streamClient.sendHello(buildHelloPayload())
                pushStatusToPc(0.0)
            }
        }
    }

    private fun rebuildSettingsPills(profile: CameraCapabilityProfile) {
        binding.llResPills.removeAllViews()
        for (res in profile.resolutions) {
            val active = (res.width == selectedWidth && res.height == selectedHeight)
            val pill = makePillButton(res.label, active) {
                if (selectedWidth == res.width && selectedHeight == res.height) return@makePillButton
                val recBr = CameraCapabilities.recommendedBitrateKbps(res.width, res.height, selectedFps)
                applyStreamSpecSelection(res.width, res.height, selectedFps, recBr)
            }
            binding.llResPills.addView(pill)
        }

        binding.llFpsPills.removeAllViews()
        for (fps in profile.fpsOptions) {
            val active = (fps == selectedFps)
            val pill = makePillButton("$fps FPS", active) {
                if (selectedFps == fps) return@makePillButton
                val recBr = CameraCapabilities.recommendedBitrateKbps(selectedWidth, selectedHeight, fps)
                applyStreamSpecSelection(selectedWidth, selectedHeight, fps, recBr)
            }
            binding.llFpsPills.addView(pill)
        }

        binding.llBitratePills.removeAllViews()
        for (br in profile.bitrateKbpsOptions) {
            val active = (br == selectedBitrateKbps)
            val label = if (br % 1000 == 0) "${br / 1000}M" else String.format("%.1fM", br / 1000.0)
            val pill = makePillButton(label, active) {
                if (selectedBitrateKbps == br) return@makePillButton
                applyStreamSpecSelection(selectedWidth, selectedHeight, selectedFps, br)
            }
            binding.llBitratePills.addView(pill)
        }

        rebuildRotationPills()
    }

    private fun rebuildRotationPills() {
        binding.llRotationPills.removeAllViews()
        binding.llRotationPills.addView(
            makePillButton(getString(R.string.rot_auto), rotationMode == "auto") {
                setRotationMode("auto", manualRotationDeg)
            },
        )
        binding.llRotationPills.addView(
            makePillButton(getString(R.string.rot_manual), rotationMode == "manual") {
                setRotationMode("manual", effectiveStreamRotation())
            },
        )
        if (rotationMode == "manual") {
            // Optional UI-follow toggle in manual mode
            binding.llRotationPills.addView(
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
                binding.llRotationPills.addView(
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
            setPadding((14 * dp).toInt(), (7 * dp).toInt(), (14 * dp).toInt(), (7 * dp).toInt())
            gravity = Gravity.CENTER
            isClickable = true
            isFocusable = true
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply {
                marginEnd = (8 * dp).toInt()
            }
            setOnClickListener { onClick() }
        }
    }

    // ------------------------------------------------------------------ Continuous Zoom & Minimap
    private fun rebuildZoomCapsule(profile: CameraCapabilityProfile) {
        binding.zoomCapsule.removeAllViews()
        zoomChipViews.clear()
        val dp = resources.displayMetrics.density
        val minSizePx = (36 * dp).toInt()

        for (preset in profile.zoomPresets) {
            val tv = TextView(this).apply {
                tag = preset
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
                gravity = Gravity.CENTER
                minWidth = minSizePx
                setPadding((4 * dp).toInt(), 0, (4 * dp).toInt(), 0)
                rotation = currentUiIconAngle
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                    minSizePx,
                ).apply {
                    marginStart = (3 * dp).toInt()
                    marginEnd = (3 * dp).toInt()
                }
                setOnClickListener {
                    if (isSelectedZoom(preset)) {
                        // Tapping the active chip toggles the continuous arc zoom dial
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
        val normalColor = ContextCompat.getColor(this, R.color.vcam_text)
        val cur = cameraEngine.currentZoom

        for (tv in zoomChipViews) {
            val preset = tv.tag as Float
            val selected = isSelectedZoom(preset)
            // Show real continuous zoom value on active chip (e.g., 4.8x or 12.8x)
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
        zoomDialOpen = open
        binding.zoomArcDial.visibility = if (open) View.VISIBLE else View.GONE
        if (open) {
            binding.zoomArcDial.setZoom(cameraEngine.currentZoom)
            if (drawerExpanded) setDrawerExpanded(false)
        }
    }

    private fun applyZoomFromUser(ratio: Float, isFinal: Boolean) {
        val prevZoom = cameraEngine.currentZoom
        // Capture a fresh wide-angle reference snapshot right before crossing into high zoom
        if (prevZoom <= 1.6f && ratio > 1.6f) {
            captureWideReferenceSnapshot()
        }

        cameraEngine.setZoomRatio(ratio)
        binding.zoomArcDial.setZoom(cameraEngine.currentZoom)
        refreshZoomCapsuleHighlight()
        updateMinimapVisibility(cameraEngine.currentZoom)

        val now = System.currentTimeMillis()
        if (isStreaming && (isFinal || now - lastZoomSyncMs >= 90L)) {
            lastZoomSyncMs = now
            pushStatusToPc(0.0)
        }
    }

    private fun setupMinimap() {
        binding.zoomMinimap.onLiveSurfaceAvailable = { surface ->
            if (binding.zoomMinimap.visibility == View.VISIBLE) {
                cameraEngine.setMinimapSurface(surface)
            }
        }
        binding.zoomMinimap.onLiveSurfaceDestroyed = {
            cameraEngine.setMinimapSurface(null)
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
                cameraEngine.setZoomRatio(prePeekZoom)
                binding.zoomMinimap.setZoom(cameraEngine.currentZoom)
            }
        }
    }

    private fun restoreMinimapPositionIfSaved() {
        if (minimapPositionApplied) return
        val xf = prefs.minimapXFrac
        val yf = prefs.minimapYFrac
        if (xf in 0f..1f && yf in 0f..1f && binding.viewfinderHost.width > 0 && binding.zoomMinimap.width > 0) {
            val availW = (binding.viewfinderHost.width - binding.zoomMinimap.width).coerceAtLeast(1)
            val availH = (binding.viewfinderHost.height - binding.zoomMinimap.height).coerceAtLeast(1)
            binding.zoomMinimap.x = xf * availW
            binding.zoomMinimap.y = yf * availH
            minimapPositionApplied = true
        }
    }

    private fun updateMinimapVisibility(zoom: Float) {
        val shouldShow = zoom >= 4.0f && cameraEngine.zoomMax >= 4.0f
        val shouldHide = zoom < 3.5f

        if (shouldShow) {
            if (binding.zoomMinimap.visibility != View.VISIBLE) {
                binding.zoomMinimap.visibility = View.VISIBLE
                binding.zoomMinimap.post { restoreMinimapPositionIfSaved() }
                binding.zoomMinimap.getLiveSurface()?.let { cameraEngine.setMinimapSurface(it) }
            }
            binding.zoomMinimap.setZoom(zoom)
        } else if (shouldHide && binding.zoomMinimap.visibility == View.VISIBLE) {
            binding.zoomMinimap.visibility = View.GONE
            cameraEngine.setMinimapSurface(null)
        }

        // Refresh wide reference snapshot quietly while at ~1x
        if (zoom <= 1.5f && System.currentTimeMillis() - lastWideSnapshotMs > 2500L) {
            captureWideReferenceSnapshot()
        }
    }

    private fun captureWideReferenceSnapshot() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.N) return
        val surface = binding.previewSurface.holder.surface ?: return
        if (!surface.isValid || binding.previewSurface.width <= 0 || binding.previewSurface.height <= 0) return

        lastWideSnapshotMs = System.currentTimeMillis()
        try {
            val bmp = Bitmap.createBitmap(180, 320, Bitmap.Config.ARGB_8888)
            PixelCopy.request(
                binding.previewSurface,
                bmp,
                { code ->
                    if (code == PixelCopy.SUCCESS) {
                        binding.zoomMinimap.setReferenceBitmap(bmp)
                    } else {
                        bmp.recycle()
                    }
                },
                mainHandler,
            )
        } catch (_: Exception) {
        }
    }

    // ------------------------------------------------------------------ Listeners & Gestures
    private fun setupListeners() {
        binding.btnStreamToggle.setOnClickListener {
            if (isStreaming || streamClient.isConnected) {
                stopStreaming("已手动断开")
            } else {
                startStreaming()
            }
        }

        binding.btnDrawerToggle.setOnClickListener {
            setDrawerExpanded(!drawerExpanded)
        }

        binding.zoomArcDial.onZoomChanged = { ratio, isFinal ->
            applyZoomFromUser(ratio, isFinal)
        }

        // Horizontal drag directly on zoomCapsule also opens arc dial seamlessly
        var capsuleDownX = 0f
        binding.zoomCapsule.setOnTouchListener { _, ev ->
            when (ev.actionMasked) {
                MotionEvent.ACTION_DOWN -> capsuleDownX = ev.x
                MotionEvent.ACTION_MOVE -> {
                    if (!zoomDialOpen && abs(ev.x - capsuleDownX) > 18f) {
                        setZoomDialOpen(true)
                    }
                }
            }
            false
        }

        binding.btnScanQr.setOnClickListener {
            if (!hasCameraPermission()) {
                ensureCameraPermission()
                return@setOnClickListener
            }
            if (isStreaming) {
                stopStreaming("切换至扫码")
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
            cameraEngine.switchCamera()
            prefs.useBackCamera = cameraEngine.useBackCamera
            setZoomDialOpen(false)
            updateTorchUi()
        }

        binding.btnTorch.setOnClickListener {
            if (!cameraEngine.hasFlash) {
                Toast.makeText(this, "当前镜头不支持闪光灯", Toast.LENGTH_SHORT).show()
                return@setOnClickListener
            }
            cameraEngine.setTorch(!cameraEngine.torchEnabled)
            updateTorchUi()
            if (isStreaming) pushStatusToPc(0.0)
        }

        binding.btnRotMode.setOnClickListener {
            if (rotationMode == "auto") {
                setRotationMode("manual", effectiveStreamRotation())
                Toast.makeText(this, "方向已切换为手动挡 (${manualRotationDeg}°)", Toast.LENGTH_SHORT).show()
            } else {
                setRotationMode("auto", manualRotationDeg)
                Toast.makeText(this, "方向已切换为自动挡 (跟随手机转动)", Toast.LENGTH_SHORT).show()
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

        // Pinch-to-zoom + Tap-to-focus on viewfinder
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

        val tapDetector = GestureDetector(
            this,
            object : GestureDetector.SimpleOnGestureListener() {
                override fun onSingleTapConfirmed(e: MotionEvent): Boolean {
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
            },
        )

        binding.previewSurface.setOnTouchListener { _, ev ->
            scaleDetector.onTouchEvent(ev)
            if (!scaleDetector.isInProgress) {
                tapDetector.onTouchEvent(ev)
            }
            true
        }
    }

    private fun setupSurface() {
        binding.previewSurface.addOnLayoutChangeListener { v, _, _, _, _, _, _, _, _ ->
            val lp = binding.viewfinderOverlay.layoutParams
            if (lp.width != v.width || lp.height != v.height) {
                lp.width = v.width
                lp.height = v.height
                binding.viewfinderOverlay.layoutParams = lp
            }
        }

        binding.previewSurface.holder.addCallback(object : SurfaceHolder.Callback {
            override fun surfaceCreated(holder: SurfaceHolder) {
                if (hasCameraPermission()) {
                    cameraEngine.attachPreview(holder)
                }
            }

            override fun surfaceChanged(holder: SurfaceHolder, format: Int, width: Int, height: Int) {}

            override fun surfaceDestroyed(holder: SurfaceHolder) {
                stopStreaming("界面已切换")
                cameraEngine.detachPreview()
            }
        })
    }

    // ------------------------------------------------------------------ Full UI Orientation Handling
    private fun shouldRotateUi(): Boolean {
        return rotationMode == "auto" || manualUiRotate
    }

    private fun applyCurrentUiRotation() {
        val targetUiAngle = if (shouldRotateUi()) {
            DeviceOrientationTracker.computeUiIconRotation(orientationTracker.deviceTiltDeg)
        } else {
            0f
        }
        currentUiIconAngle = targetUiAngle

        // 1. Rotate the entire settings drawer container cleanly (swaps W/H at 90/270!)
        binding.drawerRotator.setRotationAngle(targetUiAngle.toInt())

        // 2. Smoothly rotate all icons, play/stop button, zoom labels, dial labels & status icon
        val rotatableViews = buildList<View> {
            add(binding.btnTorch)
            add(binding.btnRotMode)
            add(binding.btnBlackout)
            add(binding.btnScanQr)
            add(binding.btnSwitchCam)
            add(binding.ivStreamAction)
            add(binding.ivStatusIcon)
            add(binding.tvBlackoutHint)
            addAll(zoomChipViews)
        }
        for (view in rotatableViews) {
            animateShortestRotation(view, targetUiAngle)
        }
        binding.zoomArcDial.labelRotationDeg = targetUiAngle
        binding.zoomMinimap.setBadgeRotation(targetUiAngle)

        if (isStreaming && rotationMode == "auto") {
            pushStatusToPc(0.0)
        }
    }

    private fun animateShortestRotation(view: View, targetDeg: Float) {
        val current = view.rotation
        val delta = ((targetDeg - current) % 360f + 540f) % 360f - 180f
        if (abs(delta) < 0.5f) return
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

    // ------------------------------------------------------------------ Streaming & Live Hot-Reconfig
    private fun applyStreamSpecSelection(width: Int, height: Int, fps: Int, bitrateKbps: Int) {
        selectedWidth = width
        selectedHeight = height
        selectedFps = fps
        selectedBitrateKbps = bitrateKbps

        prefs.streamWidth = width
        prefs.streamHeight = height
        prefs.streamFps = fps
        prefs.streamBitrateKbps = bitrateKbps

        cameraEngine.updateStreamGeometry(width, height, fps)
        binding.previewSurface.setAspectRatio(height, width)
        currentProfile?.let { rebuildSettingsPills(it) }
        updateSpecPillText()

        if (isStreaming) {
            hotReconfigureStream(width, height, fps, bitrateKbps)
        }
    }

    private fun hotReconfigureStream(width: Int, height: Int, fps: Int, bitrateKbps: Int) {
        try {
            cameraEngine.setEncoderSurface(null)
            encoder?.stop()
            encoder = null

            val enc = createEncoder(width, height, fps, bitrateKbps)
            encoder = enc
            val encSurface = enc.start()
            cameraEngine.updateStreamGeometry(width, height, fps)
            cameraEngine.setEncoderSurface(encSurface)

            streamClient.sendHello(buildHelloPayload())
            pushStatusToPc(0.0)
        } catch (e: Exception) {
            Toast.makeText(this, "切换规格失败: ${e.message}", Toast.LENGTH_LONG).show()
            stopStreaming("编码器重配失败")
        }
    }

    private fun createEncoder(width: Int, height: Int, fps: Int, bitrateKbps: Int): H264Encoder {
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
        )
    }

    private fun startStreaming() {
        if (!hasCameraPermission()) {
            ensureCameraPermission()
            return
        }
        val host = binding.etHost.text.toString().trim()
        val port = binding.etPort.text.toString().trim().toIntOrNull()
        if (host.isEmpty() || port == null || port !in 1..65535) {
            setDrawerExpanded(true)
            Toast.makeText(this, "请输入正确的电脑 IP 和端口", Toast.LENGTH_SHORT).show()
            return
        }

        prefs.host = host
        prefs.port = port

        setStatusUi(getString(R.string.status_connecting), R.drawable.ic_ms_wifi, R.color.vcam_warn)
        setStreamButtonState(StreamBtnState.CONNECTING)
        binding.etHost.isEnabled = false
        binding.etPort.isEnabled = false

        cameraEngine.updateStreamGeometry(selectedWidth, selectedHeight, selectedFps)
        encoder = createEncoder(selectedWidth, selectedHeight, selectedFps, selectedBitrateKbps)
        streamClient.connect(host, port, buildHelloPayload())
    }

    private fun onStreamConnected() {
        val enc = encoder ?: return
        try {
            val encSurface = enc.start()
            cameraEngine.setEncoderSurface(encSurface)
            isStreaming = true
            sentFrameCounter.set(0)
            setStatusUi(getString(R.string.status_streaming), R.drawable.ic_ms_wifi, R.color.vcam_success)
            setStreamButtonState(StreamBtnState.STREAMING)
            setDrawerExpanded(false)
            pushStatusToPc(0.0)
            mainHandler.removeCallbacks(telemetryRunnable)
            mainHandler.postDelayed(telemetryRunnable, 2000L)
        } catch (e: Exception) {
            stopStreaming("启动硬件编码器失败: ${e.message}")
        }
    }

    private fun onStreamDisconnected(reason: String) {
        stopStreaming(reason)
    }

    private fun stopStreaming(reason: String? = null) {
        isStreaming = false
        mainHandler.removeCallbacks(telemetryRunnable)
        cameraEngine.setEncoderSurface(null)
        encoder?.stop()
        encoder = null
        streamClient.disconnect()

        setStreamButtonState(StreamBtnState.IDLE)
        binding.etHost.isEnabled = true
        binding.etPort.isEnabled = true
        setStatusUi(reason ?: getString(R.string.status_idle), R.drawable.ic_ms_wifi_off, R.color.vcam_text_muted)
        binding.tvTelemetry.text = ""
    }

    // ------------------------------------------------------------------ PC Remote Control Commands
    private fun handlePcControlCommand(cmd: String, json: JSONObject) {
        when (cmd) {
            "switch_camera" -> {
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
                val fps = json.optInt("fps", selectedFps)
                val br = json.optInt("bitrate_kbps", selectedBitrateKbps)
                applyStreamSpecSelection(w, h, fps, br)
            }
            "set_rotation_mode" -> {
                val mode = json.optString("mode", "auto")
                val rot = if (json.has("rotation")) json.optInt("rotation", manualRotationDeg) else manualRotationDeg
                setRotationMode(mode, rot)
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
        binding.drawerRotator.visibility = if (expanded) View.VISIBLE else View.GONE
        binding.ivDrawerArrow.setImageResource(
            if (expanded) R.drawable.ic_ms_keyboard_arrow_up else R.drawable.ic_ms_keyboard_arrow_down,
        )
        if (expanded && zoomDialOpen) {
            setZoomDialOpen(false)
        }
    }

    private fun updateSpecPillText() {
        val label = when {
            selectedWidth >= 3800 -> "4K"
            selectedWidth >= 2500 -> "2K"
            selectedWidth >= 1900 -> "1080p"
            selectedWidth >= 1200 -> "720p"
            else -> "480p"
        }
        binding.tvSpecPill.text = "$label · ${selectedFps}fps"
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

    private fun setStatusUi(text: String, iconRes: Int, tintRes: Int) {
        binding.tvStatus.text = text
        binding.ivStatusIcon.setImageResource(iconRes)
        binding.ivStatusIcon.setColorFilter(ContextCompat.getColor(this, tintRes))
    }

    private fun enterBlackoutMode() {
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
    }

    private fun hasCameraPermission(): Boolean {
        return ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED
    }

    private fun ensureCameraPermission() {
        if (!hasCameraPermission()) {
            cameraPermLauncher.launch(Manifest.permission.CAMERA)
        } else {
            attachSurfaceIfReady()
        }
    }

    private fun attachSurfaceIfReady() {
        val holder = binding.previewSurface.holder
        if (holder.surface != null && holder.surface.isValid) {
            cameraEngine.attachPreview(holder)
        }
    }

    override fun onDestroy() {
        super.onDestroy()
        orientationTracker.disable()
        stopStreaming()
        cameraEngine.stopAll()
    }
}
