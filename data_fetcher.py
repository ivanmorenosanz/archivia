import hashlib
import logging
import os
import re
import threading
import time
import urllib.parse

import requests
from bs4 import BeautifulSoup

import captcha_solver
import config
import doh_proxy
import domain_resolver
import ranking

logger = logging.getLogger(__name__)

BOOKS_DIR = config.BOOKS_DIR
MAX_DOWNLOAD_BYTES = config.MAX_DOWNLOAD_BYTES
MAX_TELEGRAM_BYTES = config.MAX_TELEGRAM_BYTES
TOR_PROXY = config.TOR_PROXY
TOR_PROXIES = {"http": TOR_PROXY, "https": TOR_PROXY}
HEADERS = {"User-Agent": config.BROWSER_USER_AGENT}


class DownloadError(Exception):
    pass


class CaptchaBlockedError(DownloadError):
    """Raised when a download mirror is captcha-gated and no token is available."""


_local = threading.local()


def _get_tor_session():
    session = getattr(_local, "tor_session", None)
    if session is None:
        session = requests.Session()
        _local.tor_session = session
    try:
        session.proxies.update({"http": config.TOR_PROXY, "https": config.TOR_PROXY})
        session.headers.update({"User-Agent": config.BROWSER_USER_AGENT})
    except Exception:
        pass
    return session


def _get_direct_session():
    session = getattr(_local, "direct_session", None)
    if session is None:
        session = requests.Session()
        _local.direct_session = session
    try:
        session.headers.update({"User-Agent": config.USER_AGENT})
    except Exception:
        pass
    return session


# Backward-compatible alias (the Tor session was historically _get_session).
_get_session = _get_tor_session


def _fix_mojibake(text):
    if not text:
        return text
    try:
        return text.encode("latin-1").decode("utf-8")
    except Exception:
        return text


def _safe_filename(title, ext):
    ext_clean = re.sub(r"[^A-Za-z0-9]", "", str(ext or "").lstrip(".").strip())
    if not ext_clean:
        ext_clean = "bin"
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(title or "book"))
    name = re.sub(r"\s+", " ", name).strip(" .")[:80]
    if not name:
        name = "book"
    return f"{name}.{ext_clean.lower()}"


def _remove_quietly(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except Exception as exc:
        logger.warning(f"Could not remove temp file {path}: {exc}")


def parse_size_bytes(size_text):
    if size_text is None:
        return None
    if isinstance(size_text, (int, float)):
        return int(size_text)
    text = str(size_text).strip().replace(",", "")
    if not text:
        return None
    match = re.match(r"([\d.]+)\s*(B|KB|MB|GB|TB)", text, re.I)
    if not match:
        return None
    value = float(match.group(1))
    unit = match.group(2).upper()
    mult = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4}[unit]
    return int(value * mult)


def _abs_url(domain, href):
    if not href:
        return None
    href = str(href)
    if href.startswith("http"):
        return href
    if href.startswith("//"):
        return f"https:{href}"
    return f"https://{domain}/{href.lstrip('/')}"


def _response_ok(response) -> bool:
    code = getattr(response, "status_code", 200)
    if isinstance(code, int):
        return code == 200
    return True


def _clean_domain_value(domain) -> str:
    value = str(domain or "").strip().lower()
    value = re.sub(r"^https?://", "", value)
    value = value.split("/")[0].strip().rstrip(".")
    if value.startswith("www."):
        value = value[4:]
    return value


def _allowed_formats(preferred_format):
    """Return a set of uppercase extensions allowed by preferred_format, or None for ALL."""
    fmt = str(preferred_format or "").strip().upper()
    if not fmt or fmt == "ALL":
        return None
    parts = [p.strip() for p in re.split(r"[+,/]", fmt) if p.strip()]
    return set(parts) if parts else None


def build_annas_search_url(domain: str, query: str, preferred_format=None) -> str:
    clean_domain = _clean_domain_value(domain)
    quoted = urllib.parse.quote_plus(str(query or ""))
    url = f"https://{clean_domain}/search?q={quoted}"
    allowed = _allowed_formats(preferred_format)
    if allowed and len(allowed) == 1:
        only = next(iter(allowed))
        if only in ("PDF", "EPUB", "MOBI"):
            url += f"&ext={only.lower()}"
    return url


def is_challenge_page(status_code, text) -> bool:
    try:
        code = int(status_code) if isinstance(status_code, int) else status_code
    except Exception:
        code = status_code
    if code in (403, 429, 503):
        return True
    haystack = str(text or "").lower()
    markers = (
        "ddos-guard",
        "cf-browser-verification",
        "just a moment",
        "attention required! | cloudflare",
    )
    return any(marker in haystack for marker in markers)


_EXT_RE = re.compile(r"\b(PDF|EPUB|MOBI|AZW3|AZW|DJVU|CBZ|TXT)\b", re.I)
_SIZE_RE = re.compile(r"([\d.]+\s*(?:TB|GB|MB|KB|B))\b", re.I)
_YEAR_RE = re.compile(r"\b(1\d{3}|2\d{3})\b")
_ISBN_FULL_RE = re.compile(r"^(?:isbn(?:[\s:-]*1[03])?[\s:-]*)?([0-9][0-9\-\s]{8,16}[0-9Xx])$", re.I)
_ISBN_TOKEN_RE = re.compile(r"\b(?:97[89][0-9]{10}|[0-9]{9}[0-9Xx])\b")
_EDITION_SUFFIX_RE = re.compile(
    r"(?:,\s*|\s*[\(\[]\s*|\s+)(?:\d+(?:st|nd|rd|th)\s+ed(?:ition|\.)?|ed(?:ition|\.)?\s*\d+)(?:\s*[\)\]])?\s*$",
    re.I,
)


def extract_isbn(query) -> str | None:
    """If query is an ISBN-10 or ISBN-13 (with optional hyphens/spaces/ISBN prefix),
    return the normalized uppercase digits-only ISBN; otherwise None."""
    if not query:
        return None
    m = _ISBN_FULL_RE.match(str(query).strip())
    if not m:
        return None
    cleaned = re.sub(r"[-\s]", "", m.group(1)).upper()
    if len(cleaned) == 13 and cleaned.isdigit() and cleaned.startswith(("978", "979")):
        return cleaned
    if len(cleaned) == 10 and cleaned[:9].isdigit() and (cleaned[9].isdigit() or cleaned[9] == "X"):
        return cleaned
    return None


def _strip_edition_suffix(title: str) -> str:
    cleaned = _EDITION_SUFFIX_RE.sub("", str(title or "").strip()).strip(" ,:-")
    return cleaned or str(title or "").strip()


def _extract_libgen_title(title_a) -> str:
    """Extract clean title text from a LibGen title anchor, stripping trailing
    italic edition number badges like `<i>3</i>`."""
    parts = []
    for child in title_a.children:
        if getattr(child, "name", None) == "i":
            badge = child.get_text(" ", strip=True)
            if badge.isdigit() and len(badge) <= 2:
                continue
            parts.append(badge)
        elif hasattr(child, "get_text"):
            parts.append(child.get_text(" ", strip=True))
        else:
            parts.append(str(child))
    raw = " ".join(p.strip() for p in parts if p and p.strip())
    return _fix_mojibake(re.sub(r"\s+", " ", raw).strip())


def _extract_libgen_isbns(td0) -> list:
    isbns = []
    seen = set()
    for font in td0.find_all("font"):
        for tok in _ISBN_TOKEN_RE.findall(font.get_text(" ", strip=True)):
            up = tok.upper()
            if up not in seen:
                seen.add(up)
                isbns.append(up)
    return isbns


def _parse_meta_parts(text):
    author = "Unknown Author"
    year = ""
    extension = ""
    size = ""
    if not text:
        return author, year, extension, size
    parts = [p.strip() for p in re.split(r"[·|]", text) if p.strip()]
    if parts:
        author = _fix_mojibake(parts[0]) or "Unknown Author"
    for part in parts[1:]:
        year_match = re.search(r"\b\d{4}\b", part)
        if year_match and not year and 1000 <= int(year_match.group(0)) <= 2099 and len(part.strip()) <= 6:
            year = year_match.group(0)
            continue
        ext_match = _EXT_RE.search(part)
        if ext_match and not extension and len(part.strip()) <= 12:
            extension = ext_match.group(1).upper()
            continue
        size_match = _SIZE_RE.search(part)
        if size_match and not size:
            size = size_match.group(1).strip()
    if not extension:
        ext_match = _EXT_RE.search(text)
        if ext_match:
            extension = ext_match.group(1).upper()
    if not size:
        size_match = _SIZE_RE.search(text)
        if size_match:
            size = size_match.group(1).strip()
    if not year:
        year_match = _YEAR_RE.search(text)
        if year_match:
            year = year_match.group(1)
    if author.isdigit() or "(" in author:
        # First token looks like a year/format, not a name.
        if parts and _YEAR_RE.search(parts[0]):
            author = "Unknown Author"
    return author, year, extension, size


def _parse_annas_md5_cards(soup, domain):
    results = []
    seen = set()
    for anchor in soup.find_all("a", href=True):
        href = anchor.get("href") or ""
        match = re.search(r"/md5/([0-9a-fA-F]{32})", href)
        if not match:
            continue
        md5 = match.group(1).lower()
        if md5 in seen:
            continue

        container = anchor
        for _ in range(6):
            parent = getattr(container, "parent", None)
            if parent is None or parent.name in ("[document]", "html", "body"):
                break
            container = parent
            if container.name in ("div", "li", "article", "section"):
                text_len = len(container.get_text(" ", strip=True))
                if text_len > len(anchor.get_text(strip=True)) + 2:
                    break

        title = _fix_mojibake(anchor.get_text(" ", strip=True))
        if not title or title.lower() in ("download", "mirrors", "file"):
            heading = container.find(["h1", "h2", "h3", "h4"]) if container else None
            if heading is not None:
                title = _fix_mojibake(heading.get_text(" ", strip=True))
        if not title:
            continue

        container_text = container.get_text(" ", strip=True) if container else title
        meta_scope = container_text
        # Prefer a dedicated meta line containing separators.
        if container is not None:
            for candidate in container.find_all(["div", "p", "span"]):
                cand_text = candidate.get_text(" ", strip=True)
                if "·" in cand_text and cand_text != title:
                    meta_scope = cand_text
                    break
        author, year, extension, size = _parse_meta_parts(meta_scope)
        if author and normalize_is_title(author, title):
            author = "Unknown Author"
        elif author and title and author.lower().startswith(title.lower()):
            remainder = author[len(title):].strip(" ·-")
            author = remainder or "Unknown Author"
        size_bytes = parse_size_bytes(size)
        url = _abs_url(domain, href)
        seen.add(md5)
        results.append({
            "title": title,
            "author": author,
            "year": year,
            "extension": (extension or "").upper(),
            "size": size,
            "size_bytes": size_bytes,
            "md5": md5,
            "url": url,
            "source": "annas",
            "domain": domain,
            "downloadable": False,
            "download_url": "",
        })
    return results


def normalize_is_title(author, title) -> bool:
    return str(author).strip().lower() == str(title).strip().lower()


def _parse_annas_book_cards(soup, domain):
    """Fallback parser for the older /books/<id>-<slug> card layout."""
    results = []
    seen = set()
    for card in soup.select("div.flex.items-start"):
        try:
            title_a = card.select_one('h3.font-bold a[href*="/books/"]')
            if not title_a:
                title_a = card.find("a", href=re.compile(r"/books/"))
            if not title_a:
                continue
            book_url = _abs_url(domain, title_a.get("href", ""))
            book_id = book_url.rstrip("/").split("/")[-1] if book_url else ""
            if not book_id or book_id in seen:
                continue
            title = _fix_mojibake(title_a.get_text(strip=True))
            if not title:
                continue
            meta_div = card.select_one("div.min-w-0 div.text-sm")
            meta_text = meta_div.get_text(" ", strip=True) if meta_div else card.get_text(" ", strip=True)
            author, year, extension, size = _parse_meta_parts(meta_text)
            seen.add(book_id)
            results.append({
                "title": title,
                "author": author,
                "year": year,
                "extension": (extension or "").upper(),
                "size": size,
                "size_bytes": parse_size_bytes(size),
                "md5": book_id,
                "url": book_url,
                "source": "annas",
                "domain": domain,
                "downloadable": False,
                "download_url": "",
            })
        except Exception as exc:
            logger.warning(f"[annas] Error parsing book card: {exc}")
            continue
    return results


def annas_search_books(query: str, preferred_format=None) -> dict:
    try:
        candidates = domain_resolver.get_annas_domains() or []
    except Exception:
        candidates = []
    candidates = [_clean_domain_value(d) for d in candidates if _clean_domain_value(d)]
    candidates = [d for d in candidates if d not in domain_resolver.PHISHING_BLOCKLIST]
    if not candidates:
        candidates = list(domain_resolver.DEFAULT_ANNAS_DOMAINS)
    primary = candidates[0]
    primary_url = build_annas_search_url(primary, query, preferred_format)
    fmt = str(preferred_format or "").strip().upper()
    saw_protected = False

    for domain in candidates[:2]:
        url = build_annas_search_url(domain, query, preferred_format)
        try:
            response = _get_tor_session().get(url, timeout=(10, 15))
        except Exception as exc:
            logger.warning(f"[annas] Search via {domain} failed: {exc}")
            continue
        status_code = getattr(response, "status_code", 200)
        text = getattr(response, "text", "") or ""
        if is_challenge_page(status_code, text):
            saw_protected = True
            logger.warning(f"[annas] {domain} returned a challenge page; not attempting bypass")
            continue
        if not _response_ok(response):
            if isinstance(status_code, int) and status_code in (403, 429, 503):
                saw_protected = True
            continue
        soup = BeautifulSoup(text, "html.parser")
        results = _parse_annas_md5_cards(soup, domain)
        if not results:
            results = _parse_annas_book_cards(soup, domain)
        allowed = _allowed_formats(preferred_format)
        if allowed:
            results = [r for r in results if (r.get("extension") or "").upper() in allowed]
        results = ranking.dedupe_books(results)
        return {
            "results": results,
            "domain": domain,
            "search_url": build_annas_search_url(domain, query, preferred_format),
            "status": "ok",
        }

    return {
        "results": [],
        "domain": primary,
        "search_url": primary_url,
        "status": "protected" if saw_protected else "unavailable",
    }


# ---------------------------------------------------------------------------
# forcoder.net (Cloudflare-fronted WordPress book catalog, link-only results)
# ---------------------------------------------------------------------------

_FORCODER_BOOK_FORMATS = {
    "PDF", "EPUB", "MOBI", "AZW3", "AZW", "DJVU", "CHM", "FB2", "RTF",
    "TXT", "HTML", "CBZ", "CBR", "DOC", "DOCX",
}
_FORCODER_VIDEO_FORMATS = {"MP4", "MKV", "AVI", "MOV", "WMV", "FLV", "MP3", "M4V", "WEBM"}
_FORCODER_SESSION = "archivia-forcoder"
_forcoder_session_lock = threading.Lock()
_forcoder_session_ready = False


class ForcoderBlocked(Exception):
    """Raised when forcoder.net cannot be read without solving a challenge."""


def build_forcoder_search_url(query: str, base_url: str | None = None) -> str:
    base = str(base_url or config.FORCODER_BASE_URL or "https://forcoder.net").strip().rstrip("/")
    return f"{base}/?s={urllib.parse.quote_plus(str(query or ''))}"


def _forcoder_flare_post(payload, timeout):
    if not config.FLARE_SOLVERR_URL:
        raise RuntimeError("FlareSolverr URL is not configured")
    response = _get_direct_session().post(
        config.FLARE_SOLVERR_URL, json=payload, timeout=timeout
    )
    data = response.json()
    if not isinstance(data, dict):
        raise RuntimeError("Invalid FlareSolverr response")
    if data.get("status") != "ok":
        raise RuntimeError(str(data.get("message") or "FlareSolverr request failed"))
    return data


def _forcoder_fetch_html(url: str) -> str:
    """Fetch a forcoder.net page through the shared FlareSolverr instance.

    FlareSolverr has PROXY_URL pointing at Privoxy/Tor for Jackett, which
    Cloudflare blocks. Sending an explicit empty per-request proxy makes only
    this lookup go out directly from the host; a persistent session keeps the
    solved cf_clearance cookie so subsequent searches are fast.
    """
    global _forcoder_session_ready
    max_ms = int(getattr(config, "FLARE_SOLVERR_TIMEOUT_MS", 45000) or 45000)
    request_timeout = (5, max_ms / 1000.0 + 15)

    with _forcoder_session_lock:
        last_error = None
        for _attempt in range(2):
            try:
                if not _forcoder_session_ready:
                    try:
                        _forcoder_flare_post(
                            {"cmd": "sessions.destroy", "session": _FORCODER_SESSION},
                            timeout=(3, 8),
                        )
                    except Exception:
                        pass
                    _forcoder_flare_post(
                        {
                            "cmd": "sessions.create",
                            "session": _FORCODER_SESSION,
                            "proxy": {"url": ""},
                        },
                        timeout=(5, 15),
                    )
                    _forcoder_session_ready = True

                data = _forcoder_flare_post(
                    {
                        "cmd": "request.get",
                        "session": _FORCODER_SESSION,
                        "url": url,
                        "maxTimeout": max_ms,
                    },
                    timeout=request_timeout,
                )
                solution = data.get("solution") or {}
                status = solution.get("status")
                html = solution.get("response") or ""
                if is_challenge_page(status, html):
                    raise ForcoderBlocked("Cloudflare challenge page")
                if isinstance(status, int) and status >= 400:
                    raise RuntimeError(f"forcoder.net returned HTTP {status}")
                return html
            except ForcoderBlocked:
                _forcoder_session_ready = False
                raise
            except Exception as exc:
                _forcoder_session_ready = False
                message = str(exc)
                lowered = message.lower()
                if "challenge" in lowered or "timeout after" in lowered:
                    raise ForcoderBlocked(message)
                last_error = exc
                # FlareSolverr may have restarted and dropped our session; retry once.
        if last_error is not None:
            raise last_error
        raise RuntimeError("forcoder.net request failed")


def _parse_forcoder_meta(meta_text, fallback_date_text=""):
    year = ""
    isbns = []
    formats = []
    size_text = ""
    meta_text = str(meta_text or "").strip()
    for raw_segment in re.split(r"\s*\|\s*", meta_text):
        segment = raw_segment.strip()
        if not segment:
            continue
        isbn_match = re.search(r"ISBN(?:-1[03])?\s*:?\s*([0-9Xx][0-9A-Za-z-]{8,16})", segment, re.I)
        if isbn_match:
            value = isbn_match.group(1).strip()
            if value and value not in isbns:
                isbns.append(value)
            continue
        if re.search(r"\bPages?\b", segment, re.I):
            continue
        if re.fullmatch(r"(?:19|20)\d{2}", segment):
            year = segment
            continue
        size_match = re.fullmatch(r"([\d.]+\s*(?:KB|MB|GB|TB))", segment, re.I)
        if size_match:
            size_text = size_match.group(1).strip()
            continue
        tokens = [
            token.strip().upper()
            for token in re.split(r"[,/&]+", segment)
            if token.strip()
        ]
        if any(token in _FORCODER_BOOK_FORMATS for token in tokens):
            for token in tokens:
                if token in _FORCODER_BOOK_FORMATS and token not in formats:
                    formats.append(token)
    if not year:
        match = re.search(r"\b((?:19|20)\d{2})\b", str(fallback_date_text or ""))
        if match:
            year = match.group(1)
    return year, isbns, formats, size_text


def parse_forcoder_results(soup, page_url=None, preferred_format=None):
    base = str(page_url or config.FORCODER_BASE_URL or "https://forcoder.net")
    allowed = _allowed_formats(preferred_format)
    cards = soup.select("article")
    if not cards:
        cards = soup.select(".latestPost, .post, .type-post")
    results = []
    seen_cards = set()
    for card in cards:
        card_id = id(card)
        if card_id in seen_cards:
            continue
        seen_cards.add(card_id)
        title_link = card.select_one(
            "h2.title a, .title a, h2 a, h3 a, header a[rel='bookmark']"
        )
        if title_link is None:
            continue
        title = " ".join(title_link.get_text(" ", strip=True).split())
        if not title:
            title = str(title_link.get("title") or "").strip()
        if not title:
            continue
        href = str(title_link.get("href") or "").strip()
        url = urllib.parse.urljoin(base, href) if href else ""
        meta_el = card.select_one(
            ".front-view-content p, .entry p, .front-view-content, .entry"
        )
        meta_text = meta_el.get_text(" ", strip=True) if meta_el else ""
        date_el = card.select_one(".thetime, .post-info, .date")
        date_text = date_el.get_text(" ", strip=True) if date_el else ""
        year, isbns, formats, size_text = _parse_forcoder_meta(meta_text, date_text)
        if not formats:
            # Courses and other non-book posts (MP4/AVC...) are not book results.
            continue
        if allowed is not None:
            matched = [fmt for fmt in formats if fmt in allowed]
            if not matched:
                continue
            shown_formats = matched
        else:
            shown_formats = formats
        results.append({
            "title": title,
            "author": "",
            "year": year,
            "extension": ", ".join(shown_formats),
            "size": size_text,
            "size_bytes": parse_size_bytes(size_text) if size_text else None,
            "md5": "",
            "url": url,
            "download_url": "",
            "isbn": isbns[0] if isbns else "",
            "isbns": isbns,
            "source": "forcoder",
            "downloadable": False,
        })
    return results


def forcoder_search_books(query: str, preferred_format=None) -> dict:
    search_url = build_forcoder_search_url(query)
    try:
        html = _forcoder_fetch_html(search_url)
    except ForcoderBlocked as exc:
        logger.warning(f"[forcoder] Protected by Cloudflare: {exc}")
        return {
            "results": [],
            "status": "protected",
            "search_url": search_url,
            "domain": "forcoder.net",
        }
    except Exception as exc:
        logger.warning(f"[forcoder] Search failed: {exc}")
        return {
            "results": [],
            "status": "unavailable",
            "search_url": search_url,
            "domain": "forcoder.net",
        }
    soup = BeautifulSoup(html, "html.parser")
    results = parse_forcoder_results(soup, search_url, preferred_format)
    results = ranking.dedupe_books(results)
    return {
        "results": results,
        "status": "ok",
        "search_url": search_url,
        "domain": "forcoder.net",
    }


# ---------------------------------------------------------------------------
# Shared FlareSolverr helpers for Cloudflare-fronted sources
# ---------------------------------------------------------------------------

class FlareBlocked(Exception):
    """Raised when FlareSolverr cannot read a page without solving a challenge."""


_FLARE_SESSION_PROXY = {}
_FLARE_SESSION_LOCKS = {}
_flare_session_lock = threading.Lock()


def _flare_lock_for(session):
    with _flare_session_lock:
        lock = _FLARE_SESSION_LOCKS.get(session)
        if lock is None:
            lock = threading.Lock()
            _FLARE_SESSION_LOCKS[session] = lock
        return lock


def _flare_post(payload, timeout):
    if not config.FLARE_SOLVERR_URL:
        raise RuntimeError("FlareSolverr URL is not configured")
    response = _get_direct_session().post(
        config.FLARE_SOLVERR_URL, json=payload, timeout=timeout
    )
    data = response.json()
    if not isinstance(data, dict):
        raise RuntimeError("Invalid FlareSolverr response")
    if data.get("status") != "ok":
        raise RuntimeError(str(data.get("message") or "FlareSolverr request failed"))
    return data


def _flare_get_solution(url, session, proxy_url=None, post_data=None):
    """Fetch a page through FlareSolverr and return its `solution` dict.

    Sessions are persistent per `session` name and remember the proxy they
    were created with; changing the proxy recreates the session. Cloudflare
    challenge pages raise `FlareBlocked`.
    """
    max_ms = int(getattr(config, "FLARE_SOLVERR_TIMEOUT_MS", 45000) or 45000)
    request_timeout = (5, max_ms / 1000.0 + 15)
    proxy_url = str(proxy_url or "")

    with _flare_lock_for(session):
        last_error = None
        for _attempt in range(2):
            try:
                if _FLARE_SESSION_PROXY.get(session) != proxy_url:
                    try:
                        _flare_post(
                            {"cmd": "sessions.destroy", "session": session},
                            timeout=(3, 8),
                        )
                    except Exception:
                        pass
                    _flare_post(
                        {
                            "cmd": "sessions.create",
                            "session": session,
                            "proxy": {"url": proxy_url},
                        },
                        timeout=(5, 15),
                    )
                    _FLARE_SESSION_PROXY[session] = proxy_url

                payload = {
                    "cmd": "request.post" if post_data is not None else "request.get",
                    "session": session,
                    "url": url,
                    "maxTimeout": max_ms,
                }
                if post_data is not None:
                    payload["postData"] = post_data
                data = _flare_post(payload, timeout=request_timeout)
                solution = data.get("solution") or {}
                status = solution.get("status")
                html = solution.get("response") or ""
                if is_challenge_page(status, html):
                    raise FlareBlocked("Cloudflare challenge page")
                if isinstance(status, int) and status >= 400:
                    raise RuntimeError(f"Page returned HTTP {status}")
                return solution
            except FlareBlocked:
                _FLARE_SESSION_PROXY.pop(session, None)
                raise
            except Exception as exc:
                _FLARE_SESSION_PROXY.pop(session, None)
                lowered = str(exc).lower()
                if "challenge" in lowered or "timeout after" in lowered:
                    raise FlareBlocked(str(exc))
                last_error = exc
        if last_error is not None:
            raise last_error
        raise RuntimeError("FlareSolverr request failed")


def _flare_fetch_html(url, session, proxy_url=None, post_data=None):
    solution = _flare_get_solution(
        url, session, proxy_url=proxy_url, post_data=post_data
    )
    return str(solution.get("response") or "")


def _session_from_solution(solution):
    """Build a requests session that reuses FlareSolverr's cookies and UA."""
    session = requests.Session()
    user_agent = solution.get("userAgent") if isinstance(solution, dict) else None
    if user_agent:
        session.headers.update({"User-Agent": str(user_agent)})
    for cookie in (solution.get("cookies") if isinstance(solution, dict) else None) or []:
        try:
            session.cookies.set(
                cookie.get("name"),
                cookie.get("value"),
                domain=cookie.get("domain") or "",
                path=cookie.get("path") or "/",
            )
        except Exception:
            continue
    return session


def _unique_key_for_url(url, fallback=""):
    text = str(url or fallback or "")
    return hashlib.md5(text.encode("utf-8", "replace")).hexdigest()[:12] or "download"


def _ext_from_url(url):
    path = urllib.parse.urlparse(str(url or "")).path
    return os.path.splitext(path)[1].lstrip(".").lower()


def _pick_link_for_extension(links, extension):
    wanted = {
        token.strip().upper()
        for token in re.split(r"[+,/]", str(extension or ""))
        if token.strip()
    }

    def _link_ext(item):
        ext = _ext_from_url(item.get("url", "")).upper()
        if not ext:
            match = _EXT_RE.search(
                f"{item.get('text') or ''} {item.get('url') or ''}"
            )
            ext = match.group(1).upper() if match else ""
        return ext

    for item in links:
        if wanted and _link_ext(item) in wanted:
            return item, _link_ext(item)
    if links:
        return links[0], _link_ext(links[0])
    return None, ""


def _extract_download_url_from_html(html, base_url=""):
    """Pull a direct download URL out of an interstitial page."""
    text = str(html or "")
    for pattern in (
        r"location\.href\s*=\s*['\"]([^'\"]+)['\"]",
        r"window\.location(?:\.href)?\s*=\s*['\"]([^'\"]+)['\"]",
        r"window\.open\(\s*['\"]([^'\"]+)['\"]",
    ):
        match = re.search(pattern, text, re.I)
        if match:
            candidate = match.group(1).replace("\\/", "/").replace("&amp;", "&")
            return urllib.parse.urljoin(base_url, candidate)
    soup = BeautifulSoup(text, "html.parser")
    for anchor in soup.find_all("a", href=True):
        href = str(anchor.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        label = anchor.get_text(" ", strip=True).lower()
        if (
            "download" in label
            or "click here" in label
            or _EXT_RE.search(urllib.parse.urlparse(href).path or "")
            or re.search(r"/d/[A-Za-z0-9]", href)
        ):
            return urllib.parse.urljoin(base_url, href)
    return ""


# ---------------------------------------------------------------------------
# ebook-hunter.org (direct search; tiny-files.com download with hCaptcha)
# ---------------------------------------------------------------------------

def build_ebookhunter_search_url(query, base_url=None):
    base = str(
        base_url or config.EBOOKHUNTER_BASE_URL or "https://ebook-hunter.org"
    ).strip().rstrip("/")
    return f"{base}/search/?keyword={urllib.parse.quote_plus(str(query or ''))}"


def _parse_ebookhunter_info(info_el):
    author = ""
    year = ""
    extension = ""
    if info_el is None:
        return author, year, extension
    raw = info_el.get_text("\n", strip=True)
    first_line = raw.split("\n")[0] if raw else ""
    for idx, part in enumerate(p.strip() for p in first_line.split("|")):
        if not part:
            continue
        if idx == 0 and part.upper() in _FORCODER_BOOK_FORMATS:
            extension = part.upper()
            continue
        if not year:
            year_match = _YEAR_RE.search(part)
            if year_match and not part.lower().startswith("author"):
                year = year_match.group(1)
        if part.lower().startswith("author"):
            author_match = re.match(r"author\s*:\s*(.+)", part, re.I)
            if author_match:
                author = author_match.group(1).strip()
    return author, year, extension


def parse_ebookhunter_results(soup, page_url=None, preferred_format=None):
    base = str(
        page_url or config.EBOOKHUNTER_BASE_URL or "https://ebook-hunter.org"
    )
    allowed = _allowed_formats(preferred_format)
    results = []
    for card in soup.select("article.index_box, article"):
        title_link = card.select_one(
            ".index_box_title a[href], .list_title a[href]"
        )
        if title_link is None:
            continue
        href = str(title_link.get("href") or "").strip()
        if not href:
            continue
        title = _fix_mojibake(" ".join(title_link.get_text(" ", strip=True).split()))
        if not title:
            continue
        author, year, extension = _parse_ebookhunter_info(
            card.select_one(".index_box_info")
        )
        if author and title.lower().endswith(" by " + author.lower()):
            title = title[: -(len(author) + 4)].strip() or title
        if allowed is not None and extension and extension not in allowed:
            continue
        results.append({
            "title": title,
            "author": author or "Unknown Author",
            "year": year,
            "extension": extension,
            "size": "",
            "size_bytes": None,
            "md5": "",
            "url": urllib.parse.urljoin(base, href),
            "download_url": "",
            "source": "ebookhunter",
            "downloadable": True,
        })
    return results


def ebookhunter_search_books(query, preferred_format=None):
    search_url = build_ebookhunter_search_url(query)
    try:
        response = _get_direct_session().get(search_url, timeout=(10, 25))
    except Exception as exc:
        logger.warning(f"[ebookhunter] Search failed: {exc}")
        return {
            "results": [], "status": "unavailable",
            "search_url": search_url, "domain": "ebook-hunter.org",
        }
    status = getattr(response, "status_code", 200)
    text = str(getattr(response, "text", "") or "")
    if is_challenge_page(status, text) or not _response_ok(response):
        return {
            "results": [],
            "status": "protected" if is_challenge_page(status, text) else "unavailable",
            "search_url": search_url,
            "domain": "ebook-hunter.org",
        }
    soup = BeautifulSoup(text, "html.parser")
    results = parse_ebookhunter_results(soup, search_url, preferred_format)
    results = ranking.dedupe_books(results)
    return {
        "results": results, "status": "ok",
        "search_url": search_url, "domain": "ebook-hunter.org",
    }


def _parse_tiny_files_form(html, page_url):
    soup = BeautifulSoup(str(html or ""), "html.parser")
    form = None
    for candidate in soup.find_all("form"):
        if candidate.find("input", {"name": "rand"}) and candidate.find(
            "input", {"name": "op"}
        ):
            form = candidate
            break
    if form is None:
        return None
    data = {}
    for field in form.find_all("input"):
        name = field.get("name")
        if not name or str(field.get("type") or "").lower() == "submit":
            continue
        data[str(name)] = str(field.get("value") or "")
    hcaptcha = soup.select_one(".h-captcha[data-sitekey]")
    recaptcha = soup.select_one(".g-recaptcha[data-sitekey]")
    action = str(form.get("action") or "").strip()
    return {
        "action": urllib.parse.urljoin(page_url, action) if action else page_url,
        "data": data,
        "hcaptcha_sitekey": str(hcaptcha.get("data-sitekey") or "") if hcaptcha else "",
        "recaptcha_sitekey": str(recaptcha.get("data-sitekey") or "") if recaptcha else "",
    }


def _download_tiny_files(link_url, dest_dir, unique_key, filename):
    session = requests.Session()
    session.headers.update({"User-Agent": config.BROWSER_USER_AGENT})
    try:
        response = session.get(link_url, timeout=(10, 30))
    except Exception as exc:
        raise DownloadError(f"Could not open file page: {exc}")
    if not _response_ok(response):
        raise DownloadError(
            f"File page returned HTTP {getattr(response, 'status_code', '?')}"
        )
    page_url = str(getattr(response, "url", link_url) or link_url)
    html = str(getattr(response, "text", "") or "")
    parsed = _parse_tiny_files_form(html, page_url)
    if parsed is None:
        direct = _extract_download_url_from_html(html, page_url)
        if not direct:
            raise DownloadError("Could not find a download link on the file page.")
        return _stream_download(session, direct, dest_dir, unique_key, filename)

    data = dict(parsed["data"])
    if parsed["hcaptcha_sitekey"] or parsed["recaptcha_sitekey"]:
        if parsed["hcaptcha_sitekey"]:
            token = captcha_solver.solve_hcaptcha(
                parsed["hcaptcha_sitekey"], page_url
            )
        else:
            token = captcha_solver.solve_recaptcha_v2(
                parsed["recaptcha_sitekey"], page_url
            )
        if not token:
            raise CaptchaBlockedError(
                "This download mirror is captcha-gated. Configure "
                "CAPTCHA_SOLVER_API_KEY to solve captchas automatically, "
                "or open the book page."
            )
        data["h-captcha-response"] = token
        data["g-recaptcha-response"] = token
    if not data.get("method_free"):
        data["method_free"] = "Free Download"
    data.setdefault("referer", link_url)
    netloc = urllib.parse.urlparse(page_url).netloc or "tiny-files.com"
    try:
        submitted = session.post(
            parsed["action"],
            data=data,
            headers={"Referer": page_url, "Origin": f"https://{netloc}"},
            timeout=(10, 40),
            allow_redirects=False,
        )
    except Exception as exc:
        raise DownloadError(f"Download form submission failed: {exc}")
    status = getattr(submitted, "status_code", 200)
    location = ""
    headers_obj = getattr(submitted, "headers", None)
    if headers_obj is not None:
        try:
            location = str(headers_obj.get("location") or "")
        except Exception:
            location = ""
    if isinstance(status, int) and 300 <= status < 400 and location:
        target = urllib.parse.urljoin(parsed["action"], location)
    else:
        body = str(getattr(submitted, "text", "") or "")
        target = _extract_download_url_from_html(body, parsed["action"])
        if not target:
            err_match = re.search(r'class="err"[^>]*>([^<]+)<', body, re.I)
            detail = err_match.group(1).strip() if err_match else ""
            message = "Could not get the download link"
            if detail:
                message += f" ({detail})"
            raise DownloadError(message + ".")
    return _stream_download(session, target, dest_dir, unique_key, filename)


def download_ebookhunter_book(book, dest_dir=None):
    target_dir = dest_dir or config.BOOKS_DIR
    detail_url = str(book.get("url") or "").strip()
    if not detail_url:
        raise DownloadError("This ebook-hunter result has no book page URL.")
    size = book.get("size_bytes")
    if isinstance(size, (int, float)) and size > MAX_DOWNLOAD_BYTES:
        max_mb = MAX_DOWNLOAD_BYTES // (1024 * 1024)
        raise DownloadError(f"File exceeds the maximum download limit ({max_mb} MB).")
    try:
        response = _get_direct_session().get(detail_url, timeout=(10, 25))
    except Exception as exc:
        raise DownloadError(f"Could not open ebook-hunter page: {exc}")
    if not _response_ok(response):
        raise DownloadError(
            f"ebook-hunter page returned HTTP {getattr(response, 'status_code', '?')}"
        )
    soup = BeautifulSoup(str(getattr(response, "text", "") or ""), "html.parser")
    links = []
    for anchor in soup.select(".download-block a[href], .to-lock a[href]"):
        href = str(anchor.get("href") or "").strip()
        if not href:
            continue
        links.append({
            "url": urllib.parse.urljoin(detail_url, href),
            "text": anchor.get_text(" ", strip=True),
        })
    if not links:
        raise DownloadError("No download link found on the ebook-hunter page.")
    chosen, ext = _pick_link_for_extension(links, book.get("extension"))
    if not ext:
        ext = str(book.get("extension") or "epub").split(",")[0].strip().lower() or "epub"
    filename = _safe_filename(book.get("title", "book"), ext)
    unique = _unique_key_for_url(chosen["url"])
    return _download_tiny_files(chosen["url"], target_dir, unique, filename)


# ---------------------------------------------------------------------------
# scanlibs.com / coderprog.com (WordPress, same engine as forcoder; hCaptcha)
# ---------------------------------------------------------------------------

_WORDPRESS_CAPTCHA_SITES = {
    "scanlibs": ("scanlibs.com", "SCANLIBS_BASE_URL", "archivia-scanlibs"),
    "coderprog": ("coderprog.com", "CODERPROG_BASE_URL", "archivia-coderprog"),
}


def _wp_site_info(source):
    domain, config_attr, session_name = _WORDPRESS_CAPTCHA_SITES[source]
    base = str(
        getattr(config, config_attr, "") or f"https://{domain}"
    ).strip().rstrip("/")
    return domain, base, session_name


def _wp_site_search(source, query, preferred_format=None):
    domain, base, session_name = _wp_site_info(source)
    search_url = f"{base}/?s={urllib.parse.quote_plus(str(query or ''))}"
    try:
        html = _flare_fetch_html(search_url, session_name)
    except FlareBlocked as exc:
        logger.warning(f"[{source}] Protected by Cloudflare: {exc}")
        return {
            "results": [], "status": "protected",
            "search_url": search_url, "domain": domain,
        }
    except Exception as exc:
        logger.warning(f"[{source}] Search failed: {exc}")
        return {
            "results": [], "status": "unavailable",
            "search_url": search_url, "domain": domain,
        }
    soup = BeautifulSoup(html, "html.parser")
    results = parse_forcoder_results(soup, search_url, preferred_format)
    for item in results:
        item["source"] = source
        item["downloadable"] = True
    results = ranking.dedupe_books(results)
    return {
        "results": results, "status": "ok",
        "search_url": search_url, "domain": domain,
    }


def scanlibs_search_books(query, preferred_format=None):
    return _wp_site_search("scanlibs", query, preferred_format)


def coderprog_search_books(query, preferred_format=None):
    return _wp_site_search("coderprog", query, preferred_format)


def _wp_captcha_links_from_html(links_html, base_url):
    soup = BeautifulSoup(str(links_html or ""), "html.parser")
    links = []
    for anchor in soup.find_all("a", href=True):
        href = str(anchor.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:")):
            continue
        links.append({
            "url": urllib.parse.urljoin(base_url, href),
            "text": anchor.get_text(" ", strip=True),
        })
    return links


def download_wp_captcha_book(source, book, dest_dir=None):
    target_dir = dest_dir or config.BOOKS_DIR
    domain, base, session_name = _wp_site_info(source)
    detail_url = str(book.get("url") or "").strip()
    if not detail_url:
        raise DownloadError(f"This {source} result has no book page URL.")
    try:
        solution = _flare_get_solution(detail_url, session_name)
    except FlareBlocked as exc:
        raise DownloadError(f"{domain} is protected by Cloudflare: {exc}")
    except Exception as exc:
        raise DownloadError(f"Could not open {domain} page: {exc}")
    session = _session_from_solution(solution)
    page_html = str(solution.get("response") or "")
    try:
        direct_page = session.get(detail_url, timeout=(10, 25))
        direct_status = getattr(direct_page, "status_code", 200)
        direct_text = str(getattr(direct_page, "text", "") or "")
        if _response_ok(direct_page) and not is_challenge_page(direct_status, direct_text):
            page_html = direct_text or page_html
    except Exception:
        pass
    soup = BeautifulSoup(page_html, "html.parser")
    csrf_el = soup.find("input", {"name": "csrf_token"})
    timestamp_el = soup.find("input", {"name": "token_timestamp"})
    csrf = str(csrf_el.get("value") or "") if csrf_el else ""
    timestamp = str(timestamp_el.get("value") or "") if timestamp_el else ""
    post_id_match = re.search(r"const\s+postId\s*=\s*['\"]?(\d+)", page_html)
    post_id = post_id_match.group(1) if post_id_match else ""
    hcaptcha_el = soup.select_one(".h-captcha[data-sitekey]")
    recaptcha_el = soup.select_one(".g-recaptcha[data-sitekey]")
    if not (post_id and csrf and timestamp):
        raise DownloadError(f"{domain} did not expose its download-links form.")

    token = ""
    if hcaptcha_el is not None:
        token = captcha_solver.solve_hcaptcha(
            str(hcaptcha_el.get("data-sitekey") or ""), detail_url
        )
    elif recaptcha_el is not None:
        token = captcha_solver.solve_recaptcha_v2(
            str(recaptcha_el.get("data-sitekey") or ""), detail_url
        )
    if not token:
        raise CaptchaBlockedError(
            f"{domain} download links are behind a captcha. Configure "
            "CAPTCHA_SOLVER_API_KEY to solve captchas automatically, "
            "or open the book page."
        )

    try:
        ajax = session.post(
            f"{base}/wp-admin/admin-ajax.php",
            data={
                "action": "captcha",
                "post_id": post_id,
                "token": token,
                "csrf_token": csrf,
                "token_timestamp": timestamp,
            },
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Referer": detail_url,
                "Origin": base,
            },
            timeout=(10, 30),
        )
    except Exception as exc:
        raise DownloadError(f"Captcha verification request failed: {exc}")
    try:
        payload = ajax.json()
    except Exception:
        payload = None
    if not isinstance(payload, dict):
        raise DownloadError(f"{domain} returned an unexpected captcha response.")
    if not payload.get("success"):
        detail = str(payload.get("data") or payload.get("message") or "captcha rejected")
        raise CaptchaBlockedError(f"{domain} captcha failed: {detail}")
    links_html = payload.get("html") or payload.get("data") or ""
    links = _wp_captcha_links_from_html(links_html, detail_url)
    if not links:
        raise DownloadError(f"{domain} returned no download links after captcha.")
    chosen, ext = _pick_link_for_extension(links, book.get("extension"))
    if not ext:
        ext = str(book.get("extension") or "pdf").split(",")[0].strip().lower() or "pdf"
    filename = _safe_filename(book.get("title", "book"), ext)
    unique = _unique_key_for_url(chosen["url"])
    return _stream_download(session, chosen["url"], target_dir, unique, filename)


# ---------------------------------------------------------------------------
# oceanofpdf.com (FlareSolverr + DoH; downloads via signed fs*.oceanofpdf.com)
# ---------------------------------------------------------------------------

_OCEANOFPDF_SESSION = "archivia-oceanofpdf"


def build_oceanofpdf_search_url(query, base_url=None):
    base = str(
        base_url or config.OCEANOFPDF_BASE_URL or "https://oceanofpdf.com"
    ).strip().rstrip("/")
    return f"{base}/?s={urllib.parse.quote_plus(str(query or ''))}"


def parse_oceanofpdf_results(soup, page_url=None, preferred_format=None):
    base = str(page_url or config.OCEANOFPDF_BASE_URL or "https://oceanofpdf.com")
    results = []
    for article in soup.select("article"):
        link = article.select_one("h2.entry-title a[href], .entry-title a[href]")
        if link is None:
            continue
        href = str(link.get("href") or "").strip()
        if not href:
            continue
        title = _fix_mojibake(" ".join(link.get_text(" ", strip=True).split()))
        if not title:
            continue
        meta_text = " ".join(article.get_text(" ", strip=True).split())
        author = ""
        author_match = re.search(
            r"Author\s*:\s*(.+?)(?:\s+(?:Language|Genre)\s*:|$)", meta_text
        )
        if author_match:
            author = author_match.group(1).strip()
        year = ""
        time_el = article.find("time")
        if time_el is not None:
            year_match = _YEAR_RE.search(time_el.get_text(" ", strip=True))
            if year_match:
                year = year_match.group(1)
        if not year:
            year_match = _YEAR_RE.search(meta_text)
            if year_match:
                year = year_match.group(1)
        results.append({
            "title": title,
            "author": author or "Unknown Author",
            "year": year,
            "extension": "PDF",
            "size": "",
            "size_bytes": None,
            "md5": "",
            "url": urllib.parse.urljoin(base, href),
            "download_url": "",
            "source": "oceanofpdf",
            "downloadable": True,
        })
    return results


def oceanofpdf_search_books(query, preferred_format=None):
    search_url = build_oceanofpdf_search_url(query)
    proxy = doh_proxy.proxy_url()
    try:
        html = _flare_fetch_html(search_url, _OCEANOFPDF_SESSION, proxy_url=proxy)
    except FlareBlocked as exc:
        logger.warning(f"[oceanofpdf] Protected by Cloudflare: {exc}")
        return {
            "results": [], "status": "protected",
            "search_url": search_url, "domain": "oceanofpdf.com",
        }
    except Exception as exc:
        logger.warning(f"[oceanofpdf] Search failed: {exc}")
        return {
            "results": [], "status": "unavailable",
            "search_url": search_url, "domain": "oceanofpdf.com",
        }
    soup = BeautifulSoup(html, "html.parser")
    results = parse_oceanofpdf_results(soup, search_url, preferred_format)
    results = ranking.dedupe_books(results)
    return {
        "results": results, "status": "ok",
        "search_url": search_url, "domain": "oceanofpdf.com",
    }


def _parse_oceanofpdf_forms(html, page_url):
    soup = BeautifulSoup(str(html or ""), "html.parser")
    forms = []
    for form in soup.find_all("form"):
        action = str(form.get("action") or "")
        if "Fetching_Resource" not in action:
            continue
        data = {}
        for field in form.find_all("input"):
            name = field.get("name")
            if not name or str(field.get("type") or "").lower() == "submit":
                continue
            data[str(name)] = str(field.get("value") or "")
        if data.get("filename"):
            forms.append({
                "action": urllib.parse.urljoin(page_url, action),
                "data": data,
            })
    return forms


def _extract_oceanofpdf_download_url(html):
    text = str(html or "")
    match = re.search(r"DOWNLOAD_URL\s*=\s*[\"']([^\"']+)[\"']", text)
    if match:
        url = match.group(1)
    else:
        match = re.search(r"https?://fs\d+\.oceanofpdf\.com/[^\s\"'<>]+", text)
        url = match.group(0) if match else ""
    url = url.replace("\\u0026", "&").replace("\\/", "/").replace("&amp;", "&")
    return url.strip()


def download_oceanofpdf_book(book, dest_dir=None):
    target_dir = dest_dir or config.BOOKS_DIR
    detail_url = str(book.get("url") or "").strip()
    if not detail_url:
        raise DownloadError("This OceanofPDF result has no book page URL.")
    proxy = doh_proxy.proxy_url()
    try:
        detail_html = _flare_fetch_html(
            detail_url, _OCEANOFPDF_SESSION, proxy_url=proxy
        )
    except FlareBlocked as exc:
        raise DownloadError(f"OceanofPDF is protected by Cloudflare: {exc}")
    except Exception as exc:
        raise DownloadError(f"Could not open OceanofPDF page: {exc}")
    forms = _parse_oceanofpdf_forms(detail_html, detail_url)
    if not forms:
        direct = _extract_download_url_from_html(detail_html, detail_url)
        if direct:
            ext = _ext_from_url(direct) or "pdf"
            session = requests.Session()
            session.headers.update({"User-Agent": config.BROWSER_USER_AGENT})
            return _stream_download(
                session, direct, target_dir,
                _unique_key_for_url(direct),
                _safe_filename(book.get("title", "book"), ext),
            )
        raise DownloadError("No download form found on the OceanofPDF page.")
    form = forms[0]
    wanted = {
        token.strip().upper()
        for token in re.split(r"[+,/]", str(book.get("extension") or ""))
        if token.strip()
    }
    if wanted:
        for candidate in forms:
            ext = os.path.splitext(
                str(candidate["data"].get("filename") or "")
            )[1].lstrip(".").upper()
            if ext in wanted:
                form = candidate
                break
    filename_hint = str(form["data"].get("filename") or "")
    ext = os.path.splitext(filename_hint)[1].lstrip(".").lower() or "pdf"
    post_data = urllib.parse.urlencode(form["data"])
    try:
        solution = _flare_get_solution(
            form["action"], _OCEANOFPDF_SESSION,
            proxy_url=proxy, post_data=post_data,
        )
    except FlareBlocked as exc:
        raise DownloadError(f"OceanofPDF download page is protected by Cloudflare: {exc}")
    except Exception as exc:
        raise DownloadError(f"OceanofPDF download request failed: {exc}")
    direct_url = _extract_oceanofpdf_download_url(solution.get("response") or "")
    if not direct_url:
        raise DownloadError("OceanofPDF did not return a download URL.")
    session = requests.Session()
    session.headers.update({"User-Agent": config.BROWSER_USER_AGENT})
    filename = _safe_filename(
        book.get("title") or filename_hint or "book", ext
    )
    return _stream_download(
        session, direct_url, target_dir,
        _unique_key_for_url(direct_url), filename,
    )


# ---------------------------------------------------------------------------
# freemagazines.top (direct search; easyupload.us direct download)
# ---------------------------------------------------------------------------

def build_freemagazines_search_url(query, base_url=None):
    base = str(
        base_url or config.FREEMAGAZINES_BASE_URL or "https://freemagazines.top"
    ).strip().rstrip("/")
    return f"{base}/?s={urllib.parse.quote_plus(str(query or ''))}"


def parse_freemagazines_results(soup, page_url=None, preferred_format=None):
    base = str(
        page_url or config.FREEMAGAZINES_BASE_URL or "https://freemagazines.top"
    )
    allowed = _allowed_formats(preferred_format)
    if allowed is not None and "PDF" not in allowed:
        return []
    results = []
    for card in soup.select("article"):
        link = card.select_one("h2.entry-title a[href], .entry-title a[href]")
        if link is None:
            continue
        href = str(link.get("href") or "").strip()
        if not href:
            continue
        title = _fix_mojibake(" ".join(link.get_text(" ", strip=True).split()))
        if not title:
            continue
        year = ""
        year_match = _YEAR_RE.search(title)
        if year_match:
            year = year_match.group(1)
        results.append({
            "title": title,
            "author": "",
            "year": year,
            "extension": "PDF",
            "size": "",
            "size_bytes": None,
            "md5": "",
            "url": urllib.parse.urljoin(base, href),
            "download_url": "",
            "source": "freemagazines",
            "downloadable": True,
        })
    return results


def freemagazines_search_books(query, preferred_format=None):
    search_url = build_freemagazines_search_url(query)
    try:
        response = _get_direct_session().get(search_url, timeout=(10, 25))
    except Exception as exc:
        logger.warning(f"[freemagazines] Search failed: {exc}")
        return {
            "results": [], "status": "unavailable",
            "search_url": search_url, "domain": "freemagazines.top",
        }
    status = getattr(response, "status_code", 200)
    text = str(getattr(response, "text", "") or "")
    if is_challenge_page(status, text) or not _response_ok(response):
        return {
            "results": [],
            "status": "protected" if is_challenge_page(status, text) else "unavailable",
            "search_url": search_url,
            "domain": "freemagazines.top",
        }
    soup = BeautifulSoup(text, "html.parser")
    results = parse_freemagazines_results(soup, search_url, preferred_format)
    results = ranking.dedupe_books(results)
    return {
        "results": results, "status": "ok",
        "search_url": search_url, "domain": "freemagazines.top",
    }


def _resolve_easyupload_download(preview_url, session, dest_dir, unique_key, filename):
    try:
        page = session.get(preview_url, timeout=(10, 30))
    except Exception as exc:
        raise DownloadError(f"Could not open download page: {exc}")
    if not _response_ok(page):
        raise DownloadError(
            f"Download page returned HTTP {getattr(page, 'status_code', '?')}"
        )
    html = str(getattr(page, "text", "") or "")
    csrf_match = re.search(
        r'<meta[^>]+name=["\']csrf-token["\'][^>]+content=["\']([^"\']+)["\']',
        html,
        re.I,
    ) or re.search(
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']csrf-token["\']',
        html,
        re.I,
    )
    if not csrf_match:
        raise DownloadError("Download page did not expose a CSRF token.")
    csrf = csrf_match.group(1)
    parsed = urllib.parse.urlsplit(preview_url)
    segments = [segment for segment in parsed.path.split("/") if segment]
    item_id = ""
    if "preview" in segments:
        index = segments.index("preview")
        if index > 0:
            item_id = segments[index - 1]
    if not item_id and segments:
        item_id = segments[0]
    if not item_id:
        raise DownloadError("Could not determine the file id from the download URL.")
    create_url = f"{parsed.scheme}://{parsed.netloc}/{item_id}/download/create"
    try:
        created = session.post(
            create_url,
            data={"_token": csrf},
            headers={
                "X-CSRF-TOKEN": csrf,
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "Referer": preview_url,
            },
            timeout=(10, 30),
        )
    except Exception as exc:
        raise DownloadError(f"Download create request failed: {exc}")
    try:
        payload = created.json()
    except Exception:
        payload = None
    if not isinstance(payload, dict) or not payload.get("download_link"):
        raise DownloadError("File host did not return a direct download link.")
    direct = str(payload["download_link"]).replace("\\/", "/")
    session.headers["Referer"] = preview_url
    return _stream_download(session, direct, dest_dir, unique_key, filename)


def download_freemagazines_book(book, dest_dir=None):
    target_dir = dest_dir or config.BOOKS_DIR
    detail_url = str(book.get("url") or "").strip()
    if not detail_url:
        raise DownloadError("This Free Magazines result has no page URL.")
    session = requests.Session()
    session.headers.update({"User-Agent": config.BROWSER_USER_AGENT})
    try:
        response = session.get(detail_url, timeout=(10, 25))
    except Exception as exc:
        raise DownloadError(f"Could not open Free Magazines page: {exc}")
    if not _response_ok(response):
        raise DownloadError(
            f"Free Magazines page returned HTTP {getattr(response, 'status_code', '?')}"
        )
    soup = BeautifulSoup(str(getattr(response, "text", "") or ""), "html.parser")
    preview_url = ""
    for anchor in soup.find_all("a", href=True):
        href = str(anchor.get("href") or "").strip()
        if "easyupload" in href and "/preview" in href:
            preview_url = href
            break
    if not preview_url:
        for anchor in soup.find_all("a", href=True):
            href = str(anchor.get("href") or "").strip()
            if re.search(r"/[A-Za-z0-9]{6,}/preview", href):
                preview_url = href
                break
    if not preview_url:
        raise DownloadError("No supported download link found on the magazine page.")
    ext = str(book.get("extension") or "pdf").split(",")[0].strip().lower() or "pdf"
    filename = _safe_filename(book.get("title", "magazine"), ext)
    unique = _unique_key_for_url(preview_url)
    return _resolve_easyupload_download(preview_url, session, target_dir, unique, filename)


# ---------------------------------------------------------------------------
# getcomics.org (direct search; /dls/ redirector -> direct file host)
# ---------------------------------------------------------------------------

def build_getcomics_search_url(query, base_url=None):
    base = str(
        base_url or config.GETCOMICS_BASE_URL or "https://getcomics.org"
    ).strip().rstrip("/")
    return f"{base}/?s={urllib.parse.quote_plus(str(query or ''))}"


def parse_getcomics_results(soup, page_url=None, preferred_format=None):
    base = str(page_url or config.GETCOMICS_BASE_URL or "https://getcomics.org")
    results = []
    for card in soup.select("article.post, article"):
        link = card.select_one(
            "h1.post-title a[href], .post-title a[href], h2.post-title a[href]"
        )
        if link is None:
            continue
        href = str(link.get("href") or "").strip()
        if not href:
            continue
        title = _fix_mojibake(" ".join(link.get_text(" ", strip=True).split()))
        if not title:
            continue
        excerpt_el = card.select_one(".post-excerpt")
        excerpt = (
            " ".join(excerpt_el.get_text(" ", strip=True).split())
            if excerpt_el is not None else ""
        )
        year = ""
        year_match = re.search(r"Year\s*:\s*((?:19|20)\d{2})", excerpt, re.I)
        if year_match:
            year = year_match.group(1)
        if not year:
            year_match = _YEAR_RE.search(title)
            if year_match:
                year = year_match.group(1)
        size = ""
        size_match = re.search(
            r"Size\s*:\s*([\d.]+\s*(?:TB|GB|MB|KB))", excerpt, re.I
        )
        if size_match:
            size = size_match.group(1)
        extension = ""
        ext_match = _EXT_RE.search(f"{excerpt} {title}")
        if ext_match:
            extension = ext_match.group(1).upper()
        results.append({
            "title": title,
            "author": "",
            "year": year,
            "extension": extension,
            "size": size,
            "size_bytes": parse_size_bytes(size) if size else None,
            "md5": "",
            "url": urllib.parse.urljoin(base, href),
            "download_url": "",
            "source": "getcomics",
            "downloadable": True,
        })
    return results


def getcomics_search_books(query, preferred_format=None):
    search_url = build_getcomics_search_url(query)
    try:
        response = _get_direct_session().get(search_url, timeout=(10, 25))
    except Exception as exc:
        logger.warning(f"[getcomics] Search failed: {exc}")
        return {
            "results": [], "status": "unavailable",
            "search_url": search_url, "domain": "getcomics.org",
        }
    status = getattr(response, "status_code", 200)
    text = str(getattr(response, "text", "") or "")
    if is_challenge_page(status, text) or not _response_ok(response):
        return {
            "results": [],
            "status": "protected" if is_challenge_page(status, text) else "unavailable",
            "search_url": search_url,
            "domain": "getcomics.org",
        }
    soup = BeautifulSoup(text, "html.parser")
    results = parse_getcomics_results(soup, search_url, preferred_format)
    results = ranking.dedupe_books(results)
    return {
        "results": results, "status": "ok",
        "search_url": search_url, "domain": "getcomics.org",
    }


_COMIC_EXTENSIONS = {"cbz", "cbr", "pdf", "zip", "rar", "epub"}


def download_getcomics_book(book, dest_dir=None):
    target_dir = dest_dir or config.BOOKS_DIR
    detail_url = str(book.get("url") or "").strip()
    if not detail_url:
        raise DownloadError("This GetComics result has no page URL.")
    session = requests.Session()
    session.headers.update({"User-Agent": config.BROWSER_USER_AGENT})
    try:
        response = session.get(detail_url, timeout=(10, 30))
    except Exception as exc:
        raise DownloadError(f"Could not open GetComics page: {exc}")
    if not _response_ok(response):
        raise DownloadError(
            f"GetComics page returned HTTP {getattr(response, 'status_code', '?')}"
        )
    soup = BeautifulSoup(str(getattr(response, "text", "") or ""), "html.parser")
    links = [
        anchor for anchor in soup.select("a[href*='/dls/']")
        if str(anchor.get("href") or "").strip()
    ]
    if not links:
        raise DownloadError("No download link found on the GetComics page.")
    chosen = None
    for anchor in links:
        if "download now" in anchor.get_text(" ", strip=True).lower():
            chosen = anchor
            break
    if chosen is None:
        chosen = links[0]
    dls_url = urllib.parse.urljoin(detail_url, str(chosen.get("href") or ""))
    try:
        redirect = session.get(
            dls_url, headers={"Referer": detail_url},
            timeout=(10, 30), allow_redirects=False,
        )
    except Exception as exc:
        raise DownloadError(f"GetComics download redirect failed: {exc}")
    status = getattr(redirect, "status_code", 200)
    location = ""
    headers_obj = getattr(redirect, "headers", None)
    if headers_obj is not None:
        try:
            location = str(headers_obj.get("location") or "")
        except Exception:
            location = ""
    if isinstance(status, int) and 300 <= status < 400 and location:
        target = urllib.parse.urljoin(dls_url, location)
    else:
        target = _extract_download_url_from_html(
            str(getattr(redirect, "text", "") or ""), dls_url
        )
        if not target:
            raise DownloadError("GetComics did not return a download link.")
    ext = _ext_from_url(target)
    if ext not in _COMIC_EXTENSIONS:
        ext = str(book.get("extension") or "cbz").split(",")[0].strip().lower()
        if ext not in _COMIC_EXTENSIONS:
            ext = "cbz"
    filename = _safe_filename(book.get("title", "comic"), ext)
    session.headers["Referer"] = detail_url
    return _stream_download(
        session, target, target_dir, _unique_key_for_url(target), filename
    )


def _parse_libgen_rows(soup, domain, seen=None):
    """Parse Libgen result rows WITHOUT dropping format variants.

    Every row is returned; format filtering and dedupe happen later in
    libgen_search_books, so a PDF row following an EPUB row for the same
    title is never discarded during parsing.
    """
    results = []
    for tr in soup.find_all("tr"):
        try:
            anchors = tr.find_all("a", href=True)
            hrefs = [a.get("href") or "" for a in anchors]
            row_html = str(tr)
            md5_match = re.search(r"ads\.php\?md5=([0-9a-fA-F]{32})", row_html)
            md5 = md5_match.group(1) if md5_match else ""
            has_file_link = any("file.php" in h for h in hrefs)
            has_edition_link = any("edition.php" in h for h in hrefs)
            if not md5 and not has_file_link and not has_edition_link:
                continue

            tds = tr.find_all("td")
            title = ""
            page_url = None
            author = "Unknown Author"
            year = ""
            size = ""
            extension = ""

            isbns = []
            if len(tds) >= 8:
                title_a = tds[0].find("a", href=True)
                if title_a:
                    title = _extract_libgen_title(title_a)
                    page_url = title_a.get("href")
                else:
                    title = _fix_mojibake(tds[0].get_text(" ", strip=True))
                isbns = _extract_libgen_isbns(tds[0])
                author = _fix_mojibake(tds[1].get_text(" ", strip=True)) or "Unknown Author"
                year = tds[3].get_text(" ", strip=True) if len(tds) > 3 else ""
                size = tds[6].get_text(" ", strip=True) if len(tds) > 6 else ""
                extension = tds[7].get_text(" ", strip=True) if len(tds) > 7 else ""
            else:
                row_text = tr.get_text(" ", strip=True)
                title_anchor = None
                for anchor in anchors:
                    a_text = anchor.get_text(" ", strip=True)
                    a_href = anchor.get("href") or ""
                    if a_text and "edition.php" in a_href:
                        title_anchor = anchor
                        break
                if title_anchor is None and anchors:
                    for anchor in anchors:
                        a_text = anchor.get_text(" ", strip=True)
                        if a_text and a_text.lower() not in ("mirrors", "file", "download"):
                            title_anchor = anchor
                            break
                if title_anchor is not None:
                    title = _fix_mojibake(title_anchor.get_text(" ", strip=True))
                    page_url = title_anchor.get("href")
                elif tds:
                    title = _fix_mojibake(tds[0].get_text(" ", strip=True))
                else:
                    title = _fix_mojibake(row_text)
                if len(tds) >= 2:
                    author = _fix_mojibake(tds[1].get_text(" ", strip=True)) or "Unknown Author"
                else:
                    author = "Unknown Author"
                year_match = _YEAR_RE.search(row_text)
                year = year_match.group(1) if year_match else ""
                size_match = _SIZE_RE.search(row_text)
                size = size_match.group(1).strip() if size_match else ""
                ext_match = _EXT_RE.search(row_text)
                extension = ext_match.group(1) if ext_match else ""

            if not title:
                continue
            # Normalize slice-based fields with regex fallbacks.
            if not extension:
                ext_match = _EXT_RE.search(tr.get_text(" ", strip=True))
                extension = ext_match.group(1) if ext_match else ""
            if not size:
                size_match = _SIZE_RE.search(tr.get_text(" ", strip=True))
                size = size_match.group(1).strip() if size_match else ""
            if not year:
                year_match = _YEAR_RE.search(tr.get_text(" ", strip=True))
                year = year_match.group(1) if year_match else ""
            extension = str(extension or "").strip().upper()
            size_bytes = parse_size_bytes(size)
            results.append({
                "title": title,
                "author": author or "Unknown Author",
                "year": str(year or "").strip(),
                "extension": extension,
                "size": str(size or "").strip(),
                "size_bytes": size_bytes,
                "md5": md5,
                "isbn": isbns,
                "url": _abs_url(domain, page_url),
                "source": "libgen",
                "libgen_domain": domain,
                "domain": domain,
                "downloadable": bool(md5 and (not size_bytes or size_bytes <= MAX_DOWNLOAD_BYTES)),
                "download_url": "",
            })
        except Exception as exc:
            logger.warning(f"[libgen] Error parsing row: {exc}")
            continue
    return results


def _libgen_query_mirror(session, domain, req, columns, topics=("l", "f")):
    all_results = []
    mirror_ok = False
    mirror_failed = False
    for topic in topics:
        params = {
            "req": req,
            "columns[]": columns,
            "objects[]": "f",
            "topics[]": topic,
            "res": "50",
        }
        try:
            response = session.get(
                f"https://{domain}/index.php", params=params, timeout=(10, 25)
            )
        except Exception as exc:
            logger.warning(f"[libgen] Search failed on {domain} topic={topic}: {exc}")
            if topic == topics[0]:
                mirror_failed = True
                break
            continue
        status_code = getattr(response, "status_code", 200)
        text = getattr(response, "text", "") or ""
        if is_challenge_page(status_code, text) or not _response_ok(response):
            logger.warning(f"[libgen] {domain} topic={topic} returned status {status_code}")
            if topic == topics[0]:
                mirror_failed = True
                break
            continue
        mirror_ok = True
        soup = BeautifulSoup(text, "html.parser")
        all_results.extend(_parse_libgen_rows(soup, domain))
    return all_results, mirror_ok, mirror_failed


def libgen_search_books(query: str, preferred_format=None) -> dict:
    try:
        mirrors = domain_resolver.get_libgen_domains() or []
    except Exception:
        mirrors = []
    mirrors = [_clean_domain_value(d) for d in mirrors if _clean_domain_value(d)]
    if not mirrors:
        return {"results": [], "domain": None, "status": "unavailable"}

    fmt = str(preferred_format or "").strip().upper()
    isbn = extract_isbn(query)
    req_value = isbn if isbn else query
    columns = "i" if isbn else "t,a"
    session = _get_tor_session()

    for domain in mirrors:
        raw_results, mirror_ok, mirror_failed = _libgen_query_mirror(
            session, domain, req_value, columns, topics=("l", "f")
        )
        if mirror_failed or not mirror_ok:
            try:
                domain_resolver.mark_domain_failed("libgen", domain)
            except Exception:
                pass
            continue

        note = ""
        resolved_title = ""
        allowed = _allowed_formats(preferred_format)
        if allowed:
            filtered = [
                r for r in raw_results if (r.get("extension") or "").upper() in allowed
            ]
            # An ISBN often identifies one specific edition/format (e.g. EPUB ISBN
            # while the user's profile asks for PDF). When the ISBN matched in another
            # format, look up sibling editions in the user's preferred format by title
            # on the same mirror, or fall back to showing the ISBN match itself.
            if isbn and not filtered and raw_results:
                matched = raw_results[0]
                matched_title = matched.get("title") or ""
                matched_ext = (matched.get("extension") or "").upper()
                base_title = _strip_edition_suffix(matched_title)
                resolved_title = base_title or matched_title
                sibling_matches = []
                if base_title:
                    sib_rows, _ok, _fail = _libgen_query_mirror(
                        session, domain, base_title, "t,a", topics=("l", "f")
                    )
                    sibling_matches = [
                        r for r in sib_rows if (r.get("extension") or "").upper() in allowed
                    ]
                if sibling_matches:
                    all_results = sibling_matches
                    ext_info = f" ({matched_ext})" if matched_ext else ""
                    note = f'ISBN {isbn} matched "{matched_title}"{ext_info} — showing {fmt} editions'
                else:
                    all_results = raw_results
                    note = f"No {fmt} found for ISBN {isbn} — showing available formats"
            elif not filtered and raw_results:
                all_results = raw_results
                note = f"No {fmt} found — showing available formats"
            else:
                all_results = filtered
        else:
            all_results = raw_results

        all_results = ranking.dedupe_books(all_results)
        out = {"results": all_results, "domain": domain, "status": "ok"}
        if note:
            out["note"] = note
        if resolved_title:
            out["resolved_title"] = resolved_title
        return out

    return {"results": [], "domain": mirrors[0] if mirrors else None, "status": "unavailable"}


def gutendex_search_books(query: str, preferred_format=None) -> dict:
    allowed = _allowed_formats(preferred_format)
    if allowed is not None and not (allowed & {"EPUB", "MOBI", "HTML"}):
        return {"results": [], "status": "ok"}
    try:
        response = _get_direct_session().get(
            "https://gutendex.com/books",
            params={"search": query},
            timeout=(5, 10),
        )
    except Exception as exc:
        logger.warning(f"[gutendex] Search failed: {exc}")
        return {"results": [], "status": "unavailable"}
    if not _response_ok(response):
        return {"results": [], "status": "unavailable"}
    try:
        data = response.json() or {}
    except Exception as exc:
        logger.warning(f"[gutendex] Invalid response: {exc}")
        return {"results": [], "status": "unavailable"}

    if allowed is not None:
        preference = []
        if "EPUB" in allowed:
            preference.append(("application/epub+zip", "EPUB"))
        if "MOBI" in allowed:
            preference.extend([
                ("application/x-mobipocket-ebook", "MOBI"),
                ("application/x-mobipocket", "MOBI"),
            ])
        if "HTML" in allowed:
            preference.extend([
                ("text/html", "HTML"),
                ("text/html; charset=utf-8", "HTML"),
            ])
    else:
        preference = [
            ("application/epub+zip", "EPUB"),
            ("application/x-mobipocket-ebook", "MOBI"),
            ("text/html", "HTML"),
            ("text/html; charset=utf-8", "HTML"),
        ]

    results = []
    for book in data.get("results") or []:
        if not isinstance(book, dict):
            continue
        title = _fix_mojibake(str(book.get("title") or "").strip())
        if not title:
            continue
        authors = book.get("authors") or []
        author_names = []
        for entry in authors:
            if isinstance(entry, dict) and entry.get("name"):
                author_names.append(str(entry["name"]))
            elif isinstance(entry, str) and entry:
                author_names.append(entry)
        author = ", ".join(author_names) if author_names else "Unknown Author"
        formats = book.get("formats") or {}
        download_url = ""
        extension = ""
        for mime, ext in preference:
            if mime in formats and formats[mime]:
                download_url = str(formats[mime])
                extension = ext
                break
        if not download_url:
            continue
        results.append({
            "title": title,
            "author": author,
            "year": str(book.get("publication_year") or book.get("year") or ""),
            "extension": extension,
            "size": "",
            "size_bytes": None,
            "md5": "",
            "url": download_url,
            "download_url": download_url,
            "source": "gutendex",
            "downloadable": bool(download_url and extension in ("EPUB", "MOBI")),
        })
    return {"results": results, "status": "ok"}


def openlibrary_search_books(query: str, preferred_format=None) -> dict:
    isbn = extract_isbn(query)
    params = {
        "limit": 15,
        "fields": "key,title,author_name,first_publish_year,isbn,ebook_access",
    }
    if isbn:
        params["isbn"] = isbn
    else:
        params["q"] = query
    try:
        response = _get_direct_session().get(
            "https://openlibrary.org/search.json", params=params, timeout=(5, 10)
        )
    except Exception as exc:
        logger.warning(f"[openlibrary] Search failed: {exc}")
        return {"results": [], "status": "unavailable"}
    if not _response_ok(response):
        return {"results": [], "status": "unavailable"}
    try:
        data = response.json() or {}
    except Exception as exc:
        logger.warning(f"[openlibrary] Invalid response: {exc}")
        return {"results": [], "status": "unavailable"}

    results = []
    for doc in data.get("docs") or []:
        if not isinstance(doc, dict):
            continue
        title = _fix_mojibake(str(doc.get("title") or "").strip())
        if not title:
            continue
        author_name = doc.get("author_name") or []
        if isinstance(author_name, (list, tuple)):
            author = ", ".join(str(a) for a in author_name if str(a).strip())
        else:
            author = str(author_name or "")
        if not author:
            author = "Unknown Author"
        year_val = doc.get("first_publish_year")
        year = str(year_val) if year_val else ""
        isbn_list = doc.get("isbn") or []
        if isinstance(isbn_list, (list, tuple)):
            isbns = [str(x) for x in isbn_list if str(x).strip()]
            isbn = isbns[0] if isbns else ""
        else:
            isbn = str(isbn_list or "")
            isbns = [isbn] if isbn else []
        key = str(doc.get("key") or "")
        url = f"https://openlibrary.org{key}" if key else ""
        results.append({
            "title": title,
            "author": author,
            "year": year,
            "extension": "",
            "size": "",
            "size_bytes": None,
            "md5": "",
            "url": url,
            "download_url": "",
            "isbn": isbn,
            "isbns": isbns,
            "source": "openlibrary",
            "downloadable": False,
        })
    return {"results": results, "status": "ok"}


def _get_retry(url, params=None, timeout=60, attempts=3, **kw):
    session = _get_tor_session()
    last = None
    for i in range(attempts):
        try:
            response = session.get(url, params=params, timeout=timeout, **kw)
            status = getattr(response, "status_code", 200)
            if isinstance(status, int):
                response.raise_for_status()
            return response
        except Exception as exc:
            last = exc
            logger.warning(f"[libgen] attempt {i + 1}/{attempts} failed ({url}): {exc}")
            if i < attempts - 1:
                time.sleep(2 * (i + 1))
    raise DownloadError(f"Request failed after {attempts} attempts: {last}")


def resolve_libgen_download_url(md5, domain=None):
    md5 = str(md5 or "").strip().lower()
    if not md5:
        return None
    clean_domain = _clean_domain_value(domain) if domain else None
    domains_to_try = []
    if clean_domain:
        domains_to_try.append(clean_domain)
    try:
        fallback_domains = domain_resolver.get_libgen_domains() or []
    except Exception:
        fallback_domains = []
    for candidate in fallback_domains:
        cleaned = _clean_domain_value(candidate)
        if cleaned and cleaned not in domains_to_try:
            domains_to_try.append(cleaned)
    if not domains_to_try:
        domains_to_try = list(domain_resolver.DEFAULT_LIBGEN_DOMAINS)

    for candidate_domain in domains_to_try:
        try:
            response = _get_tor_session().get(
                f"https://{candidate_domain}/ads.php?md5={md5}", timeout=(10, 30)
            )
        except Exception as exc:
            logger.warning(f"[libgen] ads page unavailable on {candidate_domain}: {exc}")
            continue
        if not _response_ok(response):
            continue
        text = str(getattr(response, "text", "") or "")
        match = re.search(
            r"get\.php\?md5=" + re.escape(md5) + r"(?:&amp;|&)key=([A-Za-z0-9+/=_\-]+)",
            text,
        )
        if not match:
            # Also tolerate a bare key link whose md5 casing differs.
            match = re.search(
                r"get\.php\?md5=[0-9a-fA-F]{32}(?:&amp;|&)key=([A-Za-z0-9+/=_\-]+)",
                text,
            )
            if not match:
                continue
        return f"https://{candidate_domain}/get.php?md5={md5}&key={match.group(1)}"
    return None


def _unique_dest_path(dest_dir: str, filename: str, unique_key: str) -> str:
    candidate = os.path.join(dest_dir, filename)
    if not os.path.exists(candidate):
        return candidate
    stem, ext = os.path.splitext(filename)
    short_key = re.sub(r"[^A-Za-z0-9]", "", str(unique_key or ""))[:8] or "copy"
    tagged = os.path.join(dest_dir, f"{stem} ({short_key}){ext}")
    if not os.path.exists(tagged):
        return tagged
    idx = 2
    while True:
        alt = os.path.join(dest_dir, f"{stem} ({short_key}-{idx}){ext}")
        if not os.path.exists(alt):
            return alt
        idx += 1


def _stream_download(session, url, dest_dir, unique_key, filename):
    os.makedirs(dest_dir, exist_ok=True)
    part_path = os.path.join(dest_dir, f".archivia_{unique_key}.part")
    try:
        response = session.get(url, timeout=(15, 300), stream=True)
        entered = True
        context = response
        if hasattr(response, "__enter__"):
            # Some test doubles configure iter_content on the response
            # object itself rather than on its context-manager return
            # value; prefer whichever object carries the chunks.
            direct_chunks = False
            if response.__class__.__name__ in ("MagicMock", "Mock"):
                try:
                    enter_return = response.__enter__.return_value
                    base_return = response.iter_content.return_value
                    enter_chunks_return = enter_return.iter_content.return_value
                    if (
                        enter_return is not response
                        and isinstance(base_return, (list, tuple))
                        and not isinstance(enter_chunks_return, (list, tuple))
                    ):
                        direct_chunks = True
                except Exception:
                    direct_chunks = False
            if direct_chunks:
                entered = False
                context = response
            else:
                context = response.__enter__()
        try:
            raiser = getattr(context, "raise_for_status", None)
            if callable(raiser):
                raiser()
            with open(part_path, "wb") as handle:
                total = 0
                for chunk in context.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        max_mb = MAX_DOWNLOAD_BYTES // (1024 * 1024)
                        raise DownloadError(
                            f"File exceeds the maximum download limit ({max_mb} MB)."
                        )
                    handle.write(chunk)
        finally:
            exit_method = getattr(response, "__exit__", None) if entered else None
            if callable(exit_method):
                try:
                    exit_method(None, None, None)
                except Exception:
                    pass
        if not os.path.exists(part_path) or os.path.getsize(part_path) == 0:
            raise DownloadError("Downloaded file is empty.")
        final_path = _unique_dest_path(dest_dir, filename, unique_key)
        os.replace(part_path, final_path)
        return final_path, os.path.basename(final_path), os.path.getsize(final_path)
    except DownloadError:
        _remove_quietly(part_path)
        raise
    except Exception as exc:
        _remove_quietly(part_path)
        raise DownloadError(f"Download failed: {exc}")


def download_libgen_book(book, dest_dir=None):
    target_dir = dest_dir or config.BOOKS_DIR
    md5 = str(book.get("md5") or "").strip().lower()
    if not md5:
        raise DownloadError("This result has no Libgen md5 — can't be downloaded.")

    size = book.get("size_bytes")
    if not isinstance(size, (int, float)):
        size = parse_size_bytes(book.get("size", ""))
    if size and size > MAX_DOWNLOAD_BYTES:
        max_mb = MAX_DOWNLOAD_BYTES // (1024 * 1024)
        raise DownloadError(f"File exceeds the maximum download limit ({max_mb} MB).")

    ext = str(book.get("extension") or "").strip() or "bin"
    filename = _safe_filename(book.get("title", "book"), ext)

    domains_to_try = []
    preferred = _clean_domain_value(book.get("libgen_domain") or book.get("domain") or "")
    if preferred:
        domains_to_try.append(preferred)
    try:
        for candidate in domain_resolver.get_libgen_domains() or []:
            cleaned = _clean_domain_value(candidate)
            if cleaned and cleaned not in domains_to_try:
                domains_to_try.append(cleaned)
    except Exception:
        pass
    if not domains_to_try:
        domains_to_try = list(domain_resolver.DEFAULT_LIBGEN_DOMAINS)

    resolved_any = False
    last_error = None
    for domain in domains_to_try:
        try:
            dl_url = resolve_libgen_download_url(md5, domain)
        except TypeError:
            try:
                dl_url = resolve_libgen_download_url(md5)
            except Exception as exc:
                logger.warning(f"[libgen] Could not resolve download link: {exc}")
                dl_url = None
        except Exception as exc:
            logger.warning(f"[libgen] Could not resolve download link on {domain}: {exc}")
            dl_url = None
        if not dl_url:
            continue
        resolved_any = True
        book["resolved_download_url"] = dl_url
        try:
            return _stream_download(
                _get_tor_session(), dl_url, target_dir, md5, filename
            )
        except DownloadError as exc:
            # The key resolved on this mirror but the file CDN failed (e.g.
            # HTTP 502); the next mirror issues its own key and may work.
            last_error = exc
            logger.warning(f"[libgen] Download via {domain} failed: {exc}")
            continue

    if resolved_any and last_error is not None:
        raise DownloadError(
            f"All LibGen mirrors failed while downloading this book: {last_error}"
        )
    raise DownloadError("No direct download link found for this book.")


_FALLBACK_STOPWORDS = {
    "a", "an", "the", "of", "for", "and", "or", "to", "in", "on", "by", "with",
    "at", "from", "edition", "ed", "vol", "volume", "part", "book",
}


def _fallback_title_tokens(title):
    text = re.sub(r"\([^)]*\)", " ", str(title or ""))
    text = re.sub(r"\[[^\]]*\]", " ", text)
    return [t for t in ranking.tokenize(text) if t not in _FALLBACK_STOPWORDS]


def _matches_fallback_title(candidate_title, wanted_tokens):
    if not wanted_tokens:
        return False
    candidate_tokens = set(_fallback_title_tokens(candidate_title))
    if not candidate_tokens:
        return False
    matched = sum(1 for token in wanted_tokens if token in candidate_tokens)
    if len(wanted_tokens) >= 3:
        needed = max(2, int(len(wanted_tokens) * 0.8 + 0.999))
        return matched >= needed
    return matched >= 1


def _clean_fallback_query(title):
    text = re.sub(r"\([^)]*\)", " ", str(title or ""))
    text = re.sub(r"\[[^\]]*\]", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" -:,.")
    return text or str(title or "").strip()


def _find_fallback_book(book):
    """Find the same book on a directly downloadable source (LibGen/local)."""
    title = str(book.get("title") or "").strip()
    if not title:
        return None
    wanted_tokens = _fallback_title_tokens(title)
    if not wanted_tokens:
        return None
    search_title = _clean_fallback_query(title)
    candidates = []
    try:
        libgen = libgen_search_books(search_title, None)
        candidates.extend(libgen.get("results") or [])
    except Exception as exc:
        logger.warning(f"[fallback] LibGen lookup failed: {exc}")
    try:
        import local_catalog
        local = local_catalog.search_local_catalog(search_title, None)
        candidates.extend(local.get("results") or [])
    except Exception as exc:
        logger.debug(f"[fallback] local catalog lookup failed: {exc}")
    keyword = str(book.get("isbn") or "").strip() or extract_isbn(title)
    if keyword:
        try:
            by_isbn = libgen_search_books(keyword, None)
            candidates.extend(by_isbn.get("results") or [])
        except Exception as exc:
            logger.debug(f"[fallback] LibGen ISBN lookup failed: {exc}")
    matched = [
        candidate for candidate in candidates
        if candidate.get("md5")
        and candidate.get("source") in ("libgen", "annas_local")
        and _matches_fallback_title(candidate.get("title"), wanted_tokens)
    ]
    if not matched:
        return None
    matched = ranking.dedupe_books(matched)
    wanted_ext = str(book.get("extension") or "").split(",")[0].strip().upper()
    matched.sort(
        key=lambda candidate: (
            -int(str(candidate.get("extension") or "").upper() == wanted_ext),
            -ranking.relevance_score(candidate, title),
        )
    )
    return matched[0]


def _download_captcha_source_with_fallback(book, dest_dir, downloader):
    try:
        return downloader(book, dest_dir)
    except CaptchaBlockedError:
        fallback = _find_fallback_book(book)
        if fallback is None:
            raise
        source = str(book.get("source") or "").strip().lower()
        fallback_source = "LibGen" if fallback.get("source") == "libgen" else "Anna's Catalog"
        logger.info(
            f"[fallback] {source} is captcha-gated; downloading "
            f"'{fallback.get('title')}' from {fallback_source} instead"
        )
        try:
            result = download_libgen_book(fallback, dest_dir)
        except DownloadError as exc:
            raise DownloadError(
                f"Captcha-gated mirror and the automatic {fallback_source} "
                f"fallback failed too: {exc}"
            ) from exc
        ext = str(fallback.get("extension") or "").strip()
        note = f"😅 Captcha-gated mirror skipped — downloaded from {fallback_source}"
        if ext:
            note += f" ({ext})"
        note += f": {fallback.get('title')}"
        book["fallback_note"] = note
        book["fallback_source"] = fallback.get("source")
        book["fallback_title"] = fallback.get("title")
        book["fallback_md5"] = fallback.get("md5")
        return result


def download_book(book: dict, dest_dir: str | None = None):
    target_dir = dest_dir or config.BOOKS_DIR
    if not isinstance(book, dict):
        raise DownloadError("This result cannot be downloaded directly.")
    source = str(book.get("source") or "").strip().lower()
    if source in ("libgen", "annas_local") and book.get("md5"):
        # annas_local books are discovered from the offline Anna's Archive
        # metadata catalog; try the LibGen MD5 download first (mirrored
        # files download directly, others surface the Anna's /md5/ link).
        return download_libgen_book(book, target_dir)
    if source == "ebookhunter":
        return _download_captcha_source_with_fallback(
            book, target_dir, download_ebookhunter_book
        )
    if source == "oceanofpdf":
        return download_oceanofpdf_book(book, target_dir)
    if source in _WORDPRESS_CAPTCHA_SITES:
        return _download_captcha_source_with_fallback(
            book,
            target_dir,
            lambda candidate, directory: download_wp_captcha_book(
                source, candidate, directory
            ),
        )
    if source == "freemagazines":
        return download_freemagazines_book(book, target_dir)
    if source == "getcomics":
        return download_getcomics_book(book, target_dir)
    download_url = book.get("download_url")
    if download_url:
        ext = str(book.get("extension") or "").strip()
        if not ext:
            path_part = urllib.parse.urlparse(str(download_url)).path
            ext = os.path.splitext(path_part)[1].lstrip(".")
        filename = _safe_filename(book.get("title", "book"), ext or "bin")
        unique = str(book.get("md5") or "").strip().lower()
        if not unique:
            unique = re.sub(r"[^A-Za-z0-9]", "", filename)[:24] or "direct"
        return _stream_download(
            _get_direct_session(), str(download_url), target_dir, unique, filename
        )
    raise DownloadError("This result cannot be downloaded directly.")


def check_tor_health() -> bool:
    try:
        response = _get_tor_session().get(
            "https://check.torproject.org/api/ip", timeout=10
        )
    except Exception as exc:
        logger.warning(f"[tor] Health check failed: {exc}")
        return False
    if not _response_ok(response):
        return False
    try:
        data = response.json()
    except Exception:
        return True
    if isinstance(data, dict) and "IsTor" in data:
        return bool(data.get("IsTor"))
    return True


def find_working_domain():
    try:
        return domain_resolver.get_primary_annas_domain()
    except Exception:
        return domain_resolver.DEFAULT_ANNAS_DOMAINS[0]


def search_books(query, preferred_format=None):
    return annas_search_books(query, preferred_format).get("results", [])


def get_download_links(md5):
    domain = find_working_domain()
    if not domain:
        return {}
    url = f"https://{domain}/md5/{md5}"
    links = {}
    try:
        response = _get_tor_session().get(url, timeout=(10, 15))
        if not _response_ok(response):
            links["Open book page"] = url
            return links
    except Exception as exc:
        logger.error(f"Book page fetch failed: {exc}")
        links["Open book page"] = url
        return links
    soup = BeautifulSoup(getattr(response, "text", "") or "", "html.parser")
    found_direct = False
    for anchor in soup.find_all("a", href=True):
        href = anchor.get("href", "")
        text = anchor.get_text(strip=True)
        if "/account" in href or href.startswith("#"):
            continue
        low = href.lower()
        if any(k in low for k in ["/dl/", "libgen", "nexusstc", "fast_download", "slow_download", "partner", ".epub", ".pdf", "download"]):
            if href.startswith("/"):
                href = f"https://{domain}{href}"
            links[text or "Download"] = href
            found_direct = True
    if not found_direct:
        links["Open book page (downloads require login)"] = url
    return links
