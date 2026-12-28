package com.vcam.android.security

import java.io.File

/**
 * Runtime CPU hardware AES acceleration probe (ARMv8 Crypto Extensions / x86 AES-NI).
 * Devices without `aes` + `pmull`/`pclmulqdq` (older 32-bit ARMv7 or budget Cortex-A53)
 * cleanly advertise `hwAes = false` so the session auto-negotiates BoringSSL assembly ChaCha20-Poly1305.
 */
object HardwareCryptoProbe {

    fun parseCpuInfoHasHwAes(cpuInfoText: String, primaryAbi: String = "arm64-v8a"): Boolean {
        val abiLow = primaryAbi.lowercase()
        // 32-bit ARMv7 lacks ARMv8 AES/PMULL instructions
        if (abiLow.startsWith("armeabi")) {
            return false
        }
        var hasAes = false
        var hasMul = false
        for (rawLine in cpuInfoText.lineSequence()) {
            val line = rawLine.trim()
            val sep = line.indexOf(':')
            if (sep <= 0) continue
            val key = line.substring(0, sep).trim().lowercase()
            if (key != "features" && key != "flags") continue
            val tokens = line.substring(sep + 1).lowercase().split(Regex("\\s+")).toSet()
            if ("aes" in tokens) hasAes = true
            if ("pmull" in tokens || "pclmulqdq" in tokens) hasMul = true
            if (hasAes && hasMul) return true
        }
        return false
    }

    fun hasHardwareAes(): Boolean {
        val primaryAbi = try {
            android.os.Build.SUPPORTED_ABIS?.firstOrNull().orEmpty()
        } catch (_: Throwable) {
            System.getProperty("os.arch").orEmpty()
        }
        return try {
            val file = File("/proc/cpuinfo")
            if (file.isFile && file.canRead()) {
                parseCpuInfoHasHwAes(file.readText(), primaryAbi)
            } else {
                // Non-Linux JVM host or restricted sandbox: default conservative false unless x86_64/arm64 confirmed
                false
            }
        } catch (_: Throwable) {
            false
        }
    }
}
