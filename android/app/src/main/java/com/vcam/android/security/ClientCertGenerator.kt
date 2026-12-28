package com.vcam.android.security

import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.File
import java.math.BigInteger
import java.security.KeyFactory
import java.security.KeyPair
import java.security.KeyPairGenerator
import java.security.PrivateKey
import java.security.SecureRandom
import java.security.Signature
import java.security.cert.CertificateFactory
import java.security.cert.X509Certificate
import java.security.spec.ECGenParameterSpec
import java.security.spec.PKCS8EncodedKeySpec

/**
 * Pure-Kotlin RFC 5280 DER encoder generating a compliant ECDSA P-256 self-signed X.509v3
 * mTLS certificate (BasicConstraints CA=false, KeyUsage=digitalSignature, EKU=clientAuth/serverAuth).
 *
 * Completely eliminates BouncyCastle (~5MB) AND avoids Android 7-9 AndroidKeyStore
 * `KEY_USAGE_BIT_INCORRECT` quirks during strict BoringSSL / rustls TLS 1.3 mTLS handshakes.
 */
object ClientCertGenerator {

    data class Identity(
        val privateKey: PrivateKey,
        val certificate: X509Certificate,
        val certDer: ByteArray,
        val keyDer: ByteArray,
        val spkiSha256: ByteArray,
    ) {
        val hexFingerprint: String get() = ConscryptBootstrap.hexFingerprint(spkiSha256)
        val shortFingerprint: String get() = ConscryptBootstrap.shortFingerprintB64Url(spkiSha256)
    }

    fun loadOrCreate(storageDir: File, commonName: String = "FrameVCam Android"): Identity {
        val certFile = File(storageDir, "client_cert.der")
        val keyFile = File(storageDir, "client_key.pk8")
        if (certFile.isFile && keyFile.isFile) {
            try {
                val certDer = certFile.readBytes()
                val keyDer = keyFile.readBytes()
                val cf = CertificateFactory.getInstance("X.509")
                val cert = cf.generateCertificate(ByteArrayInputStream(certDer)) as X509Certificate
                val key = KeyFactory.getInstance("EC").generatePrivate(PKCS8EncodedKeySpec(keyDer))
                val spki = ConscryptBootstrap.sha256Spki(cert)
                return Identity(key, cert, certDer, keyDer, spki)
            } catch (_: Exception) {
                // Regenerate corrupted local identity cleanly
            }
        }
        val created = generateSelfSigned(commonName = commonName, isClient = true)
        try {
            storageDir.mkdirs()
            keyFile.writeBytes(created.keyDer)
            certFile.writeBytes(created.certDer)
            keyFile.setReadable(false, false)
            keyFile.setReadable(true, true)
            keyFile.setWritable(false, false)
            keyFile.setWritable(true, true)
        } catch (_: Exception) {
        }
        return created
    }

    fun generateSelfSigned(commonName: String, isClient: Boolean = true): Identity {
        val kpg = KeyPairGenerator.getInstance("EC")
        kpg.initialize(ECGenParameterSpec("secp256r1"), SecureRandom())
        val kp: KeyPair = kpg.generateKeyPair()
        val certDer = buildSignedX509Der(kp, commonName, isClient)
        val cf = CertificateFactory.getInstance("X.509")
        val cert = cf.generateCertificate(ByteArrayInputStream(certDer)) as X509Certificate
        val spki = ConscryptBootstrap.sha256Spki(cert)
        return Identity(
            privateKey = kp.private,
            certificate = cert,
            certDer = certDer,
            keyDer = kp.private.encoded,
            spkiSha256 = spki,
        )
    }

    private fun buildSignedX509Der(kp: KeyPair, commonName: String, isClient: Boolean): ByteArray {
        val serialBytes = ByteArray(16)
        SecureRandom().nextBytes(serialBytes)
        serialBytes[0] = (serialBytes[0].toInt() and 0x7F).toByte()
        if (serialBytes[0].toInt() == 0) serialBytes[0] = 0x01
        val serial = BigInteger(1, serialBytes)

        // ecdsa-with-SHA256 = 1.2.840.10045.4.3.2
        val sigAlgId = derSeq(derOid(intArrayOf(1, 2, 840, 10045, 4, 3, 2)))

        // Subject / Issuer DN: SEQUENCE { SET { SEQUENCE { X.520 commonName OID, UTF8String(cn) } } }
        val cnAttr = derSeq(derOid(intArrayOf(2, 5, 4, 3)), derUtf8(commonName))
        val nameDn = derSeq(derSet(cnAttr))

        // Validity: 2024-01-01 to 2045-01-01 (UTCTime)
        val validity = derSeq(
            derUtcTime("240101000000Z"),
            derUtcTime("450101000000Z"),
        )

        // SubjectPublicKeyInfo (exact DER from JCA)
        val spki = kp.public.encoded

        // Extensions: BasicConstraints(CA=false), KeyUsage(digitalSignature), EKU(clientAuth/serverAuth)
        val extBasic = derSeq(
            derOid(intArrayOf(2, 5, 29, 19)),
            derBoolean(true),
            derOctetString(derSeq()),
        )
        // KeyUsage BIT STRING: 7 unused bits, bit 0 = digitalSignature (0x80)
        val extKeyUsage = derSeq(
            derOid(intArrayOf(2, 5, 29, 15)),
            derBoolean(true),
            derOctetString(derBitString(byteArrayOf(0x80.toByte()), unusedBits = 7)),
        )
        val ekuOid = if (isClient) intArrayOf(1, 3, 6, 1, 5, 5, 7, 3, 2) else intArrayOf(1, 3, 6, 1, 5, 5, 7, 3, 1)
        val extEku = derSeq(
            derOid(intArrayOf(2, 5, 29, 37)),
            derOctetString(derSeq(derOid(ekuOid))),
        )
        val extensions = derExplicitTag(3, derSeq(extBasic, extKeyUsage, extEku))

        // TBSCertificate
        val tbs = derSeq(
            derExplicitTag(0, derInteger(BigInteger.valueOf(2))), // v3
            derInteger(serial),
            sigAlgId,
            nameDn,
            validity,
            nameDn,
            spki,
            extensions,
        )

        val signer = Signature.getInstance("SHA256withECDSA")
        signer.initSign(kp.private)
        signer.update(tbs)
        val sigBytes = signer.sign()

        return derSeq(tbs, sigAlgId, derBitString(sigBytes, unusedBits = 0))
    }

    // --- Minimal ASN.1 DER Primitives ---

    private fun derTag(tag: Int, content: ByteArray): ByteArray {
        val out = ByteArrayOutputStream(content.size + 6)
        out.write(tag)
        writeDerLength(out, content.size)
        out.write(content)
        return out.toByteArray()
    }

    private fun writeDerLength(out: ByteArrayOutputStream, len: Int) {
        if (len < 128) {
            out.write(len)
        } else if (len < 256) {
            out.write(0x81)
            out.write(len)
        } else if (len < 65536) {
            out.write(0x82)
            out.write((len ushr 8) and 0xFF)
            out.write(len and 0xFF)
        } else {
            out.write(0x83)
            out.write((len ushr 16) and 0xFF)
            out.write((len ushr 8) and 0xFF)
            out.write(len and 0xFF)
        }
    }

    private fun derSeq(vararg items: ByteArray): ByteArray {
        val body = ByteArrayOutputStream()
        for (it in items) body.write(it)
        return derTag(0x30, body.toByteArray())
    }

    private fun derSet(vararg items: ByteArray): ByteArray {
        val body = ByteArrayOutputStream()
        for (it in items) body.write(it)
        return derTag(0x31, body.toByteArray())
    }

    private fun derExplicitTag(num: Int, inner: ByteArray): ByteArray = derTag(0xA0 or num, inner)

    private fun derInteger(v: BigInteger): ByteArray = derTag(0x02, v.toByteArray())

    private fun derBoolean(v: Boolean): ByteArray = derTag(0x01, byteArrayOf(if (v) 0xFF.toByte() else 0x00))

    private fun derOctetString(b: ByteArray): ByteArray = derTag(0x04, b)

    private fun derUtf8(s: String): ByteArray = derTag(0x0C, s.toByteArray(Charsets.UTF_8))

    private fun derUtcTime(s: String): ByteArray = derTag(0x17, s.toByteArray(Charsets.US_ASCII))

    private fun derBitString(bytes: ByteArray, unusedBits: Int): ByteArray {
        val body = ByteArray(1 + bytes.size)
        body[0] = unusedBits.toByte()
        System.arraycopy(bytes, 0, body, 1, bytes.size)
        return derTag(0x03, body)
    }

    private fun derOid(arcs: IntArray): ByteArray {
        val out = ByteArrayOutputStream()
        out.write(arcs[0] * 40 + arcs[1])
        for (i in 2 until arcs.size) {
            var v = arcs[i]
            val tmp = IntArray(5)
            var cnt = 0
            tmp[cnt++] = v and 0x7F
            v = v ushr 7
            while (v > 0) {
                tmp[cnt++] = (v and 0x7F) or 0x80
                v = v ushr 7
            }
            for (j in cnt - 1 downTo 0) out.write(tmp[j])
        }
        return derTag(0x06, out.toByteArray())
    }
}
