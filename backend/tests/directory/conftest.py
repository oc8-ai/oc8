from __future__ import annotations

import pytest

from tests.conftest import AppSessionFactory
from tests.directory.rows import Firm, firm


@pytest.fixture
async def acme(app_session: AppSessionFactory) -> Firm:
    return await firm(app_session)
