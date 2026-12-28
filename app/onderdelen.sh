#!/bin/zsh
# Haalt de onderdelen op die in de app gaan en bouwt ze voor macOS 15, in build/onderdelen. Er wordt niets geinstalleerd.
# Alles heeft een vaste versie en controlesom; Python wordt ook op de handtekening van de makers gecontroleerd.
set -e
cd "${0:A:h}/.."
export MACOSX_DEPLOYMENT_TARGET=15.0
W=$PWD/build/onderdelen; DL=$W/downloads; KLAAR=$W/klaar
mkdir -p $DL $KLAAR
PY=3.14.11

haal() {  # url sha256 (- = later op handtekening controleren)
  local f=$DL/${1:t}
  [ -f $f ] || { curl -fsSL -o $f.deel "$1" && mv $f.deel $f; }
  [ "$2" = - ] || echo "$2  $f" | shasum -a 256 -c - >/dev/null || { echo "Controlesom klopt niet: ${1:t}"; exit 1; }
}
haal https://www.python.org/ftp/python/$PY/python-$PY-macos11.pkg -
haal https://ftp.osuosl.org/pub/xiph/releases/opus/opus-1.6.1.tar.gz 6ffcb593207be92584df15b32466ed64bbec99109f007c82205f0194572411a1
haal https://github.com/openssl/openssl/releases/download/openssl-3.5.10/openssl-3.5.10.tar.gz 809c73022dfbda5dc7c6c6908cb838d59cbbace61c02f4e6b5cbf0b3c456ca03
haal https://github.com/libimobiledevice/libplist/releases/download/2.9.1/libplist-2.9.1.tar.bz2 6ce6f44bcf2127399c3613ecdb79691f3ec71692ce8e8938f1bee9420b8bd355
haal https://files.pythonhosted.org/packages/49/7f/8e4e67c45d820ac683a7c99e0542f2f2a30cc7431f1233bda41669edbd29/cryptography-51.0.1-cp311-abi3-macosx_11_0_arm64.whl bd30acaa76c9f3a0037cb2a9250558bf207b98b9fc97dc1322654986f8a789c2
haal https://files.pythonhosted.org/packages/b3/a9/9db617d05d7367c1ad0ab00b3aa6e6f9281edd689b4ee9ea0e5a84e89c97/cffi-2.1.1-cp314-cp314-macosx_11_0_arm64.whl 661c298b4821edebead0c91edd2b00374d67ad7c5a1f7a91d4442633b79d6a72
S=$(pkgutil --check-signature $DL/python-$PY-macos11.pkg)
[[ $S == *"Developer ID Installer: Python Software Foundation"*BMM5U3QVKW* ]] || { echo "Python is niet door de Python Software Foundation ondertekend"; exit 1; }
echo "Downloads gecontroleerd"

N=$(sysctl -n hw.ncpu)
pak() { rm -rf $W/bron/$1; mkdir -p $W/bron/$1; tar -xf $2 -C $W/bron/$1 --strip-components 1; cd $W/bron/$1; }
if [ ! -f $KLAAR/lib/libopus.0.dylib ]; then
  pak opus $DL/opus-1.6.1.tar.gz
  ./configure --prefix=$KLAAR --disable-static --disable-doc --disable-extra-programs >log 2>&1 && make -j$N >>log 2>&1 && make install >>log 2>&1
  echo "Opus klaar"
fi
if [ ! -f $KLAAR/lib/libplist-2.0.a ]; then
  pak libplist $DL/libplist-2.9.1.tar.bz2
  ./configure --prefix=$KLAAR --disable-shared --enable-static --without-cython >log 2>&1 && make -j$N >>log 2>&1 && make install >>log 2>&1
  echo "libplist klaar"
fi
if [ ! -f $KLAAR/lib/libcrypto.a ]; then
  pak openssl $DL/openssl-3.5.10.tar.gz
  # OpenSSL onthoudt zijn installatiepad; een neutraal pad, zodat er niets van deze Mac in de app komt
  LEEG=/var/empty/nativecast
  ./Configure darwin64-arm64-cc no-shared no-tests no-docs no-apps no-module --prefix=$LEEG --openssldir=$LEEG --libdir=lib >log 2>&1
  make -j$N >>log 2>&1 && make install_sw DESTDIR=$W/bron/openssl/uit >>log 2>&1
  cp -R uit$LEEG/include uit$LEEG/lib $KLAAR/
  sed -i '' "s#$LEEG#$KLAAR#g" $KLAAR/lib/pkgconfig/{libcrypto,libssl,openssl}.pc
  echo "OpenSSL klaar"
fi
if [ ! -d $W/python-pkg ]; then
  pkgutil --expand-full $DL/python-$PY-macos11.pkg $W/python-pkg
  echo "Python uitgepakt"
fi
