#!/usr/bin/env bash
# Build the tiny Widevine provisioning-relay APK using only Android SDK
# build-tools + a JDK (no Gradle/Android Studio project required).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BUILD="$HERE/build"

SDK="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-}}"
if [ -z "$SDK" ]; then
  for candidate in \
    "$HOME/Library/Android/sdk" \
    "/opt/homebrew/share/android-commandlinetools" \
    "$HOME/Android/Sdk"; do
    if [ -d "$candidate" ]; then
      SDK="$candidate"
      break
    fi
  done
fi
if [ -z "$SDK" ] || [ ! -d "$SDK" ]; then
  echo "error: Android SDK not found; set ANDROID_HOME" >&2
  exit 1
fi

BUILD_TOOLS=""
for dir in $(find "$SDK/build-tools" -maxdepth 1 -mindepth 1 -type d 2>/dev/null | sort -Vr); do
  if [ -x "$dir/aapt2" ] && [ -x "$dir/d8" ] && [ -x "$dir/zipalign" ] && [ -x "$dir/apksigner" ]; then
    BUILD_TOOLS="$dir"
    break
  fi
done
PLATFORM=""
for dir in $(find "$SDK/platforms" -maxdepth 1 -mindepth 1 -type d -name 'android-*' 2>/dev/null | sort -Vr); do
  if [ -f "$dir/android.jar" ]; then
    PLATFORM="$dir"
    break
  fi
done
if [ -z "$BUILD_TOOLS" ] || [ -z "$PLATFORM" ]; then
  echo "error: usable Android build-tools/platforms not found under $SDK" >&2
  exit 1
fi

AAPT2="$BUILD_TOOLS/aapt2"
D8="$BUILD_TOOLS/d8"
ZIPALIGN="$BUILD_TOOLS/zipalign"
APKSIGNER="$BUILD_TOOLS/apksigner"
ANDROID_JAR="$PLATFORM/android.jar"
JAVAC="${JAVAC:-$(command -v javac || true)}"
KEYTOOL="${KEYTOOL:-$(command -v keytool || true)}"
ZIP="${ZIP:-$(command -v zip || true)}"
for tool in "$AAPT2" "$D8" "$ZIPALIGN" "$APKSIGNER" "$ANDROID_JAR" "$JAVAC" "$KEYTOOL" "$ZIP"; do
  if [ ! -e "$tool" ]; then
    echo "error: required build tool missing: $tool" >&2
    exit 1
  fi
done

rm -rf "$BUILD"
mkdir -p "$BUILD/classes" "$BUILD/dex"

"$AAPT2" link \
  -o "$BUILD/unsigned.apk" \
  -I "$ANDROID_JAR" \
  --manifest "$HERE/AndroidManifest.xml" \
  --min-sdk-version 21 \
  --target-sdk-version 28

"$JAVAC" --release 8 -Xlint:-options -nowarn \
  -classpath "$ANDROID_JAR" \
  -d "$BUILD/classes" \
  "$HERE/src/com/wvdump/provisiontrigger/MainActivity.java"

# d8 accepts the compiled class files; feed it everything javac emitted.
find "$BUILD/classes" -name '*.class' -print0 | xargs -0 "$D8" \
  --lib "$ANDROID_JAR" \
  --min-api 21 \
  --output "$BUILD/dex"

( cd "$BUILD/dex" && "$ZIP" -q -j "$BUILD/unsigned.apk" classes.dex )

"$ZIPALIGN" -f 4 "$BUILD/unsigned.apk" "$BUILD/aligned.apk"

KEYSTORE="${DEBUG_KEYSTORE:-$HOME/.android/debug.keystore}"
if [ ! -f "$KEYSTORE" ]; then
  mkdir -p "$(dirname "$KEYSTORE")"
  "$KEYTOOL" -genkeypair -v \
    -keystore "$KEYSTORE" \
    -alias androiddebugkey \
    -storepass android \
    -keypass android \
    -keyalg RSA \
    -keysize 2048 \
    -validity 10000 \
    -dname "CN=Android Debug,O=Android,C=US"
fi

"$APKSIGNER" sign \
  --ks "$KEYSTORE" \
  --ks-pass pass:android \
  --key-pass pass:android \
  --out "$BUILD/provision-trigger.apk" \
  "$BUILD/aligned.apk"

echo "built $BUILD/provision-trigger.apk"
