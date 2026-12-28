package com.vcam.android.net

import android.net.ConnectivityManager
import android.net.Network
import android.util.Log
import com.vcam.android.protocol.UdpPacketizer
import com.vcam.android.protocol.VcamProtocol
import com.vcam.android.security.ClientCertGenerator
import com.vcam.android.security.ConscryptBootstrap
import com.vcam.android.security.HardwareCryptoProbe
import com.vcam.android.security.Spake2P256
import com.vcam.android.security.TrustedHostStore
import com.vcam.android.security.Vu2MediaCipher
import org.json.JSONObject
import java.io.BufferedOutputStream
import java.io.EOFException
import java.io.IOException
import java.math.BigInteger
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.net.Socket
import java.net.SocketTimeoutException
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.nio.charset.StandardCharsets
import java.security.SecureRandom
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.ConcurrentLinkedQueue
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Semaphore
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference
import java.util.concurrent.locks.LockSupport
import javax.net.ssl.SSLException
import javax.net.ssl.SSLHandshakeException
import javax.net.ssl.SSLSocket

/**
 * Hybrid TCP-control + UDP-media wireless streaming client with automatic `VC` UDP-TLS fallback:
 * - Supports VCAM v2 TLS 1.3 true mTLS via Google Conscrypt (BoringSSL) with 3 zero-friction
 *   auth flows (QR direct pin, 6-digit SPAKE2-P256 connect code, Desktop click-to-approve + SAS)
 *   plus trusted paired host fast reconnect and VU2 hardware-adaptive AEAD UDP encryption.
 * - Happy Eyeballs automatic fallback: tries standard TCP first; if a transparent KCP/QUIC TCP
 *   proxy or TUN filter blackholes TCP while UDP passes cleanly, seamlessly switches to the
 *   multiplexed `VC` UDP-TLS control channel + shared-socket `VU2` media on the same port.
 * - Multi-network / split-tunnel VPN fallback via `ConnectivityManager` longest-prefix matching.
 * - Stage-aware connect diagnostics and Android-side heartbeat watchdog preventing false-connected hangs.
 */
class StreamClient(
    private val onConnected: () -> Unit,
    private val onDisconnected: (String) -> Unit,
    private val onControlCommand: (String, JSONObject) -> Unit,
    private val onLinkMetrics: (rttMs: Int, lossPct: Double) -> Unit = { _, _ -> },
    private val onTransportChanged: (activeTransport: String) -> Unit = {},
    private val onPendingApproval: (sasCode: String) -> Unit = {},
    private val onSecurityStateChanged: (SecuritySessionInfo) -> Unit = {},
    private val onEncryptionSyncRequested: (targetEncrypted: Boolean, requiresConfirmation: Boolean, scope: String) -> Unit = { _, _, _ -> },
    private val connectivityManager: ConnectivityManager? = null,
) {
    data class SecurityConfig(
        val encrypted: Boolean = true,
        val clientIdentity: ClientCertGenerator.Identity? = null,
        val deviceName: String = "Android",
        val pinnedServerFingerprint: String? = null,
        val qrToken: String? = null,
        val pairingCode: String? = null,
        val trustedHostStore: TrustedHostStore? = null,
    )

    data class SecuritySessionInfo(
        val encrypted: Boolean,
        val tlsVersion: String = "",
        val tlsCipher: String = "",
        val mediaCipher: String = "plain",
        val hwAes: Boolean = false,
        val serverShortFp: String = "",
        val serverHexFp: String = "",
        val sasCode: String = "",
        val controlTransport: String = "tcp", // "tcp" | "udp_vc"
    )

    internal enum class ConnectStage {
        DNS_RESOLVE,
        TCP_CONNECT,
        TLS_HANDSHAKE,
        AUTH_EXCHANGE,
        UDP_VC_FALLBACK,
        STREAMING,
    }

    private class AuthFailureException(message: String) : Exception(message)

    private class SyncEncryptionRedirect(
        val targetEncrypted: Boolean,
        val requiresConfirmation: Boolean,
        val scope: String,
    ) : Exception("sync_encryption")

    private data class VideoPacket(
        val naluBytes: ByteArray,
        val flags: Int,
        val isKeyframe: Boolean,
    )

    /** Uniform byte-stream transport abstracting TCP (plain/SSLSocket) and VC UDP (plain/SSLEngine). */
    private interface ControlLink {
        val isClosed: Boolean
        val isUdpVc: Boolean
        val vcChannel: UdpControlChannel?
        fun writeAll(data: ByteArray)
        fun flush()
        fun read(buf: ByteArray, timeoutMs: Int): Int
        fun close()
    }

    private class TcpControlLink(private val sock: Socket) : ControlLink {
        private val out = BufferedOutputStream(sock.getOutputStream(), 65536)
        private val input = sock.getInputStream()
        private val writeLock = Any()

        override val isClosed: Boolean get() = sock.isClosed
        override val isUdpVc: Boolean get() = false
        override val vcChannel: UdpControlChannel? get() = null

        override fun writeAll(data: ByteArray) {
            synchronized(writeLock) {
                out.write(data)
            }
        }

        override fun flush() {
            synchronized(writeLock) {
                out.flush()
            }
        }

        override fun read(buf: ByteArray, timeoutMs: Int): Int {
            sock.soTimeout = timeoutMs.coerceAtLeast(50)
            return input.read(buf)
        }

        override fun close() {
            try {
                sock.close()
            } catch (_: Exception) {
            }
        }
    }

    private class UdpVcControlLink(
        private val vc: UdpControlChannel,
        private val tls: ConscryptTlsEngineChannel?,
    ) : ControlLink {
        private val pendingOut = java.io.ByteArrayOutputStream(4096)
        private val writeLock = Any()

        override val isClosed: Boolean get() = vc.isClosed
        override val isUdpVc: Boolean get() = true
        override val vcChannel: UdpControlChannel get() = vc

        override fun writeAll(data: ByteArray) {
            synchronized(writeLock) {
                pendingOut.write(data)
            }
        }

        override fun flush() {
            val batch = synchronized(writeLock) {
                if (pendingOut.size() == 0) return
                val b = pendingOut.toByteArray()
                pendingOut.reset()
                b
            }
            if (tls != null) {
                tls.writeAll(batch, timeoutMs = 10_000L)
            } else {
                vc.writeAll(batch, timeoutMs = 10_000L)
            }
        }

        override fun read(buf: ByteArray, timeoutMs: Int): Int {
            return if (tls != null) {
                tls.read(buf, 0, buf.size, timeoutMs = timeoutMs.toLong())
            } else {
                vc.read(buf, 0, buf.size, timeoutMs = timeoutMs.toLong())
            }
        }

        override fun close() {
            if (tls != null) {
                tls.close()
            } else {
                vc.close()
            }
        }
    }

    // Configurable timing parameters (overridden to fast budgets in JVM unit tests)
    internal var tcpFallbackTriggerMs: Long = 2500L
    internal var udpProbeTimeoutMs: Long = 1500L
    internal var handshakeTimeoutMs: Long = 10_000L
    internal var initialServerEchoTimeoutMs: Long = 8000L
    internal var steadyHeartbeatTimeoutMs: Long = 15_000L
    internal var allowLoopbackVcFallbackForTest: Boolean = false

    private val running = AtomicBoolean(false)
    private val controlQueue = ConcurrentLinkedQueue<ByteArray>()
    private val videoQueue = ArrayBlockingQueue<VideoPacket>(VIDEO_QUEUE_CAPACITY)
    private val dataAvailable = Semaphore(0)

    // 3-second sliding window counters for sender congestion drop rate
    private val attemptedInWindow = AtomicInteger(0)
    private val droppedInWindow = AtomicInteger(0)
    private val recentBuckets = ArrayDeque<Pair<Int, Int>>(3)
    private val udpFrameSeq = AtomicInteger(0)

    @Volatile
    var latestRttMs: Int = -1
        private set

    @Volatile
    var latestLossPct: Double = 0.0
        private set

    @Volatile
    var latestRxLossPct: Double = -1.0
        private set

    @Volatile
    var transportMode: String = "auto" // "auto" | "udp" | "tcp"
        private set

    @Volatile
    var activeTransport: String = "tcp" // "udp" | "tcp"
        private set

    private var smoothedRtt: Double = -1.0
    @Volatile
    private var activeLink: ControlLink? = null
    private var remoteHost: String = ""
    private var connectedPeerAddress: InetAddress? = null
    private var boundNetwork: Network? = null
    private var dialedPort: Int = 0
    private var writerThread: Thread? = null
    private var readerThread: Thread? = null
    @Volatile
    private var readerDisconnectReason: String? = null

    // UDP media channel state (standalone DatagramSocket on TCP control, or shared UdpControlChannel on VC control)
    @Volatile
    private var udpSocket: DatagramSocket? = null
    @Volatile
    private var sharedVcMedia: UdpControlChannel? = null
    @Volatile
    private var udpTargetAddr: InetAddress? = null
    @Volatile
    private var udpTargetPort: Int = 0
    @Volatile
    private var udpSessionId: Int = 0
    @Volatile
    private var udpProbeToken: Int = 0x5643414D
    @Volatile
    private var vu2Cipher: Vu2MediaCipher? = null
    @Volatile
    private var vu2MaxFragPayload: Int = Vu2MediaCipher.MAX_FRAG_PAYLOAD
    @Volatile
    private var udpReachable: Boolean = false
    @Volatile
    private var udpDegraded: Boolean = false
    private var udpHighLossStreak: Int = 0
    private var udpProbeThread: Thread? = null

    @Volatile
    var securitySession: SecuritySessionInfo = SecuritySessionInfo(encrypted = false)
        private set

    @Volatile
    private var suppressDisconnectForSync: Boolean = false

    val isConnected: Boolean
        get() = running.get()

    val queueFillRatio: Double
        get() = videoQueue.size.toDouble() / VIDEO_QUEUE_CAPACITY.toDouble()

    fun setTransportMode(mode: String) {
        val safe = if (mode in listOf("auto", "udp", "tcp")) mode else "auto"
        transportMode = safe
        if (safe != "tcp") {
            udpDegraded = false
            udpHighLossStreak = 0
        }
        recomputeActiveTransport()
    }

    fun configureUdpTarget(udpPort: Int, sessionId: Int, probeToken: Int = 0) {
        if (!running.get() || udpPort !in 1..65535 || remoteHost.isEmpty()) return
        if (isLoopbackHost(remoteHost) && !allowLoopbackVcFallbackForTest && transportMode != "udp") {
            safeLogI("USB loopback target ($remoteHost): skipping UDP probe and staying on high-throughput TCP")
            closeUdp()
            recomputeActiveTransport()
            return
        }
        closeUdp()
        val effectiveToken = if (probeToken != 0) probeToken else 0x5643414D
        val vc = activeLink?.vcChannel
        if (vc != null && !vc.isClosed) {
            // Control is already running over UDP (`VC`): reuse exact same 4-tuple DatagramSocket!
            sharedVcMedia = vc
            udpTargetAddr = vc.remoteAddr
            udpTargetPort = vc.remotePort
            udpSessionId = sessionId and 0xFFFF
            udpProbeToken = effectiveToken
            vu2Cipher = null
            udpDegraded = false
            udpHighLossStreak = 0
            udpReachable = true
            startSharedVcUdpProbe(vc, udpSessionId, effectiveToken, null)
            recomputeActiveTransport()
            return
        }
        try {
            val addr = connectedPeerAddress ?: InetAddress.getByName(VcamProtocol.stripIpv6Brackets(remoteHost))
            val ds = NetworkSocketDialer.createDatagramSocket(boundNetwork)
            ds.soTimeout = 800
            try {
                ds.sendBufferSize = 2 * 1024 * 1024
            } catch (_: Exception) {
            }
            udpSocket = ds
            udpTargetAddr = addr
            udpTargetPort = udpPort
            udpSessionId = sessionId and 0xFFFF
            udpProbeToken = effectiveToken
            vu2Cipher = null
            udpReachable = false
            udpDegraded = false
            udpHighLossStreak = 0
            startUdpProbe(ds, addr, udpPort, udpSessionId, effectiveToken, null)
            recomputeActiveTransport()
        } catch (e: Exception) {
            safeLogW("UDP init failed, staying on TCP: ${e.message}")
            closeUdp()
            recomputeActiveTransport()
        }
    }

    private fun configureVu2UdpTarget(udpPort: Int, cipher: Vu2MediaCipher, maxFragPayload: Int) {
        if (!running.get() || udpPort !in 1..65535 || remoteHost.isEmpty()) return
        if (isLoopbackHost(remoteHost) && !allowLoopbackVcFallbackForTest && transportMode != "udp") {
            safeLogI("USB loopback target ($remoteHost): skipping VU2 UDP probe and staying on TLS-TCP")
            closeUdp()
            recomputeActiveTransport()
            return
        }
        closeUdp()
        val vc = activeLink?.vcChannel
        if (vc != null && !vc.isClosed) {
            // Reuse exact same UDP 4-tuple proven reachable by `VC` handshake (0 extra NAT holes!)
            sharedVcMedia = vc
            udpTargetAddr = vc.remoteAddr
            udpTargetPort = vc.remotePort
            udpSessionId = 0
            vu2Cipher = cipher
            vu2MaxFragPayload = maxFragPayload.coerceIn(512, Vu2MediaCipher.MAX_FRAG_PAYLOAD)
            udpDegraded = false
            udpHighLossStreak = 0
            udpReachable = true
            startSharedVcUdpProbe(vc, 0, 0, cipher)
            recomputeActiveTransport()
            return
        }
        try {
            val addr = connectedPeerAddress ?: InetAddress.getByName(VcamProtocol.stripIpv6Brackets(remoteHost))
            val ds = NetworkSocketDialer.createDatagramSocket(boundNetwork)
            ds.soTimeout = 800
            try {
                ds.sendBufferSize = 2 * 1024 * 1024
            } catch (_: Exception) {
            }
            udpSocket = ds
            udpTargetAddr = addr
            udpTargetPort = udpPort
            udpSessionId = 0
            vu2Cipher = cipher
            vu2MaxFragPayload = maxFragPayload.coerceIn(512, Vu2MediaCipher.MAX_FRAG_PAYLOAD)
            udpReachable = false
            udpDegraded = false
            udpHighLossStreak = 0
            startUdpProbe(ds, addr, udpPort, 0, 0, cipher)
            recomputeActiveTransport()
        } catch (e: Exception) {
            safeLogW("VU2 UDP init failed, staying on TLS-TCP: ${e.message}")
            closeUdp()
            recomputeActiveTransport()
        }
    }

    private fun startSharedVcUdpProbe(
        vc: UdpControlChannel,
        sessionId: Int,
        probeTok32: Int,
        vu2: Vu2MediaCipher?,
    ) {
        val probeToken64 = SecureRandom().nextLong()
        val acked = AtomicBoolean(false)
        vc.nonVcPacketHandler = { data, len ->
            try {
                if (vu2 != null) {
                    val dec = vu2.decryptDatagram(data, len, expectedDirection = Vu2MediaCipher.DIR_SERVER_TO_CLIENT)
                    if (dec.isProbe && dec.payload.size == 8) {
                        val echoed = ByteBuffer.wrap(dec.payload).order(ByteOrder.BIG_ENDIAN).long
                        if (echoed == probeToken64) {
                            acked.set(true)
                        }
                    }
                } else {
                    val parsed = UdpPacketizer.parseDatagram(data, len)
                    if (parsed != null && parsed.isProbe && parsed.sessionId == sessionId) {
                        acked.set(true)
                    }
                }
            } catch (_: Exception) {
            }
        }
        udpProbeThread = Thread({
            for (attempt in 0 until 3) {
                if (!running.get() || vc.isClosed || acked.get()) return@Thread
                try {
                    val bytes = if (vu2 != null) {
                        vu2.encryptProbe(attempt + 1, probeToken64, Vu2MediaCipher.DIR_CLIENT_TO_SERVER)
                    } else {
                        UdpPacketizer.packProbe(sessionId, probeTok32)
                    }
                    vc.sendRawDatagram(bytes, bytes.size)
                    Thread.sleep(250L)
                } catch (_: Exception) {
                    return@Thread
                }
            }
        }, "vcam-vc-media-probe").apply {
            isDaemon = true
            start()
        }
    }

    private fun startUdpProbe(
        ds: DatagramSocket,
        addr: InetAddress,
        port: Int,
        sessionId: Int,
        probeTok32: Int,
        vu2: Vu2MediaCipher?,
    ) {
        udpProbeThread = Thread({
            val probeToken = SecureRandom().nextLong()
            val recvBuf = ByteArray(256)
            for (attempt in 0 until 4) {
                if (!running.get() || ds.isClosed) return@Thread
                try {
                    val probeBytes = if (vu2 != null) {
                        vu2.encryptProbe(attempt + 1, probeToken, Vu2MediaCipher.DIR_CLIENT_TO_SERVER)
                    } else {
                        UdpPacketizer.packProbe(sessionId, probeTok32)
                    }
                    ds.send(DatagramPacket(probeBytes, probeBytes.size, addr, port))
                    val ackPkt = DatagramPacket(recvBuf, recvBuf.size)
                    ds.receive(ackPkt)
                    if (vu2 != null) {
                        val dec = vu2.decryptDatagram(
                            ackPkt.data,
                            ackPkt.length,
                            expectedDirection = Vu2MediaCipher.DIR_SERVER_TO_CLIENT,
                        )
                        if (dec.isProbe && dec.payload.size == 8) {
                            val echoed = ByteBuffer.wrap(dec.payload)
                                .order(ByteOrder.BIG_ENDIAN).long
                            if (echoed == probeToken) {
                                udpReachable = true
                                recomputeActiveTransport()
                                return@Thread
                            }
                        }
                    } else {
                        val parsed = UdpPacketizer.parseDatagram(ackPkt.data, ackPkt.length)
                        if (parsed != null && parsed.isProbe && parsed.sessionId == sessionId) {
                            udpReachable = true
                            recomputeActiveTransport()
                            return@Thread
                        }
                    }
                } catch (_: SocketTimeoutException) {
                    // Retry probe
                } catch (e: Exception) {
                    safeLogD("UDP probe attempt $attempt failed: ${e.message}")
                    return@Thread
                }
            }
            safeLogI("UDP probe timed out (firewall or adb reverse); auto mode stays on TCP")
            recomputeActiveTransport()
        }, "vcam-udp-probe").apply {
            isDaemon = true
            start()
        }
    }

    private fun recomputeActiveTransport() {
        val hasUdp = (udpSocket != null || (sharedVcMedia != null && !sharedVcMedia!!.isClosed)) &&
            udpTargetAddr != null && udpTargetPort > 0
        val next = when (transportMode) {
            "tcp" -> "tcp"
            "udp" -> if (hasUdp) "udp" else "tcp"
            else -> if (hasUdp && udpReachable && !udpDegraded) "udp" else "tcp"
        }
        if (next != activeTransport) {
            activeTransport = next
            onTransportChanged(next)
        }
    }

    fun connect(
        host: String,
        port: Int,
        helloPayload: ByteArray,
        securityConfig: SecurityConfig? = null,
    ) {
        disconnect()
        running.set(true)
        val cleanHost = VcamProtocol.stripIpv6Brackets(host)
        remoteHost = cleanHost
        dialedPort = port
        connectedPeerAddress = null
        boundNetwork = null
        readerDisconnectReason = null
        controlQueue.clear()
        videoQueue.clear()
        dataAvailable.drainPermits()
        resetMetrics()
        activeTransport = "tcp"
        securitySession = SecuritySessionInfo(encrypted = false)
        suppressDisconnectForSync = false

        writerThread = Thread({
            var reason = "连接已断开"
            var syncRedirect: SyncEncryptionRedirect? = null
            val stageRef = AtomicReference(ConnectStage.DNS_RESOLVE)
            try {
                val resolved = InetAddress.getAllByName(cleanHost)
                if (resolved.isEmpty()) {
                    throw java.net.UnknownHostException(cleanHost)
                }
                val ordered = orderCandidateAddresses(resolved.toList())
                val canTryVcFallback = !isLoopbackHost(cleanHost) || allowLoopbackVcFallbackForTest

                val link: ControlLink
                var readerParser = VcamProtocol.StreamFrameReader()
                var initialServerReplySeen = false

                if (securityConfig != null && securityConfig.encrypted) {
                    val outcome = establishEncryptedControl(
                        orderedAddrs = ordered,
                        host = cleanHost,
                        port = port,
                        cfg = securityConfig,
                        canTryVcFallback = canTryVcFallback,
                        stageRef = stageRef,
                    )
                    link = outcome.link
                    readerParser = outcome.parser
                    initialServerReplySeen = true
                    activeLink = link
                    securitySession = outcome.securityInfo
                    onSecurityStateChanged(outcome.securityInfo)
                    if (outcome.vu2Setup != null) {
                        configureVu2UdpTarget(outcome.vu2Setup.first, outcome.vu2Setup.second, outcome.vu2Setup.third)
                    }
                } else {
                    val plainResult = establishPlaintextControl(
                        orderedAddrs = ordered,
                        port = port,
                        helloPayload = helloPayload,
                        canTryVcFallback = canTryVcFallback,
                        stageRef = stageRef,
                    )
                    link = plainResult.link
                    readerParser = plainResult.parser
                    initialServerReplySeen = plainResult.sawServerBytes
                    activeLink = link
                    val plainInfo = SecuritySessionInfo(
                        encrypted = false,
                        mediaCipher = "plain",
                        controlTransport = if (link.isUdpVc) "udp_vc" else "tcp",
                    )
                    securitySession = plainInfo
                    onSecurityStateChanged(plainInfo)
                }

                stageRef.set(ConnectStage.STREAMING)
                if (securityConfig != null && securityConfig.encrypted) {
                    link.writeAll(VcamProtocol.packFrame(VcamProtocol.MSG_HELLO, helloPayload))
                    link.writeAll(VcamProtocol.packHeartbeat(System.currentTimeMillis()))
                    link.flush()
                } else if (!initialServerReplySeen) {
                    // Already sent HELLO+HEARTBEAT in establishPlaintextControl if probed; otherwise send now
                    if (link.isUdpVc) {
                        link.writeAll(VcamProtocol.packFrame(VcamProtocol.MSG_HELLO, helloPayload))
                        link.writeAll(VcamProtocol.packHeartbeat(System.currentTimeMillis()))
                        link.flush()
                    }
                }

                onConnected()
                startReader(link, readerParser, initialServerReplySeen)

                var lastHeartbeat = System.currentTimeMillis()
                while (running.get() && !link.isClosed) {
                    dataAvailable.tryAcquire(250, TimeUnit.MILLISECONDS)

                    // 1. Drain all reliable control/status/config frames
                    var wroteCtrl = false
                    while (true) {
                        val ctrl = controlQueue.poll() ?: break
                        link.writeAll(ctrl)
                        wroteCtrl = true
                    }

                    // 2. Deliver queued video frame over active transport (VU2/VU1 UDP or reliable control channel)
                    val vid = videoQueue.poll()
                    if (vid != null) {
                        if (activeTransport == "udp" && sendFrameViaUdp(vid)) {
                            // Sent over low-latency UDP plane
                        } else {
                            link.writeAll(VcamProtocol.packFrame(VcamProtocol.MSG_VIDEO_FRAME, vid.naluBytes, vid.flags))
                            wroteCtrl = true
                        }
                    }

                    // 3. Send 1s timestamped HEARTBEAT for live RTT + roll loss window
                    val now = System.currentTimeMillis()
                    if (now - lastHeartbeat >= 1000L) {
                        link.writeAll(VcamProtocol.packHeartbeat(now))
                        wroteCtrl = true
                        lastHeartbeat = now
                        rollLossWindowAndNotify()
                    }

                    if (wroteCtrl) {
                        link.flush()
                    }
                }
                readerDisconnectReason?.let { reason = it }
            } catch (sync: SyncEncryptionRedirect) {
                suppressDisconnectForSync = true
                syncRedirect = sync
            } catch (e: Exception) {
                if (running.get()) {
                    reason = readerDisconnectReason ?: classifyConnectError(e, stageRef.get())
                }
            } finally {
                val wasRunning = running.getAndSet(false)
                val skipDisconnect = suppressDisconnectForSync
                closeUdp()
                closeLink()
                resetMetrics()
                securitySession = SecuritySessionInfo(encrypted = false)
                if (syncRedirect != null) {
                    onEncryptionSyncRequested(
                        syncRedirect.targetEncrypted,
                        syncRedirect.requiresConfirmation,
                        syncRedirect.scope,
                    )
                } else if (wasRunning && !skipDisconnect) {
                    onDisconnected(reason)
                }
            }
        }, "vcam-tcp-writer").apply {
            isDaemon = true
            start()
        }
    }

    private data class V2AuthOutcome(
        val link: ControlLink,
        val securityInfo: SecuritySessionInfo,
        val parser: VcamProtocol.StreamFrameReader,
        val vu2Setup: Triple<Int, Vu2MediaCipher, Int>?,
    )

    private data class PlainConnectOutcome(
        val link: ControlLink,
        val parser: VcamProtocol.StreamFrameReader,
        val sawServerBytes: Boolean,
    )

    private fun probeAnyVcCookie(
        orderedAddrs: List<InetAddress>,
        port: Int,
        timeoutMs: Long,
    ): Pair<UdpControlChannel.CookieProbeResult, Network?>? {
        val perAddr = maxOf(600L, timeoutMs / maxOf(1, orderedAddrs.size))
        for (addr in orderedAddrs) {
            if (!running.get()) return null
            val direct = UdpControlChannel.probeCookie(addr, port, timeoutMs = perAddr, boundNetwork = null) { running.get() }
            if (direct != null) return direct to null
            val net = NetworkSocketDialer.findBestNetworkForAddress(connectivityManager, addr)
            if (net != null && running.get()) {
                val viaNet = UdpControlChannel.probeCookie(addr, port, timeoutMs = perAddr, boundNetwork = net) { running.get() }
                if (viaNet != null) return viaNet to net
            }
        }
        return null
    }

    private fun establishEncryptedControl(
        orderedAddrs: List<InetAddress>,
        host: String,
        port: Int,
        cfg: SecurityConfig,
        canTryVcFallback: Boolean,
        stageRef: AtomicReference<ConnectStage>,
    ): V2AuthOutcome {
        val clientId = cfg.clientIdentity ?: ClientCertGenerator.generateSelfSigned(cfg.deviceName, isClient = true)
        val explicitPin = cfg.pinnedServerFingerprint?.trim().orEmpty()
        val storedPin = if (explicitPin.isEmpty()) cfg.trustedHostStore?.getPinnedFingerprint(host, port).orEmpty() else ""
        val effectivePin = explicitPin.ifEmpty { storedPin }.ifEmpty { null }

        val tcpDone = CountDownLatch(1)
        val tcpCancelled = AtomicBoolean(false)
        val tcpStage = AtomicReference(ConnectStage.TCP_CONNECT)
        val tcpRawSockRef = AtomicReference<Socket?>(null)
        val tcpResultRef = AtomicReference<Pair<SSLSocket, ByteArray>?>(null)
        val tcpBoundNetRef = AtomicReference<Network?>(null)
        val tcpErrorRef = AtomicReference<Exception?>(null)

        val tcpThread = Thread({
            try {
                tcpStage.set(ConnectStage.TCP_CONNECT)
                val dialRes = NetworkSocketDialer.dialTcpWithFallback(
                    orderedAddrs = orderedAddrs,
                    port = port,
                    totalTimeoutMs = handshakeTimeoutMs.toInt().coerceAtLeast(3000),
                    connectivityManager = connectivityManager,
                    isRunning = { running.get() && !tcpCancelled.get() },
                )
                val rawSock = dialRes.socket
                if (tcpCancelled.get() || !running.get()) {
                    try {
                        rawSock.close()
                    } catch (_: Exception) {
                    }
                    return@Thread
                }
                tcpRawSockRef.set(rawSock)
                tcpBoundNetRef.set(dialRes.boundNetwork)
                rawSock.tcpNoDelay = true
                try {
                    rawSock.keepAlive = true
                    rawSock.sendBufferSize = 2 * 1024 * 1024
                } catch (_: Exception) {
                }
                rawSock.soTimeout = handshakeTimeoutMs.toInt().coerceAtLeast(2500)

                tcpStage.set(ConnectStage.TLS_HANDSHAKE)
                val observedServerSpki = AtomicReference<ByteArray?>(null)
                val sslCtx = ConscryptBootstrap.createMtlsClientContext(
                    clientPrivateKey = clientId.privateKey,
                    clientCert = clientId.certificate,
                    pinnedServerFingerprint = effectivePin,
                    onServerSpkiObserved = { observedServerSpki.set(it) },
                )
                val sslSock = ConscryptBootstrap.wrapSocketAsTls13Mtls(rawSock, host, port, sslCtx)
                val serverSpki = observedServerSpki.get()
                    ?: throw AuthFailureException("服务端未提供有效 TLS 证书")
                if (tcpCancelled.get() || !running.get()) {
                    try {
                        sslSock.close()
                    } catch (_: Exception) {
                    }
                    return@Thread
                }
                tcpResultRef.set(sslSock to serverSpki)
            } catch (e: Exception) {
                if (!tcpCancelled.get()) {
                    tcpErrorRef.set(e)
                }
            } finally {
                tcpDone.countDown()
            }
        }, "vcam-tcp-hs").apply {
            isDaemon = true
            start()
        }

        // Fast path: wait up to `tcpFallbackTriggerMs` (2.5s) for standard TCP + TLS 1.3 handshake
        val finishedFast = tcpDone.await(if (canTryVcFallback) tcpFallbackTriggerMs else (handshakeTimeoutMs + 4000L), TimeUnit.MILLISECONDS)
        val fastTcpRes = tcpResultRef.get()
        if (finishedFast && fastTcpRes != null) {
            val (sslSock, serverSpki) = fastTcpRes
            connectedPeerAddress = sslSock.inetAddress
            boundNetwork = tcpBoundNetRef.get()
            stageRef.set(ConnectStage.AUTH_EXCHANGE)
            return completeV2AuthExchange(
                link = TcpControlLink(sslSock),
                host = host,
                port = port,
                cfg = cfg,
                clientId = clientId,
                serverSpki = serverSpki,
                tlsVersion = sslSock.session.protocol.orEmpty(),
                tlsCipher = sslSock.session.cipherSuite.orEmpty(),
                exportAuthEkm = { ConscryptBootstrap.exportAuthEkm(sslSock, serverSpki, clientId.spkiSha256) },
                exportSas = { ConscryptBootstrap.exportSasCode(sslSock, serverSpki, clientId.spkiSha256) },
                exportMediaEkm = { sid, cid, salt -> ConscryptBootstrap.exportMediaKeyMaterial(sslSock, sid, cid, salt) },
            )
        }

        // If TCP already failed with a cryptographic MITM/auth error, do NOT mask it by switching to UDP!
        val earlyErr = tcpErrorRef.get()
        if (earlyErr is SSLHandshakeException &&
            (earlyErr.message.orEmpty().contains("fingerprint", ignoreCase = true) ||
                earlyErr.cause?.message.orEmpty().contains("fingerprint", ignoreCase = true))
        ) {
            stageRef.set(ConnectStage.TLS_HANDSHAKE)
            throw earlyErr
        }

        // Happy Eyeballs fallback: probe Desktop's multiplexed `VC` UDP control port when TCP failed or stalled
        if (canTryVcFallback && running.get()) {
            val probeHit = probeAnyVcCookie(orderedAddrs, port, udpProbeTimeoutMs)
            // Re-check if TCP won the race while we probed UDP
            val racedTcpRes = tcpResultRef.get()
            if (racedTcpRes != null) {
                probeHit?.first?.closeQuietly()
                val (sslSock, serverSpki) = racedTcpRes
                connectedPeerAddress = sslSock.inetAddress
                boundNetwork = tcpBoundNetRef.get()
                stageRef.set(ConnectStage.AUTH_EXCHANGE)
                return completeV2AuthExchange(
                    link = TcpControlLink(sslSock),
                    host = host,
                    port = port,
                    cfg = cfg,
                    clientId = clientId,
                    serverSpki = serverSpki,
                    tlsVersion = sslSock.session.protocol.orEmpty(),
                    tlsCipher = sslSock.session.cipherSuite.orEmpty(),
                    exportAuthEkm = { ConscryptBootstrap.exportAuthEkm(sslSock, serverSpki, clientId.spkiSha256) },
                    exportSas = { ConscryptBootstrap.exportSasCode(sslSock, serverSpki, clientId.spkiSha256) },
                    exportMediaEkm = { sid, cid, salt -> ConscryptBootstrap.exportMediaKeyMaterial(sslSock, sid, cid, salt) },
                )
            }

            if (probeHit != null) {
                // Desktop UDP `VC` replied COOKIE while TCP failed/blackholed -> switch seamlessly to UDP-TLS!
                tcpCancelled.set(true)
                try {
                    tcpRawSockRef.getAndSet(null)?.close()
                } catch (_: Exception) {
                }
                safeLogI("TCP stalled/failed (${tcpStage.get()}); switching seamlessly to VC UDP-TLS on $host:$port")
                stageRef.set(ConnectStage.UDP_VC_FALLBACK)

                val (cookieProbe, vcNet) = probeHit
                val vc = UdpControlChannel.completeHandshake(cookieProbe, timeoutMs = 4000L) { running.get() }
                try {
                    val observedServerSpki = AtomicReference<ByteArray?>(null)
                    val sslCtx = ConscryptBootstrap.createMtlsClientContext(
                        clientPrivateKey = clientId.privateKey,
                        clientCert = clientId.certificate,
                        pinnedServerFingerprint = effectivePin,
                        onServerSpkiObserved = { observedServerSpki.set(it) },
                    )
                    val tlsEngineChan = ConscryptTlsEngineChannel(vc, host, port, sslCtx)
                    stageRef.set(ConnectStage.TLS_HANDSHAKE)
                    tlsEngineChan.handshake(timeoutMs = handshakeTimeoutMs)
                    val serverSpki = observedServerSpki.get()
                        ?: throw AuthFailureException("服务端未提供有效 TLS 证书")
                    connectedPeerAddress = vc.remoteAddr
                    boundNetwork = vcNet
                    val link = UdpVcControlLink(vc, tlsEngineChan)
                    stageRef.set(ConnectStage.AUTH_EXCHANGE)
                    return completeV2AuthExchange(
                        link = link,
                        host = host,
                        port = port,
                        cfg = cfg,
                        clientId = clientId,
                        serverSpki = serverSpki,
                        tlsVersion = tlsEngineChan.engine.session.protocol.orEmpty(),
                        tlsCipher = tlsEngineChan.engine.session.cipherSuite.orEmpty(),
                        exportAuthEkm = { ConscryptBootstrap.exportAuthEkm(tlsEngineChan.engine, serverSpki, clientId.spkiSha256) },
                        exportSas = { ConscryptBootstrap.exportSasCode(tlsEngineChan.engine, serverSpki, clientId.spkiSha256) },
                        exportMediaEkm = { sid, cid, salt ->
                            ConscryptBootstrap.exportMediaKeyMaterial(tlsEngineChan.engine, sid, cid, salt)
                        },
                    )
                } catch (e: Exception) {
                    vc.close()
                    throw e
                }
            }
        }

        // UDP `VC` did not respond (e.g., TCP-only FRP tunnel): wait for TCP thread's full budget
        if (!finishedFast) {
            tcpDone.await(handshakeTimeoutMs + 2000L, TimeUnit.MILLISECONDS)
        }
        val finalTcpRes = tcpResultRef.get()
        if (finalTcpRes != null) {
            val (sslSock, serverSpki) = finalTcpRes
            connectedPeerAddress = sslSock.inetAddress
            boundNetwork = tcpBoundNetRef.get()
            stageRef.set(ConnectStage.AUTH_EXCHANGE)
            return completeV2AuthExchange(
                link = TcpControlLink(sslSock),
                host = host,
                port = port,
                cfg = cfg,
                clientId = clientId,
                serverSpki = serverSpki,
                tlsVersion = sslSock.session.protocol.orEmpty(),
                tlsCipher = sslSock.session.cipherSuite.orEmpty(),
                exportAuthEkm = { ConscryptBootstrap.exportAuthEkm(sslSock, serverSpki, clientId.spkiSha256) },
                exportSas = { ConscryptBootstrap.exportSasCode(sslSock, serverSpki, clientId.spkiSha256) },
                exportMediaEkm = { sid, cid, salt -> ConscryptBootstrap.exportMediaKeyMaterial(sslSock, sid, cid, salt) },
            )
        }

        tcpCancelled.set(true)
        try {
            tcpRawSockRef.getAndSet(null)?.close()
        } catch (_: Exception) {
        }
        tcpThread.interrupt()
        stageRef.set(tcpStage.get())
        throw tcpErrorRef.get() ?: SocketTimeoutException("TLS 1.3 handshake timed out")
    }

    private fun establishPlaintextControl(
        orderedAddrs: List<InetAddress>,
        port: Int,
        helloPayload: ByteArray,
        canTryVcFallback: Boolean,
        stageRef: AtomicReference<ConnectStage>,
    ): PlainConnectOutcome {
        stageRef.set(ConnectStage.TCP_CONNECT)
        val tcpDialRes = try {
            NetworkSocketDialer.dialTcpWithFallback(
                orderedAddrs = orderedAddrs,
                port = port,
                totalTimeoutMs = if (canTryVcFallback) minOf(4000, handshakeTimeoutMs.toInt()) else handshakeTimeoutMs.toInt(),
                connectivityManager = connectivityManager,
                isRunning = { running.get() },
            )
        } catch (tcpErr: Exception) {
            if (canTryVcFallback && running.get()) {
                val probeHit = probeAnyVcCookie(orderedAddrs, port, udpProbeTimeoutMs)
                if (probeHit != null) {
                    stageRef.set(ConnectStage.UDP_VC_FALLBACK)
                    val vc = UdpControlChannel.completeHandshake(probeHit.first, timeoutMs = 4000L) { running.get() }
                    connectedPeerAddress = vc.remoteAddr
                    boundNetwork = probeHit.second
                    return PlainConnectOutcome(UdpVcControlLink(vc, null), VcamProtocol.StreamFrameReader(), sawServerBytes = false)
                }
            }
            throw tcpErr
        }

        val rawSock = tcpDialRes.socket
        rawSock.tcpNoDelay = true
        try {
            rawSock.keepAlive = true
            rawSock.sendBufferSize = 2 * 1024 * 1024
        } catch (_: Exception) {
        }
        connectedPeerAddress = rawSock.inetAddress
        boundNetwork = tcpDialRes.boundNetwork
        val tcpLink = TcpControlLink(rawSock)

        // Send initial HELLO + HEARTBEAT and verify first-byte liveness to catch fake TCP proxy blackholes in plaintext mode too
        tcpLink.writeAll(VcamProtocol.packFrame(VcamProtocol.MSG_HELLO, helloPayload))
        tcpLink.writeAll(VcamProtocol.packHeartbeat(System.currentTimeMillis()))
        tcpLink.flush()

        val parser = VcamProtocol.StreamFrameReader()
        if (!canTryVcFallback) {
            return PlainConnectOutcome(tcpLink, parser, sawServerBytes = false)
        }

        // Wait up to `tcpFallbackTriggerMs` for first server reply (heartbeat echo / udp_ready / encryption_required)
        val probeBuf = ByteArray(4096)
        val waitDeadline = System.currentTimeMillis() + tcpFallbackTriggerMs
        while (running.get() && System.currentTimeMillis() < waitDeadline) {
            val rem = (waitDeadline - System.currentTimeMillis()).coerceIn(50L, 400L).toInt()
            val n = try {
                tcpLink.read(probeBuf, rem)
            } catch (_: SocketTimeoutException) {
                continue
            }
            if (n == -1) {
                break
            }
            if (n > 0) {
                val frames = parser.feed(probeBuf, n)
                for (frame in frames) {
                    if (frame.msgType == VcamProtocol.MSG_AUTH_RESULT) {
                        val txt = String(frame.payload, StandardCharsets.UTF_8)
                        if (jsonStr(txt, "status") == "encryption_required") {
                            tcpLink.close()
                            throw SyncEncryptionRedirect(targetEncrypted = true, requiresConfirmation = false, scope = "upgrade")
                        }
                    } else if (frame.msgType == VcamProtocol.MSG_CONTROL) {
                        val txt = String(frame.payload, StandardCharsets.UTF_8)
                        if (jsonStr(txt, "cmd") == "udp_ready") {
                            val uPort = jsonInt(txt, "udp_port", 0)
                            val sId = jsonInt(txt, "session_id", 0)
                            val tok = jsonInt(txt, "udp_token", 0)
                            activeLink = tcpLink
                            configureUdpTarget(uPort, sId, tok)
                        }
                    }
                }
                return PlainConnectOutcome(tcpLink, parser, sawServerBytes = true)
            }
        }

        // 0 bytes arrived on plaintext TCP within fallback trigger -> probe `VC` UDP to bypass broken KCP/QUIC proxy
        val probeHit = probeAnyVcCookie(orderedAddrs, port, udpProbeTimeoutMs)
        if (probeHit != null) {
            tcpLink.close()
            stageRef.set(ConnectStage.UDP_VC_FALLBACK)
            val vc = UdpControlChannel.completeHandshake(probeHit.first, timeoutMs = 4000L) { running.get() }
            connectedPeerAddress = vc.remoteAddr
            boundNetwork = probeHit.second
            return PlainConnectOutcome(UdpVcControlLink(vc, null), VcamProtocol.StreamFrameReader(), sawServerBytes = false)
        }
        return PlainConnectOutcome(tcpLink, parser, sawServerBytes = false)
    }

    private fun readNextFrame(
        link: ControlLink,
        parser: VcamProtocol.StreamFrameReader,
        pending: ArrayDeque<VcamProtocol.Frame>,
        deadlineMs: Long,
    ): VcamProtocol.Frame {
        if (pending.isNotEmpty()) {
            return pending.removeFirst()
        }
        val buf = ByteArray(4096)
        while (running.get()) {
            val remaining = deadlineMs - System.currentTimeMillis()
            if (remaining <= 0L) {
                throw SocketTimeoutException("VCAM v2 auth timed out")
            }
            val n = try {
                link.read(buf, remaining.coerceIn(100L, 1000L).toInt())
            } catch (_: SocketTimeoutException) {
                continue
            }
            if (n == -1) {
                throw AuthFailureException("桌面端关闭了连接（可能未开启监听、模式不匹配或验证未通过）")
            }
            val frames = parser.feed(buf, n)
            if (frames.isNotEmpty()) {
                for (i in 1 until frames.size) {
                    pending.addLast(frames[i])
                }
                return frames[0]
            }
        }
        throw AuthFailureException("连接已取消")
    }

    private fun completeV2AuthExchange(
        link: ControlLink,
        host: String,
        port: Int,
        cfg: SecurityConfig,
        clientId: ClientCertGenerator.Identity,
        serverSpki: ByteArray,
        tlsVersion: String,
        tlsCipher: String,
        exportAuthEkm: () -> ByteArray,
        exportSas: () -> String,
        exportMediaEkm: (Long, Int, ByteArray) -> ByteArray,
    ): V2AuthOutcome {
        val serverShortFp = ConscryptBootstrap.shortFingerprintB64Url(serverSpki)
        val serverHexFp = ConscryptBootstrap.hexFingerprint(serverSpki)
        val ekmAuth = exportAuthEkm()
        val localSas = exportSas()
        val hwAes = HardwareCryptoProbe.hasHardwareAes()

        val qrTok = cfg.qrToken?.trim().orEmpty()
        val pinCode = cfg.pairingCode?.trim().orEmpty()
        var spakeClient: Spake2P256.ClientSession? = null

        val safeDev = escapeJson(cfg.deviceName.ifBlank { "Android" })
        val helloSb = StringBuilder(256).apply {
            append("{\"device\":\"").append(safeDev).append('"')
            append(",\"hw_aes\":").append(hwAes)
            append(",\"dialed_port\":").append(port)
            append(",\"client_target_loopback\":").append(isLoopbackHost(host))
            when {
                qrTok.isNotEmpty() -> {
                    append(",\"mode\":\"qr\",\"qr_token\":\"").append(escapeJson(qrTok)).append('"')
                }
                pinCode.isNotEmpty() -> {
                    val sc = Spake2P256.startClient(pinCode, ekmAuth)
                    spakeClient = sc
                    append(",\"mode\":\"code_spake2\",\"pa\":\"")
                        .append(ConscryptBootstrap.encodeBase64UrlNoPad(sc.publicMessage)).append('"')
                }
                else -> {
                    append(",\"mode\":\"approve\"")
                }
            }
            append('}')
        }

        link.writeAll(VcamProtocol.packFrame(VcamProtocol.MSG_AUTH_HELLO, helloSb.toString().toByteArray(StandardCharsets.UTF_8)))
        link.flush()

        val parser = VcamProtocol.StreamFrameReader()
        val pendingFrames = ArrayDeque<VcamProtocol.Frame>()
        var deadlineMs = System.currentTimeMillis() + maxOf(12_000L, handshakeTimeoutMs + 2000L)

        while (running.get()) {
            val frame = readNextFrame(link, parser, pendingFrames, deadlineMs)
            when (frame.msgType) {
                VcamProtocol.MSG_AUTH_STEP -> {
                    val sc = spakeClient ?: throw AuthFailureException("收到意外的 SPAKE2 验证步骤")
                    val stepTxt = String(frame.payload, StandardCharsets.UTF_8)
                    val pb = ConscryptBootstrap.decodeBase64UrlNoPad(jsonStr(stepTxt, "pb"))
                        ?: throw AuthFailureException("SPAKE2 服务端参数无效")
                    val cb = ConscryptBootstrap.decodeBase64UrlNoPad(jsonStr(stepTxt, "cb"))
                        ?: throw AuthFailureException("SPAKE2 确认码无效")
                    val caBytes = try {
                        sc.finish(pb, cb).first
                    } catch (_: SecurityException) {
                        ByteArray(32)
                    }
                    val respStr = "{\"ca\":\"${ConscryptBootstrap.encodeBase64UrlNoPad(caBytes)}\"}"
                    link.writeAll(VcamProtocol.packFrame(VcamProtocol.MSG_AUTH_STEP, respStr.toByteArray(StandardCharsets.UTF_8)))
                    link.flush()
                }
                VcamProtocol.MSG_AUTH_RESULT -> {
                    val resTxt = String(frame.payload, StandardCharsets.UTF_8)
                    when (val status = jsonStr(resTxt, "status")) {
                        "pending_approval" -> {
                            onPendingApproval(localSas)
                            deadlineMs = System.currentTimeMillis() + 35_000L
                        }
                        "sync_plaintext" -> {
                            val scope = jsonStr(resTxt, "scope", "global")
                            val needsConfirm = requiresPlaintextSyncConfirmation(
                                host = host,
                                serverHexFp = serverHexFp,
                                trustedHostStore = cfg.trustedHostStore,
                            )
                            link.close()
                            throw SyncEncryptionRedirect(
                                targetEncrypted = false,
                                requiresConfirmation = needsConfirm,
                                scope = scope,
                            )
                        }
                        "ok" -> {
                            val sidStr = jsonStr(resTxt, "session_id", "0")
                            val sid = parseUnsignedLong64(sidStr)
                            val mediaCipherName = jsonStr(resTxt, "media_cipher", "chacha20poly1305")
                            val cipherKind = Vu2MediaCipher.MediaCipher.fromName(mediaCipherName)
                            val saltB64 = jsonStr(resTxt, "server_salt")
                            val salt16 = ConscryptBootstrap.decodeBase64UrlNoPad(saltB64)
                            val udpPort = jsonInt(resTxt, "udp_port", 0)
                            val maxFrag = jsonInt(resTxt, "max_frag_payload", Vu2MediaCipher.MAX_FRAG_PAYLOAD)
                            val trustedPersisted = jsonBool(resTxt, "trusted_persisted", false)

                            if (trustedPersisted) {
                                cfg.trustedHostStore?.trustHost(host, port, serverHexFp)
                            }

                            var vu2Setup: Triple<Int, Vu2MediaCipher, Int>? = null
                            if (udpPort in 1..65535 && salt16 != null && salt16.size == 16 && sid != 0L) {
                                val ekmMedia44 = exportMediaEkm(sid, cipherKind.id, salt16)
                                val vu2 = Vu2MediaCipher(sid, cipherKind, ekmMedia44)
                                vu2Setup = Triple(udpPort, vu2, maxFrag)
                            }

                            val secInfo = SecuritySessionInfo(
                                encrypted = true,
                                tlsVersion = tlsVersion,
                                tlsCipher = tlsCipher,
                                mediaCipher = cipherKind.wireName,
                                hwAes = hwAes,
                                serverShortFp = serverShortFp,
                                serverHexFp = serverHexFp,
                                sasCode = localSas,
                                controlTransport = if (link.isUdpVc) "udp_vc" else "tcp",
                            )
                            return V2AuthOutcome(link, secInfo, parser, vu2Setup)
                        }
                        "code_expired" -> {
                            throw AuthFailureException("连接码已过期或已失效，请在电脑端点击「刷新连接码」后重试")
                        }
                        "rejected" -> {
                            val reason = jsonStr(resTxt, "reason")
                            val rem = jsonInt(resTxt, "remaining_attempts", -1)
                            val msg = when (reason) {
                                "invalid_code" -> if (rem >= 0) "连接码错误（剩余 $rem 次尝试）" else "连接码错误"
                                "invalid_qr_token" -> "二维码令牌已失效，请在电脑端刷新二维码后重新扫码"
                                "denied" -> "桌面端拒绝了本次连接请求"
                                "approval_timeout" -> "桌面端确认超时，请重试"
                                "device_not_trusted" -> "桌面端已撤销本机信任，请重新扫码或输入连接码"
                                else -> "桌面端拒绝了连接 ($reason)"
                            }
                            throw AuthFailureException(msg)
                        }
                        else -> {
                            throw AuthFailureException("未知认证状态: $status")
                        }
                    }
                }
            }
        }
        throw AuthFailureException("连接已取消")
    }

    private fun sendFrameViaUdp(vid: VideoPacket): Boolean {
        val vc = sharedVcMedia
        val ds = udpSocket
        val addr = udpTargetAddr ?: return false
        val port = udpTargetPort
        if (port <= 0) return false
        if (vc == null && (ds == null || ds.isClosed)) return false
        if (vc != null && vc.isClosed) return false

        return try {
            val seq = udpFrameSeq.incrementAndGet()
            val vu2 = vu2Cipher
            val frags = if (vu2 != null) {
                vu2.encryptFrame(
                    frameSeq = seq,
                    flags = vid.flags,
                    payload = vid.naluBytes,
                    maxFragPayload = vu2MaxFragPayload,
                )
            } else {
                UdpPacketizer.fragmentFrame(
                    sessionId = udpSessionId,
                    frameSeq = seq,
                    flags = vid.flags,
                    payload = vid.naluBytes,
                )
            }
            if (frags.isEmpty()) return false
            val needPacing = frags.size > 20
            if (vc != null) {
                for (idx in frags.indices) {
                    val frag = frags[idx]
                    vc.sendRawDatagram(frag, frag.size)
                    if (needPacing && (idx + 1) % 10 == 0 && idx + 1 < frags.size) {
                        LockSupport.parkNanos(200_000L)
                    }
                }
            } else if (ds != null) {
                val reusedPkt = DatagramPacket(frags[0], frags[0].size, addr, port)
                for (idx in frags.indices) {
                    val frag = frags[idx]
                    reusedPkt.setData(frag, 0, frag.size)
                    ds.send(reusedPkt)
                    if (needPacing && (idx + 1) % 10 == 0 && idx + 1 < frags.size) {
                        LockSupport.parkNanos(200_000L)
                    }
                }
            }
            true
        } catch (e: Exception) {
            safeLogW("UDP send failed, falling back to reliable control channel: ${e.message}")
            udpDegraded = true
            recomputeActiveTransport()
            false
        }
    }

    private fun resetMetrics() {
        attemptedInWindow.set(0)
        droppedInWindow.set(0)
        synchronized(recentBuckets) { recentBuckets.clear() }
        smoothedRtt = -1.0
        latestRttMs = -1
        latestLossPct = 0.0
        latestRxLossPct = -1.0
        udpHighLossStreak = 0
    }

    private fun rollLossWindowAndNotify() {
        val att = attemptedInWindow.getAndSet(0)
        val drp = droppedInWindow.getAndSet(0)
        val txDropPct = synchronized(recentBuckets) {
            if (recentBuckets.size >= 3) recentBuckets.removeFirst()
            recentBuckets.addLast(att to drp)
            val totalAtt = recentBuckets.sumOf { it.first }
            val totalDrp = recentBuckets.sumOf { it.second }
            if (totalAtt <= 0) 0.0 else (100.0 * totalDrp / totalAtt).coerceIn(0.0, 100.0)
        }
        val rxLoss = if (activeTransport == "udp" && latestRxLossPct >= 0.0) latestRxLossPct else 0.0
        val pct = maxOf(txDropPct, rxLoss)
        latestLossPct = pct

        if (transportMode == "auto" && activeTransport == "udp" && sharedVcMedia == null) {
            if (pct > 15.0 || latestRttMs > 380) {
                udpHighLossStreak += 1
                if (udpHighLossStreak >= 6) {
                    udpDegraded = true
                    recomputeActiveTransport()
                }
            } else {
                udpHighLossStreak = 0
            }
        }
        onLinkMetrics(latestRttMs, pct)
    }

    fun sendHello(helloPayload: ByteArray) {
        enqueueControl(VcamProtocol.packFrame(VcamProtocol.MSG_HELLO, helloPayload))
    }

    fun sendVideoConfig(spsPps: ByteArray) {
        enqueueControl(VcamProtocol.packFrame(VcamProtocol.MSG_VIDEO_CONFIG, spsPps))
    }

    fun sendVideoFrame(naluBytes: ByteArray, rotationDeg: Int, isKeyframe: Boolean) {
        if (!running.get()) return
        attemptedInWindow.incrementAndGet()
        val flags = VcamProtocol.encodeRotationFlags(rotationDeg, keyframe = isKeyframe)
        val pkt = VideoPacket(naluBytes, flags, isKeyframe)
        if (!videoQueue.offer(pkt)) {
            if (!isKeyframe) {
                droppedInWindow.incrementAndGet()
                return
            }
            var evicted = false
            val it = videoQueue.iterator()
            while (it.hasNext()) {
                if (!it.next().isKeyframe) {
                    it.remove()
                    evicted = true
                    droppedInWindow.incrementAndGet()
                    break
                }
            }
            if (!evicted || !videoQueue.offer(pkt)) {
                droppedInWindow.incrementAndGet()
                return
            }
        }
        dataAvailable.release()
    }

    fun sendStatus(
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
        cameraState: String = "active",
        bitrateMode: String = "auto",
        activeBitrateKbps: Int = bitrateKbps,
        codec: String = "h264",
        codecMode: String = "auto",
    ) {
        val payload = VcamProtocol.buildStatusPayload(
            fps = fps,
            targetFps = targetFps,
            bitrateKbps = bitrateKbps,
            facing = facing,
            torch = torch,
            zoom = zoom,
            rotationMode = rotationMode,
            rotation = rotation,
            width = width,
            height = height,
            rttMs = latestRttMs,
            lossPct = latestLossPct,
            cameraState = cameraState,
            transportMode = transportMode,
            activeTransport = activeTransport,
            bitrateMode = bitrateMode,
            activeBitrateKbps = activeBitrateKbps,
            codec = codec,
            codecMode = codecMode,
        )
        enqueueControl(VcamProtocol.packFrame(VcamProtocol.MSG_STATUS, payload))
    }

    private fun enqueueControl(bytes: ByteArray) {
        if (!running.get()) return
        controlQueue.offer(bytes)
        dataAvailable.release()
    }

    private fun startReader(
        link: ControlLink,
        initialParser: VcamProtocol.StreamFrameReader = VcamProtocol.StreamFrameReader(),
        initialServerReplySeen: Boolean = false,
    ) {
        readerThread = Thread({
            val parser = initialParser
            val chunk = ByteArray(4096)
            val startedAtMs = System.currentTimeMillis()
            var lastServerRxMs = startedAtMs
            var sawAnyServerPacket = initialServerReplySeen

            while (running.get() && !link.isClosed) {
                val n = try {
                    link.read(chunk, 1000)
                } catch (_: SocketTimeoutException) {
                    val now = System.currentTimeMillis()
                    if (!sawAnyServerPacket && (now - startedAtMs) >= initialServerEchoTimeoutMs) {
                        readerDisconnectReason =
                            "连接已建立但桌面端无响应（可能被隧道 KCP/QUIC 代理、代理 TUN 或安全软件丢包）"
                        safeLogW("Initial server echo watchdog tripped after ${now - startedAtMs}ms")
                        link.close()
                        dataAvailable.release()
                        break
                    }
                    if (sawAnyServerPacket && (now - lastServerRxMs) >= steadyHeartbeatTimeoutMs) {
                        readerDisconnectReason = "与桌面端心跳超时，连接已断开"
                        safeLogW("Heartbeat watchdog tripped after ${now - lastServerRxMs}ms")
                        link.close()
                        dataAvailable.release()
                        break
                    }
                    continue
                } catch (e: Exception) {
                    safeLogD("Control reader closed: ${e.message}")
                    break
                }
                if (n == -1) {
                    link.close()
                    dataAvailable.release()
                    break
                }
                if (n <= 0) continue

                lastServerRxMs = System.currentTimeMillis()
                sawAnyServerPacket = true

                for (frame in parser.feed(chunk, n)) {
                    when (frame.msgType) {
                        VcamProtocol.MSG_HEARTBEAT -> {
                            val echo = VcamProtocol.parseHeartbeatEcho(frame.payload)
                            if (echo != null) {
                                val sample = (System.currentTimeMillis() - echo.sentTimestampMs).coerceIn(1L, 9999L).toDouble()
                                smoothedRtt = if (smoothedRtt < 0.0) sample else smoothedRtt + 0.4 * (sample - smoothedRtt)
                                latestRttMs = smoothedRtt.toInt().coerceAtLeast(1)
                                if (echo.rxLossPct != null) {
                                    latestRxLossPct = echo.rxLossPct
                                    if (activeTransport == "udp") {
                                        latestLossPct = maxOf(latestLossPct, echo.rxLossPct)
                                    }
                                }
                                onLinkMetrics(latestRttMs, latestLossPct)
                            }
                        }
                        VcamProtocol.MSG_AUTH_RESULT -> {
                            if (frame.payload.isNotEmpty()) {
                                try {
                                    val txt = String(frame.payload, StandardCharsets.UTF_8)
                                    if (jsonStr(txt, "status") == "encryption_required") {
                                        suppressDisconnectForSync = true
                                        running.set(false)
                                        closeLink()
                                        onEncryptionSyncRequested(true, false, "upgrade")
                                        break
                                    }
                                } catch (e: Exception) {
                                    safeLogW("Malformed auth result JSON: ${e.message}")
                                }
                            }
                        }
                        VcamProtocol.MSG_CONTROL -> {
                            if (frame.payload.isNotEmpty()) {
                                try {
                                    val txt = String(frame.payload, StandardCharsets.UTF_8)
                                    val cmd = jsonStr(txt, "cmd")
                                    if (cmd == "udp_ready") {
                                        val uPort = jsonInt(txt, "udp_port", 0)
                                        val sId = jsonInt(txt, "session_id", 0)
                                        val tok = jsonInt(txt, "udp_token", 0)
                                        configureUdpTarget(uPort, sId, tok)
                                    } else if (cmd.isNotEmpty()) {
                                        onControlCommand(cmd, JSONObject(txt))
                                    }
                                } catch (e: Exception) {
                                    safeLogW("Malformed control JSON: ${e.message}")
                                }
                            }
                        }
                    }
                }
            }
        }, "vcam-tcp-reader").apply {
            isDaemon = true
            start()
        }
    }

    fun disconnect() {
        running.set(false)
        dataAvailable.release()
        closeUdp()
        closeLink()
        controlQueue.clear()
        videoQueue.clear()
        writerThread?.join(800)
        writerThread = null
        readerThread = null
        udpProbeThread = null
    }

    private fun closeUdp() {
        udpReachable = false
        udpTargetPort = 0
        udpTargetAddr = null
        vu2Cipher = null
        sharedVcMedia?.nonVcPacketHandler = null
        sharedVcMedia = null
        try {
            udpSocket?.close()
        } catch (_: Exception) {
        }
        udpSocket = null
    }

    private fun closeLink() {
        try {
            activeLink?.close()
        } catch (_: Exception) {
        }
        activeLink = null
        connectedPeerAddress = null
        boundNetwork = null
    }

    companion object {
        private const val TAG = "StreamClient"
        private const val VIDEO_QUEUE_CAPACITY = 20

        private fun safeLogI(msg: String) {
            try {
                Log.i(TAG, msg)
            } catch (_: Throwable) {
            }
        }

        private fun safeLogW(msg: String) {
            try {
                Log.w(TAG, msg)
            } catch (_: Throwable) {
            }
        }

        private fun safeLogD(msg: String) {
            try {
                Log.d(TAG, msg)
            } catch (_: Throwable) {
            }
        }

        private fun escapeJson(s: String): String =
            s.replace("\\", "\\\\").replace("\"", "\\\"").replace("\n", "\\n").replace("\r", "\\r")

        private fun jsonStr(json: String, key: String, default: String = ""): String {
            val re = Regex("\"${Regex.escape(key)}\"\\s*:\\s*\"((?:[^\"\\\\]|\\\\.)*)\"")
            val m = re.find(json) ?: return default
            return m.groupValues[1].replace("\\\"", "\"").replace("\\\\", "\\")
        }

        private fun jsonInt(json: String, key: String, default: Int = 0): Int {
            val re = Regex("\"${Regex.escape(key)}\"\\s*:\\s*(-?\\d+)")
            val m = re.find(json) ?: return default
            return m.groupValues[1].toIntOrNull() ?: default
        }

        private fun jsonBool(json: String, key: String, default: Boolean = false): Boolean {
            val re = Regex("\"${Regex.escape(key)}\"\\s*:\\s*(true|false)")
            val m = re.find(json) ?: return default
            return m.groupValues[1] == "true"
        }

        internal fun isLoopbackHost(host: String): Boolean {
            val h = VcamProtocol.stripIpv6Brackets(host).lowercase()
            return h == "127.0.0.1" || h == "localhost" || h == "::1"
        }

        internal fun requiresPlaintextSyncConfirmation(
            host: String,
            serverHexFp: String,
            trustedHostStore: TrustedHostStore?,
        ): Boolean {
            if (isLoopbackHost(host)) return false
            if (serverHexFp.isNotEmpty() && trustedHostStore?.isFingerprintTrusted(serverHexFp) == true) {
                return false
            }
            return true
        }

        internal fun orderCandidateAddresses(addrs: List<InetAddress>): List<InetAddress> {
            val v4 = addrs.filter { it is java.net.Inet4Address }
            val v6 = addrs.filter { it is java.net.Inet6Address }
            val merged = ArrayList<InetAddress>(addrs.size)
            val maxLen = maxOf(v4.size, v6.size)
            for (i in 0 until maxLen) {
                if (i < v4.size) merged.add(v4[i])
                if (i < v6.size) merged.add(v6[i])
            }
            return if (merged.isEmpty()) addrs else merged
        }

        internal fun parseUnsignedLong64(text: String): Long {
            return try {
                BigInteger(text.trim()).toLong()
            } catch (_: Exception) {
                0L
            }
        }

        internal fun classifyConnectError(e: Exception, stage: ConnectStage = ConnectStage.TCP_CONNECT): String {
            val msg = e.message.orEmpty()
            return when {
                e is AuthFailureException -> msg
                e is SSLHandshakeException || e is SSLException -> {
                    when {
                        msg.contains("fingerprint mismatch", ignoreCase = true) ||
                            e.cause?.message?.contains("fingerprint mismatch", ignoreCase = true) == true ->
                            "安全校验失败：服务端证书指纹不匹配（可能存在中间人拦截或重装了桌面端）"
                        else -> "TLS 1.3 安全握手失败（若桌面端已临时切换明文模式，请在手机端关闭加密重试）"
                    }
                }
                e is java.net.UnknownHostException -> "域名解析失败，请检查隧道 DNS 或直接输入 IP"
                stage == ConnectStage.TLS_HANDSHAKE && (
                    e is SocketTimeoutException || e is EOFException ||
                        msg.contains("timed out", ignoreCase = true) ||
                        msg.contains("closed", ignoreCase = true)
                    ) ->
                    "TCP 已连通但 TLS 握手无响应（常见于 EasyTier KCP/QUIC 代理冲突、代理 TUN 劫持或安全软件拦截，建议关闭隧道 KCP/QUIC 代理或开启 smoltcp）"
                stage == ConnectStage.AUTH_EXCHANGE && (e is SocketTimeoutException || msg.contains("timed out", ignoreCase = true)) ->
                    "TLS 握手成功但认证响应超时（请检查链路稳定性或桌面端确认状态）"
                e is SocketTimeoutException || msg.contains("timed out", ignoreCase = true) ->
                    "TCP 连接超时（目标不可达或桌面端防火墙未放行端口）"
                msg.contains("ECONNREFUSED", ignoreCase = true) || msg.contains("refused", ignoreCase = true) ->
                    "连接被拒绝（请确认桌面端已启动监听且端口一致）"
                else -> "连接中断: ${msg.ifEmpty { e.javaClass.simpleName }}"
            }
        }
    }
}
