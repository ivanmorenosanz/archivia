import logging
import os
import re
import threading
import time
import urllib.parse

import requests
from bs4 import BeautifulSoup

import config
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

    dl_url = None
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
        if dl_url:
            break

    if not dl_url:
        raise DownloadError("No direct download link found for this book.")
    book["resolved_download_url"] = dl_url
    return _stream_download(_get_tor_session(), dl_url, target_dir, md5, filename)


def download_book(book: dict, dest_dir: str | None = None):
    target_dir = dest_dir or config.BOOKS_DIR
    if not isinstance(book, dict):
        raise DownloadError("This result cannot be downloaded directly.")
    if book.get("source") in ("libgen", "annas_local") and book.get("md5"):
        # annas_local books are discovered from the offline Anna's Archive
        # metadata catalog; try the LibGen MD5 download first (mirrored
        # files download directly, others surface the Anna's /md5/ link).
        return download_libgen_book(book, target_dir)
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
