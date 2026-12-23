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

/**
 * Dual-queue wireless TCP client:
 * - High-priority `controlQueue` (HELLO / VIDEO_CONFIG / STATUS / HEARTBEAT) is NEVER dropped under video load.
 * - Bounded `videoQueue` drops stale P-frames under Wi-Fi congestion to keep latency low.
 * - Streaming `StreamFrameReader` safely preserves partial frames across SocketTimeoutException.
 */
class StreamClient(
    private val onConnected: () -> Unit,
    private val onDisconnected: (String) -> Unit,
    private val onControlCommand: (String, JSONObject) -> Unit,
) {
    private data class VideoPacket(
        val bytes: ByteArray,
        val isKeyframe: Boolean,
    )

    private val running = AtomicBoolean(false)
    private val controlQueue = ConcurrentLinkedQueue<ByteArray>()
    private val videoQueue = ArrayBlockingQueue<VideoPacket>(20)
    private val dataAvailable = Semaphore(0)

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
                out.flush()

                onConnected()
                startReader(sock)

                var lastHeartbeat = System.currentTimeMillis()
                while (running.get() && !sock.isClosed) {
                    dataAvailable.tryAcquire(350, TimeUnit.MILLISECONDS)

                    // 1. Always drain ALL high-priority control/status/config packets first (zero loss!)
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

                    val now = System.currentTimeMillis()
                    if (now - lastHeartbeat >= 3000L) {
                        out.write(VcamProtocol.packFrame(VcamProtocol.MSG_HEARTBEAT))
                        wroteAny = true
                        lastHeartbeat = now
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
                if (wasRunning) {
                    onDisconnected(reason)
                }
            }
        }, "vcam-tcp-writer").apply {
            isDaemon = true
            start()
        }
    }

    fun sendHello(helloPayload: ByteArray) {
        enqueueControl(VcamProtocol.packFrame(VcamProtocol.MSG_HELLO, helloPayload))
    }

    fun sendVideoConfig(spsPps: ByteArray) {
        enqueueControl(VcamProtocol.packFrame(VcamProtocol.MSG_VIDEO_CONFIG, spsPps))
    }

    fun sendVideoFrame(naluBytes: ByteArray, rotationDeg: Int, isKeyframe: Boolean) {
        if (!running.get()) return
        val flags = VcamProtocol.encodeRotationFlags(rotationDeg, keyframe = isKeyframe)
        val pkt = VideoPacket(VcamProtocol.packFrame(VcamProtocol.MSG_VIDEO_FRAME, naluBytes, flags), isKeyframe)
        if (!videoQueue.offer(pkt)) {
            if (!isKeyframe) return
            // Evict oldest non-keyframe to preserve IDR keyframe
            val it = videoQueue.iterator()
            while (it.hasNext()) {
                if (!it.next().isKeyframe) {
                    it.remove()
                    break
                }
            }
            videoQueue.offer(pkt)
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
                    if (frame.msgType == VcamProtocol.MSG_CONTROL && frame.payload.isNotEmpty()) {
                        try {
                            val json = JSONObject(String(frame.payload, StandardCharsets.UTF_8))
                            val cmd = json.optString("cmd", "")
                            if (cmd.isNotEmpty()) {
                                Log.i(TAG, "Received PC control: $cmd")
                                onControlCommand(cmd, json)
                            }
                        } catch (e: Exception) {
                            Log.w(TAG, "Malformed control JSON: ${e.message}")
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
