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
    val fpsByResolution: Map<String, List<Int>> = emptyMap(),
    val highSpeedFpsRangesByResolution: Map<String, List<Pair<Int, Int>>> = emptyMap(),
    val vendorRegularFpsRangesByResolution: Map<String, List<Pair<Int, Int>>> = emptyMap(),
    val bitrateKbpsOptions: List<Int>,
    val zoomMin: Float,
    val zoomMax: Float,
    val zoomPresets: List<Float>,
    val hasFlash: Boolean,
    val fpsRanges: List<Range<Int>>,
    val fovHorizontalDeg: Float = 65f,
    val fovVerticalDeg: Float = 40f,
    val codecs: List<HardwareCodecInfo> = listOf(HardwareCodecInfo(name = "h264", hwEncode = true)),
) {
    fun fpsForResolution(width: Int, height: Int): List<Int> {
        return fpsByResolution["${width}x${height}"]?.takeIf { it.isNotEmpty() } ?: fpsOptions
    }

    fun requiresHighSpeedSession(width: Int, height: Int, fps: Int): Boolean {
        if (fps <= 60) return false
        val regularSupports = fpsRanges.any { it.lower <= fps && it.upper >= fps }
        if (regularSupports) return false
        val hsRanges = highSpeedFpsRangesByResolution["${width}x${height}"].orEmpty()
        return hsRanges.any { (lo, hi) -> lo <= fps && hi >= fps }
    }

    fun maxRegularFps(): Int {
        val regular = fpsRanges.map { it.upper }.filter { it <= 60 }.maxOrNull() ?: 30
        val vendor = vendorRegularFpsRangesByResolution.values.flatten()
            .map { it.second }.filter { it <= 60 }.maxOrNull() ?: regular
        return maxOf(regular, vendor).coerceIn(24, 60)
    }

    fun chooseRegularFpsRange(width: Int, height: Int, targetFps: Int): Range<Int> {
        val standardSupports = fpsRanges.any { it.lower <= targetFps && it.upper >= targetFps }
        if (!standardSupports) {
            val vendor = vendorRegularFpsRangesByResolution["${width}x${height}"].orEmpty()
            if (vendor.isNotEmpty()) {
                vendor.firstOrNull { it.first == targetFps && it.second == targetFps }
                    ?.let { return Range(it.first, it.second) }
                vendor.filter { it.second == targetFps && it.first <= targetFps }
                    .maxByOrNull { it.first }
                    ?.let { return Range(it.first, it.second) }
            }
        }
        return CameraCapabilities.chooseBestFpsRange(targetFps, fpsRanges)
    }

    /** Returns a copy with CONSTRAINED_HIGH_SPEED (>60 FPS) stripped after runtime HAL rejection. */
    fun withoutHighSpeed(): CameraCapabilityProfile {
        val safeFps = fpsOptions.filter { it <= 60 }.ifEmpty { listOf(maxRegularFps()) }
        val safeMap = fpsByResolution.mapValues { (_, list) ->
            list.filter { it <= 60 }.ifEmpty { listOf(maxRegularFps()) }
        }
        return copy(
            fpsOptions = safeFps,
            fpsByResolution = safeMap,
            highSpeedFpsRangesByResolution = emptyMap(),
        )
    }

    fun chooseHighSpeedFpsRange(width: Int, height: Int, targetFps: Int, hasRecorderSurface: Boolean = true): Range<Int> {
        val hs = highSpeedFpsRangesByResolution["${width}x${height}"].orEmpty()
        if (!hasRecorderSurface) {
            // Preview-only high-speed requests MUST use a variable range (lo < hi, e.g. [30, 120]) per Camera2 spec
            val variable = hs.filter { it.second == targetFps && it.first < targetFps }
                .minByOrNull { it.first }
            if (variable != null) return Range(variable.first, variable.second)
        }
        val exact = hs.firstOrNull { it.first == targetFps && it.second == targetFps }
        if (exact != null) return Range(exact.first, exact.second)
        val upperMatch = hs.filter { it.second == targetFps && it.first <= targetFps }
            .maxByOrNull { it.first }
        if (upperMatch != null) return Range(upperMatch.first, upperMatch.second)
        val containing = hs.filter { it.first <= targetFps && it.second >= targetFps }
            .minByOrNull { it.second - it.first }
        if (containing != null) return Range(containing.first, containing.second)
        return Range(targetFps, targetFps)
    }
}

/**
 * Dynamically probes real Camera2 regular + CONSTRAINED_HIGH_SPEED_VIDEO (90/120/240 FPS)
 * intersected with hardware MediaCodec (video/avc) limits per lens and per resolution.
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

    val FPS_CANDIDATES = listOf(24, 30, 60, 90, 120, 240)
    val STANDARD_BITRATES_KBPS = listOf(2000, 4000, 6000, 10000, 16000, 20000, 30000, 40000)
    const val MIN_BITRATE_KBPS = 500
    val MAX_BITRATE_KBPS: Int = STANDARD_BITRATES_KBPS.max()

    fun clampBitrateKbps(bitrateKbps: Int): Int {
        return bitrateKbps.coerceIn(MIN_BITRATE_KBPS, MAX_BITRATE_KBPS)
    }

    /**
     * When the user switches resolution or FPS, preserve their manually selected bitrate
     * (e.g. 40M) in manual mode; only apply auto-recommended bitrate in auto (ABR) mode.
     */
    fun resolveBitrateOnSpecChange(
        bitrateMode: String,
        currentBitrateKbps: Int,
        width: Int,
        height: Int,
        fps: Int,
    ): Int {
        if (bitrateMode == "manual") {
            return clampBitrateKbps(currentBitrateKbps)
        }
        return recommendedBitrateKbps(width, height, fps)
    }

    fun probe(chars: CameraCharacteristics): CameraCapabilityProfile {
        val map = chars.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP)
        val cameraSizes = map?.getOutputSizes(MediaCodec::class.java)?.toList().orEmpty()
        val avcMax = queryMaxAvcEncoderSize()
        val resolutions = selectSupportedResolutions(cameraSizes, avcMax.first, avcMax.second)

        val aeRanges = chars.get(CameraCharacteristics.CONTROL_AE_AVAILABLE_TARGET_FPS_RANGES)
            ?.toList()
            .orEmpty()
        val regularRangePairs = aeRanges.map { it.lower to it.upper }

        // Probe Camera2 CONSTRAINED_HIGH_SPEED_VIDEO sizes & FPS ranges (120 / 240 FPS on flagships)
        val hsRangesByRes = mutableMapOf<String, List<Pair<Int, Int>>>()
        val caps = chars.get(CameraCharacteristics.REQUEST_AVAILABLE_CAPABILITIES)
        val hasHighSpeedCap = caps != null &&
            CameraCharacteristics.REQUEST_AVAILABLE_CAPABILITIES_CONSTRAINED_HIGH_SPEED_VIDEO in caps
        if (hasHighSpeedCap && map != null) {
            try {
                for (hsSize in map.highSpeedVideoSizes.orEmpty()) {
                    val key = "${hsSize.width}x${hsSize.height}"
                    val ranges = map.getHighSpeedVideoFpsRangesFor(hsSize)
                        ?.map { it.lower to it.upper }
                        .orEmpty()
                    if (ranges.isNotEmpty()) {
                        hsRangesByRes[key] = ranges
                    }
                }
            } catch (_: Exception) {
            }
        }

        // Probe Qualcomm/OEM Camera2 extended 60 FPS stream tables when exposed by the device HAL
        val streamBasedTable = readVendorIntArray(chars, "org.quic.camera2.streamBasedFPS.info.StreamBasedFPSTable")
        val customHfrTable = readVendorIntArray(chars, "org.quic.camera2.customhfrfps.info.CustomHFRFpsTable")
        val vendorRegularByRes = parseExtendedRegularFpsTables(streamBasedTable, customHfrTable)

        val fpsByRes = buildPerResolutionFpsMap(
            resolutions = resolutions,
            regularAeRanges = regularRangePairs,
            highSpeedRangesByRes = hsRangesByRes,
            vendorRegularRangesByRes = vendorRegularByRes,
            encoderMaxFpsForSize = { w, h -> queryMaxAvcFpsForSize(w, h) },
        )
        val unionFps = fpsByRes.values.flatten().distinct().sorted()
            .ifEmpty { selectSupportedFps(regularRangePairs) }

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
        val hwCodecs = CodecCapabilities.probeHardwareEncoders()

        return CameraCapabilityProfile(
            resolutions = resolutions,
            fpsOptions = unionFps,
            fpsByResolution = fpsByRes,
            highSpeedFpsRangesByResolution = hsRangesByRes,
            vendorRegularFpsRangesByResolution = vendorRegularByRes,
            bitrateKbpsOptions = STANDARD_BITRATES_KBPS,
            zoomMin = zoomMin,
            zoomMax = zoomMax,
            zoomPresets = zoomPresets,
            hasFlash = hasFlash,
            fpsRanges = aeRanges,
            fovHorizontalDeg = fovH,
            fovVerticalDeg = fovV,
            codecs = hwCodecs,
        )
    }

    private fun readVendorIntArray(chars: CameraCharacteristics, keyName: String): IntArray? {
        // First check standard/exposed keys list
        try {
            val matched = chars.keys.firstOrNull { it.name == keyName }
            if (matched != null) {
                @Suppress("UNCHECKED_CAST")
                return chars.get(matched as CameraCharacteristics.Key<IntArray>)
            }
        } catch (_: Exception) {
        }
        // Query extended integer-array capability key when not listed in chars.keys
        return try {
            val ctor = CameraCharacteristics.Key::class.java.getConstructor(
                String::class.java,
                Class::class.java,
            )
            @Suppress("UNCHECKED_CAST")
            val key = ctor.newInstance(keyName, IntArray::class.java) as CameraCharacteristics.Key<IntArray>
            chars.get(key)
        } catch (_: Exception) {
            null
        }
    }

    /**
     * Parses Qualcomm/OEM extended stream-based FPS tables ([w, h, minFps, maxFps] tuples) and
     * extended HFR tables ([w, h, maxFps, flags] tuples) for regular-session high FPS (e.g. 60 FPS).
     */
    fun parseExtendedRegularFpsTables(
        streamBasedTable: IntArray?,
        customHfrTable: IntArray?,
    ): Map<String, List<Pair<Int, Int>>> {
        val out = LinkedHashMap<String, MutableList<Pair<Int, Int>>>()
        if (streamBasedTable != null && streamBasedTable.size >= 4) {
            var i = 0
            while (i + 3 < streamBasedTable.size) {
                val w = streamBasedTable[i]
                val h = streamBasedTable[i + 1]
                val lo = streamBasedTable[i + 2]
                val hi = streamBasedTable[i + 3]
                if (w > 0 && h > 0 && lo in 1..60 && hi in 31..60 && lo <= hi) {
                    val list = out.getOrPut("${w}x${h}") { mutableListOf() }
                    val pair = lo to hi
                    if (pair !in list) list.add(pair)
                }
                i += 4
            }
        }
        if (customHfrTable != null && customHfrTable.size >= 4) {
            var i = 0
            while (i + 3 < customHfrTable.size) {
                val w = customHfrTable[i]
                val h = customHfrTable[i + 1]
                val hi = customHfrTable[i + 2]
                if (w > 0 && h > 0 && hi in 31..60) {
                    val list = out.getOrPut("${w}x${h}") { mutableListOf() }
                    if ((hi to hi) !in list) list.add(hi to hi)
                    if ((30 to hi) !in list) list.add(30 to hi)
                }
                i += 4
            }
        }
        return out
    }

    /**
     * Pure-Kotlin helper computing valid FPS options per resolution by combining regular AE ranges,
     * extended regular FPS tables (e.g. 60 FPS), high-speed video ranges, and hardware AVC encoder limits.
     */
    fun buildPerResolutionFpsMap(
        resolutions: List<VideoResolution>,
        regularAeRanges: List<Pair<Int, Int>>,
        highSpeedRangesByRes: Map<String, List<Pair<Int, Int>>>,
        encoderMaxFpsForSize: (Int, Int) -> Int,
        vendorRegularRangesByRes: Map<String, List<Pair<Int, Int>>> = emptyMap(),
    ): Map<String, List<Int>> {
        val result = LinkedHashMap<String, List<Int>>()
        for (res in resolutions) {
            val key = "${res.width}x${res.height}"
            val encMax = encoderMaxFpsForSize(res.width, res.height).coerceAtLeast(30)
            val hsRanges = highSpeedRangesByRes[key].orEmpty()
            val vendorRanges = vendorRegularRangesByRes[key].orEmpty()
            val valid = FPS_CANDIDATES.filter { target ->
                if (target > encMax) return@filter false
                val okRegular = regularAeRanges.any { (lo, hi) -> lo <= target && hi >= target }
                val okVendorRegular = target <= 60 && vendorRanges.any { (lo, hi) -> lo <= target && hi >= target }
                // High-speed sessions require exact upper-bound FPS match (e.g. [30,120] supports 120fps, not 90fps)
                val okHighSpeed = hsRanges.any { (_, hi) -> hi == target }
                okRegular || okVendorRegular || okHighSpeed
            }
            result[key] = if (valid.isEmpty()) listOf(24, 30) else valid
        }
        return result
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
        val supported = FPS_CANDIDATES.filter { target ->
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
        val mult = when {
            fps >= 200 -> 2.8
            fps >= 100 -> 2.0
            fps >= 50 -> 1.5
            else -> 1.0
        }
        val scaled = (base * mult).toInt()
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

    private fun queryMaxAvcFpsForSize(width: Int, height: Int): Int {
        return try {
            val list = MediaCodecList(MediaCodecList.REGULAR_CODECS)
            var best = 60
            for (info in list.codecInfos) {
                if (!info.isEncoder) continue
                if (info.supportedTypes.none { it.equals(MediaFormat.MIMETYPE_VIDEO_AVC, ignoreCase = true) }) {
                    continue
                }
                val vc = info.getCapabilitiesForType(MediaFormat.MIMETYPE_VIDEO_AVC).videoCapabilities
                    ?: continue
                if (vc.isSizeSupported(width, height)) {
                    val upper = vc.getSupportedFrameRatesFor(width, height).upper.toInt()
                    if (upper > best) best = upper
                }
            }
            best
        } catch (_: Exception) {
            120
        }
    }

    enum class StreamReconfigAction {
        NO_OP,
        BITRATE_ONLY,
        FULL_RECONFIG,
    }

    /**
     * Prevent redundant encoder/Camera2 session teardowns when PC sends back-to-back commands
     * with unchanged `(width, height, fps)` or identical full stream specs.
     */
    fun decideStreamReconfig(
        isStreaming: Boolean,
        curWidth: Int,
        curHeight: Int,
        curFps: Int,
        curBitrateKbps: Int,
        newWidth: Int,
        newHeight: Int,
        newFps: Int,
        newBitrateKbps: Int,
    ): StreamReconfigAction {
        if (!isStreaming) return StreamReconfigAction.FULL_RECONFIG
        if (curWidth == newWidth && curHeight == newHeight && curFps == newFps) {
            return if (curBitrateKbps == newBitrateKbps) {
                StreamReconfigAction.NO_OP
            } else {
                StreamReconfigAction.BITRATE_ONLY
            }
        }
        return StreamReconfigAction.FULL_RECONFIG
    }
}
