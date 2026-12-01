"""Channel adapters, behind one interface (`base.Adapter`).

    in_app.py   a row in `notifications` — never a client, never needs consent
    email.py    a row in `outbound_messages` — the worker does the talking

`whatsapp.py` and `sms.py` are not written. `for_channel` returns `None` for
them, and `policy._channel_ready` refuses them earlier with
`channel_not_configured`, so an event that names WhatsApp degrades to the
channels that exist instead of failing. **That is the founder's rule, not a
convenience**: a firm without its own verified sender falls back to email and
in-app, never to a shared Madhav.ai number.
"""
from __future__ import annotations

from Backend.client_comms.channels.base import Adapter, Capabilities, Receipt
from Backend.client_comms.channels.email import ADAPTER as EMAIL
from Backend.client_comms.channels.in_app import ADAPTER as IN_APP

ADAPTERS: dict[str, Adapter] = {
    "in_app": IN_APP,
    "email": EMAIL,
}


def for_channel(channel: str) -> Adapter | None:
    """The adapter, or `None` when the channel has none yet."""
    return ADAPTERS.get(channel)


def capabilities() -> list[dict]:
    """What each channel can report, for the API and the UI.

    The UI needs this to avoid claiming a state a channel cannot observe, so it
    is served rather than duplicated in the frontend.
    """
    out = []
    for name, adapter in sorted(ADAPTERS.items()):
        caps = adapter.capabilities()
        out.append({
            "channel": caps.channel,
            "reports": sorted(caps.reports),
            "requires_consent": caps.requires_consent,
            "requires_approved_template": caps.requires_approved_template,
            "configured": True,
        })
    # Named, and honestly unavailable, so the UI can explain rather than hide.
    for name in ("whatsapp", "sms"):
        out.append({"channel": name, "reports": [], "requires_consent": True,
                    "requires_approved_template": name == "whatsapp",
                    "configured": False})
    return out


__all__ = ["Adapter", "Capabilities", "Receipt", "ADAPTERS", "for_channel", "capabilities"]
