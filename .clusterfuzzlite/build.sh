#!/bin/bash -eu
# Build with the Python 3.12 environment from the Dockerfile: Optics needs 3.12 or
# newer, and compile_python_fuzzer uses whichever pyinstaller comes first on PATH.
export PATH="/opt/py312/bin:$PATH"
uv pip install --python /opt/py312/bin/python .

# Turn each fuzz/fuzz_*.py file into a fuzz target. PyInstaller leaves some numpy
# submodules out of the bundle (opencv imports numpy), so the target dies on start
# with "No module named 'numpy._core._exceptions'". Name them explicitly.
for fuzzer in $(find fuzz -name 'fuzz_*.py'); do
  compile_python_fuzzer "$fuzzer" \
    --collect-submodules numpy \
    --hidden-import numpy._core._exceptions
done
