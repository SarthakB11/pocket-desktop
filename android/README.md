# Laptop Remote — Android WebView Wrapper

A minimal, zero-extra-dependency Android app that loads the Mobile Laptop
Access web client full-screen in a WebView. No appcompat/material, plain
`android.app.Activity` — kept small on purpose so the sideloaded APK stays
tiny.

## Toolchain versions used

- Android Gradle Plugin: 8.5.2
- Gradle: 8.9
- Kotlin: 1.9.24
- compileSdk / targetSdk: 34
- minSdk: 24
- build-tools: 34.0.0
- applicationId / namespace: `com.mla.remote`
- versionCode: 1, versionName: "1.0"

## Prerequisites

- JDK 17
- Android SDK with platform 34 and build-tools 34.0.0 installed
- `ANDROID_HOME` (or `ANDROID_SDK_ROOT`) pointing at your SDK

```bash
export ANDROID_HOME=$HOME/Android/Sdk
export PATH=$PATH:$ANDROID_HOME/platform-tools
```

If you don't have a `local.properties` file yet, create one in this
`android/` directory pointing at your SDK (this file is gitignored):

```
sdk.dir=/path/to/your/Android/Sdk
```

## Build

From this `android/` directory:

```bash
# Debug build (unsigned-but-installable debug key, fastest to iterate)
./gradlew assembleDebug

# Release build (unsigned; you'd need to sign it for a "real" release,
# but for sideloading, assembleDebug is simplest)
./gradlew assembleRelease
```

(No `gradlew` wrapper script is checked in yet — if one isn't present, run
`gradle wrapper --gradle-version 8.9` once with a local Gradle 8.9
install, or invoke `gradle assembleDebug` directly with Gradle 8.9 on your
PATH.)

## Where the APK lands

- Debug: `app/build/outputs/apk/debug/app-debug.apk`
- Release: `app/build/outputs/apk/release/app-release-unsigned.apk`

## Install on a device

With a device connected over USB (developer options + USB debugging
enabled) or over Wi-Fi ADB:

```bash
adb install -r app/build/outputs/apk/debug/app-debug.apk
```

Or copy the APK to the device and open it with a file manager — you'll
need to allow "install unknown apps" for that source, since this is a
sideloaded (non-Play-Store) build.

## First run

On first launch the app shows a simple dark URL-entry screen. Type your
server address (e.g. `http://192.168.1.10:8080`) and tap **Connect**. The
address is saved locally (`SharedPreferences`) and the app will load
straight into the WebView on every subsequent launch.

To change the server later: press the system **Back** button while
already at the top-level page inside the WebView (i.e. when there's
nothing left to go back to) to bring up a dialog with **Reload / Change
server / Exit** — "Change server" takes you back to the URL-entry screen
prefilled with the current address.

## Notes

- `android:usesCleartextTraffic="true"` is set so plain `http://` servers
  on your LAN work without a network-security-config file.
- The WebView's user agent string has ` MLARemoteApp` appended, which the
  web client can use to detect it's running inside this wrapper (e.g. to
  hide an "install as PWA" banner).
- The app requests `INTERNET` only — no other permissions.
- The launcher icon is a vector adaptive icon (works API 26+) with a
  flat XML fallback under `mipmap-mdpi` for API 24-25 devices, so no PNG
  assets are needed at all.
