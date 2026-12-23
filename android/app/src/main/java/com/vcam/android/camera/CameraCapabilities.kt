package com.vcam.android.camera

import android.graphics.SurfaceTexture
import android.hardware.camera2.CameraCharacteristics
import android.media.MediaCodec
import android.media.MediaCodecList
import android.media.MediaFormat
import android.os.Build
import android.util.Range
import android.util.Size
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.atan

data class VideoResolution(
    val width: Int,
    val height: Int,
    val label: String,
)

data class CameraCapabilityProfile(
    val resolutions: List<VideoResolution>,
    val fpsOptions: List<Int>,
    val bitrateKbpsOptions: List<Int>,
    val zoomMin: Float,
    val zoomMax: Float,
    val zoomPresets: List<Float>,
    val hasFlash: Boolean,
    val fpsRanges: List<Range<Int>>,
    val fovHorizontalDeg: Float = 65f,
    val fovVerticalDeg: Float = 40f,
)

/**
 * Dynamically probes real Camera2 + hardware MediaCodec (video/avc) limits per lens.
 */
object CameraCapabilities {

    // All standard 16:9 tiers use 16-byte aligned dimensions for strict Snapdragon/MediaTek compatibility
    private val STANDARD_16_9_TIERS = listOf(
        VideoResolution(848, 480, "480p"),
        VideoResolution(1280, 720, "720p"),
        VideoResolution(1920, 1080, "1080p"),
        VideoResolution(2560, 1440, "2K"),
        VideoResolution(3840, 2160, "4K"),
    )

    val STANDARD_BITRATES_KBPS = listOf(2000, 4000, 6000, 10000, 16000, 20000)

    fun probe(chars: CameraCharacteristics): CameraCapabilityProfile {
        val map = chars.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP)
        val cameraSizes = map?.getOutputSizes(MediaCodec::class.java)?.toList().orEmpty()
        val avcMax = queryMaxAvcEncoderSize()
        val resolutions = selectSupportedResolutions(cameraSizes, avcMax.first, avcMax.second)

        val aeRanges = chars.get(CameraCharacteristics.CONTROL_AE_AVAILABLE_TARGET_FPS_RANGES)
            ?.toList()
            .orEmpty()
        val fpsOptions = selectSupportedFps(aeRanges.map { it.lower to it.upper })

        val hasFlash = chars.get(CameraCharacteristics.FLASH_INFO_AVAILABLE) == true

        var zoomMin = 1.0f
        var zoomMax = (chars.get(CameraCharacteristics.SCALER_AVAILABLE_MAX_DIGITAL_ZOOM) ?: 1.0f)
            .coerceAtLeast(1.0f)

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            val range = chars.get(CameraCharacteristics.CONTROL_ZOOM_RATIO_RANGE)
            if (range != null) {
                zoomMin = range.lower.coerceAtMost(1.0f)
                zoomMax = range.upper.coerceAtLeast(1.0f)
            }
        }
        val zoomPresets = buildZoomPresets(zoomMin, zoomMax)
        val (fovH, fovV) = computeSensorFovDegrees(chars)

        return CameraCapabilityProfile(
            resolutions = resolutions,
            fpsOptions = fpsOptions,
            bitrateKbpsOptions = STANDARD_BITRATES_KBPS,
            zoomMin = zoomMin,
            zoomMax = zoomMax,
            zoomPresets = zoomPresets,
            hasFlash = hasFlash,
            fpsRanges = aeRanges,
            fovHorizontalDeg = fovH,
            fovVerticalDeg = fovV,
        )
    }

    fun selectSupportedResolutions(
        cameraSizes: List<Size>,
        encoderMaxW: Int,
        encoderMaxH: Int,
    ): List<VideoResolution> {
        val sizeSet = cameraSizes.map { it.width to it.height }.toSet()
        val maxCameraW = cameraSizes.maxOfOrNull { it.width } ?: 1920
        val maxCameraH = cameraSizes.maxOfOrNull { it.height } ?: 1080
        val out = mutableListOf<VideoResolution>()

        for (tier in STANDARD_16_9_TIERS) {
            val fitsEncoder = tier.width <= encoderMaxW && tier.height <= encoderMaxH
            val exactMatch = (tier.width to tier.height) in sizeSet
            val nearMatch = cameraSizes.firstOrNull { s ->
                abs(s.width - tier.width) <= 32 &&
                    abs(s.height - tier.height) <= 16 &&
                    s.width % 16 == 0 && s.height % 16 == 0
            }
            val fitsCameraBounds = tier.width <= maxCameraW && tier.height <= maxCameraH && tier.width <= 1920

            when {
                exactMatch && fitsEncoder -> out.add(tier)
                nearMatch != null && fitsEncoder -> out.add(VideoResolution(nearMatch.width, nearMatch.height, tier.label))
                fitsCameraBounds && fitsEncoder && tier.width in listOf(1280, 1920) -> out.add(tier)
            }
        }

        if (out.isEmpty()) {
            out.add(VideoResolution(1280, 720, "720p"))
        }
        return out.distinctBy { it.width to it.height }
    }

    fun selectSupportedFps(aeRanges: List<Pair<Int, Int>>): List<Int> {
        val candidates = listOf(24, 30, 60)
        val supported = candidates.filter { target ->
            aeRanges.any { (lo, hi) -> hi >= target && lo <= target }
        }
        return if (supported.isEmpty()) listOf(24, 30) else supported
    }

    fun chooseBestFpsRange(targetFps: Int, available: List<Range<Int>>): Range<Int> {
        if (available.isEmpty()) return Range(targetFps, targetFps)
        available.firstOrNull { it.lower == targetFps && it.upper == targetFps }?.let { return it }
        available.filter { it.upper == targetFps && it.lower <= targetFps }
            .maxByOrNull { it.lower }
            ?.let { return it }
        available.filter { it.lower <= targetFps && it.upper >= targetFps }
            .minByOrNull { it.upper - it.lower }
            ?.let { return it }
        return available.filter { it.upper <= targetFps }.maxByOrNull { it.upper }
            ?: available.first()
    }

    fun buildZoomPresets(zoomMin: Float, zoomMax: Float): List<Float> {
        val presets = mutableListOf<Float>()
        if (zoomMin <= 0.65f) {
            presets.add(((zoomMin * 10f).toInt() / 10f).coerceAtLeast(0.5f))
        }
        presets.add(1.0f)
        if (zoomMax >= 2.0f) presets.add(2.0f)
        if (zoomMax >= 3.0f) presets.add(3.0f)
        if (zoomMax >= 5.0f && presets.size < 4) presets.add(5.0f)
        return presets.distinct()
    }

    fun recommendedBitrateKbps(width: Int, height: Int, fps: Int): Int {
        val pixels = width.toLong() * height.toLong()
        val base = when {
            pixels >= 3840L * 2160L -> 16000
            pixels >= 2560L * 1440L -> 10000
            pixels >= 1920L * 1080L -> 6000
            pixels >= 1280L * 720L -> 4000
            else -> 2000
        }
        val scaled = if (fps >= 50) (base * 1.5).toInt() else base
        return STANDARD_BITRATES_KBPS.minByOrNull { abs(it - scaled) } ?: 6000
    }

    fun chooseBestPreviewSize(
        previewSizes: List<Size>,
        targetW: Int,
        targetH: Int,
    ): Size {
        if (previewSizes.isEmpty()) return Size(targetW.coerceAtMost(1920), targetH.coerceAtMost(1080))
        val targetRatio = targetW.toFloat() / targetH.toFloat()
        val cappedW = targetW.coerceAtMost(1920)
        val cappedH = targetH.coerceAtMost(1080)

        val sameAspect = previewSizes.filter { s ->
            s.width > s.height && abs((s.width.toFloat() / s.height.toFloat()) - targetRatio) < 0.03f
        }
        val pool = if (sameAspect.isNotEmpty()) sameAspect else previewSizes.filter { it.width >= it.height }
        val activePool = if (pool.isNotEmpty()) pool else previewSizes
        return activePool.filter { it.width <= cappedW && it.height <= cappedH }
            .maxByOrNull { it.width * it.height }
            ?: activePool.minByOrNull { abs(it.width - cappedW) + abs(it.height - cappedH) }
            ?: Size(cappedW, cappedH)
    }

    /**
     * Picks a genuine landscape small preview size (e.g., 640x360 or 640x480) supported by a physical camera.
     */
    fun chooseBestMinimapSize(chars: CameraCharacteristics): Size {
        val map = chars.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP)
        val sizes = map?.getOutputSizes(SurfaceTexture::class.java)?.toList().orEmpty()
        if (sizes.isEmpty()) return Size(640, 360)
        val landscape16x9 = sizes.filter { s ->
            s.width > s.height && s.width in 320..960 &&
                abs((s.width.toFloat() / s.height.toFloat()) - (16f / 9f)) < 0.05f
        }
        if (landscape16x9.isNotEmpty()) {
            return landscape16x9.minByOrNull { abs(it.width - 640) }!!
        }
        val landscapeSmall = sizes.filter { it.width > it.height && it.width in 320..960 }
        return landscapeSmall.minByOrNull { abs(it.width - 640) } ?: Size(640, 480)
    }

    private fun computeSensorFovDegrees(chars: CameraCharacteristics): Pair<Float, Float> {
        return try {
            val size = chars.get(CameraCharacteristics.SENSOR_INFO_PHYSICAL_SIZE)
            val focals = chars.get(CameraCharacteristics.LENS_INFO_AVAILABLE_FOCAL_LENGTHS)
            val f = focals?.firstOrNull() ?: return 65f to 40f
            if (size == null || f <= 0.1f) return 65f to 40f
            val hFov = (2.0 * atan((size.width / (2.0 * f))) * 180.0 / PI).toFloat().coerceIn(30f, 125f)
            val vFov = (2.0 * atan((size.height / (2.0 * f))) * 180.0 / PI).toFloat().coerceIn(20f, 100f)
            hFov to vFov
        } catch (_: Exception) {
            65f to 40f
        }
    }

    private fun queryMaxAvcEncoderSize(): Pair<Int, Int> {
        return try {
            val list = MediaCodecList(MediaCodecList.REGULAR_CODECS)
            var maxW = 1920
            var maxH = 1080
            for (info in list.codecInfos) {
                if (!info.isEncoder) continue
                if (info.supportedTypes.none { it.equals(MediaFormat.MIMETYPE_VIDEO_AVC, ignoreCase = true) }) {
                    continue
                }
                val vc = info.getCapabilitiesForType(MediaFormat.MIMETYPE_VIDEO_AVC).videoCapabilities
                    ?: continue
                maxW = maxOf(maxW, vc.supportedWidths.upper)
                maxH = maxOf(maxH, vc.supportedHeights.upper)
            }
            maxW to maxH
        } catch (_: Exception) {
            3840 to 2160
        }
    }
}
