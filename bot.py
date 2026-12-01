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
    CheckChatInviteRequest, ImportChatInviteRequest, GetFullChatRequest
)
from telethon.tl.functions.phone import (
    LeaveGroupCallRequest, EditGroupCallParticipantRequest
)
from telethon.tl.types import (
    InputPeerSelf, UpdateGroupCallParticipants,
    Channel, Chat as TelegramChat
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
# সব secret শুধু Railway Variables থেকে আসবে — কোডে কখনো token/hash বসাবেন না।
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
OWNER_LIST  = _parse_ids(_env("OWNER_ID"))          # একাধিক Owner: 111,222
OWNER_IDS   = set(OWNER_LIST)
OWNER_ID    = OWNER_LIST[0] if OWNER_LIST else 0
API_ID      = _env_int("API_ID")
API_HASH    = _env("API_HASH")
DEV_CONTACT = _env("DEV_CONTACT")                   # যেমন @yourusername (Support বাটনে দেখাবে)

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

# Railway-তে Volume mount করলে DATA_DIR (অথবা RAILWAY_VOLUME_MOUNT_PATH) এ ডাটা সেভ হবে,
# তাই redeploy করলেও accounts / users / keys হারাবে না।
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
BTN_JOIN_LIVE   = "🔴 JOIN LIVE"
BTN_JOIN_CH     = "🟢 JOIN CH/GRP"
BTN_ADD_ACCOUNT = "➕ ADD ACCOUNT"
BTN_ALL_ACCOUNT = "🗄️ ALL ACCOUNT"
BTN_ADD_ADMIN   = "➕ ADD ADMIN"
BTN_ALL_ADMIN   = "🗄️ ALL ADMIN"
BTN_BOT_IMPORT  = "📥 BOT IMPORT"
BTN_BOT_EXPORT  = "📤 BOT EXPORT"
BTN_ADMIN_PANEL = "👑 ADMIN PANEL"
BTN_MY_PLAN     = "👤 MY PLAN"
BTN_SUPPORT     = "💬 SUPPORT"

ALL_MENU_KEYWORDS = (
    "JOIN LIVE",
    "JOIN CH/GRP",
    "ADD ACCOUNT",
    "ALL ACCOUNT",
    "ADD ADMIN",
    "ALL ADMIN",
    "BOT IMPORT",
    "BOT EXPORT",
    "ADMIN PANEL",
    "MY PLAN",
    "SUPPORT",
)


def _norm(text: str) -> str:
    """𝗕𝗢𝗟𝗗 unicode বাটন-লেখাকেও সাধারণ ইংরেজি বড় হাতের অক্ষরে নামিয়ে আনে।"""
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
        try:  # নষ্ট ফাইল হারিয়ে না ফেলে পাশে রেখে দিই
            os.replace(path, path + ".corrupt")
        except Exception:
            pass
    return default


def _write_json(path: str, data) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)  # atomic — crash হলেও ফাইল নষ্ট হবে না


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
    "key_required": True,        # Start চাপলে Access Key চাইবে
    "approval_required": True,   # Key দেওয়ার পর Admin Approval লাগবে
    "maintenance": False,        # চালু থাকলে ইউজাররা বট ব্যবহার করতে পারবে না
    "maintenance_text": "",
    "welcome_text": "",          # ফাঁকা = ডিফল্ট বড় Welcome মেসেজ
    "contact": "",               # Support username (ফাঁকা হলে DEV_CONTACT)
    "default_limit": 0,          # ইউজার প্রতি একবারে সর্বোচ্চ কয়টা account (0 = আনলিমিটেড)
    "notify_admins": True,       # নতুন request এলে Admin-দের নোটিফাই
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


def log_event(text: str):
    ACTIVITY.append({"t": int(time.time()), "e": text})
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
# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  প্রতিটি বাটনের পাশে Premium Emoji বসাতে নিচের লিস্টে quote ("") এর       ║
# ║  ভিতর Custom Emoji ID বসিয়ে দিন। ফাঁকা ("") থাকলে সাধারণ emoji দেখাবে।   ║
# ║                                                                          ║
# ║  ID পাওয়ার নিয়ম: বটে  /emojiid  লিখে স্পেস দিয়ে Premium emoji পাঠান,    ║
# ║  অথবা কোনো Premium emoji মেসেজে reply করে /emojiid লিখুন।                ║
# ║                                                                          ║
# ║  উদাহরণ:  "join_live": "5368324170671202286",                            ║
# ║  (বট ওনারের Telegram Premium থাকতে হবে। ID ভুল হলে বট নিজে থেকেই           ║
# ║   সব Premium emoji বন্ধ করে সাধারণ emoji দিয়ে চলবে।)                     ║
# ╚══════════════════════════════════════════════════════════════════════════╝
CUSTOM_EMOJI_IDS = {
    # ── মেইন মেনু (নিচের Reply Keyboard) ──────────────────────────────────
    "join_live":      "",   # 🔴 JOIN LIVE
    "join_ch":        "",   # 🟢 JOIN CH/GRP
    "add_account":    "",   # ➕ ADD ACCOUNT
    "all_account":    "",   # 🗄️ ALL ACCOUNT
    "add_admin":      "",   # ➕ ADD ADMIN
    "all_admin":      "",   # 🗄️ ALL ADMIN
    "bot_import":     "",   # 📥 BOT IMPORT
    "bot_export":     "",   # 📤 BOT EXPORT
    "admin_panel":    "",   # 👑 ADMIN PANEL
    "my_plan":        "",   # 👤 MY PLAN
    "support":        "",   # 💬 SUPPORT

    # ── Live কার্ড বাটন ───────────────────────────────────────────────────
    "hand_raise":     "",   # ✋ Hand Raise All
    "leave_live":     "",   # 🔴 Leave Live

    # ── মেসেজের ভিতরের emoji (<tg-emoji>) ──────────────────────────────────
    "bolt":           "",   # ⚡
    "cam":            "",   # 🎥
    "ok":             "",   # ✅
    "party":          "",   # 🎉
    "key":            "",   # 🔑
    "crown":          "",   # 👑
    "shield":         "",   # 🛡️
    "lock":           "",   # 🔐

    # ── Admin Panel বাটন ────────────────────────────────────────────────
    "gen_key":        "",   # 🔑 Generate Key
    "all_keys":       "",   # 🗝️ All Keys
    "pending":        "",   # ⏳ Pending
    "all_users":      "",   # 👥 All Users
    "blocked":        "",   # 🚫 Blocked
    "find_user":      "",   # 🔎 Find User
    "broadcast":      "",   # 📢 Broadcast
    "stats":          "",   # 📊 Stats
    "settings":       "",   # ⚙️ Settings
    "live_sessions":  "",   # 🟢 Live Sessions
    "activity":       "",   # 📜 Activity
    "backup":         "",   # 💾 Backup
    "cleanup":        "",   # 🧹 Cleanup
    "refresh":        "",   # 🔄 Refresh
    "close":          "",   # ✖️ Close
    "admins":         "",   # 🛡️ Admins
    "back":           "",   # ⬅️ Back
    "next":           "",   # ➡️ Next
    "prev":           "",   # ⬅️ Prev
    "approve":        "",   # ✅ Approve
    "reject":         "",   # ❌ Reject
    "block":          "",   # 🚫 Block
    "unblock":        "",   # ♻️ Unblock
    "revoke":         "",   # ⛔ Revoke
    "profile":        "",   # 👤 Profile
    "extend":         "",   # ⏳ Extend
    "limit":          "",   # 📊 Limit
    "message":        "",   # ✉️ Message
    "delete":         "",   # 🗑️ Delete
    "edit":           "",   # ✏️ Edit
    "toggle_on":      "",   # 🟢 ON
    "toggle_off":     "",   # 🔴 OFF
    "generate":       "",   # ✅ Generate
    "request_access": "",   # 📝 Request Access
    "send":           "",   # 📤 Send
    "note":           "",   # 📝 Note
    "skip":           "",   # ⚡ Skip approval
    "emoji_mgr":      "",   # 💎 Emoji Manager

    # ── সাধারণ বাটন (Add Account / Remove ইত্যাদি) ─────────────────────────
    "resend":         "",   # 🔄 Resend Code
    "cancel":         "",   # ❌ Cancel
    "remove":         "",   # 🗑️ Remove
    "confirm":        "",   # ✅ Yes
}

# Railway Variable দিয়েও দেওয়া যায়: EMOJI_JOIN_LIVE, EMOJI_ADMIN_PANEL ... (কোডের চেয়ে অগ্রাধিকার পাবে)
for _k in list(CUSTOM_EMOJI_IDS):
    _v = _env("EMOJI_" + _k.upper())
    if _v:
        CUSTOM_EMOJI_IDS[_k] = _v

# ── Bot-এর ভিতর থেকে (Admin Panel → Emoji Manager) সেট করা ID এখানে সেভ হয় ────────
CODE_EMOJI_DEFAULTS = dict(CUSTOM_EMOJI_IDS)
EMOJI_FILE = dpath("emoji.json")
_emoji_state = _read_json(EMOJI_FILE, {})
if not isinstance(_emoji_state, dict):
    _emoji_state = {}
SLOT_OVERRIDES: dict = dict(_emoji_state.get("slots") or {})   # বাটন-স্লট → ID
EMOJI_MAP: dict = dict(_emoji_state.get("map") or {})          # সাধারণ emoji → Premium ID (সব মেসেজে)
PREMIUM_ENABLED = bool(_emoji_state.get("enabled", True))
for _k, _v in SLOT_OVERRIDES.items():
    if _k in CUSTOM_EMOJI_IDS:
        CUSTOM_EMOJI_IDS[_k] = _v


def save_emoji():
    _write_json(EMOJI_FILE, {"enabled": PREMIUM_ENABLED, "slots": SLOT_OVERRIDES, "map": EMOJI_MAP})


def _ekey(e: str) -> str:
    return (e or "").replace("\ufe0f", "")


FALLBACK_EMOJI = {
    "join_live": "🔴", "join_ch": "🟢", "add_account": "➕", "all_account": "🗄️",
    "add_admin": "➕", "all_admin": "🗄️", "bot_import": "📥", "bot_export": "📤",
    "admin_panel": "👑", "my_plan": "👤", "support": "💬",
    "hand_raise": "✋", "leave_live": "🔴",
    "gen_key": "🔑", "all_keys": "🗝️", "pending": "⏳", "all_users": "👥", "blocked": "🚫",
    "find_user": "🔎", "broadcast": "📢", "stats": "📊", "settings": "⚙️",
    "live_sessions": "🟢", "activity": "📜", "backup": "💾", "cleanup": "🧹",
    "refresh": "🔄", "close": "✖️", "admins": "🛡️", "back": "⬅️", "next": "➡️", "prev": "⬅️",
    "approve": "✅", "reject": "❌", "block": "🚫", "unblock": "♻️", "revoke": "⛔",
    "profile": "👤", "extend": "⏳", "limit": "📊", "message": "✉️", "delete": "🗑️",
    "edit": "✏️", "toggle_on": "🟢", "toggle_off": "🔴", "generate": "✅",
    "request_access": "📝", "send": "📤", "note": "📝", "skip": "⚡",
    "resend": "🔄", "cancel": "❌", "remove": "🗑️", "confirm": "✅",
    "emoji_mgr": "💎", "bolt": "⚡", "cam": "🎥", "ok": "✅", "party": "🎉", "key": "🔑",
    "crown": "👑", "shield": "🛡️", "lock": "🔐",
}


def slot_id(key: str) -> str:
    """বাটন/স্লটের Premium ID: আগে স্লটের নিজের ID, না থাকলে তার সাধারণ emoji-র Map ID।"""
    if not PREMIUM_ENABLED:
        return ""
    eid = CUSTOM_EMOJI_IDS.get(key, "")
    if eid:
        return eid
    return EMOJI_MAP.get(_ekey(FALLBACK_EMOJI.get(key, "")), "")


def bold_text(s: str) -> str:
    """বাটনের লেখা 𝗕𝗢𝗟𝗗 করে (Telegram বাটনে ফরম্যাটিং চলে না, তাই Unicode bold)।"""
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
    """প্রতিটি মেসেজ BOLD করে + Map-এ থাকা emoji-কে Premium emoji বানায়।
    plain=True হলে আগে HTML escape করা হয় (যে মেসেজে parse_mode ছিল না)।"""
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
    """সব sendMessage / editMessageText / caption-কে BOLD + Premium emoji করে পাঠায়।
    কোনো কারণে রূপান্তর ব্যর্থ হলে আসল মেসেজই যায় — বট কখনো থেমে যাবে না।"""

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
    """(label, icon_id): Premium emoji থাকলে label-এ আলাদা emoji বসবে না।"""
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
    """Red 4x2 reply keyboard (BA VC JOINER) + Admin Panel row — Owner/Admin only."""
    return ReplyKeyboardMarkup(
        [
            [kbtn("join_live", "JOIN LIVE"),     kbtn("join_ch", "JOIN CH/GRP")],
            [kbtn("add_account", "ADD ACCOUNT"), kbtn("all_account", "ALL ACCOUNT")],
            [kbtn("add_admin", "ADD ADMIN"),     kbtn("all_admin", "ALL ADMIN")],
            [kbtn("bot_import", "BOT IMPORT"),   kbtn("bot_export", "BOT EXPORT")],
            [kbtn("admin_panel", "ADMIN PANEL", style="primary")],
        ],
        resize_keyboard=True,
    )


def user_kb():
    """Approved ইউজারদের কিবোর্ড।"""
    return ReplyKeyboardMarkup(
        [
            [kbtn("join_live", "JOIN LIVE"), kbtn("join_ch", "JOIN CH/GRP")],
            [kbtn("my_plan", "MY PLAN", style="primary"), kbtn("support", "SUPPORT", style="primary")],
        ],
        resize_keyboard=True,
    )


def main_kb(uid: int = None):
    """Role অনুযায়ী কিবোর্ড — uid না দিলে বর্তমান ইউজারের।"""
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
# এই ContextVar প্রতিটি update-এর শুরুতে বর্তমান ইউজারের ID রাখে, যাতে main_kb() /
# error masking সঠিক role অনুযায়ী কাজ করে (track_user handler দেখুন)।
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


# ─── ACCESS CONTROL (Access Key + Approval) ───────────────────────────────────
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
    """/start বা গেটে এলে ইউজারের নাম/username রেকর্ড করে রাখে।"""
    key = str(user.id)
    u = USERS.get(key)
    if u is None:
        u = {"status": "new", "first_seen": now_ts(), "stats": {}}
        USERS[key] = u
    u["name"] = (user.full_name or "").strip() or str(user.id)
    u["username"] = user.username or ""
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


def user_limit(uid: int) -> int:
    """একবারে সর্বোচ্চ কয়টা account ব্যবহার করতে পারবে (0 = আনলিমিটেড)।"""
    if is_admin_user(uid):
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
    """Error লাইন (ডুপ্লিকেট ছাড়া)। সাধারণ ইউজারের কাছে ফোন নাম্বার মাস্ক করা থাকবে।"""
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
    """অন্য কারো Live-এ ব্যস্ত account একই সময়ে দ্বিতীয়বার ব্যবহার করা হবে না।"""
    st = live_state.get(phone)
    return st is None or st.get("owner_chat") == chat_id


def support_contact() -> str:
    c = (SETTINGS.get("contact") or DEV_CONTACT or "").strip()
    if not c:
        return "Admin"
    if c.startswith("http"):
        return html_escape(c)
    return html_escape(c if c.startswith("@") else f"@{c}")


def _no_accounts_msg() -> str:
    if is_admin_user(current_uid()):
        return "❌ Please add an account first."
    return "❌ এই মুহূর্তে কোনো account উপলব্ধ নেই। Admin-এর সাথে যোগাযোগ করুন।"


def maintenance_msg() -> str:
    return SETTINGS.get("maintenance_text") or (
        "🛠️ <b>SERVER WORK IN PROGRESS</b>\n\n"
        "বটে এখন আপডেটের কাজ চলছে। কিছুক্ষণ পরে আবার চেষ্টা করুন।"
    )


# ─── ACCESS KEYS ──────────────────────────────────────────────────────────────
KEY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def new_key_code() -> str:
    while True:
        code = "BA-" + "-".join(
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
        "days": int(days),            # Approve হওয়ার পর কত দিন চলবে (0 = Lifetime)
        "max_uses": int(uses),        # কতজন ব্যবহার করতে পারবে (0 = আনলিমিটেড)
        "uses": 0,
        "active": True,
        "skip_approval": bool(skip_approval),
        "limit": limit,               # এই key-র ইউজারের account limit (None = ডিফল্ট)
        "note": note,
        "used_by": [],
    }
    save_keys()
    return code


def normalize_key(raw: str) -> str:
    t = re.sub(r"\s+", "", raw or "").upper()
    m = re.fullmatch(r"BA([A-Z0-9]{4})([A-Z0-9]{4})([A-Z0-9]{4})", t)
    if m:
        t = "BA-" + "-".join(m.groups())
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
    """Telegram ID reject করলে সাময়িকভাবে সব Premium emoji বন্ধ (সেভ করা ডাটা নষ্ট হয় না)।"""
    global PREMIUM_ENABLED
    logging.warning(f"[CUSTOM_EMOJI] Disabled due to Telegram API error: {reason}")
    PREMIUM_ENABLED = False


async def safe_send(send_fn, text: str, **kw):
    """HTML পার্স এরর হলে ট্যাগ ছাড়া প্লেইন টেক্সটে পাঠায়।"""
    try:
        return await send_fn(text, parse_mode="HTML", **kw)
    except BadRequest as e:
        low = str(e).lower()
        if "parse" in low or "entit" in low:
            return await send_fn(html_unescape(re.sub(r"<[^>]+>", "", text)), **kw)
        raise


# ─── WELCOME MESSAGE (Start চাপলে বড় মেসেজ + নিচে ইউজারনেম) ───────────────────
def default_welcome() -> str:
    return (
        f"{ce('bolt', '⚡')} <b>𝗕𝗔 𝗩𝗖 𝗝𝗢𝗜𝗡𝗘𝗥</b> {ce('bolt', '⚡')}\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n\n"
        "🎉 <b>স্বাগতম!</b>\n"
        "সবচেয়ে পাওয়ারফুল <b>Live VC Joiner</b> বটে আপনাকে স্বাগত জানাচ্ছি।\n\n"
        "✨ <b>বটের ফিচারসমূহ</b>\n"
        "🔴 Multi-Account Live / VC Join\n"
        "🟢 Channel &amp; Group Bulk Join\n"
        "✋ Hand Raise All &amp; Leave Live\n"
        "🛡️ Auto-Rejoin Watchdog &amp; Auto-Mute Protection\n"
        "⚡ 24/7 Fast &amp; Stable Server\n\n"
        f"{ce('lock', '🔐')} <b>এই বটটি ব্যবহার করতে Access Key লাগবে।</b>\n"
        "Key পেতে Admin-এর সাথে যোগাযোগ করুন।"
    )


def welcome_body() -> str:
    return SETTINGS.get("welcome_text") or default_welcome()


def build_welcome(uid: int, state: str) -> str:
    u = get_user(uid) or {}
    parts = [welcome_body(), "\n\n━━━━━━━━━━━━━━━━━━━━━━\n"]

    if state == "admin":
        owners = ", ".join(f"<code>{o}</code>" for o in sorted(OWNER_IDS))
        parts.append(
            f"{ce('crown', '👑')} <b>Owner</b> : {owners}\n"
            f"{ce('shield', '🛡️')} <b>Admins</b> : {len(admins)}\n"
            f"👥 <b>Accounts</b> : {len(load_accounts())}\n\n"
            "<b>Now You Can Use This Bot....</b>\n"
        )
    elif state == "approved":
        parts.append(
            f"{ce('ok', '✅')} <b>Access Active</b> : {fmt_left(u.get('expires_at'))}\n\n"
            "<b>Now You Can Use This Bot....</b>\n"
        )
    elif state == "pending":
        parts.append(
            "⏳ <b>আপনার রিকোয়েস্ট Admin Approval-এর অপেক্ষায় আছে।</b>\n"
            "Approve হলেই এখানে জানিয়ে দেওয়া হবে।\n"
        )
    else:
        if state == "expired":
            parts.append("⌛ <i>আপনার আগের Access-এর মেয়াদ শেষ হয়েছে।</i>\n")
        elif state == "rejected":
            parts.append("❌ <i>আপনার আগের রিকোয়েস্ট Reject হয়েছে।</i>\n")
        if SETTINGS.get("key_required"):
            parts.append(
                f"{ce('key', '🔑')} <b>আপনার Access Key নিচে পাঠান 👇</b>\n"
                "<i>Format</i> : <code>BA-XXXX-XXXX-XXXX</code>\n"
            )
        else:
            parts.append("📝 নিচের <b>Request Access</b> বাটনে চাপুন 👇\n")

    parts.append("━━━━━━━━━━━━━━━━━━━━━━\n")
    parts.append(
        f"<blockquote>👤 <b>User</b> : {user_tag(uid, u)}\n🆔 <b>ID</b> : <code>{uid}</code></blockquote>"
    )
    return "".join(parts)


def request_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[ib("request_access", "Request Access", "req_access", style="success")]])


def _welcome_markup(uid: int, state: str):
    if state in ("admin", "approved"):
        return main_kb(uid)
    if state in ("new", "expired", "rejected") and not SETTINGS.get("key_required"):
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
    days = int(u.get("key_days") or 0)
    u["status"] = "approved"
    u["approved_at"] = now_ts()
    u["approved_by"] = by
    u["expires_at"] = now_ts() + days * 86400 if days > 0 else None
    if u.get("key_limit") is not None:
        u["limit"] = u["key_limit"]
    save_users()


def request_card(uid: int) -> str:
    u = get_user(uid) or {}
    code = u.get("key")
    key_line = f"🔑 <b>Key</b> : <code>{html_escape(code)}</code>\n" if code else "🔑 <b>Key</b> : (no key)\n"
    note = (KEYS.get(code, {}) or {}).get("note") if code else ""
    if note:
        key_line += f"📝 <b>Note</b> : {html_escape(note)}\n"
    return (
        "🆕 <b>NEW ACCESS REQUEST</b>\n\n"
        "<blockquote>"
        f"👤 <b>User</b> : {user_tag(uid, u)}\n"
        f"🆔 <b>ID</b> : <code>{uid}</code>\n"
        f"{key_line}"
        f"⏳ <b>Validity</b> : {fmt_days(u.get('key_days'))}\n"
        f"🕒 <b>Time</b> : {fmt_ts(u.get('requested_at'))}"
        "</blockquote>"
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
    """Approval সিস্টেম — 'approved' (সরাসরি) অথবা 'pending' (Admin-এর অপেক্ষায়) ফেরত দেয়।"""
    u = get_user(uid)
    if not SETTINGS.get("approval_required"):
        _apply_approval(uid, "auto")
        log_event(f"✅ {u.get('name')} ({uid}) auto-approved")
        return "approved"
    u["status"] = "pending"
    u["requested_at"] = now_ts()
    save_users()
    log_event(f"🆕 {u.get('name')} ({uid}) requested access")
    if SETTINGS.get("notify_admins", True):
        await notify_admins(bot, request_card(uid), request_admin_kb(uid))
    return "pending"


def approved_text(uid: int) -> str:
    return (
        "🎉 <b>ACCESS APPROVED!</b>\n\n"
        f"{plan_text(uid)}\n\n"
        "নিচের মেনু থেকে ব্যবহার শুরু করুন 👇"
    )


def plan_text(uid: int) -> str:
    u = get_user(uid) or {}
    lim = user_limit(uid)
    stats = u.get("stats", {})
    return (
        "<blockquote>"
        f"📅 <b>Validity</b> : {fmt_left(u.get('expires_at'))}\n"
        f"📊 <b>Account limit</b> : {lim if lim else 'Unlimited'} per join\n"
        f"🔴 <b>Live joins</b> : {stats.get('live_joins', 0)}\n"
        f"🟢 <b>Channel/Group joins</b> : {stats.get('ch_joins', 0)}"
        "</blockquote>"
    )


async def try_redeem(update: Update, ctx: ContextTypes.DEFAULT_TYPE, raw: str):
    """ইউজার Access Key পাঠালে যাচাই করে → Approval / সরাসরি Access।"""
    user = update.effective_user
    uid = user.id
    msg = update.effective_message
    touch_user(user)

    if _throttled(uid):
        await msg.reply_text(
            "⏳ অনেকবার ভুল key দিয়েছেন। ১০ মিনিট পরে আবার চেষ্টা করুন।",
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    code = normalize_key(raw)
    k = KEYS.get(code)
    problem = None
    if not k:
        problem = "❌ <b>Invalid Access Key.</b>"
    elif key_state(k) == "disabled":
        problem = "⛔ <b>এই Key বন্ধ করে দেওয়া হয়েছে।</b>"
    elif key_state(k) == "used":
        problem = "⚠️ <b>এই Key আগেই ব্যবহার হয়ে গেছে।</b>"
    elif uid in k.get("used_by", []):
        problem = "⚠️ <b>এই Key আপনি আগেই ব্যবহার করেছেন।</b>"

    if problem:
        _note_fail(uid)
        await safe_send(
            msg.reply_text,
            f"{problem}\n\nসঠিক key পাঠান অথবা {support_contact()}-এর সাথে যোগাযোগ করুন।",
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    # ✔ valid key
    k["uses"] = k.get("uses", 0) + 1
    k.setdefault("used_by", []).append(uid)
    save_keys()
    u = get_user(uid)
    u["key"] = code
    u["key_days"] = int(k.get("days", 0))
    u["key_limit"] = k.get("limit")
    save_users()

    if k.get("skip_approval"):
        _apply_approval(uid, "key")
        log_event(f"🔑 {u.get('name')} ({uid}) activated via key (no approval)")
        await safe_send(msg.reply_text, approved_text(uid), reply_markup=user_kb())
        return

    result = await submit_request(ctx.bot, uid)
    if result == "approved":
        await safe_send(msg.reply_text, approved_text(uid), reply_markup=user_kb())
    else:
        await safe_send(
            msg.reply_text,
            f"{ce('ok', '✅')} <b>Key Accepted!</b>\n\n"
            "⏳ আপনার রিকোয়েস্ট Admin-এর কাছে পাঠানো হয়েছে।\n"
            "Approve হলেই এখানে জানানো হবে।",
            reply_markup=ReplyKeyboardRemove(),
        )


async def approve_user(bot, uid: int, by: int) -> bool:
    u = get_user(uid)
    if not u:
        return False
    _apply_approval(uid, by)
    log_event(f"✅ {u.get('name')} ({uid}) approved by {by}")
    try:
        await safe_send(partial(bot.send_message, uid), approved_text(uid), reply_markup=user_kb())
    except Exception as e:
        logging.warning(f"[APPROVE] notify {uid}: {e}")
    return True


def _refund_key(uid: int):
    u = get_user(uid) or {}
    code = u.get("key")
    k = KEYS.get(code) if code else None
    if k and uid in k.get("used_by", []):
        k["used_by"].remove(uid)
        k["uses"] = max(0, k.get("uses", 1) - 1)
        save_keys()


async def reject_user(bot, uid: int, by: int) -> bool:
    u = get_user(uid)
    if not u:
        return False
    _refund_key(uid)
    u["status"] = "rejected"
    save_users()
    log_event(f"❌ {u.get('name')} ({uid}) rejected by {by}")
    try:
        await safe_send(
            partial(bot.send_message, uid),
            f"❌ <b>আপনার রিকোয়েস্ট Reject করা হয়েছে।</b>\n\nযোগাযোগ: {support_contact()}",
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
    log_event(f"🚫 {u.get('name')} ({uid}) blocked by {by}")
    try:
        await safe_send(
            partial(bot.send_message, uid),
            "🚫 <b>আপনাকে এই বট থেকে Block করা হয়েছে।</b>",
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
    log_event(f"♻️ {u.get('name')} ({uid}) unblocked by {by}")
    try:
        await safe_send(
            partial(bot.send_message, uid),
            "♻️ <b>আপনার Block তুলে নেওয়া হয়েছে।</b>\n/start চাপুন।",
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
    save_users()
    log_event(f"⛔ {u.get('name')} ({uid}) access revoked by {by}")
    try:
        await safe_send(
            partial(bot.send_message, uid),
            "⛔ <b>আপনার Access বাতিল করা হয়েছে।</b>\n\nআবার ব্যবহার করতে /start চাপুন।",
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
                        "⚠️ কোনো Premium Emoji ID ভুল ছিল, তাই সব Premium emoji সাময়িকভাবে বন্ধ "
                        "করা হয়েছে। Admin Panel → Emoji Manager থেকে ID ঠিক করে Premium আবার ON করুন।",
                    )
                except Exception:
                    pass


# ─── /start & MAIN MENU ───────────────────────────────────────────────────────
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    ctx.user_data.pop("await", None)
    touch_user(user)
    uid = user.id
    state = access_state(uid)

    if state == "blocked":
        await update.message.reply_text(
            "🚫 <b>আপনাকে এই বট থেকে Block করা হয়েছে।</b>\n\n"
            f"যোগাযোগ: {support_contact()}",
            parse_mode="HTML",
            reply_markup=ReplyKeyboardRemove(),
        )
        return MAIN_MENU

    if state == "approved" and SETTINGS.get("maintenance"):
        await safe_send(update.message.reply_text, maintenance_msg(), reply_markup=user_kb())
        return MAIN_MENU

    # key লাগবে না + approval লাগবে না → সরাসরি Access
    if state in ("new", "expired", "rejected") and not SETTINGS.get("key_required") \
            and not SETTINGS.get("approval_required") and not SETTINGS.get("maintenance"):
        u = get_user(uid)
        u.pop("key", None)
        u["key_days"] = 0
        _apply_approval(uid, "auto")
        state = "approved"

    if state in ("new", "expired", "rejected") and SETTINGS.get("maintenance"):
        await safe_send(update.message.reply_text, maintenance_msg(), reply_markup=ReplyKeyboardRemove())
        return MAIN_MENU

    await send_welcome(update.message.reply_text, uid, state)
    return MAIN_MENU


async def gate_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE, state: str, text: str):
    """Approved নন এমন ইউজার কিছু লিখলে: key হিসেবে যাচাই / স্ট্যাটাস মেসেজ।"""
    msg = update.message
    touch_user(update.effective_user)

    if state == "blocked":
        await msg.reply_text("🚫 আপনাকে এই বট থেকে Block করা হয়েছে।", reply_markup=ReplyKeyboardRemove())
        return MAIN_MENU
    if SETTINGS.get("maintenance"):
        await safe_send(msg.reply_text, maintenance_msg(), reply_markup=ReplyKeyboardRemove())
        return MAIN_MENU
    if state == "pending":
        await msg.reply_text(
            "⏳ আপনার রিকোয়েস্ট Admin Approval-এর অপেক্ষায় আছে। অনুগ্রহ করে অপেক্ষা করুন।",
            reply_markup=ReplyKeyboardRemove(),
        )
        return MAIN_MENU

    # new / expired / rejected
    if SETTINGS.get("key_required"):
        if text and not is_menu_button(text):
            await try_redeem(update, ctx, text)
        else:
            await safe_send(
                msg.reply_text,
                f"{ce('key', '🔑')} <b>ACCESS KEY REQUIRED</b>\n\n"
                "আপনার Access Key পাঠান 👇\n"
                "<i>Format</i> : <code>BA-XXXX-XXXX-XXXX</code>\n\n"
                f"Key নেই? {support_contact()}-এর সাথে যোগাযোগ করুন।",
                reply_markup=ReplyKeyboardRemove(),
            )
        return MAIN_MENU

    await safe_send(
        msg.reply_text,
        "📝 <b>ACCESS REQUIRED</b>\n\nনিচের বাটনে চাপ দিয়ে Access Request পাঠান 👇",
        reply_markup=request_kb(),
    )
    return MAIN_MENU


async def req_access_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    touch_user(q.from_user)
    st = access_state(uid)
    if st in ("admin", "approved"):
        await q.answer("✅ আপনার Access আগে থেকেই আছে।", show_alert=True)
        return
    if st == "blocked":
        await q.answer("🚫 আপনি Block করা আছেন।", show_alert=True)
        return
    if st == "pending":
        await q.answer("⏳ আপনার রিকোয়েস্ট ইতিমধ্যে পাঠানো হয়েছে।", show_alert=True)
        return
    if SETTINGS.get("key_required"):
        await q.answer("🔑 Access Key লাগবে — key পাঠান।", show_alert=True)
        return
    if SETTINGS.get("maintenance"):
        await q.answer("🛠️ সার্ভারে কাজ চলছে, পরে চেষ্টা করুন।", show_alert=True)
        return

    await q.answer("📨 Request পাঠানো হচ্ছে...")
    u = get_user(uid)
    u.pop("key", None)
    u["key_days"] = 0
    result = await submit_request(ctx.bot, uid)
    try:
        await q.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    if result == "approved":
        await safe_send(q.message.reply_text, approved_text(uid), reply_markup=user_kb())
    else:
        await q.message.reply_text(
            "⏳ আপনার রিকোয়েস্ট Admin-এর কাছে পাঠানো হয়েছে। Approve হলে জানানো হবে।"
        )


async def show_plan(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if access_state(uid) == "admin":
        await update.message.reply_text(
            "👑 <b>Owner / Admin</b>\n\nআপনার Access আনলিমিটেড।",
            parse_mode="HTML",
            reply_markup=main_kb(),
        )
        return MAIN_MENU
    u = get_user(uid) or {}
    code = u.get("key") or ""
    masked = (code[:6] + "••••" + code[-4:]) if len(code) >= 12 else (code or "—")
    await safe_send(
        update.message.reply_text,
        f"👤 <b>MY PLAN</b>\n\n{plan_text(uid)}\n"
        f"🔑 <b>Key</b> : <code>{html_escape(masked)}</code>",
        reply_markup=main_kb(),
    )
    return MAIN_MENU


async def show_support(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await safe_send(
        update.message.reply_text,
        f"💬 <b>SUPPORT</b>\n\nযেকোনো সমস্যা বা Key-র জন্য যোগাযোগ করুন : {support_contact()}",
        reply_markup=main_kb(),
    )
    return MAIN_MENU


async def menu_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not update.message:
        return ConversationHandler.END

    t = (update.message.text or "").strip()
    upper = _norm(t)
    state = access_state(user.id)

    # Access নেই → Key গেট
    if state not in ("admin", "approved"):
        return await gate_text(update, ctx, state, t)

    if state == "approved" and SETTINGS.get("maintenance"):
        await safe_send(update.message.reply_text, maintenance_msg(), reply_markup=user_kb())
        return MAIN_MENU

    is_adm = state == "admin"

    if "JOIN LIVE" in upper:
        return await live_start(update, ctx)
    elif "JOIN CH/GRP" in upper:
        return await ch_join_start(update, ctx)
    elif "MY PLAN" in upper:
        return await show_plan(update, ctx)
    elif "SUPPORT" in upper:
        return await show_support(update, ctx)

    admin_only = (
        "ADMIN PANEL", "ADD ACCOUNT", "ALL ACCOUNT", "ADD ADMIN", "ALL ADMIN", "IMPORT", "EXPORT",
    )
    if any(k in upper for k in admin_only):
        if not is_adm:
            await update.message.reply_text("⛔ এটি শুধু Owner/Admin-এর জন্য।", reply_markup=main_kb())
            return MAIN_MENU
        if "ADMIN PANEL" in upper:
            return await panel_open(update, ctx)
        elif "ADD ACCOUNT" in upper:
            return await add_start(update, ctx)
        elif "ALL ACCOUNT" in upper:
            return await show_list(update, ctx)
        elif "ADD ADMIN" in upper:
            return await add_admin_start(update, ctx)
        elif "ALL ADMIN" in upper:
            return await show_admins(update, ctx)
        elif "IMPORT" in upper:
            return await import_start(update, ctx)
        elif "EXPORT" in upper:
            return await export_accounts(update, ctx)

    await update.message.reply_text("Please use the buttons 👇", reply_markup=main_kb())
    return MAIN_MENU


async def stale_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Conversation state নেই (যেমন বট রিস্টার্টের পর) এমন টেক্সট মেসেজ।"""
    user = update.effective_user
    if not user or not update.message:
        return
    state = access_state(user.id)
    if state not in ("admin", "approved"):
        await gate_text(update, ctx, state, (update.message.text or "").strip())
        return
    await update.message.reply_text(
        "🔄 বট রিস্টার্ট হয়েছে — মেনু চালু করতে /start চাপুন।", reply_markup=main_kb()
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
        await c.connect()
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


# ─── ADD ACCOUNT ──────────────────────────────────────────────────────────────
async def add_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    n = len(load_accounts())
    await update.message.reply_text(
        f"➕ <b>ADD ACCOUNT</b>\n\n"
        f"Already saved : <b>{n}</b> accounts\n\n"
        f"Send your phone number 👇\n"
        f"<b><i>Format</i></b> : <code>+8801XXXXXXXXX</code>\n\n"
        f"<b><i>Cancel</i></b> : /cancel",
        parse_mode="HTML",
    )
    return WAIT_PHONE


async def _cleanup_pending_login(ctx: ContextTypes.DEFAULT_TYPE, target_phone: str = None):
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
                        await asyncio.wait_for(
                            old(CancelCodeRequest(ph, prev_hash)), timeout=5
                        )
                except Exception:
                    pass
            try:
                await old.disconnect()
            except Exception:
                pass


def _describe_sent_code(sent_code) -> tuple[str, str]:
    t = getattr(sent_code, "type", None)
    tname = type(t).__name__ if t is not None else "Unknown"
    if tname == "SentCodeTypeApp":
        where = "Telegram App (777000)"
    elif tname == "SentCodeTypeSms":
        where = "SMS"
    elif tname == "SentCodeTypeCall":
        where = "Phone Call"
    elif tname in ("SentCodeTypeFlashCall", "SentCodeTypeMissedCall"):
        where = "Missed / Flash Call"
    elif tname == "SentCodeTypeEmailCode":
        pattern = getattr(t, "email_pattern", "registered email")
        where = f"Email ({pattern})"
    elif tname == "SentCodeTypeFragmentSms":
        where = "Fragment (Anonymous Number)"
    elif tname in ("SentCodeTypeFirebaseAndroid", "SentCodeTypeFirebaseIos"):
        where = "App / Firebase (নিচে Resend চাপুন)"
    elif tname == "SentCodeTypeSetUpEmailRequired":
        where = "Email Setup Required"
    else:
        where = tname

    nt = getattr(sent_code, "next_type", None)
    nt_name = type(nt).__name__ if nt is not None else ""
    return where, nt_name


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
    return InlineKeyboardMarkup([row])


async def got_phone(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return ConversationHandler.END
    text = (update.message.text or "").strip()
    if is_menu_button(text):
        await _cleanup_pending_login(ctx)
        return await menu_handler(update, ctx)

    if not API_ID or not API_HASH:
        await update.message.reply_text(
            "❌ <b>API_ID / API_HASH missing!</b>\n"
            "Environment Variables-এ সঠিক <code>API_ID</code> এবং <code>API_HASH</code> সেট করুন।",
            parse_mode="HTML",
            reply_markup=main_kb(),
        )
        return MAIN_MENU

    digits_and_plus = re.sub(r"[^\d+]", "", text)
    if digits_and_plus.startswith("00"):
        phone = "+" + re.sub(r"\D", "", digits_and_plus[2:])
    else:
        phone = "+" + re.sub(r"\D", "", digits_and_plus)

    if len(re.sub(r"\D", "", phone)) < 7:
        await update.message.reply_text(
            "⚠️ সঠিক ফরম্যাটে নাম্বার দিন 👇\n"
            "<b><i>Format</i></b> : <code>+8801XXXXXXXXX</code>\n\n"
            "<b><i>Cancel</i></b> : /cancel",
            parse_mode="HTML",
        )
        return WAIT_PHONE

    if phone in load_accounts():
        await update.message.reply_text("⚠️ This number is already saved!", reply_markup=main_kb())
        return MAIN_MENU

    await _cleanup_pending_login(ctx, phone)
    ctx.user_data["phone"] = phone

    c = TelegramClient(
        StringSession(),
        API_ID,
        API_HASH,
        device_model="Desktop",
        system_version="Windows 10",
        app_version="5.6.3 x64",
        lang_code="en",
        system_lang_code="en-US",
        connection_retries=5,
        retry_delay=1,
        timeout=30,
    )
    try:
        await asyncio.wait_for(c.connect(), timeout=35)
        pending_clients[phone] = c
        r = await asyncio.wait_for(c.send_code_request(phone), timeout=60)
        ctx.user_data["code_hash"] = r.phone_code_hash
        timeout_sec = getattr(r, "timeout", 60) or 60
        ctx.user_data["code_timeout"] = timeout_sec
        ctx.user_data["code_sent_at"] = time.monotonic()

        where, next_t = _describe_sent_code(r)
        tname = type(getattr(r, "type", None)).__name__
        logging.info(f"[OTP] {phone} → type={tname}, next={next_t}, timeout={timeout_sec}")

        extra = ""
        if tname == "SentCodeTypeApp":
            if next_t:
                extra = (
                    f"\n💡 <i>কোডটি আপনার Telegram অ্যাপের <b>Telegram (777000)</b> চ্যাটে গেছে। "
                    f"সেখানে না পেলে {timeout_sec} সেকেন্ড পর নিচের <b>Resend</b> বাটনে চাপুন।</i>\n"
                )
            else:
                extra = (
                    "\n⚠️ <i>কোডটি শুধুমাত্র Telegram অ্যাপের <b>Telegram (777000)</b> চ্যাটে পাঠানো হয়েছে "
                    "(SMS fallback চালু নেই)। নাম্বারটি Telegram অ্যাপে লগইন থাকলে সেখান থেকে কোড নিন, "
                    "নতুবা <b>BOT IMPORT</b> ব্যবহার করুন।</i>\n"
                )
        elif tname == "SentCodeTypeSms":
            extra = (
                "\n💡 <i>Telegram থেকে SMS রিকোয়েস্ট পাঠানো হয়েছে। বিদেশি নাম্বারে সার্ভার IP / 3rd-party API-এর কারণে "
                "SMS না এলে নাম্বারটি আগে Telegram অ্যাপে লগইন করে সেখান থেকে কোড নিন।</i>\n"
            )
        elif tname in ("SentCodeTypeFlashCall", "SentCodeTypeMissedCall"):
            extra = (
                "\n📞 <i>Telegram আপনার নাম্বারে একটি <b>Missed Call</b> দিয়েছে। "
                "কল আসা নাম্বারটির শেষের ডিজিটগুলোই (সাধারণত শেষ ৫টি সংখ্যা) আপনার কোড।</i>\n"
            )
        elif tname == "SentCodeTypeCall":
            extra = (
                "\n📞 <i>Telegram থেকে আপনার নাম্বারে <b>Phone Call</b> যাবে — কল রিসিভ করে কোডটি শুনুন।</i>\n"
            )
        elif tname in ("SentCodeTypeFirebaseAndroid", "SentCodeTypeFirebaseIos"):
            extra = (
                "\n⚠️ <i>Telegram মোবাইল অ্যাপ ভেরিফিকেশন (Firebase) চেয়েছে। "
                "নিচের <b>Resend</b> বাটন কাজ না করলে নাম্বারটি আগে অফিশিয়াল অ্যাপে লগইন করুন।</i>\n"
            )
        elif tname == "SentCodeTypeSetUpEmailRequired":
            extra = (
                "\n⚠️ <i>Telegram এই নাম্বারের জন্য প্রথমে অফিশিয়াল অ্যাপে Email সেটআপ চায়।</i>\n"
            )

        await update.message.reply_text(
            f"📨 <b>OTP SENT!</b>\n\n"
            f"📍 <b>Delivery</b> : <code>{html_escape(where)}</code>\n"
            f"{extra}\n"
            f"Enter the code below 👇\n"
            f"<i>(টিপস: টেলিগ্রামে কোড লিখলে যেন এক্সপায়ার না হয়, চাইলে স্পেস দিয়ে লিখুন যেমন <code>1 2 3 4 5</code>)</i>\n\n"
            f"<b><i>Cancel</i></b> : /cancel",
            parse_mode="HTML",
            reply_markup=_otp_inline_kb(can_resend=bool(next_t), next_t=next_t),
        )
        return WAIT_CODE
    except PhoneNumberInvalidError:
        await update.message.reply_text(
            "❌ নাম্বারটি সঠিক নয় (<code>PHONE_NUMBER_INVALID</code>)। কান্ট্রি কোডসহ সঠিক নাম্বার দিন।",
            parse_mode="HTML",
            reply_markup=main_kb(),
        )
        await _cleanup_pending_login(ctx, phone)
        return MAIN_MENU
    except PhoneNumberBannedError:
        await update.message.reply_text(
            "🚫 এই নাম্বারটি Telegram থেকে Ban করা হয়েছে (<code>PHONE_NUMBER_BANNED</code>)।",
            parse_mode="HTML",
            reply_markup=main_kb(),
        )
        await _cleanup_pending_login(ctx, phone)
        return MAIN_MENU
    except SendCodeUnavailableError:
        await update.message.reply_text(
            "⚠️ Telegram এই নাম্বারের জন্য এই সার্ভার/API থেকে কোড পাঠানো বন্ধ রেখেছে (<code>SEND_CODE_UNAVAILABLE</code>)।\n\n"
            "💡 আগে অফিশিয়াল Telegram অ্যাপে লগইন করে আবার চেষ্টা করুন অথবা <b>BOT IMPORT</b> ব্যবহার করুন।",
            parse_mode="HTML",
            reply_markup=main_kb(),
        )
        await _cleanup_pending_login(ctx, phone)
        return MAIN_MENU
    except FloodWaitError as e:
        await update.message.reply_text(
            f"⏳ Please wait {e.seconds} seconds and try again.",
            reply_markup=main_kb(),
        )
        await _cleanup_pending_login(ctx, phone)
        return MAIN_MENU
    except asyncio.TimeoutError:
        logging.warning(f"[OTP] send_code_request timed out for {phone}")
        await update.message.reply_text(
            "⏳ Telegram সার্ভারের সাথে কানেক্ট হতে সময় বেশি লাগছে (Timeout)। কিছুক্ষণ পর আবার চেষ্টা করুন।",
            reply_markup=main_kb(),
        )
        await _cleanup_pending_login(ctx, phone)
        return MAIN_MENU
    except Exception as e:
        logging.exception(f"[OTP] send_code_request failed for {phone}")
        err_msg = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
        await update.message.reply_text(
            f"❌ Error: <code>{html_escape(err_msg)}</code>",
            parse_mode="HTML",
            reply_markup=main_kb(),
        )
        await _cleanup_pending_login(ctx, phone)
        return MAIN_MENU


async def resend_otp_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin_user(q.from_user.id):
        await q.answer("⛔ Only owner/admin!", show_alert=True)
        return WAIT_CODE

    phone = ctx.user_data.get("phone")
    code_hash = ctx.user_data.get("code_hash")
    client = pending_clients.get(phone)
    if not phone or not code_hash or not client:
        await q.answer("❌ Session expired. Please try Add Account again.", show_alert=True)
        await _cleanup_pending_login(ctx, phone)
        return MAIN_MENU

    timeout = ctx.user_data.get("code_timeout", 60)
    elapsed = time.monotonic() - ctx.user_data.get("code_sent_at", 0)
    if elapsed < timeout:
        wait_left = int(timeout - elapsed) + 1
        await q.answer(f"⏳ অনুগ্রহ করে আর {wait_left} সেকেন্ড অপেক্ষা করে আবার চাপুন।", show_alert=True)
        return WAIT_CODE

    await q.answer("🔄 Resending OTP...")
    try:
        if not client.is_connected():
            await asyncio.wait_for(client.connect(), timeout=30)
        r = await asyncio.wait_for(client(ResendCodeRequest(phone, code_hash)), timeout=45)
        ctx.user_data["code_hash"] = r.phone_code_hash
        ctx.user_data["code_timeout"] = getattr(r, "timeout", 60) or 60
        ctx.user_data["code_sent_at"] = time.monotonic()

        where, next_t = _describe_sent_code(r)
        tname = type(getattr(r, "type", None)).__name__
        logging.info(f"[OTP-RESEND] {phone} → type={tname}, next={next_t}")

        extra = ""
        if tname in ("SentCodeTypeFlashCall", "SentCodeTypeMissedCall"):
            extra = (
                "\n📞 <i>Missed Call আসা নাম্বারের শেষের ডিজিটগুলো (সাধারণত শেষ ৫টি সংখ্যা) কোড হিসেবে দিন।</i>\n"
            )
        elif tname == "SentCodeTypeCall":
            extra = "\n📞 <i>কল রিসিভ করে ভয়েস কোডটি শুনুন।</i>\n"

        await q.message.reply_text(
            f"🔄 <b>OTP RESENT!</b>\n\n"
            f"📍 <b>Delivery</b> : <code>{html_escape(where)}</code>\n"
            f"{extra}\n"
            f"Enter the code below 👇\n"
            f"<i>(স্পেস দিয়ে লিখতে পারেন, যেমন <code>1 2 3 4 5</code>)</i>",
            parse_mode="HTML",
            reply_markup=_otp_inline_kb(can_resend=bool(next_t), next_t=next_t),
        )
        return WAIT_CODE
    except SendCodeUnavailableError:
        await q.message.reply_text(
            "⚠️ Telegram এই নাম্বারের জন্য SMS/Call রিসেন্ড অপশন দেয়নি (<code>SEND_CODE_UNAVAILABLE</code>)।\n"
            "যদি Telegram অ্যাপে (777000) কোড এসে থাকে, তবে এখনও কোডটি এখানে দিতে পারবেন।",
            parse_mode="HTML",
            reply_markup=_otp_inline_kb(can_resend=False),
        )
        return WAIT_CODE
    except PhoneCodeExpiredError:
        await q.message.reply_text(
            "❌ কোডটির মেয়াদ শেষ হয়ে গেছে। আবার <b>➕ ADD ACCOUNT</b> থেকে চেষ্টা করুন।",
            parse_mode="HTML",
            reply_markup=main_kb(),
        )
        await _cleanup_pending_login(ctx, phone)
        return MAIN_MENU
    except FloodWaitError as e:
        await q.message.reply_text(
            f"⏳ Telegram FloodWait: {e.seconds} সেকেন্ড পর আবার চেষ্টা করুন।",
            reply_markup=_otp_inline_kb(can_resend=True),
        )
        return WAIT_CODE
    except Exception as e:
        logging.exception(f"[OTP-RESEND] failed for {phone}")
        err_msg = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
        await q.message.reply_text(
            f"❌ Resend failed: <code>{html_escape(err_msg)}</code>",
            parse_mode="HTML",
            reply_markup=main_kb(),
        )
        await _cleanup_pending_login(ctx, phone)
        return MAIN_MENU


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
    if not is_admin(update):
        return ConversationHandler.END
    text = (update.message.text or "").strip()
    if is_menu_button(text):
        await _cleanup_pending_login(ctx)
        return await menu_handler(update, ctx)

    phone = ctx.user_data.get("phone")
    client = pending_clients.get(phone)
    if not client:
        await update.message.reply_text("❌ Session expired. Please /start again.", reply_markup=main_kb())
        return MAIN_MENU

    code = re.sub(r"\D", "", text)
    if not code:
        await update.message.reply_text(
            "⚠️ শুধুমাত্র সংখ্যার কোড দিন (যেমন <code>1 2 3 4 5</code>)।",
            parse_mode="HTML",
        )
        return WAIT_CODE

    try:
        if not client.is_connected():
            await client.connect()
        await client.sign_in(
            phone,
            code,
            phone_code_hash=ctx.user_data["code_hash"],
        )
        return await _save_account(update, ctx, client, phone)
    except SessionPasswordNeededError:
        await update.message.reply_text(
            "🔐 <b>TWO-FACTOR AUTH</b>\n\n"
            "Your account has 2FA enabled.\n\n"
            "Enter your password below 👇\n\n"
            "<b><i>Cancel</i></b> : /cancel",
            parse_mode="HTML",
        )
        return WAIT_2FA
    except PhoneCodeInvalidError:
        await update.message.reply_text(
            "❌ কোডটি ভুল হয়েছে। সঠিক কোডটি আবার লিখুন 👇",
            reply_markup=_otp_inline_kb(can_resend=True),
        )
        return WAIT_CODE
    except PhoneCodeExpiredError:
        await update.message.reply_text("❌ Code is expired. Please try again.", reply_markup=main_kb())
        await _cleanup_pending_login(ctx, phone)
        return MAIN_MENU
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {e}", reply_markup=main_kb())
        await _cleanup_pending_login(ctx, phone)
        return MAIN_MENU


async def got_2fa(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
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
        await client.sign_in(password=text)
        return await _save_account(update, ctx, client, phone)
    except Exception as e:
        await update.message.reply_text(f"❌ Wrong password: {e}", reply_markup=main_kb())
        await _cleanup_pending_login(ctx, phone)
        return MAIN_MENU


async def _save_account(update, ctx, client, phone):
    me = await client.get_me()
    name = f"{me.first_name or ''} {me.last_name or ''}".strip() or phone
    accs = load_accounts()
    accs[phone] = {"name": name, "session": client.session.save()}
    save_accounts(accs)
    active_clients[phone] = client
    pending_clients.pop(phone, None)
    ctx.user_data.pop("phone", None)
    ctx.user_data.pop("code_hash", None)
    ctx.user_data.pop("code_timeout", None)
    ctx.user_data.pop("code_sent_at", None)
    await update.message.reply_text(
        f"✅ <b>ACCOUNT SAVED!</b>\n\n"
        f"👤 <b>Name</b> : {html_escape(name)}\n"
        f"📱 <b>Phone</b> : <code>{html_escape(phone)}</code>\n"
        f"📊 <b>Total Accounts</b> : {len(accs)}",
        parse_mode="HTML",
        reply_markup=main_kb(),
    )
    return MAIN_MENU


# ─── ALL ACCOUNT ──────────────────────────────────────────────────────────────
async def show_list(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    accs = load_accounts()
    if not accs:
        await update.message.reply_text("🗄️ No accounts saved yet.", reply_markup=main_kb())
        return MAIN_MENU

    lines = ["🗄️ <b>ALL ACCOUNTS</b>\n"]
    for i, (ph, info) in enumerate(accs.items(), 1):
        status = " 🟢 <i>(Live)</i>" if ph in live_state else ""
        lines.append(
            f"<b>#{i}</b> 👤 {html_escape(info['name'])}{status}\n"
            f"     📱 <code>{html_escape(ph)}</code>\n"
        )
    lines.append(f"📊 <b>Total</b> : {len(accs)} Accounts")

    buttons = [
        [ib("remove", f"Remove {ph}", f"remove:{ph}", style="danger")]
        for ph in accs
    ]
    buttons.append([ib("remove", "Remove All Accounts", "remove_all", style="danger")])

    await update.message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(buttons),
    )
    return MAIN_MENU


# ─── BOT EXPORT / BOT IMPORT ──────────────────────────────────────────────────
async def export_accounts(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return ConversationHandler.END
    accs = load_accounts()
    if not accs:
        await update.message.reply_text(
            "📤 No accounts saved yet to export.",
            reply_markup=main_kb(),
        )
        return MAIN_MENU

    data = json.dumps(accs, indent=2, ensure_ascii=False).encode("utf-8")
    filename = (
        f"ba-vc-joiner-accounts-{len(accs)}-"
        f"{datetime.now().strftime('%Y%m%d-%H%M')}.json"
    )
    await update.message.reply_document(
        document=io.BytesIO(data),
        filename=filename,
        caption=(
            f"📤 Exported <b>{len(accs)}</b> accounts.\n"
            "⚠️ This file contains session strings — keep it private."
        ),
        parse_mode="HTML",
        reply_markup=main_kb(),
    )
    return MAIN_MENU


async def import_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return ConversationHandler.END
    n = len(load_accounts())
    await update.message.reply_text(
        "📥 <b>BOT IMPORT</b>\n\n"
        f"Already saved : <b>{n}</b> accounts\n\n"
        "Send the exported <code>.json</code> file here 👇\n"
        "(Export button থেকে পাওয়া ফাইল)\n\n"
        "<b><i>Cancel</i></b> : /cancel",
        parse_mode="HTML",
    )
    return WAIT_IMPORT


async def got_import_file(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return ConversationHandler.END
    if update.message and update.message.text and is_menu_button(update.message.text):
        return await menu_handler(update, ctx)

    doc = update.message.document if update.message else None
    if not doc:
        await update.message.reply_text(
            "⚠️ Please upload the exported .json file, or /cancel to go back."
        )
        return WAIT_IMPORT

    try:
        tg_file = await doc.get_file()
        buf = io.BytesIO()
        await tg_file.download_to_memory(buf)
        data = json.loads(buf.getvalue().decode("utf-8"))
        entries, invalid = parse_import_data(data)
    except Exception as e:
        await update.message.reply_text(
            f"❌ Could not read that file: {e}\n"
            "Please upload the file exported from BOT EXPORT.",
            reply_markup=main_kb(),
        )
        return MAIN_MENU

    if not entries:
        await update.message.reply_text(
            "⚠️ No valid accounts found in this file.",
            reply_markup=main_kb(),
        )
        return MAIN_MENU

    accs = load_accounts()
    added = 0
    skipped = 0
    for phone, info in entries.items():
        if phone in accs:
            skipped += 1
            continue
        accs[phone] = info
        added += 1

    if added:
        save_accounts(accs)

    await update.message.reply_text(
        "✅ <b>BOT IMPORT DONE</b>\n\n"
        f"✅ <b>Added</b> : {added} accounts\n"
        f"⏭️ <b>Already saved</b> : {skipped} accounts\n"
        f"❌ <b>Invalid</b> : {invalid} accounts\n"
        f"📊 <b>Total now</b> : {len(accs)} accounts",
        parse_mode="HTML",
        reply_markup=main_kb(),
    )
    return MAIN_MENU


# ─── JOIN LIVE FLOW (100% matching screenshot) ────────────────────────────────
async def live_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not load_accounts():
        await update.message.reply_text(_no_accounts_msg(), reply_markup=main_kb())
        return MAIN_MENU

    await update.message.reply_text(
        f"{ce('cam', '🎥')} <b>Send Live Link</b>\n\n"
        "Live link বা @username দিন\n\n"
        "<b><i>Public</i></b> : @channelname or\n"
        "<u>channelname</u>\n"
        "<b><i>Private</i></b> : t.me/+xxxxxxxx\n\n"
        "<b><i>Cancel</i></b> : /cancel",
        parse_mode="HTML",
    )
    return WAIT_LINK


async def got_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not has_access(update):
        return ConversationHandler.END
    link = (update.message.text or "").strip()
    if is_menu_button(link):
        return await menu_handler(update, ctx)

    ctx.user_data["live_link"] = link
    accs = load_accounts()
    if not accs:
        await update.message.reply_text("❌ No accounts saved.", reply_markup=main_kb())
        return MAIN_MENU

    status_msg = await update.message.reply_text("⏳ Checking & joining group...")
    joined_phones = []
    resolved_entities = {}
    errors = []

    for phone, info in accs.items():
        try:
            client = await get_client(phone, info["session"])
            entity = await _resolve_and_join(client, link)
            if entity is None:
                errors.append(f"{phone}: Invalid link or no access")
                continue
            joined_phones.append(phone)
            resolved_entities[phone] = entity
        except FloodWaitError as e:
            errors.append(f"{phone}: FloodWait {e.seconds}s")
        except Exception as e:
            errors.append(f"{phone}: {type(e).__name__}: {e}")

    if not joined_phones:
        detail = "\n".join(f"• {html_escape(x)}" for x in _fmt_errors(errors, 5)) or "• Unknown error"
        await status_msg.edit_text(
            f"❌ কোনো account group এ join করতে পারেনি।\n\n🔎 <b>Reason:</b>\n{detail}",
            parse_mode="HTML",
        )
        return MAIN_MENU

    chat_now = update.effective_chat.id
    eligible = [p for p in joined_phones if _phone_free(p, chat_now)]
    lim = user_limit(update.effective_user.id)
    if lim:
        eligible = eligible[:lim]
    if not eligible:
        await status_msg.edit_text(
            "⚠️ সব account এখন অন্য Live-এ ব্যস্ত আছে। কিছুক্ষণ পরে আবার চেষ্টা করুন।"
        )
        return MAIN_MENU

    ctx.user_data["live_group_phones"] = eligible
    ctx.user_data["live_entities"] = resolved_entities

    await status_msg.edit_text(
        f"{ce('ok', '✅')} {len(joined_phones)} account group এ join হয়েছে।\n\n"
        f"কতটি দিয়ে VC-তে Join করাবেন? (1-{len(eligible)})\n\n"
        f"<b><i>Cancel</i></b> : /cancel",
        parse_mode="HTML",
    )
    return WAIT_COUNT


async def got_count(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not has_access(update):
        return ConversationHandler.END
    text = (update.message.text or "").strip()
    if is_menu_button(text):
        return await menu_handler(update, ctx)

    group_phones = ctx.user_data.get("live_group_phones") or list(load_accounts().keys())
    max_n = len(group_phones)
    try:
        n = int(text)
        if not 1 <= n <= max_n:
            raise ValueError
    except ValueError:
        await update.message.reply_text(
            f"⚠️ সঠিক সংখ্যা লিখুন (1-{max_n})\n\n<b><i>Cancel</i></b> : /cancel",
            parse_mode="HTML",
        )
        return WAIT_COUNT

    ctx.user_data["join_count"] = n
    return await _do_join(update, ctx)


async def _do_join(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    link = ctx.user_data["live_link"]
    count = ctx.user_data["join_count"]
    accs = load_accounts()
    group_phones = ctx.user_data.get("live_group_phones") or list(accs.keys())
    entities_map = ctx.user_data.get("live_entities") or {}
    phones = group_phones[:count]
    chat_id = update.effective_chat.id

    bar0, pct0 = _progress_bar(0, count)
    msg = await update.message.reply_text(
        f"⏳ <b>Joining Live VC...</b>\n\n"
        f"<b>Joined</b> : 0 / {count}\n\n"
        f"{bar0} {pct0}%",
        parse_mode="HTML",
    )

    joined = []
    calls_map = {}
    errors = []

    for phone in phones:
        info = accs.get(phone)
        if not info:
            continue
        try:
            client = await get_client(phone, info["session"])
            entity = entities_map.get(phone) or await _resolve_and_join(client, link)
            if entity is None:
                errors.append(f"{phone}: Could not resolve link/invite")
                continue

            call = None
            try:
                if isinstance(entity, Channel):
                    full = await client(GetFullChannelRequest(entity))
                else:
                    full = await client(GetFullChatRequest(entity.id))
                call = getattr(full.full_chat, "call", None)
            except Exception:
                try:
                    full = await client(GetFullChatRequest(entity.id))
                    call = getattr(full.full_chat, "call", None)
                except Exception:
                    call = None

            if call is None:
                errors.append("No active live/voice chat found — please start the live first")
                continue

            me = await client.get_me()
            engine = await _get_engine(phone, client)
            vchat = get_peer_id(entity)
            await _engine_join(phone, engine, vchat, call, me, client)

            handler = _make_remute_handler(client, call, me.id, phone)
            client.add_event_handler(handler, events.Raw(UpdateGroupCallParticipants))
            live_handlers.setdefault(phone, []).append(handler)

            state = {
                "engine": engine,
                "chat_id": vchat,
                "call": call,
                "client": client,
                "me": me,
                "owner_chat": chat_id,
            }
            live_state[phone] = state
            _start_watchdog(phone, state)
            calls_map[phone] = call
            joined.append(phone)
            logging.info(f"[{phone}] ✅ Joined live via REAL UDP engine")

            # Live progress update
            if len(joined) < count:
                bar_i, pct_i = _progress_bar(len(joined), count)
                try:
                    await msg.edit_text(
                        f"⏳ <b>Joining Live VC...</b>\n\n"
                        f"<b>Joined</b> : {len(joined)} / {count}\n\n"
                        f"{bar_i} {pct_i}%",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass

        except NoActiveGroupCall:
            errors.append(f"{phone}: No active live call found")
        except MTProtoClientNotConnected:
            _drop_engine(phone)
            await _drop_client(phone)
            errors.append(f"{phone}: MTProto disconnected — try Join Live again")
        except Exception as e:
            logging.exception(f"[{phone}] Live join failed")
            errors.append(f"{phone}: {type(e).__name__}: {e}")

    if not joined:
        detail = "\n".join(f"• {html_escape(x)}" for x in _fmt_errors(errors, 10)) or "• Unknown reason"
        await msg.edit_text(
            f"❌ Failed to join live.\n\n🔎 <b>Reason:</b>\n{detail}",
            parse_mode="HTML",
        )
        return MAIN_MENU

    live_sessions[chat_id] = {"phones": joined, "calls": calls_map, "link": link}
    bump_stat(update.effective_user.id, "live_joins", len(joined))
    log_event(f"🔴 {update.effective_user.full_name} ({update.effective_user.id}) joined live x{len(joined)}")
    bar, pct = _progress_bar(len(joined), count)
    party = f" {ce('party', '🎉')}" if pct == 100 else ""

    await msg.edit_text(
        f"{ce('ok', '✅')} <b>You Live Join Req Success</b>\n\n"
        f"<b>Your Target Members Live Jooin....</b>\n\n"
        f"<b>Joined</b> : {len(joined)} / {count}\n\n"
        f"{bar} {pct}%{party}",
        parse_mode="HTML",
        reply_markup=live_inline_kb(),
    )

    if count > len(joined) and errors:
        uniq = _fmt_errors(errors, 4)
        await update.message.reply_text(
            "⚠️ কিছু account join হতে পারেনি:\n" + "\n".join(f"• {x}" for x in uniq),
            reply_markup=main_kb(),
        )
    return MAIN_MENU


# ─── JOIN CH/GRP FLOW (New button from screenshot) ────────────────────────────
async def ch_join_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not load_accounts():
        await update.message.reply_text(_no_accounts_msg(), reply_markup=main_kb())
        return MAIN_MENU

    await update.message.reply_text(
        "🟢 <b>Send Channel / Group Link</b>\n\n"
        "Channel বা Group এর link বা @username দিন\n\n"
        "<b><i>Public</i></b> : @channelname or\n"
        "<u>channelname</u>\n"
        "<b><i>Private</i></b> : t.me/+xxxxxxxx\n\n"
        "<b><i>Cancel</i></b> : /cancel",
        parse_mode="HTML",
    )
    return WAIT_CH_LINK


async def got_ch_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not has_access(update):
        return ConversationHandler.END
    link = (update.message.text or "").strip()
    if is_menu_button(link):
        return await menu_handler(update, ctx)

    ctx.user_data["ch_link"] = link
    total = _limited(len(load_accounts()))
    if total == 0:
        await update.message.reply_text("❌ No accounts saved.", reply_markup=main_kb())
        return MAIN_MENU

    await update.message.reply_text(
        f"👥 <b>SELECT ACCOUNT COUNT</b>\n\n"
        f"Total accounts : <b>{total}</b>\n\n"
        f"কতটি account দিয়ে Channel/Group এ Join করাবেন? (1-{total})\n\n"
        f"<b><i>Cancel</i></b> : /cancel",
        parse_mode="HTML",
    )
    return WAIT_CH_COUNT


async def got_ch_count(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not has_access(update):
        return ConversationHandler.END
    text = (update.message.text or "").strip()
    if is_menu_button(text):
        return await menu_handler(update, ctx)

    accs = load_accounts()
    total = _limited(len(accs))
    try:
        n = int(text)
        if not 1 <= n <= total:
            raise ValueError
    except ValueError:
        await update.message.reply_text(
            f"⚠️ সঠিক সংখ্যা লিখুন (1-{total})\n\n<b><i>Cancel</i></b> : /cancel",
            parse_mode="HTML",
        )
        return WAIT_CH_COUNT

    link = ctx.user_data["ch_link"]
    phones = list(accs.keys())[:n]
    bar0, pct0 = _progress_bar(0, n)
    msg = await update.message.reply_text(
        f"⏳ <b>Joining Channel / Group...</b>\n\n"
        f"<b>Joined</b> : 0 / {n}\n\n"
        f"{bar0} {pct0}%",
        parse_mode="HTML",
    )

    joined = 0
    errors = []
    for phone in phones:
        info = accs.get(phone)
        if not info:
            continue
        try:
            client = await get_client(phone, info["session"])
            entity = await _resolve_and_join(client, link)
            if entity is None:
                errors.append(f"{phone}: Invalid link or no access")
                continue
            joined += 1
            if joined < n:
                bar_i, pct_i = _progress_bar(joined, n)
                try:
                    await msg.edit_text(
                        f"⏳ <b>Joining Channel / Group...</b>\n\n"
                        f"<b>Joined</b> : {joined} / {n}\n\n"
                        f"{bar_i} {pct_i}%",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
        except FloodWaitError as e:
            errors.append(f"{phone}: FloodWait {e.seconds}s")
        except Exception as e:
            errors.append(f"{phone}: {type(e).__name__}: {e}")

    bar, pct = _progress_bar(joined, n)
    party = " 🎉" if pct == 100 else ""
    if joined == 0:
        detail = "\n".join(f"• {html_escape(x)}" for x in _fmt_errors(errors, 5)) or "• Unknown error"
        await msg.edit_text(
            f"❌ Failed to join channel/group.\n\n🔎 <b>Reason:</b>\n{detail}",
            parse_mode="HTML",
        )
        return MAIN_MENU

    bump_stat(update.effective_user.id, "ch_joins", joined)
    await msg.edit_text(
        f"✅ <b>Channel / Group Join Success</b>\n\n"
        f"<b>Joined</b> : {joined} / {n}\n\n"
        f"{bar} {pct}%{party}",
        parse_mode="HTML",
    )
    if errors:
        uniq = _fmt_errors(errors, 4)
        await update.message.reply_text(
            "⚠️ কিছু account join হতে পারেনি:\n" + "\n".join(f"• {x}" for x in uniq),
            reply_markup=main_kb(),
        )
    return MAIN_MENU


# ─── ADD ADMIN & ALL ADMIN (New buttons from screenshot) ──────────────────────
async def add_admin_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        await update.message.reply_text("⛔ This feature is for the Owner only.", reply_markup=main_kb())
        return MAIN_MENU

    await update.message.reply_text(
        "➕ <b>ADD NEW ADMIN</b>\n\n"
        "যাকে Admin করতে চান তার Telegram User ID দিন 👇\n\n"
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
            [ib("remove", f"Remove {a}", f"rm_admin:{a}", style="danger")]
            for a in sorted(admins)
        ]
        buttons.append([ib("remove", "Remove All Admins", "rm_all_admins", style="danger")])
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
                logging.warning(f"[KICKED] {phone} live থেকে বের হয়েছে → watchdog ফিরে ঢুকাবে")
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
            logging.info(f"[{phone}] 🔄 silent stream আবার চালু")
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
        logging.warning(f"[{phone}] silent stream failed ({e}) → media ছাড়া join")
        await engine.play(
            chat_id,
            None,
            config=GroupCallConfig(join_as=join_as, auto_start=False),
        )
    try:
        await engine.mute(chat_id)
    except Exception as e:
        logging.warning(f"[{phone}] engine mute: {e}")
    try:
        await client(EditGroupCallParticipantRequest(
            call=call, participant=InputPeerSelf(), muted=True
        ))
    except Exception as e:
        logging.warning(f"[{phone}] mtproto mute: {e}")
    logging.info(f"[{phone}] ✅ ঢুকেছে REAL UDP call-এ (muted)")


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
                    logging.info(f"[WATCHDOG] {phone} ✅ live-এ আছে ({checks} checks)")
                continue
            logging.warning(f"[WATCHDOG] {phone} 🔄 connection গেছে → আবার join হচ্ছে")
            await _engine_join(
                phone,
                state["engine"],
                state["chat_id"],
                state["call"],
                state["me"],
                state["client"],
            )
            fails = 0
        except asyncio.CancelledError:
            logging.info(f"[WATCHDOG] {phone} ⛔ stopped")
            raise
        except NoActiveGroupCall:
            logging.warning(f"[WATCHDOG] {phone} ⛔ live শেষ → watchdog বন্ধ")
            break
        except Exception:
            fails += 1
            logging.exception(f"[WATCHDOG] {phone} ⚠️ rejoin failed ({fails}x)")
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


async def _do_hand_raise(chat_id: int, accs: dict) -> tuple:
    session = live_sessions.get(chat_id)
    if not session:
        return None, 0, 0
    phones = session["phones"]
    calls_map = session["calls"]
    success = 0
    fail = 0
    for phone in phones:
        info = accs.get(phone)
        if not info:
            continue
        call = calls_map.get(phone)
        if not call:
            fail += 1
            continue
        try:
            client = await get_client(phone, info["session"])
            await client(EditGroupCallParticipantRequest(
                call=call,
                participant=InputPeerSelf(),
                muted=True,
                raise_hand=True,
            ))
            logging.info(f"[HAND_RAISE] {phone} ✅ hand raised")
            success += 1
        except Exception as e:
            logging.warning(f"[HAND_RAISE] {phone} ❌ {e}")
            fail += 1
    return session, success, fail


async def _do_leave(chat_id: int, accs: dict) -> int:
    session = live_sessions.get(chat_id)
    if not session:
        return -1
    left = 0
    for phone in session["phones"]:
        _stop_watchdog(phone)
        st = live_state.pop(phone, {})
        engine = st.get("engine")
        vchat = st.get("chat_id")
        call = session["calls"].get(phone)
        info = accs.get(phone)
        if not info:
            continue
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
            left += 1
        except Exception as e:
            logging.error(f"[LEAVE] {phone}: {e}")
    del live_sessions[chat_id]
    return left


# ─── INLINE LIVE CONTROLS & COMMANDS ──────────────────────────────────────────
async def live_hand_raise_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not has_access_uid(q.from_user.id):
        await q.answer("⛔ Access required!", show_alert=True)
        return
    await q.answer("✋ Raising hands...")
    chat_id = q.message.chat_id
    accs = load_accounts()
    session, success, fail = await _do_hand_raise(chat_id, accs)
    if session is None:
        await q.message.reply_text("⚠️ No active live session found.", reply_markup=main_kb())
        return
    await q.message.reply_text(
        f"✋ <b>HAND RAISE DONE</b>\n\n"
        f"✅ <b>Raised</b> : {success} accounts\n"
        f"❌ <b>Failed</b> : {fail} accounts",
        parse_mode="HTML",
        reply_markup=main_kb(),
    )


async def live_leave_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not has_access_uid(q.from_user.id):
        await q.answer("⛔ Access required!", show_alert=True)
        return
    await q.answer("🔴 Leaving live...")
    chat_id = q.message.chat_id
    accs = load_accounts()
    left = await _do_leave(chat_id, accs)
    if left == -1:
        await q.edit_message_reply_markup(reply_markup=None)
        await q.message.reply_text("⚠️ No active live session found.", reply_markup=main_kb())
        return
    await q.edit_message_reply_markup(reply_markup=None)
    await q.message.reply_text(
        f"👋 <b>SESSION ENDED</b>\n\n"
        f"✅ Left Successfully\n"
        f"📊 <b>Accounts Left</b> : {left}",
        parse_mode="HTML",
        reply_markup=main_kb(),
    )


async def cmd_raise(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not has_access(update):
        return
    chat_id = update.effective_chat.id
    session, success, fail = await _do_hand_raise(chat_id, load_accounts())
    if session is None:
        await update.message.reply_text("⚠️ No active live session found.", reply_markup=main_kb())
        return
    await update.message.reply_text(
        f"✋ <b>HAND RAISE DONE</b>\n\n"
        f"✅ <b>Raised</b> : {success}\n"
        f"❌ <b>Failed</b> : {fail}",
        parse_mode="HTML",
        reply_markup=main_kb(),
    )


async def cmd_leave(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not has_access(update):
        return
    chat_id = update.effective_chat.id
    left = await _do_leave(chat_id, load_accounts())
    if left == -1:
        await update.message.reply_text("⚠️ No active live session found.", reply_markup=main_kb())
        return
    await update.message.reply_text(
        f"👋 <b>SESSION ENDED</b>\n\n"
        f"✅ Left Successfully\n"
        f"📊 <b>Accounts Left</b> : {left}",
        parse_mode="HTML",
        reply_markup=main_kb(),
    )


# ─── REMOVE ACCOUNT / ADMIN CALLBACKS ─────────────────────────────────────────
async def remove_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin_user(q.from_user.id):
        await q.answer("⛔ Only owner/admin!", show_alert=True)
        return
    await q.answer()
    phone = q.data.split(":", 1)[1]
    accs = load_accounts()
    info = accs.get(phone)
    if not info:
        await q.edit_message_text("⚠️ Account not found.")
        return
    name = info.get("name", phone)
    await q.edit_message_text(
        f"⚠️ <b>CONFIRM REMOVE</b>\n\n"
        f"👤 {html_escape(name)}\n"
        f"📱 <code>{html_escape(phone)}</code>\n\n"
        f"Remove this account?",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [
                ib("confirm", "Yes, Remove", f"confirm_remove:{phone}", style="success"),
                ib("cancel", "Cancel", "cancel_remove", style="danger"),
            ]
        ]),
    )


async def remove_all_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin_user(q.from_user.id):
        await q.answer("⛔ Only owner/admin!", show_alert=True)
        return
    await q.answer()
    n = len(load_accounts())
    await q.edit_message_text(
        f"⚠️ <b>CONFIRM REMOVE ALL</b>\n\n"
        f"This will remove all <b>{n}</b> accounts permanently.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [
                ib("confirm", "Yes, Remove All", "confirm_remove_all", style="success"),
                ib("cancel", "Cancel", "cancel_remove", style="danger"),
            ]
        ]),
    )


async def confirm_remove_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin_user(q.from_user.id):
        await q.answer("⛔ Only owner/admin!", show_alert=True)
        return
    await q.answer()
    phone = q.data.split(":", 1)[1]
    accs = load_accounts()
    info = accs.pop(phone, None)
    if info is None:
        await q.edit_message_text("⚠️ Account not found.")
        return
    name = info.get("name", phone)
    client = active_clients.pop(phone, None)
    if client:
        try:
            await client.disconnect()
        except Exception:
            pass
    _stop_watchdog(phone)
    _drop_engine(phone)
    live_state.pop(phone, None)
    live_handlers.pop(phone, None)
    save_accounts(accs)
    await q.edit_message_text(
        f"✅ <b>ACCOUNT REMOVED</b>\n\n"
        f"👤 {html_escape(name)} has been removed.\n"
        f"📊 <b>Remaining</b> : {len(accs)} accounts",
        parse_mode="HTML",
    )


async def confirm_remove_all_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin_user(q.from_user.id):
        await q.answer("⛔ Only owner/admin!", show_alert=True)
        return
    await q.answer()
    accs = load_accounts()
    for phone in list(accs.keys()):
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
    save_accounts({})
    await q.edit_message_text(
        "✅ <b>ALL ACCOUNTS REMOVED</b>\n\n"
        "All accounts have been removed successfully.",
        parse_mode="HTML",
    )


async def cancel_remove_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await q.edit_message_text("❌ Cancelled.")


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
            "ℹ️ <b>Custom Emoji ID বের করার নিয়ম:</b>\n\n"
            "<code>/emojiid</code> লিখে স্পেস দিয়ে যেকোনো Premium/Custom Emoji পাঠান,\n"
            "অথবা কোনো Custom Emoji মেসেজে রিপ্লাই করে <code>/emojiid</code> লিখুন।",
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
        f"🔑 Key <b>{_on(s['key_required'])}</b> • ✅ Approval <b>{_on(s['approval_required'])}</b> "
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
            q, "🗝️ <b>ALL KEYS</b>\n\nএখনো কোনো key বানানো হয়নি।",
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
        "🟢 active  ⚪ used up  ⛔ disabled\n\nKey-তে চাপ দিয়ে বিস্তারিত দেখুন 👇",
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
        f"⏳ <b>Validity</b> : {fmt_days(k.get('days'))}\n"
        f"👥 <b>Uses</b> : {k.get('uses', 0)} / {mu if mu else '∞'}\n"
        f"⚡ <b>Skip approval</b> : {'Yes' if k.get('skip_approval') else 'No'}\n"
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
        await _ap_edit(q, "⚠️ Key পাওয়া যায়নি।", InlineKeyboardMarkup([_back_row("ap:keys:0")]))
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
        q, f"⚠️ <b>CONFIRM DELETE</b>\n\n<code>{html_escape(code)}</code>\n\nএই key মুছে ফেলবেন?",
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
        f"⏳ <b>Validity</b> : {fmt_days(kg['days'])} <i>(Approve হওয়ার পর)</i>\n"
        f"👥 <b>Uses / key</b> : {kg['uses'] if kg['uses'] else '∞'}\n"
        f"🔢 <b>Keys to create</b> : {kg['count']}\n"
        f"📊 <b>Account limit</b> : {'Default' if lim == -1 else (lim if lim else 'Unlimited')}\n"
        f"⚡ <b>Skip approval</b> : {'Yes' if kg['skip'] else 'No'}\n"
        f"📝 <b>Note</b> : {html_escape(kg['note'] or '—')}\n\n"
        "অপশন বেছে <b>Generate</b> চাপুন 👇"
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
        head("⏳ Validity (days)"),
        opt_row("days", (1, 7, 30, 90, 0), days_l),
        head("👥 Uses per key"),
        opt_row("uses", (1, 5, 10, 50, 0), uses_l),
        head("🔢 How many keys"),
        opt_row("count", (1, 5, 10, 20), str),
        head("📊 Account limit per user"),
        opt_row("limit", (-1, 1, 3, 5, 10, 0), lim_l),
        [ib("skip", f"Skip approval: {'ON' if kg['skip'] else 'OFF'}", "ap:kg:s",
            style="success" if kg["skip"] else "primary"),
         ib("note", "Note", "ap:kg:n", style="primary")],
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
        await q.message.reply_text("📝 Key-র জন্য একটি Note লিখুন (যেমন কাকে দিচ্ছেন)\n\nবাতিল: /cancel")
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
            f"⚡ Skip approval : {'Yes' if kg['skip'] else 'No'}\n\n"
            "<i>Key-তে ট্যাপ করলেই কপি হবে।</i>",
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
        await _ap_edit(q, f"👥 <b>{title}</b>\n\nকেউ নেই।", InlineKeyboardMarkup([_back_row()]))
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
    await _ap_edit(q, f"👥 <b>{title}</b>  ({len(rows_all)})\n\nইউজারে চাপ দিন 👇", InlineKeyboardMarkup(rows))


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
        f"⏳ <b>Validity</b> : {fmt_left(u.get('expires_at')) if st in ('approved', 'expired') else '—'}\n"
        f"🔑 <b>Key</b> : <code>{html_escape(code) if code else '—'}</code>\n"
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
                Btn("+7d", callback_data=f"ap:ext:{uid}:7", style="primary"),
                Btn("+30d", callback_data=f"ap:ext:{uid}:30", style="primary"),
                Btn("♾ Lifetime", callback_data=f"ap:ext:{uid}:0", style="primary"),
            ])
            rows.append([ib("revoke", "Revoke", f"ap:rv:{uid}", style="danger")])
        rows.append([ib("limit", "Set Limit", f"ap:lim:{uid}", style="primary"),
                     ib("message", "Message", f"ap:msg:{uid}", style="primary")])
        rows.append([ib("block", "Block", f"ap:bl:{uid}", style="danger")])
    rows.append([ib("delete", "Delete", f"ap:ud:{uid}", style="danger")])
    rows.append(_back_row("ap:users:all:0"))
    return InlineKeyboardMarkup(rows)


async def _show_user(q, uid: int, notice: str = ""):
    if not get_user(uid):
        await _ap_edit(q, "⚠️ ইউজার পাওয়া যায়নি।", InlineKeyboardMarkup([_back_row("ap:users:all:0")]))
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
        await _show_user(q, uid, "ℹ️ আগে থেকেই Approved।")
        return
    if st == "blocked":
        return "🚫 আগে Unblock করুন"
    await approve_user(ctx.bot, uid, q.from_user.id)
    await _show_user(q, uid, f"✅ Approved by {html_escape(q.from_user.first_name or str(q.from_user.id))}")


async def _ap_reject(q, ctx, a):
    uid = int(a[0])
    u = get_user(uid)
    if not u:
        return "⚠️ User not found"
    if _user_status(u) == "approved":
        await _show_user(q, uid, "ℹ️ ইনি আগেই Approved — Revoke ব্যবহার করুন।")
        return
    await reject_user(ctx.bot, uid, q.from_user.id)
    await _show_user(q, uid, f"❌ Rejected by {html_escape(q.from_user.first_name or str(q.from_user.id))}")


async def _ap_block(q, ctx, a):
    uid = int(a[0])
    if is_admin_user(uid):
        return "⛔ Admin-কে Block করা যাবে না"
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


async def _ap_extend(q, ctx, a):
    uid, days = int(a[0]), int(a[1])
    u = get_user(uid)
    if not u:
        return "⚠️ User not found"
    if days == 0:
        u["expires_at"] = None
        msg = "♾ এখন আপনার Access <b>Lifetime</b>!"
    else:
        if u.get("expires_at") is None and u.get("status") == "approved":
            return "ℹ️ ইনি আগে থেকেই Lifetime"
        base = max(now_ts(), u.get("expires_at") or now_ts())
        u["expires_at"] = base + days * 86400
        msg = f"⏳ আপনার Access <b>{days} দিন</b> বাড়ানো হয়েছে।"
    if u.get("status") != "approved":
        u["status"] = "approved"
    save_users()
    log_event(f"⏳ {u.get('name')} ({uid}) extended {days}d by {q.from_user.id}")
    try:
        await safe_send(partial(ctx.bot.send_message, uid), f"🎉 {msg}\n\n{plan_text(uid)}", reply_markup=user_kb())
    except Exception:
        pass
    await _show_user(q, uid, "⏳ Updated")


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
        q, "📊 <b>ACCOUNT LIMIT</b>\n\nএই ইউজার একবারে সর্বোচ্চ কয়টা account ব্যবহার করতে পারবে?",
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
    await q.message.reply_text("📊 সংখ্যা লিখুন (0 = আনলিমিটেড)\n\nবাতিল: /cancel")


async def _ap_msg_user(q, ctx, a):
    ctx.user_data["await"] = {"t": "umsg", "uid": int(a[0])}
    await q.message.reply_text("✉️ ইউজারকে যে মেসেজ পাঠাতে চান সেটি দিন (টেক্সট/ছবি/যেকোনো)\n\nবাতিল: /cancel")


async def _ap_user_del(q, ctx, a):
    uid = int(a[0])
    await _ap_edit(
        q, f"⚠️ <b>CONFIRM DELETE</b>\n\n{user_tag(uid)} (<code>{uid}</code>)\n\nএই ইউজারের রেকর্ড মুছে ফেলবেন?",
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
    await q.message.reply_text("🔎 ইউজারের ID / @username / নাম / Key লিখুন\n\nবাতিল: /cancel")


# ── 💎 EMOJI MANAGER (Admin Panel → Emoji Manager) ────────────────────────────
# কোড না ছুঁয়ে বটের ভিতর থেকেই সব emoji-র জায়গায় Premium emoji বসানো যায়।
# ডাটা DATA_DIR/emoji.json-এ সেভ হয় এবং সঙ্গে সঙ্গে (real-time) কাজ করে।
EM_PER_PAGE = {"m": 20, "s": 12}
_EMOJI_CACHE = None


def _collect_emojis() -> list:
    """বটের সোর্স-কোড স্ক্যান করে যতগুলো emoji ব্যবহার হয় সব (বেশি ব্যবহৃত আগে)।"""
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
    """ইউজারকে দেখানোর নাম: emoji নিজেই, অথবা স্লটের নাম।"""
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
        "<b>কীভাবে ব্যবহার করবেন</b>\n"
        "1️⃣ একটা তালিকা খুলুন\n"
        "2️⃣ যে emoji-র জায়গায় Premium বসাতে চান তাতে চাপুন\n"
        "3️⃣ তারপর একটি Premium emoji পাঠান — সঙ্গে সঙ্গে সেভ ও চালু\n\n"
        "💬 <b>All Emojis</b> = বটের সব মেসেজ ও বাটনের সাধারণ emoji (যেমন ✅ ➡ Premium)\n"
        "🔘 <b>Button Slots</b> = আলাদা আলাদা বাটনের জন্য নিজস্ব Premium emoji"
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
        "👇 যেটায় Premium emoji বসাতে চান সেটায় চাপুন (✓ = সেট আছে)"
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
        f"<blockquote>🎯 <b>এখন সেট হচ্ছে</b> : {_em_disp(kind, key)}\n"
        f"📌 <b>বর্তমান</b> : {_em_preview(kind, key)}</blockquote>\n\n"
        "👉 এখন একটি <b>Premium emoji</b> পাঠান — সঙ্গে সঙ্গে সেভ হবে।\n"
        "<i>একসাথে অনেকগুলো পাঠালে এখান থেকে ক্রমানুসারে পরের গুলোতেও বসে যাবে।</i>\n\n"
        "বাতিল: /cancel"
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
        await _ap_edit(q, "✅ <b>সব শেষ!</b>", InlineKeyboardMarkup([_back_row("ap:em")]))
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
        q, "⚠️ <b>CONFIRM RESET</b>\n\nঅ্যাডমিন প্যানেল থেকে সেট করা সব Premium emoji মুছে ফেলবেন?\n"
           "(কোডে বসানো ডিফল্ট ID ফিরে আসবে)",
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
    """Admin Premium emoji পাঠালে এখানে আসে (pre_input থেকে)।"""
    ents = list(msg.entities or []) + list(getattr(msg, "caption_entities", None) or [])
    ids = [e.custom_emoji_id for e in ents
           if getattr(e, "type", "") == "custom_emoji" and getattr(e, "custom_emoji_id", None)]
    kind, key = aw["kind"], aw["key"]
    if not ids:
        ctx.user_data["await"] = aw
        await safe_send(
            msg.reply_text,
            "⚠️ <b>এটা Premium emoji নয়।</b>\nএকটি Premium emoji পাঠান (বা /cancel)।",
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
            msg.reply_text, header + "🎉 <b>সব emoji শেষ!</b>",
            reply_markup=InlineKeyboardMarkup([_back_row("ap:em")]),
        )

    # বাটনের emoji বদলালে নিচের কিবোর্ডও সঙ্গে সঙ্গে নতুন করে পাঠাই
    btn_emojis = {_ekey(v) for v in FALLBACK_EMOJI.values()}
    if kind == "s" or any(_ekey(k) in btn_emojis for k in saved):
        await msg.reply_text("🔄 Keyboard updated", reply_markup=main_kb(user_id))


# ── Settings ──────────────────────────────────────────────────────────────────
def settings_text() -> str:
    s = SETTINGS
    lim = s.get("default_limit", 0)
    return (
        "⚙️ <b>SETTINGS</b>\n\n"
        f"🔑 <b>Access Key Required</b> : {_on(s['key_required'])}\n"
        f"✅ <b>Approval Required</b> : {_on(s['approval_required'])}\n"
        f"🛠️ <b>Maintenance Mode</b> : {_on(s['maintenance'])}\n"
        f"🔔 <b>Notify Admins</b> : {_on(s['notify_admins'])}\n"
        f"📊 <b>Default account limit</b> : {lim if lim else 'Unlimited'}\n"
        f"💬 <b>Support contact</b> : {support_contact()}\n"
        f"📝 <b>Welcome message</b> : {'Custom' if s.get('welcome_text') else 'Default'}"
    )


def settings_kb() -> InlineKeyboardMarkup:
    def tg(name, label):
        v = SETTINGS.get(name)
        return [ib("toggle_on" if v else "toggle_off", f"{label}: {_on(v)}", f"ap:st:{name}",
                   style="success" if v else "danger")]

    return InlineKeyboardMarkup([
        tg("key_required", "Access Key"),
        tg("approval_required", "Approval"),
        tg("maintenance", "Maintenance"),
        tg("notify_admins", "Notify Admins"),
        [ib("edit", "Welcome Msg", "ap:setw", style="primary"),
         ib("edit", "Maint. Text", "ap:setm", style="primary")],
        [ib("edit", "Support", "ap:setc", style="primary"),
         ib("limit", "Default Limit", "ap:dl", style="primary")],
        [ib("refresh", "Reset Welcome", "ap:setwr", style="danger")],
        _back_row(),
    ])


async def _ap_settings(q, ctx, a):
    await _ap_edit(q, settings_text(), settings_kb())


async def _ap_setting_toggle(q, ctx, a):
    name = a[0]
    if name not in ("key_required", "approval_required", "maintenance", "notify_admins"):
        return "⚠️ Unknown setting"
    SETTINGS[name] = not SETTINGS.get(name)
    save_settings()
    log_event(f"⚙️ {name} → {_on(SETTINGS[name])} by {q.from_user.id}")
    await _ap_edit(q, settings_text(), settings_kb())
    return f"{name}: {_on(SETTINGS[name])}"


async def _ap_set_welcome(q, ctx, a):
    ctx.user_data["await"] = {"t": "welcome"}
    await q.message.reply_text(
        "📝 <b>নতুন Welcome মেসেজ</b> পাঠান।\n\n"
        "• Telegram-এর Bold/Italic/Link ফরম্যাটিং কাজ করবে\n"
        "• Premium emoji পাঠালে সেটাও মেসেজে দেখাবে\n"
        "• ইউজারের Username মেসেজের <b>একদম নিচে</b> নিজে থেকেই বসবে\n"
        "• ডিফল্টে ফিরতে লিখুন: <code>default</code>\n\n"
        "বাতিল: /cancel",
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
        "🛠️ Maintenance চালু থাকলে ইউজারদের যে মেসেজ দেখাবে সেটি পাঠান।\n"
        "ডিফল্টে ফিরতে লিখুন: <code>default</code>\n\nবাতিল: /cancel",
        parse_mode="HTML",
    )


async def _ap_set_contact(q, ctx, a):
    ctx.user_data["await"] = {"t": "contact"}
    await q.message.reply_text("💬 Support username দিন (যেমন @yourname)\n\nবাতিল: /cancel")


async def _ap_default_limit(q, ctx, a):
    rows = [
        [Btn(str(n) if n else "♾", callback_data=f"ap:dls:{n}") for n in (0, 1, 2, 3, 5, 10, 20)],
        [ib("edit", "Custom number", "ap:dlc", style="primary")],
        _back_row("ap:set"),
    ]
    await _ap_edit(
        q, "📊 <b>DEFAULT ACCOUNT LIMIT</b>\n\nনতুন ইউজাররা একবারে সর্বোচ্চ কয়টা account ব্যবহার করতে পারবে?\n"
           "(ইউজার-ভিত্তিক / Key-ভিত্তিক limit থাকলে সেটাই প্রাধান্য পাবে)",
        InlineKeyboardMarkup(rows),
    )


async def _ap_default_limit_set(q, ctx, a):
    SETTINGS["default_limit"] = max(0, int(a[0]))
    save_settings()
    await _ap_edit(q, settings_text(), settings_kb())
    return "✅ Saved"


async def _ap_default_limit_custom(q, ctx, a):
    ctx.user_data["await"] = {"t": "deflimit"}
    await q.message.reply_text("📊 সংখ্যা লিখুন (0 = আনলিমিটেড)\n\nবাতিল: /cancel")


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
        q, "📢 <b>BROADCAST</b>\n\nকাদের মেসেজ পাঠাবেন?",
        InlineKeyboardMarkup([
            [Btn(f"✅ Approved users ({n_app})", callback_data="ap:bca:approved", style="success")],
            [Btn(f"👥 All users ({n_all})", callback_data="ap:bca:all", style="primary")],
            _back_row(),
        ]),
    )


async def _ap_bc_aud(q, ctx, a):
    ctx.user_data["await"] = {"t": "bc", "aud": a[0]}
    await q.message.reply_text(
        "📢 যে মেসেজটি পাঠাতে চান সেটি দিন (টেক্সট / ছবি / ভিডিও / ফাইল — যেকোনো)।\n\nবাতিল: /cancel"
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
        body = "<i>কোনো অ্যাক্টিভিটি নেই।</i>"
    else:
        body = "\n".join(f"<code>{fmt_ts(e['t'])}</code>\n{html_escape(e['e'])}\n" for e in last)
    await _ap_edit(q, f"📜 <b>ACTIVITY LOG</b>\n\n{body}", InlineKeyboardMarkup([_back_row()]))


async def _ap_live(q, ctx, a):
    if not live_sessions:
        await _ap_edit(
            q, "🟢 <b>LIVE SESSIONS</b>\n\nএখন কোনো Live session চালু নেই।",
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
    await q.message.reply_text("➕ নতুন Admin-এর Telegram User ID দিন\n\nবাতিল: /cancel")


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
        filename=f"ba-vc-joiner-backup-{datetime.now(BD_TZ).strftime('%Y%m%d-%H%M')}.zip",
        caption="💾 Full backup (accounts, users, keys, settings).\n⚠️ এতে session string আছে — গোপন রাখুন।",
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
    "kg": None,  # নিচে আলাদাভাবে (সাব-অ্যাকশন থাকলে _ap_kg, না থাকলে _ap_kg_open)
    "users": _ap_users, "u": _ap_user,
    "ok": _ap_approve, "no": _ap_reject, "bl": _ap_block, "ub": _ap_unblock, "rv": _ap_revoke,
    "ext": _ap_extend, "lim": _ap_limit_menu, "limset": _ap_limit_set, "limc": _ap_limit_custom,
    "msg": _ap_msg_user, "ud": _ap_user_del, "udy": _ap_user_del_yes, "find": _ap_find,
    "set": _ap_settings, "st": _ap_setting_toggle, "setw": _ap_set_welcome, "setwr": _ap_reset_welcome,
    "setm": _ap_set_maint, "setc": _ap_set_contact,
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
            toast = "⚠️ Emoji ID error — আবার চাপুন"
        else:
            toast = "⚠️ Error, আবার চেষ্টা করুন"
    try:
        await q.answer(toast or "")
    except Exception:
        pass


# ── Text inputs triggered from the panel (group -1, any conversation state) ──
def _nav_kb(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([list(r) for r in rows])


async def pre_input(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    aw = ctx.user_data.get("await")
    if not aw:
        return
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user or not is_admin_user(user.id):
        ctx.user_data.pop("await", None)
        return
    if msg.text and is_menu_button(msg.text):
        ctx.user_data.pop("await", None)
        return

    kind = aw.get("t")
    text = (msg.text or "").strip()
    ctx.user_data.pop("await", None)
    back_panel = ib("back", "Panel", "ap:home", style="primary")

    try:
        if kind == "find":
            res = _find_users(text)
            if not res:
                await msg.reply_text(
                    "🔎 কিছু পাওয়া যায়নি।",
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
                f"📢 <b>CONFIRM BROADCAST</b>\n\nউপরের মেসেজটি <b>{n}</b> জনকে পাঠানো হবে।",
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
            await msg.reply_text("✅ Welcome message সেভ হয়েছে। প্রিভিউ 👇")
            await safe_send(msg.reply_text, build_welcome(user.id, "new"))
            await msg.reply_text("⚙️ Settings", reply_markup=_nav_kb([ib("settings", "Settings", "ap:set", style="primary")]))

        elif kind == "maint":
            SETTINGS["maintenance_text"] = "" if text.lower() in ("default", "reset") else (msg.text_html or "")
            save_settings()
            await safe_send(msg.reply_text, "✅ সেভ হয়েছে। প্রিভিউ 👇\n\n" + maintenance_msg(),
                            reply_markup=_nav_kb([ib("settings", "Settings", "ap:set", style="primary")]))

        elif kind == "contact":
            SETTINGS["contact"] = text
            save_settings()
            await safe_send(msg.reply_text, f"✅ Support contact : {support_contact()}",
                            reply_markup=_nav_kb([ib("settings", "Settings", "ap:set", style="primary")]))

        elif kind in ("limit", "deflimit"):
            if not text.isdigit():
                ctx.user_data["await"] = aw
                await msg.reply_text("⚠️ শুধু সংখ্যা লিখুন (0 = আনলিমিটেড)")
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
                    await msg.reply_text("⚠️ ইনি আগে থেকেই Admin/Owner।")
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
                await msg.reply_text("✅ মেসেজ পাঠানো হয়েছে।",
                                     reply_markup=_nav_kb([ib("profile", "Profile", f"ap:u:{aw['uid']}", style="primary")]))
            except Exception as e:
                await msg.reply_text(f"❌ পাঠানো যায়নি: {e}")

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
    """/genkey [days] [uses] [count] [note...]  — যেমন: /genkey 30 1 5 Rahim"""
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
        await update.message.reply_text("⚠️ এই ইউজার এখনো বটে /start করেননি।")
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
    return web.Response(text="✅ BA VC JOINER Bot is alive!", status=200)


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
async def main():
    await start_health_server()

    # concurrent_updates: একজনের লম্বা Join চলার সময় অন্য ইউজার/Admin-এর বাটন আটকে থাকবে না
    if not hasattr(ExtBot, "_post"):
        logging.warning("PTB internal _post পাওয়া যায়নি — অটো BOLD/Premium বন্ধ থাকবে (বট স্বাভাবিক চলবে)")
    app = Application.builder().bot(PremiumBot(BOT_TOKEN)).concurrent_updates(True).build()
    conv = ConversationHandler(
        entry_points=[CommandHandler("start", cmd_start)],
        states={
            MAIN_MENU:     [MessageHandler(filters.TEXT & ~filters.COMMAND, menu_handler)],
            WAIT_PHONE:    [MessageHandler(filters.TEXT & ~filters.COMMAND, got_phone)],
            WAIT_CODE:     [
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
    # group -2 : বর্তমান ইউজার ট্র্যাক | group -1 : Admin Panel-এর টেক্সট ইনপুট
    app.add_handler(TypeHandler(Update, track_user), group=-2)
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, pre_input), group=-1)

    app.add_handler(conv)
    app.add_handler(CallbackQueryHandler(admin_cb,              pattern=r"^ap:"))
    app.add_handler(CallbackQueryHandler(req_access_cb,         pattern=r"^req_access$"))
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
    # Conversation state না থাকলে (যেমন রিস্টার্টের পর) টেক্সট এখানে আসবে
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, stale_handler))
    app.add_error_handler(on_error)

    print("🤖 BA VC JOINER Bot starting...")
    async with app:
        await app.initialize()
        await app.bot.delete_webhook(drop_pending_updates=True)
        await asyncio.sleep(1)
        await app.start()
        await app.updater.start_polling(
            drop_pending_updates=True,
            allowed_updates=Update.ALL_TYPES,
        )
        print("✅ BA VC JOINER Bot is running!")
        try:
            await asyncio.Event().wait()
        finally:
            for ph in list(watchdog_tasks):
                _stop_watchdog(ph)
            live_state.clear()


if __name__ == "__main__":
    asyncio.run(main())
