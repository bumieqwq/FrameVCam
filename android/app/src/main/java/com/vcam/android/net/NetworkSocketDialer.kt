package com.vcam.android.net

import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import java.io.IOException
import java.net.DatagramSocket
import java.net.Inet4Address
import java.net.Inet6Address
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Socket

/**
 * Multi-network / split-tunnel VPN socket dialer for Android.
 *
 * Primary path uses standard OS routing (zero regression on LAN, USB adb reverse, and global VPNs).
 * When a private/CGNAT/ULA tunnel address fails over the default network (e.g. cellular default while
 * a bypassable VPN or no-Internet LAN Wi-Fi carries the target subnet), automatically matches the
 * longest-prefix active VPN/Wi-Fi `Network` via `ConnectivityManager` and binds both TCP and UDP
 * sockets to that exact network.
 */
object NetworkSocketDialer {
    data class RouteCandidate(
        val id: Int,
        val destination: InetAddress,
        val prefixLength: Int,
        val isVpn: Boolean,
        val isWifiOrEthernet: Boolean,
    )

    data class TcpDialResult(
        val socket: Socket,
        val boundNetwork: Network?,
        val connectElapsedMs: Long,
    )

    fun isPrivateOrTunnelAddress(addr: InetAddress): Boolean {
        if (addr.isLoopbackAddress || addr.isLinkLocalAddress || addr.isAnyLocalAddress) {
            return false
        }
        val b = addr.address
        if (addr is Inet4Address && b.size == 4) {
            val b0 = b[0].toInt() and 0xFF
            val b1 = b[1].toInt() and 0xFF
            if (b0 == 10) return true // RFC 1918 10/8 (EasyTier / ZeroTier / LAN)
            if (b0 == 172 && b1 in 16..31) return true // RFC 1918 172.16/12
            if (b0 == 192 && b1 == 168) return true // RFC 1918 192.168/16
            if (b0 == 100 && b1 in 64..127) return true // RFC 6598 CGNAT 100.64/10 (Tailscale)
            return false
        }
        if (addr is Inet6Address && b.size == 16) {
            val b0 = b[0].toInt() and 0xFF
            return (b0 and 0xFE) == 0xFC // RFC 4193 ULA fc00::/7 (Tailscale / ZeroTier / WireGuard IPv6)
        }
        return false
    }

    internal fun matchesPrefix(target: ByteArray, prefix: ByteArray, prefixLength: Int): Boolean {
        if (target.size != prefix.size) return false
        val maxBits = target.size * 8
        if (prefixLength <= 0 || prefixLength > maxBits) return false
        val fullBytes = prefixLength / 8
        for (i in 0 until fullBytes) {
            if (target[i] != prefix[i]) return false
        }
        val remBits = prefixLength % 8
        if (remBits > 0) {
            val mask = (0xFF shl (8 - remBits)) and 0xFF
            if ((target[fullBytes].toInt() and mask) != (prefix[fullBytes].toInt() and mask)) {
                return false
            }
        }
        return true
    }

    /**
     * Pick the best explicit non-default route matching `target` (longest prefix first, then VPN > Wi-Fi/Eth).
     */
    internal fun selectBestRouteCandidate(
        target: InetAddress,
        candidates: List<RouteCandidate>,
    ): Int? {
        val targetBytes = target.address
        var best: RouteCandidate? = null
        for (cand in candidates) {
            if (cand.prefixLength <= 0) continue // Skip 0.0.0.0/0 & ::/0 default routes
            if (!cand.isVpn && !cand.isWifiOrEthernet) continue
            if (!matchesPrefix(targetBytes, cand.destination.address, cand.prefixLength)) continue
            val prev = best
            if (prev == null ||
                cand.prefixLength > prev.prefixLength ||
                (cand.prefixLength == prev.prefixLength && cand.isVpn && !prev.isVpn)
            ) {
                best = cand
            }
        }
        return best?.id
    }

    fun findBestNetworkForAddress(
        cm: ConnectivityManager?,
        target: InetAddress,
    ): Network? {
        if (cm == null || !isPrivateOrTunnelAddress(target)) return null
        return try {
            @Suppress("DEPRECATION")
            val networks = cm.allNetworks ?: return null
            val candidates = ArrayList<RouteCandidate>()
            for (idx in networks.indices) {
                val net = networks[idx]
                val caps = cm.getNetworkCapabilities(net) ?: continue
                val isVpn = caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN)
                val isWifiOrEth = caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) ||
                    caps.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET)
                if (!isVpn && !isWifiOrEth) continue
                val lp = cm.getLinkProperties(net) ?: continue
                for (route in lp.routes) {
                    val dest = route.destination ?: continue
                    val addr = dest.address ?: continue
                    val pLen = dest.prefixLength
                    if (pLen > 0) {
                        candidates.add(RouteCandidate(idx, addr, pLen, isVpn, isWifiOrEth))
                    }
                }
            }
            val bestIdx = selectBestRouteCandidate(target, candidates) ?: return null
            networks[bestIdx]
        } catch (_: Throwable) {
            null
        }
    }

    fun createDatagramSocket(boundNetwork: Network?): DatagramSocket {
        val ds = DatagramSocket()
        if (boundNetwork != null) {
            try {
                boundNetwork.bindSocket(ds)
            } catch (_: Exception) {
            }
        }
        return ds
    }

    fun dialTcpWithFallback(
        orderedAddrs: List<InetAddress>,
        port: Int,
        totalTimeoutMs: Int,
        connectivityManager: ConnectivityManager?,
        isRunning: () -> Boolean,
    ): TcpDialResult {
        val perAttemptMs = maxOf(2500, totalTimeoutMs / maxOf(1, orderedAddrs.size))
        var lastError: Exception? = null

        for (addr in orderedAddrs) {
            if (!isRunning()) throw IOException("Cancelled")
            val startMs = System.currentTimeMillis()
            val s = Socket()
            try {
                s.connect(InetSocketAddress(addr, port), perAttemptMs)
                return TcpDialResult(s, null, System.currentTimeMillis() - startMs)
            } catch (e: Exception) {
                try {
                    s.close()
                } catch (_: Exception) {
                }
                lastError = e
            }

            // Fallback: if private/tunnel IP failed via default route (e.g. cellular default + split VPN/LAN Wi-Fi),
            // explicitly bind to the active VPN/Wi-Fi Network matching this subnet.
            val matchedNet = findBestNetworkForAddress(connectivityManager, addr)
            if (matchedNet != null && isRunning()) {
                val startFb = System.currentTimeMillis()
                val s2 = Socket()
                try {
                    matchedNet.bindSocket(s2)
                    s2.connect(InetSocketAddress(addr, port), perAttemptMs)
                    return TcpDialResult(s2, matchedNet, System.currentTimeMillis() - startFb)
                } catch (e2: Exception) {
                    try {
                        s2.close()
                    } catch (_: Exception) {
                    }
                    lastError = e2
                }
            }
        }
        throw lastError ?: IOException("Unable to connect on port $port")
    }
}
