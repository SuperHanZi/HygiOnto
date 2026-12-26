#!/bin/bash
# Run on PilotMac, never on a Linux container. No credentials are stored by this script.
set -euo pipefail
umask 077
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PROJECT="$ROOT/ios/PBHealth.xcodeproj"
ACTION="${1:-preflight}"
LOGROOT="${PB_HEALTH_BUILD_DIR:-$ROOT/.local-build}"
if [ "$(uname -s)" != Darwin ]; then
  echo "BLOCKED: macOS/Xcode required. Actual host: $(hostname) ($(uname -s))" >&2
  exit 10
fi
case "$ACTION" in
  preflight|local-test|test|build-ios|deploy) ;;
  *) echo "usage: $0 preflight|local-test|test|build-ios|deploy" >&2; exit 12 ;;
esac
mkdir -p "$LOGROOT"
if [[ -z "${DEVELOPER_DIR:-}" ]]; then
  for app in /Applications/Xcode.app "$HOME/Applications/Xcode.app"; do
    if [[ -x "$app/Contents/Developer/usr/bin/xcodebuild" ]]; then
      export DEVELOPER_DIR="$app/Contents/Developer"
      break
    fi
  done
fi
developer_dir="${DEVELOPER_DIR:-$(xcode-select -p)}"
echo "=== Host and selected developer tools ==="
hostname
echo "$developer_dir"
swift --version
if [[ "$ACTION" != preflight ]]; then
  echo "=== Python contract and HTTPS tests ==="
  python3 -m unittest discover -s "$ROOT/Tests" -v
  echo "=== Swift aggregation tests ==="
  swift_args=(--disable-xctest --scratch-path "$LOGROOT/swift-tests")
  # Standalone Command Line Tools ship Testing outside SwiftPM's default search paths.
  support="$developer_dir/Library/Developer"
  if [[ -d "$support/Frameworks/Testing.framework" ]]; then
    swift_args+=(-Xswiftc -F -Xswiftc "$support/Frameworks"
      -Xlinker -rpath -Xlinker "$support/Frameworks"
      -Xlinker -rpath -Xlinker "$support/usr/lib")
  fi
  (cd "$ROOT" && swift test "${swift_args[@]}") 2>&1 | tee "$LOGROOT/swift-tests.log"
  if [[ "$ACTION" == local-test ]]; then
    echo "=== Mac Catalyst compile and link only (no iPhone build or installation) ==="
    sdk="$(xcrun --sdk macosx --show-sdk-path)"
    swiftc -module-cache-path "$LOGROOT/modules" -sdk "$sdk" -target "$(uname -m)-apple-ios17.0-macabi" \
      -F "$sdk/System/iOSSupport/System/Library/Frameworks" -I "$sdk/System/iOSSupport/usr/include" \
      -I "$sdk/System/iOSSupport/usr/lib/swift" -L "$sdk/System/iOSSupport/usr/lib" \
      -swift-version 5 -parse-as-library -o "$LOGROOT/PBHealth-macabi" -emit-executable "$ROOT"/ios/PBHealth/*.swift
    file "$LOGROOT/PBHealth-macabi"
    exit 0
  fi
fi
echo "=== Apple devices and signing (private details in local build directory) ==="
device_tool="$(xcrun --find devicectl 2>/dev/null || echo /usr/bin/devicectl)"
if [[ "$ACTION" == build-ios ]]; then
  echo "Skipping device discovery for unsigned iPhone build"
elif [[ -x "$device_tool" ]]; then
  "$device_tool" list devices --timeout 15 --json-output "$LOGROOT/devices.json" >/dev/null
  python3 - "$LOGROOT/devices.json" <<'PYDEV'
import json, sys
with open(sys.argv[1]) as f:
    devices = json.load(f)["result"]["devices"]
phones = [d for d in devices if d.get("hardwareProperties",{}).get("deviceType") == "iPhone"]
print(f"Known iPhones: {len(phones)} (check pairing and availability before deployment)")
PYDEV
elif [[ "$ACTION" == deploy ]]; then
  echo "BLOCKED: devicectl is required for installation." >&2
  exit 13
fi
if [[ "$ACTION" != build-ios ]]; then
  security find-identity -v -p codesigning > "$LOGROOT/identities.txt"
  tail -n 1 "$LOGROOT/identities.txt"
fi
if ! xcodebuild -version || ! xcrun --sdk iphoneos --show-sdk-path; then
  echo "BLOCKED: full Xcode and iPhoneOS SDK required for iOS build. Standalone checks: $0 local-test" >&2
  exit 11
fi
xcodebuild -showsdks
xcodebuild -project "$PROJECT" -scheme PBHealth -showdestinations > "$LOGROOT/destinations.txt"
if [[ "$ACTION" == preflight ]]; then exit 0; fi
if [[ "$ACTION" == test ]]; then
  echo "=== Compile iOS simulator target (no signing) ==="
  xcodebuild -project "$PROJECT" -target PBHealth -configuration Debug \
    -sdk iphonesimulator ARCHS=arm64 ONLY_ACTIVE_ARCH=NO \
    SYMROOT="$LOGROOT/simulator-products" OBJROOT="$LOGROOT/simulator-obj" \
    CODE_SIGNING_ALLOWED=NO build 2>&1 | tee "$LOGROOT/simulator-build.log"
  xcrun vtool -show-build "$LOGROOT/simulator-products/Debug-iphonesimulator/PBHealth.app/PBHealth" | grep -E 'platform +IOSSIMULATOR$'
  exit 0
fi
if [[ "$ACTION" == build-ios ]]; then
  echo "=== Compile for physical iOS hardware without signing or installing ==="
  # Xcode can reject generic scheme destinations when no simulator is installed.
  # Building the native target with the iPhoneOS SDK does not select a simulator.
  xcodebuild -project "$PROJECT" -target PBHealth -configuration Debug \
    -sdk iphoneos ARCHS=arm64 ONLY_ACTIVE_ARCH=NO \
    SYMROOT="$LOGROOT/target-products" OBJROOT="$LOGROOT/target-obj" \
    CODE_SIGNING_ALLOWED=NO build 2>&1 | tee "$LOGROOT/unsigned-ios-build.log"
  binary="$LOGROOT/target-products/Debug-iphoneos/PBHealth.app/PBHealth"
  test -x "$binary"
  xcrun lipo "$binary" -verify_arch arm64
  xcrun vtool -show-build "$binary" | grep -E 'platform +IOS$'
  echo "UNSIGNED IOS BUILD ONLY. No installation or HealthKit read."
  exit 0
fi
: "${PB_HEALTH_DEVICE_UDID:?Set the exact iPhone destination UDID from preflight}"
: "${PB_HEALTH_DEVELOPMENT_TEAM:?Set the authorized Apple Developer team ID from Xcode}"
BUNDLE="${PB_HEALTH_BUNDLE_ID:-org.pbhealth.personal}"
DEVICE="${PB_HEALTH_COREDEVICE_ID:-$PB_HEALTH_DEVICE_UDID}"
python3 - "$LOGROOT/devices.json" "$PB_HEALTH_DEVICE_UDID" "$DEVICE" <<'PYDEVICE'
import json, sys
with open(sys.argv[1]) as f:
    devices=json.load(f)["result"]["devices"]
matches=[d for d in devices if d.get("hardwareProperties",{}).get("udid")==sys.argv[2]
         and d["hardwareProperties"].get("deviceType")=="iPhone"
         and sys.argv[3] in (sys.argv[2],d.get("identifier"))]
if len(matches)!=1:
    sys.exit("BLOCKED: build and install targets must match one known iPhone.")
PYDEVICE
# A previously paired phone can remain listed with stale developer mode after reboot.
# Establish a live connection before interpreting that flag.
if ! "$device_tool" device info lockState --device "$DEVICE" --timeout 15 \
    > "$LOGROOT/lock-state.log" 2>&1; then
  echo "BLOCKED: no live connection. Reconnect and unlock the selected iPhone." >&2
  exit 14
fi
"$device_tool" device info details --device "$DEVICE" --timeout 15 \
  --json-output "$LOGROOT/live-device.json" > /dev/null
python3 - "$LOGROOT/live-device.json" "$PB_HEALTH_DEVICE_UDID" <<'PYLIVE'
import json, sys
with open(sys.argv[1]) as f:
    d = json.load(f)["result"]
c = d.get("connectionProperties", {})
if (d.get("hardwareProperties", {}).get("udid") != sys.argv[2]
    or c.get("pairingState") != "paired" or c.get("tunnelState") != "connected"
    or c.get("transportType") != "wired"):
    sys.exit("BLOCKED: the selected paired iPhone needs a live USB connection.")
mode = d.get("deviceProperties", {}).get("developerModeStatus")
if mode == "disabled":
    sys.exit("BLOCKED: enable Developer Mode on the selected iPhone and confirm after restart.")
if mode != "enabled":
    sys.exit("BLOCKED: could not verify Developer Mode on the connected phone.")
print("Live USB connection, phone identity and Developer Mode verified")
PYLIVE
echo "=== Build and sign for selected iPhone ==="
if grep -F "id:$PB_HEALTH_DEVICE_UDID," "$LOGROOT/destinations.txt" | grep -Eq 'error:iOS [0-9.]+ is not installed'; then
  # An installed SDK can sign without the simulator runtime. The profile must still
  # contain this exact phone. Never replace the requested device with another one.
  build_args=(-target PBHealth -sdk iphoneos ARCHS=arm64 ONLY_ACTIVE_ARCH=NO
              SYMROOT="$LOGROOT/sign-products" OBJROOT="$LOGROOT/sign-obj")
  APP="$LOGROOT/sign-products/Debug-iphoneos/PBHealth.app"
else
  build_args=(-scheme PBHealth -destination "platform=iOS,id=$PB_HEALTH_DEVICE_UDID"
              -derivedDataPath "$LOGROOT/iphone" -allowProvisioningDeviceRegistration)
  APP="$LOGROOT/iphone/Build/Products/Debug-iphoneos/PBHealth.app"
fi
xcodebuild -project "$PROJECT" -configuration Debug "${build_args[@]}" \
  "DEVELOPMENT_TEAM=$PB_HEALTH_DEVELOPMENT_TEAM" "PRODUCT_BUNDLE_IDENTIFIER=$BUNDLE" \
  CODE_SIGN_STYLE=Automatic -allowProvisioningUpdates \
  build 2>&1 | tee "$LOGROOT/iphone-build.log"
test -d "$APP"
echo "=== Check actual app signature and HealthKit entitlements ==="
codesign --verify --strict "$APP"
codesign -d --xml --entitlements - "$APP" > "$LOGROOT/signed-entitlements.plist"
python3 - "$LOGROOT/signed-entitlements.plist" "$APP/Info.plist" "$BUNDLE" "$PB_HEALTH_DEVELOPMENT_TEAM" <<'PY'
import plistlib, sys
with open(sys.argv[1], "rb") as f: ent=plistlib.load(f)
with open(sys.argv[2], "rb") as f: info=plistlib.load(f)
for capability in ("com.apple.developer.healthkit","com.apple.developer.healthkit.background-delivery"):
    if ent.get(capability) is not True:
        sys.exit("Missing entitlement: "+capability)
if info.get("CFBundleIdentifier")!=sys.argv[3] or ent.get("com.apple.developer.team-identifier")!=sys.argv[4]:
    sys.exit("Unexpected bundle or signing team")
print("Actual signed HealthKit entitlements and bundle match")
PY
python3 - "$APP/embedded.mobileprovision" "$PB_HEALTH_DEVICE_UDID" "$LOGROOT/signed-entitlements.plist" <<'PY'
import datetime, plistlib, subprocess, sys
profile=plistlib.loads(subprocess.check_output(["security","cms","-D","-i",sys.argv[1]]))
with open(sys.argv[3], "rb") as f: signed=plistlib.load(f)
if sys.argv[2].upper() not in {d.upper() for d in profile.get("ProvisionedDevices",[])}:
    sys.exit("BLOCKED: development profile does not include the chosen iPhone.")
if profile["ExpirationDate"].replace(tzinfo=datetime.timezone.utc) <= datetime.datetime.now(datetime.timezone.utc):
    sys.exit("BLOCKED: expired provisioning profile.")
for key in ("application-identifier","com.apple.developer.team-identifier","com.apple.developer.healthkit","com.apple.developer.healthkit.background-delivery"):
    if not signed.get(key) or signed[key]!=profile["Entitlements"].get(key):
        sys.exit("BLOCKED: provisioning profile mismatch for "+key)
print("Development profile matches the signed application and selected iPhone")
PY
echo "=== Install and launch only on the selected iPhone ==="
xcrun devicectl device install app --device "$DEVICE" "$APP"
xcrun devicectl device process launch --device "$DEVICE" "$BUNDLE"
echo "INSTALL COMPLETE; NOT HEALTH READ VERIFIED."
echo "Next: on the iPhone tap Connect Apple Health and approve read permissions."
echo "Then verify actual snapshot and complete background delivery pilot."
