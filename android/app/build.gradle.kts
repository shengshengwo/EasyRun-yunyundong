import java.io.File
import java.util.Properties

plugins {
    id("com.android.application")
    id("com.chaquo.python")
}

val localProperties = Properties().apply {
    val file = rootProject.file("local.properties")
    if (file.isFile) file.inputStream().use { load(it) }
}

// 发布签名材料永远不进入仓库：通过环境变量或未跟踪的 local.properties 指向库外目录。
val signingDirPath = System.getenv("EASYRUN_SIGNING_DIR")?.takeIf { it.isNotBlank() }
    ?: localProperties.getProperty("easyrun.signing.dir")?.takeIf { it.isNotBlank() }
val signingDir = signingDirPath?.let { File(it) }
val signingProperties = Properties().apply {
    val file = signingDir?.let { File(it, "keystore.properties") }
    if (file != null && file.isFile) file.inputStream().use { load(it) }
}

android {
    namespace = "com.easyrun.app"
    compileSdk = 36
    buildToolsVersion = "36.1.0"

    defaultConfig {
        applicationId = "com.easyrun.app"
        minSdk = 24
        targetSdk = 36
        versionCode = 8
        versionName = "1.3.0"

        ndk {
            // 现代真机（ARM64）与 x86_64 模拟器；Python 3.12 不再支持 32 位 ABI。
            abiFilters += listOf("arm64-v8a", "x86_64")
        }
    }

    signingConfigs {
        if (signingDir != null && signingProperties.isNotEmpty()) {
            create("release") {
                storeFile = File(requireNotNull(signingDir), signingProperties.getProperty("storeFile"))
                storePassword = signingProperties.getProperty("storePassword")
                keyAlias = signingProperties.getProperty("keyAlias")
                keyPassword = signingProperties.getProperty("keyPassword")
                enableV1Signing = true
                enableV2Signing = true
                enableV3Signing = true
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            isDebuggable = false
            if (signingDir != null && signingProperties.isNotEmpty()) {
                signingConfig = signingConfigs.getByName("release")
            }
        }
        debug {
            applicationIdSuffix = ".debug"
            versionNameSuffix = "-debug"
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

chaquopy {
    defaultConfig {
        version = "3.12"
        // 不在仓库里写死个人路径；未配置时由 Chaquopy 自动寻找 Python 3.12。
        val buildPython = System.getenv("EASYRUN_BUILD_PYTHON")?.takeIf { it.isNotBlank() }
            ?: localProperties.getProperty("easyrun.buildPython")?.takeIf { it.isNotBlank() }
        if (buildPython != null) {
            buildPython(buildPython)
        }
        // 原项目的 HTTP 服务按真实文件路径读取网页和学校目录，因此解包 easyrun 包。
        extractPackages("easyrun")
    }
}
