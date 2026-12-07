"""Whether the server may make a request to a URL a tenant supplied.

This is the dangerous half of outbound webhooks. A tenant admin types a URL and
the server then makes an HTTP request to it **from inside the network**, with
whatever reachability the application host has. That is server-side request
forgery regardless of what the admin intended, and the classic targets are
right there: `http://169.254.169.254/latest/meta-data/` on a cloud instance,
`http://127.0.0.1:5432`, anything on the private ranges.

So:

* **https only.** Not a preference — an http webhook puts the signed payload,
  which names a client and a hearing date, on the wire in clear text.
* **No credentials in the URL.** `https://user:pass@host/` would put them in
  every log line that records the endpoint.
* **Default port only.** A webhook receiver on :9000 is indistinguishable from
  an internal service on :9000.
* **Every resolved address must be public.** Not the hostname — the addresses.
  `localtest.me` resolves to 127.0.0.1 and looks like an ordinary domain.
* **Checked again immediately before each send, against the address actually
  connected to.** A hostname that resolved publicly when it was saved can
  resolve to a link-local address an hour later; that is DNS rebinding, and
  validating only at save time is exactly the hole it goes through.
* **No redirects.** A 302 to `http://169.254.169.254/` defeats every check
  above if the client follows it. `deliver()` sets `follow_redirects=False`,
  and a 3xx is recorded as a failure rather than chased.

What this cannot do: an attacker who controls DNS for a genuinely public name
can still point it at an address that becomes internal *after* `resolve()`
returns and before the socket connects. `pinned()` closes that by connecting to
the address that was checked rather than re-resolving the name, which is why
delivery goes to an IP with an explicit Host header and SNI.
"""
from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urlsplit

#: Only these. An http endpoint would carry client-identifying slots in clear.
SCHEMES = ("https",)

#: Only the default https port. Anything else is more likely an internal
#: service than a webhook receiver, and refusing is cheap to explain.
PORTS = (443,)

MAX_URL = 400


class Refused(Exception):
    """The URL may not be requested. The message is shown to the admin."""

    def __init__(self, message: str, code: str = "url_refused") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Target:
    """A URL that passed, and the addresses it passed *as*."""

    url: str
    host: str
    port: int
    path: str
    addresses: tuple[str, ...]


def _public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Whether an address is one the server may talk to.

    `is_global` is the right question and is not quite sufficient on its own:
    it is checked together with the explicit predicates so that a future
    stdlib change to one of them cannot quietly widen this.
    """
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast:
        return False
    if ip.is_reserved or ip.is_unspecified:
        return False
    # IPv4-mapped IPv6 (::ffff:127.0.0.1) is a loopback address wearing a hat.
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        return _public(mapped)
    if getattr(ip, "sixtofour", None) is not None:
        return _public(ip.sixtofour)
    return bool(ip.is_global)


def parse(url: str) -> tuple[str, int, str]:
    """Check everything about a URL that does not require the network."""
    raw = (url or "").strip()
    if not raw:
        raise Refused("Enter the address your automation listens on.", "url_missing")
    if len(raw) > MAX_URL:
        raise Refused(f"That address is longer than {MAX_URL} characters.", "url_too_long")
    try:
        parts = urlsplit(raw)
    except ValueError:
        raise Refused("That is not a valid address.", "url_invalid") from None

    if parts.scheme.lower() not in SCHEMES:
        raise Refused(
            "The address must start with https://. These messages name a client and a "
            "hearing date, so they are not sent over an unencrypted connection.",
            "url_not_https",
        )
    if parts.username or parts.password:
        raise Refused(
            "Remove the username and password from the address. Madhav.ai authenticates "
            "by signing each message, so your receiver does not need them — and they "
            "would be written into every delivery record.",
            "url_has_credentials",
        )
    if parts.fragment:
        raise Refused("Remove the # fragment from the address.", "url_has_fragment")

    try:
        host = parts.hostname
        port = parts.port or 443
    except ValueError:
        raise Refused("That address has an invalid port.", "url_invalid_port") from None
    if not host:
        raise Refused("That address has no host name.", "url_no_host")
    if port not in PORTS:
        raise Refused(
            f"Only port {PORTS[0]} is allowed. An address on another port is more often an "
            "internal service than a webhook receiver.",
            "url_bad_port",
        )
    return host, port, (parts.path or "/") + (f"?{parts.query}" if parts.query else "")


def resolve(url: str) -> Target:
    """Check the URL and every address it resolves to. Raises `Refused`.

    Called when an endpoint is saved **and** immediately before each send. The
    second call is not redundant: DNS answers change.
    """
    host, port, path = parse(url)

    # A literal address skips DNS but not the check.
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal = None
    if literal is not None:
        if not _public(literal):
            raise Refused(_private_message(host), "url_not_public")
        return Target(url.strip(), host, port, path, (str(literal),))

    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise Refused(
            f"The address {host} could not be looked up. Check the spelling, and that the "
            "name is published publicly.",
            "url_dns_failed",
        ) from None
    if not infos:
        raise Refused(f"The address {host} resolved to nothing.", "url_dns_empty")

    addresses: list[str] = []
    for info in infos:
        candidate = info[4][0]
        try:
            ip = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        # Every address, not the first: a name that resolves to one public and
        # one private address must be refused, or the private one is reachable
        # on whichever connection attempt happens to win.
        if not _public(ip):
            raise Refused(_private_message(host), "url_not_public")
        addresses.append(str(ip))

    if not addresses:
        raise Refused(f"The address {host} resolved to nothing usable.", "url_dns_empty")
    return Target(url.strip(), host, port, path, tuple(addresses))


def _private_message(host: str) -> str:
    return (
        f"{host} points to an address inside a private network, so Madhav.ai will not send to "
        "it. A webhook receiver has to be reachable on the public internet over https."
    )


def pinned(target: Target) -> tuple[str, str]:
    """The URL to actually request, and the Host header to send with it.

    Connecting to the *address* that was checked rather than to the name closes
    the window between `resolve()` and the socket connecting, in which the name
    could come to resolve somewhere else. TLS still verifies against the real
    hostname, which the caller passes as `sni_hostname`.
    """
    address = target.addresses[0]
    literal = f"[{address}]" if ":" in address else address
    return f"https://{literal}:{target.port}{target.path}", target.host
