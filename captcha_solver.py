"""Optional captcha solving through a 2Captcha-compatible API.

Sites like scanlibs.com / coderprog.com / ebook-hunter.net (tiny-files)
gate their download links behind hCaptcha (or reCAPTCHA). When
CAPTCHA_SOLVER_API_KEY is configured (2captcha.com, capmonster-compatible
2captcha endpoints, ...), the bot asks the service for a token and submits
it automatically, so downloads need no human intervention.

Without a key, `is_configured()` is False and callers fall back to surfacing
the book page link.
"""

import logging
import time

import requests

import config

logger = logging.getLogger(__name__)

_POLL_INTERVAL = 5
_INITIAL_WAIT = 5


def is_configured():
    return bool(str(getattr(config, "CAPTCHA_SOLVER_API_KEY", "") or "").strip())


def _api_base():
    return str(getattr(config, "CAPTCHA_SOLVER_URL", "") or "https://2captcha.com").rstrip("/")


def _api_key():
    return str(getattr(config, "CAPTCHA_SOLVER_API_KEY", "") or "").strip()


def _http_post(url, data, timeout):
    response = requests.post(url, data=data, timeout=timeout)
    return response.json()


def _http_get_json(url, params, timeout):
    response = requests.get(url, params=params, timeout=timeout)
    return response.json()


def _submit(payload, timeout=30):
    data = dict(payload)
    data["key"] = _api_key()
    data["json"] = "1"
    try:
        result = _http_post(f"{_api_base()}/in.php", data, timeout)
    except Exception as exc:
        logger.warning(f"[captcha] submit failed: {exc}")
        return None
    if not isinstance(result, dict):
        return None
    if int(result.get("status") or 0) != 1:
        logger.warning(f"[captcha] solver rejected task: {result.get('request')}")
        return None
    request_id = str(result.get("request") or "").strip()
    return request_id or None


def _poll(request_id, timeout=None):
    if not request_id:
        return None
    deadline = time.time() + float(timeout or getattr(config, "CAPTCHA_SOLVER_TIMEOUT", 180) or 180)
    if _INITIAL_WAIT:
        time.sleep(_INITIAL_WAIT)
    while True:
        try:
            result = _http_get_json(
                f"{_api_base()}/res.php",
                {"key": _api_key(), "action": "get", "id": request_id, "json": "1"},
                30,
            )
        except Exception as exc:
            logger.warning(f"[captcha] poll failed: {exc}")
            result = None
        if isinstance(result, dict):
            status = int(result.get("status") or 0)
            request = str(result.get("request") or "")
            if status == 1 and request:
                return request
            if status != 0 or "NOT_READY" not in request.upper():
                if request and "NOT_READY" not in request.upper():
                    logger.warning(f"[captcha] solver error: {request}")
                    return None
        if time.time() >= deadline:
            logger.warning("[captcha] solver timed out")
            return None
        time.sleep(_POLL_INTERVAL)


def _solve(method, payload, timeout=None):
    if not is_configured():
        return None
    data = {"method": method}
    data.update(payload)
    request_id = _submit(data)
    if not request_id:
        return None
    return _poll(request_id, timeout=timeout)


def solve_hcaptcha(sitekey, page_url, timeout=None):
    if not sitekey or not page_url:
        return None
    return _solve("hcaptcha", {"sitekey": sitekey, "pageurl": page_url}, timeout=timeout)


def solve_recaptcha_v2(sitekey, page_url, timeout=None, invisible=False):
    if not sitekey or not page_url:
        return None
    payload = {"sitekey": sitekey, "pageurl": page_url}
    if invisible:
        payload["invisible"] = "1"
    return _solve("userrecaptcha", payload, timeout=timeout)


def solve_turnstile(sitekey, page_url, timeout=None):
    if not sitekey or not page_url:
        return None
    return _solve("turnstile", {"sitekey": sitekey, "pageurl": page_url}, timeout=timeout)


def describe_status():
    if is_configured():
        return "configured"
    return "not configured (set CAPTCHA_SOLVER_API_KEY)"
