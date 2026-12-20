FROM golang:1.22-bookworm AS fake-bridge-builder
WORKDIR /src/fake-bridge
COPY native-webrtc/cmd/fake-bridge/main.go ./main.go
RUN go mod init fake-bridge && CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" -o /out/fake-bridge ./main.go

FROM python:3.12-slim

ARG CHIAKI_NG_COMMIT=43728af2e639fecb8a7af1cd68c29820a40de973

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    cmake \
    ninja-build \
    git \
    ca-certificates \
    pkg-config \
    libssl-dev \
    libopus-dev \
    libavcodec-dev \
    libavformat-dev \
    libavutil-dev \
    libswscale-dev \
    libswresample-dev \
    zlib1g-dev \
    ffmpeg \
    protobuf-compiler \
    libevent-dev \
    libcurl4-openssl-dev \
    libminiupnpc-dev \
    libjson-c-dev \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir protobuf

WORKDIR /tmp/build-chiaki
COPY app/chiaki_bridge.c /tmp/build-chiaki/chiaki_bridge.c
RUN git clone --recurse-submodules --shallow-submodules \
    https://github.com/chiaki-ng/chiaki-ng.git src \
    && git -C src checkout "${CHIAKI_NG_COMMIT}" \
    && git -C src submodule update --init --recursive --depth 1 \
    && printf '\nadd_executable(chiaki-bridge /tmp/build-chiaki/chiaki_bridge.c)\ntarget_link_libraries(chiaki-bridge chiaki-lib)\ninstall(TARGETS chiaki-bridge RUNTIME DESTINATION bin)\n' >> src/CMakeLists.txt \
    && cmake -S src -B out -G Ninja \
       -DCMAKE_BUILD_TYPE=Release \
       -DCHIAKI_ENABLE_GUI=OFF \
       -DCHIAKI_ENABLE_STEAM_SHORTCUT=OFF \
       -DCHIAKI_ENABLE_STEAMDECK_NATIVE=OFF \
       -DCHIAKI_ENABLE_CLI=ON \
    && cmake --build out -j 2 \
    && cmake --install out \
    && ldconfig \
    && rm -rf /tmp/build-chiaki

WORKDIR /app
COPY --from=fake-bridge-builder /out/fake-bridge /usr/local/bin/fake-bridge
COPY app/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY app/server.py /app/server.py
COPY web /app/web

RUN useradd --create-home --shell /usr/sbin/nologin appuser \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3)"

CMD ["python3", "-u", "server.py"]
