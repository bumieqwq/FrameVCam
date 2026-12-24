package com.vcam.android.data

import android.content.Context

class PrefsRepository(context: Context) {
    private val prefs = context.getSharedPreferences("vcam_prefs", Context.MODE_PRIVATE)

    var host: String
        get() = prefs.getString("host", "") ?: ""
        set(value) = prefs.edit().putString("host", value.trim()).apply()

    var port: Int
        get() = prefs.getInt("port", 9000)
        set(value) = prefs.edit().putInt("port", value).apply()

    var streamWidth: Int
        get() = prefs.getInt("stream_width", 1920)
        set(value) = prefs.edit().putInt("stream_width", value).apply()

    var streamHeight: Int
        get() = prefs.getInt("stream_height", 1080)
        set(value) = prefs.edit().putInt("stream_height", value).apply()

    var streamFps: Int
        get() = prefs.getInt("stream_fps", 30)
        set(value) = prefs.edit().putInt("stream_fps", value).apply()

    var streamBitrateKbps: Int
        get() = prefs.getInt("stream_bitrate_kbps", 6000)
        set(value) = prefs.edit().putInt("stream_bitrate_kbps", value).apply()

    var useBackCamera: Boolean
        get() = prefs.getBoolean("use_back_camera", true)
        set(value) = prefs.edit().putBoolean("use_back_camera", value).apply()

    var rotationMode: String
        get() = prefs.getString("rotation_mode", "auto") ?: "auto"
        set(value) = prefs.edit().putString("rotation_mode", if (value == "manual") "manual" else "auto").apply()

    var manualRotationDeg: Int
        get() = prefs.getInt("manual_rotation_deg", 0)
        set(value) = prefs.edit().putInt("manual_rotation_deg", ((value % 360) + 360) % 360).apply()

    /** In manual rotation mode, lets user opt in/out of rotating UI controls & drawer with phone tilt. */
    var manualUiRotate: Boolean
        get() = prefs.getBoolean("manual_ui_rotate", false)
        set(value) = prefs.edit().putBoolean("manual_ui_rotate", value).apply()

    var minimapXFrac: Float
        get() = prefs.getFloat("minimap_x_frac", -1f)
        set(value) = prefs.edit().putFloat("minimap_x_frac", value).apply()

    var minimapYFrac: Float
        get() = prefs.getFloat("minimap_y_frac", -1f)
        set(value) = prefs.edit().putFloat("minimap_y_frac", value).apply()

    var transportMode: String
        get() = prefs.getString("transport_mode", "auto") ?: "auto"
        set(value) = prefs.edit().putString(
            "transport_mode",
            if (value in listOf("auto", "udp", "tcp")) value else "auto",
        ).apply()

    var bitrateMode: String
        get() = prefs.getString("bitrate_mode", "auto") ?: "auto"
        set(value) = prefs.edit().putString(
            "bitrate_mode",
            if (value == "manual") "manual" else "auto",
        ).apply()

    var codecMode: String
        get() = prefs.getString("codec_mode", "auto") ?: "auto"
        set(value) = prefs.edit().putString(
            "codec_mode",
            if (value == "manual") "manual" else "auto",
        ).apply()

    var preferredCodec: String
        get() = prefs.getString("preferred_codec", "h264") ?: "h264"
        set(value) = prefs.edit().putString(
            "preferred_codec",
            if (value in listOf("h264", "hevc", "av1")) value else "h264",
        ).apply()
}
