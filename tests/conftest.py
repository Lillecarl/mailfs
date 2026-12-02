from __future__ import annotations

import pytest


@pytest.fixture
def anyio_backend() -> str:
    # pyfuse3's loop. Everything here must run on it.
    return "trio"
