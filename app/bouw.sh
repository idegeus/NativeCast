#!/bin/zsh
# Bouwt build/NativeCast.app. Nodig: Xcode, cmake en Homebrew-python met cryptography, opus.
set -e
cd "${0:A:h}/.."
cmake -S . -B build/app -DCMAKE_BUILD_TYPE=Release >/dev/null
cmake --build build/app -j6 | tail -1
APP=build/NativeCast.app
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources/"{src,build,vendor}
cp app/Info.plist "$APP/Contents/"
cp -R app/talen/*.lproj "$APP/Contents/Resources/"
plutil -lint -s app/talen/*.lproj/*.strings
for t in app/talen/*.lproj/Localizable.strings; do  # elke taal moet dezelfde sleutels hebben
  diff <(cut -d'"' -f2 app/talen/en.lproj/Localizable.strings) <(cut -d'"' -f2 "$t") || { echo "Vertaling mist: $t"; exit 1; }
done
swiftc -O -swift-version 5 -target arm64-apple-macos15.0 -o "$APP/Contents/MacOS/NativeCast" app/main.swift
cp src/{dienst,live,zender,geluid,mp4,test1,test2}.py "$APP/Contents/Resources/src/"
cp build/app/ontvanger "$APP/Contents/Resources/build/"
cp -R vendor/mirrorbridge "$APP/Contents/Resources/vendor/"
rm -rf "$APP/Contents/Resources/vendor/mirrorbridge/__pycache__"
cp LICENSE "$APP/Contents/Resources/"
codesign --force --sign - "$APP/Contents/Resources/build/ontvanger"
codesign --force --sign - "$APP"
codesign --verify --strict "$APP" && echo "Klaar: $APP"
