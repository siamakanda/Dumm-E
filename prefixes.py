"""Industry-style decomposition of dial prefixes: Country Code, NPA and NXX."""
from __future__ import annotations

import config


def split_prefix(value, country_code: str | None = None) -> dict:
    """Split a prefix into Country Code / NPA / NXX, preserving malformed remainders.

    The normal format is ``1 + NPA(3) + NXX(3)``. For malformed values the NXX field carries
    the remaining digits after the NPA rather than silently dropping them, so an 8-digit prefix
    like ``12079995`` shows NPA ``207`` and NXX ``9995``.
    """
    cc = str(country_code or config.COUNTRY_CODE)
    raw = "" if value is None else str(value).strip()
    if not raw or not raw.isdigit():
        return {
            "prefix": raw, "normalized": raw, "country_code": "",
            "npa": "", "nxx": "", "valid": False,
        }
    starts = raw.startswith(cc)
    rest = raw[len(cc):] if starts else raw
    return {
        "prefix": raw,
        "normalized": raw if starts else cc + raw,
        "country_code": cc,
        "npa": rest[:3],
        "nxx": rest[3:],
        "valid": starts and len(rest) == 6,
    }
