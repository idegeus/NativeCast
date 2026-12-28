#!/bin/zsh
# Bouwt build/NativeCast.app, met alles erin. Nodig: Xcode, cmake en pkgconf.
# Staat er een "Developer ID Application" in de sleutelhanger, dan tekent dit daarmee; anders alleen voor eigen gebruik.
set -e
cd "${0:A:h}/.."
app/onderdelen.sh
O=$PWD/build/onderdelen; export NATIVECAST_DEPS=$O/klaar MACOSX_DEPLOYMENT_TARGET=15.0
cmake -S . -B build/app15 -DCMAKE_BUILD_TYPE=Release -DCMAKE_C_FLAGS="-ffile-prefix-map=$PWD=." -DLIBPLIST=$O/klaar/lib/libplist-2.0.a -DLIBCRYPTO=$O/klaar/lib/libcrypto.a >/dev/null
cmake --build build/app15 -j6 | tail -1
APP=build/NativeCast.app; R=$APP/Contents/Resources
rm -rf "$APP"
mkdir -p $APP/Contents/MacOS $R/{src,build,vendor,lib,licenties} $R/python/{bin,lib}
cp app/Info.plist "$APP/Contents/"
cp -R app/talen/*.lproj "$R/"
plutil -lint -s app/talen/*.lproj/*.strings
for t in app/talen/*.lproj/Localizable.strings; do  # elke taal moet dezelfde sleutels hebben
  diff <(cut -d'"' -f2 app/talen/en.lproj/Localizable.strings) <(cut -d'"' -f2 "$t") || { echo "Vertaling mist: $t"; exit 1; }
done
swiftc -O -swift-version 5 -target arm64-apple-macos15.0 -o "$APP/Contents/MacOS/NativeCast" app/main.swift
cp src/{dienst,live,zender,geluid,mp4,test1,test2}.py "$R/src/"
cp build/app15/ontvanger "$R/build/"
cp -R vendor/mirrorbridge "$R/vendor/"
rm -rf "$R/vendor/mirrorbridge/__pycache__"

# Pictogram
I=build/NativeCast.iconset; rm -rf $I; mkdir -p $I
{ echo 'import AppKit'; sed -n '/^func castIcon/,/^}/p' app/main.swift; cat app/pictogram.swift; } > build/pictogram.swift
swift build/pictogram.swift $I && iconutil -c icns -o $R/NativeCast.icns $I

# Python: alleen wat nodig is, alleen Apple-chip
F=$O/python-pkg/Python_Framework.pkg/Payload/Versions/3.14; P=$R/python; OUD=/Library/Frameworks/Python.framework/Versions/3.14
lipo -thin arm64 -output $P/Python $F/Python
lipo -thin arm64 -output $P/bin/python3 $F/Resources/Python.app/Contents/MacOS/Python
rsync -a --exclude __pycache__ --exclude 'config-*' --exclude site-packages --exclude /python3.14/test --exclude idlelib --exclude tkinter \
  --exclude ensurepip --exclude turtledemo --exclude turtle.py --exclude pydoc_data --exclude _pyrepl --exclude venv --exclude lib-dynload $F/lib/python3.14 $P/lib/
D=$P/lib/python3.14/lib-dynload; mkdir -p $D
for s in $F/lib/python3.14/lib-dynload/*-darwin.so; do
  case ${s:t} in _test*|_tkinter*|_curses*|_dbm*|_gdbm*|readline*|_zstd*|xx*|_ctypes_test*) continue;; esac
  lipo -thin arm64 -output $D/${s:t} $s 2>/dev/null || cp $s $D/
done
for l in libcrypto.3 libssl.3; do lipo -thin arm64 -output $P/lib/$l.dylib $F/lib/$l.dylib; done
W=$P/lib/python3.14/site-packages; mkdir -p $W
for w in $O/downloads/{cryptography,cffi}-*.whl; do unzip -q -o $w -d $W; done
cp $O/klaar/lib/libopus.0.dylib $R/lib/
chmod -R u+w $R
/usr/bin/xattr -cr $APP
# Verwijzingen naar vaste plekken worden verwijzingen binnen de app
BIN=($R/**/*.so $R/**/*.dylib $P/Python $P/bin/python3)
for b in $BIN; do
  [[ $b == *.dylib || ${b:t} == Python ]] && install_name_tool -id @rpath/${b:t} $b 2>/dev/null
  for d in ${(f)"$(otool -L $b | awk -v o=$OUD 'index($1,o)==1{print $1}')"}; do
    doel=$P/${d#$OUD/}; rel=$(/usr/bin/python3 -c 'import os,sys;print(os.path.relpath(sys.argv[1],os.path.dirname(sys.argv[2])))' $doel $b)
    install_name_tool -change $d @loader_path/$rel $b 2>/dev/null
  done
done
if otool -L $BIN $R/build/ontvanger | grep -E "^\s+(/opt|/usr/local|/Library/Frameworks)"; then echo "Verwijst nog naar buiten de app"; exit 1; fi

strip -S -x $R/lib/libopus.0.dylib $R/build/ontvanger 2>/dev/null  # verwijzingen naar bouwbestanden weg
if grep -rlaF "$HOME" $R $APP/Contents/MacOS; then echo "Er staat een pad van deze Mac in de app"; exit 1; fi

# Licenties
cp LICENSE "$R/"; L=$R/licenties
cp $O/bron/opus/COPYING $L/Opus.txt; cp $O/bron/openssl/LICENSE.txt $L/OpenSSL.txt; cp $O/bron/libplist/COPYING.LESSER $L/libplist.txt
cp $F/lib/python3.14/LICENSE.txt $L/Python.txt; cp vendor/uxplay/LICENSE $L/UxPlay.txt; cp vendor/uxplay/PATCHES.md $L/UxPlay-wijzigingen.md
cp vendor/uxplay/lib/llhttp/LICENSE-MIT $L/llhttp.txt; cp vendor/mirrorbridge/LICENSE $L/MirrorBridge.txt

ID=${TEKEN:-$(security find-identity -v -p codesigning | awk '/Developer ID Application/ && !/REVOKED/{print $2; exit}')}
if [ -n "$ID" ]; then T=(--force --timestamp --options runtime --sign $ID); else T=(--force --sign -); ID="alleen lokaal"; fi
teken() { for i in 1 2 3; do codesign $T $1 2>/dev/null && return; sleep 1; done; codesign $T $1; }  # Apples tijdstempel hapert weleens
for b in $BIN $R/build/ontvanger; do teken $b; done

# Vooraf vertalen: sneller starten, en de app verandert niet meer na het ondertekenen
PYTHONHOME=$PWD/$P $P/bin/python3 -s -m compileall -q --invalidation-mode unchecked-hash $P/lib/python3.14 $R/src $R/vendor
teken "$APP"
codesign --verify --strict --deep "$APP" && echo "Klaar: $APP ($(du -sh $APP | cut -f1 | tr -d ' '), ondertekening: $ID)"
