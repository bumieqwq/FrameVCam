package com.vcam.android.protocol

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
    const val MAX_PAYLOAD_SIZE: Int = 4 * 1024 * 1024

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

    fun readFrame(input: InputStream): Frame? {
        val dis = DataInputStream(input)
        val header = ByteArray(HEADER_SIZE)
        try {
            dis.readFully(header)
        } catch (_: EOFException) {
            return null
        }

        if (header[0] != MAGIC[0] || header[1] != MAGIC[1] || header[2] != MAGIC[2] || header[3] != MAGIC[3]) {
            return null
        }
        val bb = ByteBuffer.wrap(header).order(ByteOrder.BIG_ENDIAN)
        bb.position(4)
        val version = bb.get()
        val msgType = bb.get()
        val flags = bb.short.toInt() and 0xFFFF
        val payloadLen = bb.int
        if (version != VERSION || payloadLen < 0 || payloadLen > MAX_PAYLOAD_SIZE) {
            return null
        }
        val payload = ByteArray(payloadLen)
        if (payloadLen > 0) {
            dis.readFully(payload)
        }
        return Frame(msgType, flags, payload)
    }

    fun buildHelloPayload(
        device: String,
        width: Int,
        height: Int,
        fps: Int,
        rotation: Int = 0,
    ): ByteArray {
        val safeDevice = device.replace("\\", "\\\\").replace("\"", "\\\"")
        val json = """{"device":"$safeDevice","width":$width,"height":$height,"fps":$fps,"codec":"h264","rotation":$rotation}"""
        return json.toByteArray(StandardCharsets.UTF_8)
    }

    fun buildStatusPayload(
        fps: Double,
        bitrateKbps: Int,
        facing: String,
        torch: Boolean,
    ): ByteArray {
        val fpsRounded = ((fps * 10.0).toInt()) / 10.0
        val json = """{"fps":$fpsRounded,"bitrate_kbps":$bitrateKbps,"facing":"$facing","torch":$torch}"""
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
