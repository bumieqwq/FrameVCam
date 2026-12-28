package com.vcam.android.security

import org.conscrypt.Conscrypt
import java.io.ByteArrayInputStream
import java.net.Socket
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.security.KeyStore
import java.security.MessageDigest
import java.security.PrivateKey
import java.security.Provider
import java.security.SecureRandom
import java.security.Security
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import java.util.Base64
import javax.net.ssl.KeyManagerFactory
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLEngine
import javax.net.ssl.SSLSocket
import javax.net.ssl.TrustManager
import javax.net.ssl.X509TrustManager

/**
 * Google Conscrypt (BoringSSL) bootstrap providing uniform TLS 1.3 mTLS, RFC 5705 EKM,
 * and assembly-accelerated AES-GCM / ChaCha20-Poly1305 across Android API 24–36 and JVM tests.
 */
object ConscryptBootstrap {
    const val EKM_LABEL_AUTH = "EXPORTER-vcam-v2-auth"
    const val EKM_LABEL_SAS = "EXPORTER-vcam-v2-sas"
    const val EKM_LABEL_MEDIA = "EXPORTER-vcam-v2-media"

    @Volatile
    private var cachedProvider: Provider? = null

    fun ensureInstalled(): Provider? {
        cachedProvider?.let { return it }
        synchronized(this) {
            cachedProvider?.let { return it }
            return try {
                val existing = Security.getProvider("Conscrypt")
                if (existing != null) {
                    cachedProvider = existing
                    existing
                } else {
                    val p = Conscrypt.newProvider()
                    // Append rather than hijacking slot 1 so OpenJDK JarVerifier keeps SUN/SunRsaSign
                    // while all VCam TLS 1.3 & VU2 calls pass `provider` explicitly to BoringSSL.
                    Security.addProvider(p)
                    cachedProvider = p
                    p
                }
            } catch (_: Throwable) {
                null
            }
        }
    }

    fun providerOrNull(): Provider? = ensureInstalled()

    fun sha256Spki(cert: X509Certificate): ByteArray {
        return MessageDigest.getInstance("SHA-256").digest(cert.publicKey.encoded)
    }

    fun shortFingerprintB64Url(spkiSha256: ByteArray): String {
        val prefix = spkiSha256.copyOfRange(0, 16)
        return encodeBase64UrlNoPad(prefix)
    }

    fun hexFingerprint(spkiSha256: ByteArray): String {
        val sb = StringBuilder(spkiSha256.size * 2)
        for (b in spkiSha256) {
            sb.append(String.format("%02x", b.toInt() and 0xFF))
        }
        return sb.toString()
    }

    fun verifyFingerprintMatch(spkiSha256: ByteArray, candidate: String): Boolean {
        val trimmed = candidate.trim()
        if (trimmed.isEmpty()) return false
        if (trimmed.length == 64) {
            return MessageDigest.isEqual(
                hexFingerprint(spkiSha256).toByteArray(Charsets.US_ASCII),
                trimmed.lowercase().toByteArray(Charsets.US_ASCII),
            )
        }
        val decoded = decodeBase64UrlNoPad(trimmed) ?: return false
        return when (decoded.size) {
            16 -> MessageDigest.isEqual(spkiSha256.copyOfRange(0, 16), decoded)
            32 -> MessageDigest.isEqual(spkiSha256, decoded)
            else -> false
        }
    }

    fun deriveSasCode(ekmSas: ByteArray): String {
        require(ekmSas.size >= 4) { "ekmSas must be at least 4 bytes" }
        val raw = ByteBuffer.wrap(ekmSas, 0, 4).order(ByteOrder.BIG_ENDIAN).int.toLong() and 0xFFFFFFFFL
        val code = (raw % 1_000_000L).toInt()
        return String.format("%03d-%03d", code / 1000, code % 1000)
    }

    /**
     * Build a TLS 1.3 mTLS SSLContext presenting the client's ECDSA P-256 certificate and
     * verifying/recording the Desktop server's SPKI SHA-256 fingerprint.
     */
    fun createMtlsClientContext(
        clientPrivateKey: PrivateKey,
        clientCert: X509Certificate,
        pinnedServerFingerprint: String? = null,
        onServerSpkiObserved: (ByteArray) -> Unit = {},
    ): SSLContext {
        val provider = ensureInstalled()
            ?: throw IllegalStateException("Google Conscrypt provider unavailable")

        val ks = KeyStore.getInstance(KeyStore.getDefaultType()).apply {
            load(null, null)
            setKeyEntry("vcam-client", clientPrivateKey, CharArray(0), arrayOf(clientCert))
        }
        val kmf = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm()).apply {
            init(ks, CharArray(0))
        }

        val pin = pinnedServerFingerprint?.trim().orEmpty()
        val trustManager = object : X509TrustManager {
            override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?) {
                throw CertificateException("Client trust not used on client side")
            }

            override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?) {
                if (chain.isNullOrEmpty()) {
                    throw CertificateException("Server presented empty certificate chain")
                }
                val leaf = chain[0]
                val spki = sha256Spki(leaf)
                onServerSpkiObserved(spki)
                if (pin.isNotEmpty() && !verifyFingerprintMatch(spki, pin)) {
                    throw CertificateException(
                        "Server certificate fingerprint mismatch (possible MITM): got=${shortFingerprintB64Url(spki)}",
                    )
                }
            }

            override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
        }

        return SSLContext.getInstance("TLSv1.3", provider).apply {
            init(kmf.keyManagers, arrayOf<TrustManager>(trustManager), SecureRandom())
        }
    }

    /**
     * Wrap an already-connected TCP Socket into a strict TLS 1.3 mTLS Conscrypt SSLSocket.
     */
    fun wrapSocketAsTls13Mtls(
        rawSocket: Socket,
        host: String,
        port: Int,
        sslContext: SSLContext,
    ): SSLSocket {
        val ssl = sslContext.socketFactory.createSocket(rawSocket, host, port, true) as SSLSocket
        ssl.useClientMode = true
        ssl.enabledProtocols = arrayOf("TLSv1.3")
        val preferredSuites = listOf(
            "TLS_AES_128_GCM_SHA256",
            "TLS_CHACHA20_POLY1305_SHA256",
            "TLS_AES_256_GCM_SHA384",
        ).filter { it in ssl.supportedCipherSuites }
        if (preferredSuites.isNotEmpty()) {
            ssl.enabledCipherSuites = preferredSuites.toTypedArray()
        }
        ssl.startHandshake()
        if (ssl.session.protocol != "TLSv1.3") {
            ssl.close()
            throw javax.net.ssl.SSLHandshakeException("Expected TLSv1.3, negotiated ${ssl.session.protocol}")
        }
        return ssl
    }

    /**
     * Create a transport-agnostic TLS 1.3 mTLS Conscrypt SSLEngine for UDP-based (`VC`) control sessions.
     */
    fun createTls13MtlsEngine(
        host: String,
        port: Int,
        sslContext: SSLContext,
    ): SSLEngine {
        val engine = sslContext.createSSLEngine(host, port)
        engine.useClientMode = true
        engine.enabledProtocols = arrayOf("TLSv1.3")
        val preferredSuites = listOf(
            "TLS_AES_128_GCM_SHA256",
            "TLS_CHACHA20_POLY1305_SHA256",
            "TLS_AES_256_GCM_SHA384",
        ).filter { it in engine.supportedCipherSuites }
        if (preferredSuites.isNotEmpty()) {
            engine.enabledCipherSuites = preferredSuites.toTypedArray()
        }
        return engine
    }

    fun exportKeyingMaterial(sslSocket: SSLSocket, label: String, context: ByteArray, length: Int): ByteArray {
        return Conscrypt.exportKeyingMaterial(sslSocket, label, context, length)
            ?: throw javax.net.ssl.SSLException("Conscrypt exportKeyingMaterial returned null for $label")
    }

    fun exportKeyingMaterial(sslEngine: SSLEngine, label: String, context: ByteArray, length: Int): ByteArray {
        return Conscrypt.exportKeyingMaterial(sslEngine, label, context, length)
            ?: throw javax.net.ssl.SSLException("Conscrypt exportKeyingMaterial(SSLEngine) returned null for $label")
    }

    fun exportAuthEkm(sslSocket: SSLSocket, serverSpki: ByteArray, clientSpki: ByteArray): ByteArray {
        val ctx = ByteArray(64)
        System.arraycopy(serverSpki, 0, ctx, 0, 32)
        System.arraycopy(clientSpki, 0, ctx, 32, 32)
        return exportKeyingMaterial(sslSocket, EKM_LABEL_AUTH, ctx, 32)
    }

    fun exportAuthEkm(sslEngine: SSLEngine, serverSpki: ByteArray, clientSpki: ByteArray): ByteArray {
        val ctx = ByteArray(64)
        System.arraycopy(serverSpki, 0, ctx, 0, 32)
        System.arraycopy(clientSpki, 0, ctx, 32, 32)
        return exportKeyingMaterial(sslEngine, EKM_LABEL_AUTH, ctx, 32)
    }

    fun exportSasCode(sslSocket: SSLSocket, serverSpki: ByteArray, clientSpki: ByteArray): String {
        val ctx = ByteArray(64)
        System.arraycopy(serverSpki, 0, ctx, 0, 32)
        System.arraycopy(clientSpki, 0, ctx, 32, 32)
        val raw = exportKeyingMaterial(sslSocket, EKM_LABEL_SAS, ctx, 32)
        return deriveSasCode(raw)
    }

    fun exportSasCode(sslEngine: SSLEngine, serverSpki: ByteArray, clientSpki: ByteArray): String {
        val ctx = ByteArray(64)
        System.arraycopy(serverSpki, 0, ctx, 0, 32)
        System.arraycopy(clientSpki, 0, ctx, 32, 32)
        val raw = exportKeyingMaterial(sslEngine, EKM_LABEL_SAS, ctx, 32)
        return deriveSasCode(raw)
    }

    fun exportMediaKeyMaterial(
        sslSocket: SSLSocket,
        sessionId: Long,
        cipherId: Int,
        serverSalt16: ByteArray,
    ): ByteArray {
        require(serverSalt16.size == 16) { "serverSalt must be 16 bytes" }
        val ctx = ByteArray(25)
        ByteBuffer.wrap(ctx, 0, 8).order(ByteOrder.BIG_ENDIAN).putLong(sessionId)
        ctx[8] = (cipherId and 0xFF).toByte()
        System.arraycopy(serverSalt16, 0, ctx, 9, 16)
        return exportKeyingMaterial(sslSocket, EKM_LABEL_MEDIA, ctx, 44)
    }

    fun exportMediaKeyMaterial(
        sslEngine: SSLEngine,
        sessionId: Long,
        cipherId: Int,
        serverSalt16: ByteArray,
    ): ByteArray {
        require(serverSalt16.size == 16) { "serverSalt must be 16 bytes" }
        val ctx = ByteArray(25)
        ByteBuffer.wrap(ctx, 0, 8).order(ByteOrder.BIG_ENDIAN).putLong(sessionId)
        ctx[8] = (cipherId and 0xFF).toByte()
        System.arraycopy(serverSalt16, 0, ctx, 9, 16)
        return exportKeyingMaterial(sslEngine, EKM_LABEL_MEDIA, ctx, 44)
    }

    internal fun encodeBase64UrlNoPad(data: ByteArray): String {
        val alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        val out = StringBuilder(((data.size + 2) / 3) * 4)
        var i = 0
        while (i < data.size) {
            val b0 = data[i].toInt() and 0xFF
            val has1 = i + 1 < data.size
            val has2 = i + 2 < data.size
            val b1 = if (has1) data[i + 1].toInt() and 0xFF else 0
            val b2 = if (has2) data[i + 2].toInt() and 0xFF else 0
            val n = (b0 shl 16) or (b1 shl 8) or b2
            out.append(alphabet[(n ushr 18) and 0x3F])
            out.append(alphabet[(n ushr 12) and 0x3F])
            if (has1) out.append(alphabet[(n ushr 6) and 0x3F])
            if (has2) out.append(alphabet[n and 0x3F])
            i += 3
        }
        return out.toString()
    }

    internal fun decodeBase64UrlNoPad(s: String): ByteArray? {
        val clean = s.trim()
        if (clean.isEmpty()) return null
        val rev = IntArray(128) { -1 }
        val alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        for (idx in alphabet.indices) rev[alphabet[idx].code] = idx
        val out = ByteArray((clean.length * 3) / 4)
        var outPos = 0
        var buf = 0
        var bits = 0
        for (ch in clean) {
            if (ch == '=') break
            val c = ch.code
            if (c >= 128 || rev[c] < 0) return null
            buf = (buf shl 6) or rev[c]
            bits += 6
            if (bits >= 8) {
                bits -= 8
                if (outPos >= out.size) return null
                out[outPos++] = ((buf ushr bits) and 0xFF).toByte()
            }
        }
        return out.copyOf(outPos)
    }
}
