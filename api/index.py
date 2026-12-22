"""SeongEra File Vault. Flask webhook for Vercel, using the existing Upstash keys."""

import base64
import hmac
import html
import json
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import requests
from flask import Flask, g, has_app_context, jsonify, request

app = Flask(__name__)

# ==================== CONFIG (set these as Vercel Environment Variables) ====================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
# The deployed DEVE-LOPER value can still contain the previous public handle.
DEVELOPER = "@SeongEra"
WEBHOOK_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")

# Comma separated numeric Telegram user IDs, e.g. "8932695749,123456789"
PREMIUM_USERS = [int(x) for x in os.environ.get("PREMIUM_USERS", "").split(",") if x.strip().isdigit()]

# Comma separated numeric Telegram user IDs allowed to use /admin.
# Your ID is included by default; add more via the ADMIN_USERS env var.
ADMIN_USERS = [8932695749] + [
    int(x) for x in os.environ.get("ADMIN_USERS", "").split(",") if x.strip().isdigit()
]

UPSTASH_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
UPSTASH_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")

TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

# ==================== YOUR PREMIUM CUSTOM EMOJI SET ====================
# key -> (unicode fallback char, custom_emoji_id)
PREMIUM_EMOJIS = {
    "heart_black": ("🖤", "5258470752759353832"),
    "thumbs_up": ("👍", "5217785575536337304"),
    "memo": ("📝", "5258123719401813951"),
    "heart_red": ("❤️", "5258033752721884482"),
    "check": ("✅", "6077838869456227983"),
    "desktop": ("🖥", "5787638984511328327"),
    "envelope": ("✉️", "5282927670932287621"),
    "card_index": ("🗂", "5292165466981147510"),
    "folder": ("📁", "5998867331554481689"),
    "floppy": ("💾", "5364222176255813371"),
    # --- newer batch ---
    "check_a": ("✔️", "6275845846873412055"),
    "star_a": ("⭐️", "6276090329296802466"),
    "star_b": ("⭐️", "6275893435111053023"),
    "check_b": ("✅", "6276314883071939299"),
    "star_c": ("⭐️", "6275806917289841253"),
    "star_d": ("⭐️", "6275929942333068649"),
    "star_e": ("⭐️", "6275971302868128701"),
    "star_f": ("⭐️", "6273559403853517250"),
    "check_c": ("✅", "6276009124350138166"),
    "check_d": ("✅", "6276254916738552451"),
    "check_e": ("✅", "6276238759071586100"),
    "check_f": ("✅", "6276164035230569281"),
    "check_g": ("✅", "6276173703201952620"),
    "check_h": ("✅", "6339148111423739788"),
    "cross_a": ("❌", "6337074299349768690"),
    "check_i": ("✅", "6276126643245289780"),
    "check_j": ("✅", "6276090299232031662"),
    "check_k": ("✅", "6276190011192775282"),
    "check_l": ("✅", "6276133850200413718"),
    "check_m": ("✅", "6276265190300325185"),
    "pink_heart": ("🩷", "6336888383100426308"),
    "check_n": ("✅", "6338853910458930994"),
    "cross_b": ("❌", "6337074578522642080"),
    "cross_c": ("❌", "6275999280285094803"),
    "cross_d": ("❌", "6273865673676428425"),
    "cross_e": ("❌", "6276115154207774402"),
    "cross_f": ("❌", "6276025694333966034"),
    "cross_g": ("❌", "6276272470269891500"),
    "warning_a": ("⚠️", "6337081377455872512"),
    "warning_b": ("⚠️", "6275791747465352530"),
    "warning_c": ("⚠️", "6276132901012640832"),
    "chart": ("📊", "6336963167070984229"),
    "businessman": ("👨‍💼", "6275873639606785095"),
    "money_bag": ("💰", "6338884189978367024"),
    "money_mouth_a": ("🤑", "6275881112849880302"),
    "money_wings_a": ("💸", "6276028580551987901"),
    "money_wings_b": ("💸", "6337027711839508720"),
    "starstruck": ("🤩", "6336565697912510423"),
    "dollar": ("💵", "6336788658254780641"),
    "money_mouth_b": ("🤑", "6339054416712177543"),
    "heart_a": ("❤️", "6276172887158166707"),
    "heart_b": ("❤️", "6276220934957307252"),
    "heart_c": ("❤", "6275902922693808220"),
    "sparkle_heart": ("💖", "6275840074437366659"),
    "heart_fire": ("❤️‍🔥", "6276189409897353982"),
    "heart_d": ("❤️", "6276135473698051177"),
    "devil": ("😈", "6336780965968353744"),
    "zap": ("⚡️", "6336932114457435936"),
    "angry": ("😡", "6336770640866973087"),
    "cat_a": ("🐱", "6339091748567915249"),
    "gift_a": ("🎁", "6338851110140254471"),
    "bat_a": ("🦇", "6336723164298483006"),
    "bat_b": ("🦇", "6339164578328352187"),
    "bat_c": ("🦇", "6336900838505583774"),
    "bat_d": ("🦇", "6336641766078290717"),
    "bat_e": ("🦇", "6336603867286870404"),
    "cat_b": ("😺", "6339215031309178286"),
    "cat_c": ("😺", "6336818912004412825"),
    "cat_d": ("😺", "6336877229070360017"),
    "rocket_a": ("🚀", "6276279784599196845"),
    "rocket_b": ("🚀", "6276311855119994929"),
    "check_o": ("✔️", "6276282773896434467"),
    "rocket_c": ("🚀", "6276327209628078918"),
    "cart": ("🛒", "6275872969591887000"),
    "gift_b": ("🎁", "6276134137963222688"),
    "gift_c": ("🎁", "6276192588173154244"),
    "check_p": ("✅", "6276085720796893665"),
    "link_icon": ("🔗", "6275878213746955453"),
    "star_g": ("⭐", "6275781881925473305"),
    "star_h": ("⭐", "6275815429915022612"),
    "star_i": ("⭐", "6276191574560871499"),
    "postal_horn": ("📯", "6276242985319403942"),
    "check_q": ("✔️", "6276239815633540328"),
    "radio_a": ("🔘", "6276241469195949589"),
    "radio_b": ("🔘", "6275811074818184964"),
    "radio_c": ("🔘", "6276005757095776702"),
    "star_j": ("⭐", "6276302328882533160"),
    "party": ("🎉", "6276010683423265379"),
    "record_btn": ("⏺", "6276258146553959491"),
    "arrow_right": ("➡️", "6336820492552377728"),
    "question": ("❓", "6336612732099368492"),
}

# ==================== REQUIRED CHANNEL / CHAT (force-join) ====================
# Keep the existing IDs and destinations. Membership checks need bot admin rights.
REQUIRED_CHATS = [
    {
        "chat_id": -1004485651677,
        "title": "SeongEra Community",
        "url": "https://t.me/Black_hats_op",
        "request_based": False,
    },
    {
        "chat_id": -1003927824087,
        "title": "SeongEra Community | Chat",
        "url": "https://t.me/+NPI9QsQiETBjNjI1",
        "request_based": True,
    },
    {
        "chat_id": -1004297567227,
        "title": "SeongEra Community | Channel",
        "url": "https://t.me/+JnxnXtxpsmg2MjBl",
        "request_based": True,
    },
]


# ----------------------------- Storage ----------------------------------------
# Persistent JSON documents retain their original names and shape. A missing
# key may be initialized. Any malformed or failed read aborts the operation.
class StorageError(Exception):
    pass


class Notice(Exception):
    """An actionable message for the current chat. Only use trusted text."""


def http_post(url, **kwargs):
    if not has_app_context():
        return requests.post(url, **kwargs)
    if "http" not in g:
        g.http = requests.Session()
    return g.http.post(url, **kwargs)


@app.teardown_appcontext
def close_http(_error):
    session = g.pop("http", None)
    if session:
        session.close()


def redis_command(*parts):
    if not UPSTASH_URL or not UPSTASH_TOKEN:
        raise StorageError("Missing storage configuration")
    try:
        response = http_post(
            UPSTASH_URL,
            headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
            json=list(parts),
            timeout=(3, 8),
        )
        response.raise_for_status()
        body = response.json()
    except (requests.RequestException, ValueError):
        raise StorageError("Storage unavailable") from None
    if not isinstance(body, dict) or body.get("error") or "result" not in body:
        raise StorageError("Invalid storage response")
    return body["result"]


def redis_get(key):
    return redis_command("GET", key)


def redis_set(key, value, ttl=None):
    options = ("EX", ttl) if ttl else ()
    if redis_command("SET", key, value, *options) != "OK":
        raise StorageError("Write not confirmed")


def encode(value):
    return value if isinstance(value, str) else json.dumps(value, separators=(",", ":"))


def decode(raw, kind):
    if raw is None:
        return kind()
    if not isinstance(raw, str):
        raise StorageError("Unexpected record type")
    if kind is str:
        return raw
    try:
        value = json.loads(raw)
    except ValueError:
        raise StorageError("Invalid JSON record") from None
    if not isinstance(value, kind):
        raise StorageError("Unexpected record structure")
    return value


def read(key, kind=list):
    return decode(redis_get(key), kind)


def snapshot(schema):
    raw = redis_command("MGET", *schema)
    if not isinstance(raw, list) or len(raw) != len(schema):
        raise StorageError("Incomplete read")
    return raw, {k: decode(v, schema[k]) for k, v in zip(schema, raw, strict=True)}


# Compare exact previous bytes on the server before committing. Never decode
# user data in Lua (numeric IDs, empty lists and extra fields must round-trip).
# ARGV holds the old values, then pairs of key position and replacement value.
_COMMIT = """
local n = #KEYS
for i, key in ipairs(KEYS) do
    local current = redis.call('GET', key)
    local old = ARGV[i]
    if (current and current ~= old) or (not current and old ~= '') then
        return 0
    end
end
local writes = {}
for i = n + 1, #ARGV, 2 do
    table.insert(writes, KEYS[tonumber(ARGV[i])])
    table.insert(writes, ARGV[i+1])
end
if #writes > 0 then redis.call('MSET', unpack(writes)) end
return 1
"""


def change(schema, mutate):
    """Retry a conflicting edit against fresh data. mutate must have no I/O."""
    for attempt in range(9):
        raw, state = snapshot(schema)
        before = [encode(v) for v in state.values()]
        result = mutate(state)
        writes = []
        for pos, key in enumerate(schema):
            value = state[key]
            if not isinstance(value, schema[key]):
                raise StorageError("Unexpected write type")
            new = encode(value)
            if new != before[pos]:
                writes.extend((pos + 1, new))
        if not writes:
            return result
        committed = redis_command(
            "EVAL", _COMMIT, len(schema), *schema, *(v if v is not None else "" for v in raw), *writes
        )
        if committed == 1:
            return result
        if committed != 0:
            raise StorageError("Commit not confirmed")
        # Spread out simultaneous album updates instead of retrying in lockstep.
        time.sleep(random.uniform(0.006, min(0.32, 0.016 * 2**attempt)))
    raise StorageError("Concurrent edit")


def is_duplicate_update(update_id):
    if update_id is None:
        return False

    # Keep the existing 500-entry history. Concurrent deliveries are serialized
    # by Redis, including retries of an admin broadcast.
    def remember(state):
        seen = state["processed_update_ids"]
        if update_id in seen:
            return True
        seen.append(update_id)
        del seen[:-500]
        return False

    return change({"processed_update_ids": list}, remember)


def now():
    # Existing timestamps are naive ISO UTC on Vercel.
    return datetime.now(timezone.utc).replace(tzinfo=None)


def record_user_activity(user, is_upload=False):
    uid = str(user["id"])
    stamp = now().isoformat()

    def record(state):
        entry = state["all_users"].setdefault(uid, {"id": uid, "first_seen": stamp})
        entry.update(username=user.get("username"), first_name=user.get("first_name"), last_seen=stamp)
        entry["message_count"] = entry.get("message_count", 0) + 1
        entry["upload_count"] = entry.get("upload_count", 0) + int(is_upload)

    change({"all_users": dict}, record)


def handle_join_request(jr):
    chat_id = jr["chat"]["id"]
    uid = jr["from"]["id"]
    if not any(c["chat_id"] == chat_id and c["request_based"] for c in REQUIRED_CHATS):
        return
    key = f"join_requests:{chat_id}"

    def add(state):
        if uid not in state[key]:
            state[key].append(uid)

    change({key: list}, add)


# ==================== HELPERS ====================
def is_premium(user_id):
    return int(user_id) in PREMIUM_USERS


def is_admin(user_id):
    return int(user_id) in ADMIN_USERS


def generate_id():
    return base64.urlsafe_b64encode(os.urandom(6)).decode("utf-8").rstrip("=")


def format_size(size):
    size = size or 0
    for unit in ["B", "KB", "MB", "GB"]:
        if size < 1024.0:
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} TB"


def utf16_len(s):
    """Telegram counts entity offset/length in UTF-16 code units, not
    Python characters. Emoji outside the Basic Multilingual Plane
    (like 👍 🖤 📝) are surrogate pairs = 2 units, not 1. Getting this
    wrong is what causes 'Entity beginning at utf-16 offset...' crashes."""
    return len(s.encode("utf-16-le")) // 2


def compose(*segments):
    """
    Build a (text, entities) pair from segments. Because a message using
    custom_emoji entities can't ALSO use parse_mode (Telegram rejects the
    combination), any bold/code formatting here must be its own entity too
    -- plain "<b>" tags would just show up as literal text.

    Each segment is either:
      - a plain string (sent as-is, no markup interpretation happens)
      - ("bold", text) to bold that text
      - ("code", text) for monospace
      - (emoji_key,) to insert a premium custom emoji from PREMIUM_EMOJIS
    """
    full_text = ""
    entities = []
    for seg in segments:
        if isinstance(seg, tuple):
            if seg[0] in ("bold", "code"):
                kind, inner_text = seg
                offset = utf16_len(full_text)
                length = utf16_len(inner_text)
                entities.append({"type": kind, "offset": offset, "length": length})
                full_text += inner_text
            else:
                emoji_key = seg[0]
                char, custom_id = PREMIUM_EMOJIS[emoji_key]
                offset = utf16_len(full_text)
                length = utf16_len(char)
                entities.append(
                    {
                        "type": "custom_emoji",
                        "offset": offset,
                        "length": length,
                        "custom_emoji_id": custom_id,
                    }
                )
                full_text += char
        else:
            full_text += seg
    return full_text, entities


def esc(s):
    """Escape user/file-controlled text before dropping it into an HTML
    parse_mode message. Filenames or IDs containing <, >, or & would
    otherwise break the message the same way stray underscores broke
    Markdown mode."""
    return html.escape(str(s), quote=False)


def short(text, limit=28):
    text = " ".join(str(text or "Untitled").split()) or "Untitled"
    if len(text) <= limit:
        return text
    suffix = re.search(r"\.[A-Za-z0-9]{1,5}$", text)
    end = suffix.group() if suffix else ""
    return text[: limit - len(end) - 1] + "…" + end


def split_text(text, limit=4000):
    """Keep long notes intact, including emoji. Prefer natural line boundaries."""
    while utf16_len(text) > limit:
        piece = text.encode("utf-16-le")[: limit * 2].decode("utf-16-le", "ignore")
        cut = piece.rfind("\n") + 1
        cut = cut if cut > len(piece) // 2 else len(piece)
        yield text[:cut]
        text = text[cut:]
    if text:
        yield text


def valid_id(value):
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{1,32}", str(value)))


def number(text, maximum=999999999):
    if not re.fullmatch(r"[0-9]{1,18}", str(text)) or int(text) > maximum:
        raise Notice("This option is no longer available. Open the menu again.")
    return int(text)


def parse_duration(value):
    match = re.fullmatch(r"(\d{1,8}(?:\.\d{1,6})?|\.\d{1,6})([mhd])", value.strip().lower())
    if match:
        seconds = float(match[1]) * {"m": 60, "h": 3600, "d": 86400}[match[2]]
        if 1 <= seconds <= 36500 * 86400:
            return timedelta(seconds=seconds)
    raise Notice("Use a positive duration such as 30m, 2h or 1d.")


def date_label(stamp):
    return esc(str(stamp or "Unknown")[:16].replace("T", " "))


def expired(entry):
    if not entry.get("expires_at"):
        return False
    try:
        end = datetime.fromisoformat(entry["expires_at"])
        if end.tzinfo:
            end = end.astimezone(timezone.utc).replace(tzinfo=None)
        return now() >= end
    except (ValueError, TypeError):
        return True


def limited(entry):
    return bool(entry.get("view_limit") and entry.get("view_count", 0) >= entry["view_limit"])


# ----------------------------- Telegram ---------------------------------------
def tg(method, payload, timeout=12):
    # A timeout on a send is ambiguous. Don't automatically resend it.
    try:
        response = http_post(f"{TELEGRAM_API}/{method}", json=payload, timeout=(3, timeout))
        result = response.json()
        if isinstance(result, dict) and isinstance(result.get("ok"), bool):
            return result
    except (requests.RequestException, ValueError):
        pass
    app.logger.warning("Telegram request incomplete (%s)", method)
    return {"ok": False, "uncertain": True}


def btn(text, data, style=None):
    if not 1 <= len(data.encode()) <= 64:
        raise ValueError("Button identifier length")
    item = {"text": text, "callback_data": data}
    if style:
        item["style"] = style
    return item


def url_btn(label, url):
    return {"text": label, "url": url}


def share_row(link):
    return [
        {"text": "📋 Copy link", "copy_text": {"text": link}, "style": "primary"},
        url_btn("↗ Share", "https://t.me/share/url?" + urlencode({"url": link})),
    ]


def back(data=None, label="‹ Back"):
    row = [btn("⌂ Home", "home")]
    if data and data != "home":
        row.insert(0, btn(label, data))
    return row


def nav(page, pages, prefix):
    row = []
    if page:
        row.append(btn("‹ Previous", f"{prefix}:{page - 1}"))
    if page + 1 < pages:
        row.append(btn("Next ›", f"{prefix}:{page + 1}"))
    return [row] if row else []


def window(items, page, size=6):
    pages = max(1, (len(items) + size - 1) // size)
    page = min(max(0, page), pages - 1)
    return items[page * size : (page + 1) * size], page, pages


def plain_buttons(rows):
    # The raw link remains visible in the message on older Bot API versions.
    result = []
    for row in rows:
        converted = [
            {k: v for k, v in b.items() if k not in ("style", "icon_custom_emoji_id")}
            for b in row
            if "copy_text" not in b
        ]
        if converted:
            result.append(converted)
    return result


def send_message(
    chat_id, text, *, edit=None, rows=None, entities=None, parse_mode="HTML", timeout=12, reply_hint=None
):
    payload = {"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}}
    if entities:
        payload["entities"] = entities
    elif parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_hint:
        payload["reply_markup"] = {"force_reply": True, "input_field_placeholder": reply_hint}
    elif rows:
        payload["reply_markup"] = {"inline_keyboard": rows}
    if edit is not None:
        payload["message_id"] = edit

    def submit():
        method = "editMessageText" if "message_id" in payload else "sendMessage"
        return tg(method, payload, timeout=timeout)

    result = submit()
    if result.get("error_code") == 400:
        description = result.get("description", "").lower()
        if "message is not modified" in description:
            return {"ok": True}
        if edit is not None and any(
            phrase in description
            for phrase in (
                "message to edit not found",
                "message can't be edited",
                "message_id_invalid",
                "message identifier is not specified",
                "there is no text in the message",
            )
        ):
            payload.pop("message_id", None)
            result = submit()
    if result.get("error_code") == 400 and (entities or rows):
        # Keep the colored buttons if only the custom emoji were rejected.
        if entities:
            payload["entities"] = [e for e in entities if e["type"] != "custom_emoji"]
            result = submit()
        if (
            rows
            and result.get("error_code") == 400
            and "not modified" not in result.get("description", "").lower()
        ):
            payload["reply_markup"] = {"inline_keyboard": plain_buttons(rows)}
            result = submit()
        if "message is not modified" in result.get("description", "").lower():
            return {"ok": True}
    return result


def answer_callback(callback_id, text=None):
    payload = {"callback_query_id": callback_id}
    if text:
        payload.update(text=text, show_alert=False)
    return tg("answerCallbackQuery", payload, timeout=3)


def get_me_username():
    cached = redis_get("bot_username")
    if cached:
        return cached.lstrip("@")
    name = (tg("getMe", {}).get("result") or {}).get("username")
    if not name:
        raise Notice("Telegram couldn’t build the link. Try opening My files again.")
    redis_set("bot_username", name)
    return name


def share_link(kind, ident):
    payload = ("batch_" if kind == "b" else "") + ident
    return f"https://t.me/{get_me_username()}?start={payload}"


def missing_joins(user_id):
    pending = {f"join_requests:{ch['chat_id']}": list for ch in REQUIRED_CHATS if ch["request_based"]}
    requests_by_chat = snapshot(pending)[1] if pending else {}
    missing = []
    for chat in REQUIRED_CHATS:
        members = requests_by_chat.get(f"join_requests:{chat['chat_id']}", ())
        if user_id in members or str(user_id) in members:
            continue
        result = tg("getChatMember", {"chat_id": chat["chat_id"], "user_id": user_id}, timeout=5)
        status = result.get("result") or {}
        if not result.get("ok"):
            # A membership lookup failure never grants access.
            missing.append({**chat, "unverified": True})
        elif status.get("status") not in ("member", "administrator", "creator") and not (
            status.get("status") == "restricted" and status.get("is_member")
        ):
            missing.append(chat)
    return missing


# --------------------------- Vault records ------------------------------------
COLLECTIONS = {"f": ("files", "unique_id", "file_name"), "b": ("batches", "batch_id", "name")}
MEDIA = {
    "document": "document",
    "video": "video.mp4",
    "audio": "audio.mp3",
    "voice": "voice",
    "photo": "photo",
}
SEARCH_PROMPT = "🔎 Search your vault\n\nReply with part of a file name, caption, note or batch name."


def label(kind, entry):
    _, field, title = COLLECTIONS[kind]
    return entry.get(title) or entry[field]


def count_label(items, singular, plural):
    return f"{len(items):,} {singular if len(items) == 1 else plural}"


def icon(kind, entry):
    if expired(entry) or limited(entry):
        return "🔒"
    if kind == "b":
        return "📦"
    if entry.get("type") == "text":
        return "📝"
    return {"photo": "🖼", "audio": "🎵", "voice": "🎙", "video": "🎬"}.get(entry.get("file_type"), "📄")


def owner_for(kind, ident):
    if kind not in COLLECTIONS or not valid_id(ident):
        raise Notice("That link is invalid. Please check it and try again.")
    owner = read(COLLECTIONS[kind][0] + "_index", dict).get(ident)
    if not owner:
        raise Notice("This link is unavailable. It may have been removed.")
    return str(owner)


def find_entry(items, kind, ident):
    field = COLLECTIONS[kind][1]
    for entry in items:
        if entry[field] == ident:
            return entry
    raise Notice("This item is no longer in the vault.")


def lookup(kind, ident):
    owner = owner_for(kind, ident)
    return owner, find_entry(read(f"{COLLECTIONS[kind][0]}:{owner}"), kind, ident)


def resolve_id(ident):
    if ident.startswith("batch_") and ident[6:] in read("batches_index", dict):
        return "b", ident[6:]
    return ("f" if ident in read("files_index", dict) else "b"), ident


def update_entry(kind, owner, ident, mutate):
    key = f"{COLLECTIONS[kind][0]}:{owner}"
    return change({key: list}, lambda state: mutate(find_entry(state[key], kind, ident)))


def new_id(index):
    ident = generate_id()
    while ident in index or ident.startswith("batch_"):
        ident = generate_id()
    return ident


def save_file(uid, entry):
    key = f"files:{uid}"

    def insert(state):
        index = state["files_index"]
        ident = new_id(index)
        state[key].append({**entry, "unique_id": ident})
        index[ident] = uid
        return ident

    return change({key: list, "files_index": dict}, insert)


def file_from_message(message):
    for kind, default in MEDIA.items():
        if message.get(kind):
            obj = message[kind][-1] if kind == "photo" else message[kind]
            if kind in ("photo", "voice"):
                ext = ".jpg" if kind == "photo" else ".ogg"
                default = f"{kind}_{now():%H%M%S}{ext}"
            return {
                "file_id": obj["file_id"],
                "file_type": kind,
                "file_name": obj.get("file_name") or default,
                "file_size": obj.get("file_size") or 0,
                "caption": message.get("caption") or "",
                "timestamp": now().isoformat(),
            }
    raise Notice("Send a document, photo, video, audio file or voice message.")


def check_access(entry):
    if expired(entry):
        raise Notice("This link has expired. Ask the sender for a new link.")
    if limited(entry):
        raise Notice("This link has reached its view limit. Ask the sender for a new link.")


def reserve_view(kind, owner, ident, user_id):
    # Check and reserve together so two taps cannot both use the final view.
    view = {"user_id": user_id, "viewed_at": now().isoformat()}

    def reserve(entry):
        check_access(entry)
        entry.setdefault("viewers", []).append(view)
        entry["view_count"] = entry.get("view_count", 0) + 1
        return entry

    return update_entry(kind, owner, ident, reserve), view


def refund_view(kind, owner, ident, view):
    def refund(entry):
        if view in entry.get("viewers", []):
            entry["viewers"].remove(view)
            entry["view_count"] = max(0, entry.get("view_count", 0) - 1)

    try:
        update_entry(kind, owner, ident, refund)
    except Notice:
        pass  # The owner removed this link during delivery.


def media_caption(entry):
    title = short(entry.get("file_name"), 100)
    head = f"{title}  ·  {format_size(entry.get('file_size'))}\n"
    footer = f"\nPowered by {DEVELOPER}"
    body = entry.get("caption") or ""
    budget = 1024 - utf16_len(head + footer)
    if utf16_len(body) > budget:
        body = next(split_text(body, budget - 1)) + "…"
    return head + body + footer


def deliver_file(chat_id, entry):
    if entry.get("type") == "text":
        text = f"📝 {entry.get('content', '')}\n\nPowered by {DEVELOPER}"
        for index, part in enumerate(split_text(text)):
            result = send_message(chat_id, part, parse_mode=None)
            if not result.get("ok"):
                return {**result, "partial": index > 0}
        return result
    kind = entry.get("file_type", "document")
    if kind not in MEDIA:
        kind = "document"
    return tg(
        "send" + kind.capitalize(),
        {"chat_id": chat_id, kind: entry["file_id"], "caption": media_caption(entry)},
    )


def album_kind(entry):
    if entry.get("type") == "text":
        return None
    kind = entry.get("file_type", "document")
    if kind in ("photo", "video"):
        return "visual"
    return kind if kind in ("document", "audio") else None


def send_group(chat_id, entries):
    """Use an album for compatible items. Only retry a definitive rejection."""
    if len(entries) > 1:
        media = [
            {"type": f.get("file_type", "document"), "media": f["file_id"], "caption": media_caption(f)}
            for f in entries
        ]
        result = tg("sendMediaGroup", {"chat_id": chat_id, "media": media})
        if result.get("ok"):
            return [result] * len(entries)
        if result.get("error_code") != 400:
            return [result] if result.get("error_code") == 429 else [result] * len(entries)
    results = []
    for entry in entries:
        result = deliver_file(chat_id, entry)
        results.append(result)
        if result.get("error_code") == 429:
            break
    return results


def take_once(key):
    """Read and consume only a temporary UI ticket, never a vault record."""
    if not key.startswith("ui:"):
        raise ValueError("Unexpected ticket")
    data = redis_command(
        "EVAL", "local v=redis.call('GET',KEYS[1]); if v then redis.call('DEL',KEYS[1]) end; return v", 1, key
    )
    if not data:
        raise Notice("This button has expired or was already used. Open the menu again.")
    return decode(data, dict)


def ticket(uid, purpose, data, ttl=300):
    token = generate_id()
    redis_set(f"ui:{uid}:{purpose}:{token}", encode(data), ttl=ttl)
    return f"{purpose}:{token}"


def get_ticket(uid, purpose, token):
    if not valid_id(token):
        raise Notice("This option is no longer available.")
    return take_once(f"ui:{uid}:{purpose}:{token}")


class Vault:
    """One Telegram interaction. Button navigation edits the same message."""

    def __init__(self, chat_id, user_id, edit=None):
        self.chat_id = chat_id
        self.user_id = user_id
        self.uid = str(user_id)
        self.edit = edit
        self.admin = is_admin(user_id)

    def show(self, text, rows=None, entities=None):
        result = send_message(self.chat_id, text, edit=self.edit, rows=rows, entities=entities)
        if not result.get("ok"):
            app.logger.warning("Telegram could not display menu (%s)", result.get("error_code"))
            if result.get("error_code") == 400:
                send_message(
                    self.chat_id,
                    "I couldn’t display that screen. Use /start to reopen the vault.",
                    parse_mode=None,
                )
        return result

    def notice(self, text):
        self.show(esc(text), [back()])

    def require_admin(self):
        if not self.admin:
            raise Notice("Only admins can use this option.")

    def authorize(self, owner, *, owner_only=False):
        if str(owner) != self.uid and (owner_only or not self.admin):
            raise Notice("This item belongs to another account.")

    def join_screen(self, missing):
        titles = "\n".join(f"• {esc(c['title'])}" for c in missing)
        text = f"🔐 <b>Unlock your vault</b>\n\n{titles}\n\n"
        text += "Join the community or send a request where needed. Then tap <b>Check access</b>."
        if any(ch.get("unverified") for ch in missing):
            text += "\n\nTelegram couldn’t verify every membership. If you already joined, try again shortly."
        rows = [
            [
                url_btn(
                    ("Request · " if ch["request_based"] else "Join · ") + ch["title"].split(" | ")[-1],
                    ch["url"],
                )
            ]
            for ch in missing
        ]
        rows.append([btn("✓ Check access", "checkjoin", "success")])
        self.show(text, rows)

    def home(self):
        fk, bk = f"files:{self.uid}", f"batches:{self.uid}"
        _, records = snapshot({fk: list, bk: list})
        text, entities = compose(
            ("folder",),
            "  ",
            ("bold", "SeongEra File Vault"),
            "\n\n",
            ("bold", count_label(records[fk], "file", "files")),
            "    ·    ",
            ("bold", count_label(records[bk], "batch", "batches")),
            "\n",
            "Send or forward a file to get a share link. Group several files into one batch.\n\n",
            ("heart_black",),
            f"  Powered by {DEVELOPER}",
        )
        rows = [
            [btn("📁 My files", "list", "primary"), btn("📦 My batches", "mybatch", "primary")],
            [btn("＋ New batch", "newbatch"), btn("↑ Save a file", "upload")],
            [btn("📊 Stats", "stats"), btn("❔ Help", "help")],
            [btn("SeongEra Community", "community")],
        ]
        if self.admin:
            rows.append([btn("⚙ Admin panel", "admin")])
        self.show(text, rows, entities)

    def info(self, page):
        if page == "community":
            rows = [[url_btn(c["title"], c["url"])] for c in REQUIRED_CHATS]
            self.show(
                f"<b>SeongEra Community</b>\n\nChoose a destination below.\n\nPowered by {DEVELOPER}",
                rows + [back()],
            )
        elif page == "stats":
            _, info = snapshot({"files_index": dict, "batches_index": dict})
            owners = {str(x) for x in info["files_index"].values()}
            self.show(
                f"📊 <b>Vault statistics</b>\n\nAccounts with files   <b>{len(owners):,}</b>\n"
                f"Files   <b>{len(info['files_index']):,}</b>\nBatches   <b>{len(info['batches_index']):,}</b>"
                f"\n\nPowered by {DEVELOPER}",
                [[btn("Refresh", "stats")], back()],
            )
        elif page == "upload":
            self.show(
                "📥 <b>Save a file</b>\n\nUse the attachment button or forward a message here. "
                "I accept documents, photos, videos, audio and voice notes.\n\n"
                "Send an image as a document to keep its original quality.",
                [back("list", "My files")],
            )
        else:
            self.show(
                "❔ <b>Using your vault</b>\n\n"
                "Send a file here, then tap <b>Copy link</b> or <b>Share</b>. "
                "Anyone with the link who meets the community requirements can open it.\n\n"
                "<b>Manage files</b>\n/list · Browse files\n/search <code>words</code> · Find an item\n/link <code>ID</code> · Open a saved link\n"
                "/delete <code>ID</code> · Review one deletion\n/clear · Review all files before deleting\n\n"
                "<b>Share a collection</b>\n/batch · Create or edit a batch\n/mybatch · View your batches\n"
                "/cancel · Discard the current draft\n\n"
                "Expiry and view limits apply to each link separately. Set them on a batch to limit that batch.",
                [
                    [btn("Save a file", "upload"), btn("Batches", "batch")],
                    [btn("Community", "community")],
                    back(),
                ],
            )

    def library(self, kind, page=0, owner=None, *, choose=False, seed=""):
        owner = str(owner or self.uid)
        self.authorize(owner)
        mine = owner == self.uid
        is_file = kind == "f"
        collection, field, _ = COLLECTIONS[kind]
        records = read(f"{collection}:{owner}")
        chunk, page, pages = window(records[::-1], page)
        heading = "📁 My files" if is_file else "📦 My batches"
        action = f"library:{kind}:{owner}"
        rows = []
        if choose:
            heading = "📦 Add to batch" if seed else "📦 Build a batch"
            action = f"choose:{seed}"
            rows.append([btn("＋ Create new batch", f"new:{seed}", "primary")])
            text = f"<b>{heading}</b>\n\nCreate a batch or choose one to edit."
            if seed:
                self.authorize(owner_for("f", seed), owner_only=True)
                text += "\nYour file will be selected automatically."
        else:
            if not mine:
                heading = f"{collection.title()} · {owner}"
            text = f"<b>{esc(heading)}</b>   ·   {len(records):,}\n\n"
            if records:
                text += "Choose an item to open its link and settings."
            elif mine:
                text += (
                    "Send a file here to get a share link."
                    if is_file
                    else "Group files together and share them with one link."
                )
            else:
                text += "No items here."
        if pages > 1:
            text += f"\nPage <b>{page + 1} of {pages}</b>  ·  Newest first"
        for entry in chunk:
            ident = entry[field]
            data = f"editbatch:{ident}:{seed}" if choose else f"open:{kind}:{ident}"
            suffix = f" · {len(entry['files'])}" if not is_file else ""
            title = short(label(kind, entry), 23 if suffix else 28)
            rows.append([btn(f"{icon(kind, entry)} {title}{suffix}", data)])
        rows.extend(nav(page, pages, action))
        if choose:
            rows.append(back(f"open:f:{seed}" if seed else "mybatch"))
        elif mine:
            if is_file:
                rows.append([btn("↑ Save a file", "upload"), btn("＋ Batch", "batch")])
                if records:
                    rows.append([btn("🔎 Search", "search"), btn("Manage files", "manage")])
            else:
                rows.append([btn("＋ New batch", "newbatch", "primary"), btn("🔎 Search", "search")])
            rows.append(back())
        else:
            rows.append(back(f"user:{owner}", "Account"))
        self.show(text, rows)

    def search(self, query="", token="", page=0):
        # ForceReply ties a search to its own prompt. Ordinary chat messages
        # and /commands can never get stuck in a search input mode.
        if token:
            if not valid_id(token):
                raise Notice("Open Search again.")
            query = read(f"ui:{self.uid}:results:{token}", dict).get("query")
            if not query:
                raise Notice("Search results expired. Use /search to search again.")
        elif not query.strip():
            return send_message(self.chat_id, SEARCH_PROMPT, reply_hint="Search files and batches")
        else:
            query = " ".join(query.split())[:100]
            token = ticket(self.uid, "results", {"query": query}, ttl=900).split(":")[1]
        fk, bk = f"files:{self.uid}", f"batches:{self.uid}"
        _, data = snapshot({fk: list, bk: list})
        needle = query.casefold()
        found = []
        for kind, key in (("f", fk), ("b", bk)):
            for entry in reversed(data[key]):
                fields = (label(kind, entry), entry.get("caption"), entry.get("content"))
                if any(needle in " ".join(str(v).casefold().split()) for v in fields if v):
                    found.append((kind, entry))
        chunk, page, pages = window(found, page)
        title = f"🔎 <b>{esc(query)}</b>\n\n"
        title += (
            f"{count_label(found, 'result', 'results')}   ·   Page {page + 1} of {pages}"
            if found
            else "No matching files or batches."
        )
        rows = []
        for kind, entry in chunk:
            ident = entry[COLLECTIONS[kind][1]]
            rows.append(
                [
                    btn(
                        f"{icon(kind, entry)} {short(label(kind, entry))}",
                        f"found:{kind}:{ident}:{token}:{page}",
                    )
                ]
            )
        rows.extend(nav(page, pages, f"results:{token}"))
        rows.extend([[btn("New search", "search")], back("list", "‹ Files")])
        self.show(title, rows)

    def details(self, kind, ident, banner="", return_to=None):
        owner = owner_for(kind, ident)
        self.authorize(owner)
        collection, field, _ = COLLECTIONS[kind]
        records = read(f"{collection}:{owner}")
        entry = find_entry(records, kind, ident)
        page = next(i for i, item in enumerate(reversed(records)) if item[field] == ident) // 6
        link = share_link(kind, ident)
        name = esc(short(label(kind, entry), 130))
        text = (f"<b>{esc(banner)}</b>\n\n" if banner else "") + f"{icon(kind, entry)} <b>{name}</b>\n"
        if kind == "f":
            size = "Text note" if entry.get("type") == "text" else format_size(entry.get("file_size"))
            text += f"{size}   ·   "
            note = entry.get("content") or entry.get("caption")
            if note:
                text += f"<code>{esc(ident)}</code>\n{esc(short(note, 200))}\n"
            else:
                text += f"<code>{esc(ident)}</code>\n"
        else:
            text += f"{count_label(entry['files'], 'file', 'files')}   ·   <code>{esc(ident)}</code>\n"
        views = entry.get("view_count", 0)
        limit = entry.get("view_limit") or "∞"
        expiry = date_label(entry["expires_at"]) + " UTC" if entry.get("expires_at") else "Never"
        status = "Expired" if expired(entry) else "Limit reached" if limited(entry) else "Active"
        text += (
            f"\n<b>{status}</b>   ·   {views} / {limit} views\nExpires   {expiry}\n\n<code>{esc(link)}</code>"
        )
        key = f"{kind}:{ident}"
        rows = [share_row(link)]
        if owner == self.uid:
            if kind == "f":
                rows.append([btn("＋ Add to batch", f"choose:{ident}:0")])
            else:
                rows.append(
                    [btn("Edit files", f"editbatch:{ident}:"), btn("Contents", f"contents:{ident}:0")]
                )
        rows.append([btn("⏱ Expiry", f"expiry:{key}"), btn("👁 View limit", f"views:{key}")])
        if self.admin:
            rows.append([btn("View history", f"history:{key}:0")])
        if owner == self.uid:
            rows.append([btn("Delete file" if kind == "f" else "Delete batch", f"ask:{key}")])
        rows.append(
            back(return_to, "‹ Results")
            if return_to
            else back(f"library:{kind}:{owner}:{page}", "‹ Files" if kind == "f" else "‹ Batches")
        )
        self.show(text, rows)

    def settings(self, mode, kind, ident, value=None):
        owner, entry = lookup(kind, ident)
        self.authorize(owner)
        is_time = mode == "expiry"
        key = f"{kind}:{ident}"
        if value is not None:
            if is_time:
                setting = None if value == "remove" else (now() + parse_duration(value)).isoformat()
                update = {"expires_at": setting}
                banner = "Expiry updated" if setting else "Expiry removed"
            else:
                setting = None if value == "remove" else number(value)
                if setting == 0:
                    raise Notice("Use at least one view or remove the limit.")
                update = {"view_limit": setting}
                banner = "View limit updated" if setting else "View limit removed"
            update_entry(kind, owner, ident, lambda item: item.update(update))
            return self.details(kind, ident, banner)
        if is_time:
            title = "⏱ Link expiry"
            choices = (("30 min", "30m"), ("2 hours", "2h"), ("1 day", "1d"), ("7 days", "7d"))
            desc = "Choose how long this link will stay active, starting now."
            remove = "Remove expiry"
        else:
            title = "👁 View limit"
            choices = (("1 view", "1"), ("5 views", "5"), ("10 views", "10"), ("25 views", "25"))
            desc = f"This link has {entry.get('view_count', 0)} views. The total limit includes past views."
            remove = "Unlimited views"
        buttons = [btn(name, f"{mode}:{key}:{preset}") for name, preset in choices]
        self.show(
            f"<b>{title}</b>\n{esc(short(label(kind, entry), 64))}\n\n{desc}",
            [buttons[:2], buttons[2:], [btn(remove, f"{mode}:{key}:remove")], back(f"open:{key}")],
        )

    def confirm_delete(self, kind, ident=""):
        if kind == "all":
            entries = read(f"files:{self.uid}")
            if not entries:
                return self.library("f")
            ids = [f["unique_id"] for f in entries]
            title = f"Delete all {len(ids)} saved files?"
            desc = "Their share links will stop working. Batches will no longer deliver these files."
        else:
            owner, item = lookup(kind, ident)
            self.authorize(owner, owner_only=True)
            ids = [ident]
            title = "Delete this file?" if kind == "f" else "Delete this batch?"
            desc = esc(short(label(kind, item), 90)) + "\n\n"
            desc += (
                "Its link will stop working, including in batches."
                if kind == "f"
                else "Only the batch link will stop working. Your files will stay in the vault."
            )
        confirm = ticket(self.uid, "delete", {"kind": kind, "ids": ids})
        self.show(
            f"<b>{title}</b>\n\n{desc}\n\nYou can’t undo this action.",
            [[btn("Cancel", f"discard:{confirm}", "primary")], [btn("Confirm deletion", confirm, "danger")]],
        )

    def discard(self, purpose, token):
        if purpose == "broadcast":
            self.require_admin()
        action = get_ticket(self.uid, purpose, token)
        if purpose == "broadcast":
            return self.admin_panel()
        if action["kind"] == "all":
            return self.library("f")
        return self.details(action["kind"], action["ids"][0])

    def delete_confirmed(self, token):
        action = get_ticket(self.uid, "delete", token)
        clear = action["kind"] == "all"
        kind = "f" if clear else action["kind"]
        ids = set(action["ids"])
        collection, field, _ = COLLECTIONS[kind]
        key, idx = f"{collection}:{self.uid}", f"{collection}_index"

        def remove(state):
            entries, index = state[key], state[idx]
            current = {item[field] for item in entries}
            if (clear and ids != current) or not ids.issubset(current):
                raise Notice("Your list changed. Review it and confirm again.")
            if any(str(index.get(i, self.uid)) != self.uid for i in ids):
                raise Notice("Couldn’t verify ownership. No files were removed.")
            state[key] = [item for item in entries if item[field] not in ids]
            for ident in ids:
                index.pop(ident, None)

        change({key: list, idx: dict}, remove)
        text = (
            "Batch deleted. Your files are safe."
            if kind == "b"
            else ("File deleted." if len(ids) == 1 else f"{len(ids)} files deleted.")
        )
        self.show(text, [back("list" if kind == "f" else "mybatch", "View list")])

    # --------------------------- Batch builder --------------------------------
    def draft_schema(self):
        return {
            f"pick:{self.uid}": list,
            f"batch_target:{self.uid}": str,
            f"batch_custom_name:{self.uid}": str,
            f"awaiting_batch_name:{self.uid}": str,
            f"picker_session:{self.uid}": str,
        }

    def reset_draft(self, state):
        for key, kind in self.draft_schema().items():
            state[key] = kind()

    def name_menu(self, seed=""):
        if not read(f"files:{self.uid}"):
            return self.show(
                "<b>Start with a file</b>\n\nSend your first file here, then choose Add to batch.",
                [back("upload", "How to save")],
            )
        self.show(
            "📦 <b>New batch</b>\n\nUse the next batch number or choose a name.",
            [
                [btn("Use default name", f"begin:default:{seed}", "primary")],
                [btn("Choose a name", f"begin:custom:{seed}")],
                back(f"choose:{seed}:0"),
            ],
        )

    def begin_batch(self, mode, seed="", target="new"):
        if mode not in ("default", "custom", "edit"):
            raise Notice("Choose a batch from your list.")
        session = generate_id()
        schema = self.draft_schema()
        pick, batch, name, waiting, token = schema
        fk, bk = f"files:{self.uid}", f"batches:{self.uid}"

        def begin(state):
            owned = {item["unique_id"] for item in state[fk]}
            if not owned:
                raise Notice("Send a file before building a batch.")
            selected = []
            if mode == "edit":
                entry = find_entry(state[bk], "b", target)
                selected = [i for i in entry["files"] if i in owned]
            if seed:
                if seed not in owned:
                    raise Notice("This file is no longer in your vault.")
                if seed not in selected:
                    selected.append(seed)
            state[pick] = selected
            state[batch] = target
            state[name] = ""
            state[waiting] = session if mode == "custom" else ""
            state[token] = session

        change({**schema, fk: list, bk: list}, begin)
        if mode == "custom":
            return self.show(
                "✏️ <b>Name your batch</b>\n\nSend a name up to 60 characters long. "
                "Use /cancel to discard this draft.",
                [[btn("Cancel", f"draft:{session}:cancel:0")]],
            )
        self.picker(session)

    def accept_name(self, text, expected):
        schema = self.draft_schema()
        _, _, name, waiting, token = schema
        text = " ".join(text.split())
        if not 1 <= len(text) <= 60:
            return self.show("Please send a name between 1 and 60 characters, or use /cancel.", [back()])

        def accept(state):
            if state[waiting] != expected:
                raise Notice("The draft has changed. Open Batches to continue.")
            state[waiting] = ""
            state[name] = text
            return state[token]

        self.picker(change(schema, accept))

    def picker(self, session="", action="page", page=0, item=""):
        schema = self.draft_schema()
        pick, batch, name, waiting, token = schema
        fk, bk = f"files:{self.uid}", f"batches:{self.uid}"
        if action not in ("page", "toggle", "all", "none", "save", "cancel"):
            raise Notice("Open the batch picker again.")
        saving = action == "save"
        keys = {**schema, fk: list, bk: list}
        if saving:
            keys["batches_index"] = dict

        def edit(state):
            if state[token] != session or not state[batch]:
                raise Notice("This picker is out of date. Use the most recent one or open /batch.")
            if action == "cancel":
                self.reset_draft(state)
                return None
            if state[waiting]:
                raise Notice("Send a name first or use /cancel.")
            files = state[fk]
            owned = {f["unique_id"] for f in files}
            selected = list(dict.fromkeys(i for i in state[pick] if i in owned))
            target = state[batch]
            existing = find_entry(state[bk], "b", target) if target != "new" else None
            title = label("b", existing) if existing else state[name] or f"Batch {len(state[bk]) + 1}"
            if action == "all":
                selected = [f["unique_id"] for f in files]
            elif action == "none":
                selected = []
            elif action == "toggle":
                if item not in owned:
                    raise Notice("This file is no longer in your vault.")
                if item in selected:
                    selected.remove(item)
                else:
                    selected.append(item)
            state[pick] = selected
            if saving and selected:
                index = state["batches_index"]
                if existing:
                    self.authorize(index.get(target, self.uid), owner_only=True)
                    existing["files"] = selected
                else:
                    target = new_id(index)
                    state[bk].append(
                        {"batch_id": target, "name": title, "files": selected, "created": now().isoformat()}
                    )
                index[target] = self.uid
                self.reset_draft(state)
            return files, set(selected), target, title, existing is not None

        result = change(keys, edit)
        if action == "cancel":
            return self.library("b")
        files, selected, target, title, editing = result
        if saving and selected:
            return self.details("b", target, "✓ Batch updated" if editing else "✓ Batch created")
        chunk, page, pages = window(files[::-1], page)
        data = f"draft:{session}"
        rows = []
        for entry in chunk:
            ident = entry["unique_id"]
            mark = "✅" if ident in selected else "▫️"
            rows.append([btn(f"{mark} {short(label('f', entry), 26)}", f"{data}:toggle:{page}:{ident}")])
        rows.extend(nav(page, pages, f"{data}:page"))
        rows.append([btn("Select all", f"{data}:all:{page}"), btn("Clear picks", f"{data}:none:{page}")])
        button = "Save changes" if editing else "Create batch"
        rows.append([btn(f"✓ {button} ({len(selected)})", f"{data}:save:{page}", "success")])
        rows.append([btn("Cancel", f"{data}:cancel:{page}")])
        hint = "Select at least one file to save." if saving else "Tap a file to select or deselect it."
        self.show(
            f"📦 <b>{esc(short(title, 60))}</b>\n\n"
            f"Selected <b>{len(selected)} of {len(files)}</b>   ·   Page {page + 1} of {pages}\n{hint}",
            rows,
        )

    def contents(self, ident, page):
        owner, entry = lookup("b", ident)
        self.authorize(owner)
        files = {f["unique_id"]: f for f in read(f"files:{owner}")}
        chunk, page, pages = window(entry["files"], page, 10)
        lines = [f"<b>{esc(short(label('b', entry), 60))}</b>   ·   {page + 1}/{pages}\n"]
        for i, uid in enumerate(chunk, start=page * 10 + 1):
            title = short(label("f", files[uid]), 70) if uid in files else "Unavailable file"
            lines.append(f"{i}. {esc(title)}")
        self.show("\n".join(lines), nav(page, pages, f"contents:{ident}") + [back(f"open:b:{ident}")])

    # --------------------------- Shared links ---------------------------------
    def receive(self, payload):
        kind, ident = ("b", payload[6:]) if payload.startswith("batch_") else ("f", payload)
        owner = owner_for(kind, ident)
        entry, view = reserve_view(kind, owner, ident, self.user_id)
        if kind == "f":
            result = deliver_file(self.chat_id, entry)
            if not result.get("ok"):
                if not result.get("uncertain") and not result.get("partial"):
                    refund_view(kind, owner, ident, view)
                raise Notice("Telegram couldn’t finish delivering this file. Try again in a moment.")
            if self.edit is not None:
                self.show("✓ Access verified. Your file is in this chat.", [back()])
            return
        self.deliver_batch(
            owner,
            entry,
            {"id": ident, "ids": entry["files"], "view": view, "sent": 0, "skipped": 0, "uncertain": False},
        )

    def resume_delivery(self, token):
        progress = get_ticket(self.uid, "more", token)
        owner, entry = lookup("b", progress["id"])
        if expired(entry) or progress["view"] not in entry.get("viewers", []):
            raise Notice("This delivery has expired. Open the original link to start again.")
        self.deliver_batch(owner, entry, progress)

    def deliver_batch(self, owner, entry, progress):
        # Load the owner's files once, not two Redis reads per file. Continue
        # large deliveries on a new webhook without spending another view.
        files = {f["unique_id"]: f for f in read(f"files:{owner}")}
        valid = set(entry["files"]) & files.keys()
        ids = [uid for uid in progress["ids"] if uid in valid]
        progress["skipped"] += len(progress["ids"]) - len(ids)
        title = esc(short(label("b", entry), 70))
        started = time.monotonic()
        pos = 0
        wait = 0
        while pos < len(ids) and pos < 20 and time.monotonic() - started < 12:
            group = [files[ids[pos]]]
            family = album_kind(group[0])
            if family:
                for uid in ids[pos + 1 : min(pos + 10, 20)]:
                    if album_kind(files[uid]) != family:
                        break
                    group.append(files[uid])
            for result in send_group(self.chat_id, group):
                if result.get("error_code") == 429:
                    wait = (result.get("parameters") or {}).get("retry_after", 5)
                    break
                if result.get("ok"):
                    progress["sent"] += 1
                else:
                    progress["skipped"] += 1
                    progress["uncertain"] |= bool(result.get("uncertain") or result.get("partial"))
                pos += 1
            if wait:
                break
        progress["ids"] = ids[pos:]
        text = f"📦 <b>{title}</b>\n\nDelivered   <b>{progress['sent']}</b>"
        if progress["skipped"]:
            text += f"\nUnavailable or unconfirmed   {progress['skipped']}"
        rows = []
        if progress["ids"]:
            next_step = ticket(self.uid, "more", progress, ttl=1800)
            text += f"\nRemaining   {len(progress['ids'])}\n\nContinue within 30 minutes."
            if wait:
                text += f" Telegram asked us to wait {wait} seconds."
            rows.append([btn("Continue delivery", next_step, "primary")])
        elif not progress["sent"] and not progress["uncertain"]:
            refund_view("b", owner, progress["id"], progress["view"])
            text += "\n\nNo files were delivered. This didn’t use a view."
        if self.edit is not None:
            self.show("✓ See the latest delivery below.", [back()])
            self.edit = None
        self.show(text + f"\n\nPowered by {DEVELOPER}", rows + [back()])

    # ----------------------------- Admin --------------------------------------
    def admin_panel(self):
        self.require_admin()
        _, data = snapshot({"all_users": dict, "files_index": dict, "batches_index": dict})
        users = data["all_users"]
        uploaders = sum(bool(u.get("upload_count")) for u in users.values())
        premium = sum(is_premium(uid) for uid in users if uid.isdigit())
        self.show(
            f"⚙ <b>SeongEra Admin</b>\n\n"
            f"Users   <b>{len(users):,}</b>\nUploaders   <b>{uploaders:,}</b>\nPremium   <b>{premium:,}</b>\n\n"
            f"Files   <b>{len(data['files_index']):,}</b>\nBatches   <b>{len(data['batches_index']):,}</b>",
            [
                [btn("Recent users", "users:0", "primary")],
                [btn("Commands", "adminhelp"), btn("Refresh", "admin")],
                back(),
            ],
        )

    def users(self, page):
        self.require_admin()
        users = sorted(
            read("all_users", dict).items(), key=lambda pair: pair[1].get("last_seen") or "", reverse=True
        )
        chunk, page, pages = window(users, page)
        rows = []
        for uid, u in chunk:
            name = "@" + u["username"] if u.get("username") else u.get("first_name") or "User"
            rows.append([btn(f"{short(name, 16)} · {uid}", f"user:{uid}:{page}")])
        self.show(
            f"👥 <b>Recent users</b>   ·   {len(users)}\n\nMost recent first   ·   {page + 1}/{pages}",
            rows + nav(page, pages, "users") + [back("admin", "‹ Admin")],
        )

    def profile(self, uid, page=0):
        self.require_admin()
        user = read("all_users", dict).get(uid, {})
        username = f"@{esc(user['username'])}" if user.get("username") else ""
        self.show(
            f"<b>{esc(user.get('first_name') or 'User')}</b>  {username}\n<code>{esc(uid)}</code>\n\n"
            f"Messages   {user.get('message_count', 0)}\nUploads   {user.get('upload_count', 0)}\n"
            f"First seen   {date_label(user.get('first_seen'))}\nLast seen   {date_label(user.get('last_seen'))} UTC",
            [
                [btn("Files", f"library:f:{uid}:0"), btn("Batches", f"library:b:{uid}:0")],
                back(f"users:{page}", "‹ Users"),
            ],
        )

    def history(self, kind, ident, page=0):
        self.require_admin()
        _, entry = lookup(kind, ident)
        views = entry.get("viewers", [])
        chunk, page, pages = window(views[::-1], page, 12)
        lines = [f"👁 <b>View history</b>   ·   {len(views)}\n{esc(short(label(kind, entry), 64))}\n"]
        for v in chunk:
            lines.append(f"<code>{esc(v['user_id'])}</code>   ·   {date_label(v['viewed_at'])} UTC")
        if not views:
            lines.append("No views yet.")
        key = f"{kind}:{ident}"
        self.show("\n".join(lines), nav(page, pages, f"history:{key}") + [back(f"open:{key}")])

    def admin_help(self):
        self.require_admin()
        self.show(
            "<b>Admin commands</b>\n\n"
            "<code>/adminfiles USER_ID</code>\n<code>/adminbatches USER_ID</code>\n\n"
            "<code>/setexpiry ID 2h</code>\n<code>/removeexpiry ID</code>\n"
            "<code>/setviews ID 5</code>\n<code>/removeviews ID</code>\n<code>/linkviewers ID</code>\n\n"
            "<code>/newtext Message</code> · Create a note link\n"
            "<code>/broadcast Message</code> · Review before sending\n\n"
            "Use a file or batch ID from its detail screen. Durations accept m, h or d.",
            [back("admin", "‹ Admin")],
        )

    def preview_broadcast(self, text):
        self.require_admin()
        if not text or utf16_len(text) > 4000:
            raise Notice("Use /broadcast followed by up to 4,000 characters.")
        users = list(read("all_users", dict))
        if not users:
            raise Notice("No recipients yet.")
        data = {"text": text, "users": users, "sent": 0, "failed": 0}
        action = ticket(self.uid, "broadcast", data)
        self.show(
            f"📣 <b>Broadcast preview</b>   ·   {len(users)} recipients\n\n📣 SeongEra Community\n\n{esc(text)}",
            [[btn("Cancel", f"discard:{action}")], [btn("Confirm send", action, "primary")]],
        )

    def broadcast(self, token):
        self.require_admin()
        job = get_ticket(self.uid, "broadcast", token)
        started = time.monotonic()
        processed = 0
        for target in job["users"]:
            if time.monotonic() - started > 12 or processed == 25:
                break
            result = send_message(
                int(target), f"📣 SeongEra Community\n\n{job['text']}", parse_mode=None, timeout=5
            )
            if result.get("error_code") == 429:
                break
            job["sent" if result.get("ok") else "failed"] += 1
            processed += 1
        job["users"] = job["users"][processed:]
        rows = []
        if job["users"]:
            next_step = ticket(self.uid, "broadcast", job, ttl=1800)
            rows.append([btn("Continue sending", next_step, "primary")])
        self.show(
            f"<b>Broadcast report</b>\n\nDelivered   {job['sent']}\nFailed   {job['failed']}\n"
            f"Remaining   {len(job['users'])}",
            rows + [back("admin", "‹ Admin")],
        )

    # ------------------------------ Routing -----------------------------------
    def action(self, data):
        if not isinstance(data, str) or not 1 <= len(data.encode()) <= 64:
            raise Notice("That button has expired. Reopen the menu.")
        data = normalize_action(data)
        match data.split(":"):
            case ["home"]:
                self.stop_naming()
                self.home()
            case ["list"]:
                self.library("f")
            case ["search"]:
                self.search()
            case ["results", token, page]:
                self.search(token=token, page=number(page))
            case ["found", kind, ident, token, page] if valid_id(token):
                self.details(kind, ident, return_to=f"results:{token}:{number(page)}")
            case ["mybatch"]:
                self.library("b")
            case ["batch"]:
                self.library("b", choose=True)
            case ["choose", seed, page]:
                self.library("b", number(page), choose=True, seed=seed)
            case ["library", kind, owner, page] if kind in COLLECTIONS:
                if owner:
                    number(owner, 10**18)
                self.library(kind, number(page), owner)
            case ["open", kind, ident]:
                self.details(kind, ident)
            case ["expiry" | "views" as mode, kind, ident]:
                self.settings(mode, kind, ident)
            case ["expiry" | "views" as mode, kind, ident, value]:
                self.settings(mode, kind, ident, value)
            case ["manage"]:
                self.show(
                    "<b>Manage files</b>\n\nTap a file in My files to remove just that item.",
                    [[btn("Review deleting all files", "clearall_ask")], back("list", "‹ Files")],
                )
            case ["clearall_ask" | "clearall_yes"]:
                # Confirmation prompts sent by older releases must be reviewed afresh.
                self.confirm_delete("all")
            case ["clearall_no"]:
                self.library("f")
            case ["ask", kind, ident]:
                self.confirm_delete(kind, ident)
            case ["delete", token]:
                self.delete_confirmed(token)
            case ["discard", "broadcast" | "delete" as purpose, token]:
                self.discard(purpose, token)
            case ["newbatch"]:
                self.name_menu()
            case ["new", seed]:
                self.name_menu(seed)
            case ["begin", "custom" | "default" as mode, seed]:
                self.begin_batch(mode, seed)
            case ["editbatch", ident, seed]:
                self.begin_batch("edit", seed, ident)
            case ["draft", session, action, page]:
                self.picker(session, action, number(page))
            case ["draft", session, "toggle", page, ident]:
                self.picker(session, "toggle", number(page), ident)
            case ["contents", ident, page]:
                self.contents(ident, number(page))
            case ["more", token]:
                self.resume_delivery(token)
            case ["help" | "community" | "stats" | "upload" as name]:
                self.info(name)
            case ["admin"]:
                self.admin_panel()
            case ["adminhelp"]:
                self.admin_help()
            case ["users", page]:
                self.users(number(page))
            case ["user", uid, *page] if len(page) <= 1:
                number(uid, 10**18)
                self.profile(uid, number(page[0]) if page else 0)
            case ["history", kind, ident, page]:
                self.history(kind, ident, number(page))
            case ["broadcast", token]:
                self.broadcast(token)
            case ["noop"]:
                return
            case _:
                raise Notice("This button is no longer available. Open the latest menu.")

    def stop_naming(self):
        key = f"awaiting_batch_name:{self.uid}"
        if redis_get(key):
            change(self.draft_schema(), self.reset_draft)

    def pending(self, args=None):
        key = f"pending_start:{self.uid}"
        if args:
            redis_set(key, encode(args[:1]), ttl=3600)
            return

        def pop(state):
            pending = state[key]
            state[key] = []
            return pending

        return change({key: list}, pop)

    def command(self, name, body):
        args = body.split()
        if name in ("start", "menu", "home", "cancel"):
            if name == "cancel":
                change(self.draft_schema(), self.reset_draft)
            else:
                self.stop_naming()
            if name == "start":
                self.pending()  # An explicit start supersedes an older join prompt.
                if args:
                    return self.receive(args[0])
            return self.home()
        if name in ("help", "upload", "list", "batch", "mybatch", "stats", "community", "admin"):
            return self.action(name)
        if name == "search":
            return self.search(body)
        if name == "clear":
            return self.confirm_delete("all")
        if name in ("link", "delete"):
            if not args:
                raise Notice(f"Use /{name} followed by the file ID shown in My files.")
            if name == "delete":
                return self.confirm_delete("f", args[0])
            kind, ident = resolve_id(args[0])
            return self.details(kind, ident)
        if name in (
            "adminfiles",
            "adminbatches",
            "newtext",
            "broadcast",
            "setexpiry",
            "removeexpiry",
            "setviews",
            "removeviews",
            "linkviewers",
        ):
            self.require_admin()
            if name in ("adminfiles", "adminbatches"):
                if not args or not re.fullmatch(r"[0-9]{1,18}", args[0]):
                    raise Notice(f"Use /{name} followed by a numeric user ID.")
                return self.library("f" if name == "adminfiles" else "b", owner=args[0])
            if name == "newtext":
                if not body:
                    raise Notice("Use /newtext followed by the note you want to share.")
                entry = {
                    "type": "text",
                    "content": body,
                    "file_name": short(body, 30),
                    "file_size": 0,
                    "caption": "",
                    "timestamp": now().isoformat(),
                }
                return self.details("f", save_file(self.uid, entry), "✓ Note saved")
            if name == "broadcast":
                return self.preview_broadcast(body)
            if not args or (name.startswith("set") and len(args) < 2):
                return self.admin_help()
            kind, ident = resolve_id(args[0])
            if name == "linkviewers":
                return self.history(kind, ident)
            value = "remove" if name.startswith("remove") else args[1]
            return self.settings("expiry" if name.endswith("expiry") else "views", kind, ident, value)
        return self.info("help")

    def handle_message(self, message):
        text = (message.get("text") or "").strip()
        command, body = "", ""
        if text.startswith("/"):
            parts = text.split(maxsplit=1)
            command, _, mention = parts[0][1:].lower().partition("@")
            if mention and mention != get_me_username().lower():
                return
            body = parts[1] if len(parts) > 1 else ""
        media = any(message.get(kind) for kind in MEDIA)
        if self.chat_id != self.user_id:
            # Never expose a person's saved links, admin data or vault controls
            # in a shared chat. Preserve the requested start payload in private.
            if command or (media and (message.get("forward_origin") or message.get("forward_from"))):
                self.private_link(body if command == "start" else "")
            return
        missing = missing_joins(self.user_id)
        record_user_activity(message["from"], is_upload=bool(media and not missing))
        if missing:
            if command == "start":
                self.pending(body.split())
            return self.join_screen(missing)
        if command:
            return self.command(command, body)
        if media:
            ident = save_file(self.uid, file_from_message(message))
            return self.details("f", ident, "✓ File saved")
        if text:
            reply = message.get("reply_to_message") or {}
            if reply.get("text") == SEARCH_PROMPT and (reply.get("from") or {}).get("is_bot"):
                return self.search(text)
            waiting = redis_get(f"awaiting_batch_name:{self.uid}")
            if waiting:
                return self.accept_name(text, waiting)
            return self.home()
        if any(k in message for k in ("sticker", "animation", "video_note", "contact", "location")):
            return self.info("upload")

    def private_link(self, payload=""):
        if not re.fullmatch("[A-Za-z0-9_-]{1,64}", payload):
            payload = ""
        link = f"https://t.me/{get_me_username()}" + (f"?start={payload}" if payload else "")
        self.show(
            "<b>SeongEra File Vault</b>\n\nOpen the bot privately to manage your files.",
            [[url_btn("Open vault ↗", link)]],
        )

    def handle_callback(self, data):
        if self.chat_id != self.user_id:
            return self.private_link()
        if data == "noop":
            return
        missing = missing_joins(self.user_id)
        if missing:
            return self.join_screen(missing)
        if data == "checkjoin":
            args = self.pending()
            return self.receive(args[0]) if args else self.home()
        return self.action(data)


def normalize_action(data):
    """Recognize keyboards already in Telegram, including IDs with '_' or '-'."""
    if ":" in data:
        return data
    aliases = {
        "newbatch_default": "begin:default:",
        "newbatch_custom": "begin:custom:",
        "batchselectall": "draft::all:0",
        "batchclearsel": "draft::none:0",
        "finishbatch": "draft::save:0",
        "cancelbatch": "draft::cancel:0",
    }
    if data in aliases:
        return aliases[data]
    prefix, sep, rest = data.partition("_")
    if not sep:
        return data
    actions = {
        "listpage": "library:f::{}",
        "filemenu": "open:f:{}",
        "fileexp": "expiry:f:{}",
        "fileviews": "views:f:{}",
        "filedel": "ask:f:{}",
        "copy": "open:f:{}",
        "addbatch": "choose:{}:0",
        "editbatch": "editbatch:{}:",
        "delbatch": "ask:b:{}",
        "pick": "draft::toggle:0:{}",
        "adminview": "library:f:{}:0",
    }
    if prefix in actions:
        return actions[prefix].format(rest)
    if prefix in ("setexp", "setviews"):
        ident, _, value = rest.rpartition("_")
        mode = "expiry" if prefix == "setexp" else "views"
        return f"{mode}:f:{ident}:{value}"
    return data


def dispatch(update):
    callback = update.get("callback_query") or {}
    if not isinstance(callback, dict):
        return
    message = callback.get("message") if callback else update.get("message")
    if not isinstance(message, dict):
        jr = update.get("chat_join_request")
        if isinstance(jr, dict) and all(
            isinstance(jr.get(k), dict) and jr[k].get("id") for k in ("chat", "from")
        ):
            handle_join_request(jr)
        return
    sender = (callback or message).get("from") or {}
    chat = message.get("chat") or {}
    if not all(isinstance(obj, dict) and isinstance(obj.get("id"), int) for obj in (sender, chat)):
        return
    if sender.get("is_bot"):
        return
    vault = Vault(chat["id"], sender["id"], message.get("message_id") if callback else None)
    try:
        if callback:
            vault.handle_callback(callback.get("data", ""))
        else:
            vault.handle_message(message)
    except Notice as exc:
        vault.notice(str(exc))
    except StorageError:
        app.logger.warning("Storage operation failed. No record contents logged.")
        send_message(
            vault.chat_id,
            "Storage is temporarily unavailable. Please reopen /start and check your vault before retrying.",
            parse_mode=None,
        )
    except (TypeError, KeyError, ValueError, IndexError, AttributeError, OverflowError) as exc:
        if app.testing:
            raise
        app.logger.warning("Invalid update or stored record (%s)", type(exc).__name__)
        send_message(
            vault.chat_id, "I couldn’t open that item. Try /start or choose another item.", parse_mode=None
        )


@app.route("/api/index", methods=["POST"])
def webhook():
    # Optional for existing deployments. Only set this alongside Telegram's
    # matching setWebhook secret_token. No configuration change is required.
    if WEBHOOK_SECRET and not hmac.compare_digest(
        request.headers.get("X-Telegram-Bot-Api-Secret-Token", "").encode(), WEBHOOK_SECRET.encode()
    ):
        return jsonify(ok=False), 403
    update = request.get_json(force=True, silent=True)
    if not isinstance(update, dict):
        return jsonify(ok=True)
    callback = update.get("callback_query")
    if isinstance(callback, dict) and callback.get("id"):
        # Acknowledge before any membership checks or storage round trips.
        answer_callback(callback["id"], "Checking access…" if callback.get("data") == "checkjoin" else None)
    if not any(isinstance(update.get(k), dict) for k in ("message", "callback_query", "chat_join_request")):
        return jsonify(ok=True)
    try:
        if not is_duplicate_update(update.get("update_id")):
            dispatch(update)
    except StorageError:
        app.logger.warning("Could not record Telegram update")
        return jsonify(ok=False), 503
    return jsonify(ok=True)


@app.route("/api/index", methods=["GET"])
def health():
    return jsonify(status="Bot is alive", developer=DEVELOPER)
