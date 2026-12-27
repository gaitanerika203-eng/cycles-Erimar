# SPDX-License-Identifier: Apache-2.0
# Build the pinned Cycles standalone source and authenticated ERIMAR API adapter.
FROM ubuntu:24.04

ARG DEBIAN_FRONTEND=noninteractive
ARG CYCLES_REF=7c48cb71e997a022595910549ab6c5a8bb6c0e8d
ARG CYCLES_BUILD_JOBS=2

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential cmake git git-lfs python3 python3-pip python3-venv \
    libx11-dev libxi-dev libxrender-dev libxrandr-dev libxxf86vm-dev \
    libxfixes-dev libxcursor-dev libxinerama-dev libxkbcommon-dev \
    ca-certificates && rm -rf /var/lib/apt/lists/*

WORKDIR /opt
RUN git clone --filter=blob:none https://github.com/gaitanerika203-eng/cycles-Erimar.git cycles-src \
    && cd cycles-src \
    && git checkout --detach "\${CYCLES_REF}" \
    && git lfs install --skip-repo \
    && make update \
    && BUILD_CMAKE_ARGS="-DWITH_CYCLES_DEVICE_CUDA=OFF -DWITH_CYCLES_DEVICE_OPTIX=OFF -DWITH_CYCLES_DEVICE_HIP=OFF -DWITH_CYCLES_DEVICE_METAL=OFF -DWITH_CYCLES_DEVICE_ONEAPI=OFF -DWITH_CYCLES_OPENVDB=ON -DWITH_CYCLES_NANOVDB=ON" PARALLEL_JOBS="\${CYCLES_BUILD_JOBS}" make

RUN groupadd --system erimar && useradd --system --gid erimar --home-dir /opt/erimar-cycles-api --shell /usr/sbin/nologin erimar
COPY --chown=erimar:erimar adapters/erimar-cycles-api /opt/erimar-cycles-api
RUN python3 -m venv /opt/erimar-venv \
    && /opt/erimar-venv/bin/pip install --no-cache-dir -r /opt/erimar-cycles-api/requirements.txt \
    && mkdir -p /var/lib/erimar-cycles \
    && chown -R erimar:erimar /var/lib/erimar-cycles

ENV PATH="/opt/erimar-venv/bin:\${PATH}" \
    ERIMAR_CYCLES_BIN=/opt/cycles-src/install/cycles \
    ERIMAR_CYCLES_DATA_DIR=/var/lib/erimar-cycles \
    PYTHONUNBUFFERED=1
WORKDIR /opt/erimar-cycles-api
USER erimar
EXPOSE 8781
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8781", "--workers", "1"]
