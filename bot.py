import os
import asyncio
import io
import json
import logging
import re
import time
import zipfile
import secrets
import unicodedata
import contextvars
from datetime import datetime, timezone, timedelta
from functools import partial
from html import escape as html_escape, unescape as html_unescape
from aiohttp import web

from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup,
    ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
)
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import (
    Application, ApplicationHandlerStop, CommandHandler, MessageHandler,
    CallbackQueryHandler, ContextTypes, ConversationHandler, ExtBot, TypeHandler, filters
)
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.utils import get_peer_id
from telethon.errors import (
    SessionPasswordNeededError, PhoneCodeInvalidError,
    PhoneCodeExpiredError, FloodWaitError,
    AuthKeyUnregisteredError, AuthKeyInvalidError,
    UserAlreadyParticipantError, SendCodeUnavailableError,
    PhoneNumberInvalidError, PhoneNumberBannedError
)
from telethon.tl.functions.auth import ResendCodeRequest, CancelCodeRequest
from telethon.tl.functions.channels import JoinChannelRequest, GetFullChannelRequest
from telethon.tl.functions.messages import (
    CheckChatInviteRequest, ImportChatInviteRequest, GetFullChatRequest, SendReactionRequest
)
from telethon.tl.functions.phone import (
    LeaveGroupCallRequest, EditGroupCallParticipantRequest
)
from telethon.tl.types import (
    InputPeerSelf, UpdateGroupCallParticipants,
    Channel, Chat as TelegramChat, ReactionEmoji, PeerChannel, PeerChat
)

from pytgcalls import PyTgCalls
from pytgcalls.types import GroupCallConfig
from pytgcalls.exceptions import (
    NoActiveGroupCall, NotInCallError, MTProtoClientNotConnected
)


# ── Styled Inline Button (Bot API 9.4+) ──────────────────────────────────────
class Btn(InlineKeyboardButton):
    """InlineKeyboardButton with style & icon_custom_emoji_id support (Bot API 9.4+)."""
    def __init__(self, *args, style: str = "", icon_custom_emoji_id: str = "", **kwargs):
        super().__init__(*args, **kwargs)
        self._style = style
        self._icon_custom_emoji_id = icon_custom_emoji_id

    def to_dict(self, *args, **kwargs):
        d = super().to_dict(*args, **kwargs)
        if getattr(self, "_style", ""):
            d["style"] = self._style
        if getattr(self, "_icon_custom_emoji_id", ""):
            d["icon_custom_emoji_id"] = str(self._icon_custom_emoji_id)
        return d


# ── Styled Reply Keyboard Button (Bot API 9.4+) ──────────────────────────────
class SBtn(KeyboardButton):
    """KeyboardButton with style & icon_custom_emoji_id support (Bot API 9.4+)."""
    def __init__(self, *args, style: str = "", icon_custom_emoji_id: str = "", **kwargs):
        super().__init__(*args, **kwargs)
        self._style = style
        self._icon_custom_emoji_id = icon_custom_emoji_id

    def to_dict(self, *args, **kwargs):
        d = super().to_dict(*args, **kwargs)
        if getattr(self, "_style", ""):
            d["style"] = self._style
        if getattr(self, "_icon_custom_emoji_id", ""):
            d["icon_custom_emoji_id"] = str(self._icon_custom_emoji_id)
        return d


logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO
)

# ─── CONFIG ───────────────────────────────────────────────────────────────────
def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


def _env_int(name: str, default: int = 0) -> int:
    try:
        return int(_env(name, str(default)) or default)
    except ValueError:
        return default


def _parse_ids(raw: str) -> list:
    out = []
    for part in re.split(r"[,\s;]+", raw or ""):
        part = part.strip()
        if part.lstrip("-").isdigit():
            out.append(int(part))
    return out


BOT_TOKEN   = _env("BOT_TOKEN")
OWNER_LIST  = _parse_ids(_env("OWNER_ID"))
OWNER_IDS   = set(OWNER_LIST)
OWNER_ID    = OWNER_LIST[0] if OWNER_LIST else 0
API_ID      = _env_int("API_ID")
API_HASH    = _env("API_HASH")
DEV_CONTACT = _env("DEV_CONTACT")

# Fail early with a clear message instead of crashing later in Telegram clients.
_missing = [name for name, value in {
    "BOT_TOKEN": BOT_TOKEN,
    "OWNER_ID": OWNER_ID,
    "API_ID": API_ID,
    "API_HASH": API_HASH,
}.items() if not value]
if _missing:
    raise RuntimeError(
        "Missing required environment variable(s): " + ", ".join(_missing)
    )

DATA_DIR = _env("DATA_DIR") or _env("RAILWAY_VOLUME_MOUNT_PATH") or "."
os.makedirs(DATA_DIR, exist_ok=True)


def dpath(name: str) -> str:
    return os.path.join(DATA_DIR, name)


ACCOUNTS_FILE      = dpath("accounts.json")
ADMIN_FILE         = dpath("admins.json")
USERS_FILE         = dpath("users.json")
KEYS_FILE          = dpath("keys.json")
SETTINGS_FILE      = dpath("settings.json")
ACTIVITY_FILE      = dpath("activity.json")
PORT               = _env_int("PORT", 8080)
KEEPALIVE_INTERVAL = float(_env("KEEPALIVE_INTERVAL", "4") or 4)

BD_TZ = timezone(timedelta(hours=6))

# ─── STATES ───────────────────────────────────────────────────────────────────
(
    MAIN_MENU,
    WAIT_PHONE,
    WAIT_CODE,
    WAIT_2FA,
    WAIT_LINK,
    WAIT_COUNT,
    WAIT_IMPORT,
    WAIT_CH_LINK,
    WAIT_CH_COUNT,
    WAIT_ADMIN_ID,
) = range(10)

# ─── BUTTON LABELS ────────────────────────────────────────────────────────────
ALL_MENU_KEYWORDS = (
    "JOIN LIVE",
    "JOIN CH/GRP",
    "ADD ACCOUNT",
    "ALL ACCOUNT",
    "LEAVE LIVE",
    "SEND REACT",
    "DASHBOARD",
    "ACCESS KEY",
    "ADMIN PANEL",
    "BOT IMPORT",
    "BOT EXPORT",
)


def _norm(text: str) -> str:
    """Normalise 𝗕𝗢𝗟𝗗 unicode button labels back to plain upper-case ASCII."""
    return unicodedata.normalize("NFKC", text or "").upper()


def is_menu_button(text: str) -> bool:
    t = _norm(text)
    return any(k in t for k in ALL_MENU_KEYWORDS)


# ─── STORAGE ──────────────────────────────────────────────────────────────────
def _read_json(path: str, default):
    try:
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        logging.error(f"[STORAGE] cannot read {path}: {e}")
        try:
            os.replace(path, path + ".corrupt")
        except Exception:
            pass
    return default


def _write_json(path: str, data) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def load_accounts():
    data = _read_json(ACCOUNTS_FILE, {})
    return data if isinstance(data, dict) else {}


def save_accounts(data):
    _write_json(ACCOUNTS_FILE, data)


def load_admins():
    data = _read_json(ADMIN_FILE, [])
    try:
        return set(int(x) for x in data)
    except Exception:
        return set()


def save_admins(ids):
    _write_json(ADMIN_FILE, sorted(ids))


admins = load_admins()

DEFAULT_SETTINGS = {
    "approval_required": True,   # /start sends a request to the admins first
    "maintenance": False,        # users see "server work in progress"
    "maintenance_text": "",
    "welcome_text": "",          # empty = default welcome message
    "contact": "",               # support username (falls back to DEV_CONTACT)
    "default_limit": 0,          # shared mode: max accounts per join (0 = unlimited)
    "max_user_accounts": 10,     # personal mode: max accounts a user may add (0 = unlimited)
    "notify_admins": True,       # notify admins about new requests
}

USERS: dict = _read_json(USERS_FILE, {})
KEYS: dict = _read_json(KEYS_FILE, {})
SETTINGS: dict = {**DEFAULT_SETTINGS, **_read_json(SETTINGS_FILE, {})}
ACTIVITY: list = _read_json(ACTIVITY_FILE, [])
for _name, _typ in (("USERS", dict), ("KEYS", dict), ("ACTIVITY", list)):
    if not isinstance(globals()[_name], _typ):
        globals()[_name] = _typ()


def save_users():
    _write_json(USERS_FILE, USERS)


def save_keys():
    _write_json(KEYS_FILE, KEYS)


def save_settings():
    _write_json(SETTINGS_FILE, SETTINGS)


def log_event(text: str, uid: int = 0):
    ACTIVITY.append({"t": int(time.time()), "e": text, "u": uid})
    del ACTIVITY[:-200]
    try:
        _write_json(ACTIVITY_FILE, ACTIVITY)
    except Exception as e:
        logging.warning(f"[ACTIVITY] {e}")


def parse_import_data(data):
    """Normalize exported accounts data to {phone: {name, session}}."""
    entries = {}
    invalid = 0
    items = []
    if isinstance(data, dict):
        if "session" in data and "phone" in data:
            items = [(data.get("phone"), data)]
        else:
            items = list(data.items())
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and "phone" in item:
                items.append((item.get("phone"), item))
            else:
                invalid += 1
    else:
        raise ValueError("File format not recognized")

    for phone_raw, info in items:
        if not isinstance(info, dict):
            invalid += 1
            continue
        session = str(info.get("session") or "").strip()
        phone = str(phone_raw or info.get("phone") or "").strip().replace(" ", "")
        if not phone or len(session) < 20:
            invalid += 1
            continue
        name = str(info.get("name") or phone).strip()
        entries[phone] = {"name": name, "session": session}
    return entries, invalid



pending_clients = {}
active_clients  = {}
live_sessions   = {}
live_handlers   = {}
call_engines    = {}
watchdog_tasks  = {}
live_state      = {}


# ─── PREMIUM / CUSTOM EMOJI IDS (Bot API 9.4+ / Telegram Premium) ────────────
# You normally do NOT need to edit this file for emoji:
#   Admin Panel -> Emoji Manager lets you set every emoji from inside the bot.
# If you prefer the code route, paste a Custom Emoji ID between the quotes below.
#   * get an ID:  send  /emojiid  followed by a Premium emoji  (or reply to one)
#   * example:    "join_live": "5368324170671202286",
#   * empty ("") = normal emoji
# The bot owner needs Telegram Premium (or the bot needs Fragment usernames).
CUSTOM_EMOJI_IDS = {
    # -- main menu (reply keyboard) --
    "join_live":      "",   # JOIN LIVE
    "join_ch":        "",   # JOIN CH/GRP
    "add_account":    "",   # ADD ACCOUNT
    "all_account":    "",   # ALL ACCOUNT
    "leave_live":     "",   # LEAVE LIVE
    "send_react":     "",   # SEND REACT
    "dashboard":      "",   # DASHBOARD
    "access_key":     "",   # ACCESS KEY
    "admin_panel":    "",   # ADMIN PANEL
    "bot_import":     "",   # BOT IMPORT
    "bot_export":     "",   # BOT EXPORT

    # -- access / add account / live card --
    "enter_key":      "",   # ENTER ACCESS KEY
    "switch_access":  "",   # SWITCH ACCESS
    "add_session":    "",   # ADD BY SESSION STRING
    "add_phone":      "",   # ADD BY PHONE NUMBER
    "add_qr":         "",   # ADD BY QR LOGIN
    "add_import":     "",   # IMPORT FILE
    "export":         "",   # EXPORT
    "hand_raise":     "",   # HAND RAISE ALL

    # -- dashboard --
    "fleet":          "",   # FLEET
    "voice_ops":      "",   # VOICE OPS
    "health":         "",   # HEALTH
    "activity":       "",   # ACTIVITY
    "alerts":         "",   # ALERTS
    "live_monitor":   "",   # LIVE MONITOR
    "refresh":        "",   # REFRESH

    # -- emoji used inside message text (<tg-emoji>) --
    "bolt":           "",
    "cam":            "",
    "ok":             "",
    "party":          "",
    "key":            "",
    "crown":          "",
    "shield":         "",
    "lock":           "",

    # -- admin panel --
    "gen_key":        "",
    "all_keys":       "",
    "pending":        "",
    "all_users":      "",
    "blocked":        "",
    "find_user":      "",
    "broadcast":      "",
    "stats":          "",
    "settings":       "",
    "live_sessions":  "",
    "backup":         "",
    "cleanup":        "",
    "close":          "",
    "admins":         "",
    "back":           "",
    "next":           "",
    "prev":           "",
    "approve":        "",
    "reject":         "",
    "block":          "",
    "unblock":        "",
    "revoke":         "",
    "profile":        "",
    "shared":         "",
    "limit":          "",
    "message":        "",
    "delete":         "",
    "edit":           "",
    "toggle_on":      "",
    "toggle_off":     "",
    "generate":       "",
    "request_access": "",
    "send":           "",
    "note":           "",
    "emoji_mgr":      "",
    "quick_key":      "",
    "user_accounts":  "",
    "top_users":      "",
    "server_info":    "",
    "users_csv":      "",
    "approve_all":    "",
    "free_mem":       "",
    "clear_inc":      "",

    # -- generic buttons --
    "resend":         "",
    "cancel":         "",
    "remove":         "",
    "confirm":        "",
}

# Railway Variables also work: EMOJI_JOIN_LIVE, EMOJI_ADMIN_PANEL ... (override the code values)
for _k in list(CUSTOM_EMOJI_IDS):
    _v = _env("EMOJI_" + _k.upper())
    if _v:
        CUSTOM_EMOJI_IDS[_k] = _v

# -- IDs set from inside the bot (Admin Panel -> Emoji Manager) are stored here --
CODE_EMOJI_DEFAULTS = dict(CUSTOM_EMOJI_IDS)
EMOJI_FILE = dpath("emoji.json")
_emoji_state = _read_json(EMOJI_FILE, {})
if not isinstance(_emoji_state, dict):
    _emoji_state = {}
SLOT_OVERRIDES: dict = dict(_emoji_state.get("slots") or {})
EMOJI_MAP: dict = dict(_emoji_state.get("map") or {})
PREMIUM_ENABLED = bool(_emoji_state.get("enabled", True))
for _k, _v in SLOT_OVERRIDES.items():
    if _k in CUSTOM_EMOJI_IDS:
        CUSTOM_EMOJI_IDS[_k] = _v


def save_emoji():
    _write_json(EMOJI_FILE, {"enabled": PREMIUM_ENABLED, "slots": SLOT_OVERRIDES, "map": EMOJI_MAP})


def _ekey(e: str) -> str:
    return (e or "").replace("\ufe0f", "")


FALLBACK_EMOJI = {
    "join_live": "🎧", "join_ch": "🚀", "add_account": "➕", "all_account": "🗄️",
    "leave_live": "🔌", "send_react": "✨", "dashboard": "🛰️", "access_key": "🔑",
    "admin_panel": "👑", "bot_import": "📥", "bot_export": "📤",
    "enter_key": "🗝️", "switch_access": "🔀", "add_session": "🔐", "add_phone": "📱",
    "add_qr": "📷", "add_import": "📥", "export": "📤", "hand_raise": "✋",
    "fleet": "📡", "voice_ops": "🎙️", "health": "💚", "activity": "📜", "alerts": "🔔",
    "live_monitor": "📺", "refresh": "🔄",
    "gen_key": "🔑", "all_keys": "🗝️", "pending": "⏳", "all_users": "👥", "blocked": "🚫",
    "find_user": "🔎", "broadcast": "📢", "stats": "📊", "settings": "⚙️",
    "live_sessions": "🟢", "backup": "💾", "cleanup": "🧹", "close": "✖️",
    "admins": "🛡️", "back": "⬅️", "next": "➡️", "prev": "⬅️",
    "approve": "✅", "reject": "❌", "block": "🚫", "unblock": "♻️", "revoke": "⛔",
    "profile": "👤", "shared": "🔓", "limit": "📊", "message": "✉️", "delete": "🗑️",
    "edit": "✏️", "toggle_on": "🟢", "toggle_off": "🔴", "generate": "✅",
    "request_access": "📝", "send": "📤", "note": "📝", "emoji_mgr": "💎",
    "quick_key": "⚡", "user_accounts": "📱", "top_users": "🏆", "server_info": "🖥️",
    "users_csv": "🧾", "approve_all": "☑️", "free_mem": "🧹", "clear_inc": "🗑️",
    "resend": "🔄", "cancel": "❌", "remove": "🗑️", "confirm": "✅",
    "bolt": "⚡", "cam": "🎥", "ok": "✅", "party": "🎉", "key": "🔑",
    "crown": "👑", "shield": "🛡️", "lock": "🔐",
}


def slot_id(key: str) -> str:
    """Premium ID for a slot: its own ID first, otherwise the map ID of its normal emoji."""
    if not PREMIUM_ENABLED:
        return ""
    eid = CUSTOM_EMOJI_IDS.get(key, "")
    if eid:
        return eid
    return EMOJI_MAP.get(_ekey(FALLBACK_EMOJI.get(key, "")), "")


def bold_text(s: str) -> str:
    """Make button text 𝗕𝗢𝗟𝗗 (Telegram buttons cannot be formatted, so Unicode bold is used)."""
    out = []
    for ch in s:
        if "A" <= ch <= "Z":
            out.append(chr(0x1D5D4 + ord(ch) - 65))
        elif "a" <= ch <= "z":
            out.append(chr(0x1D5EE + ord(ch) - 97))
        elif "0" <= ch <= "9":
            out.append(chr(0x1D7EC + ord(ch) - 48))
        else:
            out.append(ch)
    return "".join(out)


EMOJI_RE = re.compile(
    "(?:[\U0001F1E6-\U0001F1FF]{2}|"
    "[\u00A9\u00AE\u203C\u2049\u2122\u2139\u231A\u231B\u2328\u23CF\u23E9-\u23F3\u23F8-\u23FA"
    "\u24C2\u25B6\u25C0\u2600-\u27BF\u2934\u2935\u2B05-\u2B07\u2B1B\u2B1C\u2B50\u2B55"
    "\u3030\u303D\u3297\u3299\U0001F000-\U0001FAFF][\U0001F3FB-\U0001F3FF]?)"
    "\uFE0F?(?:\u200D[\u2600-\u27BF\u2640\u2642\U0001F000-\U0001FAFF]\uFE0F?)*"
)
_TAG_RE = re.compile(r"(<[^>]*>)")
_TAGNAME_RE = re.compile(r"</?\s*([A-Za-z0-9-]+)")


def premium_html(text: str, plain: bool = False) -> str:
    """Make every message BOLD and swap mapped emoji for Premium emoji.
    plain=True escapes the text first (for messages sent without a parse_mode)."""
    if plain:
        text = html_escape(text, quote=False)
    out, stack = [], []
    for tok in _TAG_RE.split(text):
        if not tok:
            continue
        if len(tok) > 1 and tok[0] == "<" and tok.endswith(">") and (tok[1].isalpha() or tok[1] == "/"):
            m = _TAGNAME_RE.match(tok)
            name = m.group(1).lower() if m else ""
            if tok.startswith("</"):
                for i in range(len(stack) - 1, -1, -1):
                    if stack[i] == name:
                        del stack[i:]
                        break
            elif not tok.endswith("/>"):
                stack.append(name)
            out.append(tok)
            continue
        if any(t in stack for t in ("pre", "code", "tg-emoji")):
            out.append(tok)
            continue
        bold_ctx = any(t in stack for t in ("b", "strong"))
        use_map = PREMIUM_ENABLED and EMOJI_MAP
        run = []

        def flush():
            s = "".join(run)
            run.clear()
            if not s:
                return
            out.append(s if (bold_ctx or not s.strip()) else f"<b>{s}</b>")

        pos = 0
        for m in EMOJI_RE.finditer(tok):
            eid = EMOJI_MAP.get(_ekey(m.group(0))) if use_map else None
            if not eid:
                continue
            run.append(tok[pos:m.start()])
            flush()
            out.append(f'<tg-emoji emoji-id="{eid}">{m.group(0)}</tg-emoji>')
            pos = m.end()
        run.append(tok[pos:])
        flush()
    return "".join(out)


class PremiumBot(ExtBot):
    """Sends every message / edit / caption as BOLD + Premium emoji.
    If the transform fails for any reason the original text is sent - the bot never stops."""

    _PREMIUM_ENDPOINTS = {
        "sendMessage": "text", "editMessageText": "text",
        "sendDocument": "caption", "sendPhoto": "caption", "sendVideo": "caption",
        "sendAudio": "caption", "editMessageCaption": "caption",
    }

    async def _post(self, endpoint, data=None, *args, **kwargs):
        try:
            field = self._PREMIUM_ENDPOINTS.get(endpoint)
            if field and data:
                txt = data.get(field)
                if isinstance(txt, str) and txt and not data.get("entities") and not data.get("caption_entities"):
                    pm = data.get("parse_mode")
                    pm = getattr(pm, "value", pm)
                    if pm in (None, "", "HTML"):
                        data[field] = premium_html(txt, plain=pm in (None, ""))
                        data["parse_mode"] = "HTML"
        except Exception:
            logging.exception("[PREMIUM_BOT] transform failed — sending original")
        return await super()._post(endpoint, data, *args, **kwargs)



def ce(key: str, fallback: str) -> str:
    """Return <tg-emoji> HTML if custom emoji ID is configured, else fallback emoji."""
    eid = CUSTOM_EMOJI_IDS.get(key, "") if PREMIUM_ENABLED else ""
    if eid:
        return f'<tg-emoji emoji-id="{eid}">{fallback}</tg-emoji>'
    return fallback


def _icon(key: str, text: str):
    """(label, icon_id): when a Premium emoji exists the label carries no extra emoji."""
    eid = slot_id(key)
    if eid:
        return bold_text(text), eid
    fb = FALLBACK_EMOJI.get(key, "")
    return (f"{fb} {bold_text(text)}" if fb else bold_text(text)), ""


def ib(key: str, text: str, callback_data: str = None, style: str = "", url: str = None) -> "Btn":
    """Inline button with Premium emoji support."""
    label, eid = _icon(key, text)
    kw = {"url": url} if url else {"callback_data": callback_data}
    return Btn(label, style=style, icon_custom_emoji_id=eid, **kw)


def kbtn(key: str, text: str, style: str = "danger") -> SBtn:
    """Reply-keyboard button with Premium emoji support."""
    label, eid = _icon(key, text)
    return SBtn(label, style=style, icon_custom_emoji_id=eid)


# ─── KEYBOARDS & HELPERS ──────────────────────────────────────────────────────
def admin_kb():
    """Reply keyboard for owners / admins."""
    return ReplyKeyboardMarkup(
        [
            [kbtn("join_live", "JOIN LIVE"),    kbtn("join_ch", "JOIN CH/GRP")],
            [kbtn("add_account", "ADD ACCOUNT"), kbtn("all_account", "ALL ACCOUNT")],
            [kbtn("leave_live", "LEAVE LIVE"),  kbtn("send_react", "SEND REACT")],
            [kbtn("dashboard", "DASHBOARD"),    kbtn("admin_panel", "ADMIN PANEL", style="primary")],
            [kbtn("bot_import", "BOT IMPORT"),  kbtn("bot_export", "BOT EXPORT")],
        ],
        resize_keyboard=True,
    )


def user_kb():
    """Reply keyboard for approved users."""
    return ReplyKeyboardMarkup(
        [
            [kbtn("join_live", "JOIN LIVE"),    kbtn("join_ch", "JOIN CH/GRP")],
            [kbtn("add_account", "ADD ACCOUNT"), kbtn("all_account", "ALL ACCOUNT")],
            [kbtn("leave_live", "LEAVE LIVE"),  kbtn("send_react", "SEND REACT")],
            [kbtn("dashboard", "DASHBOARD"),    kbtn("access_key", "ACCESS KEY")],
        ],
        resize_keyboard=True,
    )


def main_kb(uid: int = None):
    """Role based keyboard - uses the current user when uid is not given."""
    if uid is None:
        uid = current_uid()
    return admin_kb() if is_admin_user(uid) else user_kb()


def live_inline_kb():
    return InlineKeyboardMarkup([
        [
            ib("hand_raise", "Hand Raise All", "live_hand_raise", style="success"),
            ib("leave_live", "Leave Live", "live_leave", style="danger"),
        ]
    ])


def _progress_bar(done: int, total: int) -> tuple[str, int]:
    if total <= 0:
        return "▭" * 10, 0
    pct = min(100, int((done / total) * 100))
    filled = min(10, round((done / total) * 10))
    bar = "▬" * filled + "▭" * (10 - filled)
    return bar, pct


# ─── ROLES ────────────────────────────────────────────────────────────────────
# Holds the id of the user of the update being processed (set by track_user), so
# main_kb() / error masking pick the right role without passing ids around.
_cur_uid: contextvars.ContextVar = contextvars.ContextVar("cur_uid", default=0)


def current_uid() -> int:
    return _cur_uid.get()


def is_owner_uid(uid: int) -> bool:
    return uid in OWNER_IDS


def is_owner(update: Update) -> bool:
    return bool(update.effective_user and update.effective_user.id in OWNER_IDS)


def is_admin_user(uid: int) -> bool:
    return uid in OWNER_IDS or uid in admins


def is_admin(update: Update) -> bool:
    u = update.effective_user
    return bool(u and is_admin_user(u.id))


# ─── UI CARD HELPERS (the "quote box" look) ───────────────────────────────────
SEP = "━━━━━━━━━━━━━━━━━━━━"


def card(emoji_key: str, emoji_fb: str, title: str, subtitle: str = "", body: str = "") -> str:
    """Title (bold) + italic subtitle + separator + body."""
    head = f"{ce(emoji_key, emoji_fb)} <b>{title}</b>"
    if subtitle:
        head += f"\n<i>{subtitle}</i>"
    out = f"{head}\n{SEP}"
    if body:
        out += f"\n{body}"
    return out


def tree(rows) -> str:
    """[(label, value), ...] -> quote box with ├ / └ branches."""
    rows = list(rows)
    lines = []
    for i, (label, value) in enumerate(rows):
        branch = "└" if i == len(rows) - 1 else "├"
        lines.append(f"{branch} <b>{label}</b> : {value}")
    return "<blockquote>" + "\n".join(lines) + "</blockquote>"


def bullets(items) -> str:
    return "\n".join(f"• {x}" for x in items)


# ─── ACCESS CONTROL (approval first, access key unlocks the shared pool) ──────
def now_ts() -> int:
    return int(time.time())


def fmt_ts(ts) -> str:
    if not ts:
        return "—"
    return datetime.fromtimestamp(ts, BD_TZ).strftime("%d %b %Y, %I:%M %p")


def fmt_left(exp) -> str:
    if not exp:
        return "♾ Lifetime"
    left = int(exp - now_ts())
    if left <= 0:
        return "Expired"
    d, rem = divmod(left, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d}d {h}h left"
    return f"{h}h {m}m left"


def fmt_days(days) -> str:
    days = int(days or 0)
    return "♾ Lifetime" if days <= 0 else f"{days} day(s)"


def get_user(uid: int):
    return USERS.get(str(uid))


def user_tag(uid: int, u: dict = None) -> str:
    u = u if u is not None else (get_user(uid) or {})
    uname = u.get("username")
    if uname:
        return f"@{html_escape(uname)}"
    name = html_escape(u.get("name") or str(uid))
    return f'<a href="tg://user?id={uid}">{name}</a>'


def touch_user(user) -> dict:
    """Record name / username of a user (called on /start and at the gate)."""
    key = str(user.id)
    u = USERS.get(key)
    if u is None:
        u = {"status": "new", "first_seen": now_ts(), "stats": {}}
        USERS[key] = u
    u["name"] = (user.full_name or "").strip() or str(user.id)
    u["username"] = user.username or ""
    if user.id in OWNER_IDS and user.username:
        OWNER_NAMES[user.id] = user.username
    u["last_seen"] = now_ts()
    save_users()
    return u


def _user_status(u: dict) -> str:
    st = u.get("status", "new")
    if st == "approved":
        exp = u.get("expires_at")
        if exp and now_ts() >= exp:
            return "expired"
    return st


def access_state(uid: int) -> str:
    """admin | approved | pending | blocked | expired | rejected | new"""
    if is_admin_user(uid):
        return "admin"
    u = get_user(uid)
    if not u:
        return "new"
    return _user_status(u)


def has_access_uid(uid: int) -> bool:
    st = access_state(uid)
    if st == "admin":
        return True
    return st == "approved" and not SETTINGS.get("maintenance")


def has_access(update: Update) -> bool:
    u = update.effective_user
    return bool(u and has_access_uid(u.id))


# ── shared access (unlocked by an access key) ────────────────────────────────
def shared_ok(u: dict) -> bool:
    if not u or not u.get("shared_on"):
        return False
    until = u.get("shared_until")
    return until in (None, 0) or now_ts() < until


def effective_mode(uid: int) -> str:
    """'shared' = admin's account pool, 'personal' = the user's own accounts."""
    if is_admin_user(uid):
        return "shared"
    u = get_user(uid) or {}
    if u.get("mode") == "shared" and shared_ok(u):
        return "shared"
    return "personal"


def plan_name(uid: int) -> str:
    if is_admin_user(uid):
        return "Owner" if uid in OWNER_IDS else "Admin"
    return "Premium" if shared_ok(get_user(uid) or {}) else "Member"


def shared_left(u: dict) -> str:
    if not u or not u.get("shared_on"):
        return "Not activated"
    if not shared_ok(u):
        return "Expired"
    until = u.get("shared_until")
    return "♾ Lifetime" if until in (None, 0) else fmt_left(until)


# ── account scoping ─────────────────────────────────────────────────────────
def is_pool_acc(info: dict) -> bool:
    return bool(info.get("pool")) or not info.get("owner")


def pool_accounts() -> dict:
    return {p: i for p, i in load_accounts().items() if is_pool_acc(i)}


def user_accounts(uid: int) -> dict:
    return {p: i for p, i in load_accounts().items()
            if i.get("owner") == uid and not is_pool_acc(i)}


def accounts_for(uid: int) -> dict:
    """Accounts the user is currently allowed to run."""
    if effective_mode(uid) == "shared":
        return pool_accounts()
    return user_accounts(uid)


def manageable_accounts(uid: int) -> dict:
    """Accounts the user may remove / export (own accounts, or the pool for admins)."""
    return pool_accounts() if is_admin_user(uid) else user_accounts(uid)


def can_manage_acc(uid: int, phone: str) -> bool:
    return phone in manageable_accounts(uid)


def max_own_accounts(uid: int) -> int:
    if is_admin_user(uid):
        return 0
    return max(0, int(SETTINGS.get("max_user_accounts", 10) or 0))


def user_limit(uid: int) -> int:
    """Shared mode only: max accounts per join (0 = unlimited)."""
    if is_admin_user(uid) or effective_mode(uid) != "shared":
        return 0
    u = get_user(uid) or {}
    lim = u.get("limit")
    if lim is None:
        lim = SETTINGS.get("default_limit", 0)
    try:
        return max(0, int(lim or 0))
    except (TypeError, ValueError):
        return 0


def _limited(n: int) -> int:
    lim = user_limit(current_uid())
    return min(n, lim) if lim else n


def _mask_phones(text: str) -> str:
    return re.sub(r"\+(\d{3})\d+(\d{2})", r"+\1****\2", text)


def _fmt_errors(errors: list, limit: int = 5) -> list:
    """De-duplicated error lines; phone numbers are masked for normal users."""
    uniq = list(dict.fromkeys(errors))[:limit]
    if not is_admin_user(current_uid()):
        uniq = [_mask_phones(x) for x in uniq]
    return uniq


def bump_stat(uid: int, key: str, n: int = 1):
    u = get_user(uid)
    if u is None:
        return
    st = u.setdefault("stats", {})
    st[key] = st.get(key, 0) + n
    save_users()


def _phone_free(phone: str, chat_id: int) -> bool:
    """An account that is busy in someone else's live is never used twice."""
    st = live_state.get(phone)
    return st is None or st.get("owner_chat") == chat_id


def support_contact() -> str:
    c = (SETTINGS.get("contact") or DEV_CONTACT or "").strip()
    if not c:
        return "the admin"
    if c.startswith("http"):
        return html_escape(c)
    return html_escape(c if c.startswith("@") else f"@{c}")


def _no_accounts_msg() -> str:
    uid = current_uid()
    if is_admin_user(uid):
        return card("shield", "🛡️", "No Accounts", "nothing saved yet",
                    "Tap <b>ADD ACCOUNT</b> to add your first account.")
    if effective_mode(uid) == "shared":
        return card("shield", "🛡️", "No Accounts", "shared pool is empty",
                    "The shared pool has no accounts right now.\nPlease contact " + support_contact() + ".")
    return card("shield", "🛡️", "No Accounts", "personal access",
                "You have not added any account yet.\nTap <b>ADD ACCOUNT</b> to add your own account.")


def maintenance_msg() -> str:
    return SETTINGS.get("maintenance_text") or card(
        "bolt", "⚡", "Server Work In Progress", "maintenance mode",
        "We are updating the bot right now.\nPlease try again in a few minutes.",
    )


# ─── ACCESS KEYS (unlock shared access) ───────────────────────────────────────
KEY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def new_key_code() -> str:
    while True:
        code = "FS-" + "-".join(
            "".join(secrets.choice(KEY_ALPHABET) for _ in range(4)) for _ in range(3)
        )
        if code not in KEYS:
            return code


def create_key(days: int, uses: int, creator: int, note: str = "",
               skip_approval: bool = False, limit=None) -> str:
    code = new_key_code()
    KEYS[code] = {
        "created_at": now_ts(),
        "created_by": creator,
        "days": int(days),            # shared access length once redeemed (0 = lifetime)
        "max_uses": int(uses),        # how many users may redeem it (0 = unlimited)
        "uses": 0,
        "active": True,
        "limit": limit,               # max accounts per join for this key (None = default)
        "note": note,
        "used_by": [],
    }
    save_keys()
    return code


def normalize_key(raw: str) -> str:
    t = re.sub(r"\s+", "", raw or "").upper()
    m = re.fullmatch(r"(FS|BA)([A-Z0-9]{4})([A-Z0-9]{4})([A-Z0-9]{4})", t)   # old BA- keys still work
    if m:
        t = m.group(1) + "-" + "-".join(m.groups()[1:])
    return t


def key_state(k: dict) -> str:
    if not k.get("active", True):
        return "disabled"
    mu = k.get("max_uses", 0)
    if mu and k.get("uses", 0) >= mu:
        return "used"
    return "active"


KEY_STATE_ICON = {"active": "🟢", "disabled": "⛔", "used": "⚪"}

_key_attempts: dict = {}


def _throttled(uid: int) -> bool:
    now = time.time()
    arr = [t for t in _key_attempts.get(uid, []) if now - t < 600]
    _key_attempts[uid] = arr
    return len(arr) >= 5


def _note_fail(uid: int):
    _key_attempts.setdefault(uid, []).append(time.time())


# ─── SAFE SENDING / CUSTOM EMOJI FAILSAFE ─────────────────────────────────────
def _is_emoji_error(e: Exception) -> bool:
    s = str(e).lower()
    return any(x in s for x in ("emoji", "icon_custom", "button_icon"))


def _disable_custom_emoji(reason: str = ""):
    """If Telegram rejects an ID, switch Premium emoji off (saved data is kept)."""
    global PREMIUM_ENABLED
    logging.warning(f"[CUSTOM_EMOJI] Disabled due to Telegram API error: {reason}")
    PREMIUM_ENABLED = False


async def safe_send(send_fn, text: str, **kw):
    """Send as HTML; on a parse error retry as plain text."""
    try:
        return await send_fn(text, parse_mode="HTML", **kw)
    except BadRequest as e:
        low = str(e).lower()
        if "parse" in low or "entit" in low:
            return await send_fn(html_unescape(re.sub(r"<[^>]+>", "", text)), **kw)
        raise


# ─── WELCOME / STATUS CARDS ───────────────────────────────────────────────────
def default_welcome() -> str:
    return card(
        "bolt", "⚡", "FS VC JOINER", "live voice-chat joiner",
        "🎉 <b>Welcome!</b> The most powerful Live VC Joiner bot.\n\n"
        "✨ <b>What you can do</b>\n"
        + bullets([
            "🎧 Multi-account Live / VC join",
            "🚀 Channel &amp; group bulk join",
            "✨ Send reactions with all accounts",
            "✋ Hand raise · 🔌 leave live in one tap",
            "🛰️ Live dashboard &amp; health monitor",
            "🛡️ Auto-rejoin &amp; auto-mute protection",
        ]),
    )


def welcome_body() -> str:
    return SETTINGS.get("welcome_text") or default_welcome()


def user_block(uid: int, u: dict = None) -> str:
    u = u if u is not None else (get_user(uid) or {})
    return (
        f"<blockquote>👤 <b>User</b> : {user_tag(uid, u)}\n"
        f"🆔 <b>ID</b> : <code>{uid}</code></blockquote>"
    )


def account_count_text(uid: int) -> str:
    if is_admin_user(uid):
        return f"{len(pool_accounts())}"
    mx = max_own_accounts(uid)
    return f"{len(user_accounts(uid))}/{mx if mx else '∞'}"


def _count_users_basic() -> list:
    out = []
    for uid in USERS:
        try:
            if not is_admin_user(int(uid)):
                out.append(uid)
        except ValueError:
            pass
    return out


def status_card(uid: int, state: str) -> str:
    """The card that follows the welcome text, depending on the user's state."""
    if state in ("admin", "approved"):
        rows = [("Plan", plan_name(uid)),
                ("Access", effective_mode(uid)),
                ("Your Accounts", account_count_text(uid))]
        if state == "admin":
            rows.append(("Users", str(len(_count_users_basic()))))
        return tree(rows) + "\n<b>You can use the bot now — pick an option below 👇</b>"
    if state == "pending":
        return (
            "⏳ <b>Request sent to the admin</b>\n"
            "You will be notified here as soon as it is approved."
        )
    if state == "rejected":
        return "❌ <b>Your last request was rejected.</b>\nTap the button below to request again."
    if state == "expired":
        return "⌛ <b>Your access has expired.</b>\nTap the button below to request again."
    return "📝 <b>Access request required</b>\nTap the button below to send a request to the admin."


OWNER_NAMES: dict = {}        # owner id -> username (filled at startup / when the owner talks to the bot)


async def load_owner_names(bot):
    """Look up the @username of every owner so it can be shown under the welcome message."""
    for oid in OWNER_IDS:
        try:
            chat = await bot.get_chat(oid)
            if getattr(chat, "username", None):
                OWNER_NAMES[oid] = chat.username
        except Exception as e:
            logging.info(f"[OWNER] cannot resolve {oid}: {e}")


def owner_block() -> str:
    tags = []
    for oid in sorted(OWNER_IDS):
        un = OWNER_NAMES.get(oid) or (get_user(oid) or {}).get("username")
        tags.append(f"@{html_escape(un)}" if un else f'<a href="tg://user?id={oid}">Owner</a>')
    extra = (SETTINGS.get("contact") or DEV_CONTACT or "").strip()
    if extra and not tags:
        tags.append(support_contact())
    if not tags:
        return ""
    return f"<blockquote>👑 <b>Owner</b> : {' · '.join(tags)}</blockquote>"


def build_welcome(uid: int, state: str) -> str:
    out = f"{welcome_body()}\n\n{status_card(uid, state)}\n\n{user_block(uid)}"
    ob = owner_block()
    return out + (f"\n{ob}" if ob else "")


def request_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[ib("request_access", "Request Access", "req_access", style="success")]])


def _welcome_markup(uid: int, state: str):
    if state in ("admin", "approved"):
        return main_kb(uid)
    if state in ("rejected", "expired"):
        return request_kb()
    return ReplyKeyboardRemove()


async def send_welcome(send_fn, uid: int, state: str):
    for attempt in (1, 2):
        try:
            return await safe_send(
                send_fn, build_welcome(uid, state), reply_markup=_welcome_markup(uid, state)
            )
        except TelegramError as e:
            if attempt == 1 and _is_emoji_error(e):
                _disable_custom_emoji(str(e))
                continue
            raise


# ─── REQUEST / APPROVAL FLOW ──────────────────────────────────────────────────
def _apply_approval(uid: int, by) -> None:
    u = get_user(uid)
    u["status"] = "approved"
    u["approved_at"] = now_ts()
    u["approved_by"] = by
    u["expires_at"] = None
    u.setdefault("mode", "personal")
    save_users()


def request_card(uid: int) -> str:
    u = get_user(uid) or {}
    return card(
        "bolt", "⚡", "New Access Request", "waiting for approval",
        "<blockquote>"
        f"👤 <b>User</b> : {user_tag(uid, u)}\n"
        f"🆔 <b>ID</b> : <code>{uid}</code>\n"
        f"🕒 <b>Time</b> : {fmt_ts(u.get('requested_at'))}"
        "</blockquote>",
    )


def request_admin_kb(uid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            ib("approve", "Approve", f"ap:ok:{uid}", style="success"),
            ib("reject", "Reject", f"ap:no:{uid}", style="danger"),
        ],
        [
            ib("block", "Block", f"ap:bl:{uid}", style="danger"),
            ib("profile", "Profile", f"ap:u:{uid}", style="primary"),
        ],
    ])


async def notify_admins(bot, text: str, kb=None):
    for aid in set(OWNER_IDS) | set(admins):
        try:
            await safe_send(partial(bot.send_message, aid), text, reply_markup=kb)
        except Exception as e:
            logging.warning(f"[NOTIFY] {aid}: {e}")


async def submit_request(bot, uid: int) -> str:
    """Returns 'approved' (auto) or 'pending' (waiting for an admin)."""
    u = get_user(uid)
    if not SETTINGS.get("approval_required"):
        _apply_approval(uid, "auto")
        log_event(f"✅ {u.get('name')} ({uid}) auto-approved", uid)
        return "approved"
    u["status"] = "pending"
    u["requested_at"] = now_ts()
    save_users()
    log_event(f"🆕 {u.get('name')} ({uid}) requested access", uid)
    if SETTINGS.get("notify_admins", True):
        await notify_admins(bot, request_card(uid), request_admin_kb(uid))
    return "pending"


def approved_text(uid: int) -> str:
    return card(
        "party", "🎉", "Access Approved", "welcome aboard",
        tree([("Plan", plan_name(uid)), ("Access", "personal"),
              ("Your Accounts", account_count_text(uid))])
        + "\nTap <b>ADD ACCOUNT</b> to add your own account, then <b>JOIN LIVE</b> 👇",
    )


def access_card(uid: int) -> str:
    u = get_user(uid) or {}
    mode = effective_mode(uid)
    rows = [
        ("Plan", plan_name(uid)),
        ("Your Accounts", account_count_text(uid)),
        ("Shared Access", shared_left(u) if not is_admin_user(uid) else "Always on"),
    ]
    if mode == "shared" and not is_admin_user(uid):
        lim = user_limit(uid)
        rows.append(("Per-join limit", str(lim) if lim else "Unlimited"))
    return card("shield", "🛡️", "Access", f"{mode} access", tree(rows))


def access_kb(uid: int) -> InlineKeyboardMarkup:
    rows = []
    if not is_admin_user(uid):
        rows.append([
            ib("enter_key", "ENTER ACCESS KEY", "acc:enter", style="success"),
            ib("switch_access", "SWITCH ACCESS", "acc:switch", style="danger"),
        ])
    return InlineKeyboardMarkup(rows)


async def show_access(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    await safe_send(update.message.reply_text, access_card(uid), reply_markup=access_kb(uid))
    return MAIN_MENU


async def access_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    if not has_access_uid(uid):
        await q.answer("⛔ Access required", show_alert=True)
        return
    u = get_user(uid) or {}
    if q.data == "acc:enter":
        ctx.user_data["await"] = {"t": "key"}
        await q.answer()
        await safe_send(
            q.message.reply_text,
            card("key", "🔑", "Enter Access Key", "unlock the shared pool",
                 "Send your access key now 👇\n<i>Format</i> : <code>FS-XXXX-XXXX-XXXX</code>\n\n"
                 "Send /cancel to abort."),
        )
        return
    if q.data == "acc:switch":
        if not shared_ok(u):
            await q.answer("🔑 Enter an access key first to unlock shared access.", show_alert=True)
            return
        u["mode"] = "personal" if u.get("mode") == "shared" else "shared"
        save_users()
        await q.answer(f"Switched to {u['mode']} access")
        try:
            await q.edit_message_text(
                access_card(uid), parse_mode="HTML", reply_markup=access_kb(uid)
            )
        except BadRequest:
            pass


async def await_key(update: Update, ctx: ContextTypes.DEFAULT_TYPE, aw: dict):
    """Text handler for the 'key' await: redeem an access key for shared access."""
    user = update.effective_user
    uid = user.id
    msg = update.effective_message
    raw = (msg.text or "").strip()
    if _throttled(uid):
        await msg.reply_text("⏳ Too many wrong keys. Try again in 10 minutes.")
        return
    code = normalize_key(raw)
    k = KEYS.get(code)
    problem = None
    if not k:
        problem = "❌ <b>Invalid access key.</b>"
    elif key_state(k) == "disabled":
        problem = "⛔ <b>This key has been disabled.</b>"
    elif key_state(k) == "used":
        problem = "⚠️ <b>This key has already been used up.</b>"
    elif uid in k.get("used_by", []):
        problem = "⚠️ <b>You already used this key.</b>"
    if problem:
        _note_fail(uid)
        await safe_send(
            msg.reply_text,
            f"{problem}\n\nSend a valid key, or contact {support_contact()}.\n<i>/cancel to abort</i>",
        )
        ctx.user_data["await"] = aw
        return

    k["uses"] = k.get("uses", 0) + 1
    k.setdefault("used_by", []).append(uid)
    save_keys()
    u = get_user(uid)
    days = int(k.get("days", 0))
    if days <= 0 or (shared_ok(u) and u.get("shared_until") is None):
        u["shared_until"] = None
    else:
        cur = u.get("shared_until") if shared_ok(u) else None
        u["shared_until"] = max(now_ts(), cur or 0) + days * 86400
    u["shared_on"] = True
    u["mode"] = "shared"
    u["key"] = code
    if k.get("limit") is not None:
        u["limit"] = k["limit"]
    save_users()
    log_event(f"🔑 {u.get('name')} ({uid}) unlocked shared access", uid)
    try:
        await msg.delete()
    except Exception:
        pass
    await safe_send(
        msg.chat.send_message,
        card("party", "🎉", "Shared Access Unlocked", "you can now run the shared pool",
             tree([("Plan", plan_name(uid)), ("Shared Access", shared_left(u)),
                   ("Access", effective_mode(uid))])
             + "\nUse <b>SWITCH ACCESS</b> any time to go back to your own accounts."),
        reply_markup=main_kb(uid),
    )


async def grant_shared(bot, uid: int, days: int, by: int) -> bool:
    """Admin helper: give / extend shared access directly (0 = lifetime)."""
    u = get_user(uid)
    if not u:
        return False
    if days <= 0:
        u["shared_until"] = None
    else:
        cur = u.get("shared_until") if shared_ok(u) else None
        u["shared_until"] = max(now_ts(), cur or 0) + days * 86400
    u["shared_on"] = True
    save_users()
    log_event(f"🔓 shared access {fmt_days(days)} for {u.get('name')} ({uid}) by {by}", by)
    try:
        await safe_send(
            partial(bot.send_message, uid),
            card("party", "🎉", "Shared Access Granted", "from the admin",
                 tree([("Shared Access", shared_left(u))])
                 + "\nOpen <b>ACCESS KEY</b> → <b>SWITCH ACCESS</b> to use it."),
            reply_markup=main_kb(uid),
        )
    except Exception:
        pass
    return True


async def revoke_shared(bot, uid: int, by: int) -> bool:
    u = get_user(uid)
    if not u:
        return False
    u["shared_on"] = False
    u["shared_until"] = None
    u["mode"] = "personal"
    save_users()
    log_event(f"🔒 shared access revoked for {u.get('name')} ({uid}) by {by}", by)
    return True


async def approve_user(bot, uid: int, by: int) -> bool:
    u = get_user(uid)
    if not u:
        return False
    _apply_approval(uid, by)
    log_event(f"✅ {u.get('name')} ({uid}) approved by {by}", by)
    try:
        await safe_send(partial(bot.send_message, uid), approved_text(uid), reply_markup=user_kb())
    except Exception as e:
        logging.warning(f"[APPROVE] notify {uid}: {e}")
    return True


async def reject_user(bot, uid: int, by: int) -> bool:
    u = get_user(uid)
    if not u:
        return False
    u["status"] = "rejected"
    save_users()
    log_event(f"❌ {u.get('name')} ({uid}) rejected by {by}", by)
    try:
        await safe_send(
            partial(bot.send_message, uid),
            card("shield", "🛡️", "Request Rejected", "access not granted",
                 f"Your request was rejected.\nContact {support_contact()} for help."),
            reply_markup=request_kb(),
        )
    except Exception as e:
        logging.warning(f"[REJECT] notify {uid}: {e}")
    return True


async def block_user(bot, uid: int, by: int) -> bool:
    u = get_user(uid)
    if not u:
        return False
    if u.get("status") != "blocked":
        u["blocked_prev"] = u.get("status", "new")
    u["status"] = "blocked"
    save_users()
    log_event(f"🚫 {u.get('name')} ({uid}) blocked by {by}", by)
    try:
        await safe_send(
            partial(bot.send_message, uid),
            card("shield", "🛡️", "Blocked", "access removed", "You have been blocked from this bot."),
            reply_markup=ReplyKeyboardRemove(),
        )
    except Exception:
        pass
    return True


async def unblock_user(bot, uid: int, by: int) -> bool:
    u = get_user(uid)
    if not u:
        return False
    prev = u.pop("blocked_prev", "new")
    u["status"] = "approved" if prev == "approved" else "new"
    save_users()
    log_event(f"♻️ {u.get('name')} ({uid}) unblocked by {by}", by)
    try:
        await safe_send(
            partial(bot.send_message, uid),
            card("ok", "✅", "Unblocked", "welcome back", "Your block was removed. Send /start to continue."),
        )
    except Exception:
        pass
    return True


async def revoke_user(bot, uid: int, by: int) -> bool:
    u = get_user(uid)
    if not u:
        return False
    u["status"] = "new"
    u["expires_at"] = None
    u["shared_on"] = False
    u["mode"] = "personal"
    save_users()
    log_event(f"⛔ {u.get('name')} ({uid}) access revoked by {by}", by)
    try:
        await safe_send(
            partial(bot.send_message, uid),
            card("shield", "🛡️", "Access Revoked", "membership removed",
                 "Your access was revoked. Send /start to request again."),
            reply_markup=ReplyKeyboardRemove(),
        )
    except Exception:
        pass
    return True


# ─── PER-UPDATE TRACKER & GLOBAL ERROR HANDLER ────────────────────────────────
async def track_user(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    _cur_uid.set(u.id if u else 0)


_emoji_warned = False


async def on_error(update, ctx: ContextTypes.DEFAULT_TYPE):
    global _emoji_warned
    err = ctx.error
    logging.error("Unhandled exception", exc_info=err)
    if isinstance(err, TelegramError) and _is_emoji_error(err) and PREMIUM_ENABLED:
        _disable_custom_emoji(str(err))
        if not _emoji_warned:
            _emoji_warned = True
            for oid in OWNER_IDS:
                try:
                    await ctx.bot.send_message(
                        oid,
                        "⚠️ A Premium emoji ID was rejected, so Premium emoji are switched off for now. "
                        "Fix it in Admin Panel -> Emoji Manager and turn Premium back ON.",
                    )
                except Exception:
                    pass


# ─── /start & MAIN MENU ───────────────────────────────────────────────────────
async def begin_access(update: Update, ctx: ContextTypes.DEFAULT_TYPE, state: str):
    """New / expired users: the approval request is sent automatically."""
    uid = update.effective_user.id
    result = await submit_request(ctx.bot, uid)
    await send_welcome(
        update.effective_message.reply_text, uid, "approved" if result == "approved" else "pending"
    )


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    ctx.user_data.pop("await", None)
    touch_user(user)
    uid = user.id
    state = access_state(uid)
    msg = update.effective_message

    if state == "blocked":
        await safe_send(
            msg.reply_text,
            card("shield", "🛡️", "Blocked", "access removed",
                 f"You have been blocked from this bot.\nContact {support_contact()}."),
            reply_markup=ReplyKeyboardRemove(),
        )
        return MAIN_MENU

    if state != "admin" and SETTINGS.get("maintenance"):
        await safe_send(msg.reply_text, maintenance_msg(), reply_markup=ReplyKeyboardRemove())
        return MAIN_MENU

    if state in ("new", "expired"):
        await begin_access(update, ctx, state)
        return MAIN_MENU

    await send_welcome(msg.reply_text, uid, state)
    return MAIN_MENU


async def gate_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE, state: str, text: str):
    """Any text from a user who has no access yet."""
    msg = update.message
    touch_user(update.effective_user)

    if state == "blocked":
        await msg.reply_text("🚫 You have been blocked from this bot.", reply_markup=ReplyKeyboardRemove())
        return MAIN_MENU
    if SETTINGS.get("maintenance"):
        await safe_send(msg.reply_text, maintenance_msg(), reply_markup=ReplyKeyboardRemove())
        return MAIN_MENU
    if state in ("new", "expired"):
        await begin_access(update, ctx, state)
        return MAIN_MENU
    await send_welcome(msg.reply_text, update.effective_user.id, state)
    return MAIN_MENU


async def req_access_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    touch_user(q.from_user)
    st = access_state(uid)
    if st in ("admin", "approved"):
        await q.answer("✅ You already have access.", show_alert=True)
        return
    if st == "blocked":
        await q.answer("🚫 You are blocked.", show_alert=True)
        return
    if st == "pending":
        await q.answer("⏳ Your request is already waiting for approval.", show_alert=True)
        return
    if SETTINGS.get("maintenance"):
        await q.answer("🛠️ Server work in progress, try later.", show_alert=True)
        return

    await q.answer("📨 Sending request...")
    result = await submit_request(ctx.bot, uid)
    try:
        await q.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    if result == "approved":
        await safe_send(q.message.reply_text, approved_text(uid), reply_markup=user_kb())
    else:
        await safe_send(q.message.reply_text, build_welcome(uid, "pending"))


async def menu_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not update.message:
        return ConversationHandler.END

    t = (update.message.text or "").strip()
    upper = _norm(t)
    state = access_state(user.id)

    if state not in ("admin", "approved"):
        return await gate_text(update, ctx, state, t)

    if state == "approved" and SETTINGS.get("maintenance"):
        await safe_send(update.message.reply_text, maintenance_msg(), reply_markup=user_kb())
        return MAIN_MENU

    is_adm = state == "admin"

    if "JOIN LIVE" in upper:
        return await live_start(update, ctx)
    if "JOIN CH/GRP" in upper:
        return await ch_join_start(update, ctx)
    if "ADD ACCOUNT" in upper:
        return await add_start(update, ctx)
    if "ALL ACCOUNT" in upper:
        return await show_list(update, ctx)
    if "LEAVE LIVE" in upper:
        return await leave_live_menu(update, ctx)
    if "SEND REACT" in upper:
        return await react_start(update, ctx)
    if "DASHBOARD" in upper:
        return await dash_open(update, ctx)
    if "ACCESS KEY" in upper:
        return await show_access(update, ctx)
    if "BOT EXPORT" in upper or "BOT IMPORT" in upper:
        if not is_adm:
            await update.message.reply_text("⛔ This is for the owner / admins only.", reply_markup=main_kb())
            return MAIN_MENU
        if "BOT EXPORT" in upper:
            return await export_menu(update, ctx)
        return await import_menu(update, ctx)
    if "ADMIN PANEL" in upper:
        if not is_adm:
            await update.message.reply_text("⛔ This is for the owner / admins only.", reply_markup=main_kb())
            return MAIN_MENU
        return await panel_open(update, ctx)

    await update.message.reply_text("Please use the buttons below 👇", reply_markup=main_kb())
    return MAIN_MENU


async def stale_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Text that arrives without a conversation state (e.g. after a restart)."""
    user = update.effective_user
    if not user or not update.message:
        return
    state = access_state(user.id)
    if state not in ("admin", "approved"):
        await gate_text(update, ctx, state, (update.message.text or "").strip())
        return
    if is_menu_button(update.message.text or ""):
        await menu_handler(update, ctx)
        return
    await update.message.reply_text(
        "🔄 Please tap a button below, or send /start.", reply_markup=main_kb()
    )


async def _drop_client(phone: str):
    client = active_clients.pop(phone, None)
    if client is not None:
        try:
            await client.disconnect()
        except Exception:
            pass


async def get_client(phone: str, session_str: str) -> TelegramClient:
    c = active_clients.get(phone)
    if c is not None:
        try:
            if not c.is_connected():
                await c.connect()
            if await c.is_user_authorized():
                return c
        except (AuthKeyUnregisteredError, AuthKeyInvalidError):
            pass
        except Exception:
            pass
        await _drop_client(phone)
        call_engines.pop(phone, None)

    try:
        c = TelegramClient(StringSession(session_str), API_ID, API_HASH)
        await asyncio.wait_for(c.connect(), timeout=25)
    except (AuthKeyUnregisteredError, AuthKeyInvalidError):
        raise RuntimeError(
            f"{phone}: Session expired / logged out — "
            "add this account again with OTP."
        )

    try:
        if not await c.is_user_authorized():
            try:
                await c.disconnect()
            except Exception:
                pass
            raise RuntimeError(
                f"{phone}: Session expired / logged out — "
                "add this account again with OTP."
            )
    except RuntimeError:
        raise
    except (AuthKeyUnregisteredError, AuthKeyInvalidError):
        raise RuntimeError(
            f"{phone}: Session expired / logged out — "
            "add this account again with OTP."
        )

    active_clients[phone] = c
    return c


# ─── ACCOUNT REGISTRATION (ownership + limits) ────────────────────────────────
def _register_account(uid: int, phone: str, name: str, session: str):
    """Save an account for a user. Returns (ok, error_text)."""
    accs = load_accounts()
    ex = accs.get(phone)
    if ex is not None:
        mine = (ex.get("owner") == uid) or (is_admin_user(uid) and is_pool_acc(ex))
        if not mine:
            return False, "This number is already registered by another user."
    elif not is_admin_user(uid):
        mx = max_own_accounts(uid)
        if mx and len(user_accounts(uid)) >= mx:
            return False, f"Account limit reached ({mx}). Remove one first."
    entry = {"name": name, "session": session, "owner": uid}
    if is_admin_user(uid):
        entry["pool"] = True
    accs[phone] = entry
    save_accounts(accs)
    log_event(f"➕ account {name} added", uid)
    return True, ""


def _saved_card(name: str, phone: str, uid: int) -> str:
    return card(
        "ok", "✅", "Account Saved", "ready to use",
        tree([("Name", html_escape(name)), ("Phone", f"<code>{html_escape(phone)}</code>"),
              ("Your Accounts", account_count_text(uid))]),
    )


def _new_client(session: str = "") -> TelegramClient:
    # Mobile-like identity: Telegram then picks delivery methods an official app can receive
    return TelegramClient(
        StringSession(session),
        API_ID,
        API_HASH,
        device_model="Samsung Galaxy S23",
        system_version="Android 13",
        app_version="10.14.5",
        lang_code="en",
        system_lang_code="en-US",
        connection_retries=5,
        retry_delay=1,
        timeout=30,
    )


# ─── ADD ACCOUNT ──────────────────────────────────────────────────────────────
def add_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [ib("add_session", "ADD BY SESSION STRING", "add:sess", style="danger")],
        [ib("add_phone", "ADD BY PHONE NUMBER", "add:phone", style="danger")],
        [ib("add_qr", "ADD BY QR LOGIN", "add:qr", style="danger")],
        [ib("add_import", "IMPORT FILE", "add:import", style="primary")],
    ])


async def add_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    ctx.user_data.pop("await", None)
    await _cleanup_pending_login(ctx)
    body = (
        tree([("Your Accounts", account_count_text(uid))])
        + "\nTap a button to start.\n\n"
        + bullets([
            "<b>Session String</b> — no OTP needed (use this when the code does not arrive)",
            "<b>Phone Number</b> — login code from Telegram",
            "<b>QR Login</b> — approve from another device, no code needed",
            "<b>Import File</b> — restore a file made with EXPORT",
        ])
    )
    await safe_send(
        update.message.reply_text,
        card("add_account", "➕", "Add Account", "choose a login method", body),
        reply_markup=add_menu_kb(),
    )
    return MAIN_MENU


async def _need_access(q) -> bool:
    if not has_access_uid(q.from_user.id):
        await q.answer("⛔ Access required", show_alert=True)
        return True
    return False


async def add_sess_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if await _need_access(q):
        return
    await q.answer()
    await _cleanup_pending_login(ctx)
    ctx.user_data["await"] = {"t": "sess"}
    await safe_send(
        q.message.reply_text,
        card("add_session", "🔐", "Session String", "no OTP needed",
             "Send your <b>Telethon string session</b> now 👇\n\n"
             + bullets([
                 "The message is deleted right after it is read",
                 "Keep the string private — it is full access to the account",
             ])
             + "\n\nSend /cancel to abort."),
    )


async def await_session(update: Update, ctx: ContextTypes.DEFAULT_TYPE, aw: dict):
    user = update.effective_user
    uid = user.id
    msg = update.effective_message
    sess = (msg.text or "").strip()
    try:
        await msg.delete()
    except Exception:
        pass
    status = await msg.chat.send_message("⏳ Checking the session...")
    client = None
    try:
        client = TelegramClient(StringSession(sess), API_ID, API_HASH)
        await asyncio.wait_for(client.connect(), timeout=35)
        if not await client.is_user_authorized():
            raise ValueError("expired")
        me = await client.get_me()
    except Exception as e:
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass
        await safe_send(
            status.edit_text,
            card("shield", "🛡️", "Invalid Session", "could not log in",
                 "That session string is invalid, expired, or logged out.\n"
                 f"<i>{html_escape(type(e).__name__)}</i>\n\nTry again from <b>ADD ACCOUNT</b>."),
        )
        return
    phone = f"+{me.phone}" if getattr(me, "phone", None) else f"id{me.id}"
    name = f"{me.first_name or ''} {me.last_name or ''}".strip() or phone
    ok, err = _register_account(uid, phone, name, client.session.save())
    if not ok:
        await client.disconnect()
        await safe_send(status.edit_text, card("shield", "🛡️", "Not Saved", "", html_escape(err)))
        return
    active_clients[phone] = client
    await safe_send(status.edit_text, _saved_card(name, phone, uid))


async def add_phone_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Conversation entry: 'ADD BY PHONE NUMBER'."""
    q = update.callback_query
    if await _need_access(q):
        return MAIN_MENU
    await q.answer()
    ctx.user_data.pop("await", None)
    await _cleanup_pending_login(ctx)
    await safe_send(
        q.message.reply_text,
        card("add_phone", "📱", "Phone Number", "login with a code",
             "Send the phone number with country code 👇\n"
             "<i>Format</i> : <code>+8801XXXXXXXXX</code>\n\n"
             "If the code does not arrive, use <b>Session String</b> or <b>QR Login</b> instead.\n"
             "Send /cancel to abort."),
    )
    return WAIT_PHONE


async def add_import_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Conversation entry: 'IMPORT FILE'."""
    q = update.callback_query
    if await _need_access(q):
        return MAIN_MENU
    await q.answer()
    ctx.user_data.pop("await", None)
    await safe_send(
        q.message.reply_text,
        card("add_import", "📥", "Import Accounts", "restore from a file",
             "Send the exported <code>.json</code> file here 👇\n"
             "<i>(the file you get from EXPORT)</i>\n\nSend /cancel to abort."),
    )
    return WAIT_IMPORT


# ── QR login ────────────────────────────────────────────────────────────────
_qr_tasks: dict = {}


def _qr_png(url: str):
    try:
        import qrcode
        buf = io.BytesIO()
        qrcode.make(url).save(buf, format="PNG")
        return buf.getvalue()
    except Exception as e:
        logging.warning(f"[QR] image unavailable: {e}")
        return None


def _qr_caption(first: bool = True) -> str:
    return card(
        "add_qr", "📷", "QR Login", "no code needed",
        "<b>How to link</b>\n"
        + bullets([
            "Open Telegram on <b>another device</b> where the account is logged in",
            "Go to <b>Settings → Devices → Link Desktop Device</b>",
            "Scan this QR code",
        ])
        + "\n\nOn the same phone? Tap <b>Open in Telegram</b> below.\n"
        "<i>The code refreshes automatically. Valid for 3 minutes.</i>",
    )


def _qr_kb(url: str) -> InlineKeyboardMarkup:
    rows = [[ib("add_qr", "Open in Telegram", url=url, style="success")]] if url else []
    rows.append([ib("cancel", "Cancel", "add:qrx", style="danger")])
    return InlineKeyboardMarkup(rows)


async def _send_qr(bot, chat_id: int, url: str):
    png = _qr_png(url)
    text = _qr_caption()
    kb = _qr_kb(url)
    try:
        if png:
            return await bot.send_photo(chat_id, photo=io.BytesIO(png), caption=text,
                                        parse_mode="HTML", reply_markup=kb)
        return await bot.send_message(
            chat_id, text + f"\n\n<code>{html_escape(url)}</code>", parse_mode="HTML", reply_markup=kb
        )
    except BadRequest:
        # some clients reject tg:// url buttons - fall back to a plain cancel button
        kb = _qr_kb("")
        if png:
            return await bot.send_photo(chat_id, photo=io.BytesIO(png), caption=text,
                                        parse_mode="HTML", reply_markup=kb)
        return await bot.send_message(
            chat_id, text + f"\n\n<code>{html_escape(url)}</code>", parse_mode="HTML", reply_markup=kb
        )


async def _qr_cancel(uid: int):
    info = _qr_tasks.pop(uid, None)
    if info:
        t = info.get("task")
        if t and not t.done():
            t.cancel()


async def _qr_flow(bot, chat_id: int, uid: int, ctx):
    client = _new_client()
    saved = False
    msg = None
    try:
        await asyncio.wait_for(client.connect(), timeout=35)
        qr = await client.qr_login()
        msg = await _send_qr(bot, chat_id, qr.url)
        deadline = time.monotonic() + 180
        while True:
            if time.monotonic() > deadline:
                await bot.send_message(
                    chat_id, "⌛ QR login timed out. Tap <b>ADD ACCOUNT</b> to try again.", parse_mode="HTML"
                )
                return
            try:
                await qr.wait(25)
                break
            except (asyncio.TimeoutError, TimeoutError):
                await qr.recreate()
                try:
                    await msg.delete()
                except Exception:
                    pass
                msg = await _send_qr(bot, chat_id, qr.url)
            except SessionPasswordNeededError:
                fut = asyncio.get_running_loop().create_future()
                _qr_tasks.setdefault(uid, {})["fut"] = fut
                ctx.user_data["await"] = {"t": "qr2fa"}
                await bot.send_message(
                    chat_id,
                    card("lock", "🔐", "Two-Step Verification", "password required",
                         "This account has a 2FA password.\nSend it now 👇\n\nSend /cancel to abort."),
                    parse_mode="HTML",
                )
                pw = await asyncio.wait_for(fut, timeout=120)
                await client.sign_in(password=pw)
                break
        try:
            if msg:
                await msg.delete()
        except Exception:
            pass
        me = await client.get_me()
        phone = f"+{me.phone}" if getattr(me, "phone", None) else f"id{me.id}"
        name = f"{me.first_name or ''} {me.last_name or ''}".strip() or phone
        ok, err = _register_account(uid, phone, name, client.session.save())
        if not ok:
            await bot.send_message(chat_id, f"⚠️ {html_escape(err)}", parse_mode="HTML")
            return
        saved = True
        active_clients[phone] = client
        await bot.send_message(chat_id, _saved_card(name, phone, uid), parse_mode="HTML",
                               reply_markup=main_kb(uid))
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logging.exception("[QR] login failed")
        await bot.send_message(chat_id, f"❌ QR login failed: <code>{html_escape(type(e).__name__)}</code>",
                               parse_mode="HTML")
    finally:
        ctx.user_data.pop("await", None) if (ctx.user_data.get("await") or {}).get("t") == "qr2fa" else None
        _qr_tasks.pop(uid, None)
        if not saved:
            try:
                await client.disconnect()
            except Exception:
                pass


async def add_qr_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if await _need_access(q):
        return
    await q.answer("📷 Preparing QR...")
    await _cleanup_pending_login(ctx)
    ctx.user_data.pop("await", None)
    uid = q.from_user.id
    await _qr_cancel(uid)
    task = asyncio.create_task(_qr_flow(ctx.bot, q.message.chat_id, uid, ctx))
    _qr_tasks[uid] = {"task": task}


async def add_qr_cancel_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer("Cancelled")
    await _qr_cancel(q.from_user.id)
    try:
        await q.message.delete()
    except Exception:
        pass


async def await_qr2fa(update: Update, ctx: ContextTypes.DEFAULT_TYPE, aw: dict):
    msg = update.effective_message
    info = _qr_tasks.get(update.effective_user.id) or {}
    fut = info.get("fut")
    pw = (msg.text or "").strip()
    try:
        await msg.delete()
    except Exception:
        pass
    if fut and not fut.done():
        fut.set_result(pw)


# ─── PHONE LOGIN (OTP) ────────────────────────────────────────────────────────
_BN_DIGITS = str.maketrans("\u09e6\u09e7\u09e8\u09e9\u09ea\u09eb\u09ec\u09ed\u09ee\u09ef", "0123456789")
_PHONE_HELP = (
    "❌ <b>That does not look like a valid phone number.</b>\n\n"
    "Send it with the country code, e.g.\n"
    "• Bangladesh : <code>+8801712345678</code> (no 0 after 880)\n"
    "• India : <code>+919876543210</code>\n\n"
    "<code>01712345678</code> also works for Bangladesh."
)


def normalize_phone(raw: str):
    """-> (phone, error). Accepts +8801712345678, 8801712345678, 01712345678, 1712345678,
    008801712345678, '+880 1712-345678', Bangla digits and the common extra-0 mistake."""
    t = str(raw or "").strip().translate(_BN_DIGITS)
    has_plus = t.startswith("+")
    d = re.sub(r"\D", "", t)
    if not d:
        return None, _PHONE_HELP
    if d.startswith("00"):
        d = d[2:]
        has_plus = True
    if d.startswith("880"):
        nat = d[3:]
        if nat.startswith("0"):
            nat = nat[1:]
        if len(nat) != 10 or nat[0] != "1":
            return None, _PHONE_HELP
        return "+880" + nat, None
    if not has_plus and d.startswith("01") and len(d) == 11:
        return "+880" + d[1:], None
    if not has_plus and d.startswith("1") and len(d) == 10:
        return "+880" + d, None
    if not 8 <= len(d) <= 15:
        return None, _PHONE_HELP
    return "+" + d, None


def _tname(x) -> str:
    return type(x).__name__ if x is not None else ""


# Delivery types that a third-party client can never receive (official apps only).
_NO_DELIVERY = {
    "SentCodeTypeFirebaseSms", "SentCodeTypeFirebaseAndroid", "SentCodeTypeFirebaseIos",
    "SentCodeTypeSetUpEmailRequired",
}
_WHERE = {
    "SentCodeTypeApp": "📲 Telegram app (chat “Telegram” on any device where the account is logged in)",
    "SentCodeTypeSms": "💬 SMS",
    "SentCodeTypeSmsWord": "💬 SMS (word)",
    "SentCodeTypeSmsPhrase": "💬 SMS (phrase)",
    "SentCodeTypeCall": "📞 Phone call",
    "SentCodeTypeFlashCall": "📞 Flash call",
    "SentCodeTypeMissedCall": "📞 Missed call (last digits)",
    "SentCodeTypeFragmentSms": "💎 Fragment SMS",
    "SentCodeTypeEmailCode": "📧 Email",
    "SentCodeTypeFirebaseSms": "⚠️ App verification (cannot be received by a bot)",
    "SentCodeTypeFirebaseAndroid": "⚠️ App verification (cannot be received by a bot)",
    "SentCodeTypeFirebaseIos": "⚠️ App verification (cannot be received by a bot)",
    "SentCodeTypeSetUpEmailRequired": "⚠️ Email setup required (not supported here)",
}


def _code_where(sent) -> str:
    t = _tname(getattr(sent, "type", None))
    nt = getattr(sent, "next_type", None)
    n = _tname(nt) if nt is not None else ""
    txt = f"Code sent via: {_WHERE.get(t, t)}"
    if n:
        txt += f"\nNext option after Resend: {_WHERE.get(n, n)}"
    tm = getattr(sent, "timeout", None)
    if tm:
        txt += f"\n⏱ Resend works after about {tm}s"
    if t in _NO_DELIVERY:
        txt += "\n⚠️ This method cannot reach a bot — use QR Login below."
    return txt


async def _skip_undeliverable(client, phone: str, sent):
    """If Telegram picked a method a bot cannot receive (e.g. app-only verification),
    ask for the next method (SMS / call) automatically. This is what makes codes arrive."""
    for _ in range(3):
        if _tname(getattr(sent, "type", None)) not in _NO_DELIVERY or getattr(sent, "next_type", None) is None:
            break
        try:
            await asyncio.sleep(1)
            sent = await asyncio.wait_for(client(ResendCodeRequest(phone, sent.phone_code_hash)), timeout=45)
        except Exception as e:
            logging.warning(f"[OTP] auto-switch of the code method failed: {e!r}")
            break
    return sent


async def _request_code(client, phone: str):
    sent = await asyncio.wait_for(client.send_code_request(phone), timeout=60)
    return await _skip_undeliverable(client, phone, sent)


_LOGIN_ERRORS = {
    "PhoneNumberInvalidError": "The number is not valid. Bangladesh format: +8801712345678 (no 0 after 880).",
    "PhoneNumberBannedError": "This number is banned by Telegram.",
    "PhoneNumberFloodError": "Too many code requests for this number. Wait a few hours (up to 24h) or use QR Login.",
    "PhoneNumberUnoccupiedError": "There is no Telegram account on this number.",
    "ApiIdInvalidError": "API_ID / API_HASH are wrong — check the Variables.",
    "ApiIdPublishedFloodError": "This API_ID is rate-limited by Telegram. Create a fresh API_ID at my.telegram.org.",
    "SendCodeUnavailableError": "Telegram has no way to deliver a code to this number from this bot.",
    "TimeoutError": "Telegram did not answer in time (network / IP problem). Try again.",
}


def _login_error_text(e: Exception) -> str:
    name = type(e).__name__
    hint = _LOGIN_ERRORS.get(name)
    return (
        (f"❌ <b>{html_escape(hint)}</b>\n\n" if hint else "")
        + f"Details: <code>{html_escape(name)}: {html_escape(str(e))}</code>\n"
        "Try again, or use <b>QR Login</b> / <b>Session String</b> (they work without a code)."
    )


# ── cleanup ──────────────────────────────────────────────────────────────────
async def _cleanup_pending_login(ctx: ContextTypes.DEFAULT_TYPE, target_phone: str = None):
    task = ctx.user_data.pop("login_task", None)
    if task and not task.done():
        task.cancel()
    ctx.user_data.pop("login_typed", None)
    phones_to_clean = set()
    prev_phone = ctx.user_data.pop("phone", None)
    if prev_phone:
        phones_to_clean.add(prev_phone)
    if target_phone:
        phones_to_clean.add(target_phone)
    prev_hash = ctx.user_data.pop("code_hash", None)
    ctx.user_data.pop("code_timeout", None)
    ctx.user_data.pop("code_sent_at", None)
    for ph in phones_to_clean:
        old = pending_clients.pop(ph, None)
        if old is not None:
            if prev_hash and ph == prev_phone:
                try:
                    if old.is_connected():
                        await asyncio.wait_for(old(CancelCodeRequest(ph, prev_hash)), timeout=5)
                except Exception:
                    pass
            try:
                await old.disconnect()
            except Exception:
                pass


def _resend_btn_label(next_t: str) -> str:
    if next_t == "SentCodeTypeSms":
        return "Resend Code (SMS)"
    if next_t == "SentCodeTypeCall":
        return "Resend Code (Call)"
    if next_t in ("SentCodeTypeFlashCall", "SentCodeTypeMissedCall"):
        return "Resend Code (Missed Call)"
    return "Resend Code"


def _otp_inline_kb(can_resend: bool = True, next_t: str = "SentCodeTypeSms"):
    row = []
    if can_resend:
        row.append(ib("resend", _resend_btn_label(next_t), "resend_otp", style="success"))
    row.append(ib("cancel", "Cancel", "cancel_otp", style="danger"))
    return InlineKeyboardMarkup([
        row,
        [ib("add_qr", "No code? QR Login", "add:qr", style="primary"),
         ib("add_session", "Session String", "add:sess", style="primary")],
    ])


async def _auto_escalate(bot, chat_id: int, ctx, client, phone: str, sent):
    """Nobody typed a code after Telegram's own resend timeout -> ask for the next
    delivery method automatically (app -> SMS -> call), up to 2 times."""
    try:
        for _ in range(2):
            wait = int(getattr(sent, "timeout", 0) or 60)
            await asyncio.sleep(max(30, min(wait, 120)) + 5)
            if pending_clients.get(phone) is not client or ctx.user_data.get("login_typed"):
                return
            if getattr(sent, "next_type", None) is None:
                return
            try:
                sent = await asyncio.wait_for(
                    client(ResendCodeRequest(phone, ctx.user_data.get("code_hash"))), timeout=45
                )
                sent = await _skip_undeliverable(client, phone, sent)
            except Exception as e:
                logging.info(f"[OTP] auto-escalation stopped: {e!r}")
                return
            ctx.user_data["code_hash"] = sent.phone_code_hash
            ctx.user_data["code_timeout"] = getattr(sent, "timeout", 60) or 60
            ctx.user_data["code_sent_at"] = time.monotonic()
            nt = _tname(getattr(sent, "next_type", None)) if getattr(sent, "next_type", None) else ""
            await bot.send_message(
                chat_id,
                card("resend", "🔁", "Next Method Requested", "no code typed yet",
                     "I automatically asked Telegram for the next method.\n\n"
                     + html_escape(_code_where(sent)).replace("\n", "\n")
                     + "\n\nType the newest code like <code>1-2-3-4-5</code>."),
                parse_mode="HTML",
                reply_markup=_otp_inline_kb(can_resend=bool(nt), next_t=nt),
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        logging.exception("[OTP] auto-escalation failed")


async def got_phone(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not has_access(update):
        return ConversationHandler.END
    uid = update.effective_user.id
    text = (update.message.text or "").strip()
    if is_menu_button(text):
        await _cleanup_pending_login(ctx)
        return await menu_handler(update, ctx)

    if not API_ID or not API_HASH:
        await update.message.reply_text(
            "❌ <b>API_ID / API_HASH missing!</b> Set them in the environment variables.",
            parse_mode="HTML", reply_markup=main_kb(),
        )
        return MAIN_MENU

    phone, perr = normalize_phone(text)
    if perr:
        await safe_send(update.message.reply_text, perr + "\n\nSend /cancel to abort.")
        return WAIT_PHONE

    ex = load_accounts().get(phone)
    if ex is not None:
        mine = ex.get("owner") == uid or (is_admin_user(uid) and is_pool_acc(ex))
        await update.message.reply_text(
            "⚠️ This number is already saved." if mine else "⚠️ This number is registered by another user.",
            reply_markup=main_kb(),
        )
        return MAIN_MENU
    mx = max_own_accounts(uid)
    if mx and len(user_accounts(uid)) >= mx:
        await update.message.reply_text(f"⚠️ Account limit reached ({mx}). Remove one first.", reply_markup=main_kb())
        return MAIN_MENU

    await _cleanup_pending_login(ctx, phone)
    ctx.user_data["phone"] = phone
    ctx.user_data["login_typed"] = False
    wait_msg = await safe_send(update.message.reply_text, f"⏳ Requesting a code for <code>{html_escape(phone)}</code> ...")
    c = _new_client()
    try:
        await asyncio.wait_for(c.connect(), timeout=35)
        pending_clients[phone] = c
        sent = await _request_code(c, phone)
        ctx.user_data["code_hash"] = sent.phone_code_hash
        ctx.user_data["code_timeout"] = getattr(sent, "timeout", 60) or 60
        ctx.user_data["code_sent_at"] = time.monotonic()

        tname = _tname(getattr(sent, "type", None))
        nt = _tname(sent.next_type) if getattr(sent, "next_type", None) else ""
        logging.info(f"[OTP] {phone} -> type={tname}, next={nt}, timeout={getattr(sent, 'timeout', None)}")
        ctx.user_data["login_task"] = asyncio.create_task(
            _auto_escalate(ctx.bot, update.effective_chat.id, ctx, c, phone, sent)
        )
        body = (
            tree([("Number", f"<code>{html_escape(phone)}</code>")])
            + "\n" + html_escape(_code_where(sent)) + "\n\n"
            "Type the code with dashes so Telegram does not expire it: <code>1-2-3-4-5</code>\n"
            "<i>Code not arriving? I automatically try the next method (SMS / call) after about a minute, "
            "or tap Resend. QR Login needs no code at all.</i>\n\n"
            "Send /cancel to abort."
        )
        await safe_send(
            update.message.reply_text,
            card("add_phone", "🔑", "Code Requested", "check your Telegram", body),
            reply_markup=_otp_inline_kb(can_resend=bool(nt), next_t=nt),
        )
        return WAIT_CODE
    except FloodWaitError as e:
        err = (f"⏳ Telegram says wait <b>{e.seconds}</b> seconds ({e.seconds // 60} min) before asking "
               "a code for this number. Do NOT retry until then.")
    except asyncio.TimeoutError:
        err = _login_error_text(TimeoutError("timed out"))
    except Exception as e:
        logging.exception(f"[OTP] send_code failed for {phone}")
        err = _login_error_text(e)
    await safe_send(update.message.reply_text, err, reply_markup=main_kb())
    await _cleanup_pending_login(ctx, phone)
    return MAIN_MENU


async def _do_resend(ctx: ContextTypes.DEFAULT_TYPE, reply):
    """Shared by the Resend button and /resend. Returns the next conversation state."""
    phone = ctx.user_data.get("phone")
    code_hash = ctx.user_data.get("code_hash")
    client = pending_clients.get(phone)
    if not phone or not code_hash or not client:
        await reply("❌ No login in progress. Start ADD ACCOUNT again.")
        await _cleanup_pending_login(ctx, phone)
        return MAIN_MENU
    try:
        if not client.is_connected():
            await asyncio.wait_for(client.connect(), timeout=30)
        sent = await asyncio.wait_for(client(ResendCodeRequest(phone, code_hash)), timeout=45)
        sent = await _skip_undeliverable(client, phone, sent)
    except FloodWaitError as e:
        await reply(f"⏳ Wait {e.seconds} seconds before resending.", markup=_otp_inline_kb(can_resend=True))
        return WAIT_CODE
    except SendCodeUnavailableError:
        await reply(
            "❌ <b>Telegram has no more delivery methods left for this number.</b>\n"
            "If a code already arrived in the Telegram app you can still type it, "
            "or use <b>QR Login</b> / <b>Session String</b>.",
            markup=_otp_inline_kb(can_resend=False),
        )
        return WAIT_CODE
    except PhoneCodeExpiredError:
        await reply("❌ The code expired. Start <b>ADD ACCOUNT</b> again.")
        await _cleanup_pending_login(ctx, phone)
        return MAIN_MENU
    except Exception as e:
        logging.exception(f"[OTP-RESEND] failed for {phone}")
        await reply(f"❌ Resend failed: <code>{html_escape(type(e).__name__)}</code>",
                    markup=_otp_inline_kb(can_resend=True))
        return WAIT_CODE
    ctx.user_data["code_hash"] = sent.phone_code_hash
    ctx.user_data["code_timeout"] = getattr(sent, "timeout", 60) or 60
    ctx.user_data["code_sent_at"] = time.monotonic()
    nt = _tname(sent.next_type) if getattr(sent, "next_type", None) else ""
    await reply(
        card("resend", "🔁", "New Code Requested", "check again",
             html_escape(_code_where(sent)) + "\n\nType it like <code>1-2-3-4-5</code>."),
        markup=_otp_inline_kb(can_resend=bool(nt), next_t=nt),
    )
    return WAIT_CODE


async def resend_otp_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not has_access_uid(q.from_user.id):
        await q.answer("⛔ Access required", show_alert=True)
        return WAIT_CODE
    await q.answer("🔄 Requesting a new code...")

    async def reply(text, markup=None):
        await safe_send(q.message.reply_text, text, reply_markup=markup or main_kb())

    return await _do_resend(ctx, reply)


async def resend_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not has_access(update):
        return ConversationHandler.END

    async def reply(text, markup=None):
        await safe_send(update.message.reply_text, text, reply_markup=markup or main_kb())

    return await _do_resend(ctx, reply)


async def cancel_otp_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer("Cancelled")
    await _cleanup_pending_login(ctx)
    try:
        await q.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    await q.message.reply_text("❌ Cancelled.", reply_markup=main_kb())
    return MAIN_MENU


async def got_code(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not has_access(update):
        return ConversationHandler.END
    text = (update.message.text or "").strip()
    if is_menu_button(text):
        await _cleanup_pending_login(ctx)
        return await menu_handler(update, ctx)

    phone = ctx.user_data.get("phone")
    client = pending_clients.get(phone)
    if not client:
        await update.message.reply_text("❌ Session expired. Start ADD ACCOUNT again.", reply_markup=main_kb())
        return MAIN_MENU

    code = re.sub(r"\D", "", text)
    if len(code) < 5:
        await safe_send(update.message.reply_text,
                        "❌ Could not find a valid code. Send it like <code>1-2-3-4-5</code>.")
        return WAIT_CODE
    ctx.user_data["login_typed"] = True          # the user has a code -> stop the automatic resend

    try:
        if not client.is_connected():
            await client.connect()
        await client.sign_in(phone, code, phone_code_hash=ctx.user_data["code_hash"])
        return await _save_phone_account(update, ctx, client, phone)
    except SessionPasswordNeededError:
        await safe_send(
            update.message.reply_text,
            card("lock", "🔐", "Two-Step Verification", "password required",
                 "This account has 2FA enabled.\nEnter the password below 👇\n\nSend /cancel to abort."),
        )
        return WAIT_2FA
    except PhoneCodeInvalidError:
        await update.message.reply_text("❌ Wrong code. Enter the correct code 👇",
                                        reply_markup=_otp_inline_kb(can_resend=True))
        return WAIT_CODE
    except PhoneCodeExpiredError:
        await update.message.reply_text("❌ The code expired. Please try again.", reply_markup=main_kb())
        await _cleanup_pending_login(ctx, phone)
        return MAIN_MENU
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {type(e).__name__}", reply_markup=main_kb())
        await _cleanup_pending_login(ctx, phone)
        return MAIN_MENU


async def got_2fa(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not has_access(update):
        return ConversationHandler.END
    text = (update.message.text or "").strip()
    if is_menu_button(text):
        await _cleanup_pending_login(ctx)
        return await menu_handler(update, ctx)

    phone = ctx.user_data.get("phone")
    client = pending_clients.get(phone)
    if not client:
        await update.message.reply_text("❌ Session expired.", reply_markup=main_kb())
        return MAIN_MENU
    try:
        await update.message.delete()
    except Exception:
        pass
    try:
        await client.sign_in(password=text)
        return await _save_phone_account(update, ctx, client, phone)
    except Exception as e:
        await update.effective_chat.send_message(f"❌ Wrong password ({type(e).__name__}).", reply_markup=main_kb())
        await _cleanup_pending_login(ctx, phone)
        return MAIN_MENU


async def _save_phone_account(update, ctx, client, phone):
    uid = update.effective_user.id
    me = await client.get_me()
    name = f"{me.first_name or ''} {me.last_name or ''}".strip() or phone
    ok, err = _register_account(uid, phone, name, client.session.save())
    if not ok:
        await update.effective_chat.send_message(f"⚠️ {html_escape(err)}", parse_mode="HTML", reply_markup=main_kb())
        await _cleanup_pending_login(ctx, phone)
        return MAIN_MENU
    active_clients[phone] = client
    pending_clients.pop(phone, None)
    for k in ("phone", "code_hash", "code_timeout", "code_sent_at"):
        ctx.user_data.pop(k, None)
    await safe_send(update.effective_chat.send_message, _saved_card(name, phone, uid), reply_markup=main_kb())
    return MAIN_MENU


# ─── ALL ACCOUNT ──────────────────────────────────────────────────────────────
async def show_list(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    mode = effective_mode(uid)

    # normal user running the shared pool: summary only (no phone numbers)
    if mode == "shared" and not is_admin_user(uid):
        pool = pool_accounts()
        busy = sum(1 for p in pool if p in live_state and live_state[p].get("owner_chat") != uid)
        await safe_send(
            update.message.reply_text,
            card("all_account", "🗄️", "Shared Pool", "shared access",
                 tree([("Accounts", str(len(pool))), ("Busy now", str(busy)),
                       ("Free now", str(max(len(pool) - busy, 0)))])
                 + "\nUse <b>ACCESS KEY → SWITCH ACCESS</b> to see your own accounts."),
            reply_markup=main_kb(),
        )
        return MAIN_MENU

    accs = manageable_accounts(uid)
    if not accs:
        await safe_send(update.message.reply_text, _no_accounts_msg(), reply_markup=main_kb())
        return MAIN_MENU

    lines = []
    for i, (ph, info) in enumerate(accs.items(), 1):
        status = " 🟢 <i>(in call)</i>" if ph in live_state else ""
        lines.append(f"<b>#{i}</b> {html_escape(info.get('name', ph))}{status}\n"
                     f"     📱 <code>{html_escape(ph)}</code>")
    body = tree([("Total", str(len(accs)))]) + "\n" + "\n".join(lines[:40])
    if len(lines) > 40:
        body += f"\n… and {len(lines) - 40} more"
    buttons = [[ib("remove", f"Remove {ph}", f"remove:{ph}", style="danger")] for ph in list(accs)[:20]]
    buttons.append([ib("export", "Export", "acc:export", style="primary"),
                    ib("remove", "Remove All", "remove_all", style="danger")])
    await safe_send(
        update.message.reply_text,
        card("all_account", "🗄️", "All Accounts", "personal access" if not is_admin_user(uid) else "shared pool", body),
        reply_markup=InlineKeyboardMarkup(buttons),
    )
    return MAIN_MENU


# ─── EXPORT / IMPORT ──────────────────────────────────────────────────────────
async def export_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    if not has_access_uid(uid):
        await q.answer("⛔ Access required", show_alert=True)
        return
    await q.answer("📤 Preparing file...")
    ok, _ = await _send_export(q.message.reply_document, uid)
    if not ok:
        await q.answer("Nothing to export yet.", show_alert=True)


async def _send_export(send_doc, uid: int):
    accs = {p: {"name": i.get("name", p), "session": i.get("session", "")}
            for p, i in manageable_accounts(uid).items()}
    if not accs:
        return False, 0
    data = json.dumps(accs, indent=2, ensure_ascii=False).encode("utf-8")
    fname = f"fs-vc-joiner-accounts-{len(accs)}-{datetime.now().strftime('%Y%m%d-%H%M')}.json"
    await send_doc(
        document=io.BytesIO(data), filename=fname,
        caption=f"📤 Exported {len(accs)} accounts.\n⚠️ Contains session strings — keep it private.",
        reply_markup=main_kb(uid),
    )
    return True, len(accs)


async def export_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """BOT EXPORT button (admin keyboard)."""
    ok, _ = await _send_export(update.message.reply_document, update.effective_user.id)
    if not ok:
        await safe_send(update.message.reply_text, _no_accounts_msg(), reply_markup=main_kb())
    return MAIN_MENU


async def import_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """BOT IMPORT button (admin keyboard)."""
    ctx.user_data.pop("await", None)
    await safe_send(
        update.message.reply_text,
        card("add_import", "📥", "Bot Import", "restore accounts from a file",
             "Send the exported <code>.json</code> file here 👇\n"
             "<i>(the file you get from BOT EXPORT)</i>\n\nSend /cancel to abort."),
    )
    return WAIT_IMPORT


async def got_import_file(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not has_access(update):
        return ConversationHandler.END
    uid = update.effective_user.id
    if update.message and update.message.text and is_menu_button(update.message.text):
        return await menu_handler(update, ctx)

    doc = update.message.document if update.message else None
    if not doc:
        await update.message.reply_text("⚠️ Please upload the exported .json file, or send /cancel.")
        return WAIT_IMPORT

    try:
        tg_file = await doc.get_file()
        buf = io.BytesIO()
        await tg_file.download_to_memory(buf)
        data = json.loads(buf.getvalue().decode("utf-8"))
        entries, invalid = parse_import_data(data)
    except Exception as e:
        await update.message.reply_text(
            f"❌ Could not read that file ({type(e).__name__}). Upload the file made by EXPORT.",
            reply_markup=main_kb(),
        )
        return MAIN_MENU

    if not entries:
        await update.message.reply_text("⚠️ No valid accounts found in this file.", reply_markup=main_kb())
        return MAIN_MENU

    accs = load_accounts()
    added = skipped = over = 0
    mx = max_own_accounts(uid)
    own_now = len(user_accounts(uid))
    for phone, info in entries.items():
        if phone in accs:
            skipped += 1
            continue
        if not is_admin_user(uid) and mx and own_now >= mx:
            over += 1
            continue
        entry = {"name": info["name"], "session": info["session"], "owner": uid}
        if is_admin_user(uid):
            entry["pool"] = True
        else:
            own_now += 1
        accs[phone] = entry
        added += 1
    if added:
        save_accounts(accs)
        log_event(f"📥 imported {added} accounts", uid)

    await safe_send(
        update.message.reply_text,
        card("add_import", "📥", "Import Done", "accounts restored",
             tree([("Added", str(added)), ("Already saved", str(skipped)),
                   ("Over limit", str(over)), ("Invalid", str(invalid)),
                   ("Your Accounts", account_count_text(uid))])),
        reply_markup=main_kb(),
    )
    return MAIN_MENU


# ─── REMOVE ACCOUNT CALLBACKS ─────────────────────────────────────────────────
async def remove_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    phone = q.data.split(":", 1)[1]
    if not has_access_uid(uid) or not can_manage_acc(uid, phone):
        await q.answer("⛔ Not allowed", show_alert=True)
        return
    await q.answer()
    info = load_accounts().get(phone)
    if not info:
        await q.edit_message_text("⚠️ Account not found.")
        return
    await safe_send(
        q.edit_message_text,
        card("remove", "🗑️", "Confirm Remove", "this cannot be undone",
             tree([("Name", html_escape(info.get("name", phone))), ("Phone", f"<code>{html_escape(phone)}</code>")])
             + "\nRemove this account?"),
        reply_markup=InlineKeyboardMarkup([[
            ib("confirm", "Yes, Remove", f"confirm_remove:{phone}", style="success"),
            ib("cancel", "Cancel", "cancel_remove", style="danger"),
        ]]),
    )


async def remove_all_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    if not has_access_uid(uid):
        await q.answer("⛔ Access required", show_alert=True)
        return
    await q.answer()
    n = len(manageable_accounts(uid))
    await safe_send(
        q.edit_message_text,
        card("remove", "🗑️", "Confirm Remove All", "this cannot be undone",
             f"This will remove all <b>{n}</b> accounts permanently."),
        reply_markup=InlineKeyboardMarkup([[
            ib("confirm", "Yes, Remove All", "confirm_remove_all", style="success"),
            ib("cancel", "Cancel", "cancel_remove", style="danger"),
        ]]),
    )


async def _purge_account_runtime(phone: str):
    _stop_watchdog(phone)
    _drop_engine(phone)
    live_state.pop(phone, None)
    live_handlers.pop(phone, None)
    client = active_clients.pop(phone, None)
    if client:
        try:
            await client.disconnect()
        except Exception:
            pass


async def confirm_remove_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    phone = q.data.split(":", 1)[1]
    if not has_access_uid(uid) or not can_manage_acc(uid, phone):
        await q.answer("⛔ Not allowed", show_alert=True)
        return
    await q.answer()
    accs = load_accounts()
    info = accs.pop(phone, None)
    if info is None:
        await q.edit_message_text("⚠️ Account not found.")
        return
    await _purge_account_runtime(phone)
    save_accounts(accs)
    log_event(f"🗑️ account {info.get('name', phone)} removed", uid)
    await safe_send(
        q.edit_message_text,
        card("ok", "✅", "Account Removed", "done",
             tree([("Removed", html_escape(info.get("name", phone))),
                   ("Your Accounts", account_count_text(uid))])),
    )


async def confirm_remove_all_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    if not has_access_uid(uid):
        await q.answer("⛔ Access required", show_alert=True)
        return
    await q.answer()
    mine = manageable_accounts(uid)
    accs = load_accounts()
    for phone in list(mine):
        await _purge_account_runtime(phone)
        accs.pop(phone, None)
    save_accounts(accs)
    log_event(f"🗑️ removed {len(mine)} accounts", uid)
    await safe_send(
        q.edit_message_text,
        card("ok", "✅", "All Accounts Removed", "done", f"Removed <b>{len(mine)}</b> accounts."),
    )


async def cancel_remove_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await q.edit_message_text("❌ Cancelled.")


# ─── JOIN LIVE FLOW ───────────────────────────────────────────────────────────
async def live_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    ctx.user_data.pop("await", None)
    _cancel_live_prep(ctx)
    if not accounts_for(uid):
        await safe_send(update.message.reply_text, _no_accounts_msg(), reply_markup=main_kb())
        return MAIN_MENU

    await safe_send(
        update.message.reply_text,
        card(
            "cam", "🎧", "Voice Join", "join a live voice chat",
            "Send the username or Chat ID.\n\n"
            + bullets([
                "<b>Public</b> : @username or https://t.me/username",
                "<b>Private</b> : Chat ID (e.g. <code>-1001234567890</code>) or https://t.me/c/1234567890",
                "<b>Invite link</b> : https://t.me/+xxxxxxxx",
            ])
            + "\n\n⚠️ For private groups / channels the accounts must be members first — "
              "use <b>JOIN CH/GRP</b> if needed.\n\nSend /cancel to abort.",
        ),
    )
    return WAIT_LINK


# ─── SPEED ENGINE (parallel joins) ────────────────────────────────────────────
JOIN_CONCURRENCY = max(1, _env_int("JOIN_CONCURRENCY", 12))     # accounts handled at the same time
LIVE_CHECK_TIMEOUT = 12                                         # seconds to look for the live call
_me_cache: dict = {}


def _swallow(task):
    """Never leave an un-retrieved exception on a background task."""
    if not task.cancelled():
        task.exception()


async def _get_me(phone: str, client):
    me = _me_cache.get(phone)
    if me is None:
        me = await asyncio.wait_for(client.get_me(), timeout=15)
        _me_cache[phone] = me
    return me


async def _prep_account(phone: str, info: dict, link: str):
    """Connect the account and make it enter the target chat. Returns (client, entity)."""
    client = await asyncio.wait_for(get_client(phone, info["session"]), timeout=25)
    entity = await asyncio.wait_for(_resolve_and_join(client, link), timeout=25)
    if entity is None:
        raise ValueError("invalid link or no access")
    return client, entity


async def _find_call(client, entity):
    """The active group call of a chat, or None."""
    try:
        if isinstance(entity, Channel):
            full = await asyncio.wait_for(client(GetFullChannelRequest(entity)), timeout=10)
        else:
            full = await asyncio.wait_for(client(GetFullChatRequest(entity.id)), timeout=10)
        return getattr(full.full_chat, "call", None)
    except Exception:
        try:
            full = await asyncio.wait_for(client(GetFullChatRequest(entity.id)), timeout=10)
            return getattr(full.full_chat, "call", None)
        except Exception:
            return None


def _cancel_live_prep(ctx):
    tasks = ctx.user_data.pop("live_prep", None) or {}
    for t in tasks.values():
        if not t.done():
            t.cancel()


def _fmt_secs(s: float) -> str:
    return f"{s:.1f}s"


async def got_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Fast target check: every account is prepared in parallel and the first account that
    reaches the chat tells us whether a live is running (usually 2-5 seconds)."""
    if not has_access(update):
        return ConversationHandler.END
    uid = update.effective_user.id
    link = (update.message.text or "").strip()
    if is_menu_button(link):
        return await menu_handler(update, ctx)

    t0 = time.monotonic()
    ctx.user_data["live_link"] = link
    _cancel_live_prep(ctx)
    accs = accounts_for(uid)
    if not accs:
        await safe_send(update.message.reply_text, _no_accounts_msg(), reply_markup=main_kb())
        return MAIN_MENU

    status_msg = await update.message.reply_text("⏳ Checking the target...")
    sem = asyncio.Semaphore(JOIN_CONCURRENCY)

    async def prep(phone):
        async with sem:
            return await _prep_account(phone, accs[phone], link)

    tasks = {p: asyncio.create_task(prep(p)) for p in accs}
    for t in tasks.values():
        t.add_done_callback(_swallow)
    ctx.user_data["live_prep"] = tasks
    inv = {t: p for p, t in tasks.items()}

    errors = []
    call = None
    pending = set(tasks.values())
    ok_count = 0
    no_live = False
    deadline = t0 + LIVE_CHECK_TIMEOUT
    while pending and call is None and not no_live and time.monotonic() < deadline:
        done, pending = await asyncio.wait(
            pending, timeout=max(0.1, deadline - time.monotonic()), return_when=asyncio.FIRST_COMPLETED
        )
        for t in done:
            phone = inv[t]
            try:
                client, entity = t.result()
            except FloodWaitError as e:
                errors.append(f"{phone}: FloodWait {e.seconds}s")
                _incident("flood", phone, f"FloodWait {e.seconds}s")
                continue
            except Exception as e:
                errors.append(f"{phone}: {type(e).__name__}: {e}")
                continue
            ok_count += 1
            if call is None and not no_live:
                call = await _find_call(client, entity)
                if call is None:
                    no_live = True

    if call is None:
        _cancel_live_prep(ctx)
        if no_live:
            await safe_send(
                status_msg.edit_text,
                card("shield", "🛡️", "No Active Live", "nothing to join",
                     "No live / voice chat is running in that chat.\nStart the live first, then send the link again."
                     + (f"\n\n⚡ Checked in <b>{_fmt_secs(time.monotonic() - t0)}</b>")),
            )
        else:
            detail = "\n".join(f"• {html_escape(x)}" for x in _fmt_errors(errors, 5)) or "• Unknown error"
            await safe_send(
                status_msg.edit_text,
                card("shield", "🛡️", "Join Failed", "no account could enter the target",
                     f"🔎 <b>Reason</b>\n{detail}"),
            )
        return MAIN_MENU

    chat_now = update.effective_chat.id
    eligible = [p for p in accs if _phone_free(p, chat_now)]
    lim = user_limit(uid)
    if lim:
        eligible = eligible[:lim]
    if not eligible:
        _cancel_live_prep(ctx)
        await safe_send(
            status_msg.edit_text,
            card("shield", "🛡️", "Accounts Busy", "all accounts are in another live",
                 "Every available account is busy right now. Please try again in a moment."),
        )
        return MAIN_MENU

    check_secs = time.monotonic() - t0
    ctx.user_data["live_group_phones"] = eligible
    ctx.user_data["live_call"] = call
    ctx.user_data["live_check_secs"] = check_secs

    await safe_send(
        status_msg.edit_text,
        card("ok", "✅", "Live Found", "target checked",
             tree([("Check speed", f"⚡ {_fmt_secs(check_secs)}"),
                   ("Accounts ready", str(len(eligible)))])
             + f"\nHow many accounts should join the voice chat? <b>(1-{len(eligible)})</b>\n\n"
               "Send /cancel to abort."),
    )
    return WAIT_COUNT


async def got_count(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not has_access(update):
        return ConversationHandler.END
    text = (update.message.text or "").strip()
    if is_menu_button(text):
        return await menu_handler(update, ctx)

    uid = update.effective_user.id
    group_phones = ctx.user_data.get("live_group_phones") or list(accounts_for(uid).keys())
    max_n = len(group_phones)
    try:
        n = int(text)
        if not 1 <= n <= max_n:
            raise ValueError
    except ValueError:
        await safe_send(update.message.reply_text,
                        f"⚠️ Send a valid number (1-{max_n}).\n\nSend /cancel to abort.")
        return WAIT_COUNT

    ctx.user_data["join_count"] = n
    return await _do_join(update, ctx)


def _join_progress(title: str, done: int, total: int, started: float = None) -> str:
    bar, pct = _progress_bar(done, total)
    rows = [("Joined", f"{done} / {total}")]
    if started is not None:
        rows.append(("Time", f"⚡ {_fmt_secs(time.monotonic() - started)}"))
    return card("bolt", "⏳", title, "please wait", tree(rows) + f"\n{bar} {pct}%")


async def _do_join(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    link = ctx.user_data["live_link"]
    count = ctx.user_data["join_count"]
    accs = load_accounts()
    candidates = list(ctx.user_data.get("live_group_phones") or accounts_for(uid).keys())
    prep_tasks = ctx.user_data.pop("live_prep", None) or {}
    call = ctx.user_data.get("live_call")
    check_secs = ctx.user_data.get("live_check_secs")
    chat_id = update.effective_chat.id
    t0 = time.monotonic()

    msg = await safe_send(update.message.reply_text, _join_progress("Joining Live VC", 0, count, t0))

    joined: list = []
    calls_map: dict = {}
    errors: list = []
    sem = asyncio.Semaphore(JOIN_CONCURRENCY)
    last_edit = [0.0]

    async def progress():
        now = time.monotonic()
        if now - last_edit[0] < 1.2:
            return
        last_edit[0] = now
        try:
            await safe_send(msg.edit_text, _join_progress("Joining Live VC", len(joined), count, t0))
        except Exception:
            pass

    async def join_one(phone: str) -> bool:
        info = accs.get(phone)
        if not info:
            return False
        async with sem:
            try:
                task = prep_tasks.get(phone)
                if task is not None:
                    client, entity = await asyncio.wait_for(asyncio.shield(task), timeout=40)
                else:
                    client, entity = await _prep_account(phone, info, link)

                my_call = call
                if my_call is None:
                    my_call = await _find_call(client, entity)
                if my_call is None:
                    errors.append("No active live / voice chat found — start the live first")
                    return False

                me, engine = await asyncio.gather(_get_me(phone, client), _get_engine(phone, client))
                vchat = get_peer_id(entity)
                await _engine_join(phone, engine, vchat, my_call, me, client)

                handler = _make_remute_handler(client, my_call, me.id, phone)
                client.add_event_handler(handler, events.Raw(UpdateGroupCallParticipants))
                live_handlers.setdefault(phone, []).append(handler)

                state = {
                    "engine": engine,
                    "chat_id": vchat,
                    "call": my_call,
                    "client": client,
                    "me": me,
                    "owner_chat": chat_id,
                    "since": time.time(),
                    "rejoins": 0,
                    "name": info.get("name", phone),
                }
                live_state[phone] = state
                _start_watchdog(phone, state)
                calls_map[phone] = my_call
                joined.append(phone)
                logging.info(f"[{phone}] joined live via UDP engine")
                await progress()
                return True
            except FloodWaitError as e:
                errors.append(f"{phone}: FloodWait {e.seconds}s")
                _incident("flood", phone, f"FloodWait {e.seconds}s")
            except NoActiveGroupCall:
                errors.append(f"{phone}: no active live call found")
            except MTProtoClientNotConnected:
                _drop_engine(phone)
                await _drop_client(phone)
                errors.append(f"{phone}: connection dropped — try Join Live again")
            except Exception as e:
                logging.exception(f"[{phone}] Live join failed")
                _incident("join_fail", phone, f"{type(e).__name__}")
                errors.append(f"{phone}: {type(e).__name__}: {e}")
            return False

    # waves: if some accounts fail, the next candidates fill the gap until `count` are in
    queue = list(candidates)
    while len(joined) < count and queue:
        need = count - len(joined)
        wave, queue = queue[:need], queue[need:]
        await asyncio.gather(*(join_one(p) for p in wave))

    for p, t in prep_tasks.items():        # accounts that were not needed
        if p not in joined and not t.done():
            t.cancel()

    total_secs = time.monotonic() - t0 + (check_secs or 0)
    if not joined:
        detail = "\n".join(f"• {html_escape(x)}" for x in _fmt_errors(errors, 10)) or "• Unknown reason"
        await safe_send(
            msg.edit_text,
            card("shield", "🛡️", "Live Join Failed", "nobody could enter the voice chat",
                 f"🔎 <b>Reason</b>\n{detail}"),
        )
        return MAIN_MENU

    live_sessions[chat_id] = {"phones": joined, "calls": calls_map, "link": link}
    bump_stat(uid, "live_joins", len(joined))
    log_event(f"🎧 live join x{len(joined)} in {_fmt_secs(total_secs)}", uid)
    bar, pct = _progress_bar(len(joined), count)
    party = f" {ce('party', '🎉')}" if pct == 100 else ""

    rows = [("Joined", f"{len(joined)} / {count}"), ("Total speed", f"⚡ {_fmt_secs(total_secs)}")]
    if check_secs is not None:
        rows.append(("Link check", _fmt_secs(check_secs)))
        rows.append(("Join time", _fmt_secs(time.monotonic() - t0)))
    rows.append(("Access", effective_mode(uid)))
    await safe_send(
        msg.edit_text,
        card("ok", "✅", "Live Join Req Success", "your target members joined",
             "<b>Your Target Members Live Join....</b>\n\n" + tree(rows) + f"\n{bar} {pct}%{party}"),
        reply_markup=live_inline_kb(),
    )

    if count > len(joined) and errors:
        uniq = _fmt_errors(errors, 4)
        await safe_send(
            update.message.reply_text,
            "⚠️ <b>Some accounts could not join</b>\n" + "\n".join(f"• {html_escape(x)}" for x in uniq),
            reply_markup=main_kb(),
        )
    return MAIN_MENU


# ─── JOIN CH/GRP FLOW ─────────────────────────────────────────────────────────
async def ch_join_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    ctx.user_data.pop("await", None)
    if not accounts_for(uid):
        await safe_send(update.message.reply_text, _no_accounts_msg(), reply_markup=main_kb())
        return MAIN_MENU

    await safe_send(
        update.message.reply_text,
        card(
            "join_ch", "🚀", "Join Channel / Group", "bulk join with your accounts",
            "Send the channel or group link.\n\n"
            + bullets([
                "<b>Public</b> : @username or https://t.me/username",
                "<b>Private</b> : https://t.me/+xxxxxxxx",
            ])
            + "\n\nSend /cancel to abort.",
        ),
    )
    return WAIT_CH_LINK


async def got_ch_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not has_access(update):
        return ConversationHandler.END
    uid = update.effective_user.id
    link = (update.message.text or "").strip()
    if is_menu_button(link):
        return await menu_handler(update, ctx)

    ctx.user_data["ch_link"] = link
    total = _limited(len(accounts_for(uid)))
    if total == 0:
        await safe_send(update.message.reply_text, _no_accounts_msg(), reply_markup=main_kb())
        return MAIN_MENU

    await safe_send(
        update.message.reply_text,
        card("join_ch", "🚀", "Select Account Count", "how many accounts?",
             tree([("Available accounts", str(total))])
             + f"\nHow many accounts should join? <b>(1-{total})</b>\n\nSend /cancel to abort."),
    )
    return WAIT_CH_COUNT


async def got_ch_count(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not has_access(update):
        return ConversationHandler.END
    uid = update.effective_user.id
    text = (update.message.text or "").strip()
    if is_menu_button(text):
        return await menu_handler(update, ctx)

    accs = accounts_for(uid)
    total = _limited(len(accs))
    try:
        n = int(text)
        if not 1 <= n <= total:
            raise ValueError
    except ValueError:
        await safe_send(update.message.reply_text, f"⚠️ Send a valid number (1-{total}).\n\nSend /cancel to abort.")
        return WAIT_CH_COUNT

    link = ctx.user_data["ch_link"]
    phones = list(accs.keys())[:n]
    t0 = time.monotonic()
    msg = await safe_send(update.message.reply_text, _join_progress("Joining Channel / Group", 0, n, t0))

    done_n = [0]
    errors = []
    sem = asyncio.Semaphore(JOIN_CONCURRENCY)
    last_edit = [0.0]

    async def one(phone):
        info = accs.get(phone)
        if not info:
            return
        async with sem:
            try:
                client = await asyncio.wait_for(get_client(phone, info["session"]), timeout=25)
                entity = await asyncio.wait_for(_resolve_and_join(client, link), timeout=25)
                if entity is None:
                    errors.append(f"{phone}: invalid link or no access")
                    return
                done_n[0] += 1
                now = time.monotonic()
                if now - last_edit[0] >= 1.2:
                    last_edit[0] = now
                    try:
                        await safe_send(msg.edit_text,
                                        _join_progress("Joining Channel / Group", done_n[0], n, t0))
                    except Exception:
                        pass
            except FloodWaitError as e:
                errors.append(f"{phone}: FloodWait {e.seconds}s")
                _incident("flood", phone, f"FloodWait {e.seconds}s")
            except Exception as e:
                errors.append(f"{phone}: {type(e).__name__}: {e}")

    await asyncio.gather(*(one(p) for p in phones))
    joined = done_n[0]
    secs = time.monotonic() - t0

    bar, pct = _progress_bar(joined, n)
    party = f" {ce('party', '🎉')}" if pct == 100 else ""
    if joined == 0:
        detail = "\n".join(f"• {html_escape(x)}" for x in _fmt_errors(errors, 5)) or "• Unknown error"
        await safe_send(
            msg.edit_text,
            card("shield", "🛡️", "Join Failed", "no account could join", f"🔎 <b>Reason</b>\n{detail}"),
        )
        return MAIN_MENU

    bump_stat(uid, "ch_joins", joined)
    log_event(f"🚀 channel/group join x{joined}", uid)
    await safe_send(
        msg.edit_text,
        card("ok", "✅", "Channel / Group Join Success", "done",
             tree([("Joined", f"{joined} / {n}"), ("Speed", f"⚡ {_fmt_secs(secs)}")]) + f"\n{bar} {pct}%{party}"),
    )
    if errors:
        uniq = _fmt_errors(errors, 4)
        await safe_send(
            update.message.reply_text,
            "⚠️ <b>Some accounts could not join</b>\n" + "\n".join(f"• {html_escape(x)}" for x in uniq),
            reply_markup=main_kb(),
        )
    return MAIN_MENU


# ─── LIVE CONTROLS (hand raise / leave) ───────────────────────────────────────
def _no_live_card() -> str:
    return card("shield", "🛡️", "No Active Live", "nothing to control",
                "You have no active live session.\nTap <b>JOIN LIVE</b> to start one.")


def _hand_card(success: int, fail: int) -> str:
    total = success + fail
    bar, pct = _progress_bar(success, total or 1)
    return card("hand_raise", "✋", "Hand Raise Done", "all accounts processed",
                tree([("Raised", f"{success} accounts"), ("Failed", f"{fail} accounts")])
                + f"\n{bar} {pct}%")


def _leave_card(left: int, total: int) -> str:
    bar, pct = _progress_bar(left, total or 1)
    party = f" {ce('party', '🎉')}" if pct == 100 else ""
    return card("ok", "✅", "Your Live Leave Req Success", "session ended",
                "<b>Your Target Members Live Leaving....</b>\n\n"
                + tree([("Left", f"{left} / {total}")]) + f"\n{bar} {pct}%{party}")


async def _do_hand_raise(chat_id: int, accs: dict) -> tuple:
    session = live_sessions.get(chat_id)
    if not session:
        return None, 0, 0
    sem = asyncio.Semaphore(JOIN_CONCURRENCY)

    async def one(phone):
        info = accs.get(phone)
        call = session["calls"].get(phone)
        if not info or not call:
            return False
        async with sem:
            try:
                client = await get_client(phone, info["session"])
                await client(EditGroupCallParticipantRequest(
                    call=call, participant=InputPeerSelf(), muted=True, raise_hand=True,
                ))
                return True
            except Exception as e:
                logging.warning(f"[HAND_RAISE] {phone} failed: {e}")
                return False

    res = await asyncio.gather(*(one(p) for p in session["phones"]))
    success = sum(1 for r in res if r)
    return session, success, len(res) - success


async def _do_leave(chat_id: int, accs: dict) -> int:
    session = live_sessions.get(chat_id)
    if not session:
        return -1
    sem = asyncio.Semaphore(JOIN_CONCURRENCY)
    snapshot = []
    for phone in session["phones"]:
        _stop_watchdog(phone)
        st = live_state.pop(phone, {})
        snapshot.append((phone, st.get("engine"), st.get("chat_id"), session["calls"].get(phone)))

    async def one(phone, engine, vchat, call):
        info = accs.get(phone)
        if not info:
            return False
        async with sem:
            try:
                client = await get_client(phone, info["session"])
                for h in live_handlers.pop(phone, []):
                    try:
                        client.remove_event_handler(h)
                    except Exception:
                        pass
                if engine is not None and vchat is not None:
                    try:
                        await engine.leave_call(vchat)
                    except NotInCallError:
                        pass
                elif call:
                    await client(LeaveGroupCallRequest(call=call, source=0))
                return True
            except Exception as e:
                logging.error(f"[LEAVE] {phone}: {e}")
                return False

    res = await asyncio.gather(*(one(*s) for s in snapshot))
    live_sessions.pop(chat_id, None)
    return sum(1 for r in res if r)


async def live_hand_raise_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not has_access_uid(q.from_user.id):
        await q.answer("⛔ Access required!", show_alert=True)
        return
    await q.answer("✋ Raising hands...")
    session, success, fail = await _do_hand_raise(q.message.chat_id, load_accounts())
    if session is None:
        await safe_send(q.message.reply_text, _no_live_card(), reply_markup=main_kb())
        return
    await safe_send(q.message.reply_text, _hand_card(success, fail), reply_markup=main_kb())


async def _leave_and_reply(send_fn, chat_id: int, edit_markup=None):
    total = len((live_sessions.get(chat_id) or {}).get("phones", []))
    left = await _do_leave(chat_id, load_accounts())
    if left == -1:
        await safe_send(send_fn, _no_live_card(), reply_markup=main_kb())
        return
    await safe_send(send_fn, _leave_card(left, total), reply_markup=main_kb())


async def live_leave_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not has_access_uid(q.from_user.id):
        await q.answer("⛔ Access required!", show_alert=True)
        return
    await q.answer("🔌 Leaving live...")
    try:
        await q.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    await _leave_and_reply(q.message.reply_text, q.message.chat_id)


async def leave_live_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _leave_and_reply(update.message.reply_text, update.effective_chat.id)
    return MAIN_MENU


async def cmd_raise(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not has_access(update):
        return
    session, success, fail = await _do_hand_raise(update.effective_chat.id, load_accounts())
    if session is None:
        await safe_send(update.message.reply_text, _no_live_card(), reply_markup=main_kb())
        return
    await safe_send(update.message.reply_text, _hand_card(success, fail), reply_markup=main_kb())


async def cmd_leave(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not has_access(update):
        return
    await _leave_and_reply(update.message.reply_text, update.effective_chat.id)


async def _warm_all():
    """Connect every saved account (and pre-start its call engine) in the background, so the first
    JOIN LIVE after a restart is just as fast as the later ones."""
    if _env("WARM_CLIENTS", "1") == "0":
        return
    items = list(load_accounts().items())
    if not items:
        return
    eng_max = _env_int("WARM_ENGINES_MAX", 40)
    sem = asyncio.Semaphore(4)
    ready = [0]

    async def one(i, phone, info):
        async with sem:
            try:
                c = await asyncio.wait_for(get_client(phone, info["session"]), timeout=40)
                ready[0] += 1
                if i < eng_max:
                    await asyncio.wait_for(_get_engine(phone, c), timeout=40)
            except Exception as e:
                logging.info(f"[WARM] {phone}: {type(e).__name__}")

    await asyncio.gather(*(one(i, p, inf) for i, (p, inf) in enumerate(items)))
    logging.info(f"[WARM] {ready[0]}/{len(items)} accounts ready")


# ─── INCIDENT TRACKING & HEALTH CACHE (feeds the dashboard) ───────────────────
INCIDENTS: list = []      # (timestamp, kind, phone, text) - last 24h only
HEALTH_CACHE: dict = {}   # phone -> {"ok": bool, "ts": float, "err": str}


def _incident(kind: str, phone: str, text: str = ""):
    now = time.time()
    INCIDENTS.append((now, kind, phone, text))
    cutoff = now - 86400
    while INCIDENTS and INCIDENTS[0][0] < cutoff:
        INCIDENTS.pop(0)
    if len(INCIDENTS) > 5000:
        del INCIDENTS[:1000]


# ─── SEND REACT ───────────────────────────────────────────────────────────────
REACT_EMOJIS = ["👍", "❤️", "🔥", "🎉", "😁", "🤩", "👏", "💯", "😢", "👎", "😱", "🙏"]


def _parse_post_link(text: str):
    """Returns (peer, msg_id) or None. peer = username (str) or -100xxxxxxxxxx (int)."""
    t = (text or "").strip()
    m = re.search(r"t\.me/c/(\d+)/(?:\d+/)?(\d+)", t)
    if m:
        return int("-100" + m.group(1)), int(m.group(2))
    m = re.search(r"t\.me/([A-Za-z0-9_]{4,})/(?:\d+/)?(\d+)", t)
    if m and m.group(1).lower() not in ("c", "joinchat", "addstickers"):
        return m.group(1), int(m.group(2))
    return None


async def _react_entity(client, peer):
    if isinstance(peer, str):
        return await client.get_entity(peer)
    real = int(str(peer)[4:])
    try:
        return await client.get_entity(PeerChannel(real))
    except Exception:
        await client.get_dialogs(limit=150)          # fills the entity cache
        return await client.get_entity(PeerChannel(real))


async def _react_one(phone: str, info: dict, peer, msg_id: int, emoji: str):
    client = await get_client(phone, info["session"])
    entity = await _react_entity(client, peer)
    req = SendReactionRequest(peer=entity, msg_id=msg_id, reaction=[ReactionEmoji(emoticon=emoji)])
    try:
        await client(req)
    except Exception as e:
        low = str(e).upper()
        if "PARTICIPANT" in low or "CHANNEL_PRIVATE" in low:
            await client(JoinChannelRequest(entity))
            await client(req)
        else:
            raise


async def react_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    ctx.user_data.pop("await", None)
    ctx.user_data.pop("react", None)
    if not accounts_for(uid):
        await safe_send(update.message.reply_text, _no_accounts_msg(), reply_markup=main_kb())
        return MAIN_MENU
    ctx.user_data["await"] = {"t": "react_link"}
    await safe_send(
        update.message.reply_text,
        card("send_react", "✨", "Send React", "react with all your accounts",
             "Send the <b>post link</b> you want to react to.\n\n"
             + bullets([
                 "<b>Public</b> : https://t.me/channelname/123",
                 "<b>Private</b> : https://t.me/c/1234567890/123 <i>(accounts must be members)</i>",
             ])
             + "\n\nSend /cancel to abort."),
    )
    return MAIN_MENU


async def await_react_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE, aw: dict):
    msg = update.effective_message
    parsed = _parse_post_link(msg.text or "")
    if not parsed:
        ctx.user_data["await"] = aw
        await safe_send(msg.reply_text, "⚠️ That does not look like a post link.\n"
                                        "Example: <code>https://t.me/channelname/123</code>\n\nSend /cancel to abort.")
        return
    ctx.user_data["react"] = {"peer": parsed[0], "msg_id": parsed[1], "link": (msg.text or "").strip()}
    rows, row = [], []
    for i, e in enumerate(REACT_EMOJIS):
        row.append(Btn(e, callback_data=f"rx:e:{i}"))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([ib("cancel", "Cancel", "rx:x", style="danger")])
    await safe_send(
        msg.reply_text,
        card("send_react", "✨", "Pick a Reaction", "tap one emoji",
             tree([("Post", f"<code>{html_escape(str(parsed[0]))}/{parsed[1]}</code>")])
             + "\nChoose the reaction to send 👇"),
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def react_pick_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    if not has_access_uid(uid):
        await q.answer("⛔ Access required", show_alert=True)
        return
    if q.data == "rx:x":
        ctx.user_data.pop("react", None)
        ctx.user_data.pop("await", None)
        await q.answer("Cancelled")
        try:
            await q.message.delete()
        except Exception:
            pass
        return
    data = ctx.user_data.get("react")
    if not data:
        await q.answer("Session expired — tap SEND REACT again.", show_alert=True)
        return
    try:
        emoji = REACT_EMOJIS[int(q.data.split(":")[2])]
    except (IndexError, ValueError):
        await q.answer()
        return
    data["emoji"] = emoji
    total = _limited(len(accounts_for(uid)))
    ctx.user_data["await"] = {"t": "react_count"}
    await q.answer(f"{emoji} selected")
    try:
        await q.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    await safe_send(
        q.message.reply_text,
        card("send_react", "✨", "How Many Accounts?", f"reaction {emoji}",
             tree([("Available accounts", str(total))])
             + f"\nHow many accounts should react? <b>(1-{total})</b>\n\nSend /cancel to abort."),
    )


async def await_react_count(update: Update, ctx: ContextTypes.DEFAULT_TYPE, aw: dict):
    uid = update.effective_user.id
    msg = update.effective_message
    data = ctx.user_data.get("react")
    accs = accounts_for(uid)
    total = _limited(len(accs))
    if not data or not data.get("emoji"):
        await msg.reply_text("Session expired — tap SEND REACT again.", reply_markup=main_kb())
        return
    try:
        n = int((msg.text or "").strip())
        if not 1 <= n <= total:
            raise ValueError
    except ValueError:
        ctx.user_data["await"] = aw
        await safe_send(msg.reply_text, f"⚠️ Send a valid number (1-{total}).\n\nSend /cancel to abort.")
        return

    phones = list(accs.keys())[:n]
    emoji = data["emoji"]
    t0 = time.monotonic()
    status = await safe_send(msg.reply_text, _join_progress("Sending Reactions", 0, n, t0))
    ok_n = [0]
    errors = []
    sem = asyncio.Semaphore(JOIN_CONCURRENCY)

    async def one(phone):
        async with sem:
            try:
                await _react_one(phone, accs[phone], data["peer"], data["msg_id"], emoji)
                ok_n[0] += 1
            except FloodWaitError as e:
                errors.append(f"{phone}: FloodWait {e.seconds}s")
                _incident("flood", phone, f"FloodWait {e.seconds}s")
            except Exception as e:
                errors.append(f"{phone}: {type(e).__name__}")

    await asyncio.gather(*(one(p) for p in phones))
    ok = ok_n[0]
    secs = time.monotonic() - t0

    ctx.user_data.pop("react", None)
    bar, pct = _progress_bar(ok, n)
    bump_stat(uid, "reacts", ok)
    log_event(f"✨ reacted {emoji} x{ok}", uid)
    party = f" {ce('party', '🎉')}" if pct == 100 else ""
    await safe_send(
        status.edit_text,
        card("ok" if ok else "shield", "✅" if ok else "🛡️", "React Done" if ok else "React Failed",
             f"reaction {emoji}",
             tree([("Sent", f"{ok} / {n}"), ("Failed", str(n - ok)), ("Speed", f"⚡ {_fmt_secs(secs)}")])
             + f"\n{bar} {pct}%{party}"),
    )
    if errors:
        uniq = _fmt_errors(errors, 4)
        await safe_send(
            msg.reply_text,
            "⚠️ <b>Some accounts failed</b>\n" + "\n".join(f"• {html_escape(x)}" for x in uniq),
            reply_markup=main_kb(),
        )


# ─── DASHBOARD (Command Center) ───────────────────────────────────────────────
def _bar(frac: float, width: int = 10, fill: str = "▓", empty: str = "░") -> str:
    frac = max(0.0, min(1.0, frac))
    n = int(round(frac * width))
    return fill * n + empty * (width - n)


def _spark(counts: list) -> str:
    chars = "▁▂▃▄▅▆▇█"
    mx = max(counts) if counts else 0
    if mx == 0:
        return "▁" * len(counts)
    return "".join(chars[min(7, int(c / mx * 7))] if c else "▁" for c in counts)


def dash_scope(uid: int) -> dict:
    """Accounts shown on the dashboard for this user."""
    return accounts_for(uid)


def _masked_view(uid: int) -> bool:
    """Normal users on the shared pool never see names / numbers."""
    return effective_mode(uid) == "shared" and not is_admin_user(uid)


def _acc_label(uid: int, idx: int, phone: str, info: dict) -> str:
    if _masked_view(uid):
        return f"Account #{idx}"
    return f"{html_escape(info.get('name', phone))} · <code>{html_escape(_mask_phones(phone))}</code>"


def _in_call_phones(uid: int, scope: dict) -> list:
    out = []
    for p in scope:
        st = live_state.get(p)
        if not st:
            continue
        if is_admin_user(uid) or st.get("owner_chat") == uid or not _masked_view(uid):
            out.append(p)
    return out


def _incidents_for(scope: dict, since: float = 86400) -> list:
    cutoff = time.time() - since
    keys = set(scope)
    return [i for i in INCIDENTS if i[0] >= cutoff and i[2] in keys]


def dash_text(uid: int) -> str:
    scope = dash_scope(uid)
    total = len(scope)
    in_call = _in_call_phones(uid, scope)
    connected = sum(1 for p in scope if p in active_clients)
    known = [HEALTH_CACHE[p] for p in scope if p in HEALTH_CACHE]
    health_pct = int(100 * sum(1 for h in known if h["ok"]) / len(known)) if known else (100 if total else 0)
    inc = _incidents_for(scope)
    now = time.time()
    buckets = [0] * 12
    for ts, *_ in inc:
        b = min(11, int((now - ts) // 7200))
        buckets[11 - b] += 1
    targets = len([1 for cid, s in live_sessions.items()
                   if is_admin_user(uid) or cid == uid])
    rows = [
        ("System", "Online"),
        ("Uptime", _ago_uptime()),
        ("Targets", f"{targets} · in call {len(in_call)}"),
    ]
    if is_admin_user(uid):
        c = _count_users()
        rows.append(("Users", f"{c['approved']} approved · {c['pending']} pending"))
    mode = effective_mode(uid)
    rows.append(("Access", mode))
    pre = (
        f"Fleet   {_bar(connected / total if total else 0)}  {connected}/{total}\n"
        f"Health  {_bar(health_pct / 100, fill='█')}  {health_pct}\n"
        f"Voice   {_bar(len(in_call) / total if total else 0, fill='●', empty='·')}  "
        f"{'idle' if not in_call else str(len(in_call)) + ' in call'}"
    )
    return (
        card("dashboard", "🛰️", "FS VC JOINER", "Command Center", tree(rows))
        + f"\n<pre>{pre}</pre>\n"
        f"24h  {_spark(buckets)}\n\n"
        f"▲ <b>{len(inc)}</b> incident(s) in 24h · auto-handled\n"
        f"<i>Updated {datetime.now(BD_TZ).strftime('%H:%M:%S')}</i>"
    )


def dash_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [ib("fleet", "FLEET", "dash:fleet", style="danger"),
         ib("voice_ops", "VOICE OPS", "dash:voice", style="success")],
        [ib("health", "HEALTH", "dash:health", style="danger"),
         ib("activity", "ACTIVITY", "dash:activity", style="danger")],
        [ib("alerts", "ALERTS", "dash:alerts", style="success")],
        [ib("live_monitor", "LIVE MONITOR", "dash:monitor", style="danger"),
         ib("refresh", "REFRESH", "dash:home", style="danger")],
    ])


def _dash_back(extra=None) -> InlineKeyboardMarkup:
    rows = [list(extra)] if extra else []
    rows.append([ib("back", "Back", "dash:home", style="primary"),
                 ib("refresh", "Refresh", "dash:home", style="danger")])
    return InlineKeyboardMarkup(rows)


async def dash_open(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    await safe_send(update.message.reply_text, dash_text(uid), reply_markup=dash_kb())
    return MAIN_MENU


async def _dash_edit(q, text: str, kb):
    try:
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


def _fleet_text(uid: int) -> str:
    scope = dash_scope(uid)
    if not scope:
        return card("fleet", "📡", "Fleet", "no accounts", _no_accounts_msg().split(SEP, 1)[-1].strip())
    lines = []
    for i, (ph, info) in enumerate(scope.items(), 1):
        if ph in live_state:
            icon, st = "🟢", "in call"
        elif ph in HEALTH_CACHE and not HEALTH_CACHE[ph]["ok"]:
            icon, st = "🔴", "dead session"
        elif ph in active_clients:
            icon, st = "🔵", "connected"
        else:
            icon, st = "⚪", "idle"
        lines.append(f"{icon} <b>{i}.</b> {_acc_label(uid, i, ph, info)} — <i>{st}</i>")
    body = tree([("Accounts", str(len(scope))),
                 ("Connected", str(sum(1 for p in scope if p in active_clients))),
                 ("In call", str(len(_in_call_phones(uid, scope))))]) + "\n" + "\n".join(lines[:30])
    if len(lines) > 30:
        body += f"\n… and {len(lines) - 30} more"
    body += "\n\n🟢 in call · 🔵 connected · ⚪ idle · 🔴 dead"
    return card("fleet", "📡", "Fleet", "your accounts", body)


def _voice_text(uid: int) -> str:
    sess = live_sessions.get(uid)
    if not sess:
        extra = ""
        if is_admin_user(uid) and live_sessions:
            extra = f"\n\nOther live sessions running: <b>{len(live_sessions)}</b>"
        return card("voice_ops", "🎙️", "Voice Ops", "no active live",
                    "You have no active live session.\nTap <b>JOIN LIVE</b> to start one." + extra)
    link = html_escape(str(sess.get("link", ""))[:60])
    return card("voice_ops", "🎙️", "Voice Ops", "your live session",
                tree([("Accounts in call", str(len(sess["phones"]))),
                      ("Target", f"<code>{link}</code>")]))


def _voice_kb(uid: int) -> InlineKeyboardMarkup:
    rows = []
    if live_sessions.get(uid):
        rows.append([ib("hand_raise", "Hand Raise All", "dash:hand", style="success"),
                     ib("leave_live", "Leave Live", "dash:leave", style="danger")])
    if is_admin_user(uid) and live_sessions:
        rows.append([ib("leave_live", "Leave All Sessions", "dash:leaveall", style="danger")])
    rows.append([ib("back", "Back", "dash:home", style="primary"),
                 ib("refresh", "Refresh", "dash:voice", style="danger")])
    return InlineKeyboardMarkup(rows)


def _monitor_text(uid: int) -> str:
    scope = dash_scope(uid)
    rows = []
    for i, p in enumerate(_in_call_phones(uid, scope), 1):
        st = live_state[p]
        up = int(time.time() - st.get("since", time.time()))
        h, rem = divmod(up, 3600)
        m, s = divmod(rem, 60)
        upt = f"{h}h {m}m" if h else f"{m}m {s}s"
        label = _acc_label(uid, i, p, scope[p])
        rows.append(f"🟢 <b>{i}.</b> {label}\n      ⏱ {upt} · 🔁 {st.get('rejoins', 0)} rejoin(s)")
    if not rows:
        return card("live_monitor", "📺", "Live Monitor", "nothing running",
                    "No account is in a call right now.")
    return card("live_monitor", "📺", "Live Monitor", "real-time view",
                tree([("In call", str(len(rows)))]) + "\n" + "\n".join(rows[:25])
                + f"\n\n<i>Updated {datetime.now(BD_TZ).strftime('%H:%M:%S')}</i>")


def _activity_text(uid: int) -> str:
    items = [a for a in ACTIVITY if is_admin_user(uid) or a.get("u") == uid][-12:][::-1]
    if not items:
        return card("activity", "📜", "Activity", "recent events", "<i>No activity yet.</i>")
    body = "\n".join(f"<code>{fmt_ts(a['t'])}</code>\n{html_escape(a['e'])}\n" for a in items)
    return card("activity", "📜", "Activity", "recent events", body)


def _alerts_text(uid: int) -> str:
    scope = dash_scope(uid)
    alerts = []
    dead = [p for p in scope if p in HEALTH_CACHE and not HEALTH_CACHE[p]["ok"]]
    for i, p in enumerate(dead, 1):
        alerts.append(f"🔴 Dead session · {_acc_label(uid, i, p, scope[p])}")
    hour = _incidents_for(scope, 3600)
    counts = {}
    for _, kind, _, _ in hour:
        counts[kind] = counts.get(kind, 0) + 1
    names = {"rejoin_fail": "Rejoin failures", "flood": "Flood waits", "join_fail": "Join failures",
             "call_end": "Calls ended"}
    for kind, n in counts.items():
        if kind in names:
            alerts.append(f"⚠️ {names[kind]} (last hour) : <b>{n}</b>")
    if not alerts:
        return card("alerts", "🔔", "Alerts", "all clear", "✅ <b>No active alerts.</b> Everything looks healthy.")
    return card("alerts", "🔔", "Alerts", f"{len(alerts)} active", "\n".join(alerts))


async def _health_run(uid: int, q) -> str:
    scope = dash_scope(uid)
    if not scope:
        return card("health", "💚", "Health", "no accounts", "Nothing to check yet.")
    sem = asyncio.Semaphore(4)

    async def check(phone, info):
        async with sem:
            try:
                c = await asyncio.wait_for(get_client(phone, info["session"]), timeout=25)
                await asyncio.wait_for(c.get_me(), timeout=15)
                HEALTH_CACHE[phone] = {"ok": True, "ts": time.time(), "err": ""}
            except Exception as e:
                HEALTH_CACHE[phone] = {"ok": False, "ts": time.time(), "err": type(e).__name__}
                _incident("dead_session", phone, type(e).__name__)

    items = list(scope.items())[:30]
    await asyncio.gather(*(check(p, i) for p, i in items))
    ok = sum(1 for p, _ in items if HEALTH_CACHE[p]["ok"])
    lines = []
    for i, (p, info) in enumerate(items, 1):
        h = HEALTH_CACHE[p]
        lines.append(f"{'✅' if h['ok'] else '🔴'} <b>{i}.</b> {_acc_label(uid, i, p, info)}"
                     + ("" if h["ok"] else f" — <i>{html_escape(h['err'])}</i>"))
    pct = int(100 * ok / len(items))
    return card("health", "💚", "Health", "session check",
                tree([("Checked", str(len(items))), ("Healthy", str(ok)), ("Dead", str(len(items) - ok))])
                + f"\n{_bar(pct / 100, fill='█')} {pct}%\n\n" + "\n".join(lines))


async def dash_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    if not has_access_uid(uid):
        await q.answer("⛔ Access required", show_alert=True)
        return
    action = q.data.split(":", 1)[1]
    toast = ""
    try:
        if action == "home":
            await _dash_edit(q, dash_text(uid), dash_kb())
        elif action == "fleet":
            await _dash_edit(q, _fleet_text(uid), _dash_back())
        elif action == "voice":
            await _dash_edit(q, _voice_text(uid), _voice_kb(uid))
        elif action == "monitor":
            await _dash_edit(q, _monitor_text(uid), _dash_back([ib("refresh", "Refresh", "dash:monitor", style="danger")]))
        elif action == "activity":
            await _dash_edit(q, _activity_text(uid), _dash_back())
        elif action == "alerts":
            dead = [p for p in dash_scope(uid) if p in HEALTH_CACHE and not HEALTH_CACHE[p]["ok"]]
            extra = [ib("remove", "Remove Dead", "dash:rmdead", style="danger")] if dead else None
            await _dash_edit(q, _alerts_text(uid), _dash_back(extra))
        elif action == "health":
            await q.answer("🩺 Checking sessions...")
            await _dash_edit(q, card("health", "💚", "Health", "checking", "⏳ Checking every account..."), None)
            text = await _health_run(uid, q)
            await _dash_edit(q, text, _dash_back([ib("refresh", "Re-check", "dash:health", style="success")]))
            return
        elif action == "hand":
            session, success, fail = await _do_hand_raise(uid, load_accounts())
            toast = f"✋ Raised {success}, failed {fail}" if session else "No active live"
            await _dash_edit(q, _voice_text(uid), _voice_kb(uid))
        elif action == "leave":
            total = len((live_sessions.get(uid) or {}).get("phones", []))
            left = await _do_leave(uid, load_accounts())
            toast = f"🔌 Left {left}/{total}" if left != -1 else "No active live"
            await _dash_edit(q, _voice_text(uid), _voice_kb(uid))
        elif action == "leaveall" and is_admin_user(uid):
            accs = load_accounts()
            n = 0
            for cid in list(live_sessions):
                n += max(await _do_leave(cid, accs), 0)
            toast = f"🔌 Left {n} accounts"
            await _dash_edit(q, _voice_text(uid), _voice_kb(uid))
        elif action == "rmdead":
            mine = manageable_accounts(uid)
            accs = load_accounts()
            gone = [p for p in list(mine) if p in HEALTH_CACHE and not HEALTH_CACHE[p]["ok"]]
            for p in gone:
                await _purge_account_runtime(p)
                accs.pop(p, None)
                HEALTH_CACHE.pop(p, None)
            if gone:
                save_accounts(accs)
            toast = f"🗑️ Removed {len(gone)} dead account(s)"
            await _dash_edit(q, _alerts_text(uid), _dash_back())
    except Exception as e:
        logging.exception(f"[DASH] {q.data}")
        toast = "⚠️ Error, try again"
    try:
        await q.answer(toast)
    except Exception:
        pass


# ─── ADD ADMIN & ALL ADMIN ──────────────────────
async def add_admin_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        await update.message.reply_text("⛔ This feature is for the Owner only.", reply_markup=main_kb())
        return MAIN_MENU

    await update.message.reply_text(
        "➕ <b>ADD NEW ADMIN</b>\n\n"
        "Send the Telegram user ID of the new admin 👇\n\n"
        "<b><i>Example</i></b> : <code>123456789</code>\n"
        "<b><i>Cancel</i></b> : /cancel",
        parse_mode="HTML",
    )
    return WAIT_ADMIN_ID


async def got_admin_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        await update.message.reply_text("⛔ Owner only.", reply_markup=main_kb())
        return MAIN_MENU
    text = (update.message.text or "").strip()
    if is_menu_button(text):
        return await menu_handler(update, ctx)

    try:
        uid = int(text)
    except ValueError:
        await update.message.reply_text(
            "❌ user_id must be a number.\n\n<b><i>Cancel</i></b> : /cancel",
            parse_mode="HTML",
        )
        return WAIT_ADMIN_ID

    if uid in OWNER_IDS:
        await update.message.reply_text("⚠️ This is your own owner ID.", reply_markup=main_kb())
        return MAIN_MENU
    if uid in admins:
        await update.message.reply_text(
            f"⚠️ <code>{uid}</code> is already an admin.",
            parse_mode="HTML",
            reply_markup=main_kb(),
        )
        return MAIN_MENU

    admins.add(uid)
    save_admins(admins)
    await update.message.reply_text(
        f"✅ <b>Admin Added Successfully!</b>\n\n"
        f"🆔 <b>User ID</b> : <code>{uid}</code>\n"
        f"🛡️ <b>Total Admins</b> : {len(admins)}",
        parse_mode="HTML",
        reply_markup=main_kb(),
    )
    return MAIN_MENU


async def show_admins(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return ConversationHandler.END

    owner_line = "👑 <b>Owner</b> : " + (", ".join(f"<code>{o}</code>" for o in sorted(OWNER_IDS)) or "(not set)") + "\n"
    if admins:
        admin_lines = "\n".join(f"  • <code>{a}</code>" for a in sorted(admins))
    else:
        admin_lines = "  <i>(no admins)</i>"

    kb = None
    if is_owner(update) and admins:
        buttons = [
            [Btn(f"🗑️ Remove {a}", callback_data=f"rm_admin:{a}", style="danger")]
            for a in sorted(admins)
        ]
        buttons.append([Btn("🗑️ Remove All Admins", callback_data="rm_all_admins", style="danger")])
        kb = InlineKeyboardMarkup(buttons)

    await update.message.reply_text(
        f"🗄️ <b>ALL ADMINS</b>\n\n"
        f"{owner_line}\n"
        f"🛡️ <b>Admins ({len(admins)})</b> :\n{admin_lines}",
        parse_mode="HTML",
        reply_markup=kb,
    )
    return MAIN_MENU


# ─── TELETHON / PYTGCALLS ENGINE ──────────────────────────────────────────────
async def _entity_by_id(client: TelegramClient, raw_id: int):
    """Resolve a numeric chat id (-100xxxxxxxxxx for channels / supergroups)."""
    sid = str(raw_id)
    real = int(sid[4:]) if sid.startswith("-100") else abs(raw_id)
    try:
        return await client.get_entity(PeerChannel(real))
    except Exception:
        await client.get_dialogs(limit=200)          # fills the entity cache
        try:
            return await client.get_entity(PeerChannel(real))
        except Exception:
            return await client.get_entity(PeerChat(real))


async def _resolve_and_join(client: TelegramClient, link: str):
    try:
        clean_link = link.strip()
        if "t.me/+" in clean_link or "joinchat/" in clean_link:
            raw_hash = (
                clean_link.split("/+")[-1] if "/+" in clean_link
                else clean_link.split("joinchat/")[-1]
            )
            invite_hash = raw_hash.split("?")[0].strip().strip("/")
            try:
                check = await client(CheckChatInviteRequest(invite_hash))
                if hasattr(check, "chat"):
                    return check.chat
                result = await client(ImportChatInviteRequest(invite_hash))
                return result.chats[0] if result.chats else None
            except UserAlreadyParticipantError:
                check = await client(CheckChatInviteRequest(invite_hash))
                return getattr(check, "chat", None)
            except Exception:
                try:
                    result = await client(ImportChatInviteRequest(invite_hash))
                    return result.chats[0] if result.chats else None
                except UserAlreadyParticipantError:
                    check = await client(CheckChatInviteRequest(invite_hash))
                    return getattr(check, "chat", None)
        else:
            m_c = re.search(r"t\.me/c/(\d+)", clean_link)
            raw_id = None
            if m_c:
                raw_id = int("-100" + m_c.group(1))
            elif re.fullmatch(r"-?\d{6,}", clean_link):
                raw_id = int(clean_link)
            if raw_id is not None:
                entity = await _entity_by_id(client, raw_id)
                try:
                    await client(JoinChannelRequest(entity))
                except Exception:
                    pass
                return entity
            username = (
                clean_link.replace("https://", "")
                .replace("http://", "")
                .replace("t.me/", "")
                .replace("@", "")
                .split("?")[0]
                .strip()
                .split("/")[0]
            )
            entity = await client.get_entity(username)
            try:
                await client(JoinChannelRequest(entity))
            except Exception:
                pass
            return entity
    except Exception as e:
        logging.error(f"[RESOLVE] {link} → {e}")
        return None


_last_mute_at: dict = {}


def _make_remute_handler(client: TelegramClient, call, me_id: int, phone: str = None):
    async def handler(ev):
        for p in ev.participants:
            uid = getattr(p.peer, "user_id", None)
            if uid != me_id:
                continue
            if getattr(p, "left", False):
                logging.warning(f"[KICKED] {phone} left the live -> watchdog will rejoin")
                _incident("kicked", phone, "removed from the call")
                continue
            if not p.muted:
                now = time.monotonic()
                if now - _last_mute_at.get(me_id, 0) < 60:
                    continue
                _last_mute_at[me_id] = now
                try:
                    await client(EditGroupCallParticipantRequest(
                        call=call, participant=InputPeerSelf(), muted=True,
                    ))
                    logging.info(f"[AUTO-MUTE] Re-muted user {me_id}")
                    _incident("remute", phone or str(me_id), "auto-muted")
                except Exception as ex:
                    logging.warning(f"[AUTO-MUTE] Failed for {me_id}: {ex}")
    return handler


SILENCE_FILE = "silence.wav"


def _ensure_silence() -> str:
    try:
        if not os.path.exists(SILENCE_FILE):
            import wave
            with wave.open(SILENCE_FILE, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(8000)
                w.writeframes(b"\x00\x00" * 8000 * 60)
    except Exception as e:
        logging.warning(f"[SILENCE] {e}")
    return SILENCE_FILE


def _silence_stream():
    from pytgcalls.types.raw import Stream, AudioStream, AudioParameters
    from ntgcalls import MediaSource
    return Stream(
        microphone=AudioStream(
            MediaSource.FILE,
            _ensure_silence(),
            AudioParameters(bitrate=48000, channels=1),
        )
    )


def _tg_filter_stream_end():
    from pytgcalls import filters as tg_filters
    return tg_filters.stream_end()


def _register_stream_loop(engine: PyTgCalls, phone: str):
    @engine.on_update(_tg_filter_stream_end())
    async def _on_stream_end(c, update):
        try:
            await asyncio.sleep(2)
            await c.play(
                update.chat_id,
                _silence_stream(),
                config=GroupCallConfig(auto_start=False),
            )
            logging.info(f"[{phone}] silent stream restarted")
        except Exception as e:
            logging.warning(f"[{phone}] stream replay: {e}")


def _drop_engine(phone: str):
    call_engines.pop(phone, None)


async def _get_engine(phone: str, client: TelegramClient) -> PyTgCalls:
    eng = call_engines.get(phone)
    if eng is not None:
        bound = getattr(eng, "mtproto_client", None)
        if bound is not client or not client.is_connected():
            _drop_engine(phone)
            eng = None
    if eng is None:
        eng = PyTgCalls(client, workers=2)
        call_engines[phone] = eng
        _register_stream_loop(eng, phone)
    if not eng._is_running:
        await eng.start()
    return eng


async def _engine_join(
    phone: str,
    engine: PyTgCalls,
    chat_id: int,
    call,
    me,
    client: TelegramClient,
):
    try:
        from telethon.tl.types import InputPeerUser
        join_as = InputPeerUser(user_id=me.id, access_hash=me.access_hash)
    except Exception:
        join_as = me
    try:
        await engine.play(
            chat_id,
            _silence_stream(),
            config=GroupCallConfig(join_as=join_as, auto_start=False),
        )
    except Exception as e:
        logging.warning(f"[{phone}] silent stream failed ({e}) -> joining without media")
        await engine.play(
            chat_id,
            None,
            config=GroupCallConfig(join_as=join_as, auto_start=False),
        )
    async def _engine_mute():
        try:
            await engine.mute(chat_id)
        except Exception as e:
            logging.warning(f"[{phone}] engine mute: {e}")

    async def _mtproto_mute():
        try:
            await client(EditGroupCallParticipantRequest(
                call=call, participant=InputPeerSelf(), muted=True
            ))
        except Exception as e:
            logging.warning(f"[{phone}] mtproto mute: {e}")

    await asyncio.gather(_engine_mute(), _mtproto_mute())     # both mutes at the same time
    logging.info(f"[{phone}] joined the REAL UDP call (muted)")


async def _conn_state(engine: PyTgCalls, chat_id: int):
    try:
        calls = await engine.calls
        if chat_id not in calls:
            return False, "NOT_IN_CALL"
        return True, "OK"
    except Exception:
        return True, "UNKNOWN"


async def _watchdog_loop(phone: str, state: dict):
    checks = 0
    fails = 0
    logging.info(f"[WATCHDOG] {phone} 🟢 started (every {KEEPALIVE_INTERVAL}s)")
    while True:
        try:
            await asyncio.sleep(KEEPALIVE_INTERVAL)
            in_call, _ = await _conn_state(state["engine"], state["chat_id"])
            if in_call:
                checks += 1
                if checks % 15 == 0:
                    logging.info(f"[WATCHDOG] {phone} still in live ({checks} checks)")
                continue
            logging.warning(f"[WATCHDOG] {phone} connection lost -> rejoining")
            await _engine_join(
                phone,
                state["engine"],
                state["chat_id"],
                state["call"],
                state["me"],
                state["client"],
            )
            fails = 0
            state["rejoins"] = state.get("rejoins", 0) + 1
            _incident("rejoin", phone, "reconnected")
        except asyncio.CancelledError:
            logging.info(f"[WATCHDOG] {phone} stopped")
            raise
        except NoActiveGroupCall:
            logging.warning(f"[WATCHDOG] {phone} live ended -> watchdog stopped")
            _incident("call_end", phone, "live ended")
            break
        except Exception:
            fails += 1
            _incident("rejoin_fail", phone, f"rejoin failed ({fails}x)")
            logging.exception(f"[WATCHDOG] {phone} rejoin failed ({fails}x)")
            try:
                await asyncio.sleep(min(KEEPALIVE_INTERVAL * (2 ** fails), 60))
            except asyncio.CancelledError:
                raise


def _start_watchdog(phone: str, state: dict):
    _stop_watchdog(phone)
    watchdog_tasks[phone] = asyncio.create_task(_watchdog_loop(phone, state))


def _stop_watchdog(phone: str):
    task = watchdog_tasks.pop(phone, None)
    if task and not task.done():
        task.cancel()


# ─── REMOVE ACCOUNT / ADMIN CALLBACKS ─────────────────────────────────────────
async def rm_admin_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q.from_user.id not in OWNER_IDS:
        await q.answer("⛔ Owner only!", show_alert=True)
        return
    await q.answer()
    try:
        uid = int(q.data.split(":", 1)[1])
    except ValueError:
        return
    if uid not in admins:
        await q.edit_message_text("⚠️ Admin not found.")
        return
    admins.discard(uid)
    save_admins(admins)
    await q.edit_message_text(
        f"🗑️ Admin <code>{uid}</code> removed successfully.",
        parse_mode="HTML",
    )


async def rm_all_admins_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q.from_user.id not in OWNER_IDS:
        await q.answer("⛔ Owner only!", show_alert=True)
        return
    await q.answer()
    admins.clear()
    save_admins(admins)
    await q.edit_message_text("🗑️ All admins removed successfully.")


# ─── SLASH ADMIN & CANCEL COMMANDS ────────────────────────────────────────────
async def cmd_add(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        await update.message.reply_text("⛔ This command is for the Owner only.")
        return
    if not ctx.args:
        await update.message.reply_text(
            "📖 <b>Usage:</b> <code>/add user_id</code>\nExample: <code>/add 123456789</code>",
            parse_mode="HTML",
        )
        return
    try:
        uid = int(ctx.args[0])
    except ValueError:
        await update.message.reply_text("❌ user_id must be a number.")
        return
    if uid in OWNER_IDS:
        await update.message.reply_text("⚠️ This is your own owner ID.")
        return
    if uid in admins:
        await update.message.reply_text(f"⚠️ <code>{uid}</code> is already an admin.", parse_mode="HTML")
        return
    admins.add(uid)
    save_admins(admins)
    await update.message.reply_text(f"✅ <b>Admin added:</b> <code>{uid}</code>", parse_mode="HTML")


async def cmd_rm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        await update.message.reply_text("⛔ This command is for the Owner only.")
        return
    if not ctx.args:
        admins_list = "\n".join(f"• <code>{a}</code>" for a in sorted(admins)) or "(no admins)"
        await update.message.reply_text(
            "📖 <b>Usage:</b> <code>/rm user_id</code>\n\n<b>Current admins:</b>\n" + admins_list,
            parse_mode="HTML",
        )
        return
    try:
        uid = int(ctx.args[0])
    except ValueError:
        await update.message.reply_text("❌ user_id must be a number.")
        return
    if uid not in admins:
        await update.message.reply_text(f"⚠️ <code>{uid}</code> is not an admin.", parse_mode="HTML")
        return
    admins.discard(uid)
    save_admins(admins)
    await update.message.reply_text(f"🗑️ <code>{uid}</code> admin access removed.", parse_mode="HTML")


async def cmd_admins(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await show_admins(update, ctx)


async def cmd_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.pop("await", None)
    ctx.user_data.pop("bc", None)
    ctx.user_data.pop("react", None)
    _cancel_live_prep(ctx)
    await _qr_cancel(update.effective_user.id)
    await _cleanup_pending_login(ctx)
    await update.message.reply_text("❌ Cancelled.", reply_markup=main_kb())
    return MAIN_MENU


async def cmd_emojiid(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    src = update.message.reply_to_message or update.message
    entities = list(src.entities or []) + list(src.caption_entities or [])
    ids = []
    for ent in entities:
        cid = getattr(ent, "custom_emoji_id", None)
        if cid and cid not in ids:
            ids.append(cid)
    if not ids:
        await update.message.reply_text(
            "ℹ️ <b>How to get a Custom Emoji ID:</b>\n\n"
            "Send <code>/emojiid</code>, a space, then any Premium / custom emoji,\n"
            "or reply to a message that contains one with <code>/emojiid</code>.",
            parse_mode="HTML",
        )
        return
    lines = ["✨ <b>Found Custom Emoji ID(s):</b>\n"]
    for i, cid in enumerate(ids, 1):
        lines.append(f"{i}. <code>{cid}</code>")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


# ─── ADMIN PANEL ──────────────────────────────────────────────────────────────
START_TIME = time.time()
AP_PAGE = 8
STATUS_ICON = {
    "approved": "✅", "pending": "⏳", "blocked": "🚫",
    "expired": "⌛", "rejected": "❌", "new": "🆕",
}


def _ago_uptime() -> str:
    s = int(time.time() - START_TIME)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m = s // 60
    return f"{d}d {h}h {m}m" if d else f"{h}h {m}m"


def _on(v) -> str:
    return "ON" if v else "OFF"


def _count_users() -> dict:
    c = {"total": 0, "approved": 0, "pending": 0, "blocked": 0,
         "expired": 0, "rejected": 0, "new": 0}
    for uid, u in USERS.items():
        try:
            ui = int(uid)
        except ValueError:
            continue
        if is_admin_user(ui):
            continue
        c["total"] += 1
        st = _user_status(u)
        c[st] = c.get(st, 0) + 1
    return c


def _users_filtered(flt: str) -> list:
    rows = []
    for uid, u in USERS.items():
        try:
            ui = int(uid)
        except ValueError:
            continue
        if is_admin_user(ui):
            continue
        st = _user_status(u)
        if flt != "all" and st != flt:
            continue
        rows.append((ui, u, st))
    rows.sort(key=lambda r: r[1].get("last_seen", 0), reverse=True)
    return rows


def _find_users(query: str) -> list:
    q = query.strip().lstrip("@").lower()
    res = []
    if not q:
        return res
    for uid, u in USERS.items():
        try:
            ui = int(uid)
        except ValueError:
            continue
        hay = (u.get("username") or "").lower(), (u.get("name") or "").lower()
        if q == uid or q in hay[0] or q in hay[1] or q == (u.get("key") or "").lower():
            res.append((ui, u, _user_status(u)))
    return res[:10]


def _paginate(items: list, page: int):
    pages = max(1, (len(items) + AP_PAGE - 1) // AP_PAGE)
    page = max(0, min(page, pages - 1))
    return items[page * AP_PAGE:(page + 1) * AP_PAGE], page, pages


def _pager_row(prefix: str, page: int, pages: int) -> list:
    row = []
    if page > 0:
        row.append(ib("prev", "Prev", f"{prefix}:{page - 1}", style="primary"))
    row.append(Btn(f"{page + 1}/{pages}", callback_data="ap:noop"))
    if page < pages - 1:
        row.append(ib("next", "Next", f"{prefix}:{page + 1}", style="primary"))
    return row


def _back_row(target: str = "ap:home") -> list:
    return [ib("back", "Back", target, style="primary")]


async def _ap_edit(q, text: str, kb=None):
    try:
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
    except BadRequest as e:
        low = str(e).lower()
        if "not modified" in low:
            return
        if "parse" in low or "entit" in low:
            await q.edit_message_text(html_unescape(re.sub(r"<[^>]+>", "", text)), reply_markup=kb)
            return
        raise


# ── Panel home ────────────────────────────────────────────────────────────────
def panel_text() -> str:
    c = _count_users()
    ks = [key_state(k) for k in KEYS.values()]
    s = SETTINGS
    return (
        f"{ce('crown', '👑')} <b>ADMIN PANEL</b>\n\n"
        "<blockquote>"
        f"👥 <b>Users</b> : {c['total']}  ✅ {c['approved']}  ⏳ {c['pending']}  🚫 {c['blocked']}\n"
        f"🗝️ <b>Keys</b> : {ks.count('active')} active / {len(ks)} total\n"
        f"📱 <b>Accounts</b> : {len(load_accounts())}   🟢 <b>Live now</b> : {len(live_state)}"
        "</blockquote>\n"
        f"✅ Approval <b>{_on(s['approval_required'])}</b> "
        f"• 🛠️ Maintenance <b>{_on(s['maintenance'])}</b>"
    )


def panel_kb() -> InlineKeyboardMarkup:
    pend = _count_users()["pending"]
    return InlineKeyboardMarkup([
        [ib("gen_key", "Generate Key", "ap:kg", style="success"),
         ib("all_keys", "All Keys", "ap:keys:0", style="primary")],
        [ib("pending", f"Pending ({pend})", "ap:users:pending:0", style="danger" if pend else "primary"),
         ib("all_users", "All Users", "ap:users:all:0", style="primary")],
        [ib("blocked", "Blocked", "ap:users:blocked:0", style="primary"),
         ib("find_user", "Find User", "ap:find", style="primary")],
        [ib("broadcast", "Broadcast", "ap:bc", style="primary"),
         ib("stats", "Stats", "ap:stats", style="primary")],
        [ib("settings", "Settings", "ap:set", style="primary"),
         ib("live_sessions", "Live Sessions", "ap:live", style="primary")],
        [ib("admins", "Admins", "ap:admins", style="primary"),
         ib("activity", "Activity", "ap:act", style="primary")],
        [ib("quick_key", "Quick Key 7d", "ap:qk:7", style="success"),
         ib("quick_key", "30d", "ap:qk:30", style="success"),
         ib("quick_key", "Lifetime", "ap:qk:0", style="success")],
        [ib("user_accounts", "User Accounts", "ap:uacc:0", style="primary"),
         ib("top_users", "Top Users", "ap:top", style="primary")],
        [ib("health", "Pool Health", "ap:pool", style="primary"),
         ib("server_info", "Server Info", "ap:srv", style="primary")],
        [ib("bot_export", "Export Accounts", "ap:exp", style="primary"),
         ib("bot_import", "Import Accounts", "add:import", style="primary")],
        [ib("approve_all", f"Approve All ({pend})", "ap:apall", style="success"),
         ib("users_csv", "Users CSV", "ap:csv", style="primary")],
        [ib("free_mem", "Free Memory", "ap:free", style="primary"),
         ib("clear_inc", "Clear Incidents", "ap:clri", style="primary")],
        [ib("emoji_mgr", "Emoji Manager", "ap:em", style="success")],
        [ib("backup", "Backup", "ap:backup", style="primary"),
         ib("cleanup", "Cleanup", "ap:clean", style="primary")],
        [ib("refresh", "Refresh", "ap:home", style="success"),
         ib("close", "Close", "ap:x", style="danger")],
    ])


async def panel_open(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return MAIN_MENU
    await safe_send(update.effective_message.reply_text, panel_text(), reply_markup=panel_kb())
    return MAIN_MENU


async def cmd_panel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if is_admin(update):
        await panel_open(update, ctx)


async def _ap_home(q, ctx, a):
    await _ap_edit(q, panel_text(), panel_kb())


async def _ap_close(q, ctx, a):
    try:
        await q.message.delete()
    except Exception:
        await _ap_edit(q, "✖️ Closed.")


async def _ap_noop(q, ctx, a):
    return None


# ── Keys ──────────────────────────────────────────────────────────────────────
async def _ap_keys(q, ctx, a):
    page = int(a[0]) if a else 0
    items = sorted(KEYS.items(), key=lambda kv: kv[1].get("created_at", 0), reverse=True)
    chunk, page, pages = _paginate(items, page)
    if not items:
        await _ap_edit(
            q, "🗝️ <b>ALL KEYS</b>\n\nNo keys have been created yet.",
            InlineKeyboardMarkup([[ib("gen_key", "Generate Key", "ap:kg", style="success")], _back_row()]),
        )
        return
    rows = []
    for code, k in chunk:
        mu = k.get("max_uses", 0)
        uses = f"{k.get('uses', 0)}/{mu if mu else '∞'}"
        rows.append([Btn(f"{KEY_STATE_ICON[key_state(k)]} {code} · {uses}", callback_data=f"ap:k:{code}")])
    rows.append(_pager_row("ap:keys", page, pages))
    rows.append(_back_row())
    active = sum(1 for _, k in items if key_state(k) == "active")
    await _ap_edit(
        q,
        f"🗝️ <b>ALL KEYS</b>\n\nTotal : <b>{len(items)}</b>  •  Active : <b>{active}</b>\n"
        "🟢 active  ⚪ used up  ⛔ disabled\n\nTap a key for details 👇",
        InlineKeyboardMarkup(rows),
    )


def key_card(code: str) -> str:
    k = KEYS[code]
    st = key_state(k)
    mu = k.get("max_uses", 0)
    lim = k.get("limit")
    used_by = k.get("used_by", [])
    users_txt = ", ".join(user_tag(u) for u in used_by[:10]) or "—"
    if len(used_by) > 10:
        users_txt += f" +{len(used_by) - 10}"
    return (
        "🔑 <b>KEY DETAILS</b>\n\n"
        f"<code>{html_escape(code)}</code>\n\n"
        f"{KEY_STATE_ICON[st]} <b>Status</b> : {st}\n"
        f"🔓 <b>Shared access</b> : {fmt_days(k.get('days'))}\n"
        f"👥 <b>Uses</b> : {k.get('uses', 0)} / {mu if mu else '∞'}\n"
        f"📊 <b>Account limit</b> : {'Default' if lim is None else (lim or 'Unlimited')}\n"
        f"📝 <b>Note</b> : {html_escape(k.get('note') or '—')}\n"
        f"🕒 <b>Created</b> : {fmt_ts(k.get('created_at'))}\n"
        f"👤 <b>Used by</b> : {users_txt}"
    )


def key_kb(code: str) -> InlineKeyboardMarkup:
    k = KEYS[code]
    on = k.get("active", True)
    return InlineKeyboardMarkup([
        [ib("toggle_off" if on else "toggle_on", "Disable" if on else "Enable", f"ap:kt:{code}",
            style="danger" if on else "success"),
         ib("delete", "Delete", f"ap:kd:{code}", style="danger")],
        _back_row("ap:keys:0"),
    ])


async def _ap_key(q, ctx, a):
    code = a[0]
    if code not in KEYS:
        await _ap_edit(q, "⚠️ Key not found.", InlineKeyboardMarkup([_back_row("ap:keys:0")]))
        return
    await _ap_edit(q, key_card(code), key_kb(code))


async def _ap_key_toggle(q, ctx, a):
    code = a[0]
    if code in KEYS:
        KEYS[code]["active"] = not KEYS[code].get("active", True)
        save_keys()
        await _ap_edit(q, key_card(code), key_kb(code))
        return "✅ Updated"
    return "⚠️ Key not found"


async def _ap_key_del(q, ctx, a):
    code = a[0]
    if code not in KEYS:
        return "⚠️ Key not found"
    await _ap_edit(
        q, f"⚠️ <b>CONFIRM DELETE</b>\n\n<code>{html_escape(code)}</code>\n\nDelete this key?",
        InlineKeyboardMarkup([[
            ib("confirm", "Yes, Delete", f"ap:kdy:{code}", style="danger"),
            ib("cancel", "Cancel", f"ap:k:{code}", style="success"),
        ]]),
    )


async def _ap_key_del_yes(q, ctx, a):
    code = a[0]
    KEYS.pop(code, None)
    save_keys()
    await _ap_keys(q, ctx, ["0"])
    return "🗑️ Deleted"


# ── Generate key ──────────────────────────────────────────────────────────────
def _kg(ctx) -> dict:
    return ctx.user_data.setdefault(
        "kg", {"days": 30, "uses": 1, "count": 1, "skip": False, "limit": -1, "note": ""}
    )


def kg_text(kg: dict) -> str:
    lim = kg["limit"]
    return (
        f"{ce('key', '🔑')} <b>GENERATE ACCESS KEY</b>\n\n"
        f"🔓 <b>Shared access</b> : {fmt_days(kg['days'])} <i>(after redeem)</i>\n"
        f"👥 <b>Uses / key</b> : {kg['uses'] if kg['uses'] else '∞'}\n"
        f"🔢 <b>Keys to create</b> : {kg['count']}\n"
        f"📊 <b>Account limit</b> : {'Default' if lim == -1 else (lim if lim else 'Unlimited')}\n"
        f"📝 <b>Note</b> : {html_escape(kg['note'] or '—')}\n\n"
        "Pick the options, then tap <b>Generate</b> 👇"
    )


def kg_kb(kg: dict) -> InlineKeyboardMarkup:
    def opt_row(field, opts, labels):
        return [
            Btn(("✅ " if kg[field] == v else "") + labels(v), callback_data=f"ap:kg:{field[0]}:{v}")
            for v in opts
        ]

    def head(txt):
        return [Btn(txt, callback_data="ap:noop")]

    days_l = lambda v: "♾" if v == 0 else f"{v}D"
    uses_l = lambda v: "♾" if v == 0 else str(v)
    lim_l = lambda v: "Default" if v == -1 else ("♾" if v == 0 else str(v))
    return InlineKeyboardMarkup([
        head("🔓 Shared access (days)"),
        opt_row("days", (1, 7, 30, 90, 0), days_l),
        head("👥 Uses per key"),
        opt_row("uses", (1, 5, 10, 50, 0), uses_l),
        head("🔢 How many keys"),
        opt_row("count", (1, 5, 10, 20), str),
        head("📊 Account limit per user"),
        opt_row("limit", (-1, 1, 3, 5, 10, 0), lim_l),
        [ib("note", "Note", "ap:kg:n", style="primary")],
        [ib("generate", "Generate", "ap:kg:go", style="success")],
        _back_row(),
    ])


async def _ap_kg_open(q, ctx, a):
    kg = _kg(ctx)
    await _ap_edit(q, kg_text(kg), kg_kb(kg))


async def _ap_kg(q, ctx, a):
    kg = _kg(ctx)
    what = a[0] if a else ""
    if what in ("d", "u", "c", "l"):
        field = {"d": "days", "u": "uses", "c": "count", "l": "limit"}[what]
        kg[field] = int(a[1])
    elif what == "s":
        kg["skip"] = not kg["skip"]
    elif what == "n":
        ctx.user_data["await"] = {"t": "knote"}
        await q.message.reply_text("📝 Send a note for this key (e.g. who it is for)\n\nSend /cancel to abort.")
        return
    elif what == "go":
        codes = []
        for _ in range(max(1, min(kg["count"], 50))):
            codes.append(create_key(
                kg["days"], kg["uses"], q.from_user.id, kg["note"], kg["skip"],
                None if kg["limit"] == -1 else kg["limit"],
            ))
        log_event(f"🔑 {len(codes)} key(s) generated by {q.from_user.id}")
        body = "\n".join(f"<code>{c}</code>" for c in codes)
        await q.message.reply_text(
            f"✅ <b>{len(codes)} KEY GENERATED</b>\n\n{body}\n\n"
            f"⏳ Validity : {fmt_days(kg['days'])}  •  👥 Uses : {kg['uses'] if kg['uses'] else '∞'}\n"
            "\n"
            "<i>Tap a key to copy it.</i>",
            parse_mode="HTML",
        )
        kg["note"] = ""
        return "✅ Generated"
    await _ap_edit(q, kg_text(kg), kg_kb(kg))


# ── Users ─────────────────────────────────────────────────────────────────────
async def _ap_users(q, ctx, a):
    flt = a[0] if a else "all"
    page = int(a[1]) if len(a) > 1 else 0
    rows_all = _users_filtered(flt)
    chunk, page, pages = _paginate(rows_all, page)
    title = {"all": "ALL USERS", "pending": "PENDING REQUESTS", "blocked": "BLOCKED USERS",
             "approved": "APPROVED USERS", "expired": "EXPIRED USERS"}.get(flt, "USERS")
    if not rows_all:
        await _ap_edit(q, f"👥 <b>{title}</b>\n\nNo users here.", InlineKeyboardMarkup([_back_row()]))
        return
    rows = []
    for uid, u, st in chunk:
        name = (u.get("name") or str(uid))[:16]
        rows.append([Btn(f"{STATUS_ICON.get(st, '•')} {name} · {uid}", callback_data=f"ap:u:{uid}")])
    rows.append(_pager_row(f"ap:users:{flt}", page, pages))
    flt_row = [
        Btn("All", callback_data="ap:users:all:0"),
        Btn("✅", callback_data="ap:users:approved:0"),
        Btn("⏳", callback_data="ap:users:pending:0"),
        Btn("🚫", callback_data="ap:users:blocked:0"),
        Btn("⌛", callback_data="ap:users:expired:0"),
    ]
    rows.append(flt_row)
    rows.append(_back_row())
    await _ap_edit(q, f"👥 <b>{title}</b>  ({len(rows_all)})\n\nTap a user 👇", InlineKeyboardMarkup(rows))


def user_card(uid: int, notice: str = "") -> str:
    u = get_user(uid) or {}
    st = _user_status(u)
    stats = u.get("stats", {})
    lim = u.get("limit")
    if lim is None:
        d = SETTINGS.get("default_limit", 0)
        lim_txt = f"Default ({d if d else 'Unlimited'})"
    else:
        lim_txt = str(lim) if lim else "Unlimited"
    head = f"{notice}\n\n" if notice else ""
    code = u.get("key")
    return (
        f"{head}👤 <b>USER PROFILE</b>\n\n<blockquote>"
        f"👤 {user_tag(uid, u)}\n"
        f"🆔 <code>{uid}</code>\n"
        f"📌 <b>Status</b> : {STATUS_ICON.get(st, '•')} {st.upper()}\n"
        f"💎 <b>Plan</b> : {plan_name(uid)}\n"
        f"🔓 <b>Shared access</b> : {shared_left(u)}\n"
        f"📱 <b>Own accounts</b> : {len(user_accounts(uid))}\n"
        f"🔑 <b>Last key</b> : <code>{html_escape(code) if code else '—'}</code>\n"
        f"📊 <b>Account limit</b> : {lim_txt}\n"
        f"🔴 <b>Live joins</b> : {stats.get('live_joins', 0)}   🟢 <b>Ch/Grp joins</b> : {stats.get('ch_joins', 0)}\n"
        f"✅ <b>Approved</b> : {fmt_ts(u.get('approved_at'))}\n"
        f"🕒 <b>First seen</b> : {fmt_ts(u.get('first_seen'))}\n"
        f"🕒 <b>Last seen</b> : {fmt_ts(u.get('last_seen'))}"
        "</blockquote>"
    )


def user_kb_admin(uid: int) -> InlineKeyboardMarkup:
    u = get_user(uid) or {}
    st = _user_status(u)
    rows = []
    if st == "blocked":
        rows.append([ib("unblock", "Unblock", f"ap:ub:{uid}", style="success")])
    else:
        if st != "approved":
            rows.append([ib("approve", "Approve", f"ap:ok:{uid}", style="success"),
                         ib("reject", "Reject", f"ap:no:{uid}", style="danger")])
        else:
            rows.append([
                Btn("🔓 +7d", callback_data=f"ap:sh:{uid}:7", style="primary"),
                Btn("🔓 +30d", callback_data=f"ap:sh:{uid}:30", style="primary"),
                Btn("🔓 ♾", callback_data=f"ap:sh:{uid}:0", style="primary"),
            ])
            rows.append([ib("revoke", "Revoke Shared", f"ap:shx:{uid}", style="danger"),
                         ib("revoke", "Revoke Access", f"ap:rv:{uid}", style="danger")])
        rows.append([ib("limit", "Set Limit", f"ap:lim:{uid}", style="primary"),
                     ib("message", "Message", f"ap:msg:{uid}", style="primary")])
        rows.append([ib("block", "Block", f"ap:bl:{uid}", style="danger")])
    rows.append([ib("delete", "Delete", f"ap:ud:{uid}", style="danger")])
    rows.append(_back_row("ap:users:all:0"))
    return InlineKeyboardMarkup(rows)


async def _show_user(q, uid: int, notice: str = ""):
    if not get_user(uid):
        await _ap_edit(q, "⚠️ User not found.", InlineKeyboardMarkup([_back_row("ap:users:all:0")]))
        return
    await _ap_edit(q, user_card(uid, notice), user_kb_admin(uid))


async def _ap_user(q, ctx, a):
    await _show_user(q, int(a[0]))


async def _ap_approve(q, ctx, a):
    uid = int(a[0])
    u = get_user(uid)
    if not u:
        return "⚠️ User not found"
    st = _user_status(u)
    if st == "approved":
        await _show_user(q, uid, "ℹ️ Already approved.")
        return
    if st == "blocked":
        return "🚫 Unblock first"
    await approve_user(ctx.bot, uid, q.from_user.id)
    await _show_user(q, uid, f"✅ Approved by {html_escape(q.from_user.first_name or str(q.from_user.id))}")


async def _ap_reject(q, ctx, a):
    uid = int(a[0])
    u = get_user(uid)
    if not u:
        return "⚠️ User not found"
    if _user_status(u) == "approved":
        await _show_user(q, uid, "ℹ️ Already approved — use Revoke.")
        return
    await reject_user(ctx.bot, uid, q.from_user.id)
    await _show_user(q, uid, f"❌ Rejected by {html_escape(q.from_user.first_name or str(q.from_user.id))}")


async def _ap_block(q, ctx, a):
    uid = int(a[0])
    if is_admin_user(uid):
        return "⛔ Admins cannot be blocked"
    if not await block_user(ctx.bot, uid, q.from_user.id):
        return "⚠️ User not found"
    await _show_user(q, uid, "🚫 Blocked")


async def _ap_unblock(q, ctx, a):
    uid = int(a[0])
    if not await unblock_user(ctx.bot, uid, q.from_user.id):
        return "⚠️ User not found"
    await _show_user(q, uid, "♻️ Unblocked")


async def _ap_revoke(q, ctx, a):
    uid = int(a[0])
    if not await revoke_user(ctx.bot, uid, q.from_user.id):
        return "⚠️ User not found"
    await _show_user(q, uid, "⛔ Access revoked")


async def _ap_shared_grant(q, ctx, a):
    uid, days = int(a[0]), int(a[1])
    if not await grant_shared(ctx.bot, uid, days, q.from_user.id):
        return "⚠️ User not found"
    await _show_user(q, uid, "🔓 Shared access updated")


async def _ap_shared_revoke(q, ctx, a):
    uid = int(a[0])
    if not await revoke_shared(ctx.bot, uid, q.from_user.id):
        return "⚠️ User not found"
    await _show_user(q, uid, "🔒 Shared access revoked")


async def _ap_limit_menu(q, ctx, a):
    uid = int(a[0])
    rows = [
        [Btn("Default", callback_data=f"ap:limset:{uid}:-1"),
         Btn("1", callback_data=f"ap:limset:{uid}:1"),
         Btn("3", callback_data=f"ap:limset:{uid}:3"),
         Btn("5", callback_data=f"ap:limset:{uid}:5"),
         Btn("10", callback_data=f"ap:limset:{uid}:10"),
         Btn("♾", callback_data=f"ap:limset:{uid}:0")],
        [ib("edit", "Custom number", f"ap:limc:{uid}", style="primary")],
        _back_row(f"ap:u:{uid}"),
    ]
    await _ap_edit(
        q, "📊 <b>ACCOUNT LIMIT</b>\n\nHow many accounts may this user use per join (shared mode)?",
        InlineKeyboardMarkup(rows),
    )


async def _ap_limit_set(q, ctx, a):
    uid, n = int(a[0]), int(a[1])
    u = get_user(uid)
    if not u:
        return "⚠️ User not found"
    u["limit"] = None if n == -1 else n
    save_users()
    await _show_user(q, uid, "📊 Limit updated")


async def _ap_limit_custom(q, ctx, a):
    ctx.user_data["await"] = {"t": "limit", "uid": int(a[0])}
    await q.message.reply_text("📊 Send a number (0 = unlimited)\n\nSend /cancel to abort.")


async def _ap_msg_user(q, ctx, a):
    ctx.user_data["await"] = {"t": "umsg", "uid": int(a[0])}
    await q.message.reply_text("✉️ Send the message for this user (text / photo / anything)\n\nSend /cancel to abort.")


async def _ap_user_del(q, ctx, a):
    uid = int(a[0])
    await _ap_edit(
        q, f"⚠️ <b>CONFIRM DELETE</b>\n\n{user_tag(uid)} (<code>{uid}</code>)\n\nDelete this user record?",
        InlineKeyboardMarkup([[
            ib("confirm", "Yes, Delete", f"ap:udy:{uid}", style="danger"),
            ib("cancel", "Cancel", f"ap:u:{uid}", style="success"),
        ]]),
    )


async def _ap_user_del_yes(q, ctx, a):
    uid = int(a[0])
    USERS.pop(str(uid), None)
    save_users()
    log_event(f"🗑️ user {uid} deleted by {q.from_user.id}")
    await _ap_users(q, ctx, ["all", "0"])
    return "🗑️ Deleted"


async def _ap_find(q, ctx, a):
    ctx.user_data["await"] = {"t": "find"}
    await q.message.reply_text("🔎 Send the user ID / @username / name / key\n\nSend /cancel to abort.")


# ── 💎 EMOJI MANAGER (Admin Panel → Emoji Manager) ────────────────────────────
EM_PER_PAGE = {"m": 20, "s": 12}
_EMOJI_CACHE = None


def _collect_emojis() -> list:
    """Scan the bot source and return every emoji used (most used first)."""
    global _EMOJI_CACHE
    if _EMOJI_CACHE is not None:
        return _EMOJI_CACHE
    try:
        with open(__file__, encoding="utf-8") as f:
            src = f.read()
    except Exception:
        src = ""
    counts, first = {}, {}
    for m in EMOJI_RE.finditer(src):
        k = _ekey(m.group(0))
        counts[k] = counts.get(k, 0) + 1
        first.setdefault(k, m.group(0))
    for v in FALLBACK_EMOJI.values():
        k = _ekey(v)
        counts.setdefault(k, 0)
        first.setdefault(k, v)
    ordered = sorted(counts, key=lambda k: -counts[k])
    _EMOJI_CACHE = [first[k] for k in ordered]
    return _EMOJI_CACHE


def _em_items(kind: str) -> list:
    return _collect_emojis() if kind == "m" else list(CUSTOM_EMOJI_IDS.keys())


def _em_get(kind: str, key: str) -> str:
    return EMOJI_MAP.get(_ekey(key), "") if kind == "m" else CUSTOM_EMOJI_IDS.get(key, "")


def _em_set(kind: str, key: str, eid: str):
    if kind == "m":
        EMOJI_MAP[_ekey(key)] = eid
    else:
        CUSTOM_EMOJI_IDS[key] = eid
        SLOT_OVERRIDES[key] = eid


def _em_clear(kind: str, key: str):
    if kind == "m":
        EMOJI_MAP.pop(_ekey(key), None)
    else:
        CUSTOM_EMOJI_IDS[key] = ""
        SLOT_OVERRIDES[key] = ""


def _em_disp(kind: str, key: str) -> str:
    """Display name: the emoji itself, or the slot name."""
    if kind == "m":
        return key
    return f"{FALLBACK_EMOJI.get(key, '•')} <code>{key}</code>"


def _em_preview(kind: str, key: str) -> str:
    eid = _em_get(kind, key)
    if not eid:
        return "—"
    base = key if kind == "m" else FALLBACK_EMOJI.get(key, "⭐")
    return f'<tg-emoji emoji-id="{eid}">{base}</tg-emoji>'


def _em_counts():
    m_all = _collect_emojis()
    s_all = list(CUSTOM_EMOJI_IDS.keys())
    m_set = sum(1 for e in m_all if _em_get("m", e))
    s_set = sum(1 for k in s_all if _em_get("s", k))
    return m_set, len(m_all), s_set, len(s_all)


def em_home_text() -> str:
    m_set, m_all, s_set, s_all = _em_counts()
    return (
        f"{ce('bolt', '⚡')} <b>EMOJI MANAGER</b>\n\n"
        "<blockquote>"
        f"💎 <b>Premium</b> : {_on(PREMIUM_ENABLED)}\n"
        f"💬 <b>Message emojis set</b> : {m_set} / {m_all}\n"
        f"🔘 <b>Button slots set</b> : {s_set} / {s_all}"
        "</blockquote>\n\n"
        "<b>How to use</b>\n"
        "1️⃣ Open a list\n"
        "2️⃣ Tap the emoji you want to replace\n"
        "3️⃣ Send a Premium emoji — it is saved and live instantly\n\n"
        "💬 <b>All Emojis</b> = every normal emoji used in messages and buttons\n"
        "🔘 <b>Button Slots</b> = a separate Premium emoji for each individual button"
    )


def em_home_kb() -> InlineKeyboardMarkup:
    m_set, m_all, s_set, s_all = _em_counts()
    return InlineKeyboardMarkup([
        [ib("emoji_mgr", f"All Emojis ({m_set}/{m_all})", "ap:eml:m:0", style="success")],
        [ib("settings", f"Button Slots ({s_set}/{s_all})", "ap:eml:s:0", style="primary")],
        [ib("toggle_on" if PREMIUM_ENABLED else "toggle_off", f"Premium: {_on(PREMIUM_ENABLED)}",
            "ap:emt", style="success" if PREMIUM_ENABLED else "danger")],
        [ib("refresh", "Reset All", "ap:emr", style="danger")],
        _back_row(),
    ])


async def _ap_em(q, ctx, a):
    ctx.user_data.pop("await", None)
    await _ap_edit(q, em_home_text(), em_home_kb())


def _em_list_view(kind: str, page: int):
    items = _em_items(kind)
    size = EM_PER_PAGE[kind]
    pages = max(1, (len(items) + size - 1) // size)
    page = max(0, min(page, pages - 1))
    chunk = items[page * size:(page + 1) * size]

    title = "💬 ALL EMOJIS" if kind == "m" else "🔘 BUTTON SLOTS"
    lines = []
    for it in chunk:
        eid = _em_get(kind, it)
        lines.append(f"{_em_disp(kind, it)}  →  " + (f"{_em_preview(kind, it)} <code>{eid}</code>" if eid else "—"))
    text = (
        f"<b>{title}</b>  ({page + 1}/{pages})\n\n"
        "<blockquote expandable>" + "\n".join(lines) + "</blockquote>\n\n"
        "👇 Tap the one you want to replace (✓ = already set)"
    )
    rows, row = [], []
    for it in chunk:
        mark = "✓" if _em_get(kind, it) else ""
        label = f"{it}{mark}" if kind == "m" else f"{FALLBACK_EMOJI.get(it, '•')} {it}{mark}"
        row.append(Btn(label, callback_data=f"ap:emp:{kind}:{it}"))
        if len(row) == (5 if kind == "m" else 2):
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(_pager_row(f"ap:eml:{kind}", page, pages))
    rows.append(_back_row("ap:em"))
    return text, InlineKeyboardMarkup(rows)


async def _ap_em_list(q, ctx, a):
    ctx.user_data.pop("await", None)
    kind = a[0] if a and a[0] in ("m", "s") else "m"
    page = int(a[1]) if len(a) > 1 else 0
    text, kb = _em_list_view(kind, page)
    await _ap_edit(q, text, kb)


def _em_prompt_text(kind: str, key: str, header: str = "") -> str:
    cur = _em_get(kind, key)
    return (
        f"{header}💎 <b>SET PREMIUM EMOJI</b>\n\n"
        f"<blockquote>🎯 <b>Setting now</b> : {_em_disp(kind, key)}\n"
        f"📌 <b>Current</b> : {_em_preview(kind, key)}</blockquote>\n\n"
        "👉 Send a <b>Premium emoji</b> now — it is saved instantly.\n"
        "<i>Send several at once and they fill the next slots in order.</i>\n\n"
        "Send /cancel to abort."
    )


def _em_prompt_kb(kind: str, key: str) -> InlineKeyboardMarkup:
    items = _em_items(kind)
    page = (items.index(key) // EM_PER_PAGE[kind]) if key in items else 0
    return InlineKeyboardMarkup([
        [ib("skip", "Skip", f"ap:emn:{kind}:{key}", style="primary"),
         ib("delete", "Clear", f"ap:emc:{kind}:{key}", style="danger")],
        [ib("all_keys", "List", f"ap:eml:{kind}:{page}", style="primary")],
    ])


async def _ap_em_pick(q, ctx, a):
    kind, key = a[0], ":".join(a[1:])
    if key not in _em_items(kind):
        return "⚠️ Not found"
    ctx.user_data["await"] = {"t": "emoji", "kind": kind, "key": key}
    await _ap_edit(q, _em_prompt_text(kind, key), _em_prompt_kb(kind, key))


async def _ap_em_clear(q, ctx, a):
    kind, key = a[0], ":".join(a[1:])
    _em_clear(kind, key)
    save_emoji()
    ctx.user_data["await"] = {"t": "emoji", "kind": kind, "key": key}
    await _ap_edit(q, _em_prompt_text(kind, key, "🧹 <b>Cleared</b>\n\n"), _em_prompt_kb(kind, key))
    return "🧹 Cleared"


async def _ap_em_next(q, ctx, a):
    kind, key = a[0], ":".join(a[1:])
    items = _em_items(kind)
    if key not in items:
        return "⚠️ Not found"
    i = items.index(key) + 1
    if i >= len(items):
        ctx.user_data.pop("await", None)
        await _ap_edit(q, "✅ <b>All done!</b>", InlineKeyboardMarkup([_back_row("ap:em")]))
        return
    nk = items[i]
    ctx.user_data["await"] = {"t": "emoji", "kind": kind, "key": nk}
    await _ap_edit(q, _em_prompt_text(kind, nk), _em_prompt_kb(kind, nk))


async def _ap_em_toggle(q, ctx, a):
    global PREMIUM_ENABLED
    PREMIUM_ENABLED = not PREMIUM_ENABLED
    save_emoji()
    log_event(f"💎 premium emoji → {_on(PREMIUM_ENABLED)} by {q.from_user.id}")
    await _ap_edit(q, em_home_text(), em_home_kb())
    return f"Premium: {_on(PREMIUM_ENABLED)}"


async def _ap_em_reset(q, ctx, a):
    await _ap_edit(
        q, "⚠️ <b>CONFIRM RESET</b>\n\nRemove every Premium emoji set from the admin panel?\n"
           "(IDs written in the code come back)",
        InlineKeyboardMarkup([[
            ib("confirm", "Yes, Reset", "ap:emry", style="danger"),
            ib("cancel", "Cancel", "ap:em", style="success"),
        ]]),
    )


async def _ap_em_reset_yes(q, ctx, a):
    EMOJI_MAP.clear()
    SLOT_OVERRIDES.clear()
    for k in CUSTOM_EMOJI_IDS:
        CUSTOM_EMOJI_IDS[k] = CODE_EMOJI_DEFAULTS.get(k, "")
    save_emoji()
    log_event(f"💎 emoji settings reset by {q.from_user.id}")
    await _ap_edit(q, em_home_text(), em_home_kb())
    return "🧹 Reset done"


async def em_handle_input(msg, ctx, aw, user_id: int):
    """Called when an admin sends a Premium emoji (from pre_input)."""
    ents = list(msg.entities or []) + list(getattr(msg, "caption_entities", None) or [])
    ids = [e.custom_emoji_id for e in ents
           if getattr(e, "type", "") == "custom_emoji" and getattr(e, "custom_emoji_id", None)]
    kind, key = aw["kind"], aw["key"]
    if not ids:
        ctx.user_data["await"] = aw
        await safe_send(
            msg.reply_text,
            "⚠️ <b>That is not a Premium emoji.</b>\nSend a Premium emoji (or /cancel).",
            reply_markup=_em_prompt_kb(kind, key),
        )
        return
    items = _em_items(kind)
    if key not in items:
        return
    idx = items.index(key)
    saved = []
    for off, eid in enumerate(ids):
        if idx + off >= len(items):
            break
        k = items[idx + off]
        _em_set(kind, k, eid)
        saved.append(k)
    save_emoji()
    log_event(f"💎 {len(saved)} premium emoji saved by {user_id}")

    done = "\n".join(f"{_em_disp(kind, k)}  →  {_em_preview(kind, k)}" for k in saved[:12])
    header = f"✅ <b>SAVED ({len(saved)})</b>\n<blockquote>{done}</blockquote>\n\n"

    nxt = idx + len(saved)
    if nxt < len(items):
        nk = items[nxt]
        ctx.user_data["await"] = {"t": "emoji", "kind": kind, "key": nk}
        await safe_send(msg.reply_text, _em_prompt_text(kind, nk, header), reply_markup=_em_prompt_kb(kind, nk))
    else:
        await safe_send(
            msg.reply_text, header + "🎉 <b>All emojis done!</b>",
            reply_markup=InlineKeyboardMarkup([_back_row("ap:em")]),
        )

    btn_emojis = {_ekey(v) for v in FALLBACK_EMOJI.values()}
    if kind == "s" or any(_ekey(k) in btn_emojis for k in saved):
        await msg.reply_text("🔄 Keyboard updated", reply_markup=main_kb(user_id))


# ── Extra admin tools ─────────────────────────────────────────────────────────
async def _ap_quick_key(q, ctx, a):
    days = int(a[0]) if a else 30
    code = create_key(days, 1, q.from_user.id, "quick key")
    log_event(f"🔑 quick key ({fmt_days(days)}) generated", q.from_user.id)
    await q.message.reply_text(
        f"✅ <b>QUICK KEY</b>\n\n<code>{code}</code>\n\n"
        f"🔓 Shared access : {fmt_days(days)}  •  👥 Uses : 1\n<i>Tap the key to copy it.</i>",
        parse_mode="HTML",
    )
    return "✅ Key generated"


async def _ap_export_accounts(q, ctx, a):
    ok, _ = await _send_export(q.message.reply_document, q.from_user.id)
    return "📤 Sent" if ok else "Nothing to export yet"


def _owner_counts() -> dict:
    """user id -> number of personal accounts."""
    out = {}
    for ph, info in load_accounts().items():
        if is_pool_acc(info):
            continue
        out[info.get("owner")] = out.get(info.get("owner"), 0) + 1
    return out


async def _ap_user_accounts(q, ctx, a):
    page = int(a[0]) if a else 0
    counts = sorted(_owner_counts().items(), key=lambda kv: -kv[1])
    if not counts:
        await _ap_edit(
            q, card("all_account", "🗄️", "User Accounts", "personal accounts", "No user has added an account yet."),
            InlineKeyboardMarkup([_back_row()]),
        )
        return
    chunk, page, pages = _paginate(counts, page)
    rows = []
    for uid, n in chunk:
        u = get_user(uid) or {}
        rows.append([Btn(f"{(u.get('name') or str(uid))[:18]} · {n} acc", callback_data=f"ap:ua:{uid}")])
    rows.append(_pager_row("ap:uacc", page, pages))
    rows.append(_back_row())
    await _ap_edit(
        q,
        card("all_account", "🗄️", "User Accounts", "personal accounts",
             tree([("Users with accounts", str(len(counts))),
                   ("Total accounts", str(sum(n for _, n in counts)))]) + "\nTap a user 👇"),
        InlineKeyboardMarkup(rows),
    )


async def _ap_user_accounts_view(q, ctx, a):
    uid = int(a[0])
    accs = user_accounts(uid)
    u = get_user(uid) or {}
    lines = [f"<b>#{i}</b> {html_escape(info.get('name', ph))}\n     📱 <code>{html_escape(ph)}</code>"
             f"{' 🟢' if ph in live_state else ''}"
             for i, (ph, info) in enumerate(accs.items(), 1)]
    await _ap_edit(
        q,
        card("all_account", "🗄️", "User Accounts", user_tag(uid, u),
             tree([("Accounts", str(len(accs)))]) + "\n" + ("\n".join(lines[:30]) or "<i>None</i>")),
        InlineKeyboardMarkup([
            [ib("delete", "Remove All Of Them", f"ap:uad:{uid}", style="danger")],
            [ib("profile", "Profile", f"ap:u:{uid}", style="primary")],
            _back_row("ap:uacc:0"),
        ]),
    )


async def _ap_user_accounts_del(q, ctx, a):
    uid = int(a[0])
    await _ap_edit(
        q, f"⚠️ <b>CONFIRM</b>\n\nRemove every account of {user_tag(uid)}?",
        InlineKeyboardMarkup([[
            ib("confirm", "Yes, Remove", f"ap:uady:{uid}", style="danger"),
            ib("cancel", "Cancel", f"ap:ua:{uid}", style="success"),
        ]]),
    )


async def _ap_user_accounts_del_yes(q, ctx, a):
    uid = int(a[0])
    accs = load_accounts()
    gone = list(user_accounts(uid))
    for ph in gone:
        await _purge_account_runtime(ph)
        accs.pop(ph, None)
    save_accounts(accs)
    log_event(f"🗑️ removed {len(gone)} accounts of {uid}", q.from_user.id)
    await _ap_user_accounts(q, ctx, ["0"])
    return f"🗑️ Removed {len(gone)}"


async def _ap_approve_all(q, ctx, a):
    pending = [ui for ui, _, st in _users_filtered("pending")]
    if not pending:
        return "No pending requests"
    for ui in pending:
        await approve_user(ctx.bot, ui, q.from_user.id)
    await _ap_edit(q, panel_text(), panel_kb())
    return f"✅ Approved {len(pending)}"


async def _ap_pool_health(q, ctx, a):
    await _ap_edit(q, card("health", "💚", "Pool Health", "checking", "⏳ Checking every shared account..."), None)
    text = await _health_run(q.from_user.id, q)
    dead = [p for p in pool_accounts() if p in HEALTH_CACHE and not HEALTH_CACHE[p]["ok"]]
    rows = []
    if dead:
        rows.append([ib("delete", f"Remove {len(dead)} Dead", "ap:pooldead", style="danger")])
    rows.append([ib("refresh", "Re-check", "ap:pool", style="success")])
    rows.append(_back_row())
    await _ap_edit(q, text, InlineKeyboardMarkup(rows))


async def _ap_pool_dead(q, ctx, a):
    accs = load_accounts()
    gone = [p for p in list(pool_accounts()) if p in HEALTH_CACHE and not HEALTH_CACHE[p]["ok"]]
    for p in gone:
        await _purge_account_runtime(p)
        accs.pop(p, None)
        HEALTH_CACHE.pop(p, None)
    save_accounts(accs)
    log_event(f"🗑️ removed {len(gone)} dead pool accounts", q.from_user.id)
    await _ap_edit(q, panel_text(), panel_kb())
    return f"🗑️ Removed {len(gone)}"


async def _ap_top_users(q, ctx, a):
    rows = []
    for uid, u in USERS.items():
        try:
            ui = int(uid)
        except ValueError:
            continue
        if is_admin_user(ui):
            continue
        st = u.get("stats", {})
        score = st.get("live_joins", 0) + st.get("ch_joins", 0) + st.get("reacts", 0)
        if score:
            rows.append((score, ui, u, st))
    rows.sort(key=lambda r: -r[0])
    if not rows:
        body = "<i>No activity yet.</i>"
    else:
        medals = ["🥇", "🥈", "🥉"]
        body = "\n".join(
            f"{medals[i] if i < 3 else f'{i + 1}.'} {user_tag(ui, u)} — "
            f"🎧 {st.get('live_joins', 0)} · 🚀 {st.get('ch_joins', 0)} · ✨ {st.get('reacts', 0)}"
            for i, (_, ui, u, st) in enumerate(rows[:10])
        )
    await _ap_edit(q, card("stats", "📊", "Top Users", "most active", body), InlineKeyboardMarkup([_back_row()]))


async def _ap_users_csv(q, ctx, a):
    import csv
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "name", "username", "status", "plan", "shared_until", "own_accounts",
                "live_joins", "ch_joins", "reacts", "first_seen", "last_seen"])
    for uid, u in USERS.items():
        try:
            ui = int(uid)
        except ValueError:
            continue
        st = u.get("stats", {})
        w.writerow([ui, u.get("name", ""), u.get("username", ""), "admin" if is_admin_user(ui) else _user_status(u),
                    plan_name(ui), shared_left(u), len(user_accounts(ui)),
                    st.get("live_joins", 0), st.get("ch_joins", 0), st.get("reacts", 0),
                    fmt_ts(u.get("first_seen")), fmt_ts(u.get("last_seen"))])
    data = io.BytesIO(buf.getvalue().encode("utf-8-sig"))
    await q.message.reply_document(
        document=data, filename=f"fs-vc-joiner-users-{datetime.now(BD_TZ).strftime('%Y%m%d-%H%M')}.csv",
        caption=f"🧾 {len(USERS)} users",
    )
    return "🧾 Sent"


def _dir_size(path: str) -> int:
    total = 0
    try:
        for root, _, files in os.walk(path):
            for fn in files:
                try:
                    total += os.path.getsize(os.path.join(root, fn))
                except OSError:
                    pass
    except Exception:
        pass
    return total


async def _ap_server(q, ctx, a):
    import platform
    size = _dir_size(DATA_DIR)
    await _ap_edit(
        q,
        card("stats", "🖥️", "Server Info", "runtime status",
             tree([
                 ("Uptime", _ago_uptime()),
                 ("Python", platform.python_version()),
                 ("Accounts", f"{len(load_accounts())} (pool {len(pool_accounts())})"),
                 ("Connected clients", str(len(active_clients))),
                 ("Live sessions", f"{len(live_sessions)} · {len(live_state)} in call"),
                 ("Incidents (24h)", str(len(INCIDENTS))),
                 ("Premium emoji", _on(PREMIUM_ENABLED)),
                 ("Data folder", f"<code>{html_escape(DATA_DIR)}</code> · {size / 1024:.1f} KB"),
                 ("Owners", str(len(OWNER_IDS))),
             ])),
        InlineKeyboardMarkup([[ib("refresh", "Refresh", "ap:srv", style="success")], _back_row()]),
    )


async def _ap_free_memory(q, ctx, a):
    n = 0
    for ph, c in list(active_clients.items()):
        if ph in live_state:
            continue
        try:
            await c.disconnect()
        except Exception:
            pass
        active_clients.pop(ph, None)
        n += 1
    log_event(f"🧹 disconnected {n} idle clients", q.from_user.id)
    return f"🧹 Disconnected {n} idle clients"


async def _ap_clear_incidents(q, ctx, a):
    n = len(INCIDENTS)
    INCIDENTS.clear()
    HEALTH_CACHE.clear()
    return f"🗑️ Cleared {n} incidents"


# ── Settings ──────────────────────────────────────────────────────────────────
def settings_text() -> str:
    s = SETTINGS
    lim = s.get("default_limit", 0)
    return (
        "⚙️ <b>SETTINGS</b>\n\n"
        f"✅ <b>Approval Required</b> : {_on(s['approval_required'])}\n"
        f"🛠️ <b>Maintenance Mode</b> : {_on(s['maintenance'])}\n"
        f"🔔 <b>Notify Admins</b> : {_on(s['notify_admins'])}\n"
        f"📊 <b>Shared per-join limit</b> : {lim if lim else 'Unlimited'}\n"
        f"📱 <b>Max accounts per user</b> : {s.get('max_user_accounts', 10) or 'Unlimited'}\n"
        f"💬 <b>Support contact</b> : {support_contact()}\n"
        f"📝 <b>Welcome message</b> : {'Custom' if s.get('welcome_text') else 'Default'}"
    )


def settings_kb() -> InlineKeyboardMarkup:
    def tg(name, label):
        v = SETTINGS.get(name)
        return [ib("toggle_on" if v else "toggle_off", f"{label}: {_on(v)}", f"ap:st:{name}",
                   style="success" if v else "danger")]

    return InlineKeyboardMarkup([
        tg("approval_required", "Approval"),
        tg("maintenance", "Maintenance"),
        tg("notify_admins", "Notify Admins"),
        [ib("edit", "Welcome Msg", "ap:setw", style="primary"),
         ib("edit", "Maint. Text", "ap:setm", style="primary")],
        [ib("edit", "Support", "ap:setc", style="primary"),
         ib("limit", "Shared Limit", "ap:dl", style="primary")],
        [ib("limit", "Max Accounts / User", "ap:ml", style="primary")],
        [ib("refresh", "Reset Welcome", "ap:setwr", style="danger")],
        _back_row(),
    ])


async def _ap_settings(q, ctx, a):
    await _ap_edit(q, settings_text(), settings_kb())


async def _ap_setting_toggle(q, ctx, a):
    name = a[0]
    if name not in ("approval_required", "maintenance", "notify_admins"):
        return "⚠️ Unknown setting"
    SETTINGS[name] = not SETTINGS.get(name)
    save_settings()
    log_event(f"⚙️ {name} → {_on(SETTINGS[name])} by {q.from_user.id}")
    await _ap_edit(q, settings_text(), settings_kb())
    return f"{name}: {_on(SETTINGS[name])}"


async def _ap_set_welcome(q, ctx, a):
    ctx.user_data["await"] = {"t": "welcome"}
    await q.message.reply_text(
        "📝 Send the <b>new welcome message</b>.\n\n"
        "• Telegram bold / italic / link formatting works\n"
        "• Premium emoji you send are kept in the message\n"
        "• The user's username card is always added <b>at the bottom</b>\n"
        "• To go back to the default send: <code>default</code>\n\n"
        "Send /cancel to abort.",
        parse_mode="HTML",
    )


async def _ap_reset_welcome(q, ctx, a):
    SETTINGS["welcome_text"] = ""
    save_settings()
    await _ap_edit(q, settings_text(), settings_kb())
    return "✅ Default welcome restored"


async def _ap_set_maint(q, ctx, a):
    ctx.user_data["await"] = {"t": "maint"}
    await q.message.reply_text(
        "🛠️ Send the message users will see while maintenance mode is ON.\n"
        "To go back to the default send: <code>default</code>\n\nSend /cancel to abort.",
        parse_mode="HTML",
    )


async def _ap_set_contact(q, ctx, a):
    ctx.user_data["await"] = {"t": "contact"}
    await q.message.reply_text("💬 Send the support username (e.g. @yourname)\n\nSend /cancel to abort.")


async def _ap_default_limit(q, ctx, a):
    rows = [
        [Btn(str(n) if n else "♾", callback_data=f"ap:dls:{n}") for n in (0, 1, 2, 3, 5, 10, 20)],
        [ib("edit", "Custom number", "ap:dlc", style="primary")],
        _back_row("ap:set"),
    ]
    await _ap_edit(
        q, "📊 <b>SHARED PER-JOIN LIMIT</b>\n\nHow many shared-pool accounts may a user use per join?\n"
           "(a per-user or per-key limit overrides this)",
        InlineKeyboardMarkup(rows),
    )


async def _ap_default_limit_set(q, ctx, a):
    SETTINGS["default_limit"] = max(0, int(a[0]))
    save_settings()
    await _ap_edit(q, settings_text(), settings_kb())
    return "✅ Saved"


async def _ap_default_limit_custom(q, ctx, a):
    ctx.user_data["await"] = {"t": "deflimit"}
    await q.message.reply_text("📊 Send a number (0 = unlimited)\n\nSend /cancel to abort.")


async def _ap_max_acc(q, ctx, a):
    rows = [
        [Btn(str(n) if n else "♾", callback_data=f"ap:mls:{n}") for n in (0, 1, 3, 5, 10, 20, 50)],
        [ib("edit", "Custom number", "ap:mlc", style="primary")],
        _back_row("ap:set"),
    ]
    await _ap_edit(
        q, "📱 <b>MAX ACCOUNTS PER USER</b>\n\nHow many accounts may a normal user add to their own list?",
        InlineKeyboardMarkup(rows),
    )


async def _ap_max_acc_set(q, ctx, a):
    SETTINGS["max_user_accounts"] = max(0, int(a[0]))
    save_settings()
    await _ap_edit(q, settings_text(), settings_kb())
    return "✅ Saved"


async def _ap_max_acc_custom(q, ctx, a):
    ctx.user_data["await"] = {"t": "maxacc"}
    await q.message.reply_text("📱 Send a number (0 = unlimited)\n\nSend /cancel to abort.")


# ── Broadcast ─────────────────────────────────────────────────────────────────
def _bc_recipients(aud: str) -> list:
    out = []
    for uid, u in USERS.items():
        try:
            ui = int(uid)
        except ValueError:
            continue
        st = "admin" if is_admin_user(ui) else _user_status(u)
        if st == "blocked":
            continue
        if aud == "approved" and st not in ("approved", "admin"):
            continue
        out.append(ui)
    return out


async def _ap_bc(q, ctx, a):
    n_app = len(_bc_recipients("approved"))
    n_all = len(_bc_recipients("all"))
    await _ap_edit(
        q, "📢 <b>BROADCAST</b>\n\nWho should receive the message?",
        InlineKeyboardMarkup([
            [Btn(f"✅ Approved users ({n_app})", callback_data="ap:bca:approved", style="success")],
            [Btn(f"👥 All users ({n_all})", callback_data="ap:bca:all", style="primary")],
            _back_row(),
        ]),
    )


async def _ap_bc_aud(q, ctx, a):
    ctx.user_data["await"] = {"t": "bc", "aud": a[0]}
    await q.message.reply_text(
        "📢 Send the message to broadcast (text / photo / video / file).\n\nSend /cancel to abort."
    )


async def _ap_bc_go(q, ctx, a):
    bc = ctx.user_data.pop("bc", None)
    if not bc:
        return "⚠️ Broadcast expired"
    targets = _bc_recipients(bc["aud"])
    await _ap_edit(q, f"📤 Sending to <b>{len(targets)}</b> users...")
    ok = fail = 0
    for rid in targets:
        try:
            await ctx.bot.copy_message(chat_id=rid, from_chat_id=bc["chat"], message_id=bc["mid"])
            ok += 1
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
            try:
                await ctx.bot.copy_message(chat_id=rid, from_chat_id=bc["chat"], message_id=bc["mid"])
                ok += 1
            except Exception:
                fail += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.06)
    log_event(f"📢 broadcast by {q.from_user.id}: ok={ok} fail={fail}")
    await _ap_edit(
        q, f"📢 <b>BROADCAST DONE</b>\n\n✅ Sent : <b>{ok}</b>\n❌ Failed : <b>{fail}</b>",
        InlineKeyboardMarkup([_back_row()]),
    )


async def _ap_bc_cancel(q, ctx, a):
    ctx.user_data.pop("bc", None)
    await _ap_edit(q, panel_text(), panel_kb())
    return "Cancelled"


# ── Stats / Activity / Live / Admins / Backup / Cleanup ──────────────────────
async def _ap_stats(q, ctx, a):
    c = _count_users()
    ks = [key_state(k) for k in KEYS.values()]
    live_j = sum(u.get("stats", {}).get("live_joins", 0) for u in USERS.values())
    ch_j = sum(u.get("stats", {}).get("ch_joins", 0) for u in USERS.values())
    uses = sum(k.get("uses", 0) for k in KEYS.values())
    await _ap_edit(
        q,
        "📊 <b>STATISTICS</b>\n\n"
        f"👥 <b>Users</b> : {c['total']}\n"
        f"   ✅ {c['approved']}  ⏳ {c['pending']}  🚫 {c['blocked']}  ⌛ {c['expired']}  ❌ {c['rejected']}\n\n"
        f"🗝️ <b>Keys</b> : {len(ks)}\n"
        f"   🟢 {ks.count('active')}  ⚪ {ks.count('used')}  ⛔ {ks.count('disabled')}  (activations: {uses})\n\n"
        f"📱 <b>Accounts</b> : {len(load_accounts())}   🟢 In live : {len(live_state)}\n"
        f"🔴 <b>Live joins</b> : {live_j}   🟢 <b>Ch/Grp joins</b> : {ch_j}\n"
        f"👑 <b>Owners</b> : {len(OWNER_IDS)}   🛡️ <b>Admins</b> : {len(admins)}\n"
        f"🕒 <b>Uptime</b> : {_ago_uptime()}",
        InlineKeyboardMarkup([[ib("refresh", "Refresh", "ap:stats", style="success")], _back_row()]),
    )


async def _ap_activity(q, ctx, a):
    last = ACTIVITY[-15:][::-1]
    if not last:
        body = "<i>No activity yet.</i>"
    else:
        body = "\n".join(f"<code>{fmt_ts(e['t'])}</code>\n{html_escape(e['e'])}\n" for e in last)
    await _ap_edit(q, f"📜 <b>ACTIVITY LOG</b>\n\n{body}", InlineKeyboardMarkup([_back_row()]))


async def _ap_live(q, ctx, a):
    if not live_sessions:
        await _ap_edit(
            q, "🟢 <b>LIVE SESSIONS</b>\n\nNo live session is running right now.",
            InlineKeyboardMarkup([[ib("refresh", "Refresh", "ap:live", style="success")], _back_row()]),
        )
        return
    lines = []
    for cid, sess in live_sessions.items():
        lines.append(
            f"• {user_tag(cid)} — <b>{len(sess['phones'])}</b> accounts\n"
            f"   🔗 <code>{html_escape(str(sess.get('link', ''))[:60])}</code>"
        )
    await _ap_edit(
        q, "🟢 <b>LIVE SESSIONS</b>\n\n" + "\n".join(lines),
        InlineKeyboardMarkup([
            [ib("leave_live", "Leave All Live", "ap:liveleave", style="danger")],
            [ib("refresh", "Refresh", "ap:live", style="success")],
            _back_row(),
        ]),
    )


async def _ap_live_leave(q, ctx, a):
    accs = load_accounts()
    total = 0
    for cid in list(live_sessions):
        n = await _do_leave(cid, accs)
        total += max(n, 0)
    log_event(f"🔴 all live sessions ended by {q.from_user.id} ({total} accounts)")
    await _ap_edit(
        q, f"👋 <b>ALL LIVE ENDED</b>\n\n📊 Accounts left : {total}",
        InlineKeyboardMarkup([_back_row()]),
    )


async def _ap_admins(q, ctx, a):
    owners = "\n".join(f"  • <code>{o}</code>" for o in sorted(OWNER_IDS)) or "  <i>(not set)</i>"
    adm = "\n".join(f"  • <code>{x}</code>" for x in sorted(admins)) or "  <i>(no admins)</i>"
    rows = []
    if q.from_user.id in OWNER_IDS:
        rows.append([ib("admins", "Add Admin", "ap:addadm", style="success")])
        for x in sorted(admins):
            rows.append([ib("delete", f"Remove {x}", f"rm_admin:{x}", style="danger")])
        if admins:
            rows.append([ib("delete", "Remove All Admins", "rm_all_admins", style="danger")])
    rows.append(_back_row())
    await _ap_edit(
        q,
        f"{ce('shield', '🛡️')} <b>ADMINS</b>\n\n👑 <b>Owners</b> :\n{owners}\n\n🛡️ <b>Admins ({len(admins)})</b> :\n{adm}",
        InlineKeyboardMarkup(rows),
    )


async def _ap_add_admin(q, ctx, a):
    if q.from_user.id not in OWNER_IDS:
        return "⛔ Owner only"
    ctx.user_data["await"] = {"t": "addadm"}
    await q.message.reply_text("➕ Send the Telegram user ID of the new admin\n\nSend /cancel to abort.")


async def _ap_backup(q, ctx, a):
    if q.from_user.id not in OWNER_IDS:
        return "⛔ Owner only"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for path in (ACCOUNTS_FILE, ADMIN_FILE, USERS_FILE, KEYS_FILE, SETTINGS_FILE, ACTIVITY_FILE):
            if os.path.exists(path):
                z.write(path, os.path.basename(path))
    buf.seek(0)
    await q.message.reply_document(
        document=buf,
        filename=f"fs-vc-joiner-backup-{datetime.now(BD_TZ).strftime('%Y%m%d-%H%M')}.zip",
        caption="💾 Full backup (accounts, users, keys, settings).\n⚠️ Contains session strings — keep it private.",
    )
    return "💾 Backup sent"


async def _ap_cleanup(q, ctx, a):
    dead = [c for c, k in KEYS.items() if key_state(k) in ("used", "disabled")]
    for c in dead:
        del KEYS[c]
    exp = 0
    for u in USERS.values():
        if _user_status(u) == "expired":
            u["status"] = "new"
            u["expires_at"] = None
            exp += 1
    save_keys()
    save_users()
    log_event(f"🧹 cleanup by {q.from_user.id}: keys={len(dead)} expired_users={exp}")
    await _ap_edit(
        q, f"🧹 <b>CLEANUP DONE</b>\n\n🗝️ Used/disabled keys removed : <b>{len(dead)}</b>\n"
           f"⌛ Expired users reset : <b>{exp}</b>",
        InlineKeyboardMarkup([_back_row()]),
    )


# ── Callback router ───────────────────────────────────────────────────────────
AP_ROUTES = {
    "home": _ap_home, "x": _ap_close, "noop": _ap_noop,
    "keys": _ap_keys, "k": _ap_key, "kt": _ap_key_toggle, "kd": _ap_key_del, "kdy": _ap_key_del_yes,
    "kg": None,  # handled separately in admin_cb (_ap_kg with args, _ap_kg_open without)
    "users": _ap_users, "u": _ap_user,
    "ok": _ap_approve, "no": _ap_reject, "bl": _ap_block, "ub": _ap_unblock, "rv": _ap_revoke,
    "lim": _ap_limit_menu, "limset": _ap_limit_set, "limc": _ap_limit_custom,
    "msg": _ap_msg_user, "ud": _ap_user_del, "udy": _ap_user_del_yes, "find": _ap_find,
    "set": _ap_settings, "st": _ap_setting_toggle, "setw": _ap_set_welcome, "setwr": _ap_reset_welcome,
    "setm": _ap_set_maint, "setc": _ap_set_contact,
    "ml": _ap_max_acc, "mls": _ap_max_acc_set, "mlc": _ap_max_acc_custom,
    "sh": _ap_shared_grant, "shx": _ap_shared_revoke,
    "qk": _ap_quick_key, "exp": _ap_export_accounts, "uacc": _ap_user_accounts, "ua": _ap_user_accounts_view,
    "uad": _ap_user_accounts_del, "uady": _ap_user_accounts_del_yes, "apall": _ap_approve_all,
    "pool": _ap_pool_health, "pooldead": _ap_pool_dead, "top": _ap_top_users, "csv": _ap_users_csv,
    "srv": _ap_server, "free": _ap_free_memory, "clri": _ap_clear_incidents,
    "dl": _ap_default_limit, "dls": _ap_default_limit_set, "dlc": _ap_default_limit_custom,
    "bc": _ap_bc, "bca": _ap_bc_aud, "bcgo": _ap_bc_go, "bcx": _ap_bc_cancel,
    "stats": _ap_stats, "act": _ap_activity, "live": _ap_live, "liveleave": _ap_live_leave,
    "admins": _ap_admins, "addadm": _ap_add_admin, "backup": _ap_backup, "clean": _ap_cleanup,
    "em": _ap_em, "eml": _ap_em_list, "emp": _ap_em_pick, "emc": _ap_em_clear, "emn": _ap_em_next,
    "emt": _ap_em_toggle, "emr": _ap_em_reset, "emry": _ap_em_reset_yes,
}


async def admin_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin_user(q.from_user.id):
        await q.answer("⛔ Only owner/admin!", show_alert=True)
        return
    parts = (q.data or "").split(":")
    action = parts[1] if len(parts) > 1 else "home"
    args = parts[2:]
    toast = None
    try:
        if action == "kg":
            fn = _ap_kg if args else _ap_kg_open
        else:
            fn = AP_ROUTES.get(action)
        if fn is None:
            toast = "⚠️ Unknown action"
        else:
            toast = await fn(q, ctx, args)
    except Exception as e:
        logging.exception(f"[ADMIN_CB] {q.data}")
        if isinstance(e, TelegramError) and _is_emoji_error(e):
            _disable_custom_emoji(str(e))
            toast = "⚠️ Emoji ID error — tap again"
        else:
            toast = "⚠️ Error, please try again"
    try:
        await q.answer(toast or "")
    except Exception:
        pass


# ── Text inputs triggered from the panel (group -1, any conversation state) ──
USER_AWAIT = {
    "key": await_key,
    "sess": await_session,
    "qr2fa": await_qr2fa,
    "react_link": await_react_link,
    "react_count": await_react_count,
}

def _nav_kb(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([list(r) for r in rows])


async def pre_input(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    aw = ctx.user_data.get("await")
    if not aw:
        return
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user:
        return
    if msg.text and is_menu_button(msg.text):
        ctx.user_data.pop("await", None)
        return

    kind = aw.get("t")
    handler = USER_AWAIT.get(kind)
    if handler:
        if not has_access_uid(user.id):
            ctx.user_data.pop("await", None)
            return
        ctx.user_data.pop("await", None)
        try:
            await handler(update, ctx, aw)
        except ApplicationHandlerStop:
            raise
        except Exception as e:
            logging.exception("[USER_AWAIT]")
            await msg.reply_text(f"❌ Error: {type(e).__name__}")
        raise ApplicationHandlerStop
    if not is_admin_user(user.id):
        ctx.user_data.pop("await", None)
        return

    text = (msg.text or "").strip()
    ctx.user_data.pop("await", None)
    back_panel = ib("back", "Panel", "ap:home", style="primary")

    try:
        if kind == "find":
            res = _find_users(text)
            if not res:
                await msg.reply_text(
                    "🔎 Nothing found.",
                    reply_markup=_nav_kb([ib("find_user", "Search again", "ap:find", style="primary"), back_panel]),
                )
            else:
                rows = [[Btn(f"{STATUS_ICON.get(st, '•')} {(u.get('name') or str(ui))[:16]} · {ui}",
                             callback_data=f"ap:u:{ui}")] for ui, u, st in res]
                rows.append([back_panel])
                await msg.reply_text(f"🔎 <b>{len(res)}</b> result(s):", parse_mode="HTML",
                                     reply_markup=InlineKeyboardMarkup(rows))

        elif kind == "bc":
            n = len(_bc_recipients(aw["aud"]))
            ctx.user_data["bc"] = {"aud": aw["aud"], "chat": msg.chat_id, "mid": msg.message_id}
            await msg.reply_text(
                f"📢 <b>CONFIRM BROADCAST</b>\n\nThe message above will be sent to <b>{n}</b> users.",
                parse_mode="HTML",
                reply_markup=_nav_kb([
                    ib("send", f"Send to {n}", "ap:bcgo", style="success"),
                    ib("cancel", "Cancel", "ap:bcx", style="danger"),
                ]),
            )

        elif kind == "welcome":
            SETTINGS["welcome_text"] = "" if text.lower() in ("default", "reset") else (msg.text_html or "")
            save_settings()
            log_event(f"📝 welcome message updated by {user.id}")
            await msg.reply_text("✅ Welcome message saved. Preview 👇")
            await safe_send(msg.reply_text, build_welcome(user.id, "new"))
            await msg.reply_text("⚙️ Settings", reply_markup=_nav_kb([ib("settings", "Settings", "ap:set", style="primary")]))

        elif kind == "maint":
            SETTINGS["maintenance_text"] = "" if text.lower() in ("default", "reset") else (msg.text_html or "")
            save_settings()
            await safe_send(msg.reply_text, "✅ Saved. Preview 👇\n\n" + maintenance_msg(),
                            reply_markup=_nav_kb([ib("settings", "Settings", "ap:set", style="primary")]))

        elif kind == "contact":
            SETTINGS["contact"] = text
            save_settings()
            await safe_send(msg.reply_text, f"✅ Support contact : {support_contact()}",
                            reply_markup=_nav_kb([ib("settings", "Settings", "ap:set", style="primary")]))

        elif kind == "maxacc":
            if not text.isdigit():
                ctx.user_data["await"] = aw
                await msg.reply_text("⚠️ Send a number only (0 = unlimited)")
            else:
                SETTINGS["max_user_accounts"] = int(text)
                save_settings()
                await msg.reply_text("✅ Saved",
                                     reply_markup=_nav_kb([ib("settings", "Settings", "ap:set", style="primary")]))

        elif kind in ("limit", "deflimit"):
            if not text.isdigit():
                ctx.user_data["await"] = aw
                await msg.reply_text("⚠️ Send a number only (0 = unlimited)")
            elif kind == "limit":
                u = get_user(aw["uid"])
                if u is not None:
                    u["limit"] = int(text)
                    save_users()
                await msg.reply_text("✅ Limit updated",
                                     reply_markup=_nav_kb([ib("profile", "Profile", f"ap:u:{aw['uid']}", style="primary")]))
            else:
                SETTINGS["default_limit"] = int(text)
                save_settings()
                await msg.reply_text("✅ Default limit saved",
                                     reply_markup=_nav_kb([ib("settings", "Settings", "ap:set", style="primary")]))

        elif kind == "addadm":
            if user.id not in OWNER_IDS:
                await msg.reply_text("⛔ Owner only.")
            else:
                try:
                    uid = int(text)
                except ValueError:
                    ctx.user_data["await"] = aw
                    await msg.reply_text("❌ user_id must be a number.")
                    raise ApplicationHandlerStop
                if uid in OWNER_IDS or uid in admins:
                    await msg.reply_text("⚠️ This user is already an admin / owner.")
                else:
                    admins.add(uid)
                    save_admins(admins)
                    log_event(f"🛡️ admin {uid} added by {user.id}")
                    await msg.reply_text(
                        f"✅ Admin added : <code>{uid}</code>", parse_mode="HTML",
                        reply_markup=_nav_kb([ib("admins", "Admins", "ap:admins", style="primary")]),
                    )

        elif kind == "umsg":
            try:
                await ctx.bot.copy_message(chat_id=aw["uid"], from_chat_id=msg.chat_id, message_id=msg.message_id)
                await msg.reply_text("✅ Message sent.",
                                     reply_markup=_nav_kb([ib("profile", "Profile", f"ap:u:{aw['uid']}", style="primary")]))
            except Exception as e:
                await msg.reply_text(f"❌ Could not send: {e}")

        elif kind == "emoji":
            await em_handle_input(msg, ctx, aw, user.id)

        elif kind == "knote":
            kg = _kg(ctx)
            kg["note"] = text[:60]
            await safe_send(msg.reply_text, kg_text(kg), reply_markup=kg_kb(kg))

    except ApplicationHandlerStop:
        raise
    except Exception as e:
        logging.exception("[PRE_INPUT]")
        await msg.reply_text(f"❌ Error: {e}")
    raise ApplicationHandlerStop


# ── Slash commands for admins ─────────────────────────────────────────────────
async def cmd_genkey(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/genkey [days] [uses] [count] [note...]  - e.g. /genkey 30 1 5 Rahim"""
    if not is_admin(update):
        return
    args = ctx.args or []
    nums = []
    while args and args[0].lstrip("-").isdigit() and len(nums) < 3:
        nums.append(int(args.pop(0)))
    days = nums[0] if len(nums) > 0 else 30
    uses = nums[1] if len(nums) > 1 else 1
    count = max(1, min(nums[2] if len(nums) > 2 else 1, 50))
    note = " ".join(args)[:60]
    codes = [create_key(days, uses, update.effective_user.id, note) for _ in range(count)]
    log_event(f"🔑 {count} key(s) generated by {update.effective_user.id}")
    await update.message.reply_text(
        f"✅ <b>{count} KEY GENERATED</b>\n\n" + "\n".join(f"<code>{c}</code>" for c in codes) +
        f"\n\n⏳ {fmt_days(days)}  •  👥 Uses : {uses if uses else '∞'}",
        parse_mode="HTML",
    )


async def _id_cmd(update, ctx, fn, usage):
    if not is_admin(update):
        return
    if not ctx.args or not ctx.args[0].isdigit():
        await update.message.reply_text(f"📖 Usage: <code>{usage}</code>", parse_mode="HTML")
        return
    uid = int(ctx.args[0])
    if not get_user(uid):
        await update.message.reply_text("⚠️ This user has not started the bot yet.")
        return
    ok = await fn(ctx.bot, uid, update.effective_user.id)
    await update.message.reply_text("✅ Done" if ok else "⚠️ Failed")


async def cmd_approve(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _id_cmd(update, ctx, approve_user, "/approve user_id")


async def cmd_block(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _id_cmd(update, ctx, block_user, "/block user_id")


async def cmd_unblock(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _id_cmd(update, ctx, unblock_user, "/unblock user_id")


# ─── HEALTH CHECK SERVER (Railway) ──────────────────────────────
async def health_handler(request):
    return web.Response(text="✅ FS VC JOINER Bot is alive!", status=200)


async def start_health_server():
    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logging.info(f"✅ Health server running on port {PORT}")


# ─── MAIN ─────────────────────────────────────────────────────────────────────
class _MenuFilter(filters.MessageFilter):
    """Matches only the main-menu button labels (also the bold-unicode ones)."""

    def filter(self, message):
        return bool(message.text) and is_menu_button(message.text)


async def main():
    await start_health_server()

    if not hasattr(ExtBot, "_post"):
        logging.warning("PTB internal _post not found - auto BOLD / Premium emoji disabled (bot still works)")
    # concurrent_updates: a long join by one user never blocks the others
    app = Application.builder().bot(PremiumBot(BOT_TOKEN)).concurrent_updates(True).build()
    conv = ConversationHandler(
        entry_points=[
            CommandHandler("start", cmd_start),
            MessageHandler(_MenuFilter() & ~filters.COMMAND, menu_handler),
            CallbackQueryHandler(add_phone_cb, pattern=r"^add:phone$"),
            CallbackQueryHandler(add_import_cb, pattern=r"^add:import$"),
        ],
        states={
            MAIN_MENU:     [MessageHandler(filters.TEXT & ~filters.COMMAND, menu_handler)],
            WAIT_PHONE:    [MessageHandler(filters.TEXT & ~filters.COMMAND, got_phone)],
            WAIT_CODE:     [
                CommandHandler("resend", resend_cmd),
                CallbackQueryHandler(resend_otp_cb, pattern=r"^resend_otp$"),
                CallbackQueryHandler(cancel_otp_cb, pattern=r"^cancel_otp$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, got_code),
            ],
            WAIT_2FA:      [MessageHandler(filters.TEXT & ~filters.COMMAND, got_2fa)],
            WAIT_LINK:     [MessageHandler(filters.TEXT & ~filters.COMMAND, got_link)],
            WAIT_COUNT:    [MessageHandler(filters.TEXT & ~filters.COMMAND, got_count)],
            WAIT_CH_LINK:  [MessageHandler(filters.TEXT & ~filters.COMMAND, got_ch_link)],
            WAIT_CH_COUNT: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_ch_count)],
            WAIT_ADMIN_ID: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_admin_id)],
            WAIT_IMPORT:   [
                MessageHandler(filters.Document.ALL & ~filters.COMMAND, got_import_file),
                MessageHandler(filters.TEXT & ~filters.COMMAND, got_import_file),
            ],
        },
        fallbacks=[CommandHandler("cancel", cmd_cancel)],
        allow_reentry=True,
    )
    # group -2: current user tracker | group -1: text inputs of panel / key / session / react flows
    app.add_handler(TypeHandler(Update, track_user), group=-2)
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, pre_input), group=-1)

    app.add_handler(conv)
    app.add_handler(CallbackQueryHandler(admin_cb,              pattern=r"^ap:"))
    app.add_handler(CallbackQueryHandler(dash_cb,               pattern=r"^dash:"))
    app.add_handler(CallbackQueryHandler(access_cb,             pattern=r"^acc:(enter|switch)$"))
    app.add_handler(CallbackQueryHandler(export_cb,             pattern=r"^acc:export$"))
    app.add_handler(CallbackQueryHandler(req_access_cb,         pattern=r"^req_access$"))
    app.add_handler(CallbackQueryHandler(add_sess_cb,           pattern=r"^add:sess$"))
    app.add_handler(CallbackQueryHandler(add_qr_cb,             pattern=r"^add:qr$"))
    app.add_handler(CallbackQueryHandler(add_qr_cancel_cb,      pattern=r"^add:qrx$"))
    app.add_handler(CallbackQueryHandler(react_pick_cb,         pattern=r"^rx:"))
    app.add_handler(CallbackQueryHandler(live_hand_raise_cb,    pattern=r"^live_hand_raise$"))
    app.add_handler(CallbackQueryHandler(live_leave_cb,         pattern=r"^live_leave$"))
    app.add_handler(CallbackQueryHandler(remove_cb,             pattern=r"^remove:"))
    app.add_handler(CallbackQueryHandler(remove_all_cb,         pattern=r"^remove_all$"))
    app.add_handler(CallbackQueryHandler(confirm_remove_cb,     pattern=r"^confirm_remove:"))
    app.add_handler(CallbackQueryHandler(confirm_remove_all_cb, pattern=r"^confirm_remove_all$"))
    app.add_handler(CallbackQueryHandler(cancel_remove_cb,      pattern=r"^cancel_remove$"))
    app.add_handler(CallbackQueryHandler(rm_admin_cb,           pattern=r"^rm_admin:"))
    app.add_handler(CallbackQueryHandler(rm_all_admins_cb,      pattern=r"^rm_all_admins$"))
    app.add_handler(CommandHandler("add",     cmd_add))
    app.add_handler(CommandHandler("rm",      cmd_rm))
    app.add_handler(CommandHandler("admins",  cmd_admins))
    app.add_handler(CommandHandler("raise",   cmd_raise))
    app.add_handler(CommandHandler("leave",   cmd_leave))
    app.add_handler(CommandHandler("emojiid", cmd_emojiid))
    app.add_handler(CommandHandler("panel",   cmd_panel))
    app.add_handler(CommandHandler("genkey",  cmd_genkey))
    app.add_handler(CommandHandler("approve", cmd_approve))
    app.add_handler(CommandHandler("block",   cmd_block))
    app.add_handler(CommandHandler("unblock", cmd_unblock))
    # text without a conversation state (e.g. after a restart)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, stale_handler))
    app.add_error_handler(on_error)

    print("🤖 FS VC JOINER Bot starting...")
    async with app:
        await app.initialize()
        await app.bot.delete_webhook(drop_pending_updates=True)
        await asyncio.sleep(1)
        await app.start()
        await load_owner_names(app.bot)
        asyncio.create_task(_warm_all())
        await app.updater.start_polling(
            drop_pending_updates=True,
            allowed_updates=Update.ALL_TYPES,
        )
        print("✅ FS VC JOINER Bot is running!")
        try:
            await asyncio.Event().wait()
        finally:
            for ph in list(watchdog_tasks):
                _stop_watchdog(ph)
            live_state.clear()


if __name__ == "__main__":
    asyncio.run(main())
