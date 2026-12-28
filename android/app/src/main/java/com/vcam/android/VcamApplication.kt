package com.vcam.android

import android.app.Application
import com.vcam.android.security.ConscryptBootstrap

class VcamApplication : Application() {
    override fun onCreate() {
        super.onCreate()
        ConscryptBootstrap.ensureInstalled()
    }
}
