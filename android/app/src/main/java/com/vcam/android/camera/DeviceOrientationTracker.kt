package com.vcam.android.camera

import android.content.Context
import android.view.OrientationEventListener

/**
 * Hysteresis-stabilized physical orientation tracker (0, 90, 180, 270 degrees)
 * used to smoothly rotate UI controls and optionally auto-sync stream rotation to PC.
 */
class DeviceOrientationTracker(
    context: Context,
    private val onOrientationChanged: (deviceTiltDeg: Int) -> Unit,
) {
    private var currentTilt = 0
    private val listener = object : OrientationEventListener(context) {
        override fun onOrientationChanged(orientation: Int) {
            if (orientation == ORIENTATION_UNKNOWN) return
            val next = quantizeWithHysteresis(orientation, currentTilt)
            if (next != currentTilt) {
                currentTilt = next
                onOrientationChanged(next)
            }
        }
    }

    val deviceTiltDeg: Int
        get() = currentTilt

    fun enable() {
        if (listener.canDetectOrientation()) {
            listener.enable()
        }
    }

    fun disable() {
        listener.disable()
    }

    companion object {
        private const val HYSTERESIS_DEG = 15

        /**
         * Quantizes raw 0..359 clockwise phone tilt to 0/90/180/270 with +/-15 deg hysteresis around 45 deg boundaries.
         */
        fun quantizeWithHysteresis(rawDeg: Int, previousBucket: Int): Int {
            val norm = ((rawDeg % 360) + 360) % 360
            val diff = angularDistance(norm, previousBucket)
            if (diff < 45 + HYSTERESIS_DEG) {
                return previousBucket
            }
            return when {
                norm >= 315 || norm < 45 -> 0
                norm in 45 until 135 -> 90
                norm in 135 until 225 -> 180
                else -> 270
            }
        }

        private fun angularDistance(a: Int, b: Int): Int {
            val d = kotlin.math.abs(a - b) % 360
            return if (d > 180) 360 - d else d
        }

        /**
         * Computes clockwise rotation needed on PC so the sensor-native landscape H.264 stream appears upright.
         */
        fun computeAutoStreamRotation(sensorOrientation: Int, deviceTiltDeg: Int, isFrontCamera: Boolean): Int {
            return if (isFrontCamera) {
                ((sensorOrientation - deviceTiltDeg) % 360 + 360) % 360
            } else {
                ((sensorOrientation + deviceTiltDeg) % 360 + 360) % 360
            }
        }

        /**
         * Computes UI icon rotation angle in portrait-locked Activity so icons stay upright when tilting the phone.
         */
        fun computeUiIconRotation(deviceTiltDeg: Int): Float {
            return ((360 - deviceTiltDeg) % 360).toFloat()
        }
    }
}
