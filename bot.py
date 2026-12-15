import logging
import asyncio
import html
import re
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationBuilder, ContextTypes, CommandHandler, MessageHandler, CallbackQueryHandler, filters
from config import BOT_TOKEN
import data_fetcher
import profile_store

# Configure logging
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

def _format_keyboard():
    buttons = []
    for fmt in profile_store.VALID_FORMATS:
        buttons.append([InlineKeyboardButton(f"📄 {fmt}", callback_data=f"fmt_{fmt}")])
    return buttons

def _profile_text(fmt):
    if fmt:
        return f"🎯 Your preferred format is **{fmt}**.\n\nSearch results will be filtered to show only **{fmt}** files."
    return "🎯 You have **no preferred format** set.\n\nUse the buttons below or `/profile` to choose one."

def _user_id(update) -> int:
    if update.effective_user:
        return update.effective_user.id
    if update.effective_chat:
        return update.effective_chat.id
    raise ValueError("No user/chat id")

def _format_result(prefix, book, fmt):
    """One result line with the title as a hyperlink to the book page."""
    title = book['title'][:60] + "…" if len(book['title']) > 60 else book['title']
    author = book['author'][:25] if book['author'] != "Unknown Author" else ""
    year = book.get('year', '')
    size = book.get('size', '')

    info_parts = []
    if author:
        info_parts.append(author)
    if year:
        info_parts.append(f"({year})")
    if fmt:
        info_parts.append(f"[{fmt}]")
    if size:
        info_parts.append(size)
    info_line = " · ".join(info_parts)

    url = book.get('url', '')
    esc_title = html.escape(title)
    esc_info = html.escape(info_line) if info_line else ""
    if url:
        esc_url = html.escape(url, quote=True)
        line = f"{prefix}. <a href=\"{esc_url}\">{esc_title}</a>"
    else:
        line = f"{prefix}. <b>{esc_title}</b>"
    if esc_info:
        line += f" — {esc_info}"
    return line + "\n"

def _year_key(book):
    """Sort key: leading 4-digit year, newest first; unknown years last."""
    year = str(book.get('year', ''))
    for token in re.split(r'[^\d]+', year):
        if token.isdigit() and 1000 <= int(token) <= 2099:
            return int(token)
    return 0

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    welcome = (
        "👋 Welcome to Anna's Archive Bot!\n\n"
        "I search books by title, author, or ISBN.\n\n"
        "Commands:\n"
        "• <b>/profile</b> — set or change your preferred file format "
        "(PDF / EPUB / MOBI). I'll only show results in that format.\n\n"
        "Send me a book title to get started."
    )
    await update.message.reply_text(welcome, parse_mode='HTML')

async def profile_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = _user_id(update)
    fmt = profile_store.get_format(uid)
    keyboard = _format_keyboard()
    if fmt:
        keyboard.append([InlineKeyboardButton("🗑 Clear profile", callback_data="fmt_clear")])
    markup = InlineKeyboardMarkup(keyboard)
    await update.message.reply_text(
        _profile_text(fmt) + "\n\nChoose a format:",
        reply_markup=markup,
        parse_mode='Markdown',
    )

async def handle_format_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    uid = _user_id(update)

    if data == "fmt_clear":
        profile_store.clear(uid)
        keyboard = _format_keyboard()
        await query.edit_message_text(
            "🗑 Profile cleared. Search results will show all formats.\n\nChoose a new format:",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return

    if data.startswith("fmt_"):
        fmt = data.split("_", 1)[1].upper()
        if fmt in profile_store.VALID_FORMATS:
            profile_store.set_format(uid, fmt)
            text = f"✅ Profile saved! Preferred format: **{fmt}**\n\n"
            text += f"From now on, searches will only show **{fmt}** files."
        else:
            text = "❌ Unknown format."
        keyboard = _format_keyboard()
        keyboard.append([InlineKeyboardButton("🗑 Clear profile", callback_data="fmt_clear")])
        await query.edit_message_text(
            text,
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='Markdown',
        )

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.message.text
    if not query:
        return

    uid = _user_id(update)
    fmt = profile_store.get_format(uid)

    # If no profile yet, ask the user to pick a format first
    if not fmt:
        await update.message.reply_text(
            "🎯 Before searching, please set your preferred file format.\n\n"
            "I'll filter results to only that format. Choose below:",
            reply_markup=InlineKeyboardMarkup(_format_keyboard()),
        )
        return

    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action='typing')

    # Query both sources: Libgen (prioritized) and Anna's Archive
    libgen_results = await asyncio.to_thread(data_fetcher.libgen_search_books, query, fmt)
    annas_results = await asyncio.to_thread(data_fetcher.search_books, query, fmt)

    # Newest first (year); unknown years sorted last
    libgen_results.sort(key=_year_key, reverse=True)
    annas_results.sort(key=_year_key, reverse=True)

    if not libgen_results and not annas_results:
        await update.message.reply_text(
            f"No **{fmt}** results found for that query. Try a different search, "
            f"or change your profile with /profile to allow other formats."
        )
        return

    response_text = f"🔎 *Search query:* `{query[:80]}`\n\n"

    # Libgen block (prioritized)
    libgen_downloadable = []
    if libgen_results:
        response_text += f"📚 *Libgen* ({len(libgen_results)} results, filtered to **{fmt}**):\n"
        for i, book in enumerate(libgen_results[:10]):
            response_text += _format_result(f"L{i+1}", book, fmt)
            size = data_fetcher.parse_size_bytes(book.get('size', ''))
            if not size or size <= data_fetcher.MAX_DOWNLOAD_BYTES:
                libgen_downloadable.append((f"L{i+1}", book))
        response_text += "\n"
    else:
        response_text += f"📚 *Libgen:* no **{fmt}** results for this query.\n"

    # Anna's Archive block
    if annas_results:
        response_text += f"🌐 *Anna's Archive* ({len(annas_results)} results, filtered to **{fmt}**):\n"
        for i, book in enumerate(annas_results[:10]):
            response_text += _format_result(f"A{i+1}", book, fmt)
    else:
        response_text += f"🌐 *Anna's Archive:* no **{fmt}** results for this query.\n"

    reply_kwargs = {'parse_mode': 'HTML', 'disable_web_page_preview': True}

    if libgen_downloadable:
        context.user_data['libgen_results'] = {}
        buttons = []
        for key, book in libgen_downloadable:
            context.user_data['libgen_results'][key] = book
            buttons.append([InlineKeyboardButton(f"⬇️ Download {key}", callback_data=f"dl_{key}")])
        response_text += "\nTap an ⬇️ **Download** button to get the file sent here directly (Libgen)."
        reply_kwargs['reply_markup'] = InlineKeyboardMarkup(buttons)
    else:
        context.user_data.pop('libgen_results', None)

    await update.message.reply_text(response_text, **reply_kwargs)

async def handle_download_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tap on an '⬇️ Download L#N' button: fetch the Libgen file through Tor
    and send it to the user as a Telegram document."""
    query = update.callback_query
    data = query.data
    key = data.split("_", 1)[1]
    results = (context.user_data or {}).get('libgen_results') or {}
    book = results.get(key)
    if not book:
        await query.answer("This result has expired — please search again.", show_alert=True)
        return

    await query.answer("⬇️ Downloading…")
    chat_id = update.effective_chat.id
    path = None
    try:
        await context.bot.send_chat_action(chat_id=chat_id, action='upload_document')
        path, filename, _size = await asyncio.to_thread(data_fetcher.download_libgen_book, book)
        await context.bot.send_chat_action(chat_id=chat_id, action='upload_document')
        with open(path, 'rb') as fh:
            await context.bot.send_document(chat_id=chat_id, document=fh, filename=filename)
    except data_fetcher.DownloadError as e:
        logger.warning(f"Download failed for {book.get('title', '?')}: {e}")
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                f"❌ Couldn't download *{book.get('title', 'that book')}*.\n\n"
                f"{e}\n\nYou can open it in your browser instead:\n{book.get('url', '')}"
            ),
            parse_mode='Markdown',
            disable_web_page_preview=True,
        )
    except Exception as e:
        logger.error(f"Unexpected download error: {e}", exc_info=True)
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                f"❌ Unexpected error while downloading *{book.get('title', 'that book')}*.\n\n"
                f"Open it in your browser instead:\n{book.get('url', '')}"
            ),
            parse_mode='Markdown',
            disable_web_page_preview=True,
        )
    finally:
        data_fetcher._remove_quietly(path)

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    data = query.data
    if data.startswith("fmt_"):
        await handle_format_callback(update, context)
        return
    if data.startswith("dl_"):
        await handle_download_callback(update, context)
        return

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error(msg="Exception while handling an update:", exc_info=context.error)

if __name__ == '__main__':
    if BOT_TOKEN == "YOUR_BOT_TOKEN":
        print("❌ Please set your BOT_TOKEN in config.py")
        exit(1)

    application = ApplicationBuilder().token(BOT_TOKEN).build()

    application.add_handler(CommandHandler('start', start))
    application.add_handler(CommandHandler('profile', profile_cmd))
    application.add_handler(MessageHandler(filters.TEXT & (~filters.COMMAND), handle_message))
    application.add_handler(CallbackQueryHandler(handle_callback))
    application.add_error_handler(error_handler)

    print("Bot is running...")
    # Python 3.14 removed auto-creation of the default event loop that
    # python-telegram-bot 21.x relies on; provide one explicitly.
    import asyncio
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    application.run_polling()
    loop.close()
