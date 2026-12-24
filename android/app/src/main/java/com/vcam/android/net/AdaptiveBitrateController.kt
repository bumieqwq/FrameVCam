package com.vcam.android.net

import kotlin.math.roundToInt

/**
 * Pure-Kotlin AIMD (Additive Increase / Multiplicative Decrease) adaptive bitrate controller.
 * Driven by live link RTT (ms), sliding drop/loss rate (%), and sender queue occupancy.
 * Produces smooth runtime kbps targets for MediaCodec PARAMETER_KEY_VIDEO_BITRATE without restarting.
 */
class AdaptiveBitrateController(
    minBitrateKbps: Int = 800,
    maxBitrateKbps: Int = 6000,
    initialBitrateKbps: Int = maxBitrateKbps,
) {
    var minBitrateKbps: Int = minBitrateKbps.coerceAtLeast(500)
        private set
    var maxBitrateKbps: Int = maxBitrateKbps.coerceAtLeast(this.minBitrateKbps)
        private set
    var currentBitrateKbps: Int = initialBitrateKbps.coerceIn(this.minBitrateKbps, this.maxBitrateKbps)
        private set

    private var healthyTicks = 0
    private var lastAdjustMs = 0L

    fun configureBounds(minKbps: Int, maxKbps: Int, resetCurrent: Boolean = false) {
        minBitrateKbps = minKbps.coerceAtLeast(500)
        maxBitrateKbps = maxKbps.coerceAtLeast(minBitrateKbps)
        currentBitrateKbps = if (resetCurrent) {
            maxBitrateKbps
        } else {
            currentBitrateKbps.coerceIn(minBitrateKbps, maxBitrateKbps)
        }
        healthyTicks = 0
    }

    /**
     * Evaluates current network telemetry and returns a new target bitrate (kbps) if an adjustment
     * should be applied to MediaCodec, or null when no change is needed.
     */
    fun onMetrics(
        rttMs: Int,
        lossPct: Double,
        queueFillRatio: Double,
        nowMs: Long,
    ): Int? {
        if (lastAdjustMs > 0L && nowMs - lastAdjustMs < 1500L) {
            return null
        }

        val severeCongestion = lossPct >= 5.0 || rttMs > 160 || queueFillRatio >= 0.75
        val mildCongestion = lossPct >= 2.0 || rttMs > 95 || queueFillRatio >= 0.50

        if (severeCongestion || mildCongestion) {
            healthyTicks = 0
            val factor = if (severeCongestion) 0.65 else 0.80
            val next = ((currentBitrateKbps * factor).roundToInt() / 100 * 100)
                .coerceIn(minBitrateKbps, maxBitrateKbps)
            lastAdjustMs = nowMs
            if (next != currentBitrateKbps) {
                currentBitrateKbps = next
                return next
            }
            return null
        }

        val healthy = (rttMs < 0 || rttMs <= 48) && lossPct < 0.5 && queueFillRatio < 0.25
        if (healthy && currentBitrateKbps < maxBitrateKbps) {
            healthyTicks += 1
            if (healthyTicks >= 2) {
                healthyTicks = 0
                val maxStep = (maxBitrateKbps / 8).coerceAtLeast(1200)
                val step = ((maxBitrateKbps - minBitrateKbps) * 0.12).roundToInt().coerceIn(300, maxStep)
                val next = ((currentBitrateKbps + step) / 100 * 100).coerceAtMost(maxBitrateKbps)
                lastAdjustMs = nowMs
                if (next != currentBitrateKbps) {
                    currentBitrateKbps = next
                    return next
                }
            }
        } else {
            healthyTicks = 0
        }
        return null
    }
}
