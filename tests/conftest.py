import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["LLM_MODE"] = "offline"

from app.config import Settings  # noqa: E402
from app.platform import Platform  # noqa: E402


@pytest.fixture
def platform(tmp_path):
    return Platform(Settings(tmp_path / "rt"), fresh=True)


@pytest.fixture
def make_platform(tmp_path):
    def _make(overrides=None, name="rt2"):
        return Platform(Settings(tmp_path / name), fresh=True, sandbox_overrides=overrides)
    return _make
