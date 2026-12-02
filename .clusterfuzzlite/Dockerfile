FROM gcr.io/oss-fuzz-base/base-builder-python

COPY . $SRC/optics-framework
WORKDIR $SRC/optics-framework
COPY .clusterfuzzlite/build.sh $SRC/build.sh
RUN chmod +x $SRC/build.sh
