#!/usr/bin/env bash
# Build the ROSE phone control helper (android/phone-helper/RoseCtl.java) into rose/assets/phone/rose-ctl.dex.
# Needs the Android SDK (platforms/android-NN + build-tools) and a JDK. The dex is committed, so ROSE itself
# never needs the SDK; rebuild only after changing RoseCtl.java.
set -euo pipefail
cd "$(dirname "$0")/.."
SDK="${ANDROID_HOME:-$HOME/Android/sdk}"
JDK="${JAVA_HOME:-$HOME/Android/jdk}"
BT=$(ls -d "$SDK"/build-tools/* | sort -V | tail -1)
JAR=$(ls -d "$SDK"/platforms/android-*/android.jar | sort -V | tail -1)
OUT=$(mktemp -d)
trap 'rm -rf "$OUT"' EXIT
"$JDK/bin/javac" --release 11 -cp "$JAR" -d "$OUT/classes" android/phone-helper/RoseCtl.java
"$BT/d8" --min-api 26 --lib "$JAR" --output "$OUT" "$OUT"/classes/*.class
mkdir -p rose/assets/phone
cp "$OUT/classes.dex" rose/assets/phone/rose-ctl.dex
ls -l rose/assets/phone/rose-ctl.dex
