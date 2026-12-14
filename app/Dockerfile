FROM python:3.12-slim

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
    protobuf-compiler \
    libevent-dev \
    libcurl4-openssl-dev \
    libminiupnpc-dev \
    libjson-c-dev \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir protobuf

WORKDIR /tmp/build-chiaki
COPY chiaki_bridge.c /tmp/build-chiaki/chiaki_bridge.c
RUN git clone --depth 1 --recurse-submodules --shallow-submodules \
    https://github.com/chiaki-ng/chiaki-ng.git src \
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
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY server.py /app/server.py

EXPOSE 8080
CMD ["python3", "-u", "server.py"]
