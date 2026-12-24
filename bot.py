import asyncio
from datetime import datetime, timezone
import html
import logging
import re
import secrets
import urllib.parse
from collections import OrderedDict

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import captcha_solver
import config
import data_fetcher
import domain_resolver
import local_catalog
import profile_store
import ranking

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

PAGE_SIZE = 5
BOT_TOKEN = config.BOT_TOKEN


def _esc(text) -> str:
    return html.escape(str(text if text is not None else ""), quote=False)


def _esc_url(url) -> str:
    return html.escape(str(url or ""), quote=True)


def _user_id(update) -> int:
    if getattr(update, "effective_user", None):
        return update.effective_user.id
    if getattr(update, "effective_chat", None):
        return update.effective_chat.id
    raise ValueError("No user/chat id")


def _get_user_profile(user_id):
    profile = None
    fmt = None
    sort_by = "relevance"
    try:
        profile = profile_store.get_profile(user_id)
    except Exception:
        profile = None
    if isinstance(profile, dict):
        fmt = profile.get("format")
        sort_by = profile.get("sort_by") or "relevance"
    if fmt is None:
        try:
            fmt = profile_store.get_format(user_id)
        except Exception:
            fmt = None
    if profile is None:
        try:
            sort_by = profile_store.get_sort(user_id)
        except Exception:
            sort_by = "relevance"
    if sort_by not in profile_store.VALID_SORTS:
        sort_by = "relevance"
    return fmt, sort_by


def _format_keyboard(current_format=None, current_sort="relevance"):
    labels = {
        "ALL": "📚 ALL",
        "PDF+EPUB": "📑 PDF+EPUB",
        "PDF": "📄 PDF",
        "EPUB": "📖 EPUB",
        "MOBI": "📱 MOBI",
    }
    current = str(current_format or "").upper()

    def make_fmt_btn(fmt):
        label = labels.get(fmt, fmt)
        if fmt == current:
            label = f"✅ {label}"
        return InlineKeyboardButton(label, callback_data=f"fmt:{fmt}")

    format_row_1 = [make_fmt_btn(f) for f in ("ALL", "PDF+EPUB") if f in profile_store.VALID_FORMATS]
    format_row_2 = [make_fmt_btn(f) for f in ("PDF", "EPUB", "MOBI") if f in profile_store.VALID_FORMATS]
    sort = str(current_sort or "relevance").lower()
    relevance_label = "🎯 Relevance"
    newest_label = "📅 Newest"
    if sort == "relevance":
        relevance_label = f"✅ {relevance_label}"
    else:
        newest_label = f"✅ {newest_label}"
    sort_row = [
        InlineKeyboardButton(relevance_label, callback_data="srt:relevance"),
        InlineKeyboardButton(newest_label, callback_data="srt:newest"),
    ]
    reset_row = [InlineKeyboardButton("🔄 Reset defaults", callback_data="reset:defaults")]
    return [format_row_1, format_row_2, sort_row, reset_row]


def _profile_text(fmt, sort_by="relevance"):
    sort_value = str(sort_by or "relevance").lower()
    if fmt:
        return (
            f"🎯 Your preferred format is <b>{_esc(fmt)}</b>.\n"
            f"Sort order: <b>{_esc(sort_value)}</b>.\n\n"
            "Search results will be filtered to the chosen format "
            "(use ALL to see every format)."
        )
    return (
        "🎯 You have <b>no preferred format</b> set yet "
        "(defaults: <b>ALL</b>, <b>relevance</b>).\n\n"
        "Use the buttons below to choose a format and sort order."
    )


def _truncate(value, limit):
    text = str(value or "")
    if limit is None or len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[:limit - 1].rstrip() + "…"


def _format_size(book) -> str:
    size = str(book.get("size") or "").strip()
    if size:
        return size
    size_bytes = book.get("size_bytes")
    if isinstance(size_bytes, (int, float)) and size_bytes:
        value = float(size_bytes)
        if value >= 1024 * 1024:
            return f"{value / (1024 * 1024):.1f} MB"
        if value >= 1024:
            return f"{value / 1024:.1f} KB"
        return f"{int(value)} B"
    return ""


_SOURCE_LABELS = {
    "libgen": "📚 LibGen",
    "annas": "🌐 Anna's Archive",
    "annas_local": "🗂 Anna's Catalog",
    "forcoder": "💻 forcoder.net",
    "ebookhunter": "📗 ebook-hunter",
    "oceanofpdf": "🌊 OceanofPDF",
    "scanlibs": "📘 scanlibs.com",
    "coderprog": "📘 coderprog.com",
    "freemagazines": "📰 Free Magazines",
    "getcomics": "🦸 GetComics",
    "gutendex": "📖 Gutenberg",
    "openlibrary": "🏛 Open Library (catalog)",
}

_EXTRA_SOURCE_LABELS = {
    "ebookhunter": "ebook-hunter",
    "oceanofpdf": "OceanofPDF",
    "scanlibs": "scanlibs.com",
    "coderprog": "coderprog.com",
    "freemagazines": "Free Magazines",
    "getcomics": "GetComics",
}


def _source_label(book) -> str:
    source = str(book.get("source") or "").strip().lower()
    if source in _SOURCE_LABELS:
        return _SOURCE_LABELS[source]
    if source:
        return source
    return ""


def _book_url(book) -> str:
    return str(book.get("url") or book.get("download_url") or "").strip()


def _state_list(state, aliases):
    for key in aliases:
        value = state.get(key)
        if isinstance(value, list):
            return value, key
    return [], aliases[0]


def _state_display_list(state):
    results, results_key = _state_list(state, ("results", "books", "items", "primary_results", "primary"))
    catalog, catalog_key = _state_list(
        state,
        ("catalog_results", "catalog", "openlibrary_results", "open_library_results", "catalog_books"),
    )
    if results_key == "primary_results" or results_key == "primary":
        display = list(results)
        if catalog and len(display) < PAGE_SIZE:
            display = display + list(catalog)
        return display
    display = list(results)
    if catalog and len(display) < PAGE_SIZE:
        extras = []
        for item in catalog:
            if item in display:
                continue
            if any(item is existing for existing in display):
                continue
            extras.append(item)
        display = display + extras
    return display


def _state_sort_by(state) -> str:
    value = state.get("sort_by") or state.get("sort") or state.get("mode") or "relevance"
    value = str(value).lower()
    return value if value in ("relevance", "newest") else "relevance"


def _state_sid(state) -> str:
    sid = state.get("sid") or state.get("search_id") or state.get("id") or "unknown"
    return str(sid)


def _annas_url_and_domain(state):
    url = str(
        state.get("annas_search_url")
        or state.get("search_url")
        or state.get("annas_url")
        or ""
    ).strip()
    domain = str(state.get("annas_domain") or state.get("domain") or "").strip()
    if not domain and url:
        try:
            domain = urllib.parse.urlparse(url).netloc
        except Exception:
            domain = ""
    return url, domain


def _forcoder_search_url(state) -> str:
    url = str(state.get("forcoder_search_url") or "").strip()
    if url:
        return url
    query = str(state.get("query") or state.get("q") or "").strip()
    if not query:
        return ""
    try:
        return data_fetcher.build_forcoder_search_url(query)
    except Exception:
        return ""


def _state_note(state, display) -> str:
    explicit = state.get("note") or state.get("status_note") or state.get("footer_note") or ""
    if explicit:
        return str(explicit)
    if display:
        return ""
    parts = []
    libgen_status = str(state.get("libgen_status") or "").lower()
    annas_status = str(state.get("annas_status") or "").lower()
    forcoder_status = str(state.get("forcoder_status") or "").lower()
    statuses = state.get("statuses")
    if isinstance(statuses, dict):
        libgen_status = libgen_status or str(statuses.get("libgen") or "").lower()
        annas_status = annas_status or str(statuses.get("annas") or "").lower()
        forcoder_status = forcoder_status or str(statuses.get("forcoder") or "").lower()
    if libgen_status and libgen_status != "ok":
        parts.append("LibGen mirrors unreachable")
    if annas_status == "protected":
        parts.append("Anna's Archive protected by DDoS-Guard")
    elif annas_status and annas_status != "ok":
        parts.append("Anna's Archive unreachable")
    if forcoder_status == "protected":
        parts.append("forcoder.net protected by Cloudflare")
    elif forcoder_status and forcoder_status != "ok":
        parts.append("forcoder.net unreachable")
    extra_statuses = state.get("extra_source_status")
    if isinstance(extra_statuses, dict):
        for key, label in _EXTRA_SOURCE_LABELS.items():
            status = str(extra_statuses.get(key) or "").lower()
            if status == "protected":
                parts.append(f"{label} protected by Cloudflare")
            elif status and status != "ok":
                parts.append(f"{label} unreachable")
    return " · ".join(parts)


def _build_page_text(state, page, title_limit, author_limit, url_limit, display, total_pages):
    query = str(state.get("query") or state.get("q") or "")
    query_display = _truncate(query, 150)
    header = f"<b>🔎 Results for <code>{_esc(query_display)}</code></b> (Page {page + 1}/{total_pages})"
    if query and len(query) > 150:
        header = f"<b>🔎 Results for <code>{_esc(query_display)}</code>…</b> (Page {page + 1}/{total_pages})"
    lines = [header]
    note = _truncate(_state_note(state, display), 250)
    if note:
        lines.append(f"<i>{_esc(note)}</i>")
    lines.append("")

    start = page * PAGE_SIZE
    page_items = display[start:start + PAGE_SIZE]
    if not page_items:
        lines.append(f"No results found for <code>{_esc(query_display)}</code>.")
    for offset, raw_book in enumerate(page_items):
        book = raw_book if isinstance(raw_book, dict) else {"title": str(raw_book)}
        global_idx = start + offset
        display_num = global_idx + 1
        title = _truncate(str(book.get("title") or "Unknown title"), title_limit)
        author = _truncate(str(book.get("author") or ""), author_limit)
        raw_url = _book_url(book)
        url = "" if (url_limit and len(raw_url) > url_limit) else raw_url
        if url:
            title_html = f'<a href="{_esc_url(url)}">{_esc(title)}</a>'
        else:
            title_html = f"<b>{_esc(title)}</b>"
        card_first = f"<b>{display_num}.</b> {title_html}"
        meta_parts = []
        if author:
            meta_parts.append(f"<i>{_esc(author)}</i>")
        year_text = _truncate(str(book.get("year") or "").strip(), 20)
        if year_text:
            meta_parts.append(_esc(year_text))
        extension = _truncate(str(book.get("extension") or "").strip().upper(), 20)
        if extension:
            meta_parts.append(f"<code>{_esc(extension)}</code>")
        size_text = _truncate(_format_size(book), 30)
        if size_text:
            meta_parts.append(_esc(size_text))
        source_label = _truncate(_source_label(book), 40)
        if source_label:
            meta_parts.append(_esc(source_label))
        if meta_parts:
            lines.append(card_first)
            lines.append("   " + " · ".join(meta_parts))
        else:
            lines.append(card_first)
    return "\n".join(lines)


def render_search_page(search_state: dict, page: int):
    state = search_state if isinstance(search_state, dict) else {}
    display = _state_display_list(state)
    try:
        page_num = int(page)
    except Exception:
        page_num = 0
    total_pages = max(1, (len(display) + PAGE_SIZE - 1) // PAGE_SIZE)
    if page_num < 0:
        page_num = 0
    if page_num > total_pages - 1:
        page_num = total_pages - 1

    attempts = [
        (None, None, None),
        (300, 100, 500),
        (180, 60, 300),
        (120, 40, 200),
        (80, 30, 120),
        (40, 15, 60),
    ]
    text = ""
    for title_limit, author_limit, url_limit in attempts:
        text = _build_page_text(
            state, page_num, title_limit, author_limit, url_limit, display, total_pages
        )
        if len(text) <= 3900:
            break
    if len(text) > 3900:
        # Final safety net: keep the header and as many whole cards as fit.
        clipped = text[:3900]
        cut = clipped.rfind("\n")
        text = clipped[:cut] if cut > 0 else clipped

    sid = _state_sid(state)
    sort_by = _state_sort_by(state)
    start = page_num * PAGE_SIZE
    page_items = display[start:start + PAGE_SIZE]
    keyboard_rows = []

    download_buttons = []
    for offset, book in enumerate(page_items):
        if isinstance(book, dict) and book.get("downloadable"):
            global_idx = start + offset
            size_bytes = book.get("size_bytes")
            icon = (
                "💾"
                if isinstance(size_bytes, (int, float)) and size_bytes > config.MAX_TELEGRAM_BYTES
                else "⬇️"
            )
            download_buttons.append(
                InlineKeyboardButton(f"{icon} {global_idx + 1}", callback_data=f"dl:{sid}:{global_idx}")
            )
    for i in range(0, len(download_buttons), 5):
        keyboard_rows.append(download_buttons[i:i + 5])

    nav_row = []
    if page_num > 0:
        nav_row.append(InlineKeyboardButton("◀️", callback_data=f"pg:{sid}:{page_num - 1}"))
    nav_row.append(InlineKeyboardButton(f"Page {page_num + 1}/{total_pages}", callback_data="noop"))
    if page_num < total_pages - 1:
        nav_row.append(InlineKeyboardButton("▶️", callback_data=f"pg:{sid}:{page_num + 1}"))
    if sort_by == "relevance":
        nav_row.append(InlineKeyboardButton("⇅ Newest", callback_data=f"so:{sid}:newest"))
    else:
        nav_row.append(InlineKeyboardButton("⇅ Relevance", callback_data=f"so:{sid}:relevance"))
    keyboard_rows.append(nav_row)

    annas_url, annas_domain = _annas_url_and_domain(state)
    if annas_url:
        domain_label = annas_domain or "Anna's Archive"
        keyboard_rows.append([
            InlineKeyboardButton(
                f"🌐 Search on Anna's Archive ({domain_label})", url=annas_url
            )
        ])

    forcoder_url = _forcoder_search_url(state)
    if forcoder_url:
        keyboard_rows.append([
            InlineKeyboardButton("💻 Search on forcoder.net", url=forcoder_url)
        ])

    return text, InlineKeyboardMarkup(keyboard_rows)


def _format_result(prefix, book, fmt=None):
    title = _truncate(str(book.get("title") or ""), 120)
    url = _book_url(book)
    if url:
        first = f'{_esc(prefix)}. <a href="{_esc_url(url)}">{_esc(title)}</a>'
    else:
        first = f"{_esc(prefix)}. <b>{_esc(title)}</b>"
    meta_parts = []
    author = str(book.get("author") or "")
    if author:
        meta_parts.append(_esc(author))
    year_text = str(book.get("year") or "")
    if year_text:
        meta_parts.append(_esc(year_text))
    extension = str(book.get("extension") or fmt or "").upper()
    if extension:
        meta_parts.append(f"<code>{_esc(extension)}</code>")
    size_text = _format_size(book)
    if size_text:
        meta_parts.append(_esc(size_text))
    if meta_parts:
        return first + "\n   " + " · ".join(meta_parts) + "\n"
    return first + "\n"


def _normalize_fetch_result(data):
    if data is None:
        return {"results": [], "status": "unavailable"}
    if isinstance(data, list):
        return {"results": data, "status": "ok"}
    if isinstance(data, dict):
        results = data.get("results")
        if not isinstance(results, list):
            results = []
        return data if isinstance(data.get("results"), list) else dict(data, results=results)
    return {"results": [], "status": "unavailable"}


def _searches_store(context):
    user_data = context.user_data if context is not None else None
    if user_data is None:
        return OrderedDict()
    searches = user_data.get("searches")
    if not isinstance(searches, OrderedDict):
        searches = OrderedDict(searches) if isinstance(searches, dict) else OrderedDict()
        user_data["searches"] = searches
    return searches


def _new_sid(searches) -> str:
    while True:
        sid = secrets.token_hex(3)
        if sid not in searches:
            return sid


async def _execute_search(update, context, query):
    uid = _user_id(update)
    fmt, sort_by = _get_user_profile(uid)
    preferred_format = fmt or "ALL"

    try:
        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")
    except Exception:
        pass

    searching_text = (
        f"🔎 Searching for <code>{_esc(_truncate(str(query), 150))}</code>…"
    )
    sent_message = None
    callback_obj = getattr(update, "callback_query", None)
    callback_data = getattr(callback_obj, "data", None) if callback_obj is not None else None
    is_callback = bool(
        callback_obj is not None
        and (isinstance(callback_data, (str, bytes)) and callback_data or getattr(update, "message", None) is None)
    )
    try:
        if is_callback:
            await update.callback_query.edit_message_text(
                searching_text, parse_mode="HTML", disable_web_page_preview=True
            )
        else:
            sent_message = await update.message.reply_text(
                searching_text, parse_mode="HTML", disable_web_page_preview=True
            )
    except Exception as exc:
        logger.warning(f"Could not show searching status: {exc}")
        sent_message = None

    call_specs = [
        ("libgen", data_fetcher.libgen_search_books),
        ("annas", data_fetcher.annas_search_books),
        ("gutendex", data_fetcher.gutendex_search_books),
        ("openlibrary", data_fetcher.openlibrary_search_books),
        ("local_catalog", local_catalog.search_local_catalog),
        ("forcoder", data_fetcher.forcoder_search_books),
        ("ebookhunter", data_fetcher.ebookhunter_search_books),
        ("oceanofpdf", data_fetcher.oceanofpdf_search_books),
        ("scanlibs", data_fetcher.scanlibs_search_books),
        ("coderprog", data_fetcher.coderprog_search_books),
        ("freemagazines", data_fetcher.freemagazines_search_books),
        ("getcomics", data_fetcher.getcomics_search_books),
    ]
    outcomes = await asyncio.gather(
        *(asyncio.to_thread(fn, query, preferred_format) for _key, fn in call_specs),
        return_exceptions=True,
    )

    def outcome_at(index):
        value = outcomes[index]
        if isinstance(value, Exception):
            logger.warning(f"Search source failed: {value}")
            return {"results": [], "status": "unavailable"}
        return _normalize_fetch_result(value)

    data_by_key = {
        key: outcome_at(index) for index, (key, _fn) in enumerate(call_specs)
    }
    libgen_data = data_by_key["libgen"]
    annas_data = data_by_key["annas"]
    gutendex_data = data_by_key["gutendex"]
    openlibrary_data = data_by_key["openlibrary"]
    local_data = data_by_key["local_catalog"]
    forcoder_data = data_by_key["forcoder"]

    rank_query = str(libgen_data.get("resolved_title") or query)
    primary_raw = []
    primary_raw.extend(libgen_data.get("results") or [])
    # Local catalog second so dedupe keeps the LibGen entry when the
    # same MD5 appears in both (first entry wins on a quality tie).
    primary_raw.extend(local_data.get("results") or [])
    primary_raw.extend(annas_data.get("results") or [])
    primary_raw.extend(forcoder_data.get("results") or [])
    for extra_key in _EXTRA_SOURCE_LABELS:
        primary_raw.extend(data_by_key[extra_key].get("results") or [])
    primary_raw.extend(gutendex_data.get("results") or [])
    primary = ranking.sort_results(ranking.dedupe_books(primary_raw), rank_query, sort_by)
    catalog = ranking.sort_results(list(openlibrary_data.get("results") or []), rank_query, sort_by)
    display = list(primary)
    if len(primary) < 5:
        display = display + list(catalog)

    searches = _searches_store(context)
    sid = _new_sid(searches)

    annas_search_url = str(annas_data.get("search_url") or "").strip()
    annas_domain = str(annas_data.get("domain") or "").strip()
    if not annas_search_url:
        domain_for_url = annas_domain
        if not domain_for_url:
            try:
                domain_for_url = domain_resolver.get_primary_annas_domain()
            except Exception:
                domain_for_url = domain_resolver.DEFAULT_ANNAS_DOMAINS[0]
        annas_domain = domain_for_url
        try:
            annas_search_url = data_fetcher.build_annas_search_url(
                domain_for_url, query, preferred_format
            )
        except Exception:
            annas_search_url = f"https://{domain_for_url}/search?q={urllib.parse.quote_plus(str(query))}"

    note_parts = []
    libgen_note = str(libgen_data.get("note") or "").strip()
    if libgen_note:
        note_parts.append(libgen_note)
    local_note = str(local_data.get("note") or "").strip()
    if local_note and local_note not in note_parts:
        note_parts.append(local_note)
    if not primary:
        if str(libgen_data.get("status") or "").lower() not in ("ok", ""):
            note_parts.append("LibGen mirrors unreachable")
        if str(annas_data.get("status") or "").lower() == "protected":
            note_parts.append("Anna's Archive protected by DDoS-Guard")
        elif str(annas_data.get("status") or "").lower() not in ("ok", ""):
            note_parts.append("Anna's Archive unreachable")
        if str(forcoder_data.get("status") or "").lower() == "protected":
            note_parts.append("forcoder.net protected by Cloudflare")
        elif str(forcoder_data.get("status") or "").lower() not in ("ok", ""):
            note_parts.append("forcoder.net unreachable")
        for extra_key, label in _EXTRA_SOURCE_LABELS.items():
            extra_status = str(
                data_by_key[extra_key].get("status") or ""
            ).lower()
            if extra_status == "protected":
                note_parts.append(f"{label} protected by Cloudflare")
            elif extra_status and extra_status != "ok":
                note_parts.append(f"{label} unreachable")
    note = " · ".join(note_parts)

    forcoder_search_url = str(forcoder_data.get("search_url") or "").strip()
    if not forcoder_search_url:
        try:
            forcoder_search_url = data_fetcher.build_forcoder_search_url(query)
        except Exception:
            forcoder_search_url = ""

    search_state = {
        "sid": sid,
        "query": query,
        "rank_query": rank_query,
        "results": display,
        "primary_results": primary,
        "catalog_results": catalog,
        "sort_by": sort_by,
        "format": preferred_format,
        "annas_search_url": annas_search_url,
        "annas_domain": annas_domain,
        "forcoder_search_url": forcoder_search_url,
        "libgen_status": libgen_data.get("status"),
        "annas_status": annas_data.get("status"),
        "forcoder_status": forcoder_data.get("status"),
        "gutendex_status": gutendex_data.get("status"),
        "openlibrary_status": openlibrary_data.get("status"),
        "annas_local_status": local_data.get("status"),
        "local_catalog_status": local_data.get("status"),
        "extra_source_status": {
            key: data_by_key[key].get("status") for key in _EXTRA_SOURCE_LABELS
        },
        "note": note,
    }
    searches[sid] = search_state
    while len(searches) > 10:
        searches.popitem(last=False)

    text, markup = render_search_page(search_state, 0)
    try:
        if is_callback:
            await update.callback_query.edit_message_text(
                text,
                parse_mode="HTML",
                reply_markup=markup,
                disable_web_page_preview=True,
            )
        elif sent_message is not None and hasattr(sent_message, "edit_text"):
            await sent_message.edit_text(
                text,
                parse_mode="HTML",
                reply_markup=markup,
                disable_web_page_preview=True,
            )
        else:
            await update.message.reply_text(
                text,
                parse_mode="HTML",
                reply_markup=markup,
                disable_web_page_preview=True,
            )
    except Exception as exc:
        logger.error(f"Could not deliver search results: {exc}", exc_info=True)
        try:
            fallback_text = (
                f"❌ Search failed for <code>{_esc(_truncate(str(query), 150))}</code>. "
                "Please try again."
            )
            if is_callback:
                await update.callback_query.edit_message_text(fallback_text, parse_mode="HTML")
            elif sent_message is not None and hasattr(sent_message, "edit_text"):
                await sent_message.edit_text(fallback_text, parse_mode="HTML")
            else:
                await update.message.reply_text(fallback_text, parse_mode="HTML")
        except Exception:
            pass
    return search_state


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = _user_id(update)
    fmt, sort_by = _get_user_profile(uid)
    fmt_text = fmt or "ALL (no preference set)"
    welcome = (
        "👋 Welcome to <b>Archivia</b>!\n\n"
        "I search books by title, author, or ISBN across LibGen, "
        "Anna's Archive, forcoder.net, ebook-hunter, OceanofPDF, scanlibs, "
        "coderprog, Free Magazines, GetComics, Project Gutenberg, and Open Library.\n\n"
        f"Your profile: format <b>{_esc(fmt_text)}</b>, sort <b>{_esc(sort_by)}</b>.\n\n"
        "Commands:\n"
        "• <code>/profile</code> — set format (ALL / PDF+EPUB / PDF / EPUB / MOBI) and sort order\n"
        "• <code>/status</code> — live domain and Tor status\n\n"
        "Send me a book title, author, or ISBN to get started."
    )
    await update.message.reply_text(welcome, parse_mode="HTML", disable_web_page_preview=True)


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await start(update, context)


async def profile_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = _user_id(update)
    fmt, sort_by = _get_user_profile(uid)
    text = _profile_text(fmt, sort_by) + "\n\nChoose a format and sort order:"
    markup = InlineKeyboardMarkup(_format_keyboard(fmt, sort_by))
    await update.message.reply_text(text, reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True)


def _build_status_text(snapshot, tor_ok, catalog_stats=None) -> str:
    if not isinstance(snapshot, dict):
        snapshot = {"annas": [], "libgen": [], "updated_at": 0.0, "sources": {}}
    if catalog_stats is None and isinstance(snapshot, dict):
        for key in ("catalog", "local_catalog", "catalog_stats", "local_catalog_stats"):
            if isinstance(snapshot.get(key), dict):
                catalog_stats = snapshot[key]
                break
    if catalog_stats is None:
        try:
            catalog_stats = local_catalog.get_catalog_stats()
        except Exception:
            catalog_stats = {"exists": False, "books": 0, "size_bytes": 0}
    lines = ["<b>📡 Archivia status</b>", ""]
    lines.append("<b>🌐 Anna's Archive domains</b>")
    annas_entries = snapshot.get("annas") or []
    if annas_entries:
        for entry in annas_entries:
            if isinstance(entry, (list, tuple)) and len(entry) >= 2:
                domain, status = entry[0], entry[1]
            elif isinstance(entry, dict):
                domain = entry.get("domain", "")
                status = entry.get("status", "UNKNOWN")
            else:
                domain, status = str(entry), "UNKNOWN"
            lines.append(f"• {_esc(domain)} — {_esc(str(status).upper())}")
    else:
        lines.append("• none discovered")
    lines.append("")
    lines.append("<b>📚 LibGen mirrors</b>")
    libgen_entries = snapshot.get("libgen") or []
    if libgen_entries:
        for entry in libgen_entries:
            if isinstance(entry, (list, tuple)) and len(entry) >= 2:
                domain, status = entry[0], entry[1]
            elif isinstance(entry, dict):
                domain = entry.get("domain", "")
                status = entry.get("status", "UNKNOWN")
            else:
                domain, status = str(entry), "UNKNOWN"
            lines.append(f"• {_esc(domain)} — {_esc(str(status).upper())}")
    else:
        lines.append("• none discovered")
    lines.append("")
    if isinstance(catalog_stats, dict) and catalog_stats.get("exists"):
        lines.append(
            f"<b>🗂 Local catalog:</b> {int(catalog_stats.get('books') or 0):,} books "
            f"({_esc(_human_size(int(catalog_stats.get('size_bytes') or 0)))})"
        )
    else:
        lines.append("<b>🗂 Local catalog:</b> not imported yet — run import_catalog.py")
    tor_text = "✅ OK via Tor" if tor_ok else "❌ unavailable"
    lines.append(f"<b>Tor:</b> {tor_text}")
    doh_text = "✅ enabled" if getattr(config, "DOH_ENABLED", True) else "disabled"
    lines.append(f"<b>🌐 DoH proxy:</b> {doh_text}")
    lines.append(f"<b>🔑 Captcha solver:</b> {_esc(captcha_solver.describe_status())}")
    sources = snapshot.get("sources") or {}
    if isinstance(sources, dict) and sources:
        rendered_sources = ", ".join(
            f"{_esc(key)}: {_esc(str(value))}" for key, value in sources.items()
        )
        lines.append(f"<b>Sources:</b> {rendered_sources}")
    updated_at = snapshot.get("updated_at")
    if updated_at:
        if isinstance(updated_at, (int, float)):
            formatted_ts = datetime.fromtimestamp(float(updated_at), tz=timezone.utc).strftime(
                "%Y-%m-%d %H:%M UTC"
            )
        else:
            formatted_ts = str(updated_at)
        lines.append(f"<b>Domains updated at:</b> {_esc(formatted_ts)}")
    return "\n".join(lines)


async def _safe_edit_message_text(query, text, reply_markup=None):
    try:
        await query.edit_message_text(
            text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


async def _status_content(force_refresh=False):
    snapshot, tor_ok, catalog_stats = await asyncio.gather(
        asyncio.to_thread(domain_resolver.get_status_snapshot, force_refresh),
        asyncio.to_thread(data_fetcher.check_tor_health),
        asyncio.to_thread(local_catalog.get_catalog_stats),
    )
    text = _build_status_text(snapshot, tor_ok, catalog_stats=catalog_stats)
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Refresh", callback_data="st:refresh")]
    ])
    return text, markup


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")
    except Exception:
        pass
    text, markup = await _status_content(force_refresh=False)
    await update.message.reply_text(
        text, reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.message.text if getattr(update, "message", None) else None
    if not query:
        return
    uid = _user_id(update)
    fmt, sort_by = _get_user_profile(uid)

    if fmt is None:
        if context is not None and context.user_data is not None:
            context.user_data["pending_query"] = query
        picker_text = (
            "🎯 Before searching, please choose a format.\n\n"
            "Choose <b>ALL</b> for every format, or pick a specific one. "
            "You can change this anytime with <code>/profile</code>."
        )
        markup = InlineKeyboardMarkup(_format_keyboard(None, sort_by)[:2])
        await update.message.reply_text(
            picker_text, reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True
        )
        return

    await _execute_search(update, context, query)


async def handle_format_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = str(query.data or "")
    uid = _user_id(update)

    if data.startswith("fmt:"):
        fmt = data.split(":", 1)[1].strip().upper()
    elif data.startswith("fmt_"):
        fmt = data.split("_", 1)[1].strip().upper()
    elif data == "fmt_clear":
        fmt = "ALL"
    else:
        fmt = ""

    if fmt not in profile_store.VALID_FORMATS:
        current_fmt, current_sort = _get_user_profile(uid)
        await query.edit_message_text(
            "❌ Unknown format.\n\nChoose a format:",
            reply_markup=InlineKeyboardMarkup(_format_keyboard(current_fmt, current_sort)),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return

    pending_query = None
    if context is not None and context.user_data is not None:
        pending_query = context.user_data.pop("pending_query", None)

    profile_store.set_format(uid, fmt)

    if pending_query:
        await _execute_search(update, context, pending_query)
        return

    current_fmt, current_sort = _get_user_profile(uid)
    text = (
        f"✅ Profile saved! Preferred format: <b>{_esc(current_fmt or fmt)}</b>.\n"
        f"Sort order: <b>{_esc(current_sort)}</b>.\n\n"
        "Choose a format and sort order:"
    )
    await _safe_edit_message_text(
        query, text, reply_markup=InlineKeyboardMarkup(_format_keyboard(current_fmt, current_sort))
    )


async def handle_sort_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = str(query.data or "")
    sort_by = data.split(":", 1)[1].strip().lower() if ":" in data else ""
    uid = _user_id(update)
    if sort_by not in profile_store.VALID_SORTS:
        current_fmt, current_sort = _get_user_profile(uid)
        await _safe_edit_message_text(
            query,
            "❌ Unknown sort order.\n\nChoose a format and sort order:",
            reply_markup=InlineKeyboardMarkup(_format_keyboard(current_fmt, current_sort)),
        )
        return
    profile_store.set_sort(uid, sort_by)
    current_fmt, current_sort = _get_user_profile(uid)
    text = _profile_text(current_fmt, current_sort) + "\n\nChoose a format and sort order:"
    await _safe_edit_message_text(
        query, text, reply_markup=InlineKeyboardMarkup(_format_keyboard(current_fmt, current_sort))
    )


async def handle_reset_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    uid = _user_id(update)
    try:
        profile_store.reset_defaults(uid)
    except Exception:
        profile_store.set_format(uid, "ALL")
        profile_store.set_sort(uid, "relevance")
    current_fmt, current_sort = _get_user_profile(uid)
    text = (
        "🔄 Defaults restored: format <b>ALL</b>, sort <b>relevance</b>.\n\n"
        "Choose a format and sort order:"
    )
    await _safe_edit_message_text(
        query, text, reply_markup=InlineKeyboardMarkup(_format_keyboard(current_fmt, current_sort))
    )


def _lookup_search(context, sid):
    if context is None or context.user_data is None:
        return None
    searches = context.user_data.get("searches")
    if not isinstance(searches, dict):
        return None
    state = searches.get(sid)
    return state if isinstance(state, dict) else None


async def handle_pagination_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = str(query.data or "")
    parts = data.split(":")
    sid = parts[1] if len(parts) > 1 else ""
    state = _lookup_search(context, sid)
    if state is None:
        await query.answer("This search has expired — please search again.", show_alert=True)
        return
    try:
        page = int(parts[2]) if len(parts) > 2 else 0
    except Exception:
        page = 0
    await query.answer()
    text, markup = render_search_page(state, page)
    await _safe_edit_message_text(query, text, reply_markup=markup)


async def handle_search_sort_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = str(query.data or "")
    parts = data.split(":")
    sid = parts[1] if len(parts) > 1 else ""
    mode = parts[2] if len(parts) > 2 else "relevance"
    state = _lookup_search(context, sid)
    if state is None:
        await query.answer("This search has expired — please search again.", show_alert=True)
        return
    if mode not in ("relevance", "newest"):
        mode = "relevance"
    await query.answer()

    search_query = str(state.get("rank_query") or state.get("query") or state.get("q") or "")
    catalog, catalog_key = _state_list(
        state,
        ("catalog_results", "catalog", "openlibrary_results", "open_library_results", "catalog_books"),
    )
    explicit_primary_key = None
    for key in ("primary_results", "primary"):
        if isinstance(state.get(key), list):
            explicit_primary_key = key
            break
    if explicit_primary_key is not None:
        sorted_primary = ranking.sort_results(list(state[explicit_primary_key]), search_query, mode)
        sorted_catalog = ranking.sort_results(list(catalog), search_query, mode)
        state[explicit_primary_key] = sorted_primary
        if catalog_key in state:
            state[catalog_key] = sorted_catalog
        display = list(sorted_primary)
        if len(sorted_primary) < PAGE_SIZE:
            display = display + list(sorted_catalog)
        state["results"] = display
    elif catalog_key in state:
        # No explicit primary list: treat the non-catalog portion of
        # the display list as the primary results and re-sort each
        # portion separately, preserving primary-first ordering.
        current, _current_key = _state_list(state, ("results", "books", "items"))
        primary_part = [book for book in current if book not in catalog]
        sorted_primary = ranking.sort_results(list(primary_part), search_query, mode)
        sorted_catalog = ranking.sort_results(list(catalog), search_query, mode)
        state[catalog_key] = sorted_catalog
        display = list(sorted_primary)
        if len(sorted_primary) < PAGE_SIZE:
            display = display + list(sorted_catalog)
        state["results"] = display
    else:
        current, current_key = _state_list(state, ("results", "books", "items"))
        state[current_key] = ranking.sort_results(list(current), search_query, mode)
    state["sort_by"] = mode

    text, markup = render_search_page(state, 0)
    await _safe_edit_message_text(query, text, reply_markup=markup)


def _human_size(num_bytes: int) -> str:
    value = float(num_bytes or 0)
    if value >= 1024 * 1024 * 1024:
        return f"{value / (1024 * 1024 * 1024):.2f} GB"
    if value >= 1024 * 1024:
        return f"{value / (1024 * 1024):.1f} MB"
    if value >= 1024:
        return f"{value / 1024:.1f} KB"
    return f"{int(value)} B"


def _manual_links_line(book: dict) -> str:
    direct = str(book.get("resolved_download_url") or book.get("download_url") or "").strip()
    page = _book_url(book)
    parts = []
    if direct:
        parts.append(f'<a href="{_esc_url(direct)}">Direct download</a>')
    if page and page != direct:
        parts.append(f'<a href="{_esc_url(page)}">Book page</a>')
    if not parts:
        return ""
    return "\n\n🔗 Manual download: " + " · ".join(parts)


async def handle_download_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    data = str(query.data or "")
    parts = data.split(":")
    sid = parts[1] if len(parts) > 1 else ""
    state = _lookup_search(context, sid)
    if state is None:
        await query.answer("This result has expired — please search again.", show_alert=True)
        return
    try:
        idx = int(parts[2]) if len(parts) > 2 else -1
    except Exception:
        idx = -1
    display = _state_display_list(state)
    if idx < 0 or idx >= len(display):
        await query.answer("This result has expired — please search again.", show_alert=True)
        return
    book = display[idx]
    await query.answer("⬇️ Downloading & saving to Books…")
    chat_id = update.effective_chat.id
    try:
        await context.bot.send_chat_action(chat_id=chat_id, action="upload_document")
        path, filename, size = await asyncio.to_thread(data_fetcher.download_book, book)
        limit_mb = config.MAX_TELEGRAM_BYTES // (1024 * 1024)
        manual_links = _manual_links_line(book)
        fallback_note = str(book.get("fallback_note") or "").strip()
        fallback_html = f"\n\n<i>{_esc(fallback_note)}</i>" if fallback_note else ""
        if size > config.MAX_TELEGRAM_BYTES:
            await context.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"✅ Saved <b>{_esc(filename)}</b> ({_esc(_human_size(size))}) to:\n"
                    f"<code>{_esc(path)}</code>"
                    f"{fallback_html}"
                    f"{manual_links}\n\n"
                    f"<i>Not attached in chat because it exceeds Telegram's {limit_mb} MB Bot API limit.</i>"
                ),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            return

        await context.bot.send_chat_action(chat_id=chat_id, action="upload_document")
        try:
            with open(path, "rb") as handle:
                await context.bot.send_document(
                    chat_id=chat_id,
                    document=handle,
                    filename=filename,
                    caption=f"💾 Saved to <code>{_esc(path)}</code>{fallback_html}",
                    parse_mode="HTML",
                )
        except Exception as send_exc:
            err_lower = str(send_exc).lower()
            if any(k in err_lower for k in ("too large", "too big", "413", "entity too large")):
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=(
                        f"✅ Saved <b>{_esc(filename)}</b> ({_esc(_human_size(size))}) to:\n"
                        f"<code>{_esc(path)}</code>"
                        f"{fallback_html}"
                        f"{manual_links}\n\n"
                        f"<i>Telegram rejected the attachment ({limit_mb} MB limit), "
                        "but the file is saved on the server.</i>"
                    ),
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
                return
            raise
    except data_fetcher.DownloadError as exc:
        logger.warning(f"Download failed for {book.get('title', '?')}: {exc}")
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                f"❌ Could not download <b>{_esc(book.get('title', 'that book'))}</b>.\n\n"
                f"{_esc(exc)}\n\n"
                f"You can open it in your browser instead:\n{_esc(_book_url(book))}"
            ),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except Exception as exc:
        logger.error(f"Unexpected download error: {exc}", exc_info=True)
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                f"❌ Unexpected error while downloading <b>{_esc(book.get('title', 'that book'))}</b>.\n\n"
                f"Open it in your browser instead:\n{_esc(_book_url(book))}"
            ),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )


async def handle_status_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer("🔄 Refreshing…")
    text, markup = await _status_content(force_refresh=True)
    await _safe_edit_message_text(query, text, reply_markup=markup)


handle_page_callback = handle_pagination_callback
handle_search_sort_toggle_callback = handle_search_sort_callback
handle_status_refresh_callback = handle_status_callback


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = str(query.data or "")
    if data.startswith("fmt:") or data.startswith("fmt_"):
        await handle_format_callback(update, context)
        return
    if data.startswith("srt:"):
        await handle_sort_callback(update, context)
        return
    if data.startswith("pg:"):
        await handle_pagination_callback(update, context)
        return
    if data.startswith("so:"):
        await handle_search_sort_callback(update, context)
        return
    if data.startswith("dl:"):
        await handle_download_callback(update, context)
        return
    if data == "st:refresh":
        await handle_status_callback(update, context)
        return
    if data.startswith("reset"):
        await handle_reset_callback(update, context)
        return
    if data == "noop":
        await query.answer()
        return
    await query.answer()


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error(msg="Exception while handling an update:", exc_info=context.error)


if __name__ == "__main__":
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_BOT_TOKEN":
        print("❌ Please set BOT_TOKEN in the .env file next to bot.py (see README.md).")
        raise SystemExit(1)

    builder = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .write_timeout(180)
        .read_timeout(60)
    )
    if config.TELEGRAM_API_BASE_URL:
        builder = builder.base_url(config.TELEGRAM_API_BASE_URL)
        if config.TELEGRAM_LOCAL_MODE:
            builder = builder.local_mode(True)
    application = builder.build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_cmd))
    application.add_handler(CommandHandler("profile", profile_cmd))
    application.add_handler(CommandHandler("status", status_cmd))
    application.add_handler(MessageHandler(filters.TEXT & (~filters.COMMAND), handle_message))
    application.add_handler(CallbackQueryHandler(handle_callback))
    application.add_error_handler(error_handler)

    print("Archivia is running...")
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        application.run_polling()
    finally:
        loop.close()
