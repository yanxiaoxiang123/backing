"""Intraday paper-engine interval setting (PAPER_INTRADAY_INTERVAL_S)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import Settings


def _settings() -> Settings:
    # Ignore backend/.env so the test only depends on the explicit environment
    # manipulated below.
    return Settings(_env_file=None)


def test_default_intraday_interval_is_three_seconds(monkeypatch):
    monkeypatch.delenv("PAPER_INTRADAY_INTERVAL_S", raising=False)
    assert _settings().PAPER_INTRADAY_INTERVAL_S == 3.0


def test_env_overrides_intraday_interval(monkeypatch):
    monkeypatch.setenv("PAPER_INTRADAY_INTERVAL_S", "1.5")
    assert _settings().PAPER_INTRADAY_INTERVAL_S == 1.5


def test_rejects_non_positive_interval(monkeypatch):
    monkeypatch.setenv("PAPER_INTRADAY_INTERVAL_S", "0")
    with pytest.raises(ValidationError):
        _settings()
