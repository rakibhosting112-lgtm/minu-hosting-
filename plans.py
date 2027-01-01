"""Hosting subscriptions.

A user can hold several packages at the same time. Each subscription keeps its
own expiry, and the limits the user gets are the sum of the packages that are
still valid.
"""
import datetime
import math
from typing import List, Optional

from json_db import db


def parse_iso(value) -> Optional[datetime.datetime]:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def days_left(expires: Optional[datetime.datetime]) -> Optional[int]:
    if not expires:
        return None
    return max(0, math.ceil((expires - datetime.datetime.now()).total_seconds() / 86400))


def active_subscriptions(user: dict, now: Optional[datetime.datetime] = None) -> List[dict]:
    now = now or datetime.datetime.now()
    active = []
    for sub in user.get("subscriptions") or []:
        expires = parse_iso(sub.get("expires_at"))
        if expires and expires > now:
            active.append({**sub, "expires": expires})
    return active


def describe(sub: dict) -> dict:
    """An admin override wins, then the live package, then the value stored on the subscription."""
    package = db.get_package(sub.get("package_id")) or {}

    def value(key: str, cast):
        override = sub.get(f"override_{key}")
        if override is not None:
            return cast(override)
        return cast(package.get(key) or sub.get(key) or 0)

    return {
        "package_id": sub.get("package_id"),
        "name": package.get("name") or sub.get("package_name") or sub.get("package_id"),
        "bot_limit": value("bot_limit", int),
        "cpu_cores": value("cpu_cores", float),
        "ram_mb": value("ram_mb", int),
        "disk_mb": value("disk_mb", int),
        "started_at": sub.get("started_at"),
        "expires_at": sub.get("expires_at"),
        "expires": sub.get("expires"),
    }


def totals(user: dict, now: Optional[datetime.datetime] = None) -> dict:
    subscriptions = [describe(sub) for sub in active_subscriptions(user, now)]
    expiries = [s["expires"] for s in subscriptions if s["expires"]]
    starts = [parse_iso(s["started_at"]) for s in subscriptions]
    starts = [s for s in starts if s]

    return {
        "subscriptions": subscriptions,
        "is_active": bool(subscriptions),
        "bot_limit": sum(s["bot_limit"] for s in subscriptions),
        "cpu_cores": round(sum(s["cpu_cores"] for s in subscriptions), 2),
        "ram_mb": sum(s["ram_mb"] for s in subscriptions),
        "disk_mb": sum(s["disk_mb"] for s in subscriptions),
        "expires": max(expiries) if expiries else None,
        "next_expires": min(expiries) if expiries else None,
        "started": min(starts) if starts else None,
    }
