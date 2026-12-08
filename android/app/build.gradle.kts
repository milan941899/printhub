plugins {
    id("com.android.application")
}

val buildNummer = (System.getenv("GITHUB_RUN_NUMBER") ?: "1").toInt()
// Signierschlüssel kommt aus dem GitHub-Secret ANDROID_KEYSTORE (nie ins Repo) – fester Schlüssel,
// damit sich neue Versionen über die alte installieren lassen.
val keyFile = file(System.getenv("PH_KEYSTORE") ?: "printhub.jks")

android {
    namespace = "de.printhub.app"
    compileSdk = 34

    defaultConfig {
        applicationId = "de.printhub.app"
        minSdk = 26
        targetSdk = 34
        versionCode = buildNummer
        versionName = "1.0.$buildNummer"
    }

    signingConfigs {
        create("printhub") {
            storeFile = keyFile
            storePassword = "printhub"
            keyAlias = "printhub"
            keyPassword = "printhub"
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            if (keyFile.exists()) signingConfig = signingConfigs.getByName("printhub")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}
