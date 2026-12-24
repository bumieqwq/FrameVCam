package com.vcam.android.camera

import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaFormat
import android.os.Build
import android.os.Bundle
import android.util.Log
import android.view.Surface
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Hardware zero-copy H.264 / H.265 (HEVC) / AV1 Annex-B encoder using MediaCodec InputSurface.
 */
class H264Encoder(
    val width: Int,
    val height: Int,
    val fps: Int,
    val bitrateBps: Int,
    private val onConfig: (ByteArray) -> Unit,
    private val onFrame: (ByteArray, Boolean) -> Unit,
    private val onError: (String) -> Unit,
    val codecName: String = "h264",
) {
    private var codec: MediaCodec? = null
    private var surface: Surface? = null
    private var drainThread: Thread? = null
    private val running = AtomicBoolean(false)

    val normalizedCodec: String = CodecCapabilities.normalizeCodecName(codecName)

    val inputSurface: Surface?
        get() = surface

    fun start(): Surface {
        val mime = CodecCapabilities.mimeTypeForCodec(normalizedCodec)
        val format = MediaFormat.createVideoFormat(mime, width, height).apply {
            setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface)
            setInteger(MediaFormat.KEY_BIT_RATE, bitrateBps)
            setInteger(MediaFormat.KEY_FRAME_RATE, fps)
            setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1)
            setInteger(MediaFormat.KEY_BITRATE_MODE, MediaCodecInfo.EncoderCapabilities.BITRATE_MODE_VBR)
            if (normalizedCodec == "hevc") {
                setInteger(MediaFormat.KEY_PROFILE, MediaCodecInfo.CodecProfileLevel.HEVCProfileMain)
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                setInteger(MediaFormat.KEY_MAX_B_FRAMES, 0)
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R && fps <= 60) {
                setInteger(MediaFormat.KEY_LOW_LATENCY, 1)
            }
            if (fps > 60) {
                setInteger(MediaFormat.KEY_OPERATING_RATE, fps)
            }
        }

        val mediaCodec = MediaCodec.createEncoderByType(mime)
        var usedFallback = false
        try {
            mediaCodec.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
        } catch (firstErr: Exception) {
            usedFallback = true
            Log.w(TAG, "Primary MediaCodec.configure($mime) failed (${firstErr.message}); retrying base format")
            val fallbackFmt = MediaFormat.createVideoFormat(mime, width, height).apply {
                setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface)
                setInteger(MediaFormat.KEY_BIT_RATE, bitrateBps)
                setInteger(MediaFormat.KEY_FRAME_RATE, fps)
                setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1)
            }
            mediaCodec.configure(fallbackFmt, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
        }
        val encSurface = mediaCodec.createInputSurface()
        mediaCodec.start()
        Log.i(
            TAG,
            "Encoder started: codec=$normalizedCodec mime=$mime impl=${mediaCodec.name} " +
                "${width}x${height}@${fps}fps ${bitrateBps / 1000}kbps fallback=$usedFallback",
        )

        codec = mediaCodec
        surface = encSurface
        running.set(true)

        drainThread = Thread({ drainLoop(mediaCodec) }, "vcam-h264-drain").apply {
            isDaemon = true
            start()
        }
        return encSurface
    }

    fun requestKeyFrame() {
        val mc = codec ?: return
        try {
            val params = Bundle().apply {
                putInt(MediaCodec.PARAMETER_KEY_REQUEST_SYNC_FRAME, 0)
            }
            mc.setParameters(params)
        } catch (e: Exception) {
            Log.w(TAG, "requestKeyFrame failed: ${e.message}")
        }
    }

    /** Runtime ABR bitrate adjustment without restarting MediaCodec or Camera2 session. */
    fun updateBitrateBps(newBitrateBps: Int) {
        val mc = codec ?: return
        val safeBps = newBitrateBps.coerceIn(500_000, 50_000_000)
        try {
            val params = Bundle().apply {
                putInt(MediaCodec.PARAMETER_KEY_VIDEO_BITRATE, safeBps)
            }
            mc.setParameters(params)
        } catch (e: Exception) {
            Log.w(TAG, "updateBitrateBps failed: ${e.message}")
        }
    }

    fun stop() {
        running.set(false)
        drainThread?.join(1200)
        drainThread = null
        try {
            codec?.stop()
        } catch (_: Exception) {
        }
        try {
            codec?.release()
        } catch (_: Exception) {
        }
        codec = null
        try {
            surface?.release()
        } catch (_: Exception) {
        }
        surface = null
    }

    private fun drainLoop(mediaCodec: MediaCodec) {
        val info = MediaCodec.BufferInfo()
        var cachedConfig: ByteArray? = null

        while (running.get()) {
            val outIndex = try {
                mediaCodec.dequeueOutputBuffer(info, 25_000L)
            } catch (e: Exception) {
                if (running.get()) onError("编码器异常: ${e.message}")
                break
            }

            if (outIndex >= 0) {
                try {
                    val outBuf = mediaCodec.getOutputBuffer(outIndex)
                    if (outBuf != null && info.size > 0) {
                        outBuf.position(info.offset)
                        outBuf.limit(info.offset + info.size)
                        val bytes = ByteArray(info.size)
                        outBuf.get(bytes)

                        val isConfig = (info.flags and MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0
                        val isKey = (info.flags and MediaCodec.BUFFER_FLAG_KEY_FRAME) != 0

                        if (isConfig) {
                            cachedConfig = bytes
                            onConfig(bytes)
                        } else {
                            // Self-contained IDR: prepend SPS/PPS in-band so UDP keyframes decode
                            // even if TCP VIDEO_CONFIG arrives slightly out of order.
                            val cfg = cachedConfig
                            val frameBytes = if (isKey && cfg != null && !startsWithBytes(bytes, cfg)) {
                                onConfig(cfg)
                                ByteArray(cfg.size + bytes.size).also { merged ->
                                    System.arraycopy(cfg, 0, merged, 0, cfg.size)
                                    System.arraycopy(bytes, 0, merged, cfg.size, bytes.size)
                                }
                            } else {
                                if (isKey && cfg != null) {
                                    onConfig(cfg)
                                }
                                bytes
                            }
                            onFrame(frameBytes, isKey)
                        }
                    }
                } finally {
                    try {
                        mediaCodec.releaseOutputBuffer(outIndex, false)
                    } catch (_: Exception) {
                    }
                }
            }
        }
    }

    companion object {
        private const val TAG = "H264Encoder"

        internal fun startsWithBytes(data: ByteArray, prefix: ByteArray): Boolean {
            if (prefix.isEmpty() || data.size < prefix.size) return false
            for (i in prefix.indices) {
                if (data[i] != prefix[i]) return false
            }
            return true
        }
    }
}
