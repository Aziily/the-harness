"""Connected places, chats, local Commons, external channels, feeds, calendar, and showcase."""

from __future__ import annotations

import importlib

_SUBMODULES = frozenset({
    "places",
    "chats",
    "commons",
    "channels",
    "feeds",
    "calendar",
    "showcase",
    "world_engine",
    "world_kernel",
    "open_objects",
})


def __getattr__(name: str):
    if name in _SUBMODULES:
        return importlib.import_module(f"{__name__}.{name}")
    # Preserve legacy `from harness_agent.places import ...` / `harness_agent.places.<attr>`
    # by delegating to the canonical `harness_agent.places.places` module object.
    module = importlib.import_module(f"{__name__}.places")
    return getattr(module, name)
