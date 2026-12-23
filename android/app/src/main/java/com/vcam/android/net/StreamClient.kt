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
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Wireless TCP client for VCAM v1 streaming with resilient control reader (timeout-safe)
 * and low-latency frame-drop outbound queue.
 */
class StreamClient(
    private val onConnected: () -> Unit,
    private val onDisconnected: (String) -> Unit,
    private val onControlCommand: (String, JSONObject) -> Unit,
) {
    private data class OutboundPacket(
        val bytes: ByteArray,
        val droppable: Boolean,
    )

    private val running = AtomicBoolean(false)
    private val queue = ArrayBlockingQueue<OutboundPacket>(24)
    private var socket: Socket? = null
    private var writerThread: Thread? = null
    private var readerThread: Thread? = null

    val isConnected: Boolean
        get() = running.get()

    fun connect(host: String, port: Int, helloPayload: ByteArray) {
        disconnect()
        running.set(true)
        queue.clear()

        writerThread = Thread({
            var reason = "连接已断开"
            try {
                val sock = Socket()
                sock.connect(InetSocketAddress(host, port), 4000)
                sock.tcpNoDelay = true
                sock.soTimeout = 2000 // Short read timeout; reader retries on SocketTimeoutException
                socket = sock

                val out = BufferedOutputStream(sock.getOutputStream(), 65536)
                out.write(VcamProtocol.packFrame(VcamProtocol.MSG_HELLO, helloPayload))
                out.flush()

                onConnected()
                startReader(sock)

                var lastHeartbeat = System.currentTimeMillis()
                while (running.get() && !sock.isClosed) {
                    val pkt = queue.poll(400, TimeUnit.MILLISECONDS)
                    if (pkt != null) {
                        out.write(pkt.bytes)
                        out.flush()
                    }
                    val now = System.currentTimeMillis()
                    if (now - lastHeartbeat >= 3000L) {
                        out.write(VcamProtocol.packFrame(VcamProtocol.MSG_HEARTBEAT))
                        out.flush()
                        lastHeartbeat = now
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
        enqueue(VcamProtocol.packFrame(VcamProtocol.MSG_HELLO, helloPayload), droppable = false)
    }

    fun sendVideoConfig(spsPps: ByteArray) {
        enqueue(VcamProtocol.packFrame(VcamProtocol.MSG_VIDEO_CONFIG, spsPps), droppable = false)
    }

    fun sendVideoFrame(naluBytes: ByteArray, rotationDeg: Int, isKeyframe: Boolean) {
        val flags = VcamProtocol.encodeRotationFlags(rotationDeg, keyframe = isKeyframe)
        enqueue(VcamProtocol.packFrame(VcamProtocol.MSG_VIDEO_FRAME, naluBytes, flags), droppable = !isKeyframe)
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
        enqueue(VcamProtocol.packFrame(VcamProtocol.MSG_STATUS, payload), droppable = false)
    }

    private fun enqueue(frameBytes: ByteArray, droppable: Boolean) {
        if (!running.get()) return
        val pkt = OutboundPacket(frameBytes, droppable)
        if (queue.offer(pkt)) return

        if (droppable) return
        val iterator = queue.iterator()
        while (iterator.hasNext()) {
            if (iterator.next().droppable) {
                iterator.remove()
                break
            }
        }
        queue.offer(pkt)
    }

    private fun startReader(sock: Socket) {
        readerThread = Thread({
            val input = try {
                sock.getInputStream()
            } catch (_: Exception) {
                return@Thread
            }
            while (running.get() && !sock.isClosed) {
                val frame = try {
                    VcamProtocol.readFrame(input)
                } catch (_: SocketTimeoutException) {
                    // Normal quiet period when PC isn't sending commands; keep listening!
                    continue
                } catch (e: Exception) {
                    Log.d(TAG, "TCP reader closed: ${e.message}")
                    break
                } ?: break

                if (frame.msgType == VcamProtocol.MSG_CONTROL && frame.payload.isNotEmpty()) {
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
        }, "vcam-tcp-reader").apply {
            isDaemon = true
            start()
        }
    }

    fun disconnect() {
        running.set(false)
        closeSocket()
        queue.clear()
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
