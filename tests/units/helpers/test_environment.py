from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from optics_framework.helper import environment
from optics_framework.helper.environment import (
    EnvKind,
    Environment,
    detect,
    plan_install,
)


SPEC = "optics-framework[appium]==1.10.3"
PINNED = "appium-python-client==5.0.0"


def _env(kind: EnvKind, **overrides) -> Environment:
    fields = {
        "python": "/p/bin/python",
        "prefix": "/p",
        "has_pip": True,
        "writable": True,
        "uv": "/usr/bin/uv",
    }
    fields.update(overrides)
    return Environment(kind=kind, **fields)


@pytest.fixture
def interpreter(monkeypatch, tmp_path):
    def _make(prefix: Path, *, base: Path | None = None, pip: bool = True,
              uv: str | None = "/usr/bin/uv", stdlib: Path | None = None,
              writable: bool = True,
              environ: dict[str, str] | None = None) -> Environment:
        monkeypatch.setattr(environment.sys, "prefix", str(prefix))
        monkeypatch.setattr(environment.sys, "base_prefix", str(base or prefix))
        monkeypatch.setattr(environment.sys, "executable", f"{prefix}/bin/python")
        monkeypatch.setattr(environment, "find_spec",
                            lambda name: object() if pip else None)
        monkeypatch.setattr(environment.shutil, "which", lambda name: uv)
        monkeypatch.delenv("UV", raising=False)
        for variable in (
            "POETRY_CACHE_DIR", "POETRY_VIRTUALENVS_PATH",
            *environment._ACTIVE_MANAGER_VARS,
        ):
            monkeypatch.delenv(variable, raising=False)
        for name, value in (environ or {}).items():
            monkeypatch.setenv(name, value)

        purelib = tmp_path / "purelib"
        purelib.mkdir(exist_ok=True)
        stdlib_dir = stdlib if stdlib else tmp_path / "stdlib"
        stdlib_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(
            environment.sysconfig, "get_path",
            lambda name, *a, **k: str(purelib if name == "purelib" else stdlib_dir))
        monkeypatch.setattr(environment.os, "access", lambda *a: writable)
        return detect()
    return _make


_STDLIB_CFG = "home = /usr\nversion = 3.12.0\n"
_VIRTUALENV_CFG = "virtualenv = 20.25.1\n"


def _write_venv(path: Path, cfg: str) -> Path:
    path.mkdir(parents=True)
    (path / "pyvenv.cfg").write_text(cfg, encoding="utf-8")
    return path


def _project_venv(tmp_path: Path, cfg: str, *locks: str) -> Path:
    project = tmp_path / "proj"
    venv = _write_venv(project / ".venv", cfg)
    for lock in locks:
        (project / lock).write_text("", encoding="utf-8")
    return venv


def _pip_command(venv: Path) -> list[str]:
    return [
        f"{venv}/bin/python", "-m", "pip", "install",
        "--disable-pip-version-check", SPEC,
    ]


class TestDetect:


    def test_unmarked_base_interpreter_is_plain_system(self, interpreter, tmp_path):
        base = tmp_path / "usr"
        base.mkdir()
        env = interpreter(base)
        assert env.kind is EnvKind.SYSTEM
        assert env.pep668_error is None

    @pytest.mark.parametrize("cfg", [_STDLIB_CFG, _VIRTUALENV_CFG])
    def test_poetry_lock_does_not_own_a_pip_venv(self, interpreter, tmp_path, cfg):
        venv = _project_venv(tmp_path, cfg, "poetry.lock")
        env = interpreter(venv, base=tmp_path / "base")
        assert env.manager is None
        assert env.kind is EnvKind.VENV
        assert plan_install(env, [SPEC]).command == _pip_command(venv)

    def test_poetry_active_owns_a_stdlib_venv_without_a_lockfile(
        self, interpreter, tmp_path
    ):
        venv = _project_venv(tmp_path, _STDLIB_CFG)
        env = interpreter(venv, base=tmp_path / "base", environ={"POETRY_ACTIVE": "1"})
        plan = plan_install(env, [SPEC])
        assert env.kind is EnvKind.PROJECT
        assert env.manager == "poetry"
        assert plan.command is None
        assert "poetry add" in plan.manual

    def test_a_venv_in_poetrys_virtualenv_directory_is_poetry(
        self, interpreter, tmp_path
    ):
        virtualenvs = tmp_path / "virtualenvs"
        venv = _write_venv(virtualenvs / "demo-abcdefgh-py3.12", _VIRTUALENV_CFG)
        env = interpreter(
            venv, base=tmp_path / "base",
            environ={"POETRY_VIRTUALENVS_PATH": str(virtualenvs)},
        )
        plan = plan_install(env, [SPEC])
        assert env.manager == "poetry"
        assert plan.command is None
        assert "poetry add" in plan.manual

    def test_a_symlink_to_a_poetry_virtualenv_is_poetry(self, interpreter, tmp_path):
        virtualenvs = tmp_path / "virtualenvs"
        real = _write_venv(virtualenvs / "demo-abcdefgh-py3.12", _VIRTUALENV_CFG)
        link = tmp_path / "proj" / ".venv"
        link.parent.mkdir()
        try:
            link.symlink_to(real, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symlink creation is unavailable")
        env = interpreter(
            link, base=tmp_path / "base",
            environ={"POETRY_VIRTUALENVS_PATH": str(virtualenvs)},
        )
        assert env.manager == "poetry"
        assert plan_install(env, [SPEC]).command is None

    def test_a_venv_in_poetrys_default_cache_is_poetry(
        self, interpreter, tmp_path, monkeypatch
    ):
        home = tmp_path / "home"
        if os.name == "nt":
            local = home / "AppData" / "Local"
            virtualenvs = local / "pypoetry" / "Cache" / "virtualenvs"
            environ = {"LOCALAPPDATA": str(local)}
        elif sys.platform == "darwin":
            virtualenvs = home / "Library" / "Caches" / "pypoetry" / "virtualenvs"
            monkeypatch.setattr(environment.Path, "home", classmethod(lambda cls: home))
            environ = {}
        else:
            virtualenvs = home / ".cache" / "pypoetry" / "virtualenvs"
            monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
            monkeypatch.setattr(environment.Path, "home", classmethod(lambda cls: home))
            environ = {}
        venv = _write_venv(virtualenvs / "demo-abcdefgh-py3.12", _VIRTUALENV_CFG)
        env = interpreter(venv, base=tmp_path / "base", environ=environ)
        assert env.manager == "poetry"
        assert plan_install(env, [SPEC]).command is None

    def test_poetry_cache_dir_claims_only_its_virtualenvs_child(
        self, interpreter, tmp_path
    ):
        cache = tmp_path / "cache"
        owned = _write_venv(cache / "virtualenvs" / "demo-py3.12", _VIRTUALENV_CFG)
        stranger = _write_venv(cache / "stranger", _VIRTUALENV_CFG)
        owned_env = interpreter(
            owned, base=tmp_path / "base", environ={"POETRY_CACHE_DIR": str(cache)},
        )
        stranger_env = interpreter(
            stranger, base=tmp_path / "base", environ={"POETRY_CACHE_DIR": str(cache)},
        )
        assert owned_env.manager == "poetry"
        assert stranger_env.manager is None

    def test_poetry_virtualenvs_path_expands_cache_dir_placeholder(
        self, interpreter, tmp_path
    ):
        cache = tmp_path / "cache"
        venv = _write_venv(cache / "venvs" / "demo-py3.12", _VIRTUALENV_CFG)
        env = interpreter(
            venv, base=tmp_path / "base",
            environ={
                "POETRY_CACHE_DIR": str(cache),
                "POETRY_VIRTUALENVS_PATH": "{cache-dir}/venvs",
            },
        )
        assert env.manager == "poetry"
        assert plan_install(env, [SPEC]).command is None

    def test_a_resolve_runtime_error_still_allows_lockfile_detection(
        self, interpreter, tmp_path, monkeypatch
    ):
        venv = _project_venv(tmp_path, _STDLIB_CFG, "uv.lock")

        def boom(self, *args, **kwargs):
            raise RuntimeError("Symlink loop from ...")

        monkeypatch.setattr(environment.Path, "resolve", boom)
        env = interpreter(venv, base=tmp_path / "base")
        assert env.manager == "uv"
        assert plan_install(env, [SPEC]).command is None


class TestPlanInstall:
    def test_venv_without_pip_installs_through_uv(self):
        plan = plan_install(_env(EnvKind.VENV, has_pip=False), [SPEC])
        assert plan.command == [
            "/usr/bin/uv", "pip", "install", "--python", "/p/bin/python", SPEC]

    def test_venv_without_pip_or_uv_refuses(self):
        plan = plan_install(_env(EnvKind.VENV, has_pip=False, uv=None), [SPEC])
        assert plan.command is None
        # The hint itself is platform-specific (python3 vs python, bin/activate
        # vs Scripts\Activate.ps1); what matters is that it tells you to build a
        # venv rather than handing back a command.
        assert "-m venv .venv" in plan.manual

    def test_read_only_prefix_refuses(self):
        plan = plan_install(_env(EnvKind.VENV, writable=False), [SPEC])
        assert plan.command is None

    def test_pipx_companions_use_inject(self):
        plan = plan_install(
            _env(EnvKind.TOOL, manager="pipx", has_pip=False), [SPEC, PINNED])
        assert "pipx install --force" in plan.manual
        assert f"pipx inject optics-framework {PINNED}" in plan.manual

    def test_conda_refuses(self):
        plan = plan_install(_env(EnvKind.CONDA, manager="conda"), [SPEC])
        assert plan.command is None
        assert "numpy" in plan.note
