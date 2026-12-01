#!/bin/bash -eu
# Build every fuzz/fuzz_*.py target into a ClusterFuzzLite fuzzer.
# The project is built from this checkout, so its own build step has to run.
pip3 install --no-cache-dir .  # NOSONAR the package itself ships no wheel in this checkout
for fuzzer in $(find "$SRC/optics-framework/fuzz" -name 'fuzz_*.py'); do
  compile_python_fuzzer "$fuzzer"
done
