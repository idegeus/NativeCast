cask "nativecast" do
  version "0.2.0"
  sha256 "28aaa7833dffb1740a655ce7b8a67f691cb72228680c5ac8908576b09b584532"

  url "https://github.com/idegeus/NativeCast/releases/download/v#{version}/NativeCast-#{version}.zip"
  name "NativeCast"
  desc "Shows Chromecasts in the AirPlay menu"
  homepage "https://github.com/idegeus/NativeCast"

  depends_on arch: :arm64
  depends_on macos: :sequoia

  app "NativeCast.app"

  uninstall quit: "local.nativecast"

  zap trash: [
    "~/Library/Logs/NativeCast",
    "~/Library/Preferences/local.nativecast.plist",
  ]

  caveats <<~EOS
    This test version is not notarized by Apple yet. If macOS blocks it, open
    System Settings > Privacy & Security and choose Open Anyway.
  EOS
end
