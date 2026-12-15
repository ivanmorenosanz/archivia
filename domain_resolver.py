"""Dynamic, thread-safe domain discovery for Archivia.

Anna's Archive and LibGen mirrors rotate frequently, so domains are
discovered from Wikipedia / open-slum.org, merged with environment
overrides and built-in defaults, ranked by reported status, and cached
for ``config.DOMAIN_CACHE_TTL`` seconds.

Known phishing clones of Anna's Archive are blocklisted and are never
returned, however they are sourced.
"""
import re
import threading
import time

import requests
from bs4 import BeautifulSoup

import config

PHISHING_BLOCKLIST = {"annas-archive.is", "annas-archive.cc", "annas-archive.su"}
DEFAULT_ANNAS_DOMAINS = ["annas-archive.pk", "annas-archive.gd", "annas-archive.gl"]
DEFAULT_LIBGEN_DOMAINS = ["libgen.li", "libgen.gl", "libgen.la", "libgen.bz", "libgen.vg"]

RANDOMBOOK_LIBGEN_DOMAINS = {"libgen.pw", "libgen.me", "libgen.xyz"}
_MAIN_LIBGEN_DOMAINS = set(DEFAULT_LIBGEN_DOMAINS)
_STATUS_PRIORITY = {"UP": 0, "DEGRADED": 1, "PROTECTED": 2, "UNKNOWN": 3, "DOWN": 4}
_KNOWN_STATUSES = ("PROTECTED", "DEGRADED", "DOWN", "UP", "UNKNOWN")

_lock = threading.Lock()
_cache_annas = list(DEFAULT_ANNAS_DOMAINS)
_cache_libgen = list(DEFAULT_LIBGEN_DOMAINS)
_annas_statuses = {}
_libgen_statuses = {}
_updated_at = 0.0
_sources = {"wikipedia": False, "openslum": False}
_failed_annas = set()
_failed_libgen = set()


def _clean_domain(raw) -> str:
    if raw is None:
        return ""
    domain = str(raw).strip().lower()
    domain = re.sub(r"^https?://", "", domain)
    domain = domain.split("/")[0].split("?")[0].split("#")[0].strip()
    domain = domain.rstrip(".")
    if domain.startswith("www.") and (
        domain[4:].startswith("annas-archive.") or domain[4:].startswith("libgen.")
    ):
        domain = domain[4:]
    return domain


def _is_software_annas(domain: str) -> bool:
    return domain.startswith("software.") and "annas-archive." in domain


def parse_wikipedia_annas_domains(wikitext: str) -> list:
    if not wikitext:
        return []
    results = []
    seen = set()
    # Capture the host inside {{URL|https://host/...}} templates.
    pattern = re.compile(r"\{\{\s*URL\s*\|\s*https://([^/\s}|]+)", re.IGNORECASE)
    for match in pattern.finditer(str(wikitext)):
        host = _clean_domain(match.group(1))
        if not host:
            continue
        idx = host.find("annas-archive.")
        if idx < 0:
            continue
        prefix = host[:idx]
        if "software" in prefix:
            continue
        domain = host[idx:]
        if domain in PHISHING_BLOCKLIST or domain in seen:
            continue
        if _is_software_annas(domain):
            continue
        seen.add(domain)
        results.append(domain)
    return results


def _extract_status_from_str(text: str) -> str:
    combined = (text or "").upper()
    if "PROTECTED" in combined:
        return "PROTECTED"
    if "DEGRADED" in combined:
        return "DEGRADED"
    if re.search(r"\bDOWN\b", combined) or re.search(r"\bOFFLINE\b", combined):
        return "DOWN"
    if "🔴" in combined or "❌" in combined:
        return "DOWN"
    if re.search(r"\bUP\b", combined) or re.search(r"\bONLINE\b", combined):
        return "UP"
    if any(word in combined for word in ("STATUS-UP", "STATUS_UP", "WORKING", "OPERATIONAL", "AVAILABLE")):
        return "UP"
    if re.search(r"(?<![A-Z0-9])OK(?![A-Z0-9])", combined):
        return "UP"
    if "🟡" in combined or "🟠" in combined:
        return "DEGRADED"
    if "🟢" in combined or "✅" in combined:
        return "UP"
    if "GREEN" in combined:
        return "UP"
    if "RED" in combined:
        return "DOWN"
    if "YELLOW" in combined or "ORANGE" in combined:
        return "DEGRADED"
    if re.search(r"\bUNKNOWN\b", combined):
        return "UNKNOWN"
    return "UNKNOWN"


def _extract_status(text: str, class_text: str = "") -> str:
    # Prefer visible status label text first so historical timeline dots
    # (e.g. open-slum's mini-timeline-inline spans) never override live status.
    from_text = _extract_status_from_str(text)
    if from_text != "UNKNOWN":
        return from_text
    return _extract_status_from_str(class_text)


_DOMAIN_RE = re.compile(r"\b([a-z0-9]+(?:[.-][a-z0-9]+)+)\b", re.IGNORECASE)


def parse_openslum_statuses(html_text: str):
    annas_statuses = {}
    libgen_statuses = {}
    if not html_text:
        return annas_statuses, libgen_statuses
    try:
        soup = BeautifulSoup(str(html_text), "html.parser")
    except Exception:
        return annas_statuses, libgen_statuses

    section = None  # "annas", "libgen", "random", or None
    elements = soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "li"])
    for element in elements:
        if element.name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            heading = element.get_text(" ", strip=True).lower()
            if "randombook" in heading or "random book" in heading:
                section = "random"
            elif "anna" in heading and "archive" in heading:
                section = "annas"
            elif "anna's archive" in heading or "annas" in heading:
                section = "annas"
            elif "library genesis" in heading or "libgen" in heading:
                section = "libgen"
            else:
                # A heading for some other resource resets the section
                # unless it still mentions a known service.
                if heading:
                    section = None
            continue

        # <li> item
        li_text = element.get_text(" ", strip=True)
        class_text = " ".join(element.get("class") or [])
        # Also look at descendant classes (status badges often carry them).
        for descendant in element.find_all(True):
            classes = descendant.get("class")
            if classes:
                class_text += " " + " ".join(classes)
        status = _extract_status(li_text, class_text)

        candidate_domains = []
        for anchor in element.find_all("a", href=True):
            href = anchor.get("href") or ""
            host_match = re.search(r"://([^/]+)", href)
            if host_match:
                candidate_domains.append(_clean_domain(host_match.group(1)))
        for match in _DOMAIN_RE.finditer(li_text):
            candidate_domains.append(_clean_domain(match.group(1)))

        for domain in candidate_domains:
            if not domain or "." not in domain:
                continue
            if domain in PHISHING_BLOCKLIST:
                continue
            if _is_software_annas(domain):
                continue
            if domain.startswith("software."):
                continue
            if domain.startswith("annas-archive."):
                if domain not in annas_statuses:
                    annas_statuses[domain] = status
            elif domain.startswith("libgen."):
                if domain in RANDOMBOOK_LIBGEN_DOMAINS:
                    continue
                if section == "random":
                    continue
                if domain in _MAIN_LIBGEN_DOMAINS or section == "libgen" or section is None:
                    if domain not in libgen_statuses:
                        libgen_statuses[domain] = status
                elif section == "libgen":
                    if domain not in libgen_statuses:
                        libgen_statuses[domain] = status
            elif section == "annas" and "annas-archive" in domain:
                if domain not in annas_statuses:
                    annas_statuses[domain] = status
            elif section == "libgen" and domain not in RANDOMBOOK_LIBGEN_DOMAINS:
                # Only accept libgen.* domains from the LibGen section
                # (handled above); unrelated domains are ignored.
                continue
    return annas_statuses, libgen_statuses


def fetch_wikipedia_annas_domains() -> list:
    url = (
        "https://en.wikipedia.org/w/api.php?action=query"
        "&titles=Anna%27s_Archive&prop=revisions&rvprop=content"
        "&rvsection=0&format=json"
    )
    try:
        response = requests.get(
            url, headers={"User-Agent": config.USER_AGENT}, timeout=10
        )
        status = getattr(response, "status_code", 200)
        if isinstance(status, int) and status != 200:
            return []
        data = response.json()
    except Exception:
        return []
    wikitext = ""
    try:
        pages = (data.get("query") or {}).get("pages") or {}
        for page in pages.values():
            revisions = page.get("revisions") or []
            if not revisions:
                continue
            revision = revisions[0]
            slots = revision.get("slots") or {}
            main = slots.get("main") or {}
            wikitext = main.get("content") or main.get("*") or ""
            if not wikitext:
                wikitext = revision.get("*") or revision.get("content") or ""
            if wikitext:
                break
    except Exception:
        return []
    return parse_wikipedia_annas_domains(wikitext)


def fetch_openslum_statuses():
    try:
        response = requests.get(
            "https://open-slum.org/",
            headers={"User-Agent": config.USER_AGENT},
            timeout=10,
        )
        status = getattr(response, "status_code", 200)
        if isinstance(status, int) and status != 200:
            return {}, {}
        return parse_openslum_statuses(response.text or "")
    except Exception:
        return {}, {}


def _rank_domains(candidates, statuses, failed):
    indexed = list(enumerate(candidates))

    def sort_key(item):
        order, domain = item
        status = (statuses or {}).get(domain, "UNKNOWN")
        priority = _STATUS_PRIORITY.get(status, 3)
        demoted = 1 if domain in failed else 0
        return (demoted, priority, order)

    indexed.sort(key=sort_key)
    return [domain for _, domain in indexed]


def _combine_candidates(*groups, kind):
    combined = []
    seen = set()
    for group in groups:
        for raw in group or []:
            domain = _clean_domain(raw)
            if not domain or domain in seen:
                continue
            if domain in PHISHING_BLOCKLIST:
                continue
            if kind == "annas" and _is_software_annas(domain):
                continue
            if kind == "annas" and domain.startswith("software."):
                continue
            if kind == "libgen" and domain in RANDOMBOOK_LIBGEN_DOMAINS:
                continue
            seen.add(domain)
            combined.append(domain)
    return combined


def _snapshot_locked():
    return {
        "annas": [(d, _annas_statuses.get(d, "UNKNOWN")) for d in _cache_annas],
        "libgen": [(d, _libgen_statuses.get(d, "UNKNOWN")) for d in _cache_libgen],
        "updated_at": float(_updated_at or 0.0),
        "sources": dict(_sources),
    }


def refresh_domains(force: bool = False) -> dict:
    global _cache_annas, _cache_libgen, _annas_statuses, _libgen_statuses
    global _updated_at, _sources
    raw_ttl = getattr(config, "DOMAIN_CACHE_TTL", 6 * 3600)
    ttl = int(raw_ttl) if raw_ttl is not None else 6 * 3600
    with _lock:
        now = time.time()
        if not force and _updated_at and (now - _updated_at) < ttl:
            return _snapshot_locked()

        try:
            wiki_domains = fetch_wikipedia_annas_domains() or []
        except Exception:
            wiki_domains = []
        try:
            annas_statuses, libgen_statuses = fetch_openslum_statuses() or ({}, {})
        except Exception:
            annas_statuses, libgen_statuses = {}, {}

        annas_statuses = {
            _clean_domain(k): str(v).upper()
            for k, v in (annas_statuses or {}).items()
            if _clean_domain(k) and _clean_domain(k) not in PHISHING_BLOCKLIST
            and not _is_software_annas(_clean_domain(k))
        }
        libgen_statuses = {
            _clean_domain(k): str(v).upper()
            for k, v in (libgen_statuses or {}).items()
            if _clean_domain(k) and _clean_domain(k) not in PHISHING_BLOCKLIST
            and _clean_domain(k) not in RANDOMBOOK_LIBGEN_DOMAINS
        }

        annas_candidates = _combine_candidates(
            list(getattr(config, "ANNAS_DOMAINS_OVERRIDE", []) or []),
            wiki_domains,
            list(annas_statuses.keys()),
            list(DEFAULT_ANNAS_DOMAINS),
            kind="annas",
        )
        libgen_candidates = _combine_candidates(
            list(getattr(config, "LIBGEN_DOMAINS_OVERRIDE", []) or []),
            list(libgen_statuses.keys()),
            list(DEFAULT_LIBGEN_DOMAINS),
            kind="libgen",
        )

        _cache_annas = _rank_domains(annas_candidates, annas_statuses, set(_failed_annas))
        _cache_libgen = _rank_domains(libgen_candidates, libgen_statuses, set(_failed_libgen))
        _annas_statuses = annas_statuses
        _libgen_statuses = libgen_statuses
        _sources = {
            "wikipedia": bool(wiki_domains),
            "openslum": bool(annas_statuses or libgen_statuses),
        }
        _updated_at = now
        # Failures applied to this refresh are consumed; the ranked order
        # persists for the new cache window until the next refresh.
        _failed_annas.clear()
        _failed_libgen.clear()
        return _snapshot_locked()


def get_annas_domains(force_refresh: bool = False) -> list:
    if force_refresh:
        refresh_domains(force=True)
    else:
        # refresh_domains itself decides whether the cache is stale.
        refresh_domains(force=False)
    with _lock:
        return list(_cache_annas)


def get_primary_annas_domain(force_refresh: bool = False) -> str:
    domains = get_annas_domains(force_refresh=force_refresh)
    if domains:
        return domains[0]
    return DEFAULT_ANNAS_DOMAINS[0]


def get_libgen_domains(force_refresh: bool = False) -> list:
    if force_refresh:
        refresh_domains(force=True)
    else:
        refresh_domains(force=False)
    with _lock:
        return list(_cache_libgen)


def mark_domain_failed(kind: str, domain: str) -> None:
    global _cache_annas, _cache_libgen
    cleaned = _clean_domain(domain)
    if not cleaned:
        return
    with _lock:
        if kind == "annas":
            _failed_annas.add(cleaned)
            _cache_annas = _rank_domains(_cache_annas, _annas_statuses, set(_failed_annas))
        elif kind == "libgen":
            _failed_libgen.add(cleaned)
            _cache_libgen = _rank_domains(_cache_libgen, _libgen_statuses, set(_failed_libgen))
        else:
            return


def get_status_snapshot(force_refresh: bool = False) -> dict:
    snapshot = refresh_domains(force=bool(force_refresh))
    # refresh_domains returns the snapshot shape; strip the extra list
    # keys here so callers get exactly the documented keys.
    return {
        "annas": list(snapshot.get("annas", [])),
        "libgen": list(snapshot.get("libgen", [])),
        "updated_at": float(snapshot.get("updated_at", 0.0)),
        "sources": dict(snapshot.get("sources", {})),
    }


def _reset_cache() -> None:
    global _cache_annas, _cache_libgen, _annas_statuses, _libgen_statuses
    global _updated_at, _sources
    with _lock:
        _cache_annas = list(DEFAULT_ANNAS_DOMAINS)
        _cache_libgen = list(DEFAULT_LIBGEN_DOMAINS)
        _annas_statuses = {}
        _libgen_statuses = {}
        _updated_at = 0.0
        _sources = {"wikipedia": False, "openslum": False}
        _failed_annas.clear()
        _failed_libgen.clear()
