# syntax=docker/dockerfile:1

#  RSS to Telegram Bot
#  Copyright (C) 2020-2025  Rongrong <i@rong.moe>
#
#  This program is free software: you can redistribute it and/or modify
#  it under the terms of the GNU Affero General Public License as
#  published by the Free Software Foundation, either version 3 of the
#  License, or (at your option) any later version.
#
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU Affero General Public License for more details.
#
#  You should have received a copy of the GNU Affero General Public License
#  along with this program.  If not, see <https://www.gnu.org/licenses/>.

# Both stages use the same base so that the venv's interpreter symlink resolves at runtime.
FROM python:3.14-slim-trixie@sha256:a2b82f3c48559aa0a8446d9af49826b6e2b2016f4cd2afabfe6013ec53729170 AS dep-builder

COPY --from=ghcr.io/astral-sh/uv:0.13.1@sha256:4a1f3666816dafadd20ceb71eac9a7d56d7ef30279f7d64048519ab901ada336 /uv /bin/

ENV \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    VIRTUAL_ENV=/opt/venv

RUN uv venv --python /usr/local/bin/python3 /opt/venv

RUN \
    --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=requirements.txt,target=/tmp/requirements.txt \
    uv pip install -r /tmp/requirements.txt

#-----------------------------------------------------------------------------------------------------------------------

FROM python:3.14-slim-trixie@sha256:a2b82f3c48559aa0a8446d9af49826b6e2b2016f4cd2afabfe6013ec53729170 AS app

WORKDIR /app

# fonts-wqy-microhei: CJK glyphs for TABLE_TO_IMAGE; libjemalloc2: see LD_PRELOAD below.
# Debian drops superseded package versions from its mirrors, so pinning them would break rebuilds.
# The base image's pip is unused at runtime and only adds its vendored CVEs.
# hadolint ignore=DL3008
RUN \
    set -ex && \
    apt-get update && \
    apt-get install -yq --no-install-recommends \
        fonts-wqy-microhei libjemalloc2 \
    && \
    rm -rf /var/lib/apt/lists/* && \
    python -m pip uninstall -y -q pip

# PORT: HTTP server for /healthz, /readyz and /metrics, can be safely overridden.
#   Note: We don't expose this port in the Dockerfile. If users want to expose
#   this port, they should do so in their compose.yaml or docker run command.
# PYTHONMALLOC: enable pymalloc together with jemalloc, see also
#   https://lirias.kuleuven.be/retrieve/695404
#   https://dl.acm.org/doi/abs/10.1007/978-3-031-15074-6_14
#   Note: Do not compare pymalloc_jemalloc to the baseline (i.e., pymalloc),
#     compare pymalloc_jemalloc to jemalloc (i.e., jemalloc+malloc) instead.
# LD_PRELOAD: enable jemalloc to prevent memory fragmentation issues.
# MALLOC_CONF: jemalloc tuning, see also
#   https://github.com/home-assistant/core/pull/70899
#   https://github.com/jemalloc/jemalloc/blob/5.2.1/TUNING.md
# MPLCONFIGDIR: matplotlib needs a writable cache dir; /tmp is the only writable path with --read-only.
ENV \
    PORT=8848 \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MPLCONFIGDIR=/tmp/matplotlib \
    RAPIDFUZZ_IMPLEMENTATION=cpp \
    PYTHONMALLOC=pymalloc \
    LD_PRELOAD=libjemalloc.so.2 \
    MALLOC_CONF=background_thread:true,max_background_threads:1,metadata_thp:auto,dirty_decay_ms:80000,muzzy_decay_ms:80000

COPY --from=dep-builder /opt/venv /opt/venv

# verify cryptg installation
RUN python -c 'import logging; logging.basicConfig(level=logging.DEBUG); import telethon; import cryptg'

# Code stays root-owned (read-only for the bot); only the data dir belongs to the runtime user.
# --chmod: a checkout made with umask 077 would otherwise be unreadable for uid 1000.
COPY --chmod=a+rX LICENSE telegramRSSbot.py scripts/health_check.py ./
COPY --chmod=a+rX src ./src

ARG BUILD_VERSION=dev
RUN \
    set -ex && \
    echo "$BUILD_VERSION" > .version && \
    mkdir config && \
    chown 1000:1000 config

VOLUME ["/app/config"]

USER 1000:1000

HEALTHCHECK --start-period=1m \
    CMD ["python", "-u", "health_check.py"]

ENTRYPOINT ["python", "-u", "telegramRSSbot.py"]
