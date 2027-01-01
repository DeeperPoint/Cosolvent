"""Unit-test defaults."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.modules.deals import repository as deals_repo


@pytest.fixture(autouse=True)
def _no_deals_by_default(monkeypatch):
    """Unit tests have no database. What a person may read of a profile depends on the deals
    they share with its owner (engine/visibility_engine.py ``relations_to``), so by default a
    viewer has no deals. A test that gives some patches ``list_deals_for_user`` itself, which
    replaces this default."""
    monkeypatch.setattr(deals_repo, "list_deals_for_user", AsyncMock(return_value=[]))
