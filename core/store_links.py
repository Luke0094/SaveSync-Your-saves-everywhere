"""
SaveSync - store links as they are kept, shown and opened.

A DLsite page is always asked for in English: ``locale=en_US`` at the end of its address, whatever locale it was
pasted or scraped with (a ``locale=`` already there is replaced). Without it the site answers in Japanese - in the
browser a link opens, and in what SaveSync reads off it. The site's API calls are left alone: they are not pages,
and each says which locale it wants on its own.
"""
from __future__ import annotations

import urllib.parse

_ENGLISH = "locale=en_US"


def is_dlsite_page(url) -> bool:
    """True for a web page on DLsite (www.dlsite.com and its other hosts), not one of its API calls."""
    try:
        parts = urllib.parse.urlsplit(str(url or "").strip())
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return (parts.scheme.lower() in ("http", "https")
            and (host == "dlsite.com" or host.endswith(".dlsite.com"))
            and "/api/" not in parts.path.lower())


def dlsite_english(url) -> str:
    """*url* asking for DLsite's English page when it is a DLsite page; any other address as it was given.

    The rest of the query is kept as it is, in its order; the locale goes last."""
    u = str(url or "").strip()
    if not is_dlsite_page(u):
        return u
    parts = urllib.parse.urlsplit(u)
    rest = [p for p in parts.query.split("&") if p and not p.lower().startswith("locale=")]
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "&".join(rest + [_ENGLISH]),
                                    parts.fragment))


def english_links(urls) -> list[str]:
    """:func:`dlsite_english` of each link, in order, empty ones dropped and each page once (the same DLsite page
    with and without a locale is one)."""
    out: list[str] = []
    for u in urls or ():
        u = dlsite_english(u)
        if u and u not in out:
            out.append(u)
    return out
