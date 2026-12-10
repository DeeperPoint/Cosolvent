"""Preset registry for CLI wizard."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from cli.presets.agriculture import get_preset as agriculture_preset
from cli.presets.professional_services import get_preset as professional_services_preset

PRESETS: dict[str, Callable[[], dict[str, Any]]] = {
    "agriculture": agriculture_preset,
    "professional_services": professional_services_preset,
}
