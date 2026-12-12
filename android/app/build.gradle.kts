import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

fun readQuartzVersion(): String {
    val pyproject = rootProject.file("../pyproject.toml")
    if (pyproject.isFile) {
        val match = Regex("""(?m)^version\s*=\s*"([^"]+)"""").find(pyproject.readText())
        if (match != null) return match.groupValues[1]
    }
    return "0.1.0"
}

fun computeVersionCode(semver: String): Int {
    val parts = semver.substringBefore("-").split(".").mapNotNull { it.toIntOrNull() }
    val major = parts.getOrElse(0) { 0 }
    val minor = parts.getOrElse(1) { 1 }
    val patch = parts.getOrElse(2) { 0 }
    return maxOf(1, major * 10000 + minor * 100 + patch)
}

val quartzVersion = readQuartzVersion()
val quartzVersionCode = computeVersionCode(quartzVersion)

android {
    namespace = "dev.quartz.mobile"
    compileSdk = 35

    defaultConfig {
        applicationId = "dev.quartz.mobile"
        minSdk = 26
        targetSdk = 35
        versionCode = quartzVersionCode
        versionName = quartzVersion
    }

    signingConfigs {
        val envKsPath = System.getenv("KEYSTORE_PATH")
        val localPropsFile = file("${System.getProperty("user.home")}/.android/quartz-release.properties")
        val localProps = Properties().apply {
            if (localPropsFile.isFile) {
                localPropsFile.inputStream().use { load(it) }
            }
        }
        val ksPath = envKsPath?.takeIf { it.isNotBlank() } ?: localProps.getProperty("storeFile")
        val ksPass = System.getenv("KEYSTORE_PASSWORD")?.takeIf { it.isNotBlank() }
            ?: localProps.getProperty("storePassword")
        val ksAlias = System.getenv("KEY_ALIAS")?.takeIf { it.isNotBlank() }
            ?: localProps.getProperty("keyAlias")
        val ksKeyPass = System.getenv("KEY_PASSWORD")?.takeIf { it.isNotBlank() }
            ?: localProps.getProperty("keyPassword")

        if (!ksPath.isNullOrBlank() && file(ksPath).isFile && !ksAlias.isNullOrBlank()) {
            create("release") {
                storeFile = file(ksPath)
                storePassword = ksPass ?: ""
                keyAlias = ksAlias
                keyPassword = ksKeyPass ?: ""
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            signingConfig = signingConfigs.findByName("release") ?: signingConfigs.getByName("debug")
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
        }
    }

    applicationVariants.all {
        val variant = this
        outputs.all {
            val out = this as com.android.build.gradle.internal.api.BaseVariantOutputImpl
            out.outputFileName = if (variant.buildType.name == "release") {
                "quartz-v${variant.versionName}.apk"
            } else {
                "quartz-v${variant.versionName}-${variant.buildType.name}.apk"
            }
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    implementation("com.google.android.gms:play-services-code-scanner:16.1.0")

    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
    testImplementation("com.squareup.okhttp3:mockwebserver:4.12.0")
}
