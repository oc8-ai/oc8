from __future__ import annotations

import datetime as dt

import pytest

from oc8.world.watch import arrivals
from tests.world.chart import Chart
from tests.world.watch.watching import Watching


@pytest.fixture
async def watching(chart: Chart, monkeypatch: pytest.MonkeyPatch) -> Watching:
    """What was stored just now is looked at without waiting for the clock."""
    monkeypatch.setattr(arrivals, "GRACE", dt.timedelta(0))
    return await Watching(chart).begin()
