import os

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

BOT_TOKEN = (os.getenv("BOT_TOKEN") or "").strip()
TOR_PROXY = (os.getenv("TOR_PROXY") or "socks5h://127.0.0.1:9050").strip()
ANNAS_DOMAINS_OVERRIDE = [
    d.strip() for d in (os.getenv("ANNAS_DOMAINS") or "").split(",") if d.strip()
]
LIBGEN_DOMAINS_OVERRIDE = [
    d.strip() for d in (os.getenv("LIBGEN_DOMAINS") or "").split(",") if d.strip()
]
DOMAIN_CACHE_TTL = int(os.getenv("DOMAIN_CACHE_TTL") or str(6 * 3600))
BOOKS_DIR = (os.getenv("BOOKS_DIR") or "/mnt/HDD_WD/Media/Books").strip()
CATALOG_DB = (os.getenv("CATALOG_DB") or "/mnt/HDD_WD/archivia/catalog.db").strip()
MAX_DOWNLOAD_BYTES = int(os.getenv("MAX_DOWNLOAD_BYTES") or str(2 * 1024 * 1024 * 1024))
FORCODER_BASE_URL = (os.getenv("FORCODER_BASE_URL") or "https://forcoder.net").strip().rstrip("/")
SCANLIBS_BASE_URL = (os.getenv("SCANLIBS_BASE_URL") or "https://scanlibs.com").strip().rstrip("/")
CODERPROG_BASE_URL = (os.getenv("CODERPROG_BASE_URL") or "https://coderprog.com").strip().rstrip("/")
EBOOKHUNTER_BASE_URL = (os.getenv("EBOOKHUNTER_BASE_URL") or "https://ebook-hunter.org").strip().rstrip("/")
GETCOMICS_BASE_URL = (os.getenv("GETCOMICS_BASE_URL") or "https://getcomics.org").strip().rstrip("/")
FREEMAGAZINES_BASE_URL = (os.getenv("FREEMAGAZINES_BASE_URL") or "https://freemagazines.top").strip().rstrip("/")
OCEANOFPDF_BASE_URL = (os.getenv("OCEANOFPDF_BASE_URL") or "https://oceanofpdf.com").strip().rstrip("/")
FLARE_SOLVERR_URL = (
    os.getenv("FLARE_SOLVERR_URL") or "http://127.0.0.1:8191/v1"
).strip()
FLARE_SOLVERR_TIMEOUT_MS = int(os.getenv("FLARE_SOLVERR_TIMEOUT_MS") or "45000")
DOH_ENABLED = (os.getenv("DOH_ENABLED") or "1").strip().lower() not in ("0", "false", "no")
DOH_RESOLVER_URL = (
    os.getenv("DOH_RESOLVER_URL") or "https://dns.google/resolve"
).strip()
CAPTCHA_SOLVER_API_KEY = (os.getenv("CAPTCHA_SOLVER_API_KEY") or "").strip()
CAPTCHA_SOLVER_URL = (
    os.getenv("CAPTCHA_SOLVER_URL") or "https://2captcha.com"
).strip().rstrip("/")
CAPTCHA_SOLVER_TIMEOUT = int(os.getenv("CAPTCHA_SOLVER_TIMEOUT") or "180")
TELEGRAM_API_BASE_URL = (os.getenv("TELEGRAM_API_BASE_URL") or "").strip()
TELEGRAM_LOCAL_MODE = (os.getenv("TELEGRAM_LOCAL_MODE") or "").strip().lower() in (
    "1",
    "true",
    "yes",
)
MAX_TELEGRAM_BYTES = int(
    os.getenv("MAX_TELEGRAM_BYTES")
    or str(2 * 1024 * 1024 * 1024 if TELEGRAM_API_BASE_URL else 50 * 1024 * 1024)
)
USER_AGENT = "ArchiviaBot/2.0 (+https://github.com/ivanmorenosanz/archivia)"
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
