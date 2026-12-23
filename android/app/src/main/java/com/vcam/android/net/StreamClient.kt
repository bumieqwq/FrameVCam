package com.vcam.android.net

import android.util.Log
import com.vcam.android.protocol.VcamProtocol
import org.json.JSONObject
import java.io.BufferedOutputStream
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

/**
 * Dual-queue wireless TCP client with real-time RTT latency (1s HEARTBEAT echo)
 * and 3-second sliding window frame-drop rate calculation.
 */
class StreamClient(
    private val onConnected: () -> Unit,
    private val onDisconnected: (String) -> Unit,
    private val onControlCommand: (String, JSONObject) -> Unit,
    private val onLinkMetrics: (rttMs: Int, lossPct: Double) -> Unit = { _, _ -> },
) {
    private data class VideoPacket(
        val bytes: ByteArray,
        val isKeyframe: Boolean,
    )

    private val running = AtomicBoolean(false)
    private val controlQueue = ConcurrentLinkedQueue<ByteArray>()
    private val videoQueue = ArrayBlockingQueue<VideoPacket>(20)
    private val dataAvailable = Semaphore(0)

    // 3-second sliding window counters for sender congestion drop rate
    private val attemptedInWindow = AtomicInteger(0)
    private val droppedInWindow = AtomicInteger(0)
    private val recentBuckets = ArrayDeque<Pair<Int, Int>>(3)

    @Volatile
    var latestRttMs: Int = -1
        private set

    @Volatile
    var latestLossPct: Double = 0.0
        private set

    private var smoothedRtt: Double = -1.0
    private var socket: Socket? = null
    private var writerThread: Thread? = null
    private var readerThread: Thread? = null

    val isConnected: Boolean
        get() = running.get()

    fun connect(host: String, port: Int, helloPayload: ByteArray) {
        disconnect()
        running.set(true)
        controlQueue.clear()
        videoQueue.clear()
        dataAvailable.drainPermits()
        resetMetrics()

        writerThread = Thread({
            var reason = "连接已断开"
            try {
                val sock = Socket()
                sock.connect(InetSocketAddress(host, port), 4000)
                sock.tcpNoDelay = true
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

                    // 1. Always drain ALL high-priority control/status/config packets first
                    var wroteAny = false
                    while (true) {
                        val ctrl = controlQueue.poll() ?: break
                        out.write(ctrl)
                        wroteAny = true
                    }

                    // 2. Write next queued video frame
                    val vid = videoQueue.poll()
                    if (vid != null) {
                        out.write(vid.bytes)
                        wroteAny = true
                    }

                    // 3. Send 1s timestamped HEARTBEAT for live RTT + roll loss rate bucket
                    val now = System.currentTimeMillis()
                    if (now - lastHeartbeat >= 1000L) {
                        out.write(VcamProtocol.packHeartbeat(now))
                        wroteAny = true
                        lastHeartbeat = now
                        rollLossWindowAndNotify()
                    }

                    if (wroteAny) {
                        out.flush()
                    }
                }
            } catch (e: Exception) {
                if (running.get()) {
                    reason = "连接中断: ${e.message ?: e.javaClass.simpleName}"
                }
            } finally {
                val wasRunning = running.getAndSet(false)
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

    private fun resetMetrics() {
        attemptedInWindow.set(0)
        droppedInWindow.set(0)
        synchronized(recentBuckets) { recentBuckets.clear() }
        smoothedRtt = -1.0
        latestRttMs = -1
        latestLossPct = 0.0
    }

    private fun rollLossWindowAndNotify() {
        val att = attemptedInWindow.getAndSet(0)
        val drp = droppedInWindow.getAndSet(0)
        val pct = synchronized(recentBuckets) {
            if (recentBuckets.size >= 3) recentBuckets.removeFirst()
            recentBuckets.addLast(att to drp)
            val totalAtt = recentBuckets.sumOf { it.first }
            val totalDrp = recentBuckets.sumOf { it.second }
            if (totalAtt <= 0) 0.0 else (100.0 * totalDrp / totalAtt).coerceIn(0.0, 100.0)
        }
        latestLossPct = pct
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
        val pkt = VideoPacket(VcamProtocol.packFrame(VcamProtocol.MSG_VIDEO_FRAME, naluBytes, flags), isKeyframe)
        if (!videoQueue.offer(pkt)) {
            if (!isKeyframe) {
                droppedInWindow.incrementAndGet()
                return
            }
            // Evict oldest non-keyframe to preserve IDR keyframe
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
                            val sentTs = VcamProtocol.parseHeartbeatTimestamp(frame.payload)
                            if (sentTs != null) {
                                val sample = (System.currentTimeMillis() - sentTs).coerceIn(1L, 9999L).toDouble()
                                smoothedRtt = if (smoothedRtt < 0.0) sample else smoothedRtt + 0.4 * (sample - smoothedRtt)
                                latestRttMs = smoothedRtt.toInt().coerceAtLeast(1)
                                onLinkMetrics(latestRttMs, latestLossPct)
                            }
                        }
                        VcamProtocol.MSG_CONTROL -> {
                            if (frame.payload.isNotEmpty()) {
                                try {
                                    val json = JSONObject(String(frame.payload, StandardCharsets.UTF_8))
                                    val cmd = json.optString("cmd", "")
                                    if (cmd.isNotEmpty()) {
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
        closeSocket()
        controlQueue.clear()
        videoQueue.clear()
        writerThread?.join(800)
        writerThread = null
        readerThread = null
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
    }
}
