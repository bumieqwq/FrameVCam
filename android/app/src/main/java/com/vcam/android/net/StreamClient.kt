package com.vcam.android.net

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
import java.io.InputStream
import java.math.BigInteger
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Socket
import java.net.SocketTimeoutException
import java.nio.charset.StandardCharsets
import java.security.SecureRandom
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.ConcurrentLinkedQueue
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
 * Hybrid TCP-control + UDP-media wireless streaming client:
 * - Supports VCAM v2 TLS 1.3 true mTLS via Google Conscrypt (BoringSSL) with 3 zero-friction
 *   auth flows (QR direct pin, 6-digit SPAKE2-P256 connect code, Desktop click-to-approve + SAS)
 *   plus trusted paired host fast reconnect and VU2 hardware-adaptive AEAD UDP encryption.
 * - Supports explicit temporary plaintext fallback only when user deliberately disables encryption.
 * - Supports "auto" (UDP probe + automatic fallback on blocked firewall / adb reverse / high loss),
 *   "udp" (force UDP when server announces udp_port), and "tcp" (force reliable TCP).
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
    )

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
    private var socket: Socket? = null
    private var remoteHost: String = ""
    private var connectedPeerAddress: InetAddress? = null
    private var dialedPort: Int = 0
    private var writerThread: Thread? = null
    private var readerThread: Thread? = null

    // UDP media channel state
    @Volatile
    private var udpSocket: DatagramSocket? = null
    @Volatile
    private var udpTargetAddr: InetAddress? = null
    @Volatile
    private var udpTargetPort: Int = 0
    @Volatile
    private var udpSessionId: Int = 0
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

    fun configureUdpTarget(udpPort: Int, sessionId: Int) {
        if (!running.get() || udpPort !in 1..65535 || remoteHost.isEmpty()) return
        // Loopback USB (`adb reverse`) only tunnels TCP; skip pointless UDP probe on 127.0.0.1
        if (isLoopbackHost(remoteHost) && transportMode != "udp") {
            Log.i(TAG, "USB loopback target ($remoteHost): skipping UDP probe and staying on high-throughput TCP")
            closeUdp()
            recomputeActiveTransport()
            return
        }
        closeUdp()
        try {
            val addr = connectedPeerAddress ?: InetAddress.getByName(VcamProtocol.stripIpv6Brackets(remoteHost))
            val ds = DatagramSocket()
            ds.soTimeout = 800
            ds.sendBufferSize = 2 * 1024 * 1024
            udpSocket = ds
            udpTargetAddr = addr
            udpTargetPort = udpPort
            udpSessionId = sessionId and 0xFFFF
            vu2Cipher = null
            udpReachable = false
            udpDegraded = false
            udpHighLossStreak = 0
            startUdpProbe(ds, addr, udpPort, udpSessionId, null)
            recomputeActiveTransport()
        } catch (e: Exception) {
            Log.w(TAG, "UDP init failed, staying on TCP: ${e.message}")
            closeUdp()
            recomputeActiveTransport()
        }
    }

    private fun configureVu2UdpTarget(udpPort: Int, cipher: Vu2MediaCipher, maxFragPayload: Int) {
        if (!running.get() || udpPort !in 1..65535 || remoteHost.isEmpty()) return
        if (isLoopbackHost(remoteHost) && transportMode != "udp") {
            Log.i(TAG, "USB loopback target ($remoteHost): skipping VU2 UDP probe and staying on TLS-TCP")
            closeUdp()
            recomputeActiveTransport()
            return
        }
        closeUdp()
        try {
            val addr = connectedPeerAddress ?: InetAddress.getByName(VcamProtocol.stripIpv6Brackets(remoteHost))
            val ds = DatagramSocket()
            ds.soTimeout = 800
            ds.sendBufferSize = 2 * 1024 * 1024
            udpSocket = ds
            udpTargetAddr = addr
            udpTargetPort = udpPort
            udpSessionId = 0
            vu2Cipher = cipher
            vu2MaxFragPayload = maxFragPayload.coerceIn(512, Vu2MediaCipher.MAX_FRAG_PAYLOAD)
            udpReachable = false
            udpDegraded = false
            udpHighLossStreak = 0
            startUdpProbe(ds, addr, udpPort, 0, cipher)
            recomputeActiveTransport()
        } catch (e: Exception) {
            Log.w(TAG, "VU2 UDP init failed, staying on TLS-TCP: ${e.message}")
            closeUdp()
            recomputeActiveTransport()
        }
    }

    private fun startUdpProbe(
        ds: DatagramSocket,
        addr: InetAddress,
        port: Int,
        sessionId: Int,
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
                        UdpPacketizer.packProbe(sessionId, 0x5643414D)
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
                            val echoed = java.nio.ByteBuffer.wrap(dec.payload)
                                .order(java.nio.ByteOrder.BIG_ENDIAN).long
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
                    Log.d(TAG, "UDP probe attempt $attempt failed: ${e.message}")
                    return@Thread
                }
            }
            Log.i(TAG, "UDP probe timed out (firewall or adb reverse); auto mode stays on TCP")
            recomputeActiveTransport()
        }, "vcam-udp-probe").apply {
            isDaemon = true
            start()
        }
    }

    private fun recomputeActiveTransport() {
        val hasUdp = udpSocket != null && udpTargetAddr != null && udpTargetPort > 0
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
            try {
                val rawSock = dialMultiAddress(cleanHost, port, totalTimeoutMs = 8000)
                rawSock.tcpNoDelay = true
                try {
                    rawSock.sendBufferSize = 2 * 1024 * 1024
                } catch (_: Exception) {
                }
                connectedPeerAddress = rawSock.inetAddress

                val activeSock: Socket
                var readerParser: VcamProtocol.StreamFrameReader? = null
                if (securityConfig != null && securityConfig.encrypted) {
                    rawSock.soTimeout = 5000
                    val (sslSock, secInfo, postAuthParser, vu2Setup) = performTls13V2Auth(
                        rawSock = rawSock,
                        host = cleanHost,
                        port = port,
                        cfg = securityConfig,
                    )
                    sslSock.soTimeout = 1500
                    activeSock = sslSock
                    readerParser = postAuthParser
                    securitySession = secInfo
                    onSecurityStateChanged(secInfo)
                    if (vu2Setup != null) {
                        configureVu2UdpTarget(vu2Setup.first, vu2Setup.second, vu2Setup.third)
                    }
                } else {
                    rawSock.soTimeout = 1500
                    activeSock = rawSock
                    val plainInfo = SecuritySessionInfo(encrypted = false, mediaCipher = "plain")
                    securitySession = plainInfo
                    onSecurityStateChanged(plainInfo)
                }

                socket = activeSock
                val out = BufferedOutputStream(activeSock.getOutputStream(), 65536)
                out.write(VcamProtocol.packFrame(VcamProtocol.MSG_HELLO, helloPayload))
                out.write(VcamProtocol.packHeartbeat(System.currentTimeMillis()))
                out.flush()

                onConnected()
                startReader(activeSock, readerParser ?: VcamProtocol.StreamFrameReader())

                var lastHeartbeat = System.currentTimeMillis()
                while (running.get() && !activeSock.isClosed) {
                    dataAvailable.tryAcquire(250, TimeUnit.MILLISECONDS)

                    // 1. Always drain ALL high-priority reliable control/status/config packets via TCP
                    var wroteTcp = false
                    while (true) {
                        val ctrl = controlQueue.poll() ?: break
                        out.write(ctrl)
                        wroteTcp = true
                    }

                    // 2. Deliver queued video frame over active transport (UDP fragmented or TCP)
                    val vid = videoQueue.poll()
                    if (vid != null) {
                        if (activeTransport == "udp" && sendFrameViaUdp(vid)) {
                            // Sent over low-latency UDP plane
                        } else {
                            out.write(VcamProtocol.packFrame(VcamProtocol.MSG_VIDEO_FRAME, vid.naluBytes, vid.flags))
                            wroteTcp = true
                        }
                    }

                    // 3. Send 1s timestamped HEARTBEAT for live RTT + roll loss rate bucket
                    val now = System.currentTimeMillis()
                    if (now - lastHeartbeat >= 1000L) {
                        out.write(VcamProtocol.packHeartbeat(now))
                        wroteTcp = true
                        lastHeartbeat = now
                        rollLossWindowAndNotify()
                    }

                    if (wroteTcp) {
                        out.flush()
                    }
                }
            } catch (sync: SyncEncryptionRedirect) {
                suppressDisconnectForSync = true
                syncRedirect = sync
            } catch (e: Exception) {
                if (running.get()) {
                    reason = classifyConnectError(e)
                }
            } finally {
                val wasRunning = running.getAndSet(false)
                val skipDisconnect = suppressDisconnectForSync
                closeUdp()
                closeSocket()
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
        val sslSocket: SSLSocket,
        val securityInfo: SecuritySessionInfo,
        val parser: VcamProtocol.StreamFrameReader,
        val vu2Setup: Triple<Int, Vu2MediaCipher, Int>?,
    )

    private fun readNextFrame(
        input: InputStream,
        parser: VcamProtocol.StreamFrameReader,
        pending: ArrayDeque<VcamProtocol.Frame>,
        sock: Socket,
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
            sock.soTimeout = remaining.coerceIn(100L, 1000L).toInt()
            val n = try {
                input.read(buf)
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

    private fun performTls13V2Auth(
        rawSock: Socket,
        host: String,
        port: Int,
        cfg: SecurityConfig,
    ): V2AuthOutcome {
        val clientId = cfg.clientIdentity ?: ClientCertGenerator.generateSelfSigned(cfg.deviceName, isClient = true)
        val explicitPin = cfg.pinnedServerFingerprint?.trim().orEmpty()
        val storedPin = if (explicitPin.isEmpty()) cfg.trustedHostStore?.getPinnedFingerprint(host, port).orEmpty() else ""
        val effectivePin = explicitPin.ifEmpty { storedPin }.ifEmpty { null }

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
        val serverShortFp = ConscryptBootstrap.shortFingerprintB64Url(serverSpki)
        val serverHexFp = ConscryptBootstrap.hexFingerprint(serverSpki)

        val ekmAuth = ConscryptBootstrap.exportAuthEkm(sslSock, serverSpki, clientId.spkiSha256)
        val localSas = ConscryptBootstrap.exportSasCode(sslSock, serverSpki, clientId.spkiSha256)
        val hwAes = HardwareCryptoProbe.hasHardwareAes()

        val qrTok = cfg.qrToken?.trim().orEmpty()
        val pinCode = cfg.pairingCode?.trim().orEmpty()
        var spakeClient: Spake2P256.ClientSession? = null

        val helloJson = JSONObject().apply {
            put("device", cfg.deviceName.ifBlank { "Android" })
            put("hw_aes", hwAes)
            put("dialed_port", port)
            when {
                qrTok.isNotEmpty() -> {
                    put("mode", "qr")
                    put("qr_token", qrTok)
                }
                pinCode.isNotEmpty() -> {
                    val sc = Spake2P256.startClient(pinCode, ekmAuth)
                    spakeClient = sc
                    put("mode", "code_spake2")
                    put("pa", ConscryptBootstrap.encodeBase64UrlNoPad(sc.publicMessage))
                }
                else -> {
                    // Desktop checks trusted client DB first; falls back seamlessly to click-to-approve if unknown/revoked
                    put("mode", "approve")
                }
            }
        }

        val out = sslSock.outputStream
        val input = sslSock.inputStream
        out.write(VcamProtocol.packFrame(VcamProtocol.MSG_AUTH_HELLO, helloJson.toString().toByteArray(StandardCharsets.UTF_8)))
        out.flush()

        val parser = VcamProtocol.StreamFrameReader()
        val pendingFrames = ArrayDeque<VcamProtocol.Frame>()
        var deadlineMs = System.currentTimeMillis() + 8000L

        while (running.get()) {
            val frame = readNextFrame(input, parser, pendingFrames, sslSock, deadlineMs)
            when (frame.msgType) {
                VcamProtocol.MSG_AUTH_STEP -> {
                    val sc = spakeClient ?: throw AuthFailureException("收到意外的 SPAKE2 验证步骤")
                    val stepObj = JSONObject(String(frame.payload, StandardCharsets.UTF_8))
                    val pb = ConscryptBootstrap.decodeBase64UrlNoPad(stepObj.optString("pb", ""))
                        ?: throw AuthFailureException("SPAKE2 服务端参数无效")
                    val cb = ConscryptBootstrap.decodeBase64UrlNoPad(stepObj.optString("cb", ""))
                        ?: throw AuthFailureException("SPAKE2 确认码无效")
                    val caBytes = try {
                        sc.finish(pb, cb).first
                    } catch (_: SecurityException) {
                        // Send a 32-byte dummy confirmation so Desktop records the failed attempt cleanly
                        ByteArray(32)
                    }
                    val resp = JSONObject().put("ca", ConscryptBootstrap.encodeBase64UrlNoPad(caBytes))
                    out.write(VcamProtocol.packFrame(VcamProtocol.MSG_AUTH_STEP, resp.toString().toByteArray(StandardCharsets.UTF_8)))
                    out.flush()
                }
                VcamProtocol.MSG_AUTH_RESULT -> {
                    val obj = JSONObject(String(frame.payload, StandardCharsets.UTF_8))
                    when (val status = obj.optString("status", "")) {
                        "pending_approval" -> {
                            onPendingApproval(localSas)
                            deadlineMs = System.currentTimeMillis() + 35_000L
                        }
                        "sync_plaintext" -> {
                            val scope = obj.optString("scope", "global")
                            val needsConfirm = requiresPlaintextSyncConfirmation(
                                host = host,
                                serverHexFp = serverHexFp,
                                trustedHostStore = cfg.trustedHostStore,
                            )
                            throw SyncEncryptionRedirect(
                                targetEncrypted = false,
                                requiresConfirmation = needsConfirm,
                                scope = scope,
                            )
                        }
                        "ok" -> {
                            val sidStr = obj.optString("session_id", "0")
                            val sid = parseUnsignedLong64(sidStr)
                            val mediaCipherName = obj.optString("media_cipher", "chacha20poly1305")
                            val cipherKind = Vu2MediaCipher.MediaCipher.fromName(mediaCipherName)
                            val saltB64 = obj.optString("server_salt", "")
                            val salt16 = ConscryptBootstrap.decodeBase64UrlNoPad(saltB64)
                            val udpPort = obj.optInt("udp_port", 0)
                            val maxFrag = obj.optInt("max_frag_payload", Vu2MediaCipher.MAX_FRAG_PAYLOAD)
                            val trustedPersisted = obj.optBoolean("trusted_persisted", false)

                            if (trustedPersisted) {
                                cfg.trustedHostStore?.trustHost(host, port, serverHexFp)
                            }

                            var vu2Setup: Triple<Int, Vu2MediaCipher, Int>? = null
                            if (udpPort in 1..65535 && salt16 != null && salt16.size == 16 && sid != 0L) {
                                val ekmMedia44 = ConscryptBootstrap.exportMediaKeyMaterial(
                                    sslSock,
                                    sid,
                                    cipherKind.id,
                                    salt16,
                                )
                                val vu2 = Vu2MediaCipher(sid, cipherKind, ekmMedia44)
                                vu2Setup = Triple(udpPort, vu2, maxFrag)
                            }

                            val secInfo = SecuritySessionInfo(
                                encrypted = true,
                                tlsVersion = sslSock.session.protocol.orEmpty(),
                                tlsCipher = sslSock.session.cipherSuite.orEmpty(),
                                mediaCipher = cipherKind.wireName,
                                hwAes = hwAes,
                                serverShortFp = serverShortFp,
                                serverHexFp = serverHexFp,
                                sasCode = localSas,
                            )
                            return V2AuthOutcome(sslSock, secInfo, parser, vu2Setup)
                        }
                        "code_expired" -> {
                            throw AuthFailureException("连接码已过期或已失效，请在电脑端点击「刷新连接码」后重试")
                        }
                        "rejected" -> {
                            val reason = obj.optString("reason", "")
                            val rem = obj.optInt("remaining_attempts", -1)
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
        val ds = udpSocket ?: return false
        val addr = udpTargetAddr ?: return false
        val port = udpTargetPort
        if (ds.isClosed || port <= 0) return false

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
            val reusedPkt = DatagramPacket(frags[0], frags[0].size, addr, port)
            for (idx in frags.indices) {
                val frag = frags[idx]
                reusedPkt.setData(frag, 0, frag.size)
                ds.send(reusedPkt)
                // Smooth large 4K/keyframe UDP bursts to prevent router/OS socket queue overflow
                if (needPacing && (idx + 1) % 10 == 0 && idx + 1 < frags.size) {
                    LockSupport.parkNanos(200_000L) // 0.2ms pacing per 10 datagrams
                }
            }
            true
        } catch (e: Exception) {
            Log.w(TAG, "UDP send failed, falling back to TCP: ${e.message}")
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

        // Auto fallback from UDP to TCP if sustained congestion/loss exceeds WAN-tolerant threshold
        if (transportMode == "auto" && activeTransport == "udp") {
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
        sock: Socket,
        initialParser: VcamProtocol.StreamFrameReader = VcamProtocol.StreamFrameReader(),
    ) {
        readerThread = Thread({
            val input = try {
                sock.getInputStream()
            } catch (_: Exception) {
                return@Thread
            }
            val parser = initialParser
            val chunk = ByteArray(4096)

            while (running.get() && !sock.isClosed) {
                val n = try {
                    input.read(chunk)
                } catch (_: SocketTimeoutException) {
                    continue
                } catch (e: Exception) {
                    Log.d(TAG, "TCP reader closed: ${e.message}")
                    break
                }
                if (n == -1) break
                if (n <= 0) continue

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
                                    val json = JSONObject(String(frame.payload, StandardCharsets.UTF_8))
                                    if (json.optString("status", "") == "encryption_required") {
                                        suppressDisconnectForSync = true
                                        running.set(false)
                                        closeSocket()
                                        onEncryptionSyncRequested(true, false, "upgrade")
                                        break
                                    }
                                } catch (e: Exception) {
                                    Log.w(TAG, "Malformed auth result JSON: ${e.message}")
                                }
                            }
                        }
                        VcamProtocol.MSG_CONTROL -> {
                            if (frame.payload.isNotEmpty()) {
                                try {
                                    val json = JSONObject(String(frame.payload, StandardCharsets.UTF_8))
                                    val cmd = json.optString("cmd", "")
                                    if (cmd == "udp_ready") {
                                        val uPort = json.optInt("udp_port", 0)
                                        val sId = json.optInt("session_id", 0)
                                        configureUdpTarget(uPort, sId)
                                    } else if (cmd.isNotEmpty()) {
                                        onControlCommand(cmd, json)
                                    }
                                } catch (e: Exception) {
                                    Log.w(TAG, "Malformed control JSON: ${e.message}")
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
        closeSocket()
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
        try {
            udpSocket?.close()
        } catch (_: Exception) {
        }
        udpSocket = null
    }

    private fun dialMultiAddress(host: String, port: Int, totalTimeoutMs: Int): Socket {
        val addrs = try {
            InetAddress.getAllByName(host)
        } catch (e: Exception) {
            throw e
        }
        if (addrs.isEmpty()) {
            throw java.net.UnknownHostException(host)
        }
        val ordered = orderCandidateAddresses(addrs.toList())
        val perAttemptMs = maxOf(2500, totalTimeoutMs / ordered.size)
        var lastError: Exception? = null
        for (addr in ordered) {
            if (!running.get()) {
                throw java.io.IOException("Cancelled")
            }
            val s = Socket()
            try {
                s.connect(InetSocketAddress(addr, port), perAttemptMs)
                return s
            } catch (e: Exception) {
                try {
                    s.close()
                } catch (_: Exception) {
                }
                lastError = e
            }
        }
        throw lastError ?: java.io.IOException("Unable to connect to $host:$port")
    }

    private fun closeSocket() {
        try {
            socket?.close()
        } catch (_: Exception) {
        }
        socket = null
        connectedPeerAddress = null
    }

    companion object {
        private const val TAG = "StreamClient"
        private const val VIDEO_QUEUE_CAPACITY = 20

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
            // Interleave IPv4 and IPv6 so dual-stack / MagicDNS never stalls on one unreachable family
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

        internal fun classifyConnectError(e: Exception): String {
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
                e is SocketTimeoutException || msg.contains("timed out", ignoreCase = true) ->
                    "连接超时（请检查桌面端防火墙是否放行公用/隧道网络及端口）"
                msg.contains("ECONNREFUSED", ignoreCase = true) || msg.contains("refused", ignoreCase = true) ->
                    "连接被拒绝（请确认桌面端已启动监听且端口一致）"
                else -> "连接中断: ${msg.ifEmpty { e.javaClass.simpleName }}"
            }
        }
    }
}
