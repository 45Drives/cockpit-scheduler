import ast
import importlib
import pkgutil
import sys
from pathlib import Path

import replication


SCRIPTS_DIR = Path(replication.__file__).resolve().parent.parent
PACKAGE_DIR = Path(replication.__file__).resolve().parent


def test_replication_and_live_harness_sources_parse_with_python_36_grammar():
    files = [SCRIPTS_DIR / "replication-script.py"] + sorted(PACKAGE_DIR.rglob("*.py"))
    files += [Path(__file__).with_name(name) for name in
              ("live-scheduler-qa.py", "overnight-cloud-qa.py")]
    assert files
    for path in files:
        # feature_version needs 3.8+; on an older interpreter the native grammar is already 3.6-3.7.
        kwargs = {"feature_version": (3, 6)} if sys.version_info >= (3, 8) else {}
        ast.parse(path.read_text(), filename=str(path), **kwargs)


def test_every_replication_module_imports_without_optional_runtime_tools():
    module_names = [item.name for item in pkgutil.walk_packages(replication.__path__, replication.__name__ + ".")]
    assert module_names
    for module_name in module_names:
        importlib.import_module(module_name)


def test_compatibility_entrypoint_stays_small_and_delegates_to_package():
    entrypoint = SCRIPTS_DIR / "replication-script.py"
    source = entrypoint.read_text()
    assert source.startswith("#!/usr/bin/env python3")
    assert "from replication.main import main" in source
    assert len(source.splitlines()) <= 20

