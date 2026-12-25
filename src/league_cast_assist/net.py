"""How LCA talks to servers on the internet. Every web client is made with ``options``."""

from __future__ import annotations

import ssl
from functools import lru_cache
from typing import Any

import certifi

from league_cast_assist import __version__

USER_AGENT = f"LeagueCastAssist/{__version__}"


@lru_cache(maxsize=1)
def ssl_context() -> ssl.SSLContext:
    """Trusts what Windows trusts, as the browser does, and the usual authorities.

    Antivirus programs that look into HTTPS put their own certificate into the Windows
    store. httpx alone would not know it, and LCA could reach nothing on such a PC.
    """
    context = ssl.create_default_context()
    context.load_verify_locations(certifi.where())
    return context


def options(**extra: Any) -> dict[str, Any]:
    headers = {"User-Agent": USER_AGENT, **extra.pop("headers", {})}
    return {"verify": ssl_context(), "headers": headers, **extra}
