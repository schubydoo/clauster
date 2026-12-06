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
  version "1.7.0"
  license "Apache-2.0"

  on_macos do
    on_arm do
      url "https://github.com/schubydoo/clauster/releases/download/v1.7.0/clauster-1.7.0-macos-arm64"
      sha256 "9c5f3acc5a7d293b71294df685fb4ffbd8b3d9c890c9c17be1af18f73d8d6f2a"
    end
    on_intel do
      url "https://github.com/schubydoo/clauster/releases/download/v1.7.0/clauster-1.7.0-macos-x86_64"
      sha256 "d0337092b12383d741158c4269674312005e622387c44b3fb632256fafeddb51"
    end
  end

  on_linux do
    on_intel do
      url "https://github.com/schubydoo/clauster/releases/download/v1.7.0/clauster-1.7.0-linux-x86_64"
      sha256 "fa6080bc4beb43b2b4abfc5ee4f4d1b765c4ac011d77007bb7b0bd0c9308b43b"
    end
    on_arm do
      url "https://github.com/schubydoo/clauster/releases/download/v1.7.0/clauster-1.7.0-linux-arm64"
      sha256 "28a154637c0a56f07a96c578722147dc361cbc906a445c581fdb6d2cf836fe35"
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
