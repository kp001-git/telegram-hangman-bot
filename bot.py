import os
import json
import html
import uuid
import asyncio
import random
import logging
import threading
from io import BytesIO
from collections import deque
from datetime import datetime
from zoneinfo import ZoneInfo
import requests
from flask import Flask
from dotenv import load_dotenv
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    LinkPreviewOptions,
)
from telegram.error import Forbidden, BadRequest
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    InlineQueryHandler,
    ContextTypes,
)

# -------------------------------------------------------------------
# Logging & Environment Setup
# -------------------------------------------------------------------
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "8082384129"))
DUMP_CHANNEL_ID = int(os.getenv("DUMP_CHANNEL_ID", "-1004221944434"))
BACKUP_TAG = "#hanngmannbot_backup"
INDEX_FILENAME = "all_bots_db_index.json"
INDEX_TAG = "#all_bots_db_index"
BOT_INDEX_KEY = "hanngmannbot"
DATA_FILE = "hangman_data.json"
IST = ZoneInfo("Asia/Kolkata")
PROMO_FOOTER = '\n\n<i>Contact: <a href="https://t.me/souldumpp">Soul</a></i>'
NO_LINK_PREVIEW = LinkPreviewOptions(is_disabled=True)

# Dummy Flask server for Render free web service uptime
flask_app = Flask(__name__)

@flask_app.route("/")
def health_check():
    return "Hangman Bot is Alive!"

def run_flask():
    port = int(os.environ.get("PORT", 8080))
    flask_app.run(host="0.0.0.0", port=port)

threading.Thread(target=run_flask, daemon=True).start()

# Active game state storage: {"chat:<chat_id>" or "inline:<inline_message_id>": game_dict}
active_games = {}

# Pre-fetched word pool for fast, non-blocking inline & command starts
POOL_TARGET_SIZE = 5
WORD_POOL = deque(maxlen=10)
_refilling_pool = False

# Fallback word bank with definitions and synonyms
BACKUP_WORDS = [
    ("BREAKFAST", "The first meal of the day, usually eaten in the morning.", ["morning meal", "brunch"]),
    ("MAGNETIC", "Capable of attracting iron objects or having great charisma.", ["attractive", "alluring", "compelling"]),
    ("DEVELOPER", "A person or entity that creates computer software.", ["programmer", "coder", "engineer"]),
    ("CHESSBOARD", "A square checkered board divided into 64 squares for playing chess.", ["gameboard"]),
    ("ALGORITHM", "A precise step-by-step procedure for solving a computational problem.", ["procedure", "formula", "logic"]),
    ("DATABASE", "A structured collection of electronic data stored in a computer system.", ["data store", "repository"]),
    ("TELEGRAM", "A cloud-based instant messaging and broadcasting service.", ["message", "dispatch"]),
    ("KEYBOARD", "A set of input keys on a computer or musical instrument.", ["keypad", "terminal"]),
    ("AUTOMATION", "The use of automatic control systems to operate equipment or software.", ["mechanization", "robotics"])
]

# -------------------------------------------------------------------
# Persistent Data Store, IST Helpers & Cloud Backup
# -------------------------------------------------------------------
def default_data_store():
    return {
        "users": {},
        "groups": {},
        "scores": {
            "global": {"all": {}, "daily": {}, "weekly": {}},
            "groups": {},
        },
        "logs": [],
        "backup_meta": {"seq": 0, "last_backup_msg_id": None},
    }

bot_data = default_data_store()

def now_ist():
    return datetime.now(IST)

def ist_timestamp():
    return now_ist().strftime("%Y-%m-%d %H:%M:%S IST")

def ist_day_key():
    return now_ist().strftime("%Y-%m-%d")

def ist_week_key():
    return now_ist().strftime("%G-W%V")

def normalize_data_store(raw):
    base = default_data_store()
    if not isinstance(raw, dict):
        return base
    for k in ("users", "groups"):
        if isinstance(raw.get(k), dict):
            base[k] = raw[k]
    if isinstance(raw.get("scores"), dict):
        g_raw = raw["scores"].get("global", {})
        if isinstance(g_raw, dict):
            for tf in ("all", "daily", "weekly"):
                if isinstance(g_raw.get(tf), dict):
                    base["scores"]["global"][tf] = g_raw[tf]
        if isinstance(raw["scores"].get("groups"), dict):
            base["scores"]["groups"] = raw["scores"]["groups"]
    if isinstance(raw.get("logs"), list):
        base["logs"] = raw["logs"][-500:]
    if isinstance(raw.get("backup_meta"), dict):
        base["backup_meta"]["seq"] = int(raw["backup_meta"].get("seq", 0) or 0)
        base["backup_meta"]["last_backup_msg_id"] = raw["backup_meta"].get("last_backup_msg_id")
    return base

def save_local_data():
    tmp_path = f"{DATA_FILE}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(bot_data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, DATA_FILE)
    except Exception as e:
        logging.error(f"Failed to save {DATA_FILE}: {e}")

def load_local_data():
    global bot_data
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                bot_data = normalize_data_store(json.load(f))
            return True
        except Exception as e:
            logging.error(f"Failed to load {DATA_FILE}: {e}")
    return False

async def _download_json_by_file_id(bot, file_id):
    tg_file = await bot.get_file(file_id)
    raw_bytes = await tg_file.download_as_bytearray()
    return json.loads(bytes(raw_bytes).decode("utf-8"))

async def _read_pinned_index(bot):
    """Reads the shared pinned all_bots_db_index.json from DUMP_CHANNEL_ID if present."""
    chat = await bot.get_chat(DUMP_CHANNEL_ID)
    pinned = chat.pinned_message
    if pinned and pinned.document:
        is_index = (pinned.document.file_name == INDEX_FILENAME) or (
            INDEX_TAG in (pinned.caption or "")
        )
        if is_index:
            try:
                data = await _download_json_by_file_id(bot, pinned.document.file_id)
                if isinstance(data, dict):
                    return data, pinned
            except Exception as e:
                logging.warning(f"Failed to parse pinned {INDEX_FILENAME}: {e}")
    return {}, pinned

async def upload_cloud_backup(bot):
    """Uploads hanngmannbot_backup.json and merges its pointer into the shared pinned index."""
    bot_data["backup_meta"]["seq"] = bot_data["backup_meta"].get("seq", 0) + 1
    seq = bot_data["backup_meta"]["seq"]
    save_local_data()

    payload = json.dumps(bot_data, ensure_ascii=False, indent=2).encode("utf-8")
    bio = BytesIO(payload)
    bio.name = "hanngmannbot_backup.json"

    now_str = ist_timestamp()
    caption = (
        f"{BACKUP_TAG} | v{seq} | {now_str} | "
        f"Users: {len(bot_data['users'])} | Groups: {len(bot_data['groups'])}"
    )
    msg = await bot.send_document(
        chat_id=DUMP_CHANNEL_ID,
        document=bio,
        caption=caption,
    )
    bot_data["backup_meta"]["last_backup_msg_id"] = msg.message_id
    save_local_data()

    # Merge into shared all_bots_db_index.json without touching other bots' entries
    index_data, _ = await _read_pinned_index(bot)
    index_data[BOT_INDEX_KEY] = {
        "file_id": msg.document.file_id,
        "msg_id": msg.message_id,
        "version": seq,
        "updated_at": now_str,
    }
    idx_bytes = json.dumps(index_data, ensure_ascii=False, indent=2).encode("utf-8")
    idx_bio = BytesIO(idx_bytes)
    idx_bio.name = INDEX_FILENAME

    idx_msg = await bot.send_document(
        chat_id=DUMP_CHANNEL_ID,
        document=idx_bio,
        caption=f"{INDEX_TAG}\nLast updated by @hanngmannbot at {now_str}",
    )
    try:
        await bot.pin_chat_message(
            chat_id=DUMP_CHANNEL_ID,
            message_id=idx_msg.message_id,
            disable_notification=True,
        )
    except Exception as e:
        logging.warning(f"Failed to pin {INDEX_FILENAME}: {e}")

    return msg

async def debounced_backup_job(context: ContextTypes.DEFAULT_TYPE):
    try:
        await upload_cloud_backup(context.bot)
    except Exception as e:
        logging.error(f"Auto-backup upload failed: {e}")

def schedule_cloud_backup(job_queue):
    save_local_data()
    if job_queue is None:
        return
    for job in job_queue.get_jobs_by_name("cloud_backup"):
        job.schedule_removal()
    job_queue.run_once(debounced_backup_job, when=45, name="cloud_backup")

async def download_backup_from_message(bot, msg):
    if not msg or not msg.document:
        return None
    raw_json = await _download_json_by_file_id(bot, msg.document.file_id)
    return normalize_data_store(raw_json)

def _apply_restored_if_newer(restored):
    global bot_data
    local_seq = bot_data["backup_meta"].get("seq", 0)
    remote_seq = restored["backup_meta"].get("seq", 0)
    if remote_seq >= local_seq or not os.path.exists(DATA_FILE):
        bot_data = restored
        save_local_data()

async def restore_from_dump_channel(bot, msg_id=None):
    """Restores bot_data from a specific msg_id, the shared pinned index, or legacy pinned backup."""
    global bot_data
    if msg_id is not None:
        fwd = await bot.forward_message(
            chat_id=ADMIN_ID, from_chat_id=DUMP_CHANNEL_ID, message_id=int(msg_id)
        )
        try:
            restored = await download_backup_from_message(bot, fwd)
        finally:
            try:
                await bot.delete_message(chat_id=ADMIN_ID, message_id=fwd.message_id)
            except Exception:
                pass
        if restored:
            bot_data = restored
            save_local_data()
            return True
        return False

    index_data, pinned = await _read_pinned_index(bot)
    entry = index_data.get(BOT_INDEX_KEY)
    if not entry and isinstance(index_data.get("bots"), dict):
        entry = index_data["bots"].get(BOT_INDEX_KEY)

    if isinstance(entry, dict):
        file_id = entry.get("file_id")
        remote_msg_id = entry.get("msg_id") or entry.get("message_id")
        if file_id:
            try:
                restored = normalize_data_store(await _download_json_by_file_id(bot, file_id))
                _apply_restored_if_newer(restored)
                return True
            except Exception as e:
                logging.warning(f"Failed to restore via file_id from {INDEX_FILENAME}: {e}")
        if remote_msg_id:
            return await restore_from_dump_channel(bot, msg_id=remote_msg_id)

    if pinned and pinned.document and BACKUP_TAG in (pinned.caption or ""):
        restored = await download_backup_from_message(bot, pinned)
        if restored:
            _apply_restored_if_newer(restored)
            return True

    last_id = bot_data["backup_meta"].get("last_backup_msg_id")
    if last_id:
        return await restore_from_dump_channel(bot, msg_id=last_id)
    return False

def record_interaction(user, chat, action, job_queue=None, is_inline=False):
    """Tracks users, groups, and appends an IST-timestamped log entry (capped at 500)."""
    ts = ist_timestamp()
    day = ist_day_key()

    if user:
        uid_str = str(user.id)
        bot_data["users"][uid_str] = {
            "name": user.first_name or "Unknown",
            "username": user.username,
            "last_seen": ts,
        }

    if is_inline:
        chat_id_val = None
        chat_label = "Inline"
    elif chat and chat.type == "private":
        chat_id_val = chat.id
        chat_label = "Private DM"
    elif chat:
        chat_id_val = chat.id
        title = chat.title or "Group"
        chat_label = f"{title} (@{chat.username})" if chat.username else title
        bot_data["groups"][str(chat.id)] = {
            "title": title,
            "username": chat.username,
            "last_seen": ts,
        }
    else:
        chat_id_val = None
        chat_label = "Unknown"

    bot_data["logs"].append({
        "ts": ts,
        "day": day,
        "user_id": user.id if user else None,
        "username": f"@{user.username}" if (user and user.username) else None,
        "name": (user.first_name if user else None) or "Unknown",
        "action": action,
        "chat_id": chat_id_val,
        "chat_label": chat_label,
    })
    if len(bot_data["logs"]) > 500:
        bot_data["logs"] = bot_data["logs"][-500:]

    schedule_cloud_backup(job_queue)

def _add_score_bucket(bucket, uid_str, name, pts, words, wins):
    entry = bucket.setdefault(uid_str, {"name": name, "pts": 0, "words": 0, "wins": 0})
    entry["name"] = name
    entry["pts"] += pts
    entry["words"] += words
    entry["wins"] += wins

def record_win_score(user, chat_id=None, chat_title=None, job_queue=None, pts=10):
    """Records +10 pts, +1 word, +1 win in global and optional group chat buckets."""
    if not user:
        return
    uid_str = str(user.id)
    name = user.first_name or "Unknown"
    day = ist_day_key()
    week = ist_week_key()

    g_scores = bot_data["scores"]["global"]
    _add_score_bucket(g_scores["all"], uid_str, name, pts, 1, 1)
    _add_score_bucket(g_scores["daily"].setdefault(day, {}), uid_str, name, pts, 1, 1)
    _add_score_bucket(g_scores["weekly"].setdefault(week, {}), uid_str, name, pts, 1, 1)

    if chat_id is not None:
        cid_str = str(chat_id)
        grp = bot_data["scores"]["groups"].setdefault(
            cid_str, {"title": chat_title or "Group", "all": {}, "daily": {}, "weekly": {}}
        )
        if chat_title:
            grp["title"] = chat_title
        _add_score_bucket(grp["all"], uid_str, name, pts, 1, 1)
        _add_score_bucket(grp["daily"].setdefault(day, {}), uid_str, name, pts, 1, 1)
        _add_score_bucket(grp["weekly"].setdefault(week, {}), uid_str, name, pts, 1, 1)

    schedule_cloud_backup(job_queue)

def build_leaderboard_view(chat_id, chat_title, is_private, scope="chat", timeframe="all"):
    if is_private:
        scope = "global"
    if scope not in ("chat", "global"):
        scope = "global"
    if timeframe not in ("daily", "weekly", "all"):
        timeframe = "all"

    day = ist_day_key()
    week = ist_week_key()

    if scope == "global":
        title_label = "Global"
        scope_data = bot_data["scores"]["global"]
    else:
        cid_str = str(chat_id)
        grp_data = bot_data["scores"]["groups"].get(cid_str, {"title": chat_title or "Chat", "all": {}, "daily": {}, "weekly": {}})
        title_label = html.escape(chat_title or grp_data.get("title") or "Chat")
        scope_data = grp_data

    if timeframe == "daily":
        bucket = scope_data.get("daily", {}).get(day, {})
        tf_label = "Today"
    elif timeframe == "weekly":
        bucket = scope_data.get("weekly", {}).get(week, {})
        tf_label = "This Week"
    else:
        bucket = scope_data.get("all", {})
        tf_label = "All Time"

    ranked = sorted(
        bucket.values(),
        key=lambda x: (x.get("pts", 0), x.get("wins", x.get("words", 0))),
        reverse=True,
    )[:10]

    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = [f"📍 🏆 <b>{title_label} Leaderboard</b> ({tf_label})\n\n--- Top Players ---\n"]
    if not ranked:
        lines.append("No scores yet! Play a game to get on the board.")
    else:
        for idx, item in enumerate(ranked, start=1):
            prefix = medals.get(idx, f"{idx}.")
            pname = html.escape(item.get("name", "Unknown"))
            pts = item.get("pts", 0)
            wins = item.get("wins", item.get("words", 0))
            win_label = "win" if wins == 1 else "wins"
            lines.append(f"{prefix} {pname}: {pts} pts ({wins} {win_label})")

    text = "\n".join(lines) + PROMO_FOOTER

    row1 = []
    if not is_private:
        chat_mark = " ✅" if scope == "chat" else ""
        row1.append(InlineKeyboardButton(f"Current Chat{chat_mark}", callback_data=f"lb_chat_{timeframe}"))
    global_mark = " ✅" if scope == "global" else ""
    row1.append(InlineKeyboardButton(f"🌐 Global{global_mark}", callback_data=f"lb_global_{timeframe}"))

    row2 = [
        InlineKeyboardButton(f"Today{' ✅' if timeframe == 'daily' else ''}", callback_data=f"lb_{scope}_daily"),
        InlineKeyboardButton(f"Week{' ✅' if timeframe == 'weekly' else ''}", callback_data=f"lb_{scope}_weekly"),
        InlineKeyboardButton(f"All Time{' ✅' if timeframe == 'all' else ''}", callback_data=f"lb_{scope}_all"),
    ]
    row3 = [InlineKeyboardButton("🎮 Play New Game", callback_data="lb_newgame")]

    return text, InlineKeyboardMarkup([row1, row2, row3])

def is_admin_dm(update: Update) -> bool:
    user = update.effective_user
    chat = update.effective_chat
    return bool(user and chat and user.id == ADMIN_ID and chat.type == "private")

# -------------------------------------------------------------------
# Helper Functions & Word Fetcher
# -------------------------------------------------------------------
def fetch_synonyms(word):
    """Fetches up to 3 common synonyms for the target word."""
    try:
        url = f"https://api.datamuse.com/words?rel_syn={word.lower()}&max=3"
        response = requests.get(url, timeout=3)
        if response.status_code == 200:
            syns = [w.get("word") for w in response.json() if w.get("word")]
            return syns
    except Exception as e:
        logging.error(f"Failed to fetch synonyms: {e}")
    return []

def fetch_random_word(min_length=6, max_length=10):
    """
    Fetches a random word along with its definition and synonyms.
    """
    try:
        start_char = random.choice("abcdefghijklmnopqrstuvwxyz")
        url = f"https://api.datamuse.com/words?sp={start_char}{'?' * (min_length - 1)}*&md=d&max=100"
        
        response = requests.get(url, timeout=5)

        if response.status_code == 200:
            words = response.json()
            valid_items = []
            for w in words:
                word_text = w.get("word", "")
                defs = w.get("defs", [])
                if word_text.isalpha() and min_length <= len(word_text) <= max_length:
                    clean_def = ""
                    if defs:
                        first_def = defs[0]
                        clean_def = first_def.split("\t")[-1].strip().capitalize()
                    valid_items.append((word_text.upper(), clean_def))

            if valid_items:
                chosen_word, chosen_def = random.choice(valid_items)
                synonyms = fetch_synonyms(chosen_word)
                return chosen_word, chosen_def, synonyms
    except Exception as e:
        logging.error(f"Failed to fetch dynamic word details: {e}")

    return random.choice(BACKUP_WORDS)

async def refill_word_pool():
    """Asynchronously tops up WORD_POOL without blocking the event loop."""
    global _refilling_pool
    if _refilling_pool:
        return
    _refilling_pool = True
    try:
        while len(WORD_POOL) < POOL_TARGET_SIZE:
            word_tuple = await asyncio.to_thread(fetch_random_word, 6, 10)
            WORD_POOL.append(word_tuple)
    except Exception as e:
        logging.error(f"Failed to refill word pool: {e}")
    finally:
        _refilling_pool = False

async def get_word_from_pool():
    """Returns a (word, definition, synonyms) tuple immediately if pooled, else fetches off-thread."""
    if WORD_POOL:
        word_tuple = WORD_POOL.popleft()
        asyncio.create_task(refill_word_pool())
        return word_tuple

    word_tuple = await asyncio.to_thread(fetch_random_word, 6, 10)
    asyncio.create_task(refill_word_pool())
    return word_tuple

def format_word_details(definition, synonyms):
    """Helper to format definition and synonyms block cleanly."""
    details = ""
    if definition:
        details += f"\n\n📖 <i>{definition}</i>"
    if synonyms:
        syn_str = ", ".join(synonyms)
        details += f"\n🔗 <b>Synonyms:</b> {syn_str}"
    return details

def get_keyboard(guessed_letters, prefix="guess_"):
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    keyboard = []
    row = []
    for letter in alphabet:
        if letter in guessed_letters:
            row.append(InlineKeyboardButton(" ", callback_data="ignore"))
        else:
            row.append(InlineKeyboardButton(letter, callback_data=f"{prefix}{letter}"))
        if len(row) == 7:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)
    return InlineKeyboardMarkup(keyboard)

def render_word(word, guessed_letters):
    return " ".join([char if char in guessed_letters else "■" for char in word])

# -------------------------------------------------------------------
# Auto-Expiration System (10-Min Inactivity Timeout)
# -------------------------------------------------------------------
async def send_timeout_warning(context: ContextTypes.DEFAULT_TYPE):
    game_key = context.job.data
    if game_key in active_games:
        chat_id = active_games[game_key].get("chat_id")
        if chat_id is not None:
            await context.bot.send_message(
                chat_id=chat_id,
                text="⏳ Game will end in 2 minutes due to inactivity!",
                parse_mode="HTML"
            )

async def expire_game(context: ContextTypes.DEFAULT_TYPE):
    game_key = context.job.data
    if game_key not in active_games:
        return

    game = active_games.pop(game_key)
    info_block = format_word_details(game["definition"], game["synonyms"])

    if game.get("is_inline"):
        try:
            await context.bot.edit_message_text(
                inline_message_id=game["inline_message_id"],
                text=f"⏳ Time's up! The word was <b>{game['word']}</b>.{info_block}\n\nType @hanngmannbot to play again.",
                reply_markup=None,
                parse_mode="HTML",
            )
        except Exception as e:
            logging.debug(f"Could not edit expired inline message {game['inline_message_id']}: {e}")
    else:
        await context.bot.send_message(
            chat_id=game["chat_id"],
            text=f"⏳ Time's up! The word was <b>{game['word']}</b>.{info_block}\n\nUse /hangman to play again.",
            parse_mode="HTML"
        )

def reset_game_timer(job_queue, game_key, chat_id=None):
    clear_game_timer(job_queue, game_key)

    if chat_id is not None:
        job_queue.run_once(
            send_timeout_warning,
            when=480,
            chat_id=chat_id,
            data=game_key,
            name=f"warn_{game_key}"
        )
    job_queue.run_once(
        expire_game,
        when=600,
        chat_id=chat_id,
        data=game_key,
        name=f"expire_{game_key}"
    )

def clear_game_timer(job_queue, game_key):
    for job_name in [f"warn_{game_key}", f"expire_{game_key}"]:
        current_jobs = job_queue.get_jobs_by_name(job_name)
        for job in current_jobs:
            job.schedule_removal()

# -------------------------------------------------------------------
# Command, Inline & Callback Handlers
# -------------------------------------------------------------------
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    record_interaction(update.effective_user, update.effective_chat, "/start", context.job_queue)
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("📢 Updates", url="https://t.me/souldumpp")]
    ])
    await update.message.reply_text(
        "🔤 <b>Welcome to Hangman!</b>\n\n"
        "• Use /hangman to start a game in DMs or groups\n"
        "• Use /endhangman to stop the current game\n"
        "• Use /leaderboard to view chat & global rankings\n"
        "• Type <code>@hanngmannbot</code> in any chat to play inline!"
        f"{PROMO_FOOTER}",
        reply_markup=keyboard,
        parse_mode="HTML",
        link_preview_options=NO_LINK_PREVIEW,
    )

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    record_interaction(update.effective_user, update.effective_chat, "/help", context.job_queue)
    await update.message.reply_text(
        "📖 <b>How to Play Hangman</b>\n\n"
        "• /hangman — Start a new 7-life Hangman game\n"
        "• /endhangman — End the active game and reveal the word\n"
        "• /leaderboard — View Today / Week / All-Time leaderboards\n"
        "• Inline Mode — Type <code>@hanngmannbot</code> in any chat\n\n"
        "🏆 Solve a word to earn <b>3 pts × lives left</b> (up to <b>21 pts</b>)!"
        f"{PROMO_FOOTER}",
        parse_mode="HTML",
        link_preview_options=NO_LINK_PREVIEW,
    )

async def inline_query_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    record_interaction(update.inline_query.from_user, None, "inline_query", context.job_queue, is_inline=True)
    result = InlineQueryResultArticle(
        id=str(uuid.uuid4()),
        title="🎮 Play Hangman",
        description="Start a new Hangman game in this chat",
        input_message_content=InputTextMessageContent(
            "🔤 <b>Hangman</b>\n\nTap any letter below to start!\n\n❤️ 7 lives left",
            parse_mode="HTML",
        ),
        reply_markup=get_keyboard(set(), prefix="start_"),
    )
    await update.inline_query.answer([result], cache_time=0, is_personal=True)

async def _launch_chat_game(chat, target_message, context: ContextTypes.DEFAULT_TYPE, edit_existing=False):
    chat_id = chat.id
    game_key = f"chat:{chat_id}"

    if game_key in active_games:
        msg_text = "A game is already in progress! Use /endhangman to stop it first."
        if edit_existing:
            return False, msg_text
        await target_message.reply_text(msg_text)
        return False, None

    word, definition, synonyms = await get_word_from_pool()

    active_games[game_key] = {
        "is_inline": False,
        "chat_id": chat_id,
        "chat_title": chat.title,
        "word": word,
        "definition": definition,
        "synonyms": synonyms,
        "guessed": set(),
        "wrong": [],
        "lives": 7,
    }

    reset_game_timer(context.job_queue, game_key, chat_id=chat_id)

    game = active_games[game_key]
    display = render_word(game["word"], game["guessed"])
    text = f"🔤 <b>Hangman</b>\n\n<code>{display}</code>\n\n❤️ {game['lives']} lives left"
    kb = get_keyboard(game["guessed"])

    if edit_existing:
        msg = await target_message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    else:
        msg = await target_message.reply_text(text, reply_markup=kb, parse_mode="HTML")
    active_games[game_key]["message_id"] = msg.message_id
    return True, None

async def start_hangman(update: Update, context: ContextTypes.DEFAULT_TYPE):
    record_interaction(update.effective_user, update.effective_chat, "/hangman", context.job_queue)
    await _launch_chat_game(update.effective_chat, update.message, context, edit_existing=False)

async def end_hangman(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    game_key = f"chat:{chat_id}"
    user = update.effective_user
    record_interaction(user, update.effective_chat, "/endhangman", context.job_queue)

    if game_key not in active_games:
        await update.message.reply_text("No game is currently in progress.")
        return

    word = active_games[game_key]["word"]
    definition = active_games[game_key]["definition"]
    synonyms = active_games[game_key]["synonyms"]
    last_msg_id = active_games[game_key].get("message_id")
    
    clear_game_timer(context.job_queue, game_key)
    del active_games[game_key]

    if last_msg_id:
        try:
            await context.bot.edit_message_reply_markup(chat_id=chat_id, message_id=last_msg_id, reply_markup=None)
        except Exception:
            pass

    info_block = format_word_details(definition, synonyms)
    await update.message.reply_text(
        f"💀 Game ended by <b>{html.escape(user.first_name)}</b>. The word was <b>{word}</b>.{info_block}\n\nUse /hangman to start a new game.",
        parse_mode="HTML"
    )

async def leaderboard_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    record_interaction(update.effective_user, chat, "/leaderboard", context.job_queue)
    is_private = chat.type == "private"
    default_scope = "global" if is_private else "chat"
    text, markup = build_leaderboard_view(chat.id, chat.title, is_private, scope=default_scope, timeframe="all")
    await update.message.reply_text(
        text, reply_markup=markup, parse_mode="HTML", link_preview_options=NO_LINK_PREVIEW
    )

async def handle_leaderboard_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    chat = query.message.chat

    if query.data == "lb_newgame":
        record_interaction(query.from_user, chat, "lb_newgame", context.job_queue)
        started, err_msg = await _launch_chat_game(chat, query.message, context, edit_existing=True)
        if not started and err_msg:
            await query.answer(err_msg, show_alert=True)
        else:
            await query.answer()
        return

    parts = query.data.split("_")
    if len(parts) != 3:
        await query.answer()
        return

    _, scope, timeframe = parts
    is_private = chat.type == "private"
    text, markup = build_leaderboard_view(chat.id, chat.title, is_private, scope=scope, timeframe=timeframe)
    try:
        await query.edit_message_text(
            text, reply_markup=markup, parse_mode="HTML", link_preview_options=NO_LINK_PREVIEW
        )
    except BadRequest as e:
        if "Message is not modified" not in str(e):
            raise
    await query.answer()

async def handle_guess(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    if query.data == "ignore":
        await query.answer()
        return

    is_inline = query.inline_message_id is not None
    chat_id = None if is_inline else query.message.chat_id
    chat_obj = None if is_inline else query.message.chat
    game_key = f"inline:{query.inline_message_id}" if is_inline else f"chat:{chat_id}"
    user = query.from_user

    if query.data.startswith("start_") and is_inline:
        if game_key not in active_games:
            record_interaction(user, None, "inline_launch", context.job_queue, is_inline=True)
            word, definition, synonyms = await get_word_from_pool()
            if game_key not in active_games:
                active_games[game_key] = {
                    "is_inline": True,
                    "inline_message_id": query.inline_message_id,
                    "word": word,
                    "definition": definition,
                    "synonyms": synonyms,
                    "guessed": set(),
                    "wrong": [],
                    "lives": 7,
                }
    elif game_key not in active_games:
        alert_text = (
            "⚠️ This game has expired or ended. Type @hanngmannbot to start a new one!"
            if is_inline
            else "⚠️ No active game. Use /hangman to start a new one!"
        )
        await query.answer(alert_text, show_alert=True)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    await query.answer()
    reset_game_timer(context.job_queue, game_key, chat_id=chat_id)

    game = active_games[game_key]
    letter = query.data.split("_", 1)[1]

    if letter in game["guessed"] or letter in game["wrong"]:
        return

    if letter in game["word"]:
        game["guessed"].add(letter)
    else:
        game["wrong"].append(letter)
        game["lives"] -= 1

    word_display = render_word(game["word"], game["guessed"])
    wrong_str = " ".join(game["wrong"]) if game["wrong"] else "None"

    # Win Condition
    if set(game["word"]).issubset(game["guessed"]):
        clear_game_timer(context.job_queue, game_key)
        word = game["word"]
        definition = game["definition"]
        synonyms = game["synonyms"]
        chat_title = game.get("chat_title")
        points_earned = max(1, game["lives"]) * 3
        del active_games[game_key]

        record_win_score(user, chat_id=chat_id, chat_title=chat_title, job_queue=context.job_queue, pts=points_earned)
        record_interaction(user, chat_obj, f"game_win ({word})", context.job_queue, is_inline=is_inline)

        info_block = format_word_details(definition, synonyms)
        await query.edit_message_text(
            f"🎯 <b>{html.escape(user.first_name)}</b> solved it — the word was <b>{word}</b>!{info_block}{PROMO_FOOTER}",
            reply_markup=None,
            parse_mode="HTML",
            link_preview_options=NO_LINK_PREVIEW,
        )
        return

    # Loss Condition
    if game["lives"] <= 0:
        clear_game_timer(context.job_queue, game_key)
        target_word = game["word"]
        definition = game["definition"]
        synonyms = game["synonyms"]
        del active_games[game_key]

        record_interaction(user, chat_obj, f"game_loss ({target_word})", context.job_queue, is_inline=is_inline)

        info_block = format_word_details(definition, synonyms)
        await query.edit_message_text(
            f"💀 Out of lives! The word was <b>{target_word}</b>.{info_block}{PROMO_FOOTER}",
            reply_markup=None,
            parse_mode="HTML",
            link_preview_options=NO_LINK_PREVIEW,
        )
        return

    # Normal state update (keep active game board clean)
    text = (
        f"🔤 <b>Hangman</b>\n\n<code>{word_display}</code>\n\n❤️ {game['lives']} lives left\n✖️ Wrong: {wrong_str}"
    )
    await query.edit_message_text(
        text,
        reply_markup=get_keyboard(game["guessed"].union(set(game["wrong"]))),
        parse_mode="HTML",
    )

# -------------------------------------------------------------------
# Hidden Admin-Only Commands (DM Only)
# -------------------------------------------------------------------
async def broadcast_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_dm(update):
        return

    msg = update.message
    reply = msg.reply_to_message
    broadcast_text = " ".join(context.args).strip() if context.args else ""

    if not reply and not broadcast_text:
        await msg.reply_text("Usage: Reply to any message with /broadcast, or send /broadcast <text>.")
        return

    target_ids = set()
    for uid in list(bot_data["users"].keys()):
        target_ids.add((int(uid), "users"))
    for gid in list(bot_data["groups"].keys()):
        if int(gid) != DUMP_CHANNEL_ID:
            target_ids.add((int(gid), "groups"))

    sent = 0
    failed = 0
    seen_ids = set()

    for chat_id, bucket_key in target_ids:
        if chat_id in seen_ids:
            continue
        seen_ids.add(chat_id)
        try:
            if reply:
                await context.bot.copy_message(
                    chat_id=chat_id,
                    from_chat_id=update.effective_chat.id,
                    message_id=reply.message_id,
                )
            else:
                try:
                    await context.bot.send_message(chat_id=chat_id, text=broadcast_text, parse_mode="HTML")
                except BadRequest:
                    await context.bot.send_message(chat_id=chat_id, text=broadcast_text)
            sent += 1
        except (Forbidden, BadRequest) as e:
            err = str(e).lower()
            if isinstance(e, Forbidden) or "chat not found" in err or "deactivated" in err or "kicked" in err:
                bot_data[bucket_key].pop(str(chat_id), None)
            failed += 1
        except Exception as e:
            logging.warning(f"Broadcast error for {chat_id}: {e}")
            failed += 1
        await asyncio.sleep(0.05)

    schedule_cloud_backup(context.job_queue)
    await msg.reply_text(f"📢 Broadcast complete.\nSent: {sent} | Failed/Pruned: {failed}")

async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_dm(update):
        return

    today = ist_day_key()
    total_users = len(bot_data["users"])
    total_groups = len(bot_data["groups"])
    total_words = sum(v.get("words", 0) for v in bot_data["scores"]["global"]["all"].values())
    today_words = sum(
        v.get("words", 0) for v in bot_data["scores"]["global"]["daily"].get(today, {}).values()
    )
    today_events = sum(1 for entry in bot_data["logs"] if entry.get("day") == today)

    recent_logs = bot_data["logs"][-12:][::-1]
    log_lines = []
    for entry in recent_logs:
        uname = entry.get("username") or str(entry.get("user_id"))
        who = f"{html.escape(entry.get('name', 'Unknown'))} ({html.escape(uname)})"
        where = html.escape(entry.get("chat_label", "Unknown"))
        act = html.escape(entry.get("action", ""))
        ts = entry.get("ts", "")
        log_lines.append(f"• <code>{ts}</code> | {who} | <b>{act}</b> | {where}")

    logs_block = "\n".join(log_lines) if log_lines else "No logs recorded yet."
    text = (
        f"📊 <b>Bot Stats</b> ({ist_timestamp()})\n\n"
        f"👥 Total Groups: <b>{total_groups}</b>\n"
        f"👤 Total DMs/Users: <b>{total_users}</b>\n"
        f"🧩 Total Words Solved: <b>{total_words}</b>\n"
        f"📅 Today (IST): <b>{today_words}</b> solved | <b>{today_events}</b> events\n\n"
        f"📝 <b>Recent Activity (Latest {len(recent_logs)}):</b>\n{logs_block}"
    )
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("📥 Get hangman_data.json", callback_data="admin_get_json")]])
    await update.message.reply_text(text, reply_markup=kb, parse_mode="HTML")

async def handle_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin_dm(update):
        await query.answer()
        return
    await query.answer()
    save_local_data()
    payload = json.dumps(bot_data, ensure_ascii=False, indent=2).encode("utf-8")
    bio = BytesIO(payload)
    bio.name = DATA_FILE
    await context.bot.send_document(chat_id=ADMIN_ID, document=bio, caption=f"📦 {DATA_FILE} ({ist_timestamp()})")

async def backup_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_dm(update):
        return
    try:
        msg = await upload_cloud_backup(context.bot)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("📥 Get hanngmannbot_backup.json", callback_data="admin_get_json")]])
        await update.message.reply_text(
            f"✅ Backup uploaded to dump channel.\n"
            f"• Version: <b>v{bot_data['backup_meta']['seq']}</b> (msg ID: <code>{msg.message_id}</code>)\n"
            f"• Users: <b>{len(bot_data['users'])}</b> | Groups: <b>{len(bot_data['groups'])}</b> | Logs: <b>{len(bot_data['logs'])}</b>",
            reply_markup=kb,
            parse_mode="HTML",
        )
    except Exception as e:
        await update.message.reply_text(f"❌ Backup failed: {e}")

async def restore_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_dm(update):
        return
    global bot_data
    msg = update.message
    reply = msg.reply_to_message

    try:
        if reply and reply.document:
            restored = await download_backup_from_message(context.bot, reply)
            if restored:
                bot_data = restored
                save_local_data()
                await msg.reply_text(
                    f"✅ Restored from attached JSON! Users: {len(bot_data['users'])}, Groups: {len(bot_data['groups'])}."
                )
                return
            await msg.reply_text("❌ Attached file is not a valid backup JSON.")
            return

        arg_msg_id = int(context.args[0]) if context.args and context.args[0].isdigit() else None
        ok = await restore_from_dump_channel(context.bot, msg_id=arg_msg_id)
        if ok:
            await msg.reply_text(
                f"✅ Restored from dump channel! Users: {len(bot_data['users'])}, Groups: {len(bot_data['groups'])}."
            )
        elif load_local_data():
            await msg.reply_text("ℹ️ No cloud backup found; reloaded local hangman_data.json.")
        else:
            await msg.reply_text("❌ No backup found in dump channel or local disk.")
    except Exception as e:
        await msg.reply_text(f"❌ Restore failed: {e}")

# -------------------------------------------------------------------
# Main Execution
# -------------------------------------------------------------------
async def post_init(application):
    load_local_data()
    try:
        await restore_from_dump_channel(application.bot)
    except Exception as e:
        logging.warning(f"Startup cloud restore skipped: {e}")
    asyncio.create_task(refill_word_pool())

if __name__ == "__main__":
    if not TOKEN:
        raise ValueError("BOT_TOKEN is missing! Please check your .env file.")

    app = ApplicationBuilder().token(TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("hangman", start_hangman))
    app.add_handler(CommandHandler("endhangman", end_hangman))
    app.add_handler(CommandHandler("leaderboard", leaderboard_command))
    app.add_handler(CommandHandler("broadcast", broadcast_command))
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(CommandHandler("backup", backup_command))
    app.add_handler(CommandHandler("restore", restore_command))
    app.add_handler(InlineQueryHandler(inline_query_handler))
    app.add_handler(CallbackQueryHandler(handle_leaderboard_callback, pattern="^lb_"))
    app.add_handler(CallbackQueryHandler(handle_admin_callback, pattern="^admin_get_json$"))
    app.add_handler(CallbackQueryHandler(handle_guess, pattern="^(guess_|start_|ignore)"))

    print("Bot is up and running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)