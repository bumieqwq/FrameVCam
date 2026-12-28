package com.vcam.android.security

import java.io.ByteArrayOutputStream
import java.math.BigInteger
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.security.MessageDigest
import java.security.SecureRandom
import javax.crypto.Mac
import javax.crypto.spec.SecretKeySpec

/**
 * Pure-Kotlin RFC 9382 SPAKE2 over NIST P-256 (SHA-256 + HKDF-SHA256 + HMAC-SHA256),
 * mathematically byte-for-byte identical to Rust `crates/vcam-proto/src/security/spake2.rs`.
 */
object Spake2P256 {
    private val SALT = "vcam-spake2-p256-v2".toByteArray(Charsets.UTF_8)
    private val ID_CLIENT = "vcam-client".toByteArray(Charsets.UTF_8)
    private val ID_SERVER = "vcam-server".toByteArray(Charsets.UTF_8)

    // NIST P-256 parameters (FIPS 186-4 / SEC 2)
    private val P = BigInteger("FFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF", 16)
    private val A = P.subtract(BigInteger.valueOf(3))
    private val B = BigInteger("5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B", 16)
    private val N = BigInteger("FFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551", 16)
    private val GX = BigInteger("6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296", 16)
    private val GY = BigInteger("4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5", 16)
    private val SQRT_EXP = P.add(BigInteger.ONE).shiftRight(2) // valid since P % 4 == 3

    private val G = EcPoint(GX, GY)
    private val M = decompressPoint("02886e2f97ace46e55ba9dd7242579f2993b64e16ef3dcab95afd497333d8fa12f")
    private val N_PT = decompressPoint("03d8bbd6c639c62937b04d997f38c3770719c629d7014d49a24b4f98baa1292b49")
    private val M_UNCOMP = M.encodeUncompressed()
    private val N_UNCOMP = N_PT.encodeUncompressed()

    internal data class EcPoint(val x: BigInteger, val y: BigInteger, val isInfinity: Boolean = false) {
        fun negate(): EcPoint = if (isInfinity) this else EcPoint(x, P.subtract(y).mod(P))

        fun add(other: EcPoint): EcPoint {
            if (isInfinity) return other
            if (other.isInfinity) return this
            if (x == other.x) {
                return if (y == other.y) double() else INFINITY
            }
            val lam = other.y.subtract(y).mod(P)
                .multiply(other.x.subtract(x).mod(P).modInverse(P))
                .mod(P)
            val rx = lam.multiply(lam).subtract(x).subtract(other.x).mod(P)
            val ry = lam.multiply(x.subtract(rx)).subtract(y).mod(P)
            return EcPoint(rx, ry)
        }

        fun double(): EcPoint {
            if (isInfinity || y.signum() == 0) return INFINITY
            val num = BigInteger.valueOf(3).multiply(x).multiply(x).add(A).mod(P)
            val den = BigInteger.valueOf(2).multiply(y).mod(P)
            val lam = num.multiply(den.modInverse(P)).mod(P)
            val rx = lam.multiply(lam).subtract(BigInteger.valueOf(2).multiply(x)).mod(P)
            val ry = lam.multiply(x.subtract(rx)).subtract(y).mod(P)
            return EcPoint(rx, ry)
        }

        fun multiply(scalar: BigInteger): EcPoint {
            val k = scalar.mod(N)
            if (isInfinity || k.signum() == 0) return INFINITY
            var result = INFINITY
            var addend = this
            val bits = k.bitLength()
            for (i in 0 until bits) {
                if (k.testBit(i)) {
                    result = result.add(addend)
                }
                addend = addend.double()
            }
            return result
        }

        fun encodeUncompressed(): ByteArray {
            require(!isInfinity) { "Cannot encode identity point" }
            val out = ByteArray(65)
            out[0] = 0x04
            val xb = toFixed32(x)
            val yb = toFixed32(y)
            System.arraycopy(xb, 0, out, 1, 32)
            System.arraycopy(yb, 0, out, 33, 32)
            return out
        }

        companion object {
            val INFINITY = EcPoint(BigInteger.ZERO, BigInteger.ZERO, isInfinity = true)
        }
    }

    private fun decompressPoint(hex: String): EcPoint {
        val raw = hexToBytes(hex)
        require(raw.size == 33 && (raw[0] == 0x02.toByte() || raw[0] == 0x03.toByte()))
        val odd = raw[0] == 0x03.toByte()
        val x = BigInteger(1, raw.copyOfRange(1, 33))
        val rhs = x.modPow(BigInteger.valueOf(3), P).add(A.multiply(x)).add(B).mod(P)
        var y = rhs.modPow(SQRT_EXP, P)
        require(y.multiply(y).mod(P) == rhs) { "Decompressed point not on curve" }
        if (y.testBit(0) != odd) {
            y = P.subtract(y).mod(P)
        }
        return EcPoint(x, y)
    }

    private fun decodeUncompressed(bytes: ByteArray): EcPoint {
        require(bytes.size == 65 && bytes[0] == 0x04.toByte()) { "Expected 65-byte uncompressed P-256 point" }
        val x = BigInteger(1, bytes.copyOfRange(1, 33))
        val y = BigInteger(1, bytes.copyOfRange(33, 65))
        require(x.signum() >= 0 && x < P && y.signum() >= 0 && y < P) { "Coordinates out of field range" }
        val lhs = y.multiply(y).mod(P)
        val rhs = x.modPow(BigInteger.valueOf(3), P).add(A.multiply(x)).add(B).mod(P)
        require(lhs == rhs) { "Point not on P-256 curve" }
        return EcPoint(x, y)
    }

    private fun toFixed32(v: BigInteger): ByteArray {
        val raw = v.toByteArray()
        val out = ByteArray(32)
        if (raw.size <= 32) {
            System.arraycopy(raw, 0, out, 32 - raw.size, raw.size)
        } else {
            System.arraycopy(raw, raw.size - 32, out, 0, 32)
        }
        return out
    }

    private fun hexToBytes(hex: String): ByteArray {
        val out = ByteArray(hex.length / 2)
        for (i in out.indices) {
            out[i] = hex.substring(i * 2, i * 2 + 2).toInt(16).toByte()
        }
        return out
    }

    private fun hmacSha256(key: ByteArray, data: ByteArray): ByteArray {
        val mac = Mac.getInstance("HmacSHA256")
        mac.init(SecretKeySpec(if (key.isEmpty()) ByteArray(32) else key, "HmacSHA256"))
        return mac.doFinal(data)
    }

    private fun hkdfSha256(ikm: ByteArray, salt: ByteArray, info: ByteArray, length: Int): ByteArray {
        val prk = hmacSha256(salt, ikm)
        val out = ByteArrayOutputStream(length)
        var t = ByteArray(0)
        var counter = 1
        while (out.size() < length) {
            val mac = Mac.getInstance("HmacSHA256")
            mac.init(SecretKeySpec(prk, "HmacSHA256"))
            mac.update(t)
            mac.update(info)
            mac.update(counter.toByte())
            t = mac.doFinal()
            out.write(t)
            counter += 1
        }
        return out.toByteArray().copyOf(length)
    }

    fun deriveW(password: ByteArray): BigInteger {
        val wBytes = hkdfSha256(password, SALT, "w".toByteArray(Charsets.UTF_8), 40)
        val w = BigInteger(1, wBytes).mod(N)
        return if (w.signum() == 0) BigInteger.ONE else w
    }

    private fun randomNonZeroScalar(): BigInteger {
        val rng = SecureRandom()
        while (true) {
            val b = ByteArray(32)
            rng.nextBytes(b)
            val v = BigInteger(1, b).mod(N)
            if (v.signum() > 0) return v
        }
    }

    private fun appendLenPrefixed(out: ByteArrayOutputStream, data: ByteArray) {
        val lenBuf = ByteBuffer.allocate(8).order(ByteOrder.LITTLE_ENDIAN).putLong(data.size.toLong()).array()
        out.write(lenBuf)
        out.write(data)
    }

    private fun computeConfirmation(
        context: ByteArray,
        pa: ByteArray,
        pb: ByteArray,
        kPt: ByteArray,
        w: BigInteger,
    ): Triple<ByteArray, ByteArray, ByteArray> {
        val tt = ByteArrayOutputStream(512)
        appendLenPrefixed(tt, context)
        appendLenPrefixed(tt, ID_CLIENT)
        appendLenPrefixed(tt, ID_SERVER)
        appendLenPrefixed(tt, M_UNCOMP)
        appendLenPrefixed(tt, N_UNCOMP)
        appendLenPrefixed(tt, pa)
        appendLenPrefixed(tt, pb)
        appendLenPrefixed(tt, kPt)
        appendLenPrefixed(tt, toFixed32(w))

        val ttBytes = tt.toByteArray()
        val kMain = MessageDigest.getInstance("SHA-256").digest(ttBytes)
        val conf = hkdfSha256(kMain, ByteArray(0), "ConfirmationKeys".toByteArray(Charsets.UTF_8), 64)
        val kcA = conf.copyOfRange(0, 32)
        val kcB = conf.copyOfRange(32, 64)
        val cA = hmacSha256(kcA, ttBytes)
        val cB = hmacSha256(kcB, ttBytes)
        return Triple(kMain, cA, cB)
    }

    class ClientSession internal constructor(
        private val w: BigInteger,
        private val x: BigInteger,
        val publicMessage: ByteArray,
        private val context: ByteArray,
    ) {
        fun finish(pbBytes: ByteArray, cbBytes: ByteArray): Pair<ByteArray, ByteArray> {
            val pbPt = decodeUncompressed(pbBytes)
            val unblinded = pbPt.add(N_PT.multiply(w).negate())
            val kPt = unblinded.multiply(x)
            require(!kPt.isInfinity) { "Derived SPAKE2 shared point is identity" }
            val (kMain, cA, cB) = computeConfirmation(context, publicMessage, pbBytes, kPt.encodeUncompressed(), w)
            if (!MessageDigest.isEqual(cB, cbBytes)) {
                throw SecurityException("SPAKE2 server confirmation MAC mismatch")
            }
            return cA to kMain
        }
    }

    class ServerSession internal constructor(
        private val w: BigInteger,
        private val y: BigInteger,
        val publicMessage: ByteArray,
        private val context: ByteArray,
    ) {
        private var expectedCa: ByteArray? = null
        private var sharedKey: ByteArray? = null

        fun receiveClientShare(paBytes: ByteArray): ByteArray {
            val paPt = decodeUncompressed(paBytes)
            val unblinded = paPt.add(M.multiply(w).negate())
            val kPt = unblinded.multiply(y)
            require(!kPt.isInfinity) { "Derived SPAKE2 shared point is identity" }
            val (kMain, cA, cB) = computeConfirmation(context, paBytes, publicMessage, kPt.encodeUncompressed(), w)
            expectedCa = cA
            sharedKey = kMain
            return cB
        }

        fun verifyClientConfirm(caBytes: ByteArray): ByteArray {
            val exp = expectedCa ?: throw IllegalStateException("receiveClientShare not called")
            if (!MessageDigest.isEqual(exp, caBytes)) {
                throw SecurityException("SPAKE2 client confirmation MAC mismatch")
            }
            return sharedKey!!
        }
    }

    fun startClient(password: String, context: ByteArray): ClientSession {
        return startClientWithScalar(password.toByteArray(Charsets.UTF_8), context, randomNonZeroScalar())
    }

    internal fun startClientWithScalar(password: ByteArray, context: ByteArray, x: BigInteger): ClientSession {
        val w = deriveW(password)
        val pa = G.multiply(x).add(M.multiply(w)).encodeUncompressed()
        return ClientSession(w, x, pa, context.copyOf())
    }

    internal fun startServerWithScalar(password: ByteArray, context: ByteArray, y: BigInteger): ServerSession {
        val w = deriveW(password)
        val pb = G.multiply(y).add(N_PT.multiply(w)).encodeUncompressed()
        return ServerSession(w, y, pb, context.copyOf())
    }
}
