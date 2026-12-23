package com.vcam.android.camera

import android.annotation.SuppressLint
import android.content.Context
import android.graphics.Rect
import android.hardware.camera2.CameraCaptureSession
import android.hardware.camera2.CameraCharacteristics
import android.hardware.camera2.CameraDevice
import android.hardware.camera2.CameraManager
import android.hardware.camera2.CaptureRequest
import android.os.Build
import android.os.Handler
import android.os.HandlerThread
import android.util.Log
import android.util.Range
import android.view.Surface

/**
 * Camera2 engine binding local preview Surface + optional MediaCodec InputSurface (zero-copy).
 */
class Camera2StreamEngine(
    context: Context,
    private val onCameraError: (String) -> Unit,
) {
    private val cameraManager = context.getSystemService(Context.CAMERA_SERVICE) as CameraManager
    private var bgThread: HandlerThread? = null
    private var bgHandler: Handler? = null

    private var cameraDevice: CameraDevice? = null
    private var captureSession: CameraCaptureSession? = null
    private var requestBuilder: CaptureRequest.Builder? = null

    private var previewSurface: Surface? = null
    private var encoderSurface: Surface? = null

    private var currentCameraId: String? = null
    private var activeArraySize: Rect? = null

    var useBackCamera: Boolean = true
        private set
    var torchEnabled: Boolean = false
        private set
    var hasFlash: Boolean = false
        private set
    var maxZoom: Float = 1.0f
        private set
    var currentZoom: Float = 1.0f
        private set
    var sensorOrientation: Int = 90
        private set
    var targetFps: Int = 30

    fun startThread() {
        if (bgThread != null) return
        bgThread = HandlerThread("vcam-camera2").also {
            it.start()
            bgHandler = Handler(it.looper)
        }
    }

    fun stopAll() {
        closeCamera()
        bgThread?.quitSafely()
        try {
            bgThread?.join(1000)
        } catch (_: InterruptedException) {
        }
        bgThread = null
        bgHandler = null
    }

    fun attachPreview(surface: Surface) {
        previewSurface = surface
        openCamera(useBackCamera)
    }

    fun detachPreview() {
        previewSurface = null
        closeCamera()
    }

    fun setEncoderSurface(surface: Surface?) {
        encoderSurface = surface
        if (cameraDevice != null && previewSurface != null) {
            createSession()
        }
    }

    fun switchCamera() {
        useBackCamera = !useBackCamera
        torchEnabled = false
        currentZoom = 1.0f
        openCamera(useBackCamera)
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
        updateRepeatingRequest()
        return torchEnabled
    }

    fun setZoomRatio(ratio: Float) {
        currentZoom = ratio.coerceIn(1.0f, maxZoom)
        updateRepeatingRequest()
    }

    fun triggerAutoFocus() {
        val session = captureSession ?: return
        val builder = requestBuilder ?: return
        val handler = bgHandler ?: return
        try {
            builder.set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_VIDEO)
            builder.set(CaptureRequest.CONTROL_AF_TRIGGER, CaptureRequest.CONTROL_AF_TRIGGER_START)
            session.capture(builder.build(), null, handler)
            builder.set(CaptureRequest.CONTROL_AF_TRIGGER, CaptureRequest.CONTROL_AF_TRIGGER_IDLE)
            session.setRepeatingRequest(builder.build(), null, handler)
        } catch (e: Exception) {
            Log.w(TAG, "triggerAutoFocus warning: ${e.message}")
        }
    }

    @SuppressLint("MissingPermission")
    fun openCamera(back: Boolean) {
        startThread()
        closeCamera()
        val pSurface = previewSurface ?: return
        if (!pSurface.isValid) return

        val cameraId = selectCameraId(back) ?: run {
            onCameraError("未找到可用的手机摄像头")
            return
        }
        currentCameraId = cameraId

        val chars = cameraManager.getCameraCharacteristics(cameraId)
        hasFlash = chars.get(CameraCharacteristics.FLASH_INFO_AVAILABLE) == true
        sensorOrientation = chars.get(CameraCharacteristics.SENSOR_ORIENTATION) ?: 90
        activeArraySize = chars.get(CameraCharacteristics.SENSOR_INFO_ACTIVE_ARRAY_SIZE)
        maxZoom = (chars.get(CameraCharacteristics.SCALER_AVAILABLE_MAX_DIGITAL_ZOOM) ?: 1.0f).coerceAtLeast(1.0f)
        currentZoom = currentZoom.coerceIn(1.0f, maxZoom)

        try {
            cameraManager.openCamera(
                cameraId,
                object : CameraDevice.StateCallback() {
                    override fun onOpened(camera: CameraDevice) {
                        cameraDevice = camera
                        createSession()
                    }

                    override fun onDisconnected(camera: CameraDevice) {
                        camera.close()
                        if (cameraDevice === camera) cameraDevice = null
                    }

                    override fun onError(camera: CameraDevice, error: Int) {
                        camera.close()
                        if (cameraDevice === camera) cameraDevice = null
                        onCameraError("摄像头打开错误 (code=$error)")
                    }
                },
                bgHandler,
            )
        } catch (e: Exception) {
            onCameraError("打开摄像头失败: ${e.message}")
        }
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

    @Suppress("DEPRECATION")
    private fun createSession() {
        val device = cameraDevice ?: return
        val pSurface = previewSurface ?: return
        if (!pSurface.isValid) return

        val targets = mutableListOf(pSurface)
        val enc = encoderSurface
        if (enc != null && enc.isValid) {
            targets.add(enc)
        }

        try {
            captureSession?.close()
            captureSession = null

            val template = if (enc != null) {
                CameraDevice.TEMPLATE_RECORD
            } else {
                CameraDevice.TEMPLATE_PREVIEW
            }
            val builder = device.createCaptureRequest(template)
            targets.forEach { builder.addTarget(it) }
            requestBuilder = builder

            device.createCaptureSession(
                targets,
                object : CameraCaptureSession.StateCallback() {
                    override fun onConfigured(session: CameraCaptureSession) {
                        if (cameraDevice == null) return
                        captureSession = session
                        updateRepeatingRequest()
                    }

                    override fun onConfigureFailed(session: CameraCaptureSession) {
                        onCameraError("相机采集会话配置失败")
                    }
                },
                bgHandler,
            )
        } catch (e: Exception) {
            onCameraError("创建相机采集会话异常: ${e.message}")
        }
    }

    private fun updateRepeatingRequest() {
        val session = captureSession ?: return
        val builder = requestBuilder ?: return
        val handler = bgHandler ?: return

        try {
            builder.set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_VIDEO)
            builder.set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, Range(targetFps.coerceAtMost(30), targetFps.coerceAtMost(30)))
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

            session.setRepeatingRequest(builder.build(), null, handler)
        } catch (e: Exception) {
            Log.w(TAG, "updateRepeatingRequest failed: ${e.message}")
        }
    }

    private fun closeCamera() {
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
    }

    companion object {
        private const val TAG = "Camera2StreamEngine"
    }
}
