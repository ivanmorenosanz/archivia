import os
import time
import requests
from bs4 import BeautifulSoup
import logging
import re

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Current live mirror reachable via Tor (no JS challenge). Verified 2026-08-31.
# The old .li/.se/.pm/.org domains are dead or blocked.
DOMAINS = ["annas-archive.is"]
CURRENT_DOMAIN = None

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
}

# Tor SOCKS5 proxy (127.0.0.1:9050). Anna's Archive and Libgen traffic is
# routable this way because the sites are DNS/network-blocked for this host
# from our ISP.
TOR_PROXY = "socks5h://127.0.0.1:9050"
TOR_PROXIES = {"http": TOR_PROXY, "https": TOR_PROXY}

# Libgen mirror reachable via Tor (no JS challenge). Verified 2026-09-01.
LIBGEN_DOMAIN = "libgen.li"

# Telegram Bot API cannot send documents larger than 50 MB; stay safely under.
MAX_DOWNLOAD_BYTES = 48 * 1024 * 1024

class DownloadError(Exception):
    pass

_session = None

def _get_session():
    global _session
    if _session is None:
        _session = requests.Session()
        _session.proxies.update(TOR_PROXIES)
        _session.headers.update(HEADERS)
    return _session

def _fix_mojibake(text):
    """Repair UTF-8 text that was mis-decoded as Latin-1 in the source HTML.
    Best-effort: only rewrites when the whole string unwraps cleanly."""
    if not text:
        return text
    try:
        return text.encode('latin-1').decode('utf-8')
    except Exception:
        return text

def find_working_domain():
    global CURRENT_DOMAIN
    if CURRENT_DOMAIN:
        return CURRENT_DOMAIN

    session = _get_session()
    for domain in DOMAINS:
        try:
            url = f"https://{domain}/search?q=test"
            logger.info(f"Testing {domain}...")
            response = session.get(url, timeout=15)
            if response.status_code == 200:
                CURRENT_DOMAIN = domain
                logger.info(f"Found working domain: {CURRENT_DOMAIN}")
                return CURRENT_DOMAIN
        except Exception as e:
            logger.warning(f"Failed to connect to {domain}: {e}")
            continue

    return None

def _abs_url(domain, href):
    if not href:
        return None
    if href.startswith('http'):
        return href
    return f"https://{domain}/{href.lstrip('/')}"


def _parse_libgen_rows(soup, domain, seen):
    """Parse Libgen.li result rows into result dicts (deduped against seen)."""
    results = []
    for tr in soup.find_all('tr'):
        try:
            if not any('file.php' in (a.get('href') or '')
                       for a in tr.find_all('a', href=True)):
                continue

            tds = tr.find_all('td')
            if len(tds) < 9:
                continue

            title_a = tds[0].find('a', href=True)
            page_url = None
            if title_a:
                href = title_a.get('href', '')
                title = _fix_mojibake(title_a.get_text(strip=True))
                page_url = href
            else:
                title = _fix_mojibake(tds[0].get_text(' ', strip=True))

            if not title or title in seen:
                continue
            seen.add(title)

            author = _fix_mojibake(tds[1].get_text(' ', strip=True)) if len(tds) > 1 else "Unknown Author"
            year = tds[3].get_text(' ', strip=True) if len(tds) > 3 else ""
            size = tds[6].get_text(' ', strip=True) if len(tds) > 6 else ""
            extension = tds[7].get_text(' ', strip=True) if len(tds) > 7 else ""

            md5 = ""
            for a in tr.find_all('a', href=True):
                m = re.search(r'ads\.php\?md5=([0-9a-fA-F]{32})', a.get('href', ''))
                if m:
                    md5 = m.group(1)
                    break

            results.append({
                'title': title,
                'author': author,
                'year': year,
                'extension': extension,
                'size': size,
                'md5': md5,
                'url': _abs_url(domain, page_url),
                'source': 'libgen',
            })
        except Exception as e:
            logger.warning(f"[libgen] Error parsing row: {e}")
            continue
    return results


def libgen_search_books(query, preferred_format=None):
    """Search Libgen.li book catalogs through Tor. Tries the Libgen (non-fiction
    'l') catalog first, then Fiction ('f') if empty. Returns results shaped like
    search_books(): title, author, year, extension, size, url (edition page),
    plus md5 and source."""
    domain = LIBGEN_DOMAIN
    session = _get_session()
    seen = set()

    # Non-fiction books first (most relevant for a book bot), Fiction as fallback
    for topic in ('l', 'f'):
        params = {
            'req': query,
            'columns[]': 't,a',   # CRITICAL: joined comma form. Separate
            'objects[]': 'f',     # columns[] params break title search on
            'topics[]': topic,    # libgen.li (returns 0 for known books).
            'res': '25',
        }
        try:
            url = f"https://{domain}/index.php"
            logger.info(f"[libgen] Searching '{query}' topic={topic} on {domain}")
            response = session.get(url, params=params, timeout=45)
            response.raise_for_status()
        except Exception as e:
            logger.error(f"[libgen] Search request failed (topic={topic}): {e}")
            continue

        soup = BeautifulSoup(response.text, 'html.parser')
        results = _parse_libgen_rows(soup, domain, seen)
        if results:
            if preferred_format:
                fmt = preferred_format.upper()
                results = [r for r in results if (r['extension'] or '').upper() == fmt]
            return results

    return []


def search_books(query, preferred_format=None):
    domain = find_working_domain()
    if not domain:
        logger.error("No working domain found.")
        return []

    url = f"https://{domain}/search"
    params = {'q': query}
    session = _get_session()

    try:
        response = session.get(url, params=params)
        response.raise_for_status()
    except Exception as e:
        logger.error(f"Search request failed: {e}")
        return []

    soup = BeautifulSoup(response.text, 'html.parser')
    results = []
    seen = set()

    # Current .is result card structure (verified 2026-08-31):
    # <div class="flex gap-[18px] items-start">            (the outer card)
    #   <a href="https://<domain>/books/ID-slug" class="custom-a shrink-0">...</a>  (cover)
    #   <div class="min-w-0 flex-1 pt-[2px]">
    #     <h3 class="font-bold text-lg leading-tight">
    #       <a href=".../books/ID-slug">Title</a>
    #     </h3>
    #     <div class="text-sm text-[#666] mt-1"> Author · year · FORMAT · size · source </div>
    #   </div>
    # </div>
    for card in soup.select('div.flex.items-start'):
        try:
            title_a = card.select_one('h3.font-bold a[href*="/books/"]')
            if not title_a:
                continue
            book_url = _abs_url(domain, title_a['href'])
            book_id = book_url.rstrip('/').split('/')[-1]
            if book_id in seen:
                continue

            title = _fix_mojibake(title_a.get_text(strip=True))
            if not title:
                continue

            # Metadata line: "Author · year · FORMAT · size · source"
            meta_div = card.select_one('div.min-w-0 div.text-sm')
            meta_text = meta_div.get_text(' ', strip=True) if meta_div else ""

            author = "Unknown Author"
            year = ""
            extension = ""
            size = ""
            if meta_text:
                parts = [p.strip() for p in meta_text.split('·') if p.strip()]
                if parts:
                    # First token is author(s); skip known "source" tail
                    author = _fix_mojibake(parts[0])
                    # Remaining tokens: find year (4-digit), format, size
                    for p in parts[1:]:
                        p_upper = p.upper()
                        if p.isdigit() and len(p) == 4 and 1900 <= int(p) <= 2099:
                            year = p
                        elif any(ext in p_upper for ext in ['PDF', 'EPUB', 'MOBI', 'CBZ', 'AZW', 'DJVU']):
                            extension = p
                        elif any(u in p_upper for u in ['MB', 'KB', 'GB']):
                            size = p
                    # If first part is not a name but format-ish, adjust
                    if author.isdigit() or '(' in author:
                        author = "Unknown Author"

            seen.add(book_id)
            results.append({
                'title': title,
                'author': author,
                'year': year,
                'extension': extension,
                'size': size,
                'md5': book_id,          # kept for callback compatibility
                'url': book_url,
            })

            if len(results) >= 20:
                break
        except Exception as e:
            logger.warning(f"Error parsing card: {e}")
            continue

    if preferred_format:
        fmt = preferred_format.upper()
        results = [r for r in results
                   if r['extension'].upper() == fmt]

    return results

def get_download_links(md5):
    """Return the book's detail page URL. Anna's Archive now gates actual
    file downloads behind a login/membership, so we surface the canonical
    book page for the user to open in their own browser/account."""
    domain = find_working_domain()
    if not domain:
        return {}

    url = f"https://{domain}/books/{md5}"
    links = {}

    session = _get_session()
    try:
        response = session.get(url)
        response.raise_for_status()
    except Exception as e:
        logger.error(f"Book page fetch failed: {e}")
        links["Open book page"] = url
        return links

    soup = BeautifulSoup(response.text, 'html.parser')

    # Direct download links on this mirror require login, but keep any
    # real external mirror links if present (e.g. Libgen/file mirrors).
    found_direct = False
    for a in soup.find_all('a', href=True):
        href = a['href']
        text = a.get_text(strip=True)
        # Skip internal account/log-in and navigational links
        if '/account' in href or href.startswith('#'):
            continue
        low = href.lower()
        if any(k in low for k in ['/dl/', 'libgen', 'nexusstc', 'fast_download',
                                  'slow_download', 'partner', '.epub', '.pdf',
                                  'download']):
            if href.startswith('/'):
                href = f"https://{domain}{href}"
            links[text or "Download"] = href
            found_direct = True

    if not found_direct:
        links["Open book page (downloads require login)"] = url

    return links

def _safe_filename(title, ext):
    """Turn a book title + extension into a filesystem-safe filename."""
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', title or 'book')
    name = re.sub(r'\s+', ' ', name).strip(' .')[:80]
    if not name:
        name = 'book'
    return f"{name}.{ext.lower()}"

def _get_retry(url, params=None, timeout=60, attempts=3, **kw):
    """GET through Tor with retries. Raises DownloadError after exhausting them."""
    session = _get_session()
    last = None
    for i in range(attempts):
        try:
            response = session.get(url, params=params, timeout=timeout, **kw)
            response.raise_for_status()
            return response
        except Exception as e:
            last = e
            logger.warning(f"[libgen] attempt {i+1}/{attempts} failed ({url}): {e}")
            if i < attempts - 1:
                time.sleep(2 * (i + 1))
    raise DownloadError(f"Request failed after {attempts} attempts: {last}")

def parse_size_bytes(size_text):
    """Parse a Libgen size string ('3 MB', '1780 KB', '1 B') into bytes.
    Returns None when unknown/not parseable (e.g. the '1 B' placeholder)."""
    if not size_text:
        return None
    m = re.match(r'([\d.]+)\s*(B|KB|MB|GB|TB)', size_text.strip(), re.I)
    if not m:
        return None
    value = float(m.group(1))
    unit = m.group(2).upper()
    mult = {'B': 1, 'KB': 1024, 'MB': 1024 ** 2, 'GB': 1024 ** 3, 'TB': 1024 ** 4}[unit]
    return int(value * mult)

def resolve_libgen_download_url(md5):
    """Fetch a Libgen book's ads page and return its direct GET download URL
    (works without an account). Returns None if it can't be resolved."""
    domain = LIBGEN_DOMAIN
    try:
        response = _get_retry(f"https://{domain}/ads.php?md5={md5}", timeout=60, attempts=3)
    except DownloadError as e:
        logger.error(f"[libgen] ads page unavailable for {md5}: {e}")
        return None
    m = re.search(r'get\.php\?md5=' + re.escape(md5) + r'&key=[A-Za-z0-9+/=]+', response.text)
    if not m:
        logger.warning(f"[libgen] no GET download link found for {md5}")
        return None
    return f"https://{domain}/{m.group(0)}"

def download_libgen_book(book, dest_dir="/tmp"):
    """Download a Libgen book directly to a local file (streamed through Tor),
    honoring MAX_DOWNLOAD_BYTES. Returns (filepath, filename, size_bytes).
    Raises DownloadError on any failure (size too big, link dead, etc.)."""
    md5 = (book.get('md5') or '').strip().lower()
    if not md5:
        raise DownloadError("This result has no Libgen md5 — can't be downloaded.")

    size = parse_size_bytes(book.get('size', ''))
    if size and size > MAX_DOWNLOAD_BYTES:
        raise DownloadError("File is too large to send over Telegram (max 48 MB).")

    dl_url = resolve_libgen_download_url(md5)
    if not dl_url:
        raise DownloadError("No direct download link found for this book.")

    ext = (book.get('extension') or '').strip() or 'bin'
    filename = _safe_filename(book.get('title', 'book'), ext)
    part_path = os.path.join(dest_dir, f"archivia_{md5}.part")
    final_path = os.path.join(dest_dir, f"archivia_{md5}_{filename}")

    session = _get_session()
    try:
        with session.get(dl_url, timeout=(30, 300), stream=True) as response:
            response.raise_for_status()
            with open(part_path, 'wb') as fh:
                total = 0
                for chunk in response.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise DownloadError("File is too large to send over Telegram (max 48 MB).")
                    fh.write(chunk)
        if os.path.getsize(part_path) == 0:
            raise DownloadError("Downloaded file is empty.")
        os.replace(part_path, final_path)
        return final_path, filename, os.path.getsize(final_path)
    except DownloadError:
        _remove_quietly(part_path)
        raise
    except Exception as e:
        _remove_quietly(part_path)
        raise DownloadError(f"Download failed: {e}")

def _remove_quietly(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except Exception as e:
        logger.warning(f"Could not remove temp file {path}: {e}")

if __name__ == "__main__":
    print("Testing connection...")
    dom = find_working_domain()
    print(f"Domain: {dom}")
    if dom:
        print("Searching for 'Python'...")
        res = search_books("Python")
        for r in res:
            print(r)

        if res:
            print(f"Fetching links for {res[0]['md5']}...")
            print(get_download_links(res[0]['md5']))
