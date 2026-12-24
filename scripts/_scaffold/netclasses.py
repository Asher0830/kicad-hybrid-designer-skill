"""Single Source of Truth (SSOT) for the 12 canonical NetClasses (stdlib only)."""

from __future__ import annotations

from typing import Any

CANONICAL_NETCLASSES: tuple[str, ...] = (
    "DEFAULT",
    "POWER",
    "RF_50",
    "DIFF_PAIR",
    "USB_DIFF",
    "ETH_DIFF",
    "TMDS_DIFF",
    "CAN_DIFF",
    "LVDS",
    "HS_CLK",
    "SPI",
    "LOGIC",
)
CANONICAL_NETCLASS_SET: frozenset[str] = frozenset(CANONICAL_NETCLASSES)

NETCLASS_REGISTRY: dict[str, dict[str, Any]] = {
    "DEFAULT": {
        "is_diff": False,
        "target_zdiff_ohm": None,
        "target_z0_ohm": None,
        "default_skew_mm": None,
        "hs_90deg": False,
        "hs_return_via": False,
        "hs_3w_crosstalk": False,
        "hybrid_lock_default": False,
        "description": "Default low-speed signals (GPIO, I2C, UART, LEDs)",
    },
    "POWER": {
        "is_diff": False,
        "target_zdiff_ohm": None,
        "target_z0_ohm": None,
        "default_skew_mm": None,
        "hs_90deg": False,
        "hs_return_via": False,
        "hs_3w_crosstalk": False,
        "hybrid_lock_default": False,
        "description": "Power rails and ground trunks (GND, +3V3, +5V, +12V, VM)",
    },
    "RF_50": {
        "is_diff": False,
        "target_zdiff_ohm": None,
        "target_z0_ohm": 50.0,
        "default_skew_mm": None,
        "hs_90deg": True,
        "hs_return_via": True,
        "hs_3w_crosstalk": True,
        "hybrid_lock_default": True,
        "description": "50-ohm single-ended RF and antenna feed traces",
    },
    "DIFF_PAIR": {
        "is_diff": True,
        "target_zdiff_ohm": 90.0,
        "target_z0_ohm": None,
        "default_skew_mm": 0.5,
        "hs_90deg": True,
        "hs_return_via": True,
        "hs_3w_crosstalk": True,
        "hybrid_lock_default": True,
        "description": "Generic impedance-controlled differential pairs (skew <= 0.5 mm)",
    },
    "USB_DIFF": {
        "is_diff": True,
        "target_zdiff_ohm": 90.0,
        "target_z0_ohm": None,
        "default_skew_mm": 1.0,
        "hs_90deg": True,
        "hs_return_via": True,
        "hs_3w_crosstalk": True,
        "hybrid_lock_default": True,
        "description": "90-ohm USB differential pairs (skew <= 1.0 mm ceiling)",
    },
    "ETH_DIFF": {
        "is_diff": True,
        "target_zdiff_ohm": 100.0,
        "target_z0_ohm": None,
        "default_skew_mm": 1.5,
        "hs_90deg": True,
        "hs_return_via": True,
        "hs_3w_crosstalk": True,
        "hybrid_lock_default": True,
        "description": "100-ohm Ethernet differential pairs (skew <= 1.5 mm ceiling)",
    },
    "TMDS_DIFF": {
        "is_diff": True,
        "target_zdiff_ohm": 100.0,
        "target_z0_ohm": None,
        "default_skew_mm": 0.15,
        "hs_90deg": True,
        "hs_return_via": True,
        "hs_3w_crosstalk": True,
        "hybrid_lock_default": True,
        "description": "100-ohm HDMI/DVI TMDS differential pairs (skew <= 0.15 mm)",
    },
    "CAN_DIFF": {
        "is_diff": True,
        "target_zdiff_ohm": 120.0,
        "target_z0_ohm": None,
        "default_skew_mm": 1.0,
        "hs_90deg": False,
        "hs_return_via": False,
        "hs_3w_crosstalk": False,
        "hybrid_lock_default": True,
        "description": "120-ohm CAN/CAN-FD differential pairs (skew <= 1.0 mm)",
    },
    "LVDS": {
        "is_diff": True,
        "target_zdiff_ohm": 100.0,
        "target_z0_ohm": None,
        "default_skew_mm": 0.25,
        "hs_90deg": True,
        "hs_return_via": True,
        "hs_3w_crosstalk": True,
        "hybrid_lock_default": True,
        "description": "100-ohm low-voltage differential signaling pairs (skew <= 0.25 mm)",
    },
    "HS_CLK": {
        "is_diff": False,
        "target_zdiff_ohm": None,
        "target_z0_ohm": 50.0,
        "default_skew_mm": None,
        "hs_90deg": True,
        "hs_return_via": True,
        "hs_3w_crosstalk": True,
        "hybrid_lock_default": True,
        "description": "High-speed clock nets (3W crosstalk clearance)",
    },
    "SPI": {
        "is_diff": False,
        "target_zdiff_ohm": None,
        "target_z0_ohm": 50.0,
        "default_skew_mm": None,
        "hs_90deg": False,
        "hs_return_via": True,
        "hs_3w_crosstalk": True,
        "hybrid_lock_default": False,
        "description": "Synchronous high-speed serial buses (SPI/QSPI, 3W clearance)",
    },
    "LOGIC": {
        "is_diff": False,
        "target_zdiff_ohm": None,
        "target_z0_ohm": None,
        "default_skew_mm": None,
        "hs_90deg": False,
        "hs_return_via": False,
        "hs_3w_crosstalk": False,
        "hybrid_lock_default": False,
        "description": "Sensitive low-voltage digital logic isolated from power/switching nodes",
    },
}

DIFF_PAIR_NETCLASSES: frozenset[str] = frozenset(
    name for name, meta in NETCLASS_REGISTRY.items() if meta["is_diff"]
)
HS_90DEG_NETCLASSES: frozenset[str] = frozenset(
    name for name, meta in NETCLASS_REGISTRY.items() if meta["hs_90deg"]
)
HS_RETURN_VIA_NETCLASSES: frozenset[str] = frozenset(
    name for name, meta in NETCLASS_REGISTRY.items() if meta["hs_return_via"]
)
HS_3W_NETCLASSES: frozenset[str] = frozenset(
    name for name, meta in NETCLASS_REGISTRY.items() if meta["hs_3w_crosstalk"]
)
DIFF_SKEW_DEFAULT_BY_NETCLASS: dict[str, float] = {
    name: float(meta["default_skew_mm"])
    for name, meta in NETCLASS_REGISTRY.items()
    if meta["default_skew_mm"] is not None
}
DEFAULT_HYBRID_LOCK_CLASSES: tuple[str, ...] = tuple(
    name for name in CANONICAL_NETCLASSES if NETCLASS_REGISTRY[name]["hybrid_lock_default"]
)

__all__ = [
    "CANONICAL_NETCLASSES",
    "CANONICAL_NETCLASS_SET",
    "DEFAULT_HYBRID_LOCK_CLASSES",
    "DIFF_PAIR_NETCLASSES",
    "DIFF_SKEW_DEFAULT_BY_NETCLASS",
    "HS_3W_NETCLASSES",
    "HS_90DEG_NETCLASSES",
    "HS_RETURN_VIA_NETCLASSES",
    "NETCLASS_REGISTRY",
]
