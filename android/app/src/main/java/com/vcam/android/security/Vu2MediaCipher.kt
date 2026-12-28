package com.vcam.android.security

import java.nio.ByteBuffer
import java.nio.ByteOrder
import javax.crypto.Cipher
import javax.crypto.spec.GCMParameterSpec
import javax.crypto.spec.IvParameterSpec
import javax.crypto.spec.SecretKeySpec

/**
 * VU2 hardware-adaptive AEAD UDP datagram codec matching Rust `media_aead.rs` byte-for-byte.
 * Uses Google Conscrypt (BoringSSL) for uniform API 24+ AES-128-GCM and ChaCha20-Poly1305.
 */
class Vu2MediaCipher(
    val sessionId: Long,
    val cipherKind: MediaCipher,
    ekmMedia44: ByteArray,
) {
    enum class MediaCipher(val id: Int, val wireName: String) {
        AES_128_GCM(0, "aes128gcm"),
        CHACHA20_POLY1305(1, "chacha20poly1305");

        companion object {
            fun fromName(name: String): MediaCipher {
                return when (name.trim().lowercase()) {
                    "chacha20poly1305", "chacha20-poly1305" -> CHACHA20_POLY1305
                    else -> AES_128_GCM
                }
            }
        }
    }

    data class DecryptedDatagram(
        val sessionId: Long,
        val frameSeq: Int,
        val fragIdx: Int,
        val fragCnt: Int,
        val flags: Int,
        val payload: ByteArray,
    ) {
        val isProbe: Boolean get() = fragCnt == 0
    }

    private val keySpec: SecretKeySpec
    private val salt12: ByteArray

    init {
        require(ekmMedia44.size == 44) { "EKM_MEDIA must be 44 bytes" }
        salt12 = ekmMedia44.copyOfRange(32, 44)
        keySpec = when (cipherKind) {
            MediaCipher.AES_128_GCM -> SecretKeySpec(ekmMedia44.copyOfRange(0, 16), "AES")
            MediaCipher.CHACHA20_POLY1305 -> SecretKeySpec(ekmMedia44.copyOfRange(0, 32), "ChaCha20")
        }
    }

    private fun deriveNonce(frameSeq: Int, fragIdx: Int, direction: Int): ByteArray {
        val nonce = salt12.copyOf()
        nonce[4] = (nonce[4].toInt() xor ((frameSeq ushr 24) and 0xFF)).toByte()
        nonce[5] = (nonce[5].toInt() xor ((frameSeq ushr 16) and 0xFF)).toByte()
        nonce[6] = (nonce[6].toInt() xor ((frameSeq ushr 8) and 0xFF)).toByte()
        nonce[7] = (nonce[7].toInt() xor (frameSeq and 0xFF)).toByte()
        nonce[8] = (nonce[8].toInt() xor ((fragIdx ushr 8) and 0xFF)).toByte()
        nonce[9] = (nonce[9].toInt() xor (fragIdx and 0xFF)).toByte()
        nonce[10] = (nonce[10].toInt() xor ((direction ushr 8) and 0xFF)).toByte()
        nonce[11] = (nonce[11].toInt() xor (direction and 0xFF)).toByte()
        return nonce
    }

    private fun buildHeader(frameSeq: Int, fragIdx: Int, fragCnt: Int, baseFlags: Int): ByteArray {
        var flags = baseFlags and FLAG_CIPHER_CHACHA20.inv()
        if (cipherKind == MediaCipher.CHACHA20_POLY1305) {
            flags = flags or FLAG_CIPHER_CHACHA20
        }
        val bb = ByteBuffer.allocate(HEADER_SIZE).order(ByteOrder.BIG_ENDIAN)
        bb.put(MAGIC)
        bb.putShort((flags and 0xFFFF).toShort())
        bb.putLong(sessionId)
        bb.putInt(frameSeq)
        bb.putShort((fragIdx and 0xFFFF).toShort())
        bb.putShort((fragCnt and 0xFFFF).toShort())
        return bb.array()
    }

    private fun createCipher(mode: Int, nonce: ByteArray): Cipher {
        val provider = ConscryptBootstrap.providerOrNull()
        return when (cipherKind) {
            MediaCipher.AES_128_GCM -> {
                val spec = GCMParameterSpec(128, nonce)
                val c = try {
                    if (provider != null) Cipher.getInstance("AES/GCM/NoPadding", provider)
                    else Cipher.getInstance("AES/GCM/NoPadding")
                } catch (_: Throwable) {
                    Cipher.getInstance("AES/GCM/NoPadding")
                }
                c.init(mode, keySpec, spec)
                c
            }
            MediaCipher.CHACHA20_POLY1305 -> {
                val spec = IvParameterSpec(nonce)
                val c = try {
                    if (provider != null) Cipher.getInstance("ChaCha20/Poly1305/NoPadding", provider)
                    else Cipher.getInstance("ChaCha20-Poly1305")
                } catch (_: Throwable) {
                    Cipher.getInstance("ChaCha20-Poly1305")
                }
                c.init(mode, keySpec, spec)
                c
            }
        }
    }

    fun encryptDatagram(
        frameSeq: Int,
        fragIdx: Int,
        fragCnt: Int,
        flags: Int,
        direction: Int,
        plaintext: ByteArray,
        offset: Int = 0,
        length: Int = plaintext.size,
    ): ByteArray {
        val hdr = buildHeader(frameSeq, fragIdx, fragCnt, flags)
        val nonce = deriveNonce(frameSeq, fragIdx, direction)
        val cipher = createCipher(Cipher.ENCRYPT_MODE, nonce)
        cipher.updateAAD(hdr)
        val ct = cipher.doFinal(plaintext, offset, length)
        val out = ByteArray(HEADER_SIZE + ct.size)
        System.arraycopy(hdr, 0, out, 0, HEADER_SIZE)
        System.arraycopy(ct, 0, out, HEADER_SIZE, ct.size)
        return out
    }

    fun encryptFrame(
        frameSeq: Int,
        flags: Int,
        payload: ByteArray,
        maxFragPayload: Int = MAX_FRAG_PAYLOAD,
    ): List<ByteArray> {
        if (payload.isEmpty()) return emptyList()
        val fragCnt = (payload.size + maxFragPayload - 1) / maxFragPayload
        val out = ArrayList<ByteArray>(fragCnt)
        var off = 0
        for (idx in 0 until fragCnt) {
            val len = minOf(maxFragPayload, payload.size - off)
            out.add(
                encryptDatagram(
                    frameSeq = frameSeq,
                    fragIdx = idx,
                    fragCnt = fragCnt,
                    flags = flags,
                    direction = DIR_CLIENT_TO_SERVER,
                    plaintext = payload,
                    offset = off,
                    length = len,
                ),
            )
            off += len
        }
        return out
    }

    fun encryptProbe(probeSeq: Int, token: Long, direction: Int = DIR_CLIENT_TO_SERVER): ByteArray {
        val body = ByteBuffer.allocate(8).order(ByteOrder.BIG_ENDIAN).putLong(token).array()
        return encryptDatagram(probeSeq, 0, 0, 0, direction, body)
    }

    fun decryptDatagram(data: ByteArray, length: Int = data.size, expectedDirection: Int): DecryptedDatagram {
        if (length < HEADER_SIZE + TAG_SIZE || data[0] != MAGIC[0] || data[1] != MAGIC[1]) {
            throw SecurityException("Malformed VU2 datagram")
        }
        val hdr = data.copyOfRange(0, HEADER_SIZE)
        val bb = ByteBuffer.wrap(hdr, 2, HEADER_SIZE - 2).order(ByteOrder.BIG_ENDIAN)
        val flags = bb.short.toInt() and 0xFFFF
        val sid = bb.long
        val frameSeq = bb.int
        val fragIdx = bb.short.toInt() and 0xFFFF
        val fragCnt = bb.short.toInt() and 0xFFFF

        if (sid != sessionId) throw SecurityException("VU2 session_id mismatch")
        val wireCipher = if ((flags and FLAG_CIPHER_CHACHA20) != 0) {
            MediaCipher.CHACHA20_POLY1305
        } else {
            MediaCipher.AES_128_GCM
        }
        if (wireCipher != cipherKind) throw SecurityException("VU2 cipher mismatch")

        val nonce = deriveNonce(frameSeq, fragIdx, expectedDirection)
        val cipher = createCipher(Cipher.DECRYPT_MODE, nonce)
        cipher.updateAAD(hdr)
        val pt = cipher.doFinal(data, HEADER_SIZE, length - HEADER_SIZE)
        return DecryptedDatagram(sid, frameSeq, fragIdx, fragCnt, flags, pt)
    }

    companion object {
        val MAGIC = byteArrayOf('V'.code.toByte(), '2'.code.toByte())
        const val HEADER_SIZE = 20
        const val TAG_SIZE = 16
        const val MAX_FRAG_PAYLOAD = 1080
        const val FLAG_CIPHER_CHACHA20 = 0x0008
        const val DIR_CLIENT_TO_SERVER = 0x0001
        const val DIR_SERVER_TO_CLIENT = 0x0002
    }
}
