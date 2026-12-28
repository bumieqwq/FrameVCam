package com.vcam.android.net

import android.net.Network
import com.vcam.android.security.ConscryptBootstrap
import java.io.EOFException
import java.io.IOException
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.net.SocketTimeoutException
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.security.SecureRandom
import java.util.TreeMap
import java.util.concurrent.TimeUnit
import java.util.concurrent.locks.ReentrantLock
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLEngine
import javax.net.ssl.SSLEngineResult
import javax.net.ssl.SSLHandshakeException
import kotlin.concurrent.withLock

/**
 * VCAM-UDP Reliable Control Channel (`VC`) mirrored byte-for-byte with Desktop `udp_control.py`.
 *
 * Wire header (`!2sBBIIII`, 20 bytes big-endian):
 *   magic (2B = "VC") | pkt_type (u8) | flags (u8) | conn_id (u32) |
 *   seq (u32) | ack (u32) | sack_mask (u32) | payload (0..1060 B)
 *
 * Allows seamless fallback to UDP-TLS 1.3 mTLS + VU2 UDP on the exact same port & 4-tuple
 * whenever a transparent KCP/QUIC TCP proxy blackholes TCP while raw UDP passes cleanly.
 */
class UdpControlChannel private constructor(
    val datagramSocket: DatagramSocket,
    val remoteAddr: InetAddress,
    val remotePort: Int,
    val connId: Int,
) {
    data class VcPacket(
        val pktType: Int,
        val flags: Int,
        val connId: Int,
        val seq: Int,
        val ack: Int,
        val sackMask: Int,
        val payload: ByteArray,
    )

    data class CookieProbeResult(
        val socket: DatagramSocket,
        val remoteAddr: InetAddress,
        val remotePort: Int,
        val connId: Int,
        val nonce: ByteArray,
        val cookie: ByteArray,
    ) {
        fun closeQuietly() {
            try {
                socket.close()
            } catch (_: Exception) {
            }
        }
    }

    private data class OutChunk(
        val seq: Int,
        val payload: ByteArray,
        val firstSentMs: Long,
        var lastSentMs: Long,
        var rtoMs: Long,
        var retries: Int = 0,
    )

    private val lock = ReentrantLock()
    private val cond = lock.newCondition()
    private val txLock = Any()

    private var nextTxSeq = 1
    private val unacked = TreeMap<Int, OutChunk>()
    private var srttMs = 80.0

    private var recvAck = 0
    private val ooo = HashMap<Int, ByteArray>()
    private var recvBuf = ByteArray(8192)
    private var recvHead = 0
    private var recvTail = 0
    private var remoteFinSeq: Int? = null

    @Volatile
    private var running = true
    private var closed = false
    private var eof = false
    private var localFinSent = false
    private var lastRxMs = System.currentTimeMillis()

    @Volatile
    var nonVcPacketHandler: ((ByteArray, Int) -> Unit)? = null

    private var rxThread: Thread? = null
    private var timerThread: Thread? = null

    val isClosed: Boolean
        get() = lock.withLock { closed }

    private fun startBackgroundLoops() {
        rxThread = Thread({
            val buf = ByteArray(2048)
            val dp = DatagramPacket(buf, buf.size)
            while (running && !datagramSocket.isClosed) {
                try {
                    dp.setData(buf, 0, buf.size)
                    datagramSocket.receive(dp)
                } catch (_: SocketTimeoutException) {
                    continue
                } catch (_: Exception) {
                    break
                }
                val len = dp.length
                if (len >= VC_HEADER_SIZE && buf[0] == VC_MAGIC_0 && buf[1] == VC_MAGIC_1) {
                    val pkt = parsePacket(buf, len)
                    if (pkt != null && pkt.connId == connId) {
                        onPacket(pkt)
                    }
                } else if (len > 0) {
                    val handler = nonVcPacketHandler
                    if (handler != null) {
                        val copy = buf.copyOf(len)
                        handler(copy, len)
                    }
                }
            }
            lock.withLock {
                eof = true
                closed = true
                cond.signalAll()
            }
        }, "vcam-vc-rx").apply {
            isDaemon = true
            start()
        }

        timerThread = Thread({
            while (running && !isClosed) {
                try {
                    Thread.sleep(30L)
                } catch (_: InterruptedException) {
                    break
                }
                if (!tick(System.currentTimeMillis())) {
                    break
                }
            }
        }, "vcam-vc-timer").apply {
            isDaemon = true
            start()
        }
    }

    fun sendRawDatagram(data: ByteArray, length: Int = data.size) {
        if (datagramSocket.isClosed) throw IOException("UDP socket closed")
        synchronized(txLock) {
            datagramSocket.send(DatagramPacket(data, length, remoteAddr, remotePort))
        }
    }

    private fun safeEmit(raw: ByteArray) {
        try {
            sendRawDatagram(raw, raw.size)
        } catch (_: Exception) {
        }
    }

    private fun computeSackMaskLocked(): Int {
        var mask = 0
        val base = recvAck + 2
        for (s in ooo.keys) {
            val diff = s - base
            if (diff in 0..31) {
                mask = mask or (1 shl diff)
            }
        }
        return mask
    }

    private fun sendAckLocked() {
        val pkt = packPacket(
            pktType = PKT_ACK,
            connId = connId,
            seq = 0,
            ack = recvAck,
            sackMask = computeSackMaskLocked(),
        )
        safeEmit(pkt)
    }

    private fun appendRecvLocked(data: ByteArray) {
        if (data.isEmpty()) return
        val curSize = recvTail - recvHead
        if (recvBuf.size - recvTail < data.size) {
            if (recvHead > 0) {
                System.arraycopy(recvBuf, recvHead, recvBuf, 0, curSize)
                recvHead = 0
                recvTail = curSize
            }
            if (recvBuf.size - recvTail < data.size) {
                var newCap = recvBuf.size * 2
                while (newCap < curSize + data.size) newCap *= 2
                val grown = ByteArray(newCap)
                System.arraycopy(recvBuf, 0, grown, 0, curSize)
                recvBuf = grown
            }
        }
        System.arraycopy(data, 0, recvBuf, recvTail, data.size)
        recvTail += data.size
    }

    private fun applyAckLocked(ackVal: Int, sackMask: Int, nowMs: Long) {
        var progressed = false
        val it = unacked.entries.iterator()
        while (it.hasNext()) {
            val e = it.next()
            if (e.key <= ackVal) {
                if (e.value.retries == 0) {
                    val sample = (nowMs - e.value.firstSentMs).coerceIn(5L, 2000L).toDouble()
                    srttMs = srttMs * 0.75 + sample * 0.25
                }
                it.remove()
                progressed = true
            } else {
                break
            }
        }
        if (sackMask != 0) {
            val base = ackVal + 2
            for (bit in 0 until 32) {
                if ((sackMask and (1 shl bit)) != 0) {
                    val removed = unacked.remove(base + bit)
                    if (removed != null) {
                        if (removed.retries == 0) {
                            val sample = (nowMs - removed.firstSentMs).coerceIn(5L, 2000L).toDouble()
                            srttMs = srttMs * 0.75 + sample * 0.25
                        }
                        progressed = true
                    }
                }
            }
            // Fast retransmit missing hole `ackVal + 1`
            val hole = unacked[ackVal + 1]
            if (hole != null && (nowMs - hole.lastSentMs) >= 25L) {
                hole.lastSentMs = nowMs
                hole.retries += 1
                hole.rtoMs = minOf(MAX_RTO_MS, maxOf(MIN_RTO_MS, (hole.rtoMs * 1.4).toLong()))
                val re = packPacket(
                    pktType = PKT_DATA,
                    connId = connId,
                    seq = hole.seq,
                    ack = recvAck,
                    sackMask = computeSackMaskLocked(),
                    payload = hole.payload,
                )
                safeEmit(re)
            }
        }
        if (progressed) {
            cond.signalAll()
        }
    }

    private fun onPacket(pkt: VcPacket) {
        val nowMs = System.currentTimeMillis()
        lock.withLock {
            if (closed) return
            lastRxMs = nowMs

            if (pkt.pktType == PKT_RST) {
                eof = true
                closed = true
                cond.signalAll()
                return
            }
            if (pkt.ack > 0 || pkt.sackMask != 0) {
                applyAckLocked(pkt.ack, pkt.sackMask, nowMs)
            }
            when (pkt.pktType) {
                PKT_DATA -> {
                    val seq = pkt.seq
                    if (seq <= recvAck) {
                        sendAckLocked()
                        return
                    }
                    if (seq <= recvAck + WINDOW_SIZE) {
                        val pending = (recvTail - recvHead) + ooo.values.sumOf { it.size }
                        if (!ooo.containsKey(seq) && pending + pkt.payload.size <= RECV_BUF_CAP) {
                            ooo[seq] = pkt.payload
                        }
                        while (ooo.containsKey(recvAck + 1)) {
                            recvAck += 1
                            val nextBytes = ooo.remove(recvAck) ?: break
                            appendRecvLocked(nextBytes)
                        }
                        val finSeq = remoteFinSeq
                        if (finSeq != null && (recvAck + 1) >= finSeq) {
                            eof = true
                        }
                        cond.signalAll()
                    }
                    sendAckLocked()
                }
                PKT_FIN -> {
                    remoteFinSeq = if (pkt.seq > 0) pkt.seq else (recvAck + 1)
                    if ((recvAck + 1) >= (remoteFinSeq ?: 0)) {
                        eof = true
                    }
                    sendAckLocked()
                    cond.signalAll()
                }
            }
        }
    }

    private fun tick(nowMs: Long): Boolean {
        val toEmit = ArrayList<ByteArray>()
        var expired = false
        lock.withLock {
            if (closed) return false
            if ((nowMs - lastRxMs) > IDLE_EXPIRE_MS && unacked.isEmpty()) {
                eof = true
                closed = true
                cond.signalAll()
                expired = true
            } else {
                val sack = computeSackMaskLocked()
                for (ch in unacked.values) {
                    if ((nowMs - ch.lastSentMs) >= ch.rtoMs) {
                        if (ch.retries >= MAX_RETRIES) {
                            eof = true
                            closed = true
                            cond.signalAll()
                            expired = true
                            break
                        }
                        ch.retries += 1
                        ch.lastSentMs = nowMs
                        ch.rtoMs = minOf(MAX_RTO_MS, (ch.rtoMs * 1.5).toLong())
                        toEmit.add(
                            packPacket(
                                pktType = PKT_DATA,
                                connId = connId,
                                seq = ch.seq,
                                ack = recvAck,
                                sackMask = sack,
                                payload = ch.payload,
                            ),
                        )
                    }
                }
            }
        }
        for (raw in toEmit) {
            safeEmit(raw)
        }
        return !expired
    }

    fun writeAll(data: ByteArray, offset: Int = 0, length: Int = data.size, timeoutMs: Long = 10_000L) {
        var pos = offset
        val end = offset + length
        while (pos < end) {
            val chunkLen = minOf(MAX_VC_PAYLOAD, end - pos)
            val piece = data.copyOfRange(pos, pos + chunkLen)
            pos += chunkLen
            val deadlineNs = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(timeoutMs)
            var rawPkt: ByteArray? = null
            lock.withLock {
                while (unacked.size >= WINDOW_SIZE && !closed) {
                    val remNs = deadlineNs - System.nanoTime()
                    if (remNs <= 0L) throw SocketTimeoutException("VC UDP send window full")
                    cond.awaitNanos(minOf(remNs, TimeUnit.MILLISECONDS.toNanos(100L)))
                }
                if (closed) throw IOException("VC UDP channel closed")
                val seq = nextTxSeq
                nextTxSeq += 1
                val nowMs = System.currentTimeMillis()
                val initRto = (srttMs * 2.5).toLong().coerceIn(MIN_RTO_MS, 400L)
                unacked[seq] = OutChunk(seq, piece, nowMs, nowMs, initRto)
                rawPkt = packPacket(
                    pktType = PKT_DATA,
                    connId = connId,
                    seq = seq,
                    ack = recvAck,
                    sackMask = computeSackMaskLocked(),
                    payload = piece,
                )
            }
            rawPkt?.let { safeEmit(it) }
        }
    }

    fun read(dst: ByteArray, offset: Int = 0, maxLen: Int = dst.size, timeoutMs: Long = 1500L): Int {
        val deadlineNs = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(timeoutMs.coerceAtLeast(1L))
        lock.withLock {
            while (recvTail == recvHead) {
                if (eof || closed) return -1
                val remNs = deadlineNs - System.nanoTime()
                if (remNs <= 0L) throw SocketTimeoutException("VC UDP read timed out")
                cond.awaitNanos(minOf(remNs, TimeUnit.MILLISECONDS.toNanos(100L)))
            }
            val avail = recvTail - recvHead
            val take = minOf(avail, maxLen)
            System.arraycopy(recvBuf, recvHead, dst, offset, take)
            recvHead += take
            if (recvHead == recvTail) {
                recvHead = 0
                recvTail = 0
            }
            return take
        }
    }

    fun close() {
        running = false
        var finPkt: ByteArray? = null
        lock.withLock {
            if (!localFinSent) {
                localFinSent = true
                finPkt = packPacket(
                    pktType = PKT_FIN,
                    connId = connId,
                    seq = nextTxSeq,
                    ack = recvAck,
                    sackMask = computeSackMaskLocked(),
                )
            }
            closed = true
            eof = true
            cond.signalAll()
        }
        finPkt?.let { safeEmit(it) }
        try {
            datagramSocket.close()
        } catch (_: Exception) {
        }
        rxThread = null
        timerThread = null
    }

    companion object {
        const val VC_MAGIC_0: Byte = 'V'.code.toByte()
        const val VC_MAGIC_1: Byte = 'C'.code.toByte()
        const val VC_HEADER_SIZE = 20
        const val MAX_VC_PAYLOAD = 1060
        const val VC_SYN_MIN_LEN = 128
        const val VC_NONCE_LEN = 8
        const val VC_COOKIE_LEN = 16

        const val PKT_SYN = 0x01
        const val PKT_COOKIE = 0x02
        const val PKT_SYN_ACK = 0x03
        const val PKT_DATA = 0x04
        const val PKT_ACK = 0x05
        const val PKT_FIN = 0x06
        const val PKT_RST = 0x07

        const val FLAG_HAS_COOKIE = 0x01

        private const val WINDOW_SIZE = 32
        private const val RECV_BUF_CAP = 128 * 1024
        private const val MIN_RTO_MS = 80L
        private const val MAX_RTO_MS = 1000L
        private const val MAX_RETRIES = 18
        private const val IDLE_EXPIRE_MS = 25_000L

        fun packPacket(
            pktType: Int,
            connId: Int,
            flags: Int = 0,
            seq: Int = 0,
            ack: Int = 0,
            sackMask: Int = 0,
            payload: ByteArray = ByteArray(0),
        ): ByteArray {
            require(payload.size <= MAX_VC_PAYLOAD) { "VC payload exceeds MTU cap: ${payload.size}" }
            val out = ByteArray(VC_HEADER_SIZE + payload.size)
            val bb = ByteBuffer.wrap(out).order(ByteOrder.BIG_ENDIAN)
            bb.put(VC_MAGIC_0)
            bb.put(VC_MAGIC_1)
            bb.put((pktType and 0xFF).toByte())
            bb.put((flags and 0xFF).toByte())
            bb.putInt(connId)
            bb.putInt(seq)
            bb.putInt(ack)
            bb.putInt(sackMask)
            if (payload.isNotEmpty()) {
                bb.put(payload)
            }
            return out
        }

        fun parsePacket(data: ByteArray, length: Int = data.size): VcPacket? {
            if (length < VC_HEADER_SIZE || data[0] != VC_MAGIC_0 || data[1] != VC_MAGIC_1) return null
            val bb = ByteBuffer.wrap(data, 0, length).order(ByteOrder.BIG_ENDIAN)
            bb.position(2)
            val pktType = bb.get().toInt() and 0xFF
            val flags = bb.get().toInt() and 0xFF
            val connId = bb.int
            val seq = bb.int
            val ack = bb.int
            val sackMask = bb.int
            val plLen = length - VC_HEADER_SIZE
            if (plLen > MAX_VC_PAYLOAD) return null
            val payload = if (plLen > 0) data.copyOfRange(VC_HEADER_SIZE, length) else ByteArray(0)
            return VcPacket(pktType, flags, connId, seq, ack, sackMask, payload)
        }

        /**
         * Stage 1 probe: send a 128B padded `VC SYN` and wait for Desktop's 44B stateless `COOKIE`.
         * Returns null cleanly if UDP is unreachable (e.g. TCP-only FRP tunnel).
         */
        fun probeCookie(
            addr: InetAddress,
            port: Int,
            timeoutMs: Long = 1500L,
            boundNetwork: Network? = null,
            isRunning: () -> Boolean = { true },
        ): CookieProbeResult? {
            val ds = NetworkSocketDialer.createDatagramSocket(boundNetwork)
            try {
                ds.soTimeout = 100
                try {
                    ds.sendBufferSize = 2 * 1024 * 1024
                } catch (_: Exception) {
                }
                val rng = SecureRandom()
                var cid = rng.nextInt()
                if (cid == 0) cid = 1
                val nonce = ByteArray(VC_NONCE_LEN).also { rng.nextBytes(it) }
                val synPayload = ByteArray(VC_SYN_MIN_LEN - VC_HEADER_SIZE)
                System.arraycopy(nonce, 0, synPayload, 0, VC_NONCE_LEN)
                val syn1 = packPacket(PKT_SYN, cid, flags = 0, payload = synPayload)

                val recvBuf = ByteArray(512)
                val dp = DatagramPacket(recvBuf, recvBuf.size)
                val deadline = System.currentTimeMillis() + timeoutMs
                var nextSend = 0L

                while (isRunning() && System.currentTimeMillis() < deadline) {
                    val now = System.currentTimeMillis()
                    if (now >= nextSend) {
                        ds.send(DatagramPacket(syn1, syn1.size, addr, port))
                        nextSend = now + 200L
                    }
                    try {
                        dp.setData(recvBuf, 0, recvBuf.size)
                        ds.receive(dp)
                    } catch (_: SocketTimeoutException) {
                        continue
                    }
                    val pkt = parsePacket(recvBuf, dp.length) ?: continue
                    if (pkt.pktType == PKT_COOKIE &&
                        pkt.connId == cid &&
                        pkt.payload.size >= VC_NONCE_LEN + VC_COOKIE_LEN &&
                        pkt.payload.copyOfRange(0, VC_NONCE_LEN).contentEquals(nonce)
                    ) {
                        val cookie = pkt.payload.copyOfRange(VC_NONCE_LEN, VC_NONCE_LEN + VC_COOKIE_LEN)
                        return CookieProbeResult(ds, addr, port, cid, nonce, cookie)
                    }
                }
                ds.close()
                return null
            } catch (_: Exception) {
                try {
                    ds.close()
                } catch (_: Exception) {
                }
                return null
            }
        }

        /**
         * Stage 2: complete `SYN+COOKIE -> SYN_ACK` using a previously obtained `CookieProbeResult`.
         */
        fun completeHandshake(
            probe: CookieProbeResult,
            timeoutMs: Long = 3500L,
            isRunning: () -> Boolean = { true },
        ): UdpControlChannel {
            val ds = probe.socket
            try {
                ds.soTimeout = 100
                val payload = ByteArray(VC_NONCE_LEN + VC_COOKIE_LEN)
                System.arraycopy(probe.nonce, 0, payload, 0, VC_NONCE_LEN)
                System.arraycopy(probe.cookie, 0, payload, VC_NONCE_LEN, VC_COOKIE_LEN)
                val syn2 = packPacket(PKT_SYN, probe.connId, flags = FLAG_HAS_COOKIE, payload = payload)

                val recvBuf = ByteArray(512)
                val dp = DatagramPacket(recvBuf, recvBuf.size)
                val deadline = System.currentTimeMillis() + timeoutMs
                var nextSend = 0L

                while (isRunning() && System.currentTimeMillis() < deadline) {
                    val now = System.currentTimeMillis()
                    if (now >= nextSend) {
                        ds.send(DatagramPacket(syn2, syn2.size, probe.remoteAddr, probe.remotePort))
                        nextSend = now + 180L
                    }
                    try {
                        dp.setData(recvBuf, 0, recvBuf.size)
                        ds.receive(dp)
                    } catch (_: SocketTimeoutException) {
                        continue
                    }
                    val pkt = parsePacket(recvBuf, dp.length) ?: continue
                    if (pkt.connId != probe.connId) continue
                    if (pkt.pktType == PKT_SYN_ACK) {
                        val ch = UdpControlChannel(ds, probe.remoteAddr, probe.remotePort, probe.connId)
                        ch.startBackgroundLoops()
                        return ch
                    }
                    if (pkt.pktType == PKT_RST) {
                        throw IOException("VC UDP connection rejected (RST)")
                    }
                }
                throw SocketTimeoutException("VC UDP SYN_ACK timed out")
            } catch (e: Exception) {
                probe.closeQuietly()
                throw e
            }
        }

        fun connect(
            addr: InetAddress,
            port: Int,
            timeoutMs: Long = 5000L,
            boundNetwork: Network? = null,
            isRunning: () -> Boolean = { true },
        ): UdpControlChannel {
            val probe = probeCookie(addr, port, timeoutMs = minOf(timeoutMs, 2500L), boundNetwork = boundNetwork, isRunning = isRunning)
                ?: throw SocketTimeoutException("VC UDP COOKIE timed out")
            return completeHandshake(probe, timeoutMs = timeoutMs, isRunning = isRunning)
        }
    }
}

/**
 * Conscrypt TLS 1.3 mTLS byte stream driven via `SSLEngine` over `UdpControlChannel` (`VC`).
 */
class ConscryptTlsEngineChannel(
    private val transport: UdpControlChannel,
    host: String,
    port: Int,
    sslContext: SSLContext,
) {
    val engine: SSLEngine = ConscryptBootstrap.createTls13MtlsEngine(host, port, sslContext)

    private val writeLock = Any()
    private val readLock = Any()
    private var netIn = ByteBuffer.allocate(32 * 1024)
    private var appIn = ByteBuffer.allocate(32 * 1024)
    private var netOut = ByteBuffer.allocate(32 * 1024)
    private val plainQueue = ByteArray(64 * 1024)
    private var plainHead = 0
    private var plainTail = 0
    private val emptyApp = ByteBuffer.allocate(0)

    fun handshake(timeoutMs: Long = 10_000L) {
        val deadline = System.currentTimeMillis() + timeoutMs
        engine.beginHandshake()
        var hs = engine.handshakeStatus
        val tmpRead = ByteArray(4096)

        while (hs != SSLEngineResult.HandshakeStatus.FINISHED &&
            hs != SSLEngineResult.HandshakeStatus.NOT_HANDSHAKING
        ) {
            val rem = deadline - System.currentTimeMillis()
            if (rem <= 0L) {
                throw SocketTimeoutException("TLS 1.3 mTLS handshake over VC UDP timed out")
            }
            when (hs) {
                SSLEngineResult.HandshakeStatus.NEED_TASK -> {
                    while (true) {
                        val task = engine.delegatedTask ?: break
                        task.run()
                    }
                    hs = engine.handshakeStatus
                }
                SSLEngineResult.HandshakeStatus.NEED_WRAP -> {
                    netOut.clear()
                    val res = engine.wrap(emptyApp, netOut)
                    when (res.status) {
                        SSLEngineResult.Status.OK -> {
                            netOut.flip()
                            if (netOut.hasRemaining()) {
                                val bytes = ByteArray(netOut.remaining())
                                netOut.get(bytes)
                                transport.writeAll(bytes, timeoutMs = rem)
                            }
                            hs = res.handshakeStatus
                        }
                        SSLEngineResult.Status.BUFFER_OVERFLOW -> {
                            netOut = ByteBuffer.allocate(netOut.capacity() * 2)
                        }
                        SSLEngineResult.Status.CLOSED -> {
                            throw SSLHandshakeException("TLS engine closed during wrap")
                        }
                        else -> hs = res.handshakeStatus
                    }
                }
                SSLEngineResult.HandshakeStatus.NEED_UNWRAP -> {
                    netIn.flip()
                    appIn.clear()
                    val res = engine.unwrap(netIn, appIn)
                    netIn.compact()
                    appIn.flip()
                    if (appIn.hasRemaining()) {
                        enqueuePlain(appIn)
                    }
                    when (res.status) {
                        SSLEngineResult.Status.OK -> {
                            hs = res.handshakeStatus
                        }
                        SSLEngineResult.Status.BUFFER_OVERFLOW -> {
                            appIn = ByteBuffer.allocate(appIn.capacity() * 2)
                        }
                        SSLEngineResult.Status.BUFFER_UNDERFLOW -> {
                            val n = try {
                                transport.read(tmpRead, 0, tmpRead.size, timeoutMs = minOf(rem, 500L))
                            } catch (_: SocketTimeoutException) {
                                continue
                            }
                            if (n == -1) {
                                throw EOFException("Peer closed VC UDP channel during TLS handshake")
                            }
                            ensureNetInCapacity(n)
                            netIn.put(tmpRead, 0, n)
                        }
                        SSLEngineResult.Status.CLOSED -> {
                            throw SSLHandshakeException("TLS engine closed during unwrap")
                        }
                    }
                }
                else -> break
            }
        }
        if (engine.session.protocol != "TLSv1.3") {
            throw SSLHandshakeException("Expected TLSv1.3 over VC UDP, got ${engine.session.protocol}")
        }
    }

    fun writeAll(data: ByteArray, offset: Int = 0, length: Int = data.size, timeoutMs: Long = 10_000L) {
        if (length <= 0) return
        synchronized(writeLock) {
            val src = ByteBuffer.wrap(data, offset, length)
            while (src.hasRemaining()) {
                netOut.clear()
                val res = engine.wrap(src, netOut)
                when (res.status) {
                    SSLEngineResult.Status.OK -> {
                        netOut.flip()
                        if (netOut.hasRemaining()) {
                            val cipher = ByteArray(netOut.remaining())
                            netOut.get(cipher)
                            transport.writeAll(cipher, timeoutMs = timeoutMs)
                        }
                    }
                    SSLEngineResult.Status.BUFFER_OVERFLOW -> {
                        netOut = ByteBuffer.allocate(netOut.capacity() * 2)
                    }
                    SSLEngineResult.Status.CLOSED -> throw IOException("TLS engine closed")
                    else -> {}
                }
            }
        }
    }

    fun read(dst: ByteArray, offset: Int = 0, maxLen: Int = dst.size, timeoutMs: Long = 1500L): Int {
        synchronized(readLock) {
            if (plainTail > plainHead) {
                return drainPlain(dst, offset, maxLen)
            }
            val deadline = System.currentTimeMillis() + timeoutMs.coerceAtLeast(1L)
            val tmpRead = ByteArray(4096)
            while (plainTail == plainHead) {
                // First attempt to unwrap any already-buffered TLS records in netIn
                if (netIn.position() > 0) {
                    netIn.flip()
                    appIn.clear()
                    val res = engine.unwrap(netIn, appIn)
                    netIn.compact()
                    appIn.flip()
                    if (appIn.hasRemaining()) {
                        enqueuePlain(appIn)
                        return drainPlain(dst, offset, maxLen)
                    }
                    if (res.handshakeStatus == SSLEngineResult.HandshakeStatus.NEED_TASK) {
                        while (true) {
                            val task = engine.delegatedTask ?: break
                            task.run()
                        }
                    } else if (res.handshakeStatus == SSLEngineResult.HandshakeStatus.NEED_WRAP) {
                        flushPendingWrap()
                    }
                    when (res.status) {
                        SSLEngineResult.Status.OK -> {
                            // E.g. TLS 1.3 NewSessionTicket consumed -> continue loop
                            continue
                        }
                        SSLEngineResult.Status.BUFFER_OVERFLOW -> {
                            appIn = ByteBuffer.allocate(appIn.capacity() * 2)
                            continue
                        }
                        SSLEngineResult.Status.CLOSED -> return -1
                        SSLEngineResult.Status.BUFFER_UNDERFLOW -> {}
                    }
                }
                val rem = deadline - System.currentTimeMillis()
                if (rem <= 0L) throw SocketTimeoutException("TLS over VC UDP read timed out")
                val n = try {
                    transport.read(tmpRead, 0, tmpRead.size, timeoutMs = minOf(rem, 500L))
                } catch (_: SocketTimeoutException) {
                    continue
                }
                if (n == -1) return -1
                ensureNetInCapacity(n)
                netIn.put(tmpRead, 0, n)
            }
            return drainPlain(dst, offset, maxLen)
        }
    }

    private fun flushPendingWrap() {
        synchronized(writeLock) {
            netOut.clear()
            val res = engine.wrap(emptyApp, netOut)
            if (res.status == SSLEngineResult.Status.OK) {
                netOut.flip()
                if (netOut.hasRemaining()) {
                    val bytes = ByteArray(netOut.remaining())
                    netOut.get(bytes)
                    try {
                        transport.writeAll(bytes, timeoutMs = 1000L)
                    } catch (_: Exception) {
                    }
                }
            }
        }
    }

    private fun ensureNetInCapacity(extra: Int) {
        if (netIn.remaining() >= extra) return
        val grown = ByteBuffer.allocate(maxOf(netIn.capacity() * 2, netIn.position() + extra))
        netIn.flip()
        grown.put(netIn)
        netIn = grown
    }

    private fun enqueuePlain(src: ByteBuffer) {
        val n = src.remaining()
        if (n <= 0) return
        if (plainQueue.size - plainTail < n) {
            val cur = plainTail - plainHead
            if (plainHead > 0) {
                System.arraycopy(plainQueue, plainHead, plainQueue, 0, cur)
                plainHead = 0
                plainTail = cur
            }
        }
        val toCopy = minOf(n, plainQueue.size - plainTail)
        src.get(plainQueue, plainTail, toCopy)
        plainTail += toCopy
    }

    private fun drainPlain(dst: ByteArray, offset: Int, maxLen: Int): Int {
        val take = minOf(plainTail - plainHead, maxLen)
        System.arraycopy(plainQueue, plainHead, dst, offset, take)
        plainHead += take
        if (plainHead == plainTail) {
            plainHead = 0
            plainTail = 0
        }
        return take
    }

    fun close() {
        try {
            synchronized(writeLock) {
                engine.closeOutbound()
                netOut.clear()
                engine.wrap(emptyApp, netOut)
                netOut.flip()
                if (netOut.hasRemaining()) {
                    val bytes = ByteArray(netOut.remaining())
                    netOut.get(bytes)
                    transport.writeAll(bytes, timeoutMs = 300L)
                }
            }
        } catch (_: Exception) {
        }
        transport.close()
    }
}
