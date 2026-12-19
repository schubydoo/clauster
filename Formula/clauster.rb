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
  version "1.8.0"
  license "Apache-2.0"

  on_macos do
    on_arm do
      url "https://github.com/schubydoo/clauster/releases/download/v1.8.0/clauster-1.8.0-macos-arm64"
      sha256 "5da5f19ce583b281ef018118c947a5c5937a690fe037cf9a3a8b7f5d9ed79f6f"
    end
    on_intel do
      url "https://github.com/schubydoo/clauster/releases/download/v1.8.0/clauster-1.8.0-macos-x86_64"
      sha256 "89224cb03f1819480949317e92ea29fa8b85fe7edd0b05499456ab38395dfbdc"
    end
  end

  on_linux do
    on_intel do
      url "https://github.com/schubydoo/clauster/releases/download/v1.8.0/clauster-1.8.0-linux-x86_64"
      sha256 "4032c1be7922f85df2d74675d21354e1198e49ee17234cac33f5067410b42811"
    end
    on_arm do
      url "https://github.com/schubydoo/clauster/releases/download/v1.8.0/clauster-1.8.0-linux-arm64"
      sha256 "a3da491034cc2bb15c7fb2c676cf24eae3c057a113e73fa10367f959f4823c2b"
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
