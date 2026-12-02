#!/bin/bash -eu
# Build with the Python 3.12 environment from the Dockerfile: Optics needs 3.12 or
# newer, and compile_python_fuzzer uses whichever pyinstaller comes first on PATH.
export PATH="/opt/py312/bin:$PATH"
uv pip install --python /opt/py312/bin/python .

# Turn each fuzz/fuzz_*.py file into a fuzz target. Importing Optics pulls in opencv,
# scikit-image and scipy, and PyInstaller leaves compiled submodules of these out of
# the bundle (the target then dies on start with "No module named
# 'numpy._core._exceptions'" or "'scipy._cyutility'"). Collect them whole.
for fuzzer in $(find fuzz -name 'fuzz_*.py'); do
  compile_python_fuzzer "$fuzzer" \
    --collect-all numpy \
    --collect-all scipy \
    --collect-all skimage \
    --collect-all lazy_loader \
    --collect-all cv2
done
