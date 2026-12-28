package com.vcam.android.security

import java.io.File

/**
 * Persistent trusted Desktop fingerprint registry (`host:port=server_spki_hex`).
 * Zero `org.json` dependency so Android runtime and JVM unit tests behave identically.
 * Detects unexpected server certificate changes on subsequent connections as a MITM alert.
 */
class TrustedHostStore(private val storageFile: File) {

    private val lock = Any()
    private val map = linkedMapOf<String, String>()

    init {
        load()
    }

    private fun normalizeKey(host: String, port: Int): String {
        val clean = host.trim().lowercase().removePrefix("[").removeSuffix("]")
        return "$clean:$port"
    }

    private fun load() {
        synchronized(lock) {
            map.clear()
            if (!storageFile.isFile) return
            try {
                for (rawLine in storageFile.readLines(Charsets.UTF_8)) {
                    val line = rawLine.trim()
                    if (line.isEmpty() || line.startsWith("#")) continue
                    val eq = line.lastIndexOf('=')
                    if (eq <= 0 || eq >= line.length - 1) continue
                    val k = line.substring(0, eq).trim()
                    val v = line.substring(eq + 1).trim().lowercase()
                    if (k.isNotEmpty() && v.length == 64 && v.all { it in '0'..'9' || it in 'a'..'f' }) {
                        map[k] = v
                    }
                }
            } catch (_: Exception) {
            }
        }
    }

    private fun saveLocked() {
        try {
            storageFile.parentFile?.mkdirs()
            val sb = StringBuilder()
            for ((k, v) in map) {
                sb.append(k).append('=').append(v).append('\n')
            }
            storageFile.writeText(sb.toString(), Charsets.UTF_8)
        } catch (_: Exception) {
        }
    }

    fun getPinnedFingerprint(host: String, port: Int): String? {
        synchronized(lock) {
            return map[normalizeKey(host, port)]
        }
    }

    fun isFingerprintTrusted(spkiHex: String): Boolean {
        val norm = spkiHex.trim().lowercase()
        synchronized(lock) {
            return norm.length == 64 && map.values.any { it == norm }
        }
    }

    fun trustHost(host: String, port: Int, spkiHex: String) {
        val norm = spkiHex.trim().lowercase()
        if (norm.length != 64) return
        synchronized(lock) {
            map[normalizeKey(host, port)] = norm
            saveLocked()
        }
    }

    fun forgetHost(host: String, port: Int) {
        synchronized(lock) {
            if (map.remove(normalizeKey(host, port)) != null) {
                saveLocked()
            }
        }
    }

    fun clearAll() {
        synchronized(lock) {
            map.clear()
            saveLocked()
        }
    }
}
