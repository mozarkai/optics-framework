"""Diagnostics from the public SDK's configuration-file loader."""

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.optics import Optics


@pytest.mark.parametrize(("content", "code", "reason"), [
    ('{"driver_sources":', Code.E0503, "Invalid configuration format"),
    ("driver_sources: [", Code.E0503, "Invalid configuration format"),
    ("driver_sources: &loop [*loop]\n", Code.E0501, "YAML alias"),
    ("driver_sources: []\nelements_sources: []\nfile_log: unknown\n",
     Code.E0501, "file_log"),
])
def test_sdk_config_file_errors_keep_the_code_and_name_the_file(tmp_path, content, code, reason):
    path = tmp_path / "config.yaml"
    path.write_text(content, encoding="utf-8")

    config_path = str(path)
    optics = Optics()
    with pytest.raises(ValueError, match=reason) as caught:
        optics.setup_from_file(config_path)

    error = caught.value
    assert isinstance(error, OpticsError)
    assert error.code == code
    assert str(path) in error.message
    assert "the config string" not in error.message
    assert reason in error.message


def test_sdk_config_file_missing_still_raises_file_not_found(tmp_path):
    path = tmp_path / "missing.yaml"

    config_path = str(path)
    optics = Optics()
    with pytest.raises(FileNotFoundError) as caught:
        optics.setup_from_file(config_path)

    assert str(path) in str(caught.value)


def test_sdk_config_file_error_reason_appears_once(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("driver_sources: []\nelements_sources: []\nfile_log: unknown\n", encoding="utf-8")

    with pytest.raises(ValueError) as caught:
        Optics().setup_from_file(str(path))

    assert str(caught.value).count("file_log") == 1
