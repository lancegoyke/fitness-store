"""The visitor's address, and cache-counted limits for endpoints allauth doesn't cover.

Production sits behind one proxy, Caddy, which overwrites ``X-Real-IP`` with the
address that connected to it (``caddy/fitness-store.caddy``). Only production
names that header, in ``ALLAUTH_TRUSTED_CLIENT_IP_HEADER``, so allauth's limits
and these ones count the same address. No other address header is ever read:
``X-Forwarded-For`` and friends can be written by the visitor.
"""

import ipaddress
import logging

from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger("meso.connector")


def _parse(value):
    try:
        address = ipaddress.ip_address((value or "").strip())
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def _address(request):
    header = getattr(settings, "ALLAUTH_TRUSTED_CLIENT_IP_HEADER", None)
    forwarded = _parse(request.headers.get(header)) if header else None
    return forwarded or _parse(request.META.get("REMOTE_ADDR"))


def client_ip(request) -> str | None:
    """The visitor's address, or ``None`` if it cannot be determined.

    A request without the trusted header did not come through Caddy (the health
    check, a shell in the container), so its own peer address is the right one.
    """
    address = _address(request)
    return str(address) if address else None


def _hit(key: str, window: int) -> int | None:
    """Count an attempt against ``key``; the total so far, or None if unknown.

    ``cache.add`` seeds the counter with its TTL and ``incr`` keeps that TTL, so
    this is a fixed window of ``window`` seconds from the first attempt.
    """
    for _ in range(2):
        # add(), never set(): set() could overwrite a concurrent request's count.
        cache.add(key, 0, timeout=window)
        try:
            return cache.incr(key)
        except ValueError:  # expired between add() and incr(); seed it once more
            continue
    return None


def _address_key(request, scope: str) -> str | None:
    """IPv6 counts per /64, as allauth does: a visitor usually holds a whole one."""
    address = _address(request)
    if address is None:
        return None
    if address.version == 6:
        address = ipaddress.ip_network((address, 64), strict=False).network_address
    return f"{scope}:{address}"


def over_limit(key: str, limit: int, window: int) -> bool:
    """Count an attempt; True once past ``limit``. Refused attempts count too."""
    count = _hit(key, window)
    return count is None or count > limit


def address_over_limit(request, scope: str, limit: int, window: int) -> bool:
    """:func:`over_limit` for the visitor's address."""
    key = _address_key(request, scope)
    return key is not None and over_limit(key, limit, window)


def warn_past_limit(request, scope: str, limit: int, window: int) -> None:
    """Count an event for the visitor's address; log once a window when past ``limit``.

    Only for watching: it never refuses anything, and never raises.
    """
    try:
        key = _address_key(request, scope)
        if key and _hit(key, window) == limit + 1:
            logger.warning("%s: more than %d in %d s", key, limit, window)
    except Exception:  # noqa: BLE001 - a broken cache must not fail the request
        logger.exception("Could not count %s", scope)
