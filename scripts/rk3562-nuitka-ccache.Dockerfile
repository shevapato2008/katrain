FROM smartbox-nuitka-toolchain:arm64
RUN apt-get update \
 && apt-get install -y --no-install-recommends ccache \
 && rm -rf /var/lib/apt/lists/*
