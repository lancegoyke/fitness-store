"""The visitor's address, and cache-counted limits for endpoints allauth doesn't cover.

Production sits behind one proxy, Caddy, which overwrites ``X-Real-IP`` with the
address that connected to it (``caddy/fitness-store.caddy``). Only production
names that header, in ``ALLAUTH_TRUSTED_CLIENT_IP_HEADER``, so allauth's limits
and these ones count the same address. No other address header is ever read:
``X-Forwarded-For`` and friends can be written by the visitor.
"""

import ipaddress

from django.conf import settings
from django.core.cache import cache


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


def over_limit(key: str, limit: int, window: int, *, count: bool = True) -> bool:
    """Count an attempt against ``key``; True once past ``limit`` per ``window`` s.

    ``cache.add`` seeds the counter with its TTL and ``incr`` keeps that TTL, so
    this is a fixed window from the first attempt. Refused attempts count too.
    ``count=False`` only asks whether the budget is already spent.
    """
    if not count:
        return cache.get(key, 0) >= limit
    for _ in range(2):
        # add(), never set(): set() could overwrite a concurrent request's count.
        cache.add(key, 0, timeout=window)
        try:
            return cache.incr(key) > limit
        except ValueError:  # expired between add() and incr(); seed it once more
            continue
    return True


def address_over_limit(
    request, scope: str, limit: int, window: int, *, count: bool = True
) -> bool:
    """:func:`over_limit` for the visitor's address.

    IPv6 counts per /64, as allauth does: one visitor usually holds a whole /64.
    """
    address = _address(request)
    if address is None:
        return False
    if address.version == 6:
        address = ipaddress.ip_network((address, 64), strict=False).network_address
    return over_limit(f"{scope}:{address}", limit, window, count=count)
