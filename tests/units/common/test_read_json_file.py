import json
import os
import subprocess
import sys

import pytest

READ = (
    "import locale, sys\n"
    "from optics_framework.common.utils import read_json_file\n"
    "print(locale.getpreferredencoding(False), ascii(read_json_file(sys.argv[1])))\n"
)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_a_json_file_reads_as_utf8_where_the_os_encoding_is_not(tmp_path, encoding):
    value = {"user": "Zoë — पुणे"}
    path = tmp_path / "state.json"
    path.write_text(json.dumps(value, ensure_ascii=False), encoding=encoding)
    # The C locale without UTF-8 mode stands in for Windows, which decodes files as its ANSI code page.
    env = {**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}
    done = subprocess.run(
        [sys.executable, "-c", READ, str(path)], env=env, capture_output=True, text=True, timeout=120, check=False
    )
    assert done.returncode == 0, done.stderr
    os_encoding, read = done.stdout.split(maxsplit=1)
    if os_encoding.replace("-", "").lower() == "utf8":
        pytest.skip("this OS decodes files as UTF-8 whatever the locale")
    assert read.strip() == ascii(value)
