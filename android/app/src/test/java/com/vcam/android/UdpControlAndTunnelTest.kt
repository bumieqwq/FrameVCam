package com.vcam.android

import com.vcam.android.net.ConscryptTlsEngineChannel
import com.vcam.android.net.NetworkSocketDialer
import com.vcam.android.net.StreamClient
import com.vcam.android.net.UdpControlChannel
import com.vcam.android.protocol.VcamProtocol
import com.vcam.android.security.ClientCertGenerator
import com.vcam.android.security.ConscryptBootstrap
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.net.ServerSocket
import java.net.SocketTimeoutException
import java.nio.ByteBuffer
import java.security.KeyStore
import java.security.SecureRandom
import java.security.cert.X509Certificate
import java.util.Random
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference
import javax.net.ssl.KeyManagerFactory
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLEngine
import javax.net.ssl.SSLEngineResult
import javax.net.ssl.SSLHandshakeException
import javax.net.ssl.SSLServerSocket
import javax.net.ssl.SSLSocket
import javax.net.ssl.TrustManager
import javax.net.ssl.X509TrustManager

/**
 * M3 Hard Unit-Test Gate:
 * - Byte-for-byte VC wire format parity with Desktop Python (`udp_control.py`).
 * - Conscrypt `SSLEngine` TLS 1.3 mTLS handshake + RFC 5705 EKM_AUTH/EKM_SAS/EKM_MEDIA parity over VC UDP.
 * - Lossy/reordered/duplicated UDP transport recovery (20% drops) and MITM fingerprint rejection.
 * - NetworkSocketDialer RFC1918/CGNAT/ULA detection & longest-prefix VPN/Wi-Fi selection.
 */
class UdpControlAndTunnelTest {

    private fun bytesToHex(data: ByteArray): String {
        val sb = StringBuilder(data.size * 2)
        for (b in data) sb.append(String.format("%02x", b.toInt() and 0xFF))
        return sb.toString()
    }

    @Test
    fun vcWireFormatMatchesDesktopGoldenVectorAndEnforcesMtuCap() {
        val pkt = UdpControlChannel.packPacket(
            pktType = UdpControlChannel.PKT_DATA,
            connId = 0x11223344,
            flags = UdpControlChannel.FLAG_HAS_COOKIE,
            seq = 7,
            ack = 5,
            sackMask = 0x00000005,
            payload = "VCAM".toByteArray(Charsets.US_ASCII),
        )
        assertEquals(24, pkt.size)
        // Exact same golden hex vector asserted in Desktop `tests/test_udp_control_channel.py`
        assertEquals("56430401112233440000000700000005000000055643414d", bytesToHex(pkt))

        val parsed = UdpControlChannel.parsePacket(pkt)
        assertNotNull(parsed)
        assertEquals(UdpControlChannel.PKT_DATA, parsed!!.pktType)
        assertEquals(UdpControlChannel.FLAG_HAS_COOKIE, parsed.flags)
        assertEquals(0x11223344, parsed.connId)
        assertEquals(7, parsed.seq)
        assertEquals(5, parsed.ack)
        assertEquals(0x00000005, parsed.sackMask)
        assertArrayEquals("VCAM".toByteArray(Charsets.US_ASCII), parsed.payload)

        // MTU cap check: 20 + 1060 = 1080 B UDP payload
        val maxPkt = UdpControlChannel.packPacket(
            pktType = UdpControlChannel.PKT_DATA,
            connId = 1,
            seq = 1,
            payload = ByteArray(UdpControlChannel.MAX_VC_PAYLOAD) { 0x5A },
        )
        assertEquals(1080, maxPkt.size)
        try {
            UdpControlChannel.packPacket(
                pktType = UdpControlChannel.PKT_DATA,
                connId = 1,
                seq = 1,
                payload = ByteArray(UdpControlChannel.MAX_VC_PAYLOAD + 1),
            )
            fail("Expected IllegalArgumentException for oversized VC payload")
        } catch (_: IllegalArgumentException) {
            // expected
        }
    }

    @Test
    fun networkSocketDialerClassifiesTunnelIpsAndSelectsLongestPrefixVpnFirst() {
        // Private / CGNAT / ULA tunnel addresses
        assertTrue(NetworkSocketDialer.isPrivateOrTunnelAddress(InetAddress.getByName("10.8.0.2")))
        assertTrue(NetworkSocketDialer.isPrivateOrTunnelAddress(InetAddress.getByName("172.16.0.9")))
        assertTrue(NetworkSocketDialer.isPrivateOrTunnelAddress(InetAddress.getByName("192.168.1.10")))
        assertTrue(NetworkSocketDialer.isPrivateOrTunnelAddress(InetAddress.getByName("100.64.0.10")))
        assertTrue(NetworkSocketDialer.isPrivateOrTunnelAddress(InetAddress.getByName("fd7a:115c:a1e0::10")))

        // Loopback, link-local, and public documentation IPs must return false
        assertFalse(NetworkSocketDialer.isPrivateOrTunnelAddress(InetAddress.getByName("127.0.0.1")))
        assertFalse(NetworkSocketDialer.isPrivateOrTunnelAddress(InetAddress.getByName("::1")))
        assertFalse(NetworkSocketDialer.isPrivateOrTunnelAddress(InetAddress.getByName("169.254.10.20")))
        assertFalse(NetworkSocketDialer.isPrivateOrTunnelAddress(InetAddress.getByName("fe80::1")))
        assertFalse(NetworkSocketDialer.isPrivateOrTunnelAddress(InetAddress.getByName("198.51.100.20")))

        // Longest prefix wins, default /0 ignored, VPN beats Wi-Fi on equal prefix length
        val target = InetAddress.getByName("10.8.0.2")
        val candidates = listOf(
            NetworkSocketDialer.RouteCandidate(1, InetAddress.getByName("0.0.0.0"), 0, isVpn = true, isWifiOrEthernet = false),
            NetworkSocketDialer.RouteCandidate(2, InetAddress.getByName("10.0.0.0"), 8, isVpn = false, isWifiOrEthernet = true),
            NetworkSocketDialer.RouteCandidate(3, InetAddress.getByName("10.8.0.0"), 24, isVpn = false, isWifiOrEthernet = true),
            NetworkSocketDialer.RouteCandidate(4, InetAddress.getByName("10.8.0.0"), 24, isVpn = true, isWifiOrEthernet = false),
        )
        assertEquals(4, NetworkSocketDialer.selectBestRouteCandidate(target, candidates))

        // No match for unrelated public IP
        assertNull(NetworkSocketDialer.selectBestRouteCandidate(InetAddress.getByName("203.0.113.5"), candidates))
    }

    /**
     * Minimal JVM test peer implementing Desktop's `VC` cookie handshake + Conscrypt server `SSLEngine`
     * with configurable packet drop rate so we test real Conscrypt TLS 1.3 mTLS + EKM parity end-to-end.
     */
    private class MockVcTlsServer(
        private val serverId: ClientCertGenerator.Identity,
        private val dropProbability: Double = 0.0,
    ) {
        val sock = DatagramSocket(0, InetAddress.getByName("127.0.0.1"))
        val port: Int = sock.localPort
        val stopFlag = AtomicBoolean(false)
        val serverAuthEkm = AtomicReference<ByteArray?>(null)
        val serverSas = AtomicReference<String?>(null)
        val serverMediaEkm = AtomicReference<ByteArray?>(null)
        val receivedAppPayload = AtomicReference<ByteArray?>(null)
        private val rng = Random(20261228L)
        private var thread: Thread? = null

        fun start(expectedPayloadLen: Int, mediaSessionId: Long, mediaSalt16: ByteArray) {
            sock.soTimeout = 50
            thread = Thread({
                val provider = ConscryptBootstrap.ensureInstalled()!!
                val ks = KeyStore.getInstance(KeyStore.getDefaultType()).apply {
                    load(null, null)
                    setKeyEntry("srv", serverId.privateKey, CharArray(0), arrayOf(serverId.certificate))
                }
                val kmf = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm()).apply {
                    init(ks, CharArray(0))
                }
                val observedClientSpki = AtomicReference<ByteArray?>(null)
                val tm = object : X509TrustManager {
                    override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?) {
                        observedClientSpki.set(ConscryptBootstrap.sha256Spki(chain!![0]))
                    }
                    override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?) {}
                    override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
                }
                val ctx = SSLContext.getInstance("TLSv1.3", provider).apply {
                    init(kmf.keyManagers, arrayOf<TrustManager>(tm), SecureRandom())
                }
                val engine = ctx.createSSLEngine().apply {
                    useClientMode = false
                    needClientAuth = true
                    enabledProtocols = arrayOf("TLSv1.3")
                }

                val buf = ByteArray(2048)
                val dp = DatagramPacket(buf, buf.size)
                val cookieBytes = ByteArray(16) { (it + 0x21).toByte() }
                var connId = 0
                var peerAddr: InetAddress? = null
                var peerPort = 0

                // Wait for SYN -> COOKIE -> SYN+COOKIE -> SYN_ACK
                while (!stopFlag.get()) {
                    try {
                        dp.setData(buf, 0, buf.size)
                        sock.receive(dp)
                    } catch (_: SocketTimeoutException) {
                        continue
                    } catch (_: Exception) {
                        return@Thread
                    }
                    val pkt = UdpControlChannel.parsePacket(buf, dp.length) ?: continue
                    if (pkt.pktType == UdpControlChannel.PKT_SYN) {
                        if ((pkt.flags and UdpControlChannel.FLAG_HAS_COOKIE) == 0) {
                            if (dp.length < UdpControlChannel.VC_SYN_MIN_LEN) continue
                            val nonce = pkt.payload.copyOfRange(0, UdpControlChannel.VC_NONCE_LEN)
                            val cpl = nonce + cookieBytes
                            val rep = UdpControlChannel.packPacket(UdpControlChannel.PKT_COOKIE, pkt.connId, payload = cpl)
                            sock.send(DatagramPacket(rep, rep.size, dp.address, dp.port))
                        } else {
                            val gotCookie = pkt.payload.copyOfRange(8, 24)
                            if (!gotCookie.contentEquals(cookieBytes)) continue
                            connId = pkt.connId
                            peerAddr = dp.address
                            peerPort = dp.port
                            val ack = UdpControlChannel.packPacket(UdpControlChannel.PKT_SYN_ACK, connId)
                            sock.send(DatagramPacket(ack, ack.size, peerAddr, peerPort))
                            break
                        }
                    }
                }
                if (stopFlag.get() || peerAddr == null) return@Thread

                // Simple reliable server loop driving `engine` with optional simulated loss
                var recvAck = 0
                val ooo = HashMap<Int, ByteArray>()
                var txSeq = 1
                val unacked = LinkedHashMap<Int, Pair<ByteArray, Long>>()
                val netIn = ByteBuffer.allocate(64 * 1024)
                val appIn = ByteBuffer.allocate(64 * 1024)
                val netOut = ByteBuffer.allocate(64 * 1024)
                val appAccum = java.io.ByteArrayOutputStream()
                var handshakeDone = false
                engine.beginHandshake()

                fun emitRaw(raw: ByteArray) {
                    if (dropProbability > 0.0 && rng.nextDouble() < dropProbability) return
                    sock.send(DatagramPacket(raw, raw.size, peerAddr, peerPort))
                }

                fun queueTxBytes(bytes: ByteArray) {
                    var pos = 0
                    while (pos < bytes.size) {
                        val take = minOf(UdpControlChannel.MAX_VC_PAYLOAD, bytes.size - pos)
                        val chunk = bytes.copyOfRange(pos, pos + take)
                        pos += take
                        val seq = txSeq++
                        unacked[seq] = chunk to System.currentTimeMillis()
                        emitRaw(UdpControlChannel.packPacket(UdpControlChannel.PKT_DATA, connId, seq = seq, ack = recvAck, payload = chunk))
                    }
                }

                fun driveEngine() {
                    while (!stopFlag.get()) {
                        when (engine.handshakeStatus) {
                            SSLEngineResult.HandshakeStatus.NEED_TASK -> {
                                while (true) {
                                    val t = engine.delegatedTask ?: break
                                    t.run()
                                }
                            }
                            SSLEngineResult.HandshakeStatus.NEED_WRAP -> {
                                netOut.clear()
                                val res = engine.wrap(ByteBuffer.allocate(0), netOut)
                                netOut.flip()
                                if (netOut.hasRemaining()) {
                                    val out = ByteArray(netOut.remaining())
                                    netOut.get(out)
                                    queueTxBytes(out)
                                }
                                if (res.status != SSLEngineResult.Status.OK) break
                            }
                            SSLEngineResult.HandshakeStatus.NEED_UNWRAP -> {
                                if (netIn.position() == 0) break
                                netIn.flip()
                                appIn.clear()
                                val res = engine.unwrap(netIn, appIn)
                                netIn.compact()
                                appIn.flip()
                                if (appIn.hasRemaining()) {
                                    val p = ByteArray(appIn.remaining())
                                    appIn.get(p)
                                    appAccum.write(p)
                                }
                                if (res.status == SSLEngineResult.Status.BUFFER_UNDERFLOW) break
                                if (res.status == SSLEngineResult.Status.CLOSED) return
                            }
                            else -> {
                                if (!handshakeDone) {
                                    handshakeDone = true
                                    val cSpki = observedClientSpki.get()
                                    if (cSpki != null) {
                                        serverAuthEkm.set(ConscryptBootstrap.exportAuthEkm(engine, serverId.spkiSha256, cSpki))
                                        serverSas.set(ConscryptBootstrap.exportSasCode(engine, serverId.spkiSha256, cSpki))
                                        serverMediaEkm.set(ConscryptBootstrap.exportMediaKeyMaterial(engine, mediaSessionId, 0, mediaSalt16))
                                    }
                                }
                                // Unwrap application data if buffered
                                if (netIn.position() > 0) {
                                    netIn.flip()
                                    appIn.clear()
                                    val res = engine.unwrap(netIn, appIn)
                                    netIn.compact()
                                    appIn.flip()
                                    if (appIn.hasRemaining()) {
                                        val p = ByteArray(appIn.remaining())
                                        appIn.get(p)
                                        appAccum.write(p)
                                        if (appAccum.size() >= expectedPayloadLen) {
                                            receivedAppPayload.set(appAccum.toByteArray())
                                            // Echo back "OK"
                                            netOut.clear()
                                            engine.wrap(ByteBuffer.wrap("OK".toByteArray()), netOut)
                                            netOut.flip()
                                            val resp = ByteArray(netOut.remaining())
                                            netOut.get(resp)
                                            queueTxBytes(resp)
                                        }
                                    }
                                    if (res.status == SSLEngineResult.Status.BUFFER_UNDERFLOW) break
                                    if (res.status == SSLEngineResult.Status.CLOSED) return
                                } else {
                                    break
                                }
                            }
                        }
                    }
                }

                while (!stopFlag.get()) {
                    val now = System.currentTimeMillis()
                    for ((seq, pair) in unacked.entries.toList()) {
                        if (now - pair.second >= 100L) {
                            unacked[seq] = pair.first to now
                            sock.send(DatagramPacket(
                                UdpControlChannel.packPacket(UdpControlChannel.PKT_DATA, connId, seq = seq, ack = recvAck, payload = pair.first),
                                UdpControlChannel.VC_HEADER_SIZE + pair.first.size,
                                peerAddr,
                                peerPort,
                            ))
                        }
                    }
                    try {
                        dp.setData(buf, 0, buf.size)
                        sock.receive(dp)
                    } catch (_: SocketTimeoutException) {
                        continue
                    } catch (_: Exception) {
                        break
                    }
                    val pkt = UdpControlChannel.parsePacket(buf, dp.length) ?: continue
                    if (pkt.connId != connId) continue
                    if (pkt.pktType == UdpControlChannel.PKT_SYN) {
                        val ack = UdpControlChannel.packPacket(UdpControlChannel.PKT_SYN_ACK, connId)
                        sock.send(DatagramPacket(ack, ack.size, peerAddr, peerPort))
                        continue
                    }
                    if (pkt.ack > 0) {
                        val it = unacked.keys.iterator()
                        while (it.hasNext()) {
                            if (it.next() <= pkt.ack) it.remove()
                        }
                    }
                    if (pkt.pktType == UdpControlChannel.PKT_DATA) {
                        if (dropProbability > 0.0 && rng.nextDouble() < dropProbability) {
                            continue
                        }
                        if (pkt.seq > recvAck) {
                            ooo[pkt.seq] = pkt.payload
                            while (ooo.containsKey(recvAck + 1)) {
                                recvAck += 1
                                val chunk = ooo.remove(recvAck)!!
                                netIn.put(chunk)
                            }
                        }
                        val ackPkt = UdpControlChannel.packPacket(UdpControlChannel.PKT_ACK, connId, ack = recvAck)
                        sock.send(DatagramPacket(ackPkt, ackPkt.size, peerAddr, peerPort))
                        try {
                            driveEngine()
                        } catch (_: Exception) {
                            break
                        }
                    } else if (pkt.pktType == UdpControlChannel.PKT_FIN) {
                        break
                    }
                }
            }, "mock-vc-tls-srv").apply {
                isDaemon = true
                start()
            }
        }

        fun stop() {
            stopFlag.set(true)
            try {
                sock.close()
            } catch (_: Exception) {
            }
            thread?.join(1000L)
        }
    }

    @Test
    fun conscryptSslEngineOverVcUdpMatchesEkmByteForByteUnder20PctLoss() {
        val srvId = ClientCertGenerator.generateSelfSigned("VCamServer", isClient = false)
        val cliId = ClientCertGenerator.generateSelfSigned("VCamPhone", isClient = true)
        val mediaSid = 0x1122334455667788L
        val mediaSalt = ByteArray(16) { (it * 7 + 3).toByte() }
        val payload12k = ByteArray(12 * 1024) { ((it * 31 + 11) and 0xFF).toByte() }

        val srv = MockVcTlsServer(srvId, dropProbability = 0.20)
        srv.start(expectedPayloadLen = payload12k.size, mediaSessionId = mediaSid, mediaSalt16 = mediaSalt)
        try {
            val observedSrvSpki = AtomicReference<ByteArray?>(null)
            val sslCtx = ConscryptBootstrap.createMtlsClientContext(
                clientPrivateKey = cliId.privateKey,
                clientCert = cliId.certificate,
                pinnedServerFingerprint = ConscryptBootstrap.shortFingerprintB64Url(srvId.spkiSha256),
                onServerSpkiObserved = { observedSrvSpki.set(it) },
            )
            val vc = UdpControlChannel.connect(InetAddress.getByName("127.0.0.1"), srv.port, timeoutMs = 8000L)
            val tls = ConscryptTlsEngineChannel(vc, "127.0.0.1", srv.port, sslCtx)
            try {
                tls.handshake(timeoutMs = 10_000L)
                assertEquals("TLSv1.3", tls.engine.session.protocol)
                assertArrayEquals(srvId.spkiSha256, observedSrvSpki.get())

                val cliAuthEkm = ConscryptBootstrap.exportAuthEkm(tls.engine, srvId.spkiSha256, cliId.spkiSha256)
                val cliSas = ConscryptBootstrap.exportSasCode(tls.engine, srvId.spkiSha256, cliId.spkiSha256)
                val cliMediaEkm = ConscryptBootstrap.exportMediaKeyMaterial(tls.engine, mediaSid, 0, mediaSalt)

                tls.writeAll(payload12k, timeoutMs = 10_000L)
                val reply = ByteArray(16)
                val n = tls.read(reply, 0, reply.size, timeoutMs = 8000L)
                assertEquals(2, n)
                assertEquals("OK", String(reply, 0, n, Charsets.US_ASCII))

                assertArrayEquals(payload12k, srv.receivedAppPayload.get())
                assertArrayEquals(srv.serverAuthEkm.get(), cliAuthEkm)
                assertEquals(srv.serverSas.get(), cliSas)
                assertArrayEquals(srv.serverMediaEkm.get(), cliMediaEkm)
            } finally {
                tls.close()
            }
        } finally {
            srv.stop()
        }
    }

    @Test
    fun conscryptSslEngineOverVcUdpRejectsMitmFingerprintMismatch() {
        val realSrvId = ClientCertGenerator.generateSelfSigned("RealServer", isClient = false)
        val mitmSrvId = ClientCertGenerator.generateSelfSigned("MitmServer", isClient = false)
        val cliId = ClientCertGenerator.generateSelfSigned("VCamPhone", isClient = true)

        val srv = MockVcTlsServer(mitmSrvId, dropProbability = 0.0)
        srv.start(expectedPayloadLen = 4, mediaSessionId = 1L, mediaSalt16 = ByteArray(16))
        try {
            val sslCtx = ConscryptBootstrap.createMtlsClientContext(
                clientPrivateKey = cliId.privateKey,
                clientCert = cliId.certificate,
                pinnedServerFingerprint = ConscryptBootstrap.shortFingerprintB64Url(realSrvId.spkiSha256),
            )
            val vc = UdpControlChannel.connect(InetAddress.getByName("127.0.0.1"), srv.port, timeoutMs = 5000L)
            val tls = ConscryptTlsEngineChannel(vc, "127.0.0.1", srv.port, sslCtx)
            try {
                try {
                    tls.handshake(timeoutMs = 5000L)
                    fail("Expected SSLHandshakeException on MITM server fingerprint mismatch")
                } catch (e: SSLHandshakeException) {
                    assertTrue(
                        e.message.orEmpty().contains("fingerprint", ignoreCase = true) ||
                            e.cause?.message.orEmpty().contains("fingerprint", ignoreCase = true),
                    )
                }
            } finally {
                tls.close()
            }
        } finally {
            srv.stop()
        }
    }

    private fun pickFreeTcpUdpPort(): Int {
        for (attempt in 0 until 64) {
            val cand = if (attempt < 16) 0 else (26000 + Random().nextInt(18000))
            var tcp: ServerSocket? = null
            var udp: DatagramSocket? = null
            try {
                udp = DatagramSocket(cand, InetAddress.getByName("127.0.0.1"))
                val port = udp.localPort
                tcp = ServerSocket(port, 4, InetAddress.getByName("127.0.0.1"))
                return port
            } catch (_: Exception) {
                continue
            } finally {
                try {
                    tcp?.close()
                } catch (_: Exception) {
                }
                try {
                    udp?.close()
                } catch (_: Exception) {
                }
            }
        }
        throw IllegalStateException("Could not find free TCP+UDP port")
    }

    /**
     * Minimal VCAM v2 Auth-capable `VC` UDP TLS 1.3 mTLS server stub on an explicit port for M4 tests.
     */
    private class MockVcamV2VcServer(
        private val port: Int,
        private val serverId: ClientCertGenerator.Identity,
    ) {
        val sock = DatagramSocket(port, InetAddress.getByName("127.0.0.1"))
        val stopFlag = AtomicBoolean(false)
        val receivedAuthHelloJson = AtomicReference<String?>(null)
        private var thread: Thread? = null

        fun start() {
            sock.soTimeout = 50
            thread = Thread({
                val provider = ConscryptBootstrap.ensureInstalled()!!
                val ks = KeyStore.getInstance(KeyStore.getDefaultType()).apply {
                    load(null, null)
                    setKeyEntry("srv", serverId.privateKey, CharArray(0), arrayOf(serverId.certificate))
                }
                val kmf = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm()).apply {
                    init(ks, CharArray(0))
                }
                val tm = object : X509TrustManager {
                    override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?) {}
                    override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?) {}
                    override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
                }
                val ctx = SSLContext.getInstance("TLSv1.3", provider).apply {
                    init(kmf.keyManagers, arrayOf<TrustManager>(tm), SecureRandom())
                }
                val engine = ctx.createSSLEngine().apply {
                    useClientMode = false
                    needClientAuth = true
                    enabledProtocols = arrayOf("TLSv1.3")
                }

                val buf = ByteArray(2048)
                val dp = DatagramPacket(buf, buf.size)
                val cookieBytes = ByteArray(16) { (it + 0x41).toByte() }
                var connId = 0
                var peerAddr: InetAddress? = null
                var peerPort = 0

                while (!stopFlag.get()) {
                    try {
                        dp.setData(buf, 0, buf.size)
                        sock.receive(dp)
                    } catch (_: SocketTimeoutException) {
                        continue
                    } catch (_: Exception) {
                        return@Thread
                    }
                    val pkt = UdpControlChannel.parsePacket(buf, dp.length) ?: continue
                    if (pkt.pktType == UdpControlChannel.PKT_SYN) {
                        if ((pkt.flags and UdpControlChannel.FLAG_HAS_COOKIE) == 0) {
                            if (dp.length < UdpControlChannel.VC_SYN_MIN_LEN) continue
                            val nonce = pkt.payload.copyOfRange(0, UdpControlChannel.VC_NONCE_LEN)
                            val rep = UdpControlChannel.packPacket(UdpControlChannel.PKT_COOKIE, pkt.connId, payload = nonce + cookieBytes)
                            sock.send(DatagramPacket(rep, rep.size, dp.address, dp.port))
                        } else {
                            if (!pkt.payload.copyOfRange(8, 24).contentEquals(cookieBytes)) continue
                            connId = pkt.connId
                            peerAddr = dp.address
                            peerPort = dp.port
                            val ack = UdpControlChannel.packPacket(UdpControlChannel.PKT_SYN_ACK, connId)
                            sock.send(DatagramPacket(ack, ack.size, peerAddr, peerPort))
                            break
                        }
                    }
                }
                if (stopFlag.get() || peerAddr == null) return@Thread

                var recvAck = 0
                val ooo = HashMap<Int, ByteArray>()
                var txSeq = 1
                val netIn = ByteBuffer.allocate(64 * 1024)
                val appIn = ByteBuffer.allocate(64 * 1024)
                val netOut = ByteBuffer.allocate(64 * 1024)
                val frameReader = VcamProtocol.StreamFrameReader()
                engine.beginHandshake()

                fun sendVcData(bytes: ByteArray) {
                    var pos = 0
                    while (pos < bytes.size) {
                        val take = minOf(UdpControlChannel.MAX_VC_PAYLOAD, bytes.size - pos)
                        val chunk = bytes.copyOfRange(pos, pos + take)
                        pos += take
                        val raw = UdpControlChannel.packPacket(UdpControlChannel.PKT_DATA, connId, seq = txSeq++, ack = recvAck, payload = chunk)
                        sock.send(DatagramPacket(raw, raw.size, peerAddr, peerPort))
                    }
                }

                fun sendPlainFrame(frameBytes: ByteArray) {
                    val src = ByteBuffer.wrap(frameBytes)
                    while (src.hasRemaining()) {
                        netOut.clear()
                        val r = engine.wrap(src, netOut)
                        netOut.flip()
                        if (netOut.hasRemaining()) {
                            val out = ByteArray(netOut.remaining())
                            netOut.get(out)
                            sendVcData(out)
                        }
                        if (r.status != SSLEngineResult.Status.OK) break
                    }
                }

                fun drive() {
                    while (!stopFlag.get()) {
                        when (engine.handshakeStatus) {
                            SSLEngineResult.HandshakeStatus.NEED_TASK -> {
                                while (true) {
                                    val t = engine.delegatedTask ?: break
                                    t.run()
                                }
                            }
                            SSLEngineResult.HandshakeStatus.NEED_WRAP -> {
                                netOut.clear()
                                val r = engine.wrap(ByteBuffer.allocate(0), netOut)
                                netOut.flip()
                                if (netOut.hasRemaining()) {
                                    val out = ByteArray(netOut.remaining())
                                    netOut.get(out)
                                    sendVcData(out)
                                }
                                if (r.status != SSLEngineResult.Status.OK) break
                            }
                            SSLEngineResult.HandshakeStatus.NEED_UNWRAP -> {
                                if (netIn.position() == 0) break
                                netIn.flip()
                                appIn.clear()
                                val r = engine.unwrap(netIn, appIn)
                                netIn.compact()
                                appIn.flip()
                                if (appIn.hasRemaining()) {
                                    val p = ByteArray(appIn.remaining())
                                    appIn.get(p)
                                    for (f in frameReader.feed(p, p.size)) {
                                        if (f.msgType == VcamProtocol.MSG_AUTH_HELLO) {
                                            receivedAuthHelloJson.set(String(f.payload, Charsets.UTF_8))
                                            val okBody = "{\"status\":\"ok\",\"session_id\":\"12345\",\"media_cipher\":\"aes128gcm\",\"server_salt\":\"AAAAAAAAAAAAAAAAAAAAAA\",\"udp_port\":$port,\"max_frag_payload\":1080,\"trusted_persisted\":false}"
                                            sendPlainFrame(VcamProtocol.packFrame(VcamProtocol.MSG_AUTH_RESULT, okBody.toByteArray(Charsets.UTF_8)))
                                        } else if (f.msgType == VcamProtocol.MSG_HEARTBEAT) {
                                            sendPlainFrame(VcamProtocol.packFrame(VcamProtocol.MSG_HEARTBEAT, f.payload))
                                        }
                                    }
                                }
                                if (r.status == SSLEngineResult.Status.BUFFER_UNDERFLOW || r.status == SSLEngineResult.Status.CLOSED) break
                            }
                            else -> {
                                if (netIn.position() == 0) break
                                netIn.flip()
                                appIn.clear()
                                val r = engine.unwrap(netIn, appIn)
                                netIn.compact()
                                appIn.flip()
                                if (appIn.hasRemaining()) {
                                    val p = ByteArray(appIn.remaining())
                                    appIn.get(p)
                                    for (f in frameReader.feed(p, p.size)) {
                                        if (f.msgType == VcamProtocol.MSG_AUTH_HELLO) {
                                            receivedAuthHelloJson.set(String(f.payload, Charsets.UTF_8))
                                            val okBody = "{\"status\":\"ok\",\"session_id\":\"12345\",\"media_cipher\":\"aes128gcm\",\"server_salt\":\"AAAAAAAAAAAAAAAAAAAAAA\",\"udp_port\":$port,\"max_frag_payload\":1080,\"trusted_persisted\":false}"
                                            sendPlainFrame(VcamProtocol.packFrame(VcamProtocol.MSG_AUTH_RESULT, okBody.toByteArray(Charsets.UTF_8)))
                                        } else if (f.msgType == VcamProtocol.MSG_HEARTBEAT) {
                                            sendPlainFrame(VcamProtocol.packFrame(VcamProtocol.MSG_HEARTBEAT, f.payload))
                                        }
                                    }
                                }
                                if (r.status == SSLEngineResult.Status.BUFFER_UNDERFLOW || r.status == SSLEngineResult.Status.CLOSED) break
                            }
                        }
                    }
                }

                while (!stopFlag.get()) {
                    try {
                        dp.setData(buf, 0, buf.size)
                        sock.receive(dp)
                    } catch (_: SocketTimeoutException) {
                        continue
                    } catch (_: Exception) {
                        break
                    }
                    val pkt = UdpControlChannel.parsePacket(buf, dp.length) ?: continue
                    if (pkt.connId != connId) continue
                    if (pkt.pktType == UdpControlChannel.PKT_DATA) {
                        if (pkt.seq > recvAck) {
                            ooo[pkt.seq] = pkt.payload
                            while (ooo.containsKey(recvAck + 1)) {
                                recvAck += 1
                                netIn.put(ooo.remove(recvAck)!!)
                            }
                        }
                        val ackPkt = UdpControlChannel.packPacket(UdpControlChannel.PKT_ACK, connId, ack = recvAck)
                        sock.send(DatagramPacket(ackPkt, ackPkt.size, peerAddr, peerPort))
                        try {
                            drive()
                        } catch (_: Exception) {
                            break
                        }
                    } else if (pkt.pktType == UdpControlChannel.PKT_FIN) {
                        break
                    }
                }
            }, "mock-vcam-vc-v2").apply {
                isDaemon = true
                start()
            }
        }

        fun stop() {
            stopFlag.set(true)
            try {
                sock.close()
            } catch (_: Exception) {
            }
            thread?.join(1000L)
        }
    }

    @Test
    fun streamClientAutoFallsBackToVcUdpWhenTcpProxyBlackholesHandshake() {
        val port = pickFreeTcpUdpPort()
        val srvId = ClientCertGenerator.generateSelfSigned("VCamDesktop", isClient = false)
        val cliId = ClientCertGenerator.generateSelfSigned("VCamPhone", isClient = true)

        // 1. Blackhole TCP stub on `port`: accepts TCP SYN immediately (like EasyTier KCP/QUIC proxy) and sends 0 bytes!
        val blackholeTcp = ServerSocket(port, 4, InetAddress.getByName("127.0.0.1"))
        val acceptedSocks = mutableListOf<java.net.Socket>()
        val stopTcp = AtomicBoolean(false)
        val tcpThread = Thread({
            blackholeTcp.soTimeout = 100
            while (!stopTcp.get()) {
                try {
                    acceptedSocks.add(blackholeTcp.accept())
                } catch (_: SocketTimeoutException) {
                    continue
                } catch (_: Exception) {
                    break
                }
            }
        }, "blackhole-tcp").apply {
            isDaemon = true
            start()
        }

        // 2. Live VC UDP TLS 1.3 mTLS server on the EXACT SAME port!
        val vcSrv = MockVcamV2VcServer(port, srvId)
        vcSrv.start()

        val connectedLatch = CountDownLatch(1)
        val discReason = AtomicReference<String?>(null)
        val client = StreamClient(
            onConnected = { connectedLatch.countDown() },
            onDisconnected = { discReason.set(it) },
            onControlCommand = { _, _ -> },
        ).apply {
            allowLoopbackVcFallbackForTest = true
            tcpFallbackTriggerMs = 450L
            udpProbeTimeoutMs = 1500L
            handshakeTimeoutMs = 5000L
        }

        try {
            client.connect(
                host = "127.0.0.1",
                port = port,
                helloPayload = VcamProtocol.buildHelloPayload("Phone-Test", 1280, 720, 30),
                securityConfig = StreamClient.SecurityConfig(
                    encrypted = true,
                    clientIdentity = cliId,
                    deviceName = "Phone-Test",
                    pinnedServerFingerprint = ConscryptBootstrap.shortFingerprintB64Url(srvId.spkiSha256),
                ),
            )
            assertTrue("Expected StreamClient to auto-fallback to VC UDP-TLS (disc=${discReason.get()})", connectedLatch.await(6, TimeUnit.SECONDS))
            assertTrue(client.securitySession.encrypted)
            assertEquals("udp_vc", client.securitySession.controlTransport)
            val helloJson = vcSrv.receivedAuthHelloJson.get().orEmpty()
            assertTrue("Expected client_target_loopback in AUTH_HELLO: $helloJson", helloJson.contains("\"client_target_loopback\":true"))
        } finally {
            client.disconnect()
            vcSrv.stop()
            stopTcp.set(true)
            try {
                blackholeTcp.close()
            } catch (_: Exception) {
            }
            acceptedSocks.forEach {
                try {
                    it.close()
                } catch (_: Exception) {
                }
            }
            tcpThread.join(1000L)
        }
    }

    @Test
    fun streamClientEncryptedReportsBlackholeErrorAndPlaintextWatchdogDisconnects() {
        // TCP-only blackhole server (NO UDP listener): reproduces total blackhole
        val blackholeTcp = ServerSocket(0, 4, InetAddress.getByName("127.0.0.1"))
        val port = blackholeTcp.localPort
        val acceptedSocks = mutableListOf<java.net.Socket>()
        val stopTcp = AtomicBoolean(false)
        val tcpThread = Thread({
            blackholeTcp.soTimeout = 100
            while (!stopTcp.get()) {
                try {
                    acceptedSocks.add(blackholeTcp.accept())
                } catch (_: SocketTimeoutException) {
                    continue
                } catch (_: Exception) {
                    break
                }
            }
        }, "total-blackhole-tcp").apply {
            isDaemon = true
            start()
        }

        try {
            // 1. Encrypted mode MUST report the precise TCP-connected / TLS-blackhole diagnostic
            val encDiscLatch = CountDownLatch(1)
            val encReason = AtomicReference<String?>(null)
            val encClient = StreamClient(
                onConnected = {},
                onDisconnected = {
                    encReason.set(it)
                    encDiscLatch.countDown()
                },
                onControlCommand = { _, _ -> },
            ).apply {
                allowLoopbackVcFallbackForTest = true
                tcpFallbackTriggerMs = 300L
                udpProbeTimeoutMs = 350L
                handshakeTimeoutMs = 1200L
            }
            try {
                encClient.connect(
                    host = "127.0.0.1",
                    port = port,
                    helloPayload = VcamProtocol.buildHelloPayload("Phone-Enc", 1280, 720, 30),
                    securityConfig = StreamClient.SecurityConfig(
                        encrypted = true,
                        clientIdentity = ClientCertGenerator.generateSelfSigned("Phone-Enc", isClient = true),
                    ),
                )
                assertTrue("Encrypted client should fail with blackhole timeout", encDiscLatch.await(6, TimeUnit.SECONDS))
                val msg = encReason.get().orEmpty()
                assertTrue("Expected TLS blackhole hint, got: $msg", msg.contains("TLS 握手无响应") && msg.contains("KCP/QUIC"))
            } finally {
                encClient.disconnect()
            }

            // 2. Plaintext mode MUST trip initial server-echo watchdog instead of staying falsely green forever
            val plainDiscLatch = CountDownLatch(1)
            val plainReason = AtomicReference<String?>(null)
            val plainClient = StreamClient(
                onConnected = {},
                onDisconnected = {
                    plainReason.set(it)
                    plainDiscLatch.countDown()
                },
                onControlCommand = { _, _ -> },
            ).apply {
                allowLoopbackVcFallbackForTest = true
                tcpFallbackTriggerMs = 250L
                udpProbeTimeoutMs = 250L
                initialServerEchoTimeoutMs = 900L
            }
            try {
                plainClient.connect(
                    host = "127.0.0.1",
                    port = port,
                    helloPayload = VcamProtocol.buildHelloPayload("Phone-Plain", 1280, 720, 30),
                    securityConfig = StreamClient.SecurityConfig(encrypted = false),
                )
                assertTrue("Plaintext watchdog should disconnect dead blackhole TCP", plainDiscLatch.await(5, TimeUnit.SECONDS))
                val pMsg = plainReason.get().orEmpty()
                assertTrue("Expected dead-tunnel watchdog message, got: $pMsg", pMsg.contains("桌面端无响应"))
            } finally {
                plainClient.disconnect()
            }
        } finally {
            stopTcp.set(true)
            try {
                blackholeTcp.close()
            } catch (_: Exception) {
            }
            acceptedSocks.forEach {
                try {
                    it.close()
                } catch (_: Exception) {
                }
            }
            tcpThread.join(1000L)
        }
    }

    @Test
    fun streamClientPreservesSlowTcpOnlyTunnelWhenUdpIsUnreachable() {
        val srvId = ClientCertGenerator.generateSelfSigned("SlowFrpServer", isClient = false)
        val cliId = ClientCertGenerator.generateSelfSigned("VCamPhone", isClient = true)
        val provider = ConscryptBootstrap.ensureInstalled()!!
        val ks = KeyStore.getInstance(KeyStore.getDefaultType()).apply {
            load(null, null)
            setKeyEntry("srv", srvId.privateKey, CharArray(0), arrayOf(srvId.certificate))
        }
        val kmf = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm()).apply {
            init(ks, CharArray(0))
        }
        val tm = object : X509TrustManager {
            override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?) {}
            override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?) {}
            override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
        }
        val ctx = SSLContext.getInstance("TLSv1.3", provider).apply {
            init(kmf.keyManagers, arrayOf<TrustManager>(tm), SecureRandom())
        }
        val sslSrv = (ctx.serverSocketFactory.createServerSocket(0, 4, InetAddress.getByName("127.0.0.1")) as SSLServerSocket).apply {
            needClientAuth = true
            enabledProtocols = arrayOf("TLSv1.3")
        }
        val port = sslSrv.localPort
        val stopSrv = AtomicBoolean(false)
        val srvThread = Thread({
            try {
                val peer = sslSrv.accept() as SSLSocket
                // Simulate 1.1s slow FRP cold-punch BEFORE completing TLS handshake (longer than tcpFallbackTriggerMs!)
                Thread.sleep(1100L)
                peer.startHandshake()
                val inp = peer.inputStream
                val out = peer.outputStream
                val reader = VcamProtocol.StreamFrameReader()
                val buf = ByteArray(4096)
                while (!stopSrv.get()) {
                    val n = inp.read(buf)
                    if (n <= 0) break
                    for (f in reader.feed(buf, n)) {
                        if (f.msgType == VcamProtocol.MSG_AUTH_HELLO) {
                            val okBody = "{\"status\":\"ok\",\"session_id\":\"99\",\"media_cipher\":\"aes128gcm\",\"server_salt\":\"AAAAAAAAAAAAAAAAAAAAAA\",\"udp_port\":0}"
                            out.write(VcamProtocol.packFrame(VcamProtocol.MSG_AUTH_RESULT, okBody.toByteArray(Charsets.UTF_8)))
                            out.flush()
                        } else if (f.msgType == VcamProtocol.MSG_HEARTBEAT) {
                            out.write(VcamProtocol.packFrame(VcamProtocol.MSG_HEARTBEAT, f.payload))
                            out.flush()
                        }
                    }
                }
                peer.close()
            } catch (_: Exception) {
            }
        }, "slow-frp-tcp").apply {
            isDaemon = true
            start()
        }

        val connectedLatch = CountDownLatch(1)
        val discReason = AtomicReference<String?>(null)
        val client = StreamClient(
            onConnected = { connectedLatch.countDown() },
            onDisconnected = { discReason.set(it) },
            onControlCommand = { _, _ -> },
        ).apply {
            allowLoopbackVcFallbackForTest = true
            tcpFallbackTriggerMs = 350L
            udpProbeTimeoutMs = 350L
            handshakeTimeoutMs = 5000L
        }

        try {
            client.connect(
                host = "127.0.0.1",
                port = port,
                helloPayload = VcamProtocol.buildHelloPayload("Phone-FRP", 1280, 720, 30),
                securityConfig = StreamClient.SecurityConfig(
                    encrypted = true,
                    clientIdentity = cliId,
                    pinnedServerFingerprint = ConscryptBootstrap.shortFingerprintB64Url(srvId.spkiSha256),
                ),
            )
            assertTrue("Slow TCP-only FRP tunnel must still succeed cleanly (disc=${discReason.get()})", connectedLatch.await(6, TimeUnit.SECONDS))
            assertEquals("tcp", client.securitySession.controlTransport)
        } finally {
            client.disconnect()
            stopSrv.set(true)
            try {
                sslSrv.close()
            } catch (_: Exception) {
            }
            srvThread.join(1000L)
        }
    }
}

