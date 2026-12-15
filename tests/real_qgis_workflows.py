import importlib
import os
import pathlib
import sys
import tempfile
import unittest

import qgis
from qgis.core import Qgis, QgsApplication, QgsSettings
from real_qgis_smoke import _build_and_extract, qgis_application


def _select_locale() -> None:
    language = os.environ.get("UI_LOCALE", "").strip()
    if language:
        QgsSettings().setValue("locale/userLocale", language)


DEFAULT_MODULES = (
    "real_qgis_cases",
    "real_qgis_network",
    "real_qgis_e2e",
    "real_qgis_agent_bench",
    "real_qgis_plugin_install",
    "real_qgis_controls",
    "real_qgis_visual",
)


def main(modules: tuple[str, ...] = DEFAULT_MODULES) -> int:
    # Windows: QGIS holds its profile databases until the process ends, so the folder outlives the run.
    with tempfile.TemporaryDirectory(prefix="ai-agent-integration-", ignore_cleanup_errors=True) as temporary:
        root = pathlib.Path(temporary)
        package = _build_and_extract(root)
        sys.path.insert(0, os.fspath(package.parent))
        with qgis_application(root):
            for candidate in (
                pathlib.Path(QgsApplication.pkgDataPath()) / "python" / "plugins",
                pathlib.Path(qgis.__file__).resolve().parent.parent / "plugins",
            ):
                if candidate.is_dir():
                    sys.path.append(os.fspath(candidate))
            processing = importlib.import_module("processing.core.Processing")
            processing.Processing.initialize()
            # Before `import ai_agent`: it installs the translator and builds translated constants.
            _select_locale()
            installed = importlib.import_module("ai_agent")
            if pathlib.Path(installed.__file__).resolve().parent != package.resolve():
                raise RuntimeError("Integration tests must import the extracted plugin ZIP")
            suite = unittest.TestSuite(
                unittest.defaultTestLoader.loadTestsFromModule(importlib.import_module(name)) for name in modules
            )
            print(f"Installed-package workflows on QGIS {Qgis.QGIS_VERSION}", flush=True)
            result = unittest.TextTestRunner(verbosity=2).run(suite)
            return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main(tuple(sys.argv[1:]) or DEFAULT_MODULES))
