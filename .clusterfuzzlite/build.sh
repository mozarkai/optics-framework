#!/bin/bash -eu
# Build with the Python 3.12 environment from the Dockerfile: Optics needs 3.12 or
# newer, and compile_python_fuzzer uses whichever pyinstaller comes first on PATH.
export PATH="/opt/py312/bin:$PATH"
uv pip install --python /opt/py312/bin/python .

# Turn each fuzz/fuzz_*.py file into a fuzz target.
for fuzzer in $(find fuzz -name 'fuzz_*.py'); do
  compile_python_fuzzer "$fuzzer"
done
