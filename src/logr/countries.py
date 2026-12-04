"""Country names to ISO 3166-1 alpha-2 codes, for sources that send a name.

Devfolio sends ``"country": "India"`` and Luma ``"country": "United States"``;
``Place.country_code`` wants ``"IN"`` and ``"US"``. The table covers the
countries hackathons on the five sources are held in, plus the usual short
forms. A name it doesn't know gives None: Logr leaves the country unknown
rather than guess, and adding a line here fixes it.
"""

from __future__ import annotations

import re

_ISO2 = re.compile(r"[A-Za-z]{2}")

# lower-case name -> ISO 3166-1 alpha-2
NAMES: dict[str, str] = {
    "argentina": "AR", "australia": "AU", "austria": "AT", "bangladesh": "BD", "belgium": "BE", "brazil": "BR",
    "canada": "CA", "chile": "CL", "china": "CN", "colombia": "CO", "czech republic": "CZ", "czechia": "CZ",
    "denmark": "DK", "egypt": "EG", "estonia": "EE", "finland": "FI", "france": "FR", "germany": "DE",
    "ghana": "GH", "greece": "GR", "hong kong": "HK", "hungary": "HU", "india": "IN", "indonesia": "ID",
    "ireland": "IE", "israel": "IL", "italy": "IT", "japan": "JP", "kenya": "KE", "korea": "KR",
    "south korea": "KR", "republic of korea": "KR", "malaysia": "MY", "mexico": "MX", "nepal": "NP",
    "netherlands": "NL", "the netherlands": "NL", "new zealand": "NZ", "nigeria": "NG", "norway": "NO",
    "pakistan": "PK", "philippines": "PH", "poland": "PL", "portugal": "PT", "qatar": "QA", "romania": "RO",
    "saudi arabia": "SA", "singapore": "SG", "south africa": "ZA", "spain": "ES", "sri lanka": "LK",
    "sweden": "SE", "switzerland": "CH", "taiwan": "TW", "thailand": "TH", "turkey": "TR", "türkiye": "TR",
    "ukraine": "UA", "united arab emirates": "AE", "uae": "AE", "united kingdom": "GB", "uk": "GB",
    "great britain": "GB", "england": "GB", "scotland": "GB", "wales": "GB", "northern ireland": "GB",
    "united states": "US", "united states of america": "US", "usa": "US", "u.s.a.": "US", "u.s.": "US",
    "us": "US", "america": "US", "vietnam": "VN", "viet nam": "VN",
}


def country_code(value: object) -> str | None:
    """``"India"``, ``"india "``, ``"in"`` -> ``"IN"``; ``"UK"`` -> ``"GB"``. None when unknown."""
    if not isinstance(value, str):
        return None
    v = " ".join(value.split()).lower()
    if v in NAMES:
        return NAMES[v]
    return v.upper() if _ISO2.fullmatch(v) else None
