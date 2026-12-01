#!/bin/bash -eu
# Build every fuzz/fuzz_*.py target into a ClusterFuzzLite fuzzer.
pip3 install .
for fuzzer in $(find "$SRC/optics-framework/fuzz" -name 'fuzz_*.py'); do
  compile_python_fuzzer "$fuzzer"
done
