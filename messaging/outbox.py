"""Outbound messages: invitations and verification codes.

Every message is written to `outbound_messages` inside the transaction that
created it, then delivered by SMTP when a host is configured. With no SMTP
host (local development, the test suites) messages stay queued — nothing is
silently dropped and nothing pretends to have been sent. Bodies may contain
one-time codes, so they are never logged.
"""
from __future__ import annotations

import logging
import smtplib
from email.message import EmailMessage
from typing import Any

from Backend.config import get_settings
from Backend.db import execute, fetch_all

log = logging.getLogger("madhav.messaging")


def queue(cur, *, recipient: str, kind: str, subject: str, body: str,
          organization_id: int | None = None) -> str:
    cur.execute(
        """
        INSERT INTO outbound_messages (organization_id, recipient, kind, subject, body)
        VALUES (%s, %s, %s, %s, %s) RETURNING message_uid::text AS uid
        """,
        [organization_id, recipient, kind, subject, body],
    )
    return cur.fetchone()["uid"]


def smtp_configured() -> bool:
    return bool(get_settings().smtp_host)


def deliver_pending(limit: int = 50) -> dict[str, Any]:
    """Send queued messages. A no-op (reported) when SMTP is not configured."""
    if not smtp_configured():
        return {"sent": 0, "failed": 0, "configured": False}
    s = get_settings()
    sent = failed = 0
    rows = fetch_all(
        "SELECT id, recipient, subject, body FROM outbound_messages WHERE status = 'queued' "
        "AND attempts < 5 ORDER BY id LIMIT %s", [limit])
    if not rows:
        return {"sent": 0, "failed": 0, "configured": True}
    try:
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15) as smtp:
            if s.smtp_starttls:
                smtp.starttls()
            if s.smtp_username:
                smtp.login(s.smtp_username, s.smtp_password or "")
            for row in rows:
                msg = EmailMessage()
                msg["From"] = s.smtp_from
                msg["To"] = row["recipient"]
                msg["Subject"] = row["subject"]
                msg.set_content(row["body"])
                try:
                    smtp.send_message(msg)
                    execute("UPDATE outbound_messages SET status = 'sent', sent_at = NOW(), "
                            "attempts = attempts + 1 WHERE id = %s", [row["id"]])
                    sent += 1
                except Exception as exc:
                    execute("UPDATE outbound_messages SET attempts = attempts + 1, last_error = %s, "
                            "status = CASE WHEN attempts + 1 >= 5 THEN 'failed' ELSE 'queued' END "
                            "WHERE id = %s", [type(exc).__name__, row["id"]])
                    failed += 1
    except Exception as exc:
        log.warning("SMTP delivery unavailable: %s", type(exc).__name__)
    return {"sent": sent, "failed": failed, "configured": True}


def try_deliver() -> None:
    """Best-effort immediate delivery after a commit. Never raises."""
    try:
        deliver_pending(limit=10)
    except Exception:
        return
