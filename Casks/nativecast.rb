cask "nativecast" do
  version "0.2.1"
  sha256 "884d97be9240d5a735100740e77e0129aacdf7908be1fa977d49fbb18b853def"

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
end
