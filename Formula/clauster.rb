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
  version "1.7.1"
  license "Apache-2.0"

  on_macos do
    on_arm do
      url "https://github.com/schubydoo/clauster/releases/download/v1.7.1/clauster-1.7.1-macos-arm64"
      sha256 "55857b387686386f18e8623e957b2f5f24973e33bbe4d8fd65885f339dfec371"
    end
    on_intel do
      url "https://github.com/schubydoo/clauster/releases/download/v1.7.1/clauster-1.7.1-macos-x86_64"
      sha256 "c583cf519d163841bae3b2d2e9600109394931b8807041613ae22d9a4ea42f5e"
    end
  end

  on_linux do
    on_intel do
      url "https://github.com/schubydoo/clauster/releases/download/v1.7.1/clauster-1.7.1-linux-x86_64"
      sha256 "49e70d7d5fbd4ed06151b121712f8628c4cd9fffd828fb9647185c1c034d7887"
    end
    on_arm do
      url "https://github.com/schubydoo/clauster/releases/download/v1.7.1/clauster-1.7.1-linux-arm64"
      sha256 "ce17f0e7fc5acad6047cf0537574b07ff91e28293b58400f7f90165e6a7bcd73"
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
