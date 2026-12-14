"""Pytest configuration: inject deterministic non-blocking idle_seconds_provider by default so tests never hang on headless Quartz WindowServer IPC."""

from __future__ import annotations

import os
import pytest

from mac_hybrid_mcp.presence import PresenceCoordinator


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "quartz_live: run against real macOS Quartz HID idle query without deterministic stub")


@pytest.fixture(autouse=True)
def _deterministic_hid_idle_provider(request: pytest.FixtureRequest):
    if "quartz_live" in request.keywords:
        PresenceCoordinator.set_default_idle_provider(None)
        yield
        PresenceCoordinator.set_default_idle_provider(None)
        return

    prev_env = os.environ.get("MCP_DISABLE_QUARTZ_HID_POLL")
    os.environ["MCP_DISABLE_QUARTZ_HID_POLL"] = "1"
    PresenceCoordinator.set_default_idle_provider(lambda: 90.0)
    try:
        yield
    finally:
        PresenceCoordinator.set_default_idle_provider(None)
        if prev_env is None:
            os.environ.pop("MCP_DISABLE_QUARTZ_HID_POLL", None)
        else:
            os.environ["MCP_DISABLE_QUARTZ_HID_POLL"] = prev_env
