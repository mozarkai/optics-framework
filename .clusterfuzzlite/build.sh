#!/bin/bash -eu
# Install Optics, then turn each fuzz/fuzz_*.py file into a fuzz target.
pip3 install .

for fuzzer in $(find fuzz -name 'fuzz_*.py'); do
  compile_python_fuzzer "$fuzzer"
done
