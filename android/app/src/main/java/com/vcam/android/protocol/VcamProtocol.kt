package com.vcam.android.protocol

import com.vcam.android.camera.CameraCapabilityProfile
import java.io.DataInputStream
import java.io.EOFException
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

    const val FLAG_KEYFRAME: Int = 0x0001
    const val ROTATION_MASK: Int = 0x0006
    const val ROTATION_SHIFT: Int = 1

    data class Frame(
        val msgType: Byte,
        val flags: Int,
        val payload: ByteArray,
    )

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

    /**
     * Reads the next valid VCAM frame, resynchronizing automatically on stray bytes.
     * Lets SocketTimeoutException propagate so caller can retry without tearing down the connection.
     */
    fun readFrame(input: InputStream): Frame? {
        val dis = DataInputStream(input)
        val rest = ByteArray(HEADER_SIZE - MAGIC.size)

        while (true) {
            // Scan until 4-byte MAGIC matches
            var matched = 0
            while (matched < MAGIC.size) {
                val b = input.read()
                if (b == -1) return null
                val bv = b.toByte()
                if (bv == MAGIC[matched]) {
                    matched++
                } else {
                    matched = if (bv == MAGIC[0]) 1 else 0
                }
            }

            try {
                dis.readFully(rest)
            } catch (_: EOFException) {
                return null
            }

            val bb = ByteBuffer.wrap(rest).order(ByteOrder.BIG_ENDIAN)
            val version = bb.get()
            val msgType = bb.get()
            val flags = bb.short.toInt() and 0xFFFF
            val payloadLen = bb.int
            if (version != VERSION || payloadLen < 0 || payloadLen > MAX_PAYLOAD_SIZE) {
                // Corrupt header after magic: keep scanning
                continue
            }

            val payload = ByteArray(payloadLen)
            if (payloadLen > 0) {
                try {
                    dis.readFully(payload)
                } catch (_: EOFException) {
                    return null
                }
            }
            return Frame(msgType, flags, payload)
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
    ): ByteArray {
        val safeDevice = device.replace("\\", "\\\\").replace("\"", "\\\"")
        val sb = StringBuilder(256)
        sb.append('{')
        sb.append("\"device\":\"").append(safeDevice).append("\",")
        sb.append("\"width\":").append(width).append(',')
        sb.append("\"height\":").append(height).append(',')
        sb.append("\"fps\":").append(fps).append(',')
        sb.append("\"bitrate_kbps\":").append(bitrateKbps).append(',')
        sb.append("\"codec\":\"h264\",")
        sb.append("\"rotation\":").append(((rotation % 360) + 360) % 360).append(',')
        sb.append("\"rotation_mode\":\"").append(if (rotationMode == "manual") "manual" else "auto").append("\",")
        sb.append("\"facing\":\"").append(if (facing == "front") "front" else "back").append("\",")
        sb.append("\"torch\":").append(torch).append(',')
        sb.append("\"zoom\":").append(((zoom * 100f).toInt()) / 100.0)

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
            sb.append("],\"bitrates_kbps\":[")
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
            sb.append('}')
        }
        sb.append('}')
        return sb.toString().toByteArray(StandardCharsets.UTF_8)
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
    ): ByteArray {
        val fpsRounded = ((fps * 10.0).toInt()) / 10.0
        val zoomRounded = ((zoom * 100f).toInt()) / 100.0
        val mode = if (rotationMode == "manual") "manual" else "auto"
        val rot = ((rotation % 360) + 360) % 360
        val json =
            """{"fps":$fpsRounded,"target_fps":$targetFps,"bitrate_kbps":$bitrateKbps,"facing":"$facing","torch":$torch,"zoom":$zoomRounded,"rotation_mode":"$mode","rotation":$rot,"width":$width,"height":$height}"""
        return json.toByteArray(StandardCharsets.UTF_8)
    }

    /**
     * Parses QR URI (`vcam://connect?host=192.168.1.10&port=9000`) or plain `host:port`.
     */
    fun parseConnectUri(raw: String): Pair<String, Int>? {
        val text = raw.trim()
        if (text.isEmpty()) return null
        if (text.startsWith("vcam://")) {
            val queryIdx = text.indexOf('?')
            if (queryIdx < 0 || queryIdx >= text.length - 1) return null
            val params = text.substring(queryIdx + 1)
                .split('&')
                .mapNotNull { part ->
                    val eq = part.indexOf('=')
                    if (eq <= 0) null else part.substring(0, eq) to part.substring(eq + 1)
                }
                .toMap()
            val host = params["host"]?.trim().orEmpty()
            val port = params["port"]?.trim()?.toIntOrNull() ?: return null
            if (host.isNotEmpty() && port in 1..65535) {
                return host to port
            }
            return null
        }
        val colon = text.lastIndexOf(':')
        if (colon > 0 && colon < text.length - 1) {
            val host = text.substring(0, colon).trim()
            val port = text.substring(colon + 1).trim().toIntOrNull() ?: return null
            if (host.isNotEmpty() && port in 1..65535) {
                return host to port
            }
        }
        return null
    }
}
