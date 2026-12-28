#!/bin/zsh
# Has Apple notarize build/NativeCast.app and makes the zip for a release. Run bouw.sh first.
# Needs a login that you saved once with: xcrun notarytool store-credentials nativecast
set -e
cd "${0:A:h}/.."
APP=build/NativeCast.app
V=$(/usr/libexec/PlistBuddy -c 'Print CFBundleShortVersionString' $APP/Contents/Info.plist)
ZIP=build/NativeCast-$V.zip
codesign -dvv $APP 2>&1 | grep -q "Authority=Developer ID Application" || { echo "Not signed with a Developer ID"; exit 1; }
rm -f $ZIP; ditto -c -k --keepParent $APP $ZIP
xcrun notarytool submit $ZIP --keychain-profile nativecast --wait | tee build/notarisatie.txt
grep -q "status: Accepted" build/notarisatie.txt || { echo "Not accepted. Details: xcrun notarytool log <id> --keychain-profile nativecast"; exit 1; }
xcrun stapler staple $APP
spctl --assess --type execute -v $APP
rm -f $ZIP; ditto -c -k --keepParent $APP $ZIP  # again, now with Apple's ticket inside
shasum -a 256 $ZIP
