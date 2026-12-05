"""Tool modules. Every module in this folder whose name does not start with "_" is loaded at start-up
and its `register(mcp)` function is called. Add your own file here - see tools/README.md."""
from __future__ import annotations

import importlib
import logging
import os
import pkgutil

log = logging.getLogger("mcp")


def register_all(mcp) -> list[str]:
    disabled = {m.strip() for m in os.environ.get("DISABLED_TOOL_MODULES", "").split(",") if m.strip()}
    loaded = []
    for mod in sorted(pkgutil.iter_modules(__path__), key=lambda m: m.name):
        if mod.name.startswith("_") or mod.name in disabled:
            continue
        module = importlib.import_module(f"{__name__}.{mod.name}")
        if hasattr(module, "register"):
            module.register(mcp)
            loaded.append(mod.name)
    log.info("tool modules loaded: %s", ", ".join(loaded))
    return loaded
