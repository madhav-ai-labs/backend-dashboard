"""The web provider interface, and whether one is ready.

    status()            -> {"available": bool, "provider": name | None, "reason": sentence | None}
    register(provider)  -> make an adapter known by its name
    active()            -> the configured, registered provider, or None

A provider is a small adapter: it takes one already-sanitised query and returns
results. It is given nothing else, and has no way to ask for more. Which one is
used is configuration (`WEB_RESEARCH_PROVIDER`, with its key and URL); an
adapter must also be registered by code that someone deliberately added and
listed as a processor (`compliance/processors.json`).

There is deliberately no default adapter and no fallback adapter. With none
configured, `status()` says so, and every caller reports the web as not
searched. A name that is configured and not registered is reported as exactly
that, rather than failing later.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from Backend.config import get_settings

NOT_CONFIGURED = "No web research provider is configured on this deployment."


@dataclass(frozen=True)
class WebResult:
    """One thing a provider found. Everything in it is untrusted."""

    title: str
    url: str
    snippet: str = ""
    published: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class WebProvider(Protocol):
    name: str

    def search(self, query: str, *, limit: int = 8) -> list[WebResult]:
        """Search the public web for one sanitised query. Raise on failure."""
        ...


_REGISTRY: dict[str, WebProvider] = {}


def register(provider: WebProvider) -> None:
    _REGISTRY[str(provider.name).strip().lower()] = provider


def unregister(name: str) -> None:
    _REGISTRY.pop(str(name).strip().lower(), None)


def configured_name() -> str:
    return str(getattr(get_settings(), "web_research_provider", "") or "").strip().lower()


def status() -> dict[str, Any]:
    name = configured_name()
    if not name:
        return {"available": False, "provider": None, "reason": NOT_CONFIGURED}
    if name not in _REGISTRY:
        return {"available": False, "provider": name,
                "reason": f"A web research provider is named in configuration (“{name}”) and no adapter for it is "
                          "installed, so the web is not searched."}
    if not str(getattr(get_settings(), "web_research_api_key", "") or "").strip():
        return {"available": False, "provider": name,
                "reason": "The web research provider has no credentials configured, so the web is not searched."}
    return {"available": True, "provider": name, "reason": None}


def active() -> WebProvider | None:
    return _REGISTRY.get(configured_name()) if status()["available"] else None
