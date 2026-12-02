FROM gcr.io/oss-fuzz-base/base-builder-python:v1

# The base image ships Python 3.11, but Optics needs 3.12 or newer. Build the fuzz
# tooling in a Python 3.12 virtual environment, the same way the base image
# installs it for 3.11 (see install_python.sh in google/oss-fuzz).
RUN pip3 install --no-cache-dir uv && \
    uv venv --python 3.12 /opt/py312 && \
    unset CFLAGS CXXFLAGS && \
    export PYI_STATIC_ZLIB=1 && \
    LIBFUZZER_LIB="$(echo /usr/local/lib/clang/*/lib/x86_64-unknown-linux-gnu/libclang_rt.fuzzer_no_main.a)" \
    uv pip install --python /opt/py312/bin/python "atheris>=2.3.0" "pyinstaller==6.10.0" "setuptools==72.1.0" "coverage==6.3.2"

COPY pyproject.toml README.md "$SRC/optics-framework/"
COPY optics_framework "$SRC/optics-framework/optics_framework"
COPY fuzz "$SRC/optics-framework/fuzz"
WORKDIR "$SRC/optics-framework"
COPY .clusterfuzzlite/build.sh "$SRC/build.sh"
RUN chmod +x "$SRC/build.sh"
