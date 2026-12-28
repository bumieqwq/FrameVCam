package com.vcam.android.protocol

import java.nio.ByteBuffer
import java.nio.ByteOrder

/**
 * VCAM-UDP v1 MTU-safe datagram fragmenter matching Desktop `udp_media.py` byte-for-byte.
 *
 * 16-byte Big-Endian Header (`!2sHIHHH`):
 *   magic (2B = "VU") | session_id (uint16) | frame_seq (uint32) |
 *   frag_idx (uint16) | frag_cnt (uint16) | flags (uint16) | payload_len (uint16)
 *
 * Special control datagrams:
 *   frag_cnt == 0 -> UDP reachability PROBE (client -> server) / PROBE_ACK (server -> client).
 */
object UdpPacketizer {
    val MAGIC = byteArrayOf('V'.code.toByte(), 'U'.code.toByte())
    const val HEADER_SIZE = 16
    const val MAX_FRAGMENT_PAYLOAD = 1080 // Tunnel-safe MTU: 1080 + 20B VU2 hdr + 16B tag + 48B IPv6/UDP = 1164B < 1280B

    data class ParsedDatagram(
        val sessionId: Int,
        val frameSeq: Int,
        val fragIdx: Int,
        val fragCnt: Int,
        val flags: Int,
        val payload: ByteArray,
    ) {
        val isProbe: Boolean get() = fragCnt == 0
    }

    fun packProbe(sessionId: Int, token: Int): ByteArray {
        val bb = ByteBuffer.allocate(HEADER_SIZE).order(ByteOrder.BIG_ENDIAN)
        bb.put(MAGIC)
        bb.putShort((sessionId and 0xFFFF).toShort())
        bb.putInt(token)
        bb.putShort(0) // frag_idx
        bb.putShort(0) // frag_cnt == 0 => probe
        bb.putShort(0) // flags
        bb.putShort(0) // payload_len
        return bb.array()
    }

    fun fragmentFrame(
        sessionId: Int,
        frameSeq: Int,
        flags: Int,
        payload: ByteArray,
        maxFragPayload: Int = MAX_FRAGMENT_PAYLOAD,
    ): List<ByteArray> {
        require(maxFragPayload in 64..1400) { "Invalid maxFragPayload: $maxFragPayload" }
        if (payload.isEmpty()) return emptyList()

        val fragCnt = (payload.size + maxFragPayload - 1) / maxFragPayload
        if (fragCnt > 0xFFFF) return emptyList()

        val out = ArrayList<ByteArray>(fragCnt)
        var offset = 0
        for (idx in 0 until fragCnt) {
            val len = minOf(maxFragPayload, payload.size - offset)
            val pkt = ByteArray(HEADER_SIZE + len)
            val bb = ByteBuffer.wrap(pkt, 0, HEADER_SIZE).order(ByteOrder.BIG_ENDIAN)
            bb.put(MAGIC)
            bb.putShort((sessionId and 0xFFFF).toShort())
            bb.putInt(frameSeq)
            bb.putShort((idx and 0xFFFF).toShort())
            bb.putShort((fragCnt and 0xFFFF).toShort())
            bb.putShort((flags and 0xFFFF).toShort())
            bb.putShort((len and 0xFFFF).toShort())
            System.arraycopy(payload, offset, pkt, HEADER_SIZE, len)
            out.add(pkt)
            offset += len
        }
        return out
    }

    fun parseDatagram(data: ByteArray, length: Int = data.size): ParsedDatagram? {
        if (length < HEADER_SIZE) return null
        if (data[0] != MAGIC[0] || data[1] != MAGIC[1]) return null
        val bb = ByteBuffer.wrap(data, 2, HEADER_SIZE - 2).order(ByteOrder.BIG_ENDIAN)
        val sessionId = bb.short.toInt() and 0xFFFF
        val frameSeq = bb.int
        val fragIdx = bb.short.toInt() and 0xFFFF
        val fragCnt = bb.short.toInt() and 0xFFFF
        val flags = bb.short.toInt() and 0xFFFF
        val payloadLen = bb.short.toInt() and 0xFFFF
        if (HEADER_SIZE + payloadLen > length) return null
        val payload = ByteArray(payloadLen)
        if (payloadLen > 0) {
            System.arraycopy(data, HEADER_SIZE, payload, 0, payloadLen)
        }
        return ParsedDatagram(sessionId, frameSeq, fragIdx, fragCnt, flags, payload)
    }
}
