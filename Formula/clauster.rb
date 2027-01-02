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
  version "1.8.3"
  license "Apache-2.0"

  on_macos do
    on_arm do
      url "https://github.com/schubydoo/clauster/releases/download/v1.8.3/clauster-1.8.3-macos-arm64"
      sha256 "b3f14423085481a6193e466bfe98afc3eba9162fcce8de5db8633a8747b0ea2f"
    end
    on_intel do
      url "https://github.com/schubydoo/clauster/releases/download/v1.8.3/clauster-1.8.3-macos-x86_64"
      sha256 "cf3180baebb96d9046c361055056e0eb1db4cc91249a14a4338f7380d360c78f"
    end
  end

  on_linux do
    on_intel do
      url "https://github.com/schubydoo/clauster/releases/download/v1.8.3/clauster-1.8.3-linux-x86_64"
      sha256 "148687c72968065379cee36f271b087e00d4323ab0ab87f931173f15b0e5a085"
    end
    on_arm do
      url "https://github.com/schubydoo/clauster/releases/download/v1.8.3/clauster-1.8.3-linux-arm64"
      sha256 "72724c49032ab06394d15c2d0dc323741d309313cec36178c8ed925d8f61d8f7"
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
