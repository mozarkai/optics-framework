# The OSS-Fuzz Python base image ships Python 3.11 and the package needs 3.12 or newer,
# so 3.12 is built here the way the base image builds 3.11, then atheris is reinstalled for it.
FROM gcr.io/oss-fuzz-base/base-builder-python:v1
# NOSONAR the OSS-Fuzz builder must run as root to write the fuzzers to /out
ENV PYTHON_VERSION 3.12.11
RUN PYTHON_DEPS="\
        zlib1g-dev \
        libncurses5-dev \
        libgdbm-dev \
        libnss3-dev \
        libssl-dev \
        libsqlite3-dev \
        libreadline-dev \
        libffi-dev \
        libbz2-dev \
        liblzma-dev" && \
    unset CFLAGS CXXFLAGS && \
    apt-get update && \
    apt-get install -y $PYTHON_DEPS && \
    cd /tmp && \
    curl -O https://www.python.org/ftp/python/$PYTHON_VERSION/Python-$PYTHON_VERSION.tar.xz && \
    tar -xvf Python-$PYTHON_VERSION.tar.xz && \
    cd Python-$PYTHON_VERSION && \
    ./configure --enable-shared && \
    make -j"$(nproc)" && \
    make install && \
    ldconfig && \
    ln -sf /usr/local/bin/python3.12 /usr/local/bin/python3 && \
    ln -sf /usr/local/bin/python3.12 /usr/local/bin/python && \
    cd / && \
    rm -r /tmp/Python-$PYTHON_VERSION.tar.xz /tmp/Python-$PYTHON_VERSION && \
    python3 -m ensurepip && \
    python3 -m pip install --upgrade pip && \
    install_python.sh
COPY pyproject.toml poetry.lock README.md LICENSE $SRC/optics-framework/
COPY optics_framework $SRC/optics-framework/optics_framework
COPY fuzz $SRC/optics-framework/fuzz
COPY .clusterfuzzlite/build.sh $SRC/
WORKDIR $SRC/optics-framework
