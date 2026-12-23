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

    var resolutionIndex: Int
        get() = prefs.getInt("resolution_index", 0)
        set(value) = prefs.edit().putInt("resolution_index", value).apply()

    var fpsIndex: Int
        get() = prefs.getInt("fps_index", 0)
        set(value) = prefs.edit().putInt("fps_index", value).apply()

    var bitrateIndex: Int
        get() = prefs.getInt("bitrate_index", 0)
        set(value) = prefs.edit().putInt("bitrate_index", value).apply()

    var useBackCamera: Boolean
        get() = prefs.getBoolean("use_back_camera", true)
        set(value) = prefs.edit().putBoolean("use_back_camera", value).apply()

    var streamRotationOffset: Int
        get() = prefs.getInt("stream_rotation_offset", 0)
        set(value) = prefs.edit().putInt("stream_rotation_offset", value).apply()
}
