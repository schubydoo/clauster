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
  version "1.8.1"
  license "Apache-2.0"

  on_macos do
    on_arm do
      url "https://github.com/schubydoo/clauster/releases/download/v1.8.1/clauster-1.8.1-macos-arm64"
      sha256 "667f7a8e8455aef389b01af1696b2d70657ae55af0a0169db7c966daa6c0518c"
    end
    on_intel do
      url "https://github.com/schubydoo/clauster/releases/download/v1.8.1/clauster-1.8.1-macos-x86_64"
      sha256 "dd8d3bc64c50f8dc9e6d66996370ef79a357a5c8cc5dff0dd51d7d7339c4779a"
    end
  end

  on_linux do
    on_intel do
      url "https://github.com/schubydoo/clauster/releases/download/v1.8.1/clauster-1.8.1-linux-x86_64"
      sha256 "9ffae0c51acb0aa54929dc7c68ba376a5473581e2785a086d00e9fd213a28a99"
    end
    on_arm do
      url "https://github.com/schubydoo/clauster/releases/download/v1.8.1/clauster-1.8.1-linux-arm64"
      sha256 "12704748ea57f9ff0d5d62e61c6c16a8dbc9ea9a40fede5c80d21806da8e3f37"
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
