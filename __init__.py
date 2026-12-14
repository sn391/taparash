"""Repository-root compatibility shim for local development.

The published package now lives under `src/taparash/`. When the repository root
itself is imported as `taparash`, this shim redirects imports to the real source
package so local development still behaves like the installed package.
"""

import importlib.util
import sys
from pathlib import Path

_repo_root = Path(__file__).parent
_pkg_dir = str(_repo_root / "src" / "taparash")
_pkg_init = str(_repo_root / "src" / "taparash" / "__init__.py")

spec = importlib.util.spec_from_file_location(
    "taparash",
    _pkg_init,
    submodule_search_locations=[_pkg_dir],
)

if spec and spec.loader:
    _module = importlib.util.module_from_spec(spec)
    _module.__path__ = [_pkg_dir]
    _module.__package__ = "taparash"
    sys.modules["taparash"] = _module
    spec.loader.exec_module(_module)
