package com.vcam.android.protocol

import com.vcam.android.camera.CameraCapabilityProfile
import java.io.InputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.nio.charset.StandardCharsets

/**
 * VCAM v1 binary TCP protocol matching Desktop Python framing byte-for-byte.
 */
object VcamProtocol {
    val MAGIC: ByteArray = byteArrayOf('V'.code.toByte(), 'C'.code.toByte(), 'A'.code.toByte(), 'M'.code.toByte())
    const val VERSION: Byte = 1
    const val HEADER_SIZE: Int = 12
    const val MAX_PAYLOAD_SIZE: Int = 8 * 1024 * 1024

    const val MSG_HELLO: Byte = 0x01
    const val MSG_VIDEO_CONFIG: Byte = 0x02
    const val MSG_VIDEO_FRAME: Byte = 0x03
    const val MSG_HEARTBEAT: Byte = 0x04
    const val MSG_CONTROL: Byte = 0x05
    const val MSG_STATUS: Byte = 0x06
    const val MSG_AUTH_HELLO: Byte = 0x07
    const val MSG_AUTH_STEP: Byte = 0x08
    const val MSG_AUTH_RESULT: Byte = 0x09

    const val FLAG_KEYFRAME: Int = 0x0001
    const val ROTATION_MASK: Int = 0x0006
    const val ROTATION_SHIFT: Int = 1

    data class Frame(
        val msgType: Byte,
        val flags: Int,
        val payload: ByteArray,
    )

    /**
     * Stateful chunk-based streaming parser resilient to TCP fragmentation, coalescing,
     * SocketTimeoutException mid-stream, and stray prefix bytes.
     */
    class StreamFrameReader {
        private var buf = ByteArray(4096)
        private var size = 0

        fun feed(chunk: ByteArray, length: Int = chunk.size): List<Frame> {
            if (length > 0) {
                ensureCapacity(size + length)
                System.arraycopy(chunk, 0, buf, size, length)
                size += length
            }

            val frames = mutableListOf<Frame>()
            while (size >= HEADER_SIZE) {
                if (!matchesMagic(0)) {
                    val idx = findMagicFrom(1)
                    if (idx < 0) {
                        val keep = minOf(3, size)
                        if (keep > 0 && size > keep) {
                            System.arraycopy(buf, size - keep, buf, 0, keep)
                        }
                        size = keep
                        break
                    }
                    consume(idx)
                    if (size < HEADER_SIZE) break
                }

                val bb = ByteBuffer.wrap(buf, 4, HEADER_SIZE - 4).order(ByteOrder.BIG_ENDIAN)
                val version = bb.get()
                val msgType = bb.get()
                val flags = bb.short.toInt() and 0xFFFF
                val payloadLen = bb.int

                if (version != VERSION || payloadLen < 0 || payloadLen > MAX_PAYLOAD_SIZE) {
                    consume(1)
                    continue
                }

                val totalLen = HEADER_SIZE + payloadLen
                if (size < totalLen) break

                val payload = ByteArray(payloadLen)
                if (payloadLen > 0) {
                    System.arraycopy(buf, HEADER_SIZE, payload, 0, payloadLen)
                }
                consume(totalLen)
                frames.add(Frame(msgType, flags, payload))
            }
            return frames
        }

        private fun matchesMagic(offset: Int): Boolean {
            return buf[offset] == MAGIC[0] &&
                buf[offset + 1] == MAGIC[1] &&
                buf[offset + 2] == MAGIC[2] &&
                buf[offset + 3] == MAGIC[3]
        }

        private fun findMagicFrom(start: Int): Int {
            val limit = size - 4
            for (i in start..limit) {
                if (matchesMagic(i)) return i
            }
            return -1
        }

        private fun consume(n: Int) {
            val rem = size - n
            if (rem > 0) {
                System.arraycopy(buf, n, buf, 0, rem)
            }
            size = rem.coerceAtLeast(0)
        }

        private fun ensureCapacity(needed: Int) {
            if (needed <= buf.size) return
            var newCap = buf.size * 2
            while (newCap < needed) newCap *= 2
            buf = buf.copyOf(newCap)
        }
    }

    fun encodeRotationFlags(rotationDeg: Int, keyframe: Boolean = false): Int {
        val steps = ((rotationDeg / 90) % 4 + 4) % 4
        var flags = (steps shl ROTATION_SHIFT) and ROTATION_MASK
        if (keyframe) {
            flags = flags or FLAG_KEYFRAME
        }
        return flags
    }

    fun decodeRotationFlags(flags: Int): Pair<Int, Boolean> {
        val deg = ((flags and ROTATION_MASK) ushr ROTATION_SHIFT) * 90
        val kf = (flags and FLAG_KEYFRAME) != 0
        return deg to kf
    }

    fun packFrame(msgType: Byte, payload: ByteArray = ByteArray(0), flags: Int = 0): ByteArray {
        require(payload.size <= MAX_PAYLOAD_SIZE) { "Payload too large: ${payload.size}" }
        val buf = ByteBuffer.allocate(HEADER_SIZE + payload.size).order(ByteOrder.BIG_ENDIAN)
        buf.put(MAGIC)
        buf.put(VERSION)
        buf.put(msgType)
        buf.putShort((flags and 0xFFFF).toShort())
        buf.putInt(payload.size)
        buf.put(payload)
        return buf.array()
    }

    /** Convenience helper for unit tests & one-shot reads. */
    fun readFrame(input: InputStream): Frame? {
        val reader = StreamFrameReader()
        val tmp = ByteArray(1024)
        while (true) {
            val n = input.read(tmp)
            if (n == -1) return null
            val list = reader.feed(tmp, n)
            if (list.isNotEmpty()) return list.first()
        }
    }

    fun buildHelloPayload(
        device: String,
        width: Int,
        height: Int,
        fps: Int,
        bitrateKbps: Int = 6000,
        rotation: Int = 0,
        rotationMode: String = "auto",
        facing: String = "back",
        torch: Boolean = false,
        zoom: Float = 1.0f,
        capabilities: CameraCapabilityProfile? = null,
        transportMode: String = "auto",
        activeTransport: String = "tcp",
        bitrateMode: String = "auto",
        activeBitrateKbps: Int = 0,
        cameraState: String = "active",
        codec: String = "h264",
        codecMode: String = "auto",
    ): ByteArray {
        val safeDevice = device.replace("\\", "\\\\").replace("\"", "\\\"")
        val safeTransMode = if (transportMode in listOf("auto", "udp", "tcp")) transportMode else "auto"
        val safeActiveTrans = if (activeTransport == "udp") "udp" else "tcp"
        val safeBrMode = if (bitrateMode == "manual") "manual" else "auto"
        val safeActiveBr = if (activeBitrateKbps > 0) activeBitrateKbps else bitrateKbps
        val safeCamState = if (cameraState == "preempted") "preempted" else "active"
        val safeCodec = when (codec.trim().lowercase()) {
            "hevc", "h265" -> "hevc"
            "av1", "av01" -> "av1"
            else -> "h264"
        }
        val safeCodecMode = if (codecMode == "manual") "manual" else "auto"
        val sb = StringBuilder(384)
        sb.append('{')
        sb.append("\"device\":\"").append(safeDevice).append("\",")
        sb.append("\"width\":").append(width).append(',')
        sb.append("\"height\":").append(height).append(',')
        sb.append("\"fps\":").append(fps).append(',')
        sb.append("\"bitrate_kbps\":").append(bitrateKbps).append(',')
        sb.append("\"codec\":\"").append(safeCodec).append("\",")
        sb.append("\"codec_mode\":\"").append(safeCodecMode).append("\",")
        sb.append("\"rotation\":").append(((rotation % 360) + 360) % 360).append(',')
        sb.append("\"rotation_mode\":\"").append(if (rotationMode == "manual") "manual" else "auto").append("\",")
        sb.append("\"facing\":\"").append(if (facing == "front") "front" else "back").append("\",")
        sb.append("\"torch\":").append(torch).append(',')
        sb.append("\"zoom\":").append(((zoom * 100f).toInt()) / 100.0).append(',')
        sb.append("\"transport_mode\":\"").append(safeTransMode).append("\",")
        sb.append("\"active_transport\":\"").append(safeActiveTrans).append("\",")
        sb.append("\"bitrate_mode\":\"").append(safeBrMode).append("\",")
        sb.append("\"active_bitrate_kbps\":").append(safeActiveBr).append(',')
        sb.append("\"camera_state\":\"").append(safeCamState).append('"')

        if (capabilities != null) {
            sb.append(",\"capabilities\":{")
            sb.append("\"resolutions\":[")
            capabilities.resolutions.forEachIndexed { idx, r ->
                if (idx > 0) sb.append(',')
                sb.append('[').append(r.width).append(',').append(r.height).append(']')
            }
            sb.append("],\"fps\":[")
            capabilities.fpsOptions.forEachIndexed { idx, f ->
                if (idx > 0) sb.append(',')
                sb.append(f)
            }
            if (capabilities.fpsByResolution.isNotEmpty()) {
                sb.append("],\"fps_by_resolution\":{")
                var firstEntry = true
                for ((resKey, fpsList) in capabilities.fpsByResolution) {
                    if (!firstEntry) sb.append(',')
                    firstEntry = false
                    sb.append('"').append(resKey).append("\":[")
                    fpsList.forEachIndexed { fIdx, fv ->
                        if (fIdx > 0) sb.append(',')
                        sb.append(fv)
                    }
                    sb.append(']')
                }
                sb.append("},\"bitrates_kbps\":[")
            } else {
                sb.append("],\"bitrates_kbps\":[")
            }
            capabilities.bitrateKbpsOptions.forEachIndexed { idx, b ->
                if (idx > 0) sb.append(',')
                sb.append(b)
            }
            sb.append("],\"zoom_min\":").append(((capabilities.zoomMin * 100f).toInt()) / 100.0)
            sb.append(",\"zoom_max\":").append(((capabilities.zoomMax * 100f).toInt()) / 100.0)
            sb.append(",\"zoom_presets\":[")
            capabilities.zoomPresets.forEachIndexed { idx, z ->
                if (idx > 0) sb.append(',')
                sb.append(((z * 100f).toInt()) / 100.0)
            }
            sb.append("],\"has_flash\":").append(capabilities.hasFlash)
            if (capabilities.codecs.isNotEmpty()) {
                sb.append(",\"codecs\":[")
                capabilities.codecs.forEachIndexed { idx, c ->
                    if (idx > 0) sb.append(',')
                    sb.append("{\"name\":\"").append(c.name)
                        .append("\",\"hw_encode\":").append(c.hwEncode)
                        .append(",\"max_w\":").append(c.maxWidth)
                        .append(",\"max_h\":").append(c.maxHeight)
                        .append(",\"low_latency\":").append(c.lowLatency)
                        .append('}')
                }
                sb.append(']')
            }
            sb.append('}')
        }
        sb.append('}')
        return sb.toString().toByteArray(StandardCharsets.UTF_8)
    }

    fun packHeartbeat(timestampMs: Long): ByteArray {
        val payload = ByteBuffer.allocate(8).order(ByteOrder.BIG_ENDIAN).putLong(timestampMs).array()
        return packFrame(MSG_HEARTBEAT, payload)
    }

    data class HeartbeatEcho(
        val sentTimestampMs: Long,
        val rxLossPct: Double? = null,
        val rxFps: Double? = null,
    )

    fun parseHeartbeatTimestamp(payload: ByteArray): Long? {
        if (payload.size < 8) return null
        return ByteBuffer.wrap(payload, 0, 8).order(ByteOrder.BIG_ENDIAN).long
    }

    /** Parses 8B legacy heartbeat or 12B v1.x echo carrying receiver loss_pct & rx_fps. */
    fun parseHeartbeatEcho(payload: ByteArray): HeartbeatEcho? {
        if (payload.size < 8) return null
        val bb = ByteBuffer.wrap(payload).order(ByteOrder.BIG_ENDIAN)
        val ts = bb.long
        if (payload.size >= 12) {
            val lossX10 = bb.short.toInt() and 0xFFFF
            val fpsX10 = bb.short.toInt() and 0xFFFF
            return HeartbeatEcho(ts, lossX10 / 10.0, fpsX10 / 10.0)
        }
        return HeartbeatEcho(ts, null, null)
    }

    fun buildStatusPayload(
        fps: Double,
        targetFps: Int,
        bitrateKbps: Int,
        facing: String,
        torch: Boolean,
        zoom: Float = 1.0f,
        rotationMode: String = "auto",
        rotation: Int = 0,
        width: Int = 0,
        height: Int = 0,
        rttMs: Int = -1,
        lossPct: Double = -1.0,
        cameraState: String = "active",
        transportMode: String = "auto",
        activeTransport: String = "tcp",
        bitrateMode: String = "auto",
        activeBitrateKbps: Int = 0,
        codec: String = "h264",
        codecMode: String = "auto",
    ): ByteArray {
        val fpsRounded = ((fps * 10.0).toInt()) / 10.0
        val zoomRounded = ((zoom * 100f).toInt()) / 100.0
        val lossRounded = if (lossPct < 0.0) -1.0 else ((lossPct * 10.0).toInt()) / 10.0
        val mode = if (rotationMode == "manual") "manual" else "auto"
        val rot = ((rotation % 360) + 360) % 360
        val safeCam = if (cameraState == "preempted") "preempted" else "active"
        val safeTMode = if (transportMode in listOf("auto", "udp", "tcp")) transportMode else "auto"
        val safeATrans = if (activeTransport == "udp") "udp" else "tcp"
        val safeBMode = if (bitrateMode == "manual") "manual" else "auto"
        val safeABr = if (activeBitrateKbps > 0) activeBitrateKbps else bitrateKbps
        val safeCodec = when (codec.trim().lowercase()) {
            "hevc", "h265" -> "hevc"
            "av1", "av01" -> "av1"
            else -> "h264"
        }
        val safeCMode = if (codecMode == "manual") "manual" else "auto"
        val json =
            """{"fps":$fpsRounded,"target_fps":$targetFps,"bitrate_kbps":$bitrateKbps,"facing":"$facing","torch":$torch,"zoom":$zoomRounded,"rotation_mode":"$mode","rotation":$rot,"width":$width,"height":$height,"rtt_ms":$rttMs,"loss_pct":$lossRounded,"camera_state":"$safeCam","transport_mode":"$safeTMode","active_transport":"$safeATrans","bitrate_mode":"$safeBMode","active_bitrate_kbps":$safeABr,"codec":"$safeCodec","codec_mode":"$safeCMode"}"""
        return json.toByteArray(StandardCharsets.UTF_8)
    }

    data class ConnectTarget(
        val host: String,
        val port: Int,
        val version: Int = 1,
        val fingerprint: String = "",
        val token: String = "",
        val encrypted: Boolean = true,
    )

    fun stripIpv6Brackets(raw: String): String {
        val t = raw.trim()
        return if (t.startsWith("[") && t.endsWith("]") && t.length > 2) {
            t.substring(1, t.length - 1).trim()
        } else {
            t
        }
    }

    fun parseConnectTarget(raw: String): ConnectTarget? {
        val text = raw.trim()
        if (text.isEmpty()) return null
        if (text.startsWith("vcam://")) {
            val queryIdx = text.indexOf('?')
            if (queryIdx < 0 || queryIdx >= text.length - 1) return null
            val params = text.substring(queryIdx + 1)
                .split('&')
                .mapNotNull { part ->
                    val eq = part.indexOf('=')
                    if (eq <= 0) {
                        null
                    } else {
                        val key = part.substring(0, eq)
                        val value = java.net.URLDecoder.decode(part.substring(eq + 1), "UTF-8")
                        key to value
                    }
                }
                .toMap()
            val host = stripIpv6Brackets(params["host"].orEmpty())
            val port = params["port"]?.trim()?.toIntOrNull() ?: return null
            if (host.isEmpty() || port !in 1..65535) return null
            val fp = params["fp"]?.trim().orEmpty()
            val tok = params["tok"]?.trim().orEmpty()
            val encRaw = params["enc"]?.trim()?.lowercase().orEmpty()
            val encrypted = encRaw !in listOf("0", "false", "off", "no")
            var ver = params["v"]?.trim()?.toIntOrNull() ?: 1
            if (fp.isNotEmpty() || tok.isNotEmpty() || !encrypted) {
                ver = maxOf(ver, 2)
            }
            return ConnectTarget(
                host = host,
                port = port,
                version = ver,
                fingerprint = fp,
                token = tok,
                encrypted = encrypted,
            )
        }
        // Bracketed IPv6 literal: [fd7a:115c:a1e0::1]:9000
        if (text.startsWith("[")) {
            val closeIdx = text.indexOf(']')
            if (closeIdx <= 1) return null
            val host = text.substring(1, closeIdx).trim()
            val rest = text.substring(closeIdx + 1).trim()
            if (!rest.startsWith(":")) return null
            val port = rest.substring(1).trim().toIntOrNull() ?: return null
            if (host.isNotEmpty() && port in 1..65535) {
                return ConnectTarget(host = host, port = port, version = 1)
            }
            return null
        }
        // Standard IPv4 / hostname with single colon
        val firstColon = text.indexOf(':')
        val lastColon = text.lastIndexOf(':')
        if (firstColon > 0 && firstColon == lastColon && lastColon < text.length - 1) {
            val host = text.substring(0, lastColon).trim()
            val port = text.substring(lastColon + 1).trim().toIntOrNull() ?: return null
            if (host.isNotEmpty() && port in 1..65535) {
                return ConnectTarget(host = host, port = port, version = 1)
            }
        }
        return null
    }

    fun parseConnectUri(raw: String): Pair<String, Int>? {
        val target = parseConnectTarget(raw) ?: return null
        return target.host to target.port
    }
}
