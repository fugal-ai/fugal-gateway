"""The per-key settings switches (both off by default, waiting for the web database's
columns) and, since 2026-12-14 (launch gate 11), the supplier-list switch. Presets were
removed: FUGAL_GATEWAY_DEFAULT_PRESET is retired (named at start, never read)."""

from __future__ import annotations

import pytest

from fugal_gateway.config import GATEWAY_ENV, RETIRED_ENV, ConfigError, GatewayConfig

NAMES = (
    "FUGAL_GATEWAY_KEY_SETTINGS",
    "FUGAL_GATEWAY_KEY_SUPPLIERS",
    "FUGAL_GATEWAY_SETTLE_DETAIL",
)


def test_defaults():
    c = GatewayConfig.from_env({})
    assert (c.key_settings, c.key_suppliers, c.settle_detail) == (False, False, False)
    assert not hasattr(c, "default_preset")


def test_the_switches_and_their_declarations():
    c = GatewayConfig.from_env(
        {
            "FUGAL_GATEWAY_KEY_SETTINGS": "1",
            "FUGAL_GATEWAY_KEY_SUPPLIERS": "1",
            "FUGAL_GATEWAY_SETTLE_DETAIL": "1",
        }
    )
    assert c.key_settings and c.key_suppliers and c.settle_detail
    assert all(n in GATEWAY_ENV for n in NAMES)


@pytest.mark.parametrize("value", ["best", "direct", "zdr", "anything"])
def test_the_default_preset_is_retired_and_never_read(value):
    assert "FUGAL_GATEWAY_DEFAULT_PRESET" in RETIRED_ENV
    assert "FUGAL_GATEWAY_DEFAULT_PRESET" not in GATEWAY_ENV
    c = GatewayConfig.from_env({"FUGAL_GATEWAY_DEFAULT_PRESET": value})  # never a stop
    assert c == GatewayConfig.from_env({})


def test_key_settings_without_settle_detail_refuses_to_start():
    with pytest.raises(ConfigError, match="FUGAL_GATEWAY_SETTLE_DETAIL=1"):
        GatewayConfig.from_env({"FUGAL_GATEWAY_KEY_SETTINGS": "1"})
    c = GatewayConfig.from_env({"FUGAL_GATEWAY_SETTLE_DETAIL": "1"})  # the other way is fine
    assert c.settle_detail and not c.key_settings


def test_key_suppliers_without_key_settings_refuses_to_start():
    with pytest.raises(ConfigError, match="FUGAL_GATEWAY_KEY_SETTINGS=1"):
        GatewayConfig.from_env(
            {"FUGAL_GATEWAY_KEY_SUPPLIERS": "1", "FUGAL_GATEWAY_SETTLE_DETAIL": "1"}
        )
