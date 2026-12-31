# EasyRun Android 工程

本目录是 EasyRun 的 Android 原生外壳，已整合在 GitHub 源码仓库的 `android/` 下；原始 Python 后端和网页仍位于上一级的 `easyrun/`。APK 的核心业务直接复用原项目，未改写教务/跑步协议，也没有另起一套前端。

## 目录说明

- `app/src/main/python/easyrun/`：随 Android 打包的后端与静态网页副本，和上一级 `easyrun/` 保持同步。
- `app/src/main/python/easyrun_android.py`：Android 桥接层；在应用私有目录初始化配置和数据，并在 `127.0.0.1:17800`（被占用时顺延）启动原 HTTP 工作台。
- `app/src/main/java/com/easyrun/app/`：Java 原生外壳，包括 WebView 工作台、前台服务、按需唤醒锁、启动异常页和一键分享日志。
- `app/src/main/res/`、`app/src/main/AndroidManifest.xml`：安卓图标、界面、主题、权限与组件声明。
- `tools/generate_icons.py`：从上一级 `easyrun/web/static/assets/app-icon.png` 生成 Android 图标（仅重建图标时需要 Pillow）。
- 发布签名材料**不在本目录、不进入 Git**：密钥库与口令单独保存在本机私有的工作区隐藏目录 `.apk-signing/`。请自行离线备份；切勿上传 GitHub、网盘或发给他人。

## 发布版参数

- 应用包名：`com.easyrun.app`；`minSdk 24`（Android 7.0），`targetSdk 36`。
- 当前版本：`versionCode 9` / `versionName 1.1.0`（启动公告：开源免费、请勿付费购买，并附 GitHub 开源仓库地址；包含新版工作台、任务点就近吸附与本地静态底图）。内部构建号保持递增，便于已安装测试包的设备直接覆盖升级。
- 原生架构：`arm64-v8a`（真机）与 `x86_64`（模拟器）；内嵌 CPython 3.12，不使用 32 位 ABI。
- 依赖：Android Gradle Plugin `9.5.3`、Chaquopy `17.2.0`、Gradle `9.9.x`、JDK 17、Android SDK Platform 36 与 Build-Tools 36.1.0。
- 发布证书：`CN=EasyRun, OU=EasyRun, O=EasyRun, L=Local, ST=Local, C=CN`，RSA 3072，APK Signature Scheme V2/V3。

## 同步后端副本

修改上一级 `easyrun/` 后，在本目录（`android/`）执行以下 PowerShell 命令更新 APK 内的副本（不要反向用副本覆盖原始源码）：

```powershell
Remove-Item .\app\src\main\python\easyrun -Recurse -Force
Copy-Item ..\easyrun .\app\src\main\python\easyrun -Recurse
```

`easyrun_android.py`、Java 外壳和 Android 资源是本工程独有的，不参与上述同步。

## 重新构建

1. 准备 JDK 17 和 Android SDK（Platform 36、Build-Tools 36.1.0、Platform-Tools 即可）。设置 `JAVA_HOME`、`ANDROID_HOME`，或在 `android/local.properties` 写入 `sdk.dir=...`；`local.properties` 已被忽略。
2. 准备 Python 3.12（仅构建时使用，版本须与 `chaquopy.defaultConfig.version` 一致）。可设置环境变量 `EASYRUN_BUILD_PYTHON` 为解释器绝对路径，或在未跟踪的 `local.properties` 写 `easyrun.buildPython=...`；都不设置时由 Chaquopy 自动寻找。
3. 让 Gradle 找到库外的私有签名材料：设置环境变量 `EASYRUN_SIGNING_DIR`（推荐绝对路径），或在 `local.properties` 写 `easyrun.signing.dir=...`。该目录应包含：
   - `easyrun-release.jks`：发布密钥库；
   - `keystore.properties`：`storeFile`、`storePassword`、`keyAlias`、`keyPassword` 四项，**切勿填写后提交或发给别人**。
4. 构建并签名：

```powershell
gradle assembleRelease
```

配置了签名目录时，签名成品在 `app\build\outputs\apk\release\app-release.apk`；没有配置时只能得到未签名包，不能直接覆盖安装。升级版本时必须继续使用同一 `easyrun-release.jks` 并递增 `versionCode`，否则手机会拒绝覆盖安装。

> Windows 下如果 Gradle/Android 构建因系统临时目录权限报错，可把 `TMP`/`TEMP` 指向可写目录，并用 `-Dorg.gradle.jvmargs="-Djava.io.tmpdir=..."` 启动 Gradle。之前构建产生的 `.gradle/`、`build/`、`app/build/`、`local.properties` 和 `*.apk` 都不会被 Git 跟踪。

## 验证发布包

```powershell
apksigner verify --verbose --print-certs app\build\outputs\apk\release\app-release.apk
aapt dump badging app\build\outputs\apk\release\app-release.apk
```

发布到 GitHub 时只提交源码；Android 安装包作为 Releases 成品上传，并在主 README 中公布校验值。
