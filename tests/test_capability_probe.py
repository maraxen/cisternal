"""Tests for dynamic EP-driven cisternal.probe.capability_probe."""

from __future__ import annotations

import importlib.metadata as im

import pytest

from cisternal.probe.capability_probe import discover_consumer_surfaces, surface_for
from cisternal.telemetry_setting import CONSUMERS_ENTRY_POINT_GROUP, Registration


class _FakeEP:
    def __init__(self, name: str, surface: str) -> None:
        self.name = name
        self._reg = Registration.from_mapping(
            {
                "plugin": name,
                "spans_option": "telemetry_spans",
                "shadow_option": "telemetry_shadow",
                "defaults": {"spans": False, "shadow": False},
                "surface": surface,
            }
        )

    def load(self) -> Registration:
        return self._reg


def test_surface_for_and_discover_use_entry_points(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eps = [
        _FakeEP("alpha", "v3_middleware"),
        _FakeEP("beta", "v2_decorator"),
    ]
    real_eps = im.entry_points
    monkeypatch.setattr(
        im,
        "entry_points",
        lambda **kwargs: eps
        if kwargs.get("group") == CONSUMERS_ENTRY_POINT_GROUP
        else real_eps(**kwargs),  # type: ignore[arg-type]
    )
    assert surface_for("alpha") == "v3_middleware"
    assert surface_for("beta") == "v2_decorator"
    assert surface_for("unregistered") == "v2_decorator"
    assert discover_consumer_surfaces() == {
        "alpha": "v3_middleware",
        "beta": "v2_decorator",
    }
