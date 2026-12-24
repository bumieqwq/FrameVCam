package com.vcam.android.net

import android.util.Log
import com.vcam.android.protocol.UdpPacketizer
import com.vcam.android.protocol.VcamProtocol
import org.json.JSONObject
import java.io.BufferedOutputStream
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Socket
import java.net.SocketTimeoutException
import java.nio.charset.StandardCharsets
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.ConcurrentLinkedQueue
import java.util.concurrent.Semaphore
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.locks.LockSupport

/**
 * Hybrid TCP-control + UDP-media wireless streaming client:
 * - Reliable TCP plane carries HELLO, VIDEO_CONFIG, CONTROL, STATUS, HEARTBEAT (RTT), and TCP fallback frames.
 * - Optional UDP media plane carries MTU-safe fragmented VIDEO_FRAME datagrams (zero TCP HoL blocking).
 * - Supports "auto" (UDP probe + automatic fallback on blocked firewall / adb reverse / high loss),
 *   "udp" (force UDP when server announces udp_port), and "tcp" (force reliable TCP).
 */
class StreamClient(
    private val onConnected: () -> Unit,
    private val onDisconnected: (String) -> Unit,
    private val onControlCommand: (String, JSONObject) -> Unit,
    private val onLinkMetrics: (rttMs: Int, lossPct: Double) -> Unit = { _, _ -> },
    private val onTransportChanged: (activeTransport: String) -> Unit = {},
) {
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
    private var udpReachable: Boolean = false
    @Volatile
    private var udpDegraded: Boolean = false
    private var udpHighLossStreak: Int = 0
    private var udpProbeThread: Thread? = null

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
        // Loopback USB (`adb reverse`) only tunnels TCP; skip pointless 1.4s UDP probe on 127.0.0.1
        if (isLoopbackHost(remoteHost) && transportMode != "udp") {
            Log.i(TAG, "USB loopback target ($remoteHost): skipping UDP probe and staying on high-throughput TCP")
            closeUdp()
            recomputeActiveTransport()
            return
        }
        closeUdp()
        try {
            val addr = InetAddress.getByName(remoteHost)
            val ds = DatagramSocket()
            ds.soTimeout = 350
            ds.sendBufferSize = 2 * 1024 * 1024
            udpSocket = ds
            udpTargetAddr = addr
            udpTargetPort = udpPort
            udpSessionId = sessionId and 0xFFFF
            udpReachable = false
            udpDegraded = false
            udpHighLossStreak = 0
            startUdpProbe(ds, addr, udpPort, udpSessionId)
            recomputeActiveTransport()
        } catch (e: Exception) {
            Log.w(TAG, "UDP init failed, staying on TCP: ${e.message}")
            closeUdp()
            recomputeActiveTransport()
        }
    }

    private fun startUdpProbe(ds: DatagramSocket, addr: InetAddress, port: Int, sessionId: Int) {
        udpProbeThread = Thread({
            val probeBytes = UdpPacketizer.packProbe(sessionId, 0x5643414D)
            val recvBuf = ByteArray(128)
            for (attempt in 0 until 4) {
                if (!running.get() || ds.isClosed) return@Thread
                try {
                    ds.send(DatagramPacket(probeBytes, probeBytes.size, addr, port))
                    val ackPkt = DatagramPacket(recvBuf, recvBuf.size)
                    ds.receive(ackPkt)
                    val parsed = UdpPacketizer.parseDatagram(ackPkt.data, ackPkt.length)
                    if (parsed != null && parsed.isProbe && parsed.sessionId == sessionId) {
                        udpReachable = true
                        recomputeActiveTransport()
                        return@Thread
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

    fun connect(host: String, port: Int, helloPayload: ByteArray) {
        disconnect()
        running.set(true)
        remoteHost = host
        controlQueue.clear()
        videoQueue.clear()
        dataAvailable.drainPermits()
        resetMetrics()
        activeTransport = "tcp"

        writerThread = Thread({
            var reason = "连接已断开"
            try {
                val sock = Socket()
                sock.connect(InetSocketAddress(host, port), 4000)
                sock.tcpNoDelay = true
                try {
                    sock.sendBufferSize = 2 * 1024 * 1024
                } catch (_: Exception) {
                }
                sock.soTimeout = 1500
                socket = sock

                val out = BufferedOutputStream(sock.getOutputStream(), 65536)
                out.write(VcamProtocol.packFrame(VcamProtocol.MSG_HELLO, helloPayload))
                out.write(VcamProtocol.packHeartbeat(System.currentTimeMillis()))
                out.flush()

                onConnected()
                startReader(sock)

                var lastHeartbeat = System.currentTimeMillis()
                while (running.get() && !sock.isClosed) {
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
            } catch (e: Exception) {
                if (running.get()) {
                    reason = "连接中断: ${e.message ?: e.javaClass.simpleName}"
                }
            } finally {
                val wasRunning = running.getAndSet(false)
                closeUdp()
                closeSocket()
                resetMetrics()
                if (wasRunning) {
                    onDisconnected(reason)
                }
            }
        }, "vcam-tcp-writer").apply {
            isDaemon = true
            start()
        }
    }

    private fun sendFrameViaUdp(vid: VideoPacket): Boolean {
        val ds = udpSocket ?: return false
        val addr = udpTargetAddr ?: return false
        val port = udpTargetPort
        if (ds.isClosed || port <= 0) return false

        return try {
            val seq = udpFrameSeq.incrementAndGet()
            val frags = UdpPacketizer.fragmentFrame(
                sessionId = udpSessionId,
                frameSeq = seq,
                flags = vid.flags,
                payload = vid.naluBytes,
            )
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

        // Auto fallback from UDP to TCP if sustained congestion/loss exceeds threshold
        if (transportMode == "auto" && activeTransport == "udp") {
            if (pct > 12.0 || latestRttMs > 220) {
                udpHighLossStreak += 1
                if (udpHighLossStreak >= 5) {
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

    private fun startReader(sock: Socket) {
        readerThread = Thread({
            val input = try {
                sock.getInputStream()
            } catch (_: Exception) {
                return@Thread
            }
            val parser = VcamProtocol.StreamFrameReader()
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
        try {
            udpSocket?.close()
        } catch (_: Exception) {
        }
        udpSocket = null
    }

    private fun closeSocket() {
        try {
            socket?.close()
        } catch (_: Exception) {
        }
        socket = null
    }

    companion object {
        private const val TAG = "StreamClient"
        private const val VIDEO_QUEUE_CAPACITY = 20

        internal fun isLoopbackHost(host: String): Boolean {
            val h = host.trim().lowercase()
            return h == "127.0.0.1" || h == "localhost" || h == "::1"
        }
    }
}
