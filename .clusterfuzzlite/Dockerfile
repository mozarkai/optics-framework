# The OSS-Fuzz Python base image ships Python 3.11 and the package needs 3.12 or newer,
# so 3.12 is built here the way the base image builds 3.11, then atheris is reinstalled for it.
# The OSS-Fuzz builder runs as root because it writes the fuzzers to /out.
FROM gcr.io/oss-fuzz-base/base-builder-python:v1
ENV PYTHON_VERSION="3.12.11"
RUN unset CFLAGS CXXFLAGS && \
    apt-get update && \
    apt-get install -y --no-install-recommends libbz2-dev libffi-dev libgdbm-dev liblzma-dev libncurses5-dev libnss3-dev libreadline-dev \
        libsqlite3-dev libssl-dev zlib1g-dev && \
    rm -rf /var/lib/apt/lists/* && \
    cd /tmp && \
    curl --proto '=https' --tlsv1.2 -fsSLO "https://www.python.org/ftp/python/${PYTHON_VERSION}/Python-${PYTHON_VERSION}.tar.xz" && \
    tar -xf "Python-${PYTHON_VERSION}.tar.xz" && \
    cd "Python-${PYTHON_VERSION}" && \
    ./configure --enable-shared && \
    make -j"$(nproc)" && \
    make install && \
    ldconfig && \
    ln -sf /usr/local/bin/python3.12 /usr/local/bin/python3 && \
    ln -sf /usr/local/bin/python3.12 /usr/local/bin/python && \
    cd / && \
    rm -rf "/tmp/Python-${PYTHON_VERSION}" "/tmp/Python-${PYTHON_VERSION}.tar.xz" && \
    python3 -m ensurepip && \
    install_python.sh
COPY pyproject.toml poetry.lock README.md LICENSE "${SRC}/optics-framework/"
COPY optics_framework "${SRC}/optics-framework/optics_framework"
COPY fuzz "${SRC}/optics-framework/fuzz"
COPY .clusterfuzzlite/build.sh "${SRC}/"
WORKDIR "${SRC}/optics-framework"
