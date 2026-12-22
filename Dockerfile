# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
#
# Multi-arch (linux/amd64, linux/arm64) image for clauster: Alpine + musl,
# non-root, PUID/PGID, healthcheck, JSON logs.
#
# clauster spawns `claude remote-control` bridges, so the claude CLI is NOT baked
# in — provide it at runtime (mount it onto PATH, or build a derived image that
# installs it) along with ~/.claude credentials and your projects dir.
#
# OS packages are pinned to a minimum version, each ARG carrying a `# renovate:`
# comment so Renovate tracks the version via repology. Repology reports the Alpine
# revision, so most values carry an `-rN`. The apk specs use `>=`, a floor: Alpine
# keeps only the newest build of a package in its index, so an exact or `~` pin
# fails the build as soon as Alpine ships a new revision or patch (openssl
# 3.5.9-r1 -> r2 -> 3.5.10-r0 on 2026-12-01, PR 1990). A floor installs the
# newest build at or above the value, and still upgrades a package the base image
# ships at an older version. Renovate keeps raising the floor. Reseed a pin's value
# with the command below, once per arch. A floor must exist on both (see the runtime
# stage):
#   docker run --rm alpine:3.25.0 sh -c 'apk update >/dev/null && apk policy <pkg>'
#   docker run --rm --platform linux/arm64 alpine:3.25.0 sh -c '…same…'
# On an Alpine MINOR bump (3.25 -> 3.26), also update every `depName=alpine_3_25/…`
# suffix below to the new release, or Renovate resolves pins against the wrong
# repology repo — this is one reason a minor base bump stays a manual, reviewed PR.

# ----- builder: resolve the locked deps into a self-contained venv -----------
FROM alpine:3.25.1@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e AS builder

# uv has one floor per arch (see "Per-arch pins" in the runtime stage).
ARG TARGETARCH
# renovate: datasource=apk depName=uv arch=x86_64
ARG UV_VERSION_AMD64=0.13.17-r0
# renovate: datasource=apk depName=uv arch=aarch64
ARG UV_VERSION_ARM64=0.13.17-r0
# renovate: datasource=repology depName=alpine_3_25/python3 versioning=loose
ARG PYTHON3_VERSION=3.14.11-r0
# System python3 is the interpreter uv builds the venv against; it must exist at
# the same path in runtime (the copied venv points back at /usr/bin/python3). All
# native deps ship musllinux wheels, so uv installs binaries — no compiler needed.
RUN case "${TARGETARCH}" in \
        amd64) UV_VERSION="${UV_VERSION_AMD64}" ;; \
        arm64) UV_VERSION="${UV_VERSION_ARM64}" ;; \
        *) echo "no uv pin for TARGETARCH '${TARGETARCH}'" >&2; exit 1 ;; \
    esac \
    && apk add --no-cache --upgrade uv=">=${UV_VERSION}" python3=">=${PYTHON3_VERSION}"

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /app

# Deps first (cached unless the lockfile/manifest change), then the project.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project --no-editable --python python3
COPY README.md ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --python python3

# ----- runtime ---------------------------------------------------------------
FROM alpine:3.25.1@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e AS runtime

# openssl - for CVE mitigation
# zlib - for CVE mitigation (CVE-2026-85091). alpine:3.25.0 already ships the fixed
#   1.4-r0. `--upgrade` (below) installs a newer zlib whenever the index has one.
# python3 — runs the copied venv (same minor version as builder).
# git — provisioning (create --git-init / clone).
# shadow — groupmod/usermod/useradd/groupadd for the PUID/PGID remap (busybox lacks them).
# su-exec — musl-native privilege-drop in the entrypoint (replaces gosu; no Go CVE surface).
# busybox, busybox-binsh, ssl_client - for CVE mitigation (CVE-2026-140044). All three come
#   from the busybox source package at one version. The fix landed in 1.37.0-r32 on
#   Alpine 3.24, and alpine:3.25.0 ships 1.38.0-r9.
# Per-arch pins: busybox, shadow and uv (builder stage) have one floor per arch.
#   Alpine builds each arch on its own, and aarch64 can lag x86_64 by days: in
#   December 2026 x86_64 had busybox 1.38.0-r13 while aarch64 still had r9, so one
#   shared floor above r9 broke the multi-arch nightly and release builds. A
#   `datasource=apk ... arch=` annotation makes Renovate read that arch's own
#   APKINDEX (the regex is in the renovate-config preset), so each floor moves
#   only to a version its arch publishes. Keep the annotation format exact: the
#   tokens in that order, Alpine arch names (x86_64, aarch64, not amd64/arm64), and
#   the ARG on the next line with an unquoted value. The `case` on TARGETARCH
#   picks the pin and fails the build for any other arch.
# The other packages are the same on both arches and keep one Repology pin, so
#   that floor must exist on both. The `docker arm64 build` job in ci.yml builds
#   this stage on arm64, so a floor that arm64 cannot meet fails its PR.
# `--upgrade` makes apk install the newest version each arch has, not only the
#   floor. Without it, apk keeps a base-image package that already meets the
#   floor, and an image could miss later CVE fixes. Alpine's
#   busybox secfixes list CVE-2026-38753 (r10), CVE-2025-60876 (r11),
#   CVE-2026-124747 (r12) and CVE-2026-38755 (r13), and shadow 4.20.5-r0 fixes
#   CVE-2026-150246.
# renovate: datasource=repology depName=alpine_3_25/openssl versioning=loose
ARG OPENSSL_VERSION=3.5.10-r0
# renovate: datasource=repology depName=alpine_3_25/zlib versioning=loose
ARG ZLIB_VERSION=1.4-r0
# renovate: datasource=repology depName=alpine_3_25/python3 versioning=loose
ARG PYTHON3_VERSION=3.14.11-r0
# renovate: datasource=repology depName=alpine_3_25/git versioning=loose
ARG GIT_VERSION=2.56.1-r0
# renovate: datasource=repology depName=alpine_3_25/su-exec versioning=loose
ARG SU_EXEC_VERSION=0.3
ARG TARGETARCH
# renovate: datasource=apk depName=shadow arch=x86_64
ARG SHADOW_VERSION_AMD64=4.20.5-r0
# renovate: datasource=apk depName=shadow arch=aarch64
ARG SHADOW_VERSION_ARM64=4.20.5-r0
# renovate: datasource=apk depName=busybox arch=x86_64
ARG BUSYBOX_VERSION_AMD64=1.38.0-r13
# renovate: datasource=apk depName=busybox arch=aarch64
ARG BUSYBOX_VERSION_ARM64=1.38.0-r13
RUN case "${TARGETARCH}" in \
        amd64) SHADOW_VERSION="${SHADOW_VERSION_AMD64}"; BUSYBOX_VERSION="${BUSYBOX_VERSION_AMD64}" ;; \
        arm64) SHADOW_VERSION="${SHADOW_VERSION_ARM64}"; BUSYBOX_VERSION="${BUSYBOX_VERSION_ARM64}" ;; \
        *) echo "no shadow/busybox pin for TARGETARCH '${TARGETARCH}'" >&2; exit 1 ;; \
    esac \
    && apk add --no-cache --upgrade \
        openssl=">=${OPENSSL_VERSION}" \
        zlib=">=${ZLIB_VERSION}" \
        python3=">=${PYTHON3_VERSION}" \
        git=">=${GIT_VERSION}" \
        shadow=">=${SHADOW_VERSION}" \
        su-exec=">=${SU_EXEC_VERSION}" \
        busybox=">=${BUSYBOX_VERSION}" \
        busybox-binsh=">=${BUSYBOX_VERSION}" \
        ssl_client=">=${BUSYBOX_VERSION}"

# Default identity; remappable to the host's PUID/PGID at runtime.
RUN groupadd -g 1000 clauster \
    && useradd -u 1000 -g 1000 -d /config -s /sbin/nologin clauster

COPY --from=builder /app/.venv /app/.venv

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    # Bind all interfaces (a container is useless on loopback). host!=loopback
    # makes clauster REQUIRE enforced auth — set CLAUSTER_AUTH_ENABLED=true +
    # CLAUSTER_AUTH_PASSWORD_REQUIRED=true + CLAUSTER_AUTH_PASSWORD_HASH (or
    # reverse-proxy trust), or it exits on start. See README "Docker".
    CLAUSTER_HOST=0.0.0.0 \
    CLAUSTER_PORT=7621 \
    CLAUSTER_LOG_FORMAT=json \
    CLAUSTER_HOME=/config \
    # Config lives on the /config volume, not the ephemeral /app overlay: the first-run wizard
    # writes here and normal loads read here, so a completed setup survives recreate (#1017).
    CLAUSTER_CONFIG=/config/clauster.yml \
    # Bind the first-run setup wizard to all interfaces too (a loopback-bound wizard is
    # unreachable via a published port). The non-loopback bind is gated by a one-time token
    # printed to the container log — see README "Docker" (#1017).
    CLAUSTER_SETUP_HOST=0.0.0.0 \
    PUID=1000 \
    PGID=1000

WORKDIR /app
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

# /config: clauster.yml + state_dir. /projects: the projects_root to manage.
VOLUME ["/config", "/projects"]
EXPOSE 7621

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python3", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:7621/healthz', timeout=4).status==200 else 1)"]

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["clauster", "run"]
