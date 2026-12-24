package com.vcam.android.camera

import android.media.MediaCodecInfo
import android.media.MediaCodecList
import android.media.MediaFormat
import android.os.Build

data class HardwareCodecInfo(
    val name: String,        // "h264" | "hevc" | "av1"
    val hwEncode: Boolean,
    val maxWidth: Int = 3840,
    val maxHeight: Int = 2160,
    val lowLatency: Boolean = true,
)

/**
 * Pure-Kotlin snapshot of a MediaCodecInfo entry so hardware-vs-software filtering
 * can be exhaustively verified in host JUnit tests without Android framework mocks.
 */
data class RawEncoderEntry(
    val codecName: String,
    val mimeType: String,
    val isHardwareAccelerated: Boolean,
    val isSoftwareOnly: Boolean,
    val maxWidth: Int,
    val maxHeight: Int,
    val supportsLowLatency: Boolean = false,
)

/**
 * Probes real hardware video encoders (H.264 / H.265 HEVC / hardware-gated AV1).
 * Strictly filters out software-only encoders (e.g. c2.android.av1.encoder / OMX.google.*)
 * so real-time 60/120fps streaming never stalls on CPU encoding.
 */
object CodecCapabilities {
    private val SOFTWARE_PREFIXES = listOf(
        "omx.google.",
        "c2.android.",
        "omx.ffmpeg.",
        "c2.google.",
        "omx.sec.avc.sw.",
    )

    fun isSoftwareCodecName(name: String): Boolean {
        val low = name.trim().lowercase()
        return SOFTWARE_PREFIXES.any { low.startsWith(it) } || low.contains(".sw.")
    }

    fun normalizeCodecName(raw: String?): String {
        return when (raw?.trim()?.lowercase()) {
            "hevc", "h265", "video/hevc" -> "hevc"
            "av1", "av01", "video/av01" -> "av1"
            else -> "h264"
        }
    }

    fun mimeTypeForCodec(codec: String): String {
        return when (normalizeCodecName(codec)) {
            "hevc" -> MediaFormat.MIMETYPE_VIDEO_HEVC
            "av1" -> "video/av01"
            else -> MediaFormat.MIMETYPE_VIDEO_AVC
        }
    }

    fun evaluateEncoderEntries(entries: List<RawEncoderEntry>): List<HardwareCodecInfo> {
        val mimeOrder = listOf(
            "video/avc" to "h264",
            "video/hevc" to "hevc",
            "video/av01" to "av1",
        )
        val out = mutableListOf<HardwareCodecInfo>()
        for ((mime, shortName) in mimeOrder) {
            val hwMatches = entries.filter { e ->
                e.mimeType.equals(mime, ignoreCase = true) &&
                    e.isHardwareAccelerated &&
                    !e.isSoftwareOnly &&
                    !isSoftwareCodecName(e.codecName)
            }
            if (hwMatches.isNotEmpty()) {
                out.add(
                    HardwareCodecInfo(
                        name = shortName,
                        hwEncode = true,
                        maxWidth = hwMatches.maxOf { it.maxWidth }.coerceAtLeast(1280),
                        maxHeight = hwMatches.maxHeightOrDefault(720),
                        lowLatency = hwMatches.any { it.supportsLowLatency },
                    ),
                )
            }
        }
        if (out.none { it.name == "h264" }) {
            out.add(0, HardwareCodecInfo(name = "h264", hwEncode = true, maxWidth = 1920, maxHeight = 1080))
        }
        return out
    }

    private fun List<RawEncoderEntry>.maxHeightOrDefault(fallback: Int): Int {
        return maxOfOrNull { it.maxHeight }?.coerceAtLeast(fallback) ?: fallback
    }

    fun probeHardwareEncoders(): List<HardwareCodecInfo> {
        return try {
            val list = MediaCodecList(MediaCodecList.REGULAR_CODECS)
            val raw = mutableListOf<RawEncoderEntry>()
            val targetMimes = setOf("video/avc", "video/hevc", "video/av01")
            for (info in list.codecInfos) {
                if (!info.isEncoder) continue
                val isHw = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    info.isHardwareAccelerated
                } else {
                    !isSoftwareCodecName(info.name)
                }
                val isSw = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    info.isSoftwareOnly
                } else {
                    isSoftwareCodecName(info.name)
                }
                for (mime in info.supportedTypes) {
                    if (mime.lowercase() !in targetMimes) continue
                    val caps = try {
                        info.getCapabilitiesForType(mime)
                    } catch (_: Exception) {
                        null
                    }
                    val vc = caps?.videoCapabilities ?: continue
                    val lowLat = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                        caps.isFeatureSupported(MediaCodecInfo.CodecCapabilities.FEATURE_LowLatency)
                    } else {
                        false
                    }
                    raw.add(
                        RawEncoderEntry(
                            codecName = info.name,
                            mimeType = mime,
                            isHardwareAccelerated = isHw,
                            isSoftwareOnly = isSw,
                            maxWidth = vc.supportedWidths.upper,
                            maxHeight = vc.supportedHeights.upper,
                            supportsLowLatency = lowLat,
                        ),
                    )
                }
            }
            evaluateEncoderEntries(raw)
        } catch (_: Exception) {
            listOf(HardwareCodecInfo(name = "h264", hwEncode = true, maxWidth = 3840, maxHeight = 2160))
        }
    }
}
