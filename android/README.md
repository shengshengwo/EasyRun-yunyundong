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
- 当前源码与成品版本：`versionCode 9` / `versionName 1.1.0`（按维护者明确指示从 1.0.0 升级；当前成品已包含本地人脸照片池、刷脸跑协议、真实用时节奏、学校历史快照、批量队列、逐账号照片/设备隔离与 Android 系统图片选择器回调）。**之后源码新增了定时刷并已同步到 Android 内嵌副本，但尚未重新构建 APK，当前成品不含定时刷。** `versionCode` 保持不变以保留既有安装的升级路径；任何版本号变更都须先经维护者明确同意。
- 原生架构：`arm64-v8a`（真机）与 `x86_64`（模拟器）；内嵌 CPython 3.12，不使用 32 位 ABI。
- 依赖：Android Gradle Plugin `9.5.3`、Chaquopy `17.2.0`、Gradle `9.9.x`、JDK 17 及以上（2027-01-02 构建使用 JDK 25.0.5.1 成功）、Android SDK Platform 36 与 Build-Tools 36.1.0。
- 图片选择：WebView 通过 `onShowFileChooser` 打开系统文件选择器，可多选 JPG / PNG；使用 Storage Access Framework，不申请存储或相机权限。选择结果只交给当前页面的本地上传接口，取消选择会释放回调。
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

**本次成品（2027-01-02 较早构建）**：已按上述配置成功构建并签名，工作区根目录 `EasyRun.apk`、`apk版本/EasyRun.apk` 与上一级 `dist/EasyRun.apk` 是同一文件副本；最终包通过 V2/V3 签名、zipalign、版本/ABI/权限和内嵌 44 个源码/静态文件逐字节校验。构建时发现并修正了 `MainActivity` 中 `FileChooserParams` 的错误顶层导入，现使用正确的 `WebChromeClient.FileChooserParams`，并已加入离线回归。当前环境没有连接真机或运行模拟器，实际安装与启动仍待设备确认；此后源码新增的定时刷不在该 APK 中，需维护者明确要求后统一重打包。

> Windows 下如果 Gradle/Android 构建因系统临时目录权限报错，可把 `TMP`/`TEMP` 指向可写目录，并用 `-Dorg.gradle.jvmargs="-Djava.io.tmpdir=..."` 启动 Gradle。之前构建产生的 `.gradle/`、`build/`、`app/build/`、`local.properties` 和 `*.apk` 都不会被 Git 跟踪。

## 验证发布包

```powershell
apksigner verify --verbose --print-certs app\build\outputs\apk\release\app-release.apk
aapt dump badging app\build\outputs\apk\release\app-release.apk
```

发布到 GitHub 时只提交源码；Android 安装包作为 Releases 成品上传，并在主 README 中公布校验值。
