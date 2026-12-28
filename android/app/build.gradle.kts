plugins {
    id("com.android.application")
}

android {
    namespace = "com.vcam.android"
    compileSdk = 36

    defaultConfig {
        applicationId = "com.vcam.android"
        minSdk = 24
        targetSdk = 35
        versionCode = 25
        versionName = "0.14.0"
        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    buildFeatures {
        viewBinding = true
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("com.google.android.material:material:1.12.0")
    implementation("androidx.constraintlayout:constraintlayout:2.2.0")

    // Offline QR code scanner (no Google Play Services required)
    implementation("com.journeyapps:zxing-android-embedded:4.3.0")
    implementation("com.google.zxing:core:3.5.3")

    // Google Conscrypt (Apache-2.0): unified TLS 1.3 mTLS, RFC 5705 EKM & BoringSSL AES/ChaCha20 on API 24+
    implementation("org.conscrypt:conscrypt-android:2.10.0")

    testImplementation("junit:junit:4.13.2")
    testImplementation("org.conscrypt:conscrypt-openjdk-uber:2.10.0")
}
