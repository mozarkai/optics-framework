#!/bin/bash -eu
# Build every fuzz/fuzz_*.py target into a ClusterFuzzLite fuzzer.
# The project is built from this checkout, so its own build step has to run.
pip3 install --no-cache-dir .  # NOSONAR the package itself ships no wheel in this checkout
# The base image pins PyInstaller 6.10, which leaves numpy 2 and scipy modules out of the bundle,
# so the fuzzers die on import. A current PyInstaller bundles them.
pip3 install --no-cache-dir --upgrade pyinstaller
for fuzzer in $(find "$SRC/optics-framework/fuzz" -name 'fuzz_*.py'); do
  compile_python_fuzzer "$fuzzer"
done
