"""Refuse to start in a configuration that must not serve real users.

`AUTH_DISABLED` defaults to true: with it on, every request is answered as the
development user, with no sign-in at all. That default is what lets the product
run on a laptop with one command, and it is exactly the wrong way to fail
anywhere else — a deployment that forgot one variable would be serving every
workspace to anyone who could reach it, and nothing would look broken.

So the switch is tied to `ENVIRONMENT`. Outside a local environment, sign-in
enforcement off is a startup error, not a setting. The other checks here are
warnings: each is a control that a real deployment almost certainly wants, and
each has a legitimate reason to be otherwise, so they are said loudly and left
to the operator.
"""
from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("madhav.security")

#: Where running without sign-in is acceptable.
LOCAL_ENVIRONMENTS = frozenset({"local", "development", "dev", "test", "testing"})


class UnsafeConfiguration(RuntimeError):
    """The process must not start like this."""


def is_local(settings: Any) -> bool:
    return str(getattr(settings, "environment", "local") or "local").strip().lower() in LOCAL_ENVIRONMENTS


def check(settings: Any) -> list[str]:
    """Raise `UnsafeConfiguration`, or return the warnings worth logging."""
    if is_local(settings):
        return []
    environment = str(settings.environment)
    if settings.auth_disabled:
        raise UnsafeConfiguration(
            f"AUTH_DISABLED=true with ENVIRONMENT={environment!r}. Without sign-in every request is answered as "
            "one built-in user, with no boundary between workspaces. Set AUTH_DISABLED=false, or set ENVIRONMENT "
            "to 'local' if this really is a development machine.")
    warnings: list[str] = []
    if not settings.session_cookie_secure:
        warnings.append("SESSION_COOKIE_SECURE=false: the session cookie can travel over plain HTTP.")
    if "*" in settings.cors_origins:
        warnings.append("CORS_ORIGINS=*: any website may call this API (without credentials).")
    if int(settings.anonymous_rate_per_minute) <= 0:
        warnings.append("ANONYMOUS_RATE_PER_MINUTE=0: sign-in and the public routes are not rate limited.")
    if not settings.platform_require_2fa:
        warnings.append("PLATFORM_REQUIRE_2FA=false: platform staff can act with a password alone.")
    if not settings.email_verification_required:
        warnings.append("EMAIL_VERIFICATION_REQUIRED=false: an account can be used under an address nobody "
                        "confirmed.")
    elif not getattr(settings, "smtp_host", None):
        warnings.append("SMTP_HOST is not set: confirmation codes are queued and never sent, so nobody who "
                        "registers can finish.")
    return warnings


def enforce(settings: Any) -> None:
    """Called once at import of the application. Logs warnings; raises if unsafe."""
    for warning in check(settings):
        log.warning("configuration: %s", warning)
