"""Use the suite runner's import roots for unittest discovery from the repository root."""

import sys
from pathlib import Path

from scripts.run_all_tests import PACKAGES, SUITES

sys.path[:0] = [str(Path(__file__).parent), *(str(PACKAGES / p) for p in ("hub-gateway", *SUITES["hub-gateway"]))]
