# Homebrew formula for the signed standalone clauster binary.
#
#   brew install schubydoo/clauster/clauster
#
# Covers the published macOS (arm64 + Intel) and Linux (x86_64 + arm64) binaries.
# Windows installs via the Scoop bucket. Version + checksums are auto-bumped per
# release by packaging-bump.yml from the release SHA256SUMS.
class Clauster < Formula
  desc "Self-hosted web UI for spawning and managing Claude Code remote-control bridges"
  homepage "https://github.com/schubydoo/clauster"
  version "1.6.1"
  license "Apache-2.0"

  on_macos do
    on_arm do
      url "https://github.com/schubydoo/clauster/releases/download/v1.6.1/clauster-1.6.1-macos-arm64"
      sha256 "edf4d39e9861ad018ee8fc6a9dd69ec347524c58b87b438dffd8839934668f37"
    end
    on_intel do
      url "https://github.com/schubydoo/clauster/releases/download/v1.6.1/clauster-1.6.1-macos-x86_64"
      sha256 "471f4b7c7fa2c47d0b5d815827ab448dd18136a05c2a4a1407c88a59ad8685b3"
    end
  end

  on_linux do
    on_intel do
      url "https://github.com/schubydoo/clauster/releases/download/v1.6.1/clauster-1.6.1-linux-x86_64"
      sha256 "394fce0edbfa01db000416121d17c0a5a3a4713bcd8c2bdc3dc98d150a9c64dc"
    end
    on_arm do
      url "https://github.com/schubydoo/clauster/releases/download/v1.6.1/clauster-1.6.1-linux-arm64"
      sha256 "b7ca923208a0d08409a3192458a04e28b871e97f0d2897944df0651886491b59"
    end
  end

  def install
    # The release asset downloads under its versioned name; install it as `clauster`.
    bin.install Dir["clauster-*"].first => "clauster"
  end

  test do
    assert_match "clauster #{version}", shell_output("#{bin}/clauster --version")
  end
end
