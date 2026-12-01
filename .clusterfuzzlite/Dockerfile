FROM gcr.io/oss-fuzz-base/base-builder-python:v1
COPY pyproject.toml poetry.lock README.md LICENSE $SRC/optics-framework/
COPY optics_framework $SRC/optics-framework/optics_framework
COPY fuzz $SRC/optics-framework/fuzz
COPY .clusterfuzzlite/build.sh $SRC/
WORKDIR $SRC/optics-framework
