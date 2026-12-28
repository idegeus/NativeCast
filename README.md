# NativeCast

Chromecasts in the AirPlay menu of your Mac.

NativeCast is a small menu bar app. It makes every Chromecast, Cast TV and Cast speaker on your network
show up in macOS itself, so you can pick them in Control Center:

- **Screen Mirroring:** mirror your screen to a TV, with sound, or use the TV as an extra display.
- **Sound:** use a TV or speaker as a sound output, without video.

Nothing has to be installed on the TV, and everything runs on your own Mac.

> **Early version.** It works on the author's Mac and is only lightly tested. See [Status](#status).

## How it works

    macOS Screen Mirroring / Sound
      -> local AirPlay receiver (UxPlay core), one per Cast device
      -> H.264 video as is, audio converted to Opus
      -> Google Cast mirroring
      -> your TV or speaker

The receivers are announced with a network hop limit of 0, so other devices should not see them.

## Install

You need a Mac with Apple silicon and macOS 15 or later. Only tested on macOS 26.2.

With [Homebrew](https://brew.sh):

    brew tap idegeus/nativecast https://github.com/idegeus/NativeCast
    brew trust --cask idegeus/nativecast/nativecast
    brew install --cask idegeus/nativecast/nativecast

Homebrew asks you to trust casks from outside its own collection; the second line does that for this app only.

Or download the zip from [Releases](https://github.com/idegeus/NativeCast/releases), unpack it and move
NativeCast to your Applications folder.

The app is signed and notarized by Apple.

macOS asks for access to your local network. NativeCast cannot find any devices without it.
When started from an Applications folder for the first time, the app also turns on *Open at Login*;
you can turn that off in its menu.

## Use

1. Open Control Center and choose Screen Mirroring, or Sound.
2. Pick your TV or speaker. Starting takes a few seconds and interrupts what is playing there.
3. To stop, disconnect in Control Center or use the NativeCast menu.

The menu bar icon is filled while casting. The menu also lets you hide devices and choose whether a TV
should always mirror or always extend your screen.

The app is available in English, Dutch, German, French, Spanish, Catalan, Italian and Portuguese.
Corrections are welcome; the texts are in `app/talen`.

## Status

Seen working on real devices:

- Mirroring with sound to one Cast TV, at 1080p and 30 frames per second.
- Version 0.2.1, installed with Homebrew, mirroring to that TV.
- Sound only, to that TV and to one Cast speaker, in sync with video on the Mac.

Not confirmed yet:

- Other TVs and Chromecast models, speaker groups, and waking from sleep.
- Switching with *always mirror* or *always extend* on a real TV. So far the TV was already mirrored, so
  nothing had to change.

Known limits:

- There is a buffer of 0.8 seconds, so it is not suited to games.
- A Mac with a DisplayLink dock froze once while switching from extended to mirrored. The cause is
  unknown. Save your work first, or disconnect the dock.
- In Control Center, all devices have the icon that macOS gives an Apple TV.
- Protected video, such as many streaming services, is not expected to work.

Logs stay on your Mac, in `~/Library/Logs/NativeCast`. They contain device names, times and counters,
but no picture or sound. Check them before you share them.

## Build it yourself

You need Xcode, and `brew install cmake pkgconf`. Then:

    app/bouw.sh

This downloads fixed versions of Python, OpenSSL, Opus, libplist, cryptography and cffi into `build/`,
checks them, and puts them in `build/NativeCast.app`. Nothing is installed on your Mac.

## Code

Comments are in English. Log messages and some file and variable names are still in Dutch.

| Path | What |
|---|---|
| `app/` | Menu bar app (Swift), translations and build script |
| `src/dienst.py` | Finds Cast devices and runs one receiver for each |
| `src/ontvanger.c` | AirPlay receiver on top of the UxPlay core |
| `src/live.py`, `src/zender.py`, `src/geluid.py` | Timing, Cast sender and audio conversion |
| `vendor/` | Code by others, with its origin and changes |

## Licence and credits

GPL-3.0-or-later, see [LICENSE](LICENSE). Built on:

- [UxPlay](https://github.com/FDH2/UxPlay) (GPL-3.0), including its playfair and llhttp libraries.
- [iphone-native-mirror](https://github.com/therealjosemaria/iphone-native-mirror), for the receiver and its UxPlay changes.
- [MirrorBridge](https://github.com/draczer01/mirrorbridge/pull/5) (MIT), for Cast RTP.

The app also contains Python, OpenSSL, Opus, libplist, cryptography and cffi. Their licences are in the app,
in `Contents/Resources/licenties`, and next to the Python packages.

See `vendor/*/ORIGIN.md` and `vendor/uxplay/PATCHES.md` for exact versions and changes.

NativeCast is not affiliated with or endorsed by Apple or Google. AirPlay and Mac are trademarks of
Apple Inc. Chromecast and Google Cast are trademarks of Google LLC.
