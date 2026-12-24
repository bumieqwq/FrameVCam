package com.vcam.android.camera

import android.annotation.SuppressLint
import android.content.Context
import android.graphics.Rect
import android.graphics.SurfaceTexture
import android.hardware.camera2.CameraAccessException
import android.hardware.camera2.CameraCaptureSession
import android.hardware.camera2.CameraCharacteristics
import android.hardware.camera2.CameraConstrainedHighSpeedCaptureSession
import android.hardware.camera2.CameraDevice
import android.hardware.camera2.CameraManager
import android.hardware.camera2.CaptureRequest
import android.hardware.camera2.params.MeteringRectangle
import android.hardware.camera2.params.OutputConfiguration
import android.hardware.camera2.params.SessionConfiguration
import android.os.Build
import android.os.Handler
import android.os.HandlerThread
import android.os.SystemClock
import android.util.Log
import android.util.Size
import android.view.Surface
import java.util.concurrent.atomic.AtomicLong

/**
 * Race-free Camera2 engine backed by TextureView SurfaceTexture:
 * - Synchronously configures SurfaceTexture buffer size before creating Surface & CaptureSession (zero distortion).
 * - Atomic `reconfigureStreaming()` on bgHandler eliminates double-session races on hot-reconfig.
 * - Pre-checks physical multi-cam dual-stream with landscape sizes and API 29+ isSessionConfigurationSupported.
 */
class Camera2StreamEngine(
    context: Context,
    private val onCapabilitiesReady: (CameraCapabilityProfile, Size) -> Unit,
    private val onPreviewSizeChanged: (Size) -> Unit,
    private val onMinimapModeChanged: (liveAvailable: Boolean, minimapBufferSize: Size) -> Unit,
    private val onCameraError: (String) -> Unit,
    private val onCameraPreempted: (String) -> Unit = {},
    private val onCameraRecovered: () -> Unit = {},
    private val onHighSpeedFallback: (Int, Boolean) -> Unit = { _, _ -> },
) {
    private val cameraManager = context.getSystemService(Context.CAMERA_SERVICE) as CameraManager
    private var bgThread: HandlerThread? = null
    private var bgHandler: Handler? = null

    private var cameraDevice: CameraDevice? = null
    private var captureSession: CameraCaptureSession? = null
    private var requestBuilder: CaptureRequest.Builder? = null
    private val sessionGeneration = AtomicLong(0L)

    private var previewTexture: SurfaceTexture? = null
    private var previewSurface: Surface? = null
    private var encoderSurface: Surface? = null

    private var minimapTexture: SurfaceTexture? = null
    private var minimapSurface: Surface? = null
    private var widePhysicalCameraId: String? = null
    private var mainPhysicalCameraId: String? = null
    private var activeCameraId: String? = null
    private var usingPhysicalHighSpeedOverride: Boolean = false
    private var minimapBufferSize: Size = Size(640, 360)
    private var liveMinimapSupported: Boolean = false

    private var activeArraySize: Rect? = null
    private var currentCharacteristics: CameraCharacteristics? = null
    private var currentPreviewSize: Size = Size(1280, 720)
    @Volatile
    private var configuringHighSpeed: Boolean = false
    @Volatile
    private var lastHighSpeedAttemptMs: Long = 0L
    @Volatile
    private var highSpeedFallbackDispatched: Boolean = false
    private val highSpeedRejectedCameraIds = mutableSetOf<String>()

    var capabilities: CameraCapabilityProfile? = null
        private set

    var useBackCamera: Boolean = true
        private set
    var torchEnabled: Boolean = false
        private set
    var hasFlash: Boolean = false
        private set
    var zoomMin: Float = 1.0f
        private set
    var zoomMax: Float = 1.0f
        private set
    var currentZoom: Float = 1.0f
        private set
    var sensorOrientation: Int = 90
        private set
    var isCameraPreempted: Boolean = false
        private set
    var targetFps: Int = 30
    var desiredStreamWidth: Int = 1920
    var desiredStreamHeight: Int = 1080

    fun startThread() {
        if (bgThread != null) return
        bgThread = HandlerThread("vcam-camera2").also {
            it.start()
            bgHandler = Handler(it.looper)
        }
    }

    fun stopAll() {
        val h = bgHandler
        if (h != null) {
            h.post { closeCameraInternal() }
        } else {
            closeCameraInternal()
        }
        bgThread?.quitSafely()
        try {
            bgThread?.join(1000)
        } catch (_: InterruptedException) {
        }
        bgThread = null
        bgHandler = null
    }

    fun attachPreview(surfaceTexture: SurfaceTexture) {
        startThread()
        bgHandler?.post {
            previewTexture = surfaceTexture
            openCameraInternal(useBackCamera)
        }
    }

    fun detachPreview() {
        bgHandler?.post {
            previewTexture = null
            encoderSurface = null
            minimapSurface = null
            closeCameraInternal()
        }
    }

    /** Re-acquires the camera after another app preempted or disconnected it. */
    fun reacquireCamera() {
        startThread()
        bgHandler?.post {
            if (previewTexture == null) return@post
            openCameraInternal(useBackCamera)
        }
    }

    /**
     * Atomically updates preview buffer size, FPS range, and optional MediaCodec encoderSurface
     * inside a single serialized CaptureSession rebuild on bgHandler (zero double-session race).
     */
    fun reconfigureStreaming(
        width: Int,
        height: Int,
        fps: Int,
        newEncoderSurface: Surface?,
        onDone: (() -> Unit)? = null,
    ) {
        startThread()
        bgHandler?.post {
            desiredStreamWidth = width
            desiredStreamHeight = height
            targetFps = fps
            encoderSurface = newEncoderSurface

            val chars = currentCharacteristics
            if (chars != null) {
                val useHighSpeed = newEncoderSurface != null &&
                    capabilities?.requiresHighSpeedSession(width, height, fps) == true
                val mainPhys = mainPhysicalCameraId

                // On logical multi-cameras, prefer the matching primary physical sensor when entering
                // SESSION_HIGH_SPEED for broader hardware compatibility.
                if (useHighSpeed &&
                    mainPhys != null &&
                    !usingPhysicalHighSpeedOverride &&
                    mainPhys !in highSpeedRejectedCameraIds
                ) {
                    Log.i(TAG, "Promoting high-speed ${width}x${height}@${fps}fps from logical=$activeCameraId to physical=$mainPhys")
                    openCameraInternal(useBackCamera, overrideCameraId = mainPhys)
                    onDone?.invoke()
                    return@post
                }
                if (!useHighSpeed && usingPhysicalHighSpeedOverride) {
                    Log.i(TAG, "Returning from physical high-speed sensor=$activeCameraId to logical camera")
                    openCameraInternal(useBackCamera, overrideCameraId = null)
                    onDone?.invoke()
                    return@post
                }

                val chosen = if (useHighSpeed) {
                    // Camera2 CONSTRAINED_HIGH_SPEED_VIDEO requires preview & encoder surfaces to share the exact high-speed size
                    Size(width, height)
                } else {
                    val map = chars.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP)
                    val previewSizes = map?.getOutputSizes(SurfaceTexture::class.java)?.toList().orEmpty()
                    CameraCapabilities.chooseBestPreviewSize(previewSizes, width, height)
                }
                val changed = (chosen != currentPreviewSize)
                currentPreviewSize = chosen
                if (changed || previewSurface?.isValid != true) {
                    rebuildPreviewSurface()
                } else {
                    try {
                        previewTexture?.setDefaultBufferSize(chosen.width, chosen.height)
                    } catch (_: Exception) {
                    }
                }
                onPreviewSizeChanged(chosen)
            }

            if (cameraDevice != null && previewSurface?.isValid == true) {
                createSessionInternal()
            }
            onDone?.invoke()
        }
    }

    fun setMinimapTexture(surfaceTexture: SurfaceTexture?) {
        bgHandler?.post {
            minimapTexture = surfaceTexture
            releaseMinimapSurface()
            if (surfaceTexture == null) {
                if (cameraDevice != null && previewSurface?.isValid == true) {
                    createSessionInternal()
                }
                return@post
            }
            if (!liveMinimapSupported || widePhysicalCameraId == null) {
                onMinimapModeChanged(false, minimapBufferSize)
                return@post
            }
            surfaceTexture.setDefaultBufferSize(minimapBufferSize.width, minimapBufferSize.height)
            minimapSurface = Surface(surfaceTexture)
            if (cameraDevice != null && previewSurface?.isValid == true) {
                createSessionInternal()
            }
        }
    }

    /**
     * Safely switches front/back camera: detaches old encoderSurface first so the new lens
     * never tries to configure an unsupported resolution from the previous lens.
     */
    fun switchCamera() {
        startThread()
        bgHandler?.post {
            useBackCamera = !useBackCamera
            torchEnabled = false
            currentZoom = 1.0f
            encoderSurface = null
            usingPhysicalHighSpeedOverride = false
            mainPhysicalCameraId = null
            releaseMinimapSurface()
            openCameraInternal(useBackCamera)
        }
    }

    fun setBackCamera(back: Boolean) {
        if (useBackCamera != back) {
            useBackCamera = back
            torchEnabled = false
            currentZoom = 1.0f
        }
    }

    fun setTorch(enabled: Boolean): Boolean {
        if (!hasFlash) {
            torchEnabled = false
            return false
        }
        torchEnabled = enabled
        bgHandler?.post { updateRepeatingRequestInternal() }
        return torchEnabled
    }

    fun setZoomRatio(ratio: Float) {
        currentZoom = ratio.coerceIn(zoomMin, zoomMax)
        bgHandler?.post { updateRepeatingRequestInternal() }
    }

    fun triggerTapFocus(nx: Float, ny: Float) {
        bgHandler?.post {
            val session = captureSession ?: return@post
            val builder = requestBuilder ?: return@post
            val handler = bgHandler ?: return@post
            val rect = activeArraySize ?: return@post

            try {
                val sensorX: Int
                val sensorY: Int
                when (sensorOrientation) {
                    90 -> {
                        sensorX = (ny * rect.width()).toInt()
                        sensorY = ((1f - nx) * rect.height()).toInt()
                    }
                    270 -> {
                        sensorX = ((1f - ny) * rect.width()).toInt()
                        sensorY = (nx * rect.height()).toInt()
                    }
                    else -> {
                        sensorX = (nx * rect.width()).toInt()
                        sensorY = (ny * rect.height()).toInt()
                    }
                }

                val half = (minOf(rect.width(), rect.height()) * 0.08f).toInt().coerceAtLeast(64)
                val left = (sensorX - half).coerceIn(0, (rect.width() - 2).coerceAtLeast(0))
                val top = (sensorY - half).coerceIn(0, (rect.height() - 2).coerceAtLeast(0))
                val right = (sensorX + half).coerceIn(left + 1, rect.width())
                val bottom = (sensorY + half).coerceIn(top + 1, rect.height())
                val metering = arrayOf(
                    MeteringRectangle(left, top, right - left, bottom - top, MeteringRectangle.METERING_WEIGHT_MAX - 1),
                )

                builder.set(CaptureRequest.CONTROL_AF_REGIONS, metering)
                builder.set(CaptureRequest.CONTROL_AE_REGIONS, metering)
                builder.set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_AUTO)
                builder.set(CaptureRequest.CONTROL_AF_TRIGGER, CaptureRequest.CONTROL_AF_TRIGGER_START)
                session.capture(builder.build(), null, handler)

                builder.set(CaptureRequest.CONTROL_AF_TRIGGER, CaptureRequest.CONTROL_AF_TRIGGER_IDLE)
                builder.set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_VIDEO)
                if (session is CameraConstrainedHighSpeedCaptureSession) {
                val burst = session.createHighSpeedRequestList(builder.build())
                session.setRepeatingBurst(burst, null, handler)
            } else {
                session.setRepeatingRequest(builder.build(), null, handler)
            }
            } catch (e: Exception) {
                Log.w(TAG, "triggerTapFocus warning: ${e.message}")
            }
        }
    }

    @SuppressLint("MissingPermission")
    private fun openCameraInternal(back: Boolean, overrideCameraId: String? = null) {
        closeCameraInternal()
        if (previewTexture == null) return

        val cameraId = overrideCameraId ?: selectCameraId(back) ?: run {
            onCameraError("未找到可用的手机摄像头")
            return
        }
        val isPhysicalOverride = (overrideCameraId != null)
        usingPhysicalHighSpeedOverride = isPhysicalOverride

        val chars = try {
            cameraManager.getCameraCharacteristics(cameraId)
        } catch (e: Exception) {
            if (isPhysicalOverride) {
                Log.w(TAG, "Physical override $cameraId unavailable (${e.message}); falling back to logical camera")
                highSpeedRejectedCameraIds.add(cameraId)
                openCameraInternal(back, overrideCameraId = null)
                return
            }
            onCameraError("无法读取摄像头参数: ${e.message}")
            return
        }
        activeCameraId = cameraId
        currentCharacteristics = chars
        if (!isPhysicalOverride) {
            widePhysicalCameraId = detectWidePhysicalCameraId(chars)
            mainPhysicalCameraId = detectMainPhysicalCameraId(chars)
        }
        Log.i(
            TAG,
            "Opening cameraId=$cameraId (override=$isPhysicalOverride, cameraIdList=${cameraManager.cameraIdList.joinToString(",")}, " +
                "mainPhysical=$mainPhysicalCameraId, widePhysical=$widePhysicalCameraId)",
        )
        liveMinimapSupported = !isPhysicalOverride &&
            Build.VERSION.SDK_INT >= Build.VERSION_CODES.P &&
            widePhysicalCameraId != null
        if (liveMinimapSupported && widePhysicalCameraId != null) {
            try {
                val pChars = cameraManager.getCameraCharacteristics(widePhysicalCameraId!!)
                minimapBufferSize = CameraCapabilities.chooseBestMinimapSize(pChars)
            } catch (_: Exception) {
                minimapBufferSize = Size(640, 360)
            }
        }

        val rawProfile = CameraCapabilities.probe(chars)
        val profile = if (cameraId in highSpeedRejectedCameraIds) {
            rawProfile.withoutHighSpeed()
        } else {
            rawProfile
        }
        if (!isPhysicalOverride) {
            capabilities = profile
        }
        hasFlash = profile.hasFlash
        sensorOrientation = chars.get(CameraCharacteristics.SENSOR_ORIENTATION) ?: 90
        activeArraySize = chars.get(CameraCharacteristics.SENSOR_INFO_ACTIVE_ARRAY_SIZE)
        zoomMin = profile.zoomMin
        zoomMax = profile.zoomMax
        currentZoom = currentZoom.coerceIn(zoomMin, zoomMax)

        val chosenPreview = if (isPhysicalOverride) {
            Size(desiredStreamWidth, desiredStreamHeight)
        } else {
            val map = chars.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP)
            val previewSizes = map?.getOutputSizes(SurfaceTexture::class.java)?.toList().orEmpty()
            CameraCapabilities.chooseBestPreviewSize(previewSizes, desiredStreamWidth, desiredStreamHeight)
        }
        currentPreviewSize = chosenPreview
        rebuildPreviewSurface()
        onPreviewSizeChanged(chosenPreview)
        if (!isPhysicalOverride) {
            onCapabilitiesReady(profile, chosenPreview)
        }

        try {
            cameraManager.openCamera(
                cameraId,
                object : CameraDevice.StateCallback() {
                    override fun onOpened(camera: CameraDevice) {
                        val wasPreempted = isCameraPreempted
                        isCameraPreempted = false
                        cameraDevice = camera
                        createSessionInternal()
                        if (wasPreempted) {
                            onCameraRecovered()
                        }
                    }

                    override fun onDisconnected(camera: CameraDevice) {
                        camera.close()
                        if (cameraDevice === camera) {
                            cameraDevice = null
                            captureSession = null
                        }
                        isCameraPreempted = true
                        onCameraPreempted("摄像头已被其他应用占用")
                    }

                    override fun onError(camera: CameraDevice, error: Int) {
                        camera.close()
                        if (cameraDevice === camera) {
                            cameraDevice = null
                            captureSession = null
                        }
                        val recentHighSpeed = configuringHighSpeed ||
                            (lastHighSpeedAttemptMs > 0L && SystemClock.elapsedRealtime() - lastHighSpeedAttemptMs < 3000L)
                        if (recentHighSpeed) {
                            triggerHighSpeedFallbackOnce("CameraDevice error=$error during/after high-speed configure")
                            return
                        }
                        val preempted = error == ERROR_CAMERA_IN_USE ||
                            error == ERROR_MAX_CAMERAS_IN_USE ||
                            error == ERROR_CAMERA_DISABLED
                        if (preempted) {
                            isCameraPreempted = true
                            onCameraPreempted("摄像头正被其他应用占用 (code=$error)")
                        } else {
                            onCameraError("摄像头打开错误 (code=$error)")
                        }
                    }
                },
                bgHandler,
            )
        } catch (e: CameraAccessException) {
            if (e.reason == CameraAccessException.CAMERA_IN_USE ||
                e.reason == CameraAccessException.MAX_CAMERAS_IN_USE ||
                e.reason == CameraAccessException.CAMERA_DISABLED
            ) {
                isCameraPreempted = true
                onCameraPreempted("摄像头正被其他应用占用")
            } else {
                onCameraError("打开摄像头失败: ${e.message}")
            }
        } catch (e: Exception) {
            if (isPhysicalOverride) {
                Log.w(TAG, "openCamera($cameraId) failed (${e.message}); falling back to logical camera")
                highSpeedRejectedCameraIds.add(cameraId)
                openCameraInternal(back, overrideCameraId = null)
            } else {
                onCameraError("打开摄像头失败: ${e.message}")
            }
        }
    }

    private fun rebuildPreviewSurface() {
        try {
            previewSurface?.release()
        } catch (_: Exception) {
        }
        previewSurface = null
        val st = previewTexture ?: return
        // Synchronous buffer size setup BEFORE creating Surface -> eliminates SurfaceView async distortion race
        st.setDefaultBufferSize(currentPreviewSize.width, currentPreviewSize.height)
        previewSurface = Surface(st)
    }

    private fun releaseMinimapSurface() {
        try {
            minimapSurface?.release()
        } catch (_: Exception) {
        }
        minimapSurface = null
    }

    private fun selectCameraId(preferBack: Boolean): String? {
        val targetFacing = if (preferBack) {
            CameraCharacteristics.LENS_FACING_BACK
        } else {
            CameraCharacteristics.LENS_FACING_FRONT
        }
        var fallback: String? = null
        for (id in cameraManager.cameraIdList) {
            val chars = cameraManager.getCameraCharacteristics(id)
            val facing = chars.get(CameraCharacteristics.LENS_FACING)
            if (fallback == null) fallback = id
            if (facing == targetFacing) return id
        }
        return fallback
    }

    private fun detectWidePhysicalCameraId(chars: CameraCharacteristics): String? {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.P) return null
        val caps = chars.get(CameraCharacteristics.REQUEST_AVAILABLE_CAPABILITIES) ?: return null
        if (CameraCharacteristics.REQUEST_AVAILABLE_CAPABILITIES_LOGICAL_MULTI_CAMERA !in caps) {
            return null
        }
        val physicalIds = chars.physicalCameraIds
        if (physicalIds.size < 2) return null
        var bestId: String? = null
        var bestFocal = Float.MAX_VALUE
        for (pid in physicalIds) {
            try {
                val pChars = cameraManager.getCameraCharacteristics(pid)
                val f = pChars.get(CameraCharacteristics.LENS_INFO_AVAILABLE_FOCAL_LENGTHS)?.firstOrNull() ?: continue
                if (f < bestFocal) {
                    bestFocal = f
                    bestId = pid
                }
            } catch (_: Exception) {
            }
        }
        return bestId
    }

    private fun detectMainPhysicalCameraId(chars: CameraCharacteristics): String? {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.P) return null
        val caps = chars.get(CameraCharacteristics.REQUEST_AVAILABLE_CAPABILITIES) ?: return null
        if (CameraCharacteristics.REQUEST_AVAILABLE_CAPABILITIES_LOGICAL_MULTI_CAMERA !in caps) {
            return null
        }
        val physicalIds = chars.physicalCameraIds
        if (physicalIds.isEmpty()) return null
        val logicalFocal = chars.get(CameraCharacteristics.LENS_INFO_AVAILABLE_FOCAL_LENGTHS)?.firstOrNull()
        var bestId: String? = null
        var bestDiff = Float.MAX_VALUE
        for (pid in physicalIds) {
            try {
                val pChars = cameraManager.getCameraCharacteristics(pid)
                val f = pChars.get(CameraCharacteristics.LENS_INFO_AVAILABLE_FOCAL_LENGTHS)?.firstOrNull() ?: continue
                val diff = if (logicalFocal != null) kotlin.math.abs(f - logicalFocal) else -f
                if (diff < bestDiff) {
                    bestDiff = diff
                    bestId = pid
                }
            } catch (_: Exception) {
            }
        }
        return bestId
    }

    @Suppress("DEPRECATION")
    private fun createSessionInternal() {
        val device = cameraDevice ?: return
        val enc = encoderSurface?.takeIf { it.isValid }
        // Only enter CONSTRAINED_HIGH_SPEED_VIDEO when streaming (enc != null); idle preview stays cool & stable in regular mode
        val useHighSpeed = enc != null &&
            capabilities?.requiresHighSpeedSession(desiredStreamWidth, desiredStreamHeight, targetFps) == true
        if (useHighSpeed &&
            (currentPreviewSize.width != desiredStreamWidth || currentPreviewSize.height != desiredStreamHeight)
        ) {
            currentPreviewSize = Size(desiredStreamWidth, desiredStreamHeight)
            rebuildPreviewSurface()
            onPreviewSizeChanged(currentPreviewSize)
        }
        val pSurface = previewSurface ?: return
        if (!pSurface.isValid) return

        var mini = if (useHighSpeed) {
            null // High-speed sessions allow at most 2 surfaces (preview + encoder)
        } else {
            minimapSurface?.takeIf { it.isValid && liveMinimapSupported && widePhysicalCameraId != null }
        }

        try {
            val gen = sessionGeneration.incrementAndGet()
            captureSession?.close()
            captureSession = null
            configuringHighSpeed = useHighSpeed

            val callback = object : CameraCaptureSession.StateCallback() {
                override fun onConfigured(session: CameraCaptureSession) {
                    if (gen != sessionGeneration.get() || cameraDevice == null) {
                        try {
                            session.close()
                        } catch (_: Exception) {
                        }
                        return
                    }
                    configuringHighSpeed = false
                    captureSession = session
                    onMinimapModeChanged(mini != null, minimapBufferSize)
                    updateRepeatingRequestInternal(expectedGen = gen)
                }

                override fun onConfigureFailed(session: CameraCaptureSession) {
                    if (gen != sessionGeneration.get()) {
                        return
                    }
                    configuringHighSpeed = false
                    if (useHighSpeed) {
                        triggerHighSpeedFallbackOnce("High-speed session rejected by HAL at ${targetFps}fps")
                    } else if (mini != null) {
                        Log.w(TAG, "Physical minimap stream rejected by HAL; falling back to gyro-tracked minimap")
                        liveMinimapSupported = false
                        releaseMinimapSurface()
                        onMinimapModeChanged(false, minimapBufferSize)
                        createSessionInternal()
                    } else {
                        onCameraError("相机采集会话配置失败（请尝试降低分辨率或帧率）")
                    }
                }
            }

            if (useHighSpeed) {
                highSpeedFallbackDispatched = false
                lastHighSpeedAttemptMs = SystemClock.elapsedRealtime()
                val targets = mutableListOf(pSurface, enc!!)
                val builder = device.createCaptureRequest(CameraDevice.TEMPLATE_RECORD)
                targets.forEach { builder.addTarget(it) }
                val hsRange = capabilities?.chooseHighSpeedFpsRange(
                    desiredStreamWidth,
                    desiredStreamHeight,
                    targetFps,
                    hasRecorderSurface = true,
                ) ?: android.util.Range(targetFps, targetFps)
                builder.set(CaptureRequest.CONTROL_MODE, CaptureRequest.CONTROL_MODE_AUTO)
                builder.set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_VIDEO)
                builder.set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, hsRange)
                requestBuilder = builder

                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                    val sessionParams = device.createCaptureRequest(CameraDevice.TEMPLATE_RECORD).apply {
                        set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, hsRange)
                    }.build()
                    val plainConfigs = targets.map { OutputConfiguration(it) }
                    val plainSession = SessionConfiguration(
                        SessionConfiguration.SESSION_HIGH_SPEED,
                        plainConfigs,
                        { r -> bgHandler?.post(r) ?: r.run() },
                        callback,
                    ).apply { sessionParameters = sessionParams }

                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                        val supported = try {
                            device.isSessionConfigurationSupported(plainSession)
                        } catch (_: Exception) {
                            true
                        }
                        if (!supported) {
                            triggerHighSpeedFallbackOnce("isSessionConfigurationSupported=false at ${targetFps}fps")
                            return
                        }
                    }
                    Log.i(TAG, "Configuring SESSION_HIGH_SPEED camera=$activeCameraId ${desiredStreamWidth}x${desiredStreamHeight} fpsRange=$hsRange")
                    device.createCaptureSession(plainSession)
                } else {
                    device.createConstrainedHighSpeedCaptureSession(targets, callback, bgHandler)
                }
                return
            }

            if (mini != null && Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                val configs = mutableListOf(OutputConfiguration(pSurface))
                if (enc != null) configs.add(OutputConfiguration(enc))
                val miniCfg = OutputConfiguration(mini).apply {
                    setPhysicalCameraId(widePhysicalCameraId)
                }
                configs.add(miniCfg)
                val sessionConfig = SessionConfiguration(
                    SessionConfiguration.SESSION_REGULAR,
                    configs,
                    { r -> bgHandler?.post(r) ?: r.run() },
                    callback,
                )

                // API 29+ pre-check avoids triggering HAL errors on OEMs that block 3rd-party multi-cam
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q && !device.isSessionConfigurationSupported(sessionConfig)) {
                    Log.i(TAG, "Device reports multi-cam minimap unsupported; using gyro-tracked minimap")
                    liveMinimapSupported = false
                    releaseMinimapSurface()
                    mini = null
                    onMinimapModeChanged(false, minimapBufferSize)
                } else {
                    val template = if (enc != null) CameraDevice.TEMPLATE_RECORD else CameraDevice.TEMPLATE_PREVIEW
                    val builder = device.createCaptureRequest(template)
                    builder.addTarget(pSurface)
                    if (enc != null) builder.addTarget(enc)
                    builder.addTarget(mini)
                    requestBuilder = builder
                    device.createCaptureSession(sessionConfig)
                    return
                }
            }

            val targets = mutableListOf(pSurface)
            if (enc != null) targets.add(enc)
            val template = if (enc != null) CameraDevice.TEMPLATE_RECORD else CameraDevice.TEMPLATE_PREVIEW
            val builder = device.createCaptureRequest(template)
            targets.forEach { builder.addTarget(it) }
            val regularRange = capabilities?.chooseRegularFpsRange(
                desiredStreamWidth,
                desiredStreamHeight,
                targetFps,
            ) ?: android.util.Range(targetFps, targetFps)
            builder.set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, regularRange)
            requestBuilder = builder

            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                val configs = targets.map { OutputConfiguration(it) }
                val sessionParams = device.createCaptureRequest(template).apply {
                    set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, regularRange)
                }.build()
                val sessionConfig = SessionConfiguration(
                    SessionConfiguration.SESSION_REGULAR,
                    configs,
                    { r -> bgHandler?.post(r) ?: r.run() },
                    callback,
                ).apply {
                    sessionParameters = sessionParams
                }
                Log.i(TAG, "Configuring SESSION_REGULAR camera=$activeCameraId ${desiredStreamWidth}x${desiredStreamHeight} fpsRange=$regularRange")
                device.createCaptureSession(sessionConfig)
            } else {
                device.createCaptureSession(targets, callback, bgHandler)
            }
        } catch (e: Exception) {
            if (mini != null) {
                liveMinimapSupported = false
                releaseMinimapSurface()
                onMinimapModeChanged(false, minimapBufferSize)
                createSessionInternal()
            } else {
                onCameraError("创建相机采集会话异常: ${e.message}")
            }
        }
    }

    private fun updateRepeatingRequestInternal(expectedGen: Long? = null) {
        if (expectedGen != null && expectedGen != sessionGeneration.get()) return
        val session = captureSession ?: return
        val builder = requestBuilder ?: return
        val handler = bgHandler ?: return

        try {
            builder.set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_VIDEO)
            val isHighSpeed = session is CameraConstrainedHighSpeedCaptureSession
            val bestRange = if (isHighSpeed) {
                capabilities?.chooseHighSpeedFpsRange(
                    desiredStreamWidth,
                    desiredStreamHeight,
                    targetFps,
                    hasRecorderSurface = encoderSurface?.isValid == true,
                ) ?: android.util.Range(targetFps, targetFps)
            } else {
                capabilities?.chooseRegularFpsRange(
                    desiredStreamWidth,
                    desiredStreamHeight,
                    targetFps,
                ) ?: CameraCapabilities.chooseBestFpsRange(
                    targetFps,
                    capabilities?.fpsRanges.orEmpty(),
                )
            }
            builder.set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, bestRange)
            builder.set(
                CaptureRequest.FLASH_MODE,
                if (torchEnabled && hasFlash) CaptureRequest.FLASH_MODE_TORCH else CaptureRequest.FLASH_MODE_OFF,
            )

            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                builder.set(CaptureRequest.CONTROL_ZOOM_RATIO, currentZoom)
            } else {
                val rect = activeArraySize
                if (rect != null && currentZoom > 1.0f) {
                    val cropW = (rect.width() / currentZoom).toInt()
                    val cropH = (rect.height() / currentZoom).toInt()
                    val left = (rect.width() - cropW) / 2
                    val top = (rect.height() - cropH) / 2
                    builder.set(CaptureRequest.SCALER_CROP_REGION, Rect(left, top, left + cropW, top + cropH))
                } else if (rect != null) {
                    builder.set(CaptureRequest.SCALER_CROP_REGION, rect)
                }
            }

            if (session is CameraConstrainedHighSpeedCaptureSession) {
                val burst = session.createHighSpeedRequestList(builder.build())
                session.setRepeatingBurst(burst, null, handler)
            } else {
                session.setRepeatingRequest(builder.build(), null, handler)
            }
        } catch (e: Exception) {
            Log.w(TAG, "updateRepeatingRequest failed: ${e.message}")
        }
    }

    private fun triggerHighSpeedFallbackOnce(reason: String) {
        if (highSpeedFallbackDispatched) return
        highSpeedFallbackDispatched = true
        configuringHighSpeed = false
        lastHighSpeedAttemptMs = 0L
        activeCameraId?.let { highSpeedRejectedCameraIds.add(it) }
        if (usingPhysicalHighSpeedOverride) {
            selectCameraId(useBackCamera)?.let { highSpeedRejectedCameraIds.add(it) }
        }
        usingPhysicalHighSpeedOverride = false
        val safeFps = capabilities?.maxRegularFps() ?: 30
        capabilities = capabilities?.withoutHighSpeed()
        targetFps = safeFps
        Log.w(TAG, "$reason; disabling high-speed on camera=$activeCameraId and reopening at ${safeFps}fps")
        closeCameraInternal()
        onHighSpeedFallback(safeFps, true)
        bgHandler?.postDelayed({ openCameraInternal(useBackCamera, overrideCameraId = null) }, 180L)
    }

    private fun closeCameraInternal() {
        sessionGeneration.incrementAndGet()
        try {
            captureSession?.close()
        } catch (_: Exception) {
        }
        captureSession = null
        requestBuilder = null
        try {
            cameraDevice?.close()
        } catch (_: Exception) {
        }
        cameraDevice = null
        try {
            previewSurface?.release()
        } catch (_: Exception) {
        }
        previewSurface = null
        releaseMinimapSurface()
    }

    companion object {
        private const val TAG = "Camera2StreamEngine"
    }
}
