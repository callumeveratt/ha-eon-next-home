"""Fixtures for the E.ON Next tests."""

import pytest

pytest_plugins = ["pytest_homeassistant_custom_component"]


@pytest.fixture(autouse=True)
def isolate_interval_store(monkeypatch, tmp_path):
    """Each test owns its disk store, as it does its recorder database."""
    from custom_components.eon_next_home.intervals import IntervalStore

    original = IntervalStore.__init__

    def init(self, hass, entry_id):
        original(self, hass, entry_id)
        self.path = str(tmp_path / f"intervals_{entry_id}.sqlite3")

    monkeypatch.setattr(IntervalStore, "__init__", init)
