package com.vcam.android.camera

import android.content.Context
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.atan2
import kotlin.math.hypot

/**
 * Direct Gravity/Accelerometer physical orientation tracker (replaces AOSP OrientationEventListener).
 *
 * Advantages over OrientationEventListener:
 * 1. Works 100% reliably even when Android Screen Rotation Lock is enabled.
 * 2. Works down to ~13 deg from flat (desk/tripod/overhead shooting), avoiding AOSP's harsh 63 deg cutoff.
 * 3. Fires immediately on launch/resume (~60ms SENSOR_DELAY_UI) with EMA low-pass filtering and clean hysteresis.
 */
class DeviceOrientationTracker(
    context: Context,
    private val onOrientationChanged: (deviceTiltDeg: Int) -> Unit,
) : SensorEventListener {

    private val sensorManager = context.getSystemService(Context.SENSOR_SERVICE) as SensorManager
    // Use TYPE_ACCELEROMETER directly with our own EMA filter rather than AOSP's fused TYPE_GRAVITY,
    // which trusts the gyroscope heavily and lags 2-4s during slow tilts or simulated/static changes.
    private val orientationSensor: Sensor? =
        sensorManager.getDefaultSensor(Sensor.TYPE_ACCELEROMETER)
            ?: sensorManager.getDefaultSensor(Sensor.TYPE_GRAVITY)

    private var currentTilt = 0
    private var filteredGx = 0f
    private var filteredGy = 9.8f
    private var hasFilterInit = false
    private var registered = false

    val deviceTiltDeg: Int
        get() = currentTilt

    fun enable() {
        if (registered || orientationSensor == null) return
        hasFilterInit = false
        sensorManager.registerListener(this, orientationSensor, SensorManager.SENSOR_DELAY_UI)
        registered = true
    }

    fun disable() {
        if (!registered) return
        sensorManager.unregisterListener(this)
        registered = false
    }

    override fun onSensorChanged(event: SensorEvent) {
        if (event.values.size < 2) return
        val gx = event.values[0]
        val gy = event.values[1]

        if (!hasFilterInit) {
            filteredGx = gx
            filteredGy = gy
            hasFilterInit = true
        } else {
            val alpha = 0.28f
            filteredGx += alpha * (gx - filteredGx)
            filteredGy += alpha * (gy - filteredGy)
        }

        val next = computeBucketFromGravity(filteredGx, filteredGy, currentTilt) ?: return
        if (next != currentTilt) {
            currentTilt = next
            onOrientationChanged(next)
        }
    }

    override fun onAccuracyChanged(sensor: Sensor?, accuracy: Int) {}

    companion object {
        private const val HYSTERESIS_DEG = 8
        private const val MIN_PLANE_GRAVITY_MS2 = 2.2f // ~13 deg from completely flat

        /**
         * Computes quantized physical tilt (0/90/180/270) directly from (gx, gy) gravity vector.
         * Returns null when the device is nearly completely flat (< 2.2 m/s^2 in XY plane).
         */
        fun computeBucketFromGravity(gx: Float, gy: Float, previousBucket: Int): Int? {
            if (hypot(gx.toDouble(), gy.toDouble()) < MIN_PLANE_GRAVITY_MS2) {
                return null
            }
            val rawDeg = ((atan2(-gx.toDouble(), gy.toDouble()) * 180.0 / PI) % 360.0 + 360.0) % 360.0
            return quantizeWithHysteresis(rawDeg.toInt(), previousBucket)
        }

        /**
         * Quantizes raw 0..359 clockwise phone tilt to 0/90/180/270 with +/-8 deg hysteresis around 45 deg boundaries.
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
            val d = abs(a - b) % 360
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
         * Computes UI rotation angle in portrait-locked Activity so controls stay upright when tilting the phone.
         */
        fun computeUiIconRotation(deviceTiltDeg: Int): Float {
            return ((360 - deviceTiltDeg) % 360).toFloat()
        }
    }
}
