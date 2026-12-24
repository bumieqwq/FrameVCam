package com.vcam.android

import android.Manifest
import android.content.Context
import android.content.pm.ApplicationInfo
import android.content.pm.PackageManager
import android.graphics.SurfaceTexture
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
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
import android.view.TextureView
import android.view.View
import android.view.WindowManager
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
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
    private lateinit var sensorManager: SensorManager
    private val abrController = AdaptiveBitrateController()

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
                binding.tvTelemetry.text = if (cameraPreempted) "待机" else String.format("%.1f FPS · %s", fps, brStr)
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
        sensorManager = getSystemService(Context.SENSOR_SERVICE) as SensorManager
        gyroSensor = sensorManager.getDefaultSensor(Sensor.TYPE_GYROSCOPE)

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
                        "该镜头系统驱动拒绝第三方高速模式，已自动切换至 ${fallbackFps} FPS 稳定推流",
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
        )
        streamClient.setTransportMode(transportMode)

        orientationTracker = DeviceOrientationTracker(this) { _ ->
            runOnUiThread { applyCurrentUiRotation() }
        }

        setupWindowInsets()
        setupListeners()
        setupMinimap()
        setupTextureView()
        updateRotationModeUi()
        updateSpecPillText()
        setDrawerExpanded(true)
        ensureCameraPermission()
    }

    override fun onResume() {
        super.onResume()
        orientationTracker.enable()
        updateGyroTrackingState()
        if (cameraPreempted && hasCameraPermission()) {
            // Auto-attempt smooth recovery when returning to foreground
            cameraEngine.reacquireCamera()
        }
    }

    override fun onPause() {
        super.onPause()
        orientationTracker.disable()
        stopGyroTracking()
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
            setStatusUi(getString(R.string.status_preempted), R.drawable.ic_ms_videocam_off_outline, R.color.vcam_warn)
            binding.tvTelemetry.text = "待机"
            pushStatusToPc(0.0)
        }
    }

    private fun handleCameraRecovered() {
        cameraPreempted = false
        binding.cameraPreemptedOverlay.visibility = View.GONE
        if (isStreaming) {
            setStatusUi(getString(R.string.status_streaming), R.drawable.ic_ms_wifi, R.color.vcam_success)
            hotReconfigureStream(selectedWidth, selectedHeight, selectedFps, activeBitrateKbps)
        }
    }

    private fun triggerReacquireCamera() {
        if (!hasCameraPermission()) {
            ensureCameraPermission()
            return
        }
        binding.tvPreemptedAction.text = "正在重新获取摄像头..."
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
        binding.previewSurface.setAspectRatio(selectedHeight, selectedWidth)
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
        binding.llResPills.removeAllViews()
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
            binding.llResPills.addView(pill)
        }

        binding.llFpsPills.removeAllViews()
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
            binding.llFpsPills.addView(pill)
        }

        rebuildBitratePills(profile)
        rebuildTransportPills()
        rebuildCodecPills(profile)
        rebuildRotationPills()
    }

    private fun rebuildCodecPills(profile: CameraCapabilityProfile) {
        binding.llCodecPills.removeAllViews()
        binding.llCodecPills.addView(
            makePillButton(getString(R.string.codec_auto), codecMode == "auto") {
                setCodecSelection("auto", selectedCodec)
            },
        )
        for (c in profile.codecs) {
            if (!c.hwEncode || c.name in rejectedCodecs) continue
            val label = when (c.name) {
                "hevc" -> "H.265 (HEVC)"
                "av1" -> "AV1"
                else -> "H.264 (AVC)"
            }
            val active = (codecMode == "manual" && selectedCodec == c.name)
            binding.llCodecPills.addView(
                makePillButton(label, active) {
                    setCodecSelection("manual", c.name)
                },
            )
        }
    }

    private fun rebuildBitratePills(profile: CameraCapabilityProfile) {
        binding.llBitratePills.removeAllViews()
        binding.llBitratePills.addView(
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
            binding.llBitratePills.addView(pill)
        }
    }

    private fun rebuildTransportPills() {
        binding.llTransportPills.removeAllViews()
        val items = listOf(
            "auto" to getString(R.string.transport_auto),
            "udp" to getString(R.string.transport_udp),
            "tcp" to getString(R.string.transport_tcp),
        )
        for ((mode, label) in items) {
            binding.llTransportPills.addView(
                makePillButton(label, transportMode == mode) {
                    setTransportMode(mode)
                },
            )
        }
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

    private fun setupWindowInsets() {
        val dp = resources.displayMetrics.density
        ViewCompat.setOnApplyWindowInsetsListener(binding.root) { _, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars())
            binding.topBar.setPadding(
                (12 * dp).toInt(),
                bars.top + (6 * dp).toInt(),
                (12 * dp).toInt(),
                (6 * dp).toInt(),
            )
            binding.bottomBar.setPadding(
                (32 * dp).toInt(),
                (14 * dp).toInt(),
                (32 * dp).toInt(),
                bars.bottom + (16 * dp).toInt(),
            )
            insets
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

        binding.drawerRotator.onOutsideTap = {
            if (drawerExpanded) setDrawerExpanded(false)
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
                    if (cameraPreempted) {
                        triggerReacquireCamera()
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

    private fun setupTextureView() {
        binding.viewfinderHost.addOnLayoutChangeListener { _, _, _, _, _, _, _, _, _ ->
            positionStatusPillForOrientation(currentUiIconAngle)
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
                stopStreaming("界面已切换")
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

    private fun applyCurrentUiRotation() {
        val targetUiAngle = if (shouldRotateUi()) {
            DeviceOrientationTracker.computeUiIconRotation(orientationTracker.deviceTiltDeg)
        } else {
            0f
        }
        currentUiIconAngle = targetUiAngle

        binding.drawerRotator.setRotationAngle(targetUiAngle.toInt())
        updateSpecPillText()

        val rotatableViews = buildList<View> {
            add(binding.btnTorch)
            add(binding.llLinkMetrics)
            add(binding.btnDrawerToggle)
            add(binding.btnRotMode)
            add(binding.btnBlackout)
            add(binding.btnScanQr)
            add(binding.btnSwitchCam)
            add(binding.ivStreamAction)
            add(binding.preemptedCard)
            add(binding.tvBlackoutHint)
            addAll(zoomChipViews)
        }
        for (view in rotatableViews) {
            animateShortestRotation(view, targetUiAngle)
        }
        positionStatusPillForOrientation(targetUiAngle)
        binding.zoomArcDial.labelRotationDeg = targetUiAngle
        binding.zoomMinimap.setBadgeRotation(targetUiAngle)

        if (isStreaming && rotationMode == "auto") {
            pushStatusToPc(0.0)
        }
    }

    /**
     * Rotates the entire statusPill and anchors it cleanly to the physical top-left corner
     * of the user's current viewing orientation with sub-pixel precision (zero clipping).
     */
    private fun positionStatusPillForOrientation(targetUiAngle: Float) {
        val hostW = binding.viewfinderHost.width.toFloat()
        val hostH = binding.viewfinderHost.height.toFloat()
        val pw = binding.statusPill.width.toFloat()
        val ph = binding.statusPill.height.toFloat()
        if (hostW <= 0f || hostH <= 0f || pw <= 0f || ph <= 0f) return

        val m = 12f * resources.displayMetrics.density
        val deg = ((targetUiAngle.toInt() % 360) + 360) % 360
        val tx: Float
        val ty: Float
        when (deg) {
            90 -> {
                // Physical top-left in CCW landscape is portrait top-right corner
                tx = hostW - m - (pw + ph) * 0.5f
                ty = m + (pw - ph) * 0.5f
            }
            270 -> {
                // Physical top-left in CW landscape is portrait bottom-left corner
                tx = m + (ph - pw) * 0.5f
                ty = hostH - m - (pw + ph) * 0.5f
            }
            180 -> {
                tx = hostW - m - pw
                ty = hostH - m - ph
            }
            else -> {
                tx = m
                ty = m
            }
        }
        binding.statusPill.pivotX = pw * 0.5f
        binding.statusPill.pivotY = ph * 0.5f
        binding.statusPill.translationX = tx
        binding.statusPill.translationY = ty
        animateShortestRotation(binding.statusPill, deg.toFloat())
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

        binding.previewSurface.setAspectRatio(height, width)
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
                    "编码器 ${failed.uppercase()} 初始化失败，已自动回退至 H.264 稳定推流",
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
            Toast.makeText(this, "切换规格失败: ${e.message}", Toast.LENGTH_LONG).show()
            oldEncoder?.stop()
            stopStreaming("编码器重配失败")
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

        if (!cameraPreempted) {
            encoder = createEncoder(selectedWidth, selectedHeight, selectedFps, activeBitrateKbps)
        }
        streamClient.connect(host, port, buildHelloPayload())
    }

    private fun onStreamConnected() {
        try {
            if (!cameraPreempted) {
                val enc = encoder ?: createEncoder(selectedWidth, selectedHeight, selectedFps, activeBitrateKbps).also {
                    encoder = it
                }
                val encSurface = enc.start()
                cameraEngine.reconfigureStreaming(selectedWidth, selectedHeight, selectedFps, encSurface)
                setStatusUi(getString(R.string.status_streaming), R.drawable.ic_ms_wifi, R.color.vcam_success)
            } else {
                setStatusUi(getString(R.string.status_preempted), R.drawable.ic_ms_videocam_off_outline, R.color.vcam_warn)
            }
            isStreaming = true
            sentFrameCounter.set(0)
            telemetryTickCount = 0
            Log.i(
                "VCamField",
                "StreamConnected res=${selectedWidth}x${selectedHeight}@${selectedFps}fps codec=$selectedCodec($codecMode) " +
                    "br=${activeBitrateKbps}kbps transport=${streamClient.activeTransport}",
            )
            setStreamButtonState(StreamBtnState.STREAMING)
            setDrawerExpanded(false)
            binding.llLinkMetrics.visibility = View.VISIBLE
            updateLinkMetricsUi(streamClient.latestRttMs, streamClient.latestLossPct)
            updateSpecPillText()
            pushStatusToPc(0.0)
            mainHandler.removeCallbacks(telemetryRunnable)
            mainHandler.postDelayed(telemetryRunnable, 1000L)
        } catch (e: Exception) {
            stopStreaming("启动硬件编码器失败: ${e.message}")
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
        binding.etHost.isEnabled = true
        binding.etPort.isEnabled = true
        setStatusUi(reason ?: getString(R.string.status_idle), R.drawable.ic_ms_wifi_off, R.color.vcam_text_muted)
        binding.tvTelemetry.text = ""
        binding.llLinkMetrics.visibility = View.INVISIBLE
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
        binding.statusPill.visibility = if (expanded) View.GONE else View.VISIBLE
        binding.ivDrawerArrow.setImageResource(
            if (expanded) R.drawable.ic_ms_keyboard_arrow_up else R.drawable.ic_ms_keyboard_arrow_down,
        )
        if (!expanded) {
            binding.statusPill.post { positionStatusPillForOrientation(currentUiIconAngle) }
        }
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
        val activeProto = if (isStreaming) streamClient.activeTransport.uppercase() else transportMode.uppercase()
        binding.tvTransportTag.text = activeProto
        val protoColor = when {
            isStreaming && streamClient.activeTransport == "udp" -> R.color.vcam_success
            isStreaming -> R.color.vcam_accent
            else -> R.color.vcam_text_muted
        }
        binding.tvTransportTag.setTextColor(ContextCompat.getColor(this, protoColor))

        val dp = resources.displayMetrics.density
        val isLandscapeUi = (currentUiIconAngle.toInt() == 90 || currentUiIconAngle.toInt() == 270)
        val tagLp = binding.tvTransportTag.layoutParams as LinearLayout.LayoutParams
        val arrowLp = binding.ivDrawerArrow.layoutParams as LinearLayout.LayoutParams
        if (isLandscapeUi) {
            // Compact vertical Cinema HUD micro-badge (fits completely inside 56dp fixed topBarRow with zero text clipping)
            binding.btnDrawerToggle.orientation = LinearLayout.VERTICAL
            binding.btnDrawerToggle.setPadding((8 * dp).toInt(), (4 * dp).toInt(), (8 * dp).toInt(), (3 * dp).toInt())
            binding.tvTransportTag.setTextSize(TypedValue.COMPLEX_UNIT_SP, 8.5f)
            tagLp.marginEnd = 0
            tagLp.bottomMargin = (1 * dp).toInt()
            binding.tvSpecPill.setTextSize(TypedValue.COMPLEX_UNIT_SP, 9.5f)
            binding.tvSpecPill.text = "$label\n${selectedFps}f"
            arrowLp.marginStart = 0
            arrowLp.width = (12 * dp).toInt()
            arrowLp.height = (12 * dp).toInt()
        } else {
            binding.btnDrawerToggle.orientation = LinearLayout.HORIZONTAL
            binding.btnDrawerToggle.setPadding((10 * dp).toInt(), (4 * dp).toInt(), (8 * dp).toInt(), (4 * dp).toInt())
            binding.tvTransportTag.setTextSize(TypedValue.COMPLEX_UNIT_SP, 9.5f)
            tagLp.marginEnd = (5 * dp).toInt()
            tagLp.bottomMargin = 0
            binding.tvSpecPill.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            binding.tvSpecPill.text = "$label · ${selectedFps}f"
            arrowLp.marginStart = (2 * dp).toInt()
            arrowLp.width = (16 * dp).toInt()
            arrowLp.height = (16 * dp).toInt()
        }
        binding.tvTransportTag.layoutParams = tagLp
        binding.ivDrawerArrow.layoutParams = arrowLp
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
        binding.statusPill.post { positionStatusPillForOrientation(currentUiIconAngle) }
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
        orientationTracker.disable()
        stopGyroTracking()
        stopStreaming()
        cameraEngine.stopAll()
    }
}
