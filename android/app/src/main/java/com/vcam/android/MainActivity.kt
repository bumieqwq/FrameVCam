package com.vcam.android

import android.Manifest
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.GestureDetector
import android.view.MotionEvent
import android.view.SurfaceHolder
import android.view.View
import android.view.WindowManager
import android.widget.ArrayAdapter
import android.widget.SeekBar
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import com.journeyapps.barcodescanner.ScanContract
import com.journeyapps.barcodescanner.ScanOptions
import com.vcam.android.camera.Camera2StreamEngine
import com.vcam.android.camera.H264Encoder
import com.vcam.android.data.PrefsRepository
import com.vcam.android.databinding.ActivityMainBinding
import com.vcam.android.net.StreamClient
import com.vcam.android.protocol.VcamProtocol
import org.json.JSONObject
import java.util.concurrent.atomic.AtomicInteger

class MainActivity : AppCompatActivity() {

    private data class ResPreset(val label: String, val width: Int, val height: Int) {
        override fun toString(): String = label
    }

    private data class BitratePreset(val label: String, val bps: Int) {
        override fun toString(): String = label
    }

    private val resPresets = listOf(
        ResPreset("720p (推荐)", 1280, 720),
        ResPreset("1080p", 1920, 1080),
        ResPreset("480p (省流)", 854, 480),
    )
    private val fpsPresets = listOf(30, 24, 15)
    private val bitratePresets = listOf(
        BitratePreset("3.5 Mbps", 3_500_000),
        BitratePreset("2.0 Mbps", 2_000_000),
        BitratePreset("6.0 Mbps", 6_000_000),
    )

    private lateinit var binding: ActivityMainBinding
    private lateinit var prefs: PrefsRepository
    private lateinit var cameraEngine: Camera2StreamEngine
    private lateinit var streamClient: StreamClient
    private var encoder: H264Encoder? = null

    private val mainHandler = Handler(Looper.getMainLooper())
    private val sentFrameCounter = AtomicInteger(0)
    private var isStreaming = false
    private var panelVisible = true
    private var streamRotationOffset = 0
    private var savedBrightness = WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE

    private val telemetryRunnable = object : Runnable {
        override fun run() {
            if (isStreaming) {
                val fps = sentFrameCounter.getAndSet(0) / 2.0
                binding.tvTelemetry.text = String.format("%.1f FPS", fps)
                val br = bitratePresets[binding.spBitrate.selectedItemPosition].bps / 1000
                val facing = if (cameraEngine.useBackCamera) "back" else "front"
                streamClient.sendStatus(fps, br, facing, cameraEngine.torchEnabled)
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
        // Auto-connect right after scanning
        mainHandler.postDelayed({ startStreaming() }, 250L)
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)

        binding = ActivityMainBinding.inflate(layoutInflater)
        setContentView(binding.root)

        prefs = PrefsRepository(this)
        streamRotationOffset = prefs.streamRotationOffset

        cameraEngine = Camera2StreamEngine(this) { err ->
            runOnUiThread {
                Toast.makeText(this, err, Toast.LENGTH_SHORT).show()
            }
        }
        cameraEngine.setBackCamera(prefs.useBackCamera)

        streamClient = StreamClient(
            onConnected = {
                runOnUiThread { onStreamConnected() }
            },
            onDisconnected = { reason ->
                runOnUiThread { onStreamDisconnected(reason) }
            },
            onControlCommand = { cmd, json ->
                runOnUiThread { handlePcControlCommand(cmd, json) }
            },
        )

        setupSpinners()
        restorePrefs()
        setupListeners()
        setupSurface()
        ensureCameraPermission()
    }

    private fun setupSpinners() {
        binding.spResolution.adapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_dropdown_item,
            resPresets,
        )
        binding.spFps.adapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_dropdown_item,
            fpsPresets.map { "$it FPS" },
        )
        binding.spBitrate.adapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_dropdown_item,
            bitratePresets,
        )
    }

    private fun restorePrefs() {
        binding.etHost.setText(prefs.host)
        binding.etPort.setText(prefs.port.toString())
        binding.spResolution.setSelection(prefs.resolutionIndex.coerceIn(0, resPresets.lastIndex))
        binding.spFps.setSelection(prefs.fpsIndex.coerceIn(0, fpsPresets.lastIndex))
        binding.spBitrate.setSelection(prefs.bitrateIndex.coerceIn(0, bitratePresets.lastIndex))
    }

    private fun setupListeners() {
        binding.btnConnect.setOnClickListener {
            if (isStreaming || streamClient.isConnected) {
                stopStreaming("已手动断开")
            } else {
                startStreaming()
            }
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

        binding.btnTogglePanel.setOnClickListener {
            panelVisible = !panelVisible
            binding.bottomPanel.visibility = if (panelVisible) View.VISIBLE else View.GONE
            binding.btnTogglePanel.setImageResource(
                if (panelVisible) R.drawable.ic_ms_visibility_outline else R.drawable.ic_ms_visibility_off_outline,
            )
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

        binding.previewSurface.setOnClickListener {
            cameraEngine.triggerAutoFocus()
        }

        binding.btnSwitchCam.setOnClickListener {
            cameraEngine.switchCamera()
            prefs.useBackCamera = cameraEngine.useBackCamera
            binding.seekZoom.progress = 0
            updateTorchIcon()
        }

        binding.btnTorch.setOnClickListener {
            cameraEngine.setTorch(!cameraEngine.torchEnabled)
            updateTorchIcon()
        }

        binding.btnRotateStream.setOnClickListener {
            streamRotationOffset = (streamRotationOffset + 90) % 360
            prefs.streamRotationOffset = streamRotationOffset
            Toast.makeText(this, "推流附加旋转: ${streamRotationOffset}°", Toast.LENGTH_SHORT).show()
        }

        binding.seekZoom.setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
            override fun onProgressChanged(seekBar: SeekBar?, progress: Int, fromUser: Boolean) {
                if (!fromUser) return
                val ratio = 1.0f + (cameraEngine.maxZoom - 1.0f) * (progress / 100.0f)
                cameraEngine.setZoomRatio(ratio)
            }

            override fun onStartTrackingTouch(seekBar: SeekBar?) {}
            override fun onStopTrackingTouch(seekBar: SeekBar?) {}
        })
    }

    private fun setupSurface() {
        binding.previewSurface.holder.addCallback(object : SurfaceHolder.Callback {
            override fun surfaceCreated(holder: SurfaceHolder) {
                if (hasCameraPermission()) {
                    cameraEngine.attachPreview(holder.surface)
                }
            }

            override fun surfaceChanged(holder: SurfaceHolder, format: Int, width: Int, height: Int) {}

            override fun surfaceDestroyed(holder: SurfaceHolder) {
                stopStreaming("界面已切换")
                cameraEngine.detachPreview()
            }
        })
    }

    private fun startStreaming() {
        if (!hasCameraPermission()) {
            ensureCameraPermission()
            return
        }
        val host = binding.etHost.text.toString().trim()
        val port = binding.etPort.text.toString().trim().toIntOrNull()
        if (host.isEmpty() || port == null || port !in 1..65535) {
            Toast.makeText(this, "请输入正确的电脑 IP 和端口", Toast.LENGTH_SHORT).show()
            return
        }

        val res = resPresets[binding.spResolution.selectedItemPosition]
        val fps = fpsPresets[binding.spFps.selectedItemPosition]
        val br = bitratePresets[binding.spBitrate.selectedItemPosition]

        prefs.host = host
        prefs.port = port
        prefs.resolutionIndex = binding.spResolution.selectedItemPosition
        prefs.fpsIndex = binding.spFps.selectedItemPosition
        prefs.bitrateIndex = binding.spBitrate.selectedItemPosition

        setStatusUi(getString(R.string.status_connecting), R.drawable.ic_ms_wifi, R.color.vcam_warn)
        setConnectButtonUi(connectingOrActive = true)
        setStreamConfigEnabled(false)

        cameraEngine.targetFps = fps

        val enc = H264Encoder(
            width = res.width,
            height = res.height,
            fps = fps,
            bitrateBps = br.bps,
            onConfig = { cfg -> streamClient.sendVideoConfig(cfg) },
            onFrame = { data, isKey ->
                sentFrameCounter.incrementAndGet()
                streamClient.sendVideoFrame(data, streamRotationOffset, isKey)
            },
            onError = { err ->
                runOnUiThread { stopStreaming(err) }
            },
        )
        encoder = enc

        val hello = VcamProtocol.buildHelloPayload(
            device = "${Build.MANUFACTURER} ${Build.MODEL}".trim(),
            width = res.width,
            height = res.height,
            fps = fps,
            rotation = streamRotationOffset,
        )
        streamClient.connect(host, port, hello)
    }

    private fun onStreamConnected() {
        val enc = encoder ?: return
        try {
            val encSurface = enc.start()
            cameraEngine.setEncoderSurface(encSurface)
            isStreaming = true
            sentFrameCounter.set(0)
            setStatusUi(getString(R.string.status_streaming), R.drawable.ic_ms_wifi, R.color.vcam_success)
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

        setConnectButtonUi(connectingOrActive = false)
        setStreamConfigEnabled(true)
        setStatusUi(reason ?: getString(R.string.status_idle), R.drawable.ic_ms_wifi_off, R.color.vcam_text_muted)
        binding.tvTelemetry.text = "0 FPS"
    }

    private fun handlePcControlCommand(cmd: String, json: JSONObject) {
        when (cmd) {
            "switch_camera" -> {
                cameraEngine.switchCamera()
                prefs.useBackCamera = cameraEngine.useBackCamera
                binding.seekZoom.progress = 0
                updateTorchIcon()
            }
            "set_torch" -> {
                cameraEngine.setTorch(json.optBoolean("enabled", false))
                updateTorchIcon()
            }
            "set_zoom" -> {
                val ratio = json.optDouble("ratio", 1.0).toFloat()
                cameraEngine.setZoomRatio(ratio)
            }
            "request_keyframe" -> {
                encoder?.requestKeyFrame()
            }
        }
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

    private fun updateTorchIcon() {
        binding.btnTorch.setImageResource(
            if (cameraEngine.torchEnabled) R.drawable.ic_ms_flash_on else R.drawable.ic_ms_flash_off,
        )
    }

    private fun setStatusUi(text: String, iconRes: Int, tintRes: Int) {
        binding.tvStatus.text = text
        binding.ivStatusIcon.setImageResource(iconRes)
        binding.ivStatusIcon.setColorFilter(ContextCompat.getColor(this, tintRes))
    }

    private fun setConnectButtonUi(connectingOrActive: Boolean) {
        if (connectingOrActive) {
            binding.btnConnect.setBackgroundResource(R.drawable.bg_btn_danger)
            binding.ivConnectIcon.setImageResource(R.drawable.ic_ms_link_off)
            binding.tvConnectLabel.setText(R.string.btn_disconnect)
        } else {
            binding.btnConnect.setBackgroundResource(R.drawable.bg_btn_primary)
            binding.ivConnectIcon.setImageResource(R.drawable.ic_ms_link)
            binding.tvConnectLabel.setText(R.string.btn_connect)
        }
    }

    private fun setStreamConfigEnabled(enabled: Boolean) {
        binding.etHost.isEnabled = enabled
        binding.etPort.isEnabled = enabled
        binding.spResolution.isEnabled = enabled
        binding.spFps.isEnabled = enabled
        binding.spBitrate.isEnabled = enabled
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
        val surface = binding.previewSurface.holder.surface
        if (surface != null && surface.isValid) {
            cameraEngine.attachPreview(surface)
        }
    }

    override fun onDestroy() {
        super.onDestroy()
        stopStreaming()
        cameraEngine.stopAll()
    }
}
