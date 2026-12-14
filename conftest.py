import sys
from pathlib import Path

# When pytest adds the repository root to sys.path, the root __init__.py can
# shadow the editable-install package. Remove the repo root so the editable
# install resolves `taparash` from `src/taparash/`.
_repo_root = str(Path(__file__).parent.resolve())
sys.path = [p for p in sys.path if str(Path(p).resolve()) != _repo_root]
