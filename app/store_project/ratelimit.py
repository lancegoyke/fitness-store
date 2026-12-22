"""The visitor's address, and cache-counted limits for endpoints allauth doesn't cover.

Production sits behind one proxy, Caddy, which overwrites ``X-Real-IP`` with the
address that connected to it (``caddy/fitness-store.caddy``). Only production
names that header, in ``ALLAUTH_TRUSTED_CLIENT_IP_HEADER``, so allauth's limits
and these ones count the same address. No other address header is ever read:
``X-Forwarded-For`` and friends can be written by the visitor.

A limiter sometimes cannot count: the trusted header is missing or unusable, or
the cache is failing. Each caller chooses with ``fail_closed`` whether that
refuses the request or lets it through. It is never an exception, and never a
bucket shared by everyone.
"""

import ipaddress
import logging

from allauth.account.adapter import get_adapter
from django.core.cache import cache
from django.core.exceptions import PermissionDenied

logger = logging.getLogger("meso.connector")


def _address(request):
    """The address allauth's limits count, or None where allauth would refuse."""
    try:
        address = ipaddress.ip_address(get_adapter().get_client_ip(request))
    except PermissionDenied:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def client_ip(request) -> str | None:
    """The visitor's address, or ``None`` if it cannot be determined."""
    address = _address(request)
    return str(address) if address else None


def _hit(key: str, window: int) -> int | None:
    """Count an attempt against ``key``; the total so far, or None if unknown.

    ``cache.add`` seeds the counter with its TTL and ``incr`` keeps that TTL, so
    this is a fixed window of ``window`` seconds from the first attempt.
    """
    try:
        for _ in range(2):
            # add(), never set(): set() could overwrite a concurrent count.
            cache.add(key, 0, timeout=window)
            try:
                return cache.incr(key)
            except ValueError:  # expired between add() and incr(); seed it again
                continue
    except Exception:  # noqa: BLE001 - a broken cache must not fail the request
        logger.exception("Could not count %s", key)
    return None


def _address_key(request, scope: str) -> str | None:
    """IPv6 counts per /64, as allauth does: a visitor usually holds a whole one."""
    address = _address(request)
    if address is None:
        return None
    if address.version == 6:
        address = ipaddress.ip_network((address, 64), strict=False).network_address
    return f"{scope}:{address}"


def over_limit(key: str, limit: int, window: int, *, fail_closed: bool) -> bool:
    """Count an attempt; True once past ``limit``. Refused attempts count too."""
    count = _hit(key, window)
    return fail_closed if count is None else count > limit


def address_over_limit(
    request, scope: str, limit: int, window: int, *, fail_closed: bool
) -> bool:
    """:func:`over_limit` for the visitor's address."""
    key = _address_key(request, scope)
    if key is None:
        logger.warning("%s: no visitor address to count", scope)
        return fail_closed
    return over_limit(key, limit, window, fail_closed=fail_closed)


def warn_past_limit(request, scope: str, limit: int, window: int) -> None:
    """Count an event for the visitor's address; log once a window when past ``limit``.

    Only for watching: it never refuses anything.
    """
    key = _address_key(request, scope)
    if key and _hit(key, window) == limit + 1:
        logger.warning("%s: more than %d in %d s", key, limit, window)
