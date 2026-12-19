"""Is a newer version of a game out? An opt-in look, now and then, at the pages the game's card links to.

The player ticks "keep me posted" in the Add/Edit panel - only once the card shows a version, which is what every
look is measured against. From then on, every 7 to 15 days (a random day in that span, one game at a time, never
while another look runs), the game's own pages are asked:

  - DLsite (the product code in the store link or the program's name): the work's changelog, read in English -
    each line's date, kinds and text, lines about the price alone left out; a work with no changelog, the date its
    files were last updated (product.json, contents[*].update_date - not the page's own date, which a sale or a new
    picture moves);
  - itch.io (an itch page in the store link): the devlog's posts, whose titles carry the version;
  - Steam (the app id): the developer's announcements, those whose title carries a version;
  - the forum thread (a thread in the store link): its title - version and name. Forums sit behind an anti-bot
    check, and a look nobody asked for never opens the browser to pass it (core.browser_check): the forum is read
    only when the player asks for a look from the card's menu;
  - any other page among the store links, whatever site it is - the player chose it as the game's source: the
    version its title names. One behind an anti-bot check is skipped by the looks nobody asked for, like the forum.

What is found is news when it names a version newer than the card's, or - for DLsite, which names none - when the
files changed after the first look. It shows on the card until the player has read it (OK): an announcement read is
never shown again. The opt-in, what was read and what is waiting follow the game to the player's other PCs
(GameEntry.update_watch); when the next look is due stays on this PC (update_checks.json), so rescheduling it does not
count as a change of the library.
"""
import json
import logging
import random
import re
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

logger = logging.getLogger(__name__)

MIN_DAYS, MAX_DAYS = 7, 15
_RETRY_S = 6 * 3600              # a look that reached nothing at all is tried again sooner
_LOCK = threading.Lock()         # one look at a time, whoever starts it

_STEAM_APP_RE = re.compile(r"store\.steampowered\.com/app/(\d+)", re.IGNORECASE)
_DLSITE_RE = re.compile(r"dlsite\.com/([a-z]+)/(?:work|announce)/=/product_id/((?:RJ|RE|VJ|BJ)\d{4,10})", re.IGNORECASE)
_DLSITE_CODE_RE = re.compile(r"(?<![A-Za-z0-9])((?:RJ|RE|VJ)\d{4,10})(?![0-9])", re.IGNORECASE)
_ITCH_RE = re.compile(r"^https?://([a-z0-9-]+)\.itch\.io/([a-z0-9_-]+)", re.IGNORECASE)
_FORUM_RE = re.compile(r"^https?://(?:www\.)?f95zone\.to/threads/[^\s,]+", re.IGNORECASE)


# ── What the player opted into (GameEntry.update_watch) ──────────────────────

def watch_of(entry) -> dict:
    w = getattr(entry, "update_watch", None)
    return dict(w) if isinstance(w, dict) else {}


def is_watched(entry) -> bool:
    return bool(watch_of(entry).get("on"))


def card_version(entry) -> str:
    from core.library import game_version
    try:
        return game_version(entry) or ""
    except Exception:
        return ""


def ready(entry) -> bool:
    """*entry* is watched and can be looked at: a page to ask and a version on the card to measure against. The
    opt-in follows the game to other PCs, the version typed by hand belongs to one program: where the card shows
    no version (another PC, a renamed folder) nothing is looked at, and nothing is announced."""
    return is_watched(entry) and checkable(entry) and bool(card_version(entry))


def pending_news(entry):
    """The announcement waiting for the player on *entry*'s card ({source, title, version, url, at, mark}), or None:
    none found, already read, or the card's version has caught up with it."""
    w = watch_of(entry)
    news = w.get("found")
    if not w.get("on") or not isinstance(news, dict) or not news.get("mark"):
        return None
    if news["mark"] in (w.get("dismissed") or []):
        return None
    current = card_version(entry)
    if not current:
        return None
    if news.get("version") and not is_newer(news["version"], current):
        return None
    return news


def with_opt_in(entry, on: bool) -> dict:
    """*entry*'s update_watch with the opt-in set to *on*: what was read is kept; a new opt-in starts a new baseline."""
    w = watch_of(entry)
    if bool(w.get("on")) == bool(on):
        return w
    w["on"] = bool(on)
    if on:
        w.pop("marks", None)        # (the first look takes the pages as they are now: see check)
        w.pop("found", None)
    return w


def dismissed(entry) -> dict:
    """*entry*'s update_watch once the waiting announcement has been read: it is never shown again."""
    w = watch_of(entry)
    news = w.pop("found", None)
    if isinstance(news, dict) and news.get("mark"):
        w["dismissed"] = (list(w.get("dismissed") or []) + [news["mark"]])[-40:]
    return w


def merge(local: dict, theirs: dict) -> dict:
    """Another PC's update_watch joined to this one's (core.config_transfer): read announcements add up; the opt-in
    and the baseline come from there only when this PC has none; a waiting announcement comes over unless read here."""
    out = dict(local or {})
    theirs = theirs if isinstance(theirs, dict) else {}
    if not theirs:
        return out
    gone = list(dict.fromkeys(list(out.get("dismissed") or []) + list(theirs.get("dismissed") or [])))[-40:]
    if gone:
        out["dismissed"] = gone
    if "on" not in out and "on" in theirs:
        out["on"] = bool(theirs["on"])
    if not out.get("marks") and isinstance(theirs.get("marks"), dict):
        out["marks"] = dict(theirs["marks"])
    news = theirs.get("found")
    if (isinstance(news, dict) and news.get("mark") and news["mark"] not in gone
            and not isinstance(out.get("found"), dict)):
        out["found"] = dict(news)
    if isinstance(out.get("found"), dict) and out["found"].get("mark") in gone:
        out.pop("found", None)
    return out


# ── Versions ─────────────────────────────────────────────────────────────────

def norm_version(v) -> str:
    """One spelling for a version: "v1.0.19b", "Ver 1_0_19B", "1.0.19b" are one."""
    s = str(v or "").strip().casefold()
    s = re.sub(r"^(?:version|ver\.?|v\.?|バージョン)\s*", "", s)
    s = re.sub(r"[\s_,\-]+", ".", s).strip(".")
    return s


def _parts(v: str):
    out = []
    for piece in re.findall(r"\d+|[a-z]+", norm_version(v)):
        out.append((0, int(piece), "") if piece.isdigit() else (1, 0, piece))
    return out


def is_newer(found, current) -> bool:
    """*found* names a later version than *current*. When the two cannot be put in order (no digits in one of them),
    a different version counts as newer: it is worth a look either way."""
    a, b = norm_version(found), norm_version(current)
    if not a or a == b:
        return False
    if not b:
        return True
    pa, pb = _parts(a), _parts(b)
    if not any(p[0] == 0 for p in pa) or not any(p[0] == 0 for p in pb):
        return True
    for x, y in zip(pa, pb):
        if x == y:
            continue
        if x[0] != y[0]:
            # a number against letters: "1.0.1" after "1.0b"; "1.0" before "1.0a"
            return x[0] == 0
        return x > y
    if len(pa) == len(pb):
        return False
    longer, rest = (pa, pa[len(pb):]) if len(pa) > len(pb) else (pb, pb[len(pa):])
    # "1.0.1" > "1.0"; "1.0" vs "1.0.0": the same; "1.0a" > "1.0"
    extra_counts = any(p[0] == 1 or p[1] != 0 for p in rest)
    return extra_counts and longer is pa


# A bare dotted number in a post's title ("Lisa: 3.3.0 Online!", "1.0.20 Hotfix"): the folder-name rule wants a
# "v" in front, a post's title often has none. Dates ("2024.07.01") are not versions.
_BARE_VERSION_RE = re.compile(r"(?<![A-Za-z0-9.])(\d{1,3}(?:\.\d{1,4}){1,3}[a-z]?)(?![A-Za-z0-9.])", re.IGNORECASE)
_DATE_RE = re.compile(r"^(?:19|20)\d\d\.\d{1,2}\.\d{1,2}$")


_MONEY_RE = re.compile(r"[$€£¥]\s*$|^\s*(?:%|[$€£¥]|usd|eur|off\b)", re.IGNORECASE)
_UPDATE_WORDS_RE = re.compile(r"\b(?:update|patch|hotfix|fix|version|release|build|online|out now|available|"
                              r"aggiornamento)|更新|アップデート|バージョン", re.IGNORECASE)


# A version with its marker, anywhere in a text: "ver1.0.33", "Ver.2.03", "v 1.01", "バージョン1.2.0".
_MARKED_VERSION_RE = re.compile(r"(?:(?<![A-Za-z])(?:ver(?:sion)?\.?|v\.?)\s?|バージョン\s?)(\d{1,4}(?:[._]\d{1,4}){0,3}[a-z]?)(?![A-Za-z0-9.])",
                                re.IGNORECASE)


def version_in(text: str, strict: bool = False) -> str:
    """The version a page's, a post's or a changelog line's title names, or "" - the highest when it names several
    ("v1.05→v1.06": the one it moves to). *strict* (a store's announcements, which also speak of prices and sales):
    a bare number counts only beside a word that says it is an update."""
    from core.constants import extract_version_token
    text = str(text or "")
    found = [m.group(0).strip() for m in _MARKED_VERSION_RE.finditer(text)]
    token = extract_version_token(text)
    if token:
        found.append(token)
    if not found and not (strict and not _UPDATE_WORDS_RE.search(text)):
        for m in _BARE_VERSION_RE.finditer(text):
            if _DATE_RE.match(m.group(1)):
                continue
            if _MONEY_RE.search(text[max(0, m.start() - 2):m.start()]) or _MONEY_RE.search(text[m.end():m.end() + 5]):
                continue
            found.append(m.group(1))
    best = ""
    for v in found:
        if not best or is_newer(v, best):
            best = v
    return best


# ── Where a game can be asked ────────────────────────────────────────────────

def sources_of(entry) -> dict:
    """{source: what to ask it} for *entry*: its store links, app id and program name."""
    urls = [u.strip() for u in re.split(r"[,\s]+", getattr(entry, "store_url", "") or "") if u.strip()]
    out = {}
    for u in urls:
        m = _STEAM_APP_RE.search(u)
        if m and "steam" not in out:
            out["steam"] = m.group(1)
        m = _DLSITE_RE.search(u)
        if m and "dlsite" not in out:
            out["dlsite"] = (m.group(1).lower(), m.group(2).upper())
        m = _ITCH_RE.match(u)
        if m and "itch" not in out and m.group(1).lower() not in ("www", "itch"):
            out["itch"] = f"https://{m.group(1).lower()}.itch.io/{m.group(2)}"
        m = _FORUM_RE.match(u)
        if m and "forum" not in out:
            out["forum"] = m.group(0)
        if not any(r.search(u) if r is not _ITCH_RE else r.match(u)
                   for r in (_STEAM_APP_RE, _DLSITE_RE, _ITCH_RE, _FORUM_RE)) and u.lower().startswith(("http://", "https://")):
            host = (urllib.parse.urlsplit(u).hostname or "").lower().removeprefix("www.")
            if host and f"page:{host}" not in out:
                out[f"page:{host}"] = u
    appid = str(getattr(entry, "appid", "") or "").strip()
    if "steam" not in out and appid.isdigit():
        out["steam"] = appid
    if "dlsite" not in out:
        from pathlib import Path
        exe = getattr(entry, "exe_path", "") or ""
        for text in (Path(exe).stem, Path(exe).parent.name) if exe else ():
            m = _DLSITE_CODE_RE.search(text)
            if m:
                out["dlsite"] = ("maniax", m.group(1).upper())
                break
    return out


def checkable(entry) -> bool:
    return bool(sources_of(entry))


# ── Asking ───────────────────────────────────────────────────────────────────

def _get(url: str, timeout: int = 15):
    """(status, text) of *url* through the web search's fetcher (its headers, proxy, anti-bot handling)."""
    from core.game_sources.webscrape import _fetch_html_ex
    return _fetch_html_ex(url, timeout=timeout)


def _iso(ts) -> str:
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return ""


def _look_steam(appid: str) -> list:
    st, body = _get("https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/?appid="
                    f"{urllib.parse.quote(appid)}&count=15&maxlength=300&feeds=steam_community_announcements")
    if st != 200:
        return None
    try:
        items = (json.loads(body).get("appnews") or {}).get("newsitems") or []
    except (ValueError, AttributeError):
        return None
    out = []
    for it in items:
        title = str(it.get("title") or "").strip()
        out.append({"source": "steam", "title": title, "version": version_in(title, strict=True),
                    "url": str(it.get("url") or ""),
                    "at": _iso(it.get("date")), "mark": f"steam:{it.get('gid') or title}"})
    return out


def _look_itch(page: str) -> list:
    st, body = _get(page.rstrip("/") + "/devlog.rss")
    if st != 200 or "<rss" not in body[:2000]:
        return None
    import html as _html
    out = []
    for item in re.findall(r"<item>(.*?)</item>", body, re.DOTALL)[:15]:
        def tag(name):
            m = re.search(rf"<{name}>(.*?)</{name}>", item, re.DOTALL)
            raw = m.group(1).strip() if m else ""
            raw = re.sub(r"^<!\[CDATA\[(.*)\]\]>$", r"\1", raw, flags=re.DOTALL)
            return _html.unescape(raw).strip()
        title, link = tag("title"), tag("link")
        try:
            at = parsedate_to_datetime(tag("pubDate")).isoformat(timespec="seconds")
        except (TypeError, ValueError):
            at = ""
        out.append({"source": "itch", "title": title, "version": version_in(title), "url": link or page,
                    "at": at, "mark": f"itch:{link or title}"})
    return out


# A DLsite changelog line about the price (a sale, a new price) and nothing else is not an update of the game.
_PRICE_RE = re.compile(r"価格|値段|値下げ|値上げ|セール|割引|キャンペーン|price|sale|discount|campaign", re.IGNORECASE)
_JP_DATE_RE = re.compile(r"(\d{4})\D{1,2}(\d{1,2})\D{1,2}(\d{1,2})")
# (the English changelog's: "Aug/22/2026")
_EN_DATE_RE = re.compile(r"\b([A-Za-z]{3})[A-Za-z]*\.?[/ .-]+(\d{1,2})(?:st|nd|rd|th)?[/ ,.-]+(\d{4})\b")
_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun",
                                       "jul", "aug", "sep", "oct", "nov", "dec"), 1)}


def _dlsite_date(text: str) -> str:
    text = str(text or "")
    m = _JP_DATE_RE.search(text)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = _EN_DATE_RE.search(text)
    month = _MONTHS.get(m.group(1).lower()) if m else None
    if not month or not 1 <= int(m.group(2)) <= 31:
        return ""
    return f"{int(m.group(3)):04d}-{month:02d}-{int(m.group(2)):02d}"


def _look_dlsite(floor: str, code: str) -> list:
    """The work's changelog ("更新情報", newest first): a line for each update, with its date, its kinds (bug fixes,
    content added, typos...) and what it says - a version, or often only the date. Lines about the price alone are
    left out. A work with no changelog falls back on the date its files were last replaced."""
    from core.store_links import dlsite_english
    page = dlsite_english(f"https://www.dlsite.com/{floor}/work/=/product_id/{code}.html")
    # (in English too: a line with no text of its own is told by its kinds, "Bug fixes" rather than 不具合修正 - the
    # developer's own text is the same in both, and so are the marks made of it)
    st, body = _get(f"https://www.dlsite.com/api/product/{floor}/fetchRevision?product_id={code}&page=1&locale=en_US")
    if st != 200:
        return None
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if not isinstance(data, dict) or not data.get("success"):
        return None          # (not reached: looked at again in a few hours - never the files' date in its place)
    lines = data.get("list") or []
    out = []
    import hashlib
    for line in lines or []:
        if not isinstance(line, dict):
            continue
        kinds = [str(k) for k in (line.get("content_update_type") or []) if k]
        info = re.sub(r"\s+", " ", str(line.get("info") or "")).strip(" -—・\u3000")
        at = _dlsite_date(line.get("release_date"))
        if not at:
            continue
        version = version_in(info)
        # (DLsite's kind for it is 価格改定, "price revision", the text "3,600円から4,800円に変更"; a line that also
        # adds content or fixes bugs is an update that mentions the price, and stays)
        price_only = ((kinds and all(_PRICE_RE.search(k) for k in kinds))
                      or (not kinds and not version and _PRICE_RE.search(info)))
        if price_only:
            continue
        digest = hashlib.sha1(f"{at}|{info}".encode("utf-8")).hexdigest()[:10]
        out.append({"source": "dlsite", "title": info[:160] or " · ".join(kinds), "kinds": kinds,
                    "version": version, "at": at, "url": page, "mark": f"dlsite:{code}:{at}:{digest}"})
    if lines:
        return out
    # A work with no changelog at all: the date its files were last replaced (product.json's contents - not its
    # own dates, which a sale or a new picture moves), kept apart from the changelog's dates ("dlsite_files").
    st, body = _get(f"https://www.dlsite.com/{floor}/api/=/product.json?workno={code}")
    if st != 200:
        return None
    try:
        data = json.loads(body)
    except ValueError:
        return None
    product = data[0] if isinstance(data, list) and data else data if isinstance(data, dict) else {}
    dates = [str(c.get("update_date") or "") for c in (product.get("contents") or []) if isinstance(c, dict)]
    dates = [d[:10] for d in dates if d]
    if not dates:
        return []
    last = max(dates)
    return [{"source": "dlsite", "key": "dlsite_files", "title": "", "kinds": [], "version": "", "at": last,
             "url": page, "mark": f"dlsite:{code}:files:{last}"}]


def _look_forum(url: str) -> list:
    st, body = _get(url)
    if st != 200:
        return None
    m = re.search(r"<h1[^>]*class=\"p-title-value\"[^>]*>(.*?)</h1>", body, re.DOTALL | re.IGNORECASE)
    if not m:
        return None
    import html as _html
    raw = _html.unescape(re.sub(r"<[^>]+>", " ", m.group(1))).replace("\xa0", " ")
    raw = re.sub(r"\s+", " ", raw).strip()
    return [{"source": "forum", "title": raw, "version": version_in(raw), "url": url, "at": "",
             "mark": f"forum:{raw}"}]


def _look_page(url: str) -> list:
    """Any page: the version its title names (<title>, else og:title, else the first heading)."""
    st, body = _get(url)
    if st != 200 or not body:
        return None
    import html as _html
    title = ""
    for pattern in (r"<title[^>]*>(.*?)</title>", r'<meta[^>]+property="og:title"[^>]+content="([^"]*)"',
                    r"<h1[^>]*>(.*?)</h1>"):
        m = re.search(pattern, body, re.DOTALL | re.IGNORECASE)
        if m:
            title = re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", m.group(1)))).strip()
            if title:
                break
    if not title:
        return []
    host = (urllib.parse.urlsplit(url).hostname or "").lower().removeprefix("www.")
    return [{"source": f"page:{host}", "title": title[:200], "version": version_in(title), "url": url, "at": "",
             "mark": f"page:{url}:{title[:200]}"}]


def check(snapshot: dict, with_forum: bool = False, manual: bool = False) -> dict:
    """Look at a game's pages. *snapshot*: {store_url, appid, exe_path, version, watch} taken on the GUI thread
    (see snapshot()). Returns {"reached": [sources answered], "marks": the baseline to keep, "found": news or None}.
    No library is touched here: the caller writes the result (apply_result) on the GUI thread.

    *manual*: the player asked ("Check now"). The planned looks only tell what is new since the last one and never
    repeat an announcement already read - right for a look nobody asked for, wrong for the question "is there a
    newer version than mine?". Asked by hand, every post or title naming a version newer than the card's is an
    answer, whether it was read before or came out before the baseline. (A post naming no version still needs
    the baseline: without it there is nothing to say it is newer.)"""
    from types import SimpleNamespace
    entry = SimpleNamespace(store_url=snapshot.get("store_url", ""), appid=snapshot.get("appid", ""),
                            exe_path=snapshot.get("exe_path", ""))
    current = snapshot.get("version", "")
    if not current:
        return {"reached": [], "marks": dict((snapshot.get("watch") or {}).get("marks") or {}), "found": None}
    watch = snapshot.get("watch") or {}
    marks = dict(watch.get("marks") or {})
    gone = set() if manual else set(watch.get("dismissed") or [])
    reached, candidates = [], []
    with _LOCK:
        for source, arg in sources_of(entry).items():
            if source == "forum" and not with_forum:
                continue
            try:
                items = (_look_steam(arg) if source == "steam" else _look_itch(arg) if source == "itch"
                         else _look_dlsite(*arg) if source == "dlsite" else _look_forum(arg) if source == "forum"
                         else _look_page(arg))
            except Exception as e:
                logger.info(f"Update check: {source} not reached ({type(e).__name__})")
                items = None
            if items is None:
                continue
            reached.append(source)
            if not items:
                continue
            newest = max(items, key=lambda it: it.get("at") or "")
            key = newest.get("key") or source         # (DLsite's files' date is never compared with its changelog's)
            before = marks.get(key, "")
            if source.startswith("page:"):
                # Another site's page: the version in its title, newer than the card's.
                if newest["mark"] not in gone and newest.get("version") and is_newer(newest["version"], current):
                    candidates.append(newest)
                continue
            if source == "forum":
                # The thread's title: a newer version in it, or - once there is a title to compare with - a title
                # that changed (a status, a new name) without naming a version older than the card's.
                title_before = marks.get("forum_title", "")
                ver = newest.get("version")
                older = bool(ver) and not is_newer(ver, current) and norm_version(ver) != norm_version(current)
                changed = bool(title_before) and newest["title"] != title_before
                if newest["mark"] not in gone and ((ver and is_newer(ver, current)) or (changed and not older)):
                    candidates.append(newest)
                marks["forum_title"] = newest["title"]
                continue
            # Steam, itch, DLsite: a post or changelog line naming a version newer than the card's, posted after the
            # baseline (on the first look, any such: the card is behind already). DLsite's lines often name no
            # version, only the date: one dated after the baseline is news - never on the first look, which has
            # nothing to measure it against. One that names a version not newer than the card's is not.
            for it in sorted(items, key=lambda x: x.get("at") or "", reverse=True):
                if it["mark"] in gone:
                    continue
                after = bool(before) and (it.get("at") or "") > before
                # (no baseline for this page yet: its first look. Asked by hand, a version is enough on its own)
                if before and not after and not (manual and it.get("version")):
                    continue
                if it.get("version"):
                    if not is_newer(it["version"], current):
                        continue
                elif not (source == "dlsite" and after):
                    continue
                candidates.append(it)
                break
            marks[key] = max(before, newest.get("at") or "")
    found = None
    if candidates:
        with_version = [c for c in candidates if c.get("version")]
        found = max(with_version or candidates, key=lambda c: (c.get("at") or "", c["source"]))
    return {"reached": reached, "marks": marks, "found": found}


def snapshot(entry) -> dict:
    from core.library import game_version
    return {"id": entry.id, "name": entry.name, "store_url": entry.store_url or "", "appid": entry.appid or "",
            "exe_path": entry.exe_path or "", "version": game_version(entry), "watch": watch_of(entry)}


def apply_result(entry, result: dict) -> dict:
    """*entry*'s update_watch with a look's *result* in it (marks always; the news only when it is new)."""
    w = watch_of(entry)
    if result.get("marks"):
        w["marks"] = result["marks"]
    news = result.get("found")
    if isinstance(news, dict) and news.get("mark") not in (w.get("dismissed") or []):
        old = w.get("found") if isinstance(w.get("found"), dict) else {}
        if old.get("mark") != news["mark"]:
            w["found"] = dict(news, seen=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    return w


# ── When (this PC only) ──────────────────────────────────────────────────────

def _schedule_file():
    from core import constants
    return constants.USER_DATA_DIR / "update_checks.json"


def _read_schedule() -> dict:
    try:
        data = json.loads(_schedule_file().read_text(encoding="utf-8"))
        return {str(k): float(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _write_schedule(data: dict) -> None:
    path = _schedule_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except OSError as e:
        logger.warning(f"Update check schedule not saved: {e}")


def schedule_next(game_id: str, reached_any: bool = True, now: float = None) -> float:
    """The next look at *game_id*: a random moment 7 to 15 days on (6 hours when nothing answered)."""
    now = time.time() if now is None else now
    when = now + (random.uniform(MIN_DAYS, MAX_DAYS) * 86400 if reached_any else _RETRY_S)
    data = _read_schedule()
    data[str(game_id)] = when
    _write_schedule(data)
    return when


def forget(game_id: str) -> None:
    data = _read_schedule()
    if data.pop(str(game_id), None) is not None:
        _write_schedule(data)


def due(games, now: float = None) -> list:
    """The watched games whose look is due, the longest overdue first. A watched game never looked at here is due
    now: its first look takes the baseline."""
    now = time.time() if now is None else now
    data = _read_schedule()
    out = []
    for g in games:
        if not ready(g):
            continue
        when = data.get(str(g.id), 0.0)
        if when <= now:
            out.append((when, g))
    out.sort(key=lambda x: x[0])
    return [g for _w, g in out]
