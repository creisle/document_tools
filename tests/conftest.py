from __future__ import annotations

import sys
from pathlib import Path

# Allow tests to run directly from a source checkout without installing the package.
SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
