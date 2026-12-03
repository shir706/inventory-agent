"""Client setup. Secrets are read, never printed or included in tool arguments."""

from __future__ import annotations

import os
from typing import Any


def _read_secret(name: str) -> str | None:
    value = os.environ.get(name)
    if value:
        return value
    try:
        from google.colab import userdata  # type: ignore[import-not-found]

        value = userdata.get(name)
        return value if isinstance(value, str) and value else None
    except Exception:
        # Colab's userdata.get raises when a secret is not defined; keep the
        # failure path quiet so neither values nor provider diagnostics leak.
        return None


def create_inventory_service() -> Any:
    """Create InventoryService from environment variables or Colab Secrets."""
    url = _read_secret("SUPABASE_URL")
    key = _read_secret("SUPABASE_KEY")
    if not url or not key:
        raise RuntimeError(
            "Set SUPABASE_URL and SUPABASE_KEY in the environment or Colab Secrets. "
            "Values are never printed."
        )
    from supabase import create_client

    from .service import InventoryService

    service = InventoryService(create_client(url, key))
    seed = _read_secret("INVENTORY_MESSAGE_SEED")
    if seed is not None:
        try:
            service.set_message_seed(int(seed.strip()))
        except (ValueError, TypeError):
            raise RuntimeError("INVENTORY_MESSAGE_SEED must be an integer.") from None
    return service
