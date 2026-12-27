#!/bin/sh
set -eu
fixture_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
output=${1:?Specify an output directory}
mkdir -p "$output"
output=$(CDPATH= cd -- "$output" && pwd)
sdk=${ANDROID_HOME:?Set ANDROID_HOME to the Android SDK}
build_tools="$sdk/build-tools/34.0.0"
android="$sdk/platforms/android-34/android.jar"
fixture_host=$(printf '%s' "${2:-}" | tr '[:upper:]' '[:lower:]')
case "$fixture_host" in
    localhost|127.0.0.1) fixture_host= ;;
    *[!abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-]*)
        printf '%s\n' 'Use a hostname or IPv4 address for the optional fixture host.' >&2
        exit 2
        ;;
    *) ;;
esac
mkdir -p "$output/classes" "$output/res/xml"
awk -v host="$fixture_host" '
    /<\/domain-config>/ && host != "" { printf "    <domain>%s</domain>\n", host }
    { print }
' "$fixture_dir/network_security_config.xml" > "$output/res/xml/network_security_config.xml"
"$build_tools/aapt2" compile -o "$output" "$output/res/xml/network_security_config.xml"
javac --release 8 -Xlint:-options -cp "$android" -d "$output/classes" "$fixture_dir/CheckoutActivity.java"
"$build_tools/d8" --lib "$android" --min-api 23 --output "$output" "$output/classes/org/optics/checkout/CheckoutActivity.class"
"$build_tools/aapt2" link -I "$android" --manifest "$fixture_dir/AndroidManifest.xml" -o "$output/base.apk" "$output/xml_network_security_config.xml.flat"
(cd "$output" && zip -q base.apk classes.dex)
"$build_tools/zipalign" -f 4 "$output/base.apk" "$output/aligned.apk"
if [ ! -f "$output/fixture.jks" ]; then
    keytool -genkeypair -keystore "$output/fixture.jks" -storepass checkout-fixture -keypass checkout-fixture -dname "CN=Optics Checkout Fixture" -alias fixture -keyalg RSA -validity 3650
fi
"$build_tools/apksigner" sign --ks "$output/fixture.jks" --ks-pass pass:checkout-fixture --out "$output/checkout.apk" "$output/aligned.apk"
