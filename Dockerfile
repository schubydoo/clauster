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
# ships at an older version. Renovate keeps raising the floor. Reseed a pin's value with:
#   docker run --rm alpine:3.24.4 sh -c 'apk update >/dev/null && apk policy <pkg>'
# On an Alpine MINOR bump (3.24 -> 3.25), also update every `depName=alpine_3_24/…`
# suffix below to the new release, or Renovate resolves pins against the wrong
# repology repo — this is one reason a minor base bump stays a manual, reviewed PR.

# ----- builder: resolve the locked deps into a self-contained venv -----------
FROM alpine:3.25.0@sha256:69447917796609cfd4bc55d0e4989e311549510ca3c5ee4eb768e25dce5f78bc AS builder

# renovate: datasource=repology depName=alpine_3_24/uv versioning=loose
ARG UV_VERSION=0.11.19
# renovate: datasource=repology depName=alpine_3_24/python3 versioning=loose
ARG PYTHON3_VERSION=3.14.10-r2
# System python3 is the interpreter uv builds the venv against; it must exist at
# the same path in runtime (the copied venv points back at /usr/bin/python3). All
# native deps ship musllinux wheels, so uv installs binaries — no compiler needed.
RUN apk add --no-cache uv=">=${UV_VERSION}" python3=">=${PYTHON3_VERSION}"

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
FROM alpine:3.25.0@sha256:69447917796609cfd4bc55d0e4989e311549510ca3c5ee4eb768e25dce5f78bc AS runtime

# openssl - for CVE mitigation
# zlib - for CVE mitigation (CVE-2026-85091). apk keeps an installed package that
#   already satisfies the spec, so the floor must be above the base image's zlib
#   (1.3.2-r1 in alpine:3.24.4) for the upgrade to happen.
# python3 — runs the copied venv (same minor version as builder).
# git — provisioning (create --git-init / clone).
# shadow — groupmod/usermod/useradd/groupadd for the PUID/PGID remap (busybox lacks them).
# su-exec — musl-native privilege-drop in the entrypoint (replaces gosu; no Go CVE surface).
# busybox, busybox-binsh, ssl_client - for CVE mitigation (CVE-2026-140044). All three come
#   from the busybox source package at one version, and the base image ships 1.37.0-r31.
#   As for zlib, the floor must be above that for the upgrade to happen.
# renovate: datasource=repology depName=alpine_3_24/openssl versioning=loose
ARG OPENSSL_VERSION=3.5.10-r0
# renovate: datasource=repology depName=alpine_3_24/zlib versioning=loose
ARG ZLIB_VERSION=1.4-r0
# renovate: datasource=repology depName=alpine_3_24/python3 versioning=loose
ARG PYTHON3_VERSION=3.14.10-r2
# renovate: datasource=repology depName=alpine_3_24/git versioning=loose
ARG GIT_VERSION=2.54.1-r0
# renovate: datasource=repology depName=alpine_3_24/shadow versioning=loose
ARG SHADOW_VERSION=4.20.4-r0
# renovate: datasource=repology depName=alpine_3_24/su-exec versioning=loose
ARG SU_EXEC_VERSION=0.3
# renovate: datasource=repology depName=alpine_3_24/busybox versioning=loose
ARG BUSYBOX_VERSION=1.37.0-r32
RUN apk add --no-cache \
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
