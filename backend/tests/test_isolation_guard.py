"""The autouse `_isolated_data_dir` fixture in conftest.py keeps every test away
from the live stores and from Frank's real directories. A test module that
defines a fixture with the same name silently REPLACES it, dropping all of that
(2026-11-28: four files did, so route tests scanned the real workspace into
12 GB of temp blobs and wrote sessions into the live sidebar)."""
import pathlib
import re

from backend import changes, config, projects_store, sessions_store

TESTS = pathlib.Path(__file__).parent


def test_no_module_overrides_the_shared_isolation_fixture():
    offenders = sorted(
        p.name for p in TESTS.glob("test_*.py")
        if re.search(r"^\s*(async\s+)?def _isolated_data_dir\b", p.read_text(encoding="utf-8"), re.M))
    assert offenders == []


def test_shared_isolation_is_active(tmp_path):
    assert changes.DEFAULT_CONFIG["roots"] == []
    assert config.DATA_DIR == tmp_path / "data"
    assert sessions_store._STORE_FILE.parent == tmp_path
    assert projects_store._STORE_FILE.parent == tmp_path
