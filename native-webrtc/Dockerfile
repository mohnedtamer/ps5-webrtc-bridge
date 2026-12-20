FROM golang:1.22-bookworm AS go-builder

WORKDIR /src/native-webrtc
COPY native-webrtc/go.mod ./
COPY native-webrtc/cmd ./cmd
COPY native-webrtc/internal ./internal
RUN go mod tidy \
    && CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" -o /out/media-engine ./cmd/media-engine \
    && CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" -o /out/fake-bridge ./cmd/fake-bridge

FROM debian:bookworm-slim AS chiaki-builder

ARG CHIAKI_NG_COMMIT=43728af2e639fecb8a7af1cd68c29820a40de973
ENV DEBIAN_FRONTEND=noninteractive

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
    protobuf-compiler \
    python3 \
    python3-protobuf \
    libevent-dev \
    libcurl4-openssl-dev \
    libminiupnpc-dev \
    libjson-c-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /tmp/build-chiaki
COPY app/chiaki_bridge.c /tmp/build-chiaki/chiaki_bridge.c
RUN git clone --recurse-submodules --shallow-submodules \
    https://github.com/chiaki-ng/chiaki-ng.git src \
    && git -C src checkout "${CHIAKI_NG_COMMIT}" \
    && git -C src submodule update --init --recursive --depth 1 \
    && sed -i 's/frame->duration/frame->pkt_duration/g' src/lib/src/ffmpegdecoder.c \
    && printf '\nadd_executable(chiaki-bridge /tmp/build-chiaki/chiaki_bridge.c)\ntarget_link_libraries(chiaki-bridge chiaki-lib)\ninstall(TARGETS chiaki-bridge RUNTIME DESTINATION bin)\n' >> src/CMakeLists.txt \
    && cmake -S src -B out -G Ninja \
       -DCMAKE_BUILD_TYPE=Release \
       -DCHIAKI_ENABLE_GUI=OFF \
       -DCHIAKI_ENABLE_STEAM_SHORTCUT=OFF \
       -DCHIAKI_ENABLE_STEAMDECK_NATIVE=OFF \
       -DCHIAKI_ENABLE_CLI=ON \
    && cmake --build out -j 2 \
    && cmake --install out \
    && ldconfig

FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    ffmpeg \
    libssl3 \
    libopus0 \
    libavcodec59 \
    libavformat59 \
    libavutil57 \
    libswscale6 \
    libswresample4 \
    libevent-2.1-7 \
    libcurl4 \
    libminiupnpc17 \
    libjson-c5 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=chiaki-builder /usr/local/bin/chiaki-bridge /usr/local/bin/chiaki-bridge
COPY --from=chiaki-builder /usr/local/lib/ /usr/local/lib/
COPY --from=go-builder /out/media-engine /usr/local/bin/media-engine
COPY --from=go-builder /out/fake-bridge /usr/local/bin/fake-bridge
COPY native-webrtc/test.html /usr/local/share/native-webrtc/test.html
RUN ldconfig && useradd --create-home --shell /usr/sbin/nologin appuser

USER appuser
EXPOSE 8081

ENV NATIVE_WEBRTC_ADDR=127.0.0.1:8081
CMD ["/usr/local/bin/media-engine"]
