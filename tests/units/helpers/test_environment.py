import os

import pytest

from optics_framework.helper import environment


@pytest.mark.parametrize(("path", "printed"), [
    (r"C:\work\demo", r"optics dry_run C:\work\demo"),
    (r"C:\work\My Proj", r'optics dry_run "C:\work\My Proj"'),
    (r"C:\work\A&B", r'optics dry_run "C:\work\A&B"'),
    (r"C:\work\r&d (old)", r'optics dry_run "C:\work\r&d (old)"'),
    ("C:\\work\\A&B\\", 'optics dry_run "C:\\work\\A&B\\\\"'),
], ids=["plain", "space", "ampersand", "ampersand and brackets", "trailing backslash"])
def test_a_windows_command_line_keeps_a_project_path_whole_in_cmd(monkeypatch, path, printed):
    """cmd.exe ends a command at & | < > ^ ( ) outside double quotes, and a backslash before a closing quote escapes it."""
    monkeypatch.setattr(os, "name", "nt")
    assert environment.shell_join(["optics", "dry_run", path]) == printed
