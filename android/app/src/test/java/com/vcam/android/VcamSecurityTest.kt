package com.vcam.android

import com.vcam.android.net.StreamClient
import com.vcam.android.protocol.VcamProtocol
import com.vcam.android.security.ClientCertGenerator
import com.vcam.android.security.ConscryptBootstrap
import com.vcam.android.security.HardwareCryptoProbe
import com.vcam.android.security.Spake2P256
import com.vcam.android.security.TrustedHostStore
import com.vcam.android.security.Vu2MediaCipher
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import java.io.File
import java.math.BigInteger
import java.net.InetAddress
import java.net.Socket
import java.nio.file.Files
import java.security.KeyStore
import java.security.SecureRandom
import java.security.cert.X509Certificate
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference
import javax.net.ssl.KeyManagerFactory
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLServerSocket
import javax.net.ssl.SSLSocket
import javax.net.ssl.TrustManager
import javax.net.ssl.X509TrustManager

/**
 * M2 Security Unit Test Gate running real Google Conscrypt (BoringSSL) TLS 1.3 mTLS,
 * RFC 5705 EKM parity, RFC 9382 SPAKE2-P256, VU2 AES-128-GCM / ChaCha20-Poly1305 AEAD,
 * hardware AES CPU feature detection, and trusted host fingerprint pinning.
 */
class VcamSecurityTest {

    @Test
    fun conscryptTls13MtlsHandshakeEkmSasParityAndMitmRejection() {
        val provider = ConscryptBootstrap.ensureInstalled()
        assertNotNull("Google Conscrypt provider must load on JVM", provider)

        val serverId = ClientCertGenerator.generateSelfSigned("FrameVCam Desktop", isClient = false)
        val clientId = ClientCertGenerator.generateSelfSigned("Android Phone", isClient = true)

        assertTrue(ConscryptBootstrap.verifyFingerprintMatch(serverId.spkiSha256, serverId.shortFingerprint))
        assertTrue(ConscryptBootstrap.verifyFingerprintMatch(serverId.spkiSha256, serverId.hexFingerprint))
        assertFalse(ConscryptBootstrap.verifyFingerprintMatch(serverId.spkiSha256, "AAAAAAAAAAAAAAAAAAAAAA"))

        // Build Conscrypt TLS 1.3 mTLS server socket
        val ks = KeyStore.getInstance(KeyStore.getDefaultType()).apply {
            load(null, null)
            setKeyEntry("srv", serverId.privateKey, CharArray(0), arrayOf(serverId.certificate))
        }
        val kmf = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm()).apply {
            init(ks, CharArray(0))
        }
        val observedClientSpki = AtomicReference<ByteArray?>(null)
        val srvTm = object : X509TrustManager {
            override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?) {
                require(!chain.isNullOrEmpty())
                observedClientSpki.set(ConscryptBootstrap.sha256Spki(chain[0]))
            }
            override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?) {}
            override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
        }
        val srvCtx = SSLContext.getInstance("TLSv1.3", provider).apply {
            init(kmf.keyManagers, arrayOf<TrustManager>(srvTm), SecureRandom())
        }

        val serverSock = srvCtx.serverSocketFactory.createServerSocket(0, 4, InetAddress.getByName("127.0.0.1")) as SSLServerSocket
        serverSock.enabledProtocols = arrayOf("TLSv1.3")
        serverSock.needClientAuth = true

        val srvAuthEkmRef = AtomicReference<ByteArray?>(null)
        val srvSasRef = AtomicReference<String?>(null)
        val srvMediaEkmRef = AtomicReference<ByteArray?>(null)
        val srvErrRef = AtomicReference<Throwable?>(null)
        val srvDone = CountDownLatch(1)
        val mediaSalt = ByteArray(16) { 0x42 }
        val testSessionId = 0x1122334455667788L

        val srvThread = Thread {
            try {
                (serverSock.accept() as SSLSocket).use { s ->
                    s.startHandshake()
                    assertEquals("TLSv1.3", s.session.protocol)
                    val peerCert = s.session.peerCertificates.first() as X509Certificate
                    val cSpki = ConscryptBootstrap.sha256Spki(peerCert)
                    srvAuthEkmRef.set(ConscryptBootstrap.exportAuthEkm(s, serverId.spkiSha256, cSpki))
                    srvSasRef.set(ConscryptBootstrap.exportSasCode(s, serverId.spkiSha256, cSpki))
                    srvMediaEkmRef.set(ConscryptBootstrap.exportMediaKeyMaterial(s, testSessionId, 0, mediaSalt))
                    val buf = ByteArray(16)
                    val n = s.inputStream.read(buf)
                    s.outputStream.write(buf, 0, n)
                    s.outputStream.flush()
                }
            } catch (t: Throwable) {
                srvErrRef.set(t)
            } finally {
                srvDone.countDown()
            }
        }
        srvThread.start()

        try {
            val observedServerSpki = AtomicReference<ByteArray?>(null)
            val cliCtx = ConscryptBootstrap.createMtlsClientContext(
                clientPrivateKey = clientId.privateKey,
                clientCert = clientId.certificate,
                pinnedServerFingerprint = serverId.shortFingerprint,
                onServerSpkiObserved = { observedServerSpki.set(it) },
            )
            Socket("127.0.0.1", serverSock.localPort).use { raw ->
                ConscryptBootstrap.wrapSocketAsTls13Mtls(raw, "127.0.0.1", serverSock.localPort, cliCtx).use { ssl ->
                    assertEquals("TLSv1.3", ssl.session.protocol)
                    val sSpki = observedServerSpki.get()!!
                    assertArrayEquals(serverId.spkiSha256, sSpki)

                    val cliAuthEkm = ConscryptBootstrap.exportAuthEkm(ssl, sSpki, clientId.spkiSha256)
                    val cliSas = ConscryptBootstrap.exportSasCode(ssl, sSpki, clientId.spkiSha256)
                    val cliMediaEkm = ConscryptBootstrap.exportMediaKeyMaterial(ssl, testSessionId, 0, mediaSalt)

                    ssl.outputStream.write("VCAM_PING".toByteArray())
                    ssl.outputStream.flush()
                    val echo = ByteArray(9)
                    val read = ssl.inputStream.read(echo)
                    assertEquals("VCAM_PING", String(echo, 0, read))

                    assertTrue(srvDone.await(5, TimeUnit.SECONDS))
                    assertNull(srvErrRef.get())
                    assertArrayEquals(clientId.spkiSha256, observedClientSpki.get())
                    assertArrayEquals(srvAuthEkmRef.get(), cliAuthEkm)
                    assertEquals(srvSasRef.get(), cliSas)
                    assertArrayEquals(srvMediaEkmRef.get(), cliMediaEkm)
                }
            }

            // Now verify MITM rejection when client pins a DIFFERENT server fingerprint
            val mitmDone = CountDownLatch(1)
            val mitmServer = Thread {
                try {
                    (serverSock.accept() as SSLSocket).use { s ->
                        try { s.startHandshake() } catch (_: Throwable) {}
                    }
                } catch (_: Throwable) {
                } finally {
                    mitmDone.countDown()
                }
            }
            mitmServer.start()

            val wrongPin = ClientCertGenerator.generateSelfSigned("Other PC", isClient = false).shortFingerprint
            val badCtx = ConscryptBootstrap.createMtlsClientContext(
                clientPrivateKey = clientId.privateKey,
                clientCert = clientId.certificate,
                pinnedServerFingerprint = wrongPin,
            )
            try {
                Socket("127.0.0.1", serverSock.localPort).use { raw ->
                    ConscryptBootstrap.wrapSocketAsTls13Mtls(raw, "127.0.0.1", serverSock.localPort, badCtx)
                }
                fail("Expected TLS handshake to fail on mismatched server SPKI pin (MITM)")
            } catch (_: Exception) {
                // Expected!
            }
            mitmDone.await(3, TimeUnit.SECONDS)
        } finally {
            serverSock.close()
        }
    }

    @Test
    fun spake2P256RoundtripWrongPinMitmContextAndGoldenDeterminism() {
        val ctxOk = ByteArray(32) { 0xA5.toByte() }
        val ctxMitm = ByteArray(32) { 0x5A.toByte() }

        // 1. Valid PIN + matching EKM context
        val cli = Spake2P256.startClientWithScalar("482915".toByteArray(), ctxOk, BigInteger.valueOf(7))
        val srv = Spake2P256.startServerWithScalar("482915".toByteArray(), ctxOk, BigInteger.valueOf(11))
        val cb = srv.receiveClientShare(cli.publicMessage)
        val (ca, kCli) = cli.finish(srv.publicMessage, cb)
        val kSrv = srv.verifyClientConfirm(ca)
        assertArrayEquals(kCli, kSrv)

        // 2. Wrong PIN fails
        val badCli = Spake2P256.startClientWithScalar("482916".toByteArray(), ctxOk, BigInteger.valueOf(7))
        val srv2 = Spake2P256.startServerWithScalar("482915".toByteArray(), ctxOk, BigInteger.valueOf(11))
        val cb2 = srv2.receiveClientShare(badCli.publicMessage)
        try {
            badCli.finish(srv2.publicMessage, cb2)
            fail("Wrong PIN must fail SPAKE2 confirmation")
        } catch (_: SecurityException) {
            // Expected
        }

        // 3. Same PIN but different TLS EKM context (active MITM) fails
        val mitmCli = Spake2P256.startClientWithScalar("482915".toByteArray(), ctxOk, BigInteger.valueOf(7))
        val mitmSrv = Spake2P256.startServerWithScalar("482915".toByteArray(), ctxMitm, BigInteger.valueOf(11))
        val cb3 = mitmSrv.receiveClientShare(mitmCli.publicMessage)
        try {
            mitmCli.finish(mitmSrv.publicMessage, cb3)
            fail("MITM context mismatch must fail SPAKE2 confirmation")
        } catch (_: SecurityException) {
            // Expected
        }
    }

    @Test
    fun vu2AeadBothCiphersProbeFragmentationAndTamperRejection() {
        ConscryptBootstrap.ensureInstalled()
        val ekm = ByteArray(44) { 0x3C }
        val sid = 0x123456789ABCDEF0L

        for (kind in listOf(Vu2MediaCipher.MediaCipher.AES_128_GCM, Vu2MediaCipher.MediaCipher.CHACHA20_POLY1305)) {
            val cipher = Vu2MediaCipher(sid, kind, ekm)

            // 1. Encrypted probe roundtrip
            val probe = cipher.encryptProbe(1, 0x0102030405060708L, Vu2MediaCipher.DIR_CLIENT_TO_SERVER)
            val decProbe = cipher.decryptDatagram(probe, expectedDirection = Vu2MediaCipher.DIR_CLIENT_TO_SERVER)
            assertTrue(decProbe.isProbe)
            assertEquals(8, decProbe.payload.size)

            // 2. Fragmented video frame + tunnel-safe MTU + tamper detection
            val frame = ByteArray(3500) { i -> ((i * 29 + 5) and 0xFF).toByte() }
            val flags = VcamProtocol.encodeRotationFlags(270, keyframe = true)
            val frags = cipher.encryptFrame(frameSeq = 9, flags = flags, payload = frame)
            assertEquals(4, frags.size)
            assertTrue(frags.all { it.size <= 1160 })

            val out = ByteArray(frame.size)
            var off = 0
            for (pkt in frags) {
                val dec = cipher.decryptDatagram(pkt, expectedDirection = Vu2MediaCipher.DIR_CLIENT_TO_SERVER)
                System.arraycopy(dec.payload, 0, out, off, dec.payload.size)
                off += dec.payload.size
            }
            assertArrayEquals(frame, out)

            // Flip 1 bit in AAD header -> must reject
            val badAad = frags[0].copyOf()
            badAad[3] = (badAad[3].toInt() xor 0x01).toByte()
            try {
                cipher.decryptDatagram(badAad, expectedDirection = Vu2MediaCipher.DIR_CLIENT_TO_SERVER)
                fail("Tampered AAD must fail AEAD authentication")
            } catch (_: Exception) {
            }

            // Flip 1 bit in tag -> must reject
            val badTag = frags[0].copyOf()
            badTag[badTag.size - 1] = (badTag[badTag.size - 1].toInt() xor 0x80).toByte()
            try {
                cipher.decryptDatagram(badTag, expectedDirection = Vu2MediaCipher.DIR_CLIENT_TO_SERVER)
                fail("Tampered ciphertext/tag must fail AEAD authentication")
            } catch (_: Exception) {
            }
        }
    }

    @Test
    fun vu2MatchesRustGoldenVectorsByteForByte() {
        ConscryptBootstrap.ensureInstalled()
        val ekm = ByteArray(44) { 0x3C }
        val sid = 0x123456789ABCDEF0L
        val token = 0x0102030405060708L

        val rustAesHex = "56320000123456789abcdef00000000100000000494e23e2eec0157f15911fa65fa24389dabc9de417e82f69"
        val rustChachaHex = "56320008123456789abcdef000000001000000006d4dff50e1f4ce08ef22fc027d8a2a51f9464160ef2ca4a3"

        val aesCipher = Vu2MediaCipher(sid, Vu2MediaCipher.MediaCipher.AES_128_GCM, ekm)
        val aesProbe = aesCipher.encryptProbe(1, token, Vu2MediaCipher.DIR_CLIENT_TO_SERVER)
        assertEquals(rustAesHex, bytesToHex(aesProbe))
        val decAes = aesCipher.decryptDatagram(hexToBytes(rustAesHex), expectedDirection = Vu2MediaCipher.DIR_CLIENT_TO_SERVER)
        assertTrue(decAes.isProbe)

        val chachaCipher = Vu2MediaCipher(sid, Vu2MediaCipher.MediaCipher.CHACHA20_POLY1305, ekm)
        val chachaProbe = chachaCipher.encryptProbe(1, token, Vu2MediaCipher.DIR_CLIENT_TO_SERVER)
        assertEquals(rustChachaHex, bytesToHex(chachaProbe))
        val decChacha = chachaCipher.decryptDatagram(hexToBytes(rustChachaHex), expectedDirection = Vu2MediaCipher.DIR_CLIENT_TO_SERVER)
        assertTrue(decChacha.isProbe)
    }

    private fun bytesToHex(b: ByteArray): String = b.joinToString("") { "%02x".format(it.toInt() and 0xFF) }

    private fun hexToBytes(hex: String): ByteArray {
        val out = ByteArray(hex.length / 2)
        for (i in out.indices) {
            out[i] = hex.substring(i * 2, i * 2 + 2).toInt(16).toByte()
        }
        return out
    }

    @Test
    fun hardwareAesCpuProbeAndTrustedHostStore() {
        assertTrue(
            HardwareCryptoProbe.parseCpuInfoHasHwAes(
                "Features\t: fp asimd evtstrm aes pmull sha1 sha2 crc32",
                "arm64-v8a",
            ),
        )
        assertFalse(
            HardwareCryptoProbe.parseCpuInfoHasHwAes(
                "Features\t: fp asimd evtstrm crc32",
                "arm64-v8a",
            ),
        )
        assertFalse(
            HardwareCryptoProbe.parseCpuInfoHasHwAes(
                "Features\t: half thumb fastmult vfp edsp neon aes pmull",
                "armeabi-v7a",
            ),
        )

        val tmpDir = Files.createTempDirectory("vcam-sec-test").toFile()
        try {
            val id1 = ClientCertGenerator.loadOrCreate(tmpDir, "DemoPhone")
            val id2 = ClientCertGenerator.loadOrCreate(tmpDir, "DemoPhone")
            assertEquals(id1.hexFingerprint, id2.hexFingerprint)

            val storeFile = File(tmpDir, "trusted_hosts.json")
            val store = TrustedHostStore(storeFile)
            val fpHex = "a".repeat(64)
            store.trustHost("192.0.2.10", 9000, fpHex)
            assertEquals(fpHex, store.getPinnedFingerprint("192.0.2.10", 9000))
            assertTrue(store.isFingerprintTrusted(fpHex))

            // Reload from disk verifies persistence
            val reloaded = TrustedHostStore(storeFile)
            assertEquals(fpHex, reloaded.getPinnedFingerprint("192.0.2.10", 9000))
            reloaded.forgetHost("192.0.2.10", 9000)
            assertNull(reloaded.getPinnedFingerprint("192.0.2.10", 9000))
        } finally {
            tmpDir.deleteRecursively()
        }
    }

    @Test
    fun encryptionSyncQrFlagAndDowngradeConfirmationPolicy() {
        val plainQr = VcamProtocol.parseConnectTarget("vcam://connect?v=2&host=127.0.0.1&port=9000&enc=0")
        assertNotNull(plainQr)
        assertFalse(plainQr!!.encrypted)
        assertEquals("127.0.0.1", plainQr.host)
        assertEquals(9000, plainQr.port)

        val encQr = VcamProtocol.parseConnectTarget("vcam://connect?v=2&host=192.0.2.10&port=9000&fp=abc&tok=xyz")
        assertNotNull(encQr)
        assertTrue(encQr!!.encrypted)

        val tmpDir = Files.createTempDirectory("vcam-sync-test").toFile()
        try {
            val store = TrustedHostStore(File(tmpDir, "trusted_hosts.json"))
            val trustedFp = "b".repeat(64)
            val unknownFp = "c".repeat(64)
            store.trustHost("192.0.2.10", 9000, trustedFp)

            // Loopback hosts auto-sync plaintext without popup
            assertFalse(StreamClient.requiresPlaintextSyncConfirmation("127.0.0.1", unknownFp, store))
            assertFalse(StreamClient.requiresPlaintextSyncConfirmation("::1", unknownFp, store))
            assertFalse(StreamClient.requiresPlaintextSyncConfirmation("localhost", unknownFp, store))

            // Cryptographically verified trusted host auto-syncs plaintext without popup
            assertFalse(StreamClient.requiresPlaintextSyncConfirmation("192.0.2.10", trustedFp, store))

            // Untrusted remote host MUST require explicit user confirmation (blocks silent MITM downgrade)
            assertTrue(StreamClient.requiresPlaintextSyncConfirmation("192.0.2.10", unknownFp, store))
            assertTrue(StreamClient.requiresPlaintextSyncConfirmation("192.0.2.99", unknownFp, null))
        } finally {
            tmpDir.deleteRecursively()
        }
    }
}
