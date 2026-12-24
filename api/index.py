"""SeongEra File Vault. Flask webhook for Vercel, using the existing Upstash keys."""

import base64
import hmac
import html
import json
import os
import random
import re
import secrets
import time
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import requests
from flask import Flask, g, has_app_context, jsonify, request

app = Flask(__name__)

# ==================== CONFIG (set these as Vercel Environment Variables) ====================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
# The deployed DEVELOPER value can still contain the previous public handle.
DEVELOPER = "@SeongEra"
WEBHOOK_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")

# Comma separated numeric Telegram user IDs allowed to use /admin.
# Your ID is included by default; add more via the ADMIN_USERS env var.
ADMIN_USERS = [8932695749] + [
    int(x) for x in os.environ.get("ADMIN_USERS", "").split(",") if x.strip().isdigit()
]

UPSTASH_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
UPSTASH_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")

TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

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
        # A recorded request by this user satisfies this channel's referral
        # step. The other two destinations still require active membership.
        "referral_request_only": True,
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


def record_user_activity(user, is_upload=False, invite_code=None):
    uid = str(user["id"])
    stamp = now().isoformat()
    schema = {"all_users": dict}
    if invite_code:
        schema[claim_key(uid)] = dict

    def record(state):
        first_visit = uid not in state["all_users"]
        entry = state["all_users"].setdefault(uid, {"id": uid, "first_seen": stamp})
        entry.update(username=user.get("username"), first_name=user.get("first_name"), last_seen=stamp)
        entry["message_count"] = entry.get("message_count", 0) + 1
        entry["upload_count"] = entry.get("upload_count", 0) + int(is_upload)
        if invite_code:
            # Bind a first visit once, in the same commit as registration.
            # Joining the chats can take longer and earns no credit here.
            claim = state[claim_key(uid)]
            if first_visit and not claim:
                claim["code"] = invite_code
            return claim

    return change(schema, record)


def handle_join_request(jr):
    """Record Telegram's requester ID, never the temporary private chat ID."""
    chat_id, uid = jr["chat"]["id"], jr["from"]["id"]
    if jr["from"].get("is_bot") or type(uid) is not int or uid <= 0:
        return
    chat = next((c for c in REQUIRED_CHATS if c["chat_id"] == chat_id and c["request_based"]), None)
    if not chat:
        return
    # Guard bots receive a time-sensitive query. Queue it for a human admin.
    # Ordinary join requests have no query_id and stay pending on Telegram.
    if jr.get("query_id"):
        tg(
            "answerChatJoinRequestQuery",
            {"chat_join_request_query_id": jr["query_id"], "result": "queue"},
            timeout=3,
        )
    key = f"join_requests:{chat_id}"

    def add(state):
        if uid not in state[key] and str(uid) not in state[key]:
            state[key].append(uid)

    change({key: list}, add)
    if chat.get("referral_request_only"):
        # If the channel request was the final step, credit the invite now.
        # No message is sent into the channel or to the requester.
        claim = read(claim_key(uid), dict)
        code = claim.get("code")
        if code and not claim.get("credited_at"):
            invite = read(invite_key(code), dict)
            if invite:
                # The file might have expired, been removed or had its goal
                # disabled. Keep the request regardless of referral status.
                with suppress(Notice):
                    verify_referral(uid, code, invite)


# ==================== HELPERS ====================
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


def esc(s):
    """Escape user/file-controlled text before dropping it into an HTML
    parse_mode message. Filenames or IDs containing <, >, or & would
    otherwise break the message the same way stray underscores broke
    Markdown mode."""
    return html.escape(str(s), quote=False)


_SERIF_ITALIC = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
    "𝐴𝐵𝐶𝐷𝐸𝐹𝐺𝐻𝐼𝐽𝐾𝐿𝑀𝑁𝑂𝑃𝑄𝑅𝑆𝑇𝑈𝑉𝑊𝑋𝑌𝑍𝑎𝑏𝑐𝑑𝑒𝑓𝑔ℎ𝑖𝑗𝑘𝑙𝑚𝑛𝑜𝑝𝑞𝑟𝑠𝑡𝑢𝑣𝑤𝑥𝑦𝑧",
)


def serif_label(text):
    """Style display labels only. Keep filenames, IDs, captions and URLs literal."""
    return esc(text.translate(_SERIF_ITALIC))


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
        converted = [{k: v for k, v in b.items() if k != "style"} for b in row if "copy_text" not in b]
        if converted:
            result.append(converted)
    return result


def send_message(chat_id, text, *, edit=None, rows=None, parse_mode="HTML", timeout=12, reply_hint=None):
    payload = {"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}}
    if parse_mode:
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
    if rows and result.get("error_code") == 400:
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


def missing_joins(user_id, *, for_referral=False):
    if for_referral and (len(REQUIRED_CHATS) != 3 or len({c["chat_id"] for c in REQUIRED_CHATS}) != 3):
        raise Notice(
            "All three chats must be configured before this invite can be verified. Try /verify later."
        )
    pending = {
        f"join_requests:{ch['chat_id']}": list
        for ch in REQUIRED_CHATS
        if ch["request_based"] and (not for_referral or ch.get("referral_request_only"))
    }
    requests_by_chat = snapshot(pending)[1] if pending else {}
    missing = []
    for chat in REQUIRED_CHATS:
        members = requests_by_chat.get(f"join_requests:{chat['chat_id']}", ())
        if user_id in members or str(user_id) in members:
            continue
        if for_referral and chat.get("referral_request_only"):
            # Membership alone cannot stand in for the required request.
            # Outside referrals, preserve access for already joined members.
            missing.append(chat)
            continue
        result = tg("getChatMember", {"chat_id": chat["chat_id"], "user_id": user_id}, timeout=5)
        status = result.get("result") or {}
        if result.get("ok") is not True or not isinstance(status, dict):
            # A membership lookup failure never grants access.
            missing.append({**chat, "unverified": True})
        elif status.get("status") not in ("member", "administrator", "creator") and not (
            status.get("status") == "restricted" and status.get("is_member") is True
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


# ----------------------- Single-file referrals ------------------------------
REFERRAL_TARGETS = (3, 5, 7, 10)
INVITE_PATTERN = re.compile(r"ref_([A-Za-z0-9_-]{16})")


class ReferralRequired(Exception):
    """A locked visit must never consume a view."""


def referral_target(entry):
    if entry.get("type") == "text" or not entry.get("referral_enabled"):
        return 0
    target = entry.get("referral_goal")
    if target not in REFERRAL_TARGETS:
        raise StorageError("Invalid referral setting")
    return target


def progress_key(uid):
    return f"seongera:ref:progress:{uid}"


def claim_key(uid):
    return f"seongera:ref:claim:{uid}"


def invite_key(code):
    return f"seongera:ref:invite:{code}"


def invite_for(uid, owner, ident):
    """One opaque link per viewer and file. Public links contain no account IDs."""
    code = secrets.token_urlsafe(12)
    progress, link = progress_key(uid), invite_key(code)

    def create(state):
        existing = state[progress].get(ident)
        if existing:
            return existing
        if state[link]:
            raise StorageError("Invite identifier unavailable")
        state[link].update(viewer=uid, owner=owner, file=ident)
        state[progress][ident] = {"code": code, "count": 0}
        return state[progress][ident]

    return change({progress: dict, link: dict}, create)


def verify_referral(user_id, code, invite):
    """Require the configured proof for each of the three destinations."""
    uid = str(user_id)
    viewer, owner, ident = invite["viewer"], invite["owner"], invite["file"]
    if uid in (viewer, owner):
        raise Notice("This account can’t earn a referral on this link.")
    missing = missing_joins(user_id, for_referral=True)
    if missing:
        return missing
    claim, progress, files = claim_key(uid), progress_key(viewer), f"files:{owner}"

    def credit(state):
        receipt = state[claim]
        current = state[progress].get(ident, {})
        if receipt.get("code") != code or current.get("code") != code:
            raise Notice("This invite isn’t linked to your first visit.")
        if receipt.get("credited_at"):
            return
        entry = find_entry(state[files], "f", ident)
        check_access(entry)
        if not referral_target(entry):
            raise Notice("Referrals are off for this file. No credit was added.")
        current["count"] += 1
        receipt["credited_at"] = now().isoformat()

    # A retry, double tap or concurrent verification can commit at most once.
    change({claim: dict, progress: dict, files: list}, credit)
    return []


def reserve_view(kind, owner, ident, user_id):
    # Check and reserve together so two taps cannot both use the final view.
    view = {"user_id": user_id, "viewed_at": now().isoformat()}
    collection = f"{COLLECTIONS[kind][0]}:{owner}"
    schema = {collection: list}
    if kind == "f" and str(user_id) != str(owner):
        schema[progress_key(user_id)] = dict

    def reserve(state):
        entry = find_entry(state[collection], kind, ident)
        check_access(entry)
        if kind == "f" and str(user_id) != str(owner):
            current = state[progress_key(user_id)].get(ident, {})
            if current.get("count", 0) < referral_target(entry):
                raise ReferralRequired
        entry.setdefault("viewers", []).append(view)
        entry["view_count"] = entry.get("view_count", 0) + 1
        return entry

    return change(schema, reserve), view


def refund_view(kind, owner, ident, view):
    def refund(entry):
        if view in entry.get("viewers", []):
            entry["viewers"].remove(view)
            entry["view_count"] = max(0, entry.get("view_count", 0) - 1)

    # The owner may have removed this link during delivery.
    with suppress(Notice):
        update_entry(kind, owner, ident, refund)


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


# ------------------------- Private bot settings -------------------------------
# New settings live in their own key. Missing settings use safe defaults.
OPTIONS_KEY = "seongera:vault:settings:v1"
DEFAULTS = {
    "groups": False,
    "allowed_groups": {},
    "reactions": "big",
    "reaction": "fire",
    "rich": True,
    "joins": True,
    "uploads": True,
    "delivery": True,
}
SWITCHES = {
    "uploads": "File uploads",
    "delivery": "Link delivery",
    "joins": "Join checks",
    "rich": "Rich posts",
    "groups": "Selected groups",
}
REACTIONS = {"fire": "🔥", "heart": "❤", "like": "👍", "party": "🎉", "clap": "👏", "bolt": "⚡"}
SIZES = {"big": "Large", "normal": "Normal", "off": "Off"}


def bot_options():
    opts = {**DEFAULTS, **read(OPTIONS_KEY, dict)}
    if any(type(opts[key]) is not bool for key in SWITCHES) or not isinstance(opts["allowed_groups"], dict):
        raise StorageError("Invalid settings")
    if opts["reactions"] not in SIZES or opts["reaction"] not in REACTIONS:
        raise StorageError("Invalid reaction preference")
    return opts


def is_private(message, callback=None):
    if not isinstance(message, dict):
        return False
    chat = message.get("chat") or {}
    sender = (callback or message).get("from") or {}
    return (
        isinstance(chat, dict)
        and isinstance(sender, dict)
        and chat.get("type", "private") == "private"
        and isinstance(chat.get("id"), int)
        and chat["id"] > 0
        and chat["id"] == sender.get("id")
    )


def group_shortcut(message, update_id):
    """Only a literal /vault@BotName in an opted-in group can produce a reply."""
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    if (
        not isinstance(chat, dict)
        or chat.get("type") not in ("group", "supergroup")
        or not isinstance(chat.get("id"), int)
        or chat["id"] >= 0
        or not isinstance(sender, dict)
        or not sender.get("id")
        or sender.get("is_bot")
    ):
        return
    if any(
        field in message
        for field in (
            *MEDIA,
            "animation",
            "video_note",
            "sticker",
            "caption",
            "media_group_id",
            "forward_origin",
            "forward_date",
            "forward_from",
            "forward_from_chat",
            "forward_sender_name",
            "is_automatic_forward",
            "sender_chat",
            "via_bot",
        )
    ):
        return
    match = re.fullmatch(r"/vault@([a-zA-Z0-9_]{5,32})", (message.get("text") or "").strip(), re.I)
    if not match:
        return
    options = bot_options()
    if not options["groups"] or str(chat["id"]) not in options["allowed_groups"]:
        return
    name = get_me_username()
    if match[1].casefold() != name.casefold() or is_duplicate_update(update_id):
        return
    payload = {
        "chat_id": chat["id"],
        "text": "SeongEra File Vault",
        "disable_notification": True,
        "reply_markup": {
            "inline_keyboard": [[url_btn("Open privately ↗", f"https://t.me/{name}?start=menu")]]
        },
    }
    if message.get("is_topic_message") and message.get("message_thread_id"):
        payload["message_thread_id"] = message["message_thread_id"]
    tg("sendMessage", payload)


def react_to_save(message, options):
    """Best effort only. One standard reaction per private upload or album."""
    if options["reactions"] == "off" or not is_private(message) or not message.get("message_id"):
        return
    chat_id = message["chat"]["id"]
    if message.get("media_group_id"):
        try:
            album = str(message["media_group_id"])[:64]
            if redis_command("SET", f"ui:{chat_id}:react:{album}", "1", "NX", "EX", 600) != "OK":
                return
        except StorageError:
            return
    tg(
        "setMessageReaction",
        {
            "chat_id": chat_id,
            "message_id": message["message_id"],
            "reaction": [{"type": "emoji", "emoji": REACTIONS[options["reaction"]]}],
            "is_big": options["reactions"] == "big",
        },
        timeout=3,
    )


def post_blocks(body):
    """A small authoring syntax. Never treat the author's input as raw HTML."""
    blocks = []
    in_list = False
    for line in body.splitlines():
        line = line.strip()
        if line.startswith(("- ", "* ")):
            if not in_list:
                blocks.append("<ul>")
                in_list = True
            blocks.append(f"<li>{esc(line[2:])}</li>")
            continue
        if in_list:
            blocks.append("</ul>")
            in_list = False
        if line.startswith("## "):
            blocks.append(f"<h3>{esc(line[3:])}</h3>")
        elif line.startswith("> "):
            blocks.append(f"<blockquote><p>{esc(line[2:])}</p></blockquote>")
        elif line:
            blocks.append(f"<p>{esc(line)}</p>")
    if in_list:
        blocks.append("</ul>")
    return "".join(blocks)


def send_post(chat_id, title, body, *, rich, rows=None, link="", timeout=10):
    """Native rich posts with a regular HTML fallback on explicit rejection."""
    title = short(title, 110)
    footer = f"Powered by {DEVELOPER}"
    if rich:
        paragraphs = post_blocks(body)
        url = f'<p><a href="{html.escape(link, quote=True)}">Open in Telegram ↗</a></p>' if link else ""
        document = f"<h2>{esc(title)}</h2>{paragraphs}{url}<hr/><footer>{esc(footer)}</footer>"
        payload = {"chat_id": chat_id, "rich_message": {"html": document}}
        if rows:
            payload["reply_markup"] = {"inline_keyboard": rows}
        result = tg("sendRichMessage", payload, timeout=timeout)
        # A timeout can mean the post was already delivered. Never send twice.
        if result.get("ok") or result.get("error_code") not in (400, 404):
            return result
    text = f"<b>{esc(title)}</b>\n\n{esc(body)}"
    if link:
        text += f"\n\n{esc(link)}"
    return send_message(chat_id, text + f"\n\n<i>{esc(footer)}</i>", rows=rows, timeout=timeout)


PUBLIC_COMMANDS = {
    "start": "Open your file vault",
    "list": "Your files",
    "search": "Find a file or batch",
    "upload": "Save a new file",
    "batch": "Build or edit a batch",
    "mybatch": "Your batches",
    "newbatch": "Start a new batch",
    "editbatch": "Edit a batch",
    "contents": "List files in a batch",
    "addbatch": "Add a file to a batch",
    "share": "Make a shareable post",
    "link": "Open link settings",
    "setexpiry": "Set a time limit",
    "removeexpiry": "Remove the time limit",
    "setviews": "Set a view limit",
    "removeviews": "Remove the view limit",
    "referral": "Set or turn off a file referral goal",
    "progress": "Check your file unlocks",
    "verify": "Check the two memberships and channel request",
    "stats": "Vault statistics",
    "community": "Community links",
    "help": "Commands and tips",
    "cancel": "Cancel your current draft",
}
ADMIN_COMMANDS = {
    "admin": "Admin panel",
    "joinstatus": "Check channel request setup",
    "settings": "Vault settings",
    "groups": "Manage group silence",
    "reactions": "Choose upload reactions",
    "studio": "Post studio",
    "post": "Create a rich post",
    "users": "Recent users",
    "newtext": "Create a text link",
    "broadcast": "Preview an announcement",
    "adminhelp": "All admin commands",
    "syncmenu": "Refresh private command menus",
}
PROMPTS = {
    "newtext": ("Create a note", "Reply with the text to save and share."),
    "post": (
        "Create a post",
        "Reply with a title on line one, then your message. Use these optional line prefixes for rich posts.\n\n## Heading\n- List item\n> Quote\n\nYou’ll see a private preview.",
    ),
    "broadcast": ("Prepare a broadcast", "Reply with the announcement. Review it before sending."),
    "account": ("Find a user", "Reply with a numeric user ID."),
    "lookup": ("Find a link", "Reply with its file or batch ID."),
    "share": ("Share post", "Reply with a file or batch ID from your vault."),
}


class Vault:
    """One Telegram interaction. Button navigation edits the same message."""

    def __init__(self, chat_id, user_id, edit=None):
        self.chat_id = chat_id
        self.user_id = user_id
        self.uid = str(user_id)
        self.edit = edit
        self.admin = is_admin(user_id)
        self.options = bot_options()

    def show(self, text, rows=None):
        result = send_message(self.chat_id, text, edit=self.edit, rows=rows)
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

    def join_screen(self, missing, invite_code=None):
        def action_label(chat):
            if chat.get("referral_request_only"):
                return "Send request"
            if chat["request_based"] and not invite_code:
                return "Request"
            return "Join"

        titles = "\n".join(f"• {esc(c['title'])}" for c in missing)
        if invite_code:
            text = (
                f"👥 <b>Verify your invitation</b>   ·   {3 - len(missing)}/3 complete\n\n"
                f"<b>Remaining steps</b>\n{titles}\n\n"
                "Join the Community and Chat. For the Channel, send a join request from this account. "
                "You don’t need channel approval.\n\nTap <b>Check access</b> or send /verify."
            )
        else:
            text = f"🔐 <b>Unlock your vault</b>\n\n{titles}\n\n"
            text += "Use the buttons below, then tap <b>Check access</b>."
            if any(ch.get("referral_request_only") for ch in missing):
                text += " Your channel request counts immediately. Approval is separate."
        if any(ch.get("unverified") for ch in missing):
            text += "\n\nTelegram couldn’t verify every membership. If you already joined, try again shortly."
        rows = [
            [
                url_btn(
                    action_label(ch) + " · " + ch["title"].split(" | ")[-1],
                    ch["url"],
                )
            ]
            for ch in missing
        ]
        action = f"checkref:{invite_code}" if invite_code else "checkjoin"
        rows.append([btn("✓ Check access", action, "success")])
        if invite_code:
            rows.append(back())
        self.show(text, rows)

    def home(self):
        fk, bk = f"files:{self.uid}", f"batches:{self.uid}"
        _, records = snapshot({fk: list, bk: list, progress_key(self.uid): dict})
        text = (
            "📁  <b>SeongEra File Vault</b>\n"
            f"<b>{count_label(records[fk], 'file', 'files')}</b>    ·    "
            f"<b>{count_label(records[bk], 'batch', 'batches')}</b>\n\n"
        )
        if self.options["uploads"] or self.admin:
            text += "Send a file here for an instant link. Use a batch to share several files together."
        else:
            text += "New uploads are paused. You can still manage your saved files."
        if not self.options["delivery"]:
            text += "\n\nShared link delivery is paused."
        text += f"\n\n<i>Powered by {DEVELOPER}</i>"
        rows = [
            [btn("📁 My files", "list", "primary"), btn("📦 My batches", "mybatch", "primary")],
            [btn("＋ New batch", "newbatch"), btn("↑ Save a file", "upload")],
            [btn("🔎 Search", "search"), btn("📊 Stats", "stats")],
            [btn("Community", "community"), btn("Help & commands", "help")],
        ]
        if records[progress_key(self.uid)]:
            rows.append([btn("🔓 My unlocks", "unlocks:0")])
        if self.admin:
            rows.append([btn("⚙ Admin panel", "admin", "primary")])
        self.show(text, rows)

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
            if not self.options["uploads"] and not self.admin:
                return self.notice("New uploads are temporarily paused. Your existing files are still here.")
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
                "Some links also require verified referrals, in addition to community access.\n\n"
                "<b>Manage files</b>\n/list · Browse files\n/search <code>words</code> · Find an item\n/link <code>ID</code> · Open a saved link\n"
                "/delete <code>ID</code> · Review one deletion\n/clear · Review all files before deleting\n\n"
                "<b>Share a collection</b>\n/batch · Create or edit a batch\n/mybatch · View your batches\n"
                "/newbatch · Start a batch\n/editbatch <code>ID</code> · Edit files\n"
                "/share <code>ID</code> · Make a share post\n/cancel · Discard a draft\n\n"
                "<b>Link controls</b>\n/setexpiry <code>ID 2h</code> · /removeexpiry <code>ID</code>\n"
                "/setviews <code>ID 5</code> · /removeviews <code>ID</code>\n\n"
                "<b>File referrals</b>\n/referral <code>ID 3</code> · Choose 3, 5, 7 or 10\n"
                "/referral <code>ID off</code> · Disable the goal\n/progress · My unlocks\n"
                "/verify · Check both memberships and the channel request\n\n"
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
        views = entry.get("view_count", 0)
        limit = entry.get("view_limit") or "∞"
        expiry = date_label(entry["expires_at"]) + " UTC" if entry.get("expires_at") else "Never"
        if expired(entry):
            marker, status = "🔴", "Expired"
        elif limited(entry):
            marker, status = "🟠", "Limit reached"
        else:
            marker, status = "🟢", "Active"

        if kind == "f" and entry.get("type") != "text":
            size = format_size(entry["file_size"]) if entry.get("file_size") else serif_label("Unavailable")
            if not entry.get("expires_at"):
                expiry = serif_label("Never")
            text = f"<b>{serif_label(banner)}</b>\n──────────────\n" if banner else ""
            text += (
                f"<blockquote>{icon(kind, entry)} <b>{name}</b>\n"
                f"{serif_label('Size')}  ·  {size}\n"
                f"{serif_label('File ID')}  ·  {esc(ident)}</blockquote>\n\n"
            )
            caption = str(entry.get("caption") or "").strip()
            if caption:
                # Keep line breaks and leave room for the file details and URL.
                if utf16_len(caption) > 3200:
                    caption = next(split_text(caption, 3199)).rstrip() + "…"
                expand = " expandable" if len(caption) > 160 or caption.count("\n") >= 3 else ""
                text += f"{serif_label('Caption')}\n<blockquote{expand}>{esc(caption)}</blockquote>\n\n"
            text += (
                f"{marker} {serif_label(status)}   ·   {views} / {limit} {serif_label('views')}\n"
                f"🕒 {serif_label('Expires')}  ·  {expiry}\n\n"
                f"🔗 {serif_label('File Link')}\n{esc(link)}"
            )
        else:
            text = (f"<b>{esc(banner)}</b>\n\n" if banner else "") + f"{icon(kind, entry)} <b>{name}</b>\n"
            if kind == "f":
                text += f"Text note   ·   <code>{esc(ident)}</code>\n"
                note = entry.get("content") or entry.get("caption")
                if note:
                    text += f"{esc(short(note, 200))}\n"
            else:
                text += f"{count_label(entry['files'], 'file', 'files')}   ·   <code>{esc(ident)}</code>\n"
            text += f"\n<b>{status}</b>   ·   {views} / {limit} views\nExpires   {expiry}\n\n<code>{esc(link)}</code>"
        key = f"{kind}:{ident}"
        rows = [share_row(link)]
        if owner == self.uid:
            rows.append([btn("Create share post", f"share:{key}")])
        if owner == self.uid:
            if kind == "f":
                rows.append([btn("＋ Add to batch", f"choose:{ident}:0")])
            else:
                rows.append(
                    [btn("Edit files", f"editbatch:{ident}:"), btn("Contents", f"contents:{ident}:0")]
                )
        rows.append([btn("⏱ Expiry", f"expiry:{key}"), btn("👁 View limit", f"views:{key}")])
        if kind == "f" and entry.get("type") != "text":
            target = referral_target(entry)
            state = f"On · {target}" if target else "Off"
            rows.append([btn(f"👥 Referrals · {state}", f"referral:{ident}", "primary" if target else None)])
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

    # ------------------------- Referral controls ------------------------------
    def referral_settings(self, ident, value=None):
        owner, entry = lookup("f", ident)
        self.authorize(owner)
        if entry.get("type") == "text":
            raise Notice("Referral requirements apply to individual files only.")
        if value is not None:
            if value not in ("on", "off", "3", "5", "7", "10"):
                raise Notice("Choose 3, 5, 7 or 10 referrals, or use off.")

            def update(item):
                item["referral_enabled"] = value != "off"
                if value.isdigit():
                    item["referral_goal"] = int(value)
                elif value == "on" and item.get("referral_goal") not in REFERRAL_TARGETS:
                    item["referral_goal"] = 3

            update_entry("f", owner, ident, update)
            return self.details("f", ident, "Referrals off" if value == "off" else "Referral goal saved")
        target = referral_target(entry)
        previous = entry.get("referral_goal", 3)
        status = f"On · {target} verified invites" if target else "Off"
        choices = [
            btn(
                f"{'✓ ' if n == target else ''}{n} invites",
                f"referral:{ident}:{n}",
                "success" if target == n else None,
            )
            for n in REFERRAL_TARGETS
        ]
        switch = (
            btn("Turn off", f"referral:{ident}:off", "danger")
            if target
            else btn(f"Turn on · {previous} invites", f"referral:{ident}:on", "success")
        )
        self.show(
            f"<b>File referrals</b>   ·   {status}\n{esc(short(label('f', entry), 60))}\n\n"
            "Choose a goal to enable it for this file. Each viewer needs their own verified invites. "
            "Each new user must join the Community and Chat and send a Channel request. "
            "Channel approval isn’t required.\n\n"
            "Turning this off keeps earned progress. Batch links stay unchanged.",
            [choices[:2], choices[2:], [switch], back(f"open:f:{ident}")],
        )

    def unlock_list(self, page=0):
        progress = read(progress_key(self.uid), dict)
        if not progress:
            return self.show(
                "<b>My unlocks</b>\n\nOpen a file that requires referrals to get your personal link.",
                [back()],
            )
        chunk, page, pages = window(list(reversed(progress)), page)
        rows = [
            [btn(f"File {ident} · {progress[ident]['count']} verified", f"progress:{ident}")]
            for ident in chunk
        ]
        self.show(
            f"<b>My unlocks</b>   ·   {page + 1}/{pages}\n\nChoose a file to check your progress.",
            rows + nav(page, pages, "unlocks") + [back()],
        )

    def referral_progress(self, ident):
        owner, entry = lookup("f", ident)
        check_access(entry)
        target = referral_target(entry) if self.uid != owner else 0
        name = "Shared note" if entry.get("type") == "text" else short(label("f", entry), 64)
        header = f"<b>{esc(name)}</b>\nFile ID   <code>{esc(ident)}</code>\n\n"
        if target:
            record = invite_for(self.uid, owner, ident)
            count = record["count"]
            header += f"<b>{count} / {target}</b> verified referrals\n"
            if count < target:
                link = f"https://t.me/{get_me_username()}?start=ref_{record['code']}"
                remaining = target - count
                text = (
                    f"🔒 {header}Invite {remaining} more new {'user' if remaining == 1 else 'users'} to unlock this file.\n\n"
                    "Each new friend must start the bot with your link, join the Community and Chat, "
                    "and send a Channel request. They can tap Check access immediately.\n\n"
                    f"<code>{esc(link)}</code>"
                )
                return self.show(
                    text,
                    [
                        share_row(link),
                        [btn("Check progress", f"progress:{ident}", "primary")],
                        back("unlocks:0", "My unlocks"),
                    ],
                )
        self.show(
            f"🔓 {header}This file is ready. Tap Open file to receive it.",
            [[btn("Open file", f"claimfile:{ident}", "success")], back()],
        )

    def follow_invite(self, code, sender=None, *, returning=False):
        """Registration and final credit are two separate steps."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{16}", code):
            raise Notice("This invitation is invalid.")
        invite = read(invite_key(code), dict)
        if not invite:
            raise Notice("This invitation is no longer available.")
        ident, viewer = invite["file"], invite["viewer"]
        owner, entry = lookup("f", ident)
        if owner != invite["owner"]:
            raise Notice("This invitation is no longer available.")
        check_access(entry)
        active = referral_target(entry)
        eligible = active and self.uid not in (viewer, owner)
        if sender:
            claim = record_user_activity(sender, invite_code=code if eligible else None)
        else:
            claim = read(claim_key(self.uid), dict)
        rows = [[btn("View file", f"claimfile:{ident}", "primary")], back()]
        if not active:
            if returning:
                raise Notice("This referral goal was turned off.")
            return self.show("Referrals are off for this file. You can open the original link.", rows)
        if self.uid in (viewer, owner):
            return self.show("You can’t count yourself as a referral.", rows)
        if not claim or claim.get("code") != code:
            return self.show(
                "Only first-time users who start the bot with this link can count. No referral was added.",
                rows,
            )
        if claim.get("credited_at"):
            return self.show("This invitation was already verified. It counts once.", rows)
        missing = verify_referral(self.user_id, code, invite)
        if missing:
            return self.join_screen(missing, invite_code=code)
        self.show(
            "<b>✓ All 3 steps verified</b>\n\nYour referral was counted. "
            "If you want the file too, you’ll need to meet its own unlock goal.",
            rows,
        )

    def verify_pending(self):
        claim = read(claim_key(self.uid), dict)
        if not claim:
            raise Notice("No invite is waiting for verification. Open your friend’s invitation link first.")
        return self.follow_invite(claim["code"])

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
            [
                buttons[:2],
                buttons[2:],
                [btn("Custom value", f"custom:{mode}:{key}")],
                [btn(remove, f"{mode}:{key}:remove")],
                back(f"open:{key}"),
            ],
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
        if not self.options["delivery"] and not self.admin:
            raise Notice("Shared link delivery is paused. Try this link later. No view was used.")
        kind, ident = ("b", payload[6:]) if payload.startswith("batch_") else ("f", payload)
        owner = owner_for(kind, ident)
        try:
            entry, view = reserve_view(kind, owner, ident, self.user_id)
        except ReferralRequired:
            return self.referral_progress(ident)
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
        if not self.options["delivery"] and not self.admin:
            # Preserve the original button and unused ticket while paused.
            return send_message(self.chat_id, "Delivery is paused. Try Continue again when it resumes.")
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
        today = now().date().isoformat()
        active = sum((u.get("last_seen") or "")[:10] == today for u in users.values())
        self.show(
            f"⚙ <b>SeongEra Admin</b>\n\n"
            f"<b>{len(users):,}</b> users    ·    <b>{active:,}</b> active today (UTC)\n"
            f"<b>{uploaders:,}</b> uploaders    ·    <b>{len(data['files_index']):,}</b> files"
            f"    ·    <b>{len(data['batches_index']):,}</b> batches\n\n"
            f"Groups   <b>{self.group_summary()}</b>\nUpload reactions   <b>{self.reaction_summary()}</b>",
            [
                [btn("Bot settings", "settings", "primary"), btn("Groups", "groups", "primary")],
                [btn("Recent users", "users:0"), btn("Find user", "prompt:account")],
                [btn("Find link", "prompt:lookup"), btn("New note", "prompt:newtext")],
                [btn("Post studio", "studio"), btn("Broadcast", "prompt:broadcast")],
                [btn("Commands", "adminhelp"), btn("Refresh", "admin")],
                back(),
            ],
        )

    def group_summary(self):
        count = count_label(self.options["allowed_groups"], "group", "groups")
        return f"Tagged only · {count}" if self.options["groups"] else "Silent"

    def reaction_summary(self):
        mode = self.options["reactions"]
        return "Off" if mode == "off" else f"{SIZES[mode]}  {REACTIONS[self.options['reaction']]}"

    def update_options(self, **updates):
        self.require_admin()

        def store(state):
            prefs = state[OPTIONS_KEY]
            if updates.get("groups") and not prefs.get("allowed_groups"):
                raise Notice("Choose a group in /groups before enabling the shortcut.")
            prefs.update(updates)
            return {**DEFAULTS, **prefs}

        self.options = change({OPTIONS_KEY: dict}, store)

    def control_panel(self):
        self.require_admin()

        def toggle(name):
            enabled = self.options[name]
            value = "off" if enabled else "on"
            return btn(f"{SWITCHES[name]} · {'On' if enabled else 'Off'}", f"switch:{name}:{value}")

        self.show(
            "⚙ <b>Bot settings</b>\n\n"
            "Changes apply to everyone using the vault. Tap a switch to change it. "
            "Pausing uploads or delivery keeps all stored files and links.\n\n"
            f"Group messages   <b>{self.group_summary()}</b>\n"
            f"Private reactions   <b>{self.reaction_summary()}</b>",
            [
                [toggle("uploads"), toggle("delivery")],
                [toggle("joins"), toggle("rich")],
                [btn("Check channel requests", "joinstatus")],
                [btn("Group rules", "groups"), btn("Reactions", "reactions")],
                [btn("Sync Telegram / menu", "syncmenu", "primary")],
                back("admin", "‹ Admin"),
            ],
        )

    def join_status(self):
        """Read-only check. Never expose the webhook URL or individual requesters."""
        self.require_admin()
        channel = next((c for c in REQUIRED_CHATS if c.get("referral_request_only")), None)
        if not channel:
            raise Notice("No request-only channel is configured.")
        channel_id = channel["chat_id"]
        permissions = "Couldn’t verify"
        bot = tg("getMe", {}, timeout=5)
        bot_id = (bot.get("result") or {}).get("id")
        if bot.get("ok") and bot_id:
            result = tg("getChatMember", {"chat_id": channel_id, "user_id": bot_id}, timeout=5)
            member = result.get("result") or {}
            if result.get("ok"):
                can_invite = member.get("status") == "creator" or (
                    member.get("status") == "administrator" and member.get("can_invite_users") is True
                )
                permissions = "Enabled" if can_invite else "Grant Invite Users in the channel"
        hook = tg("getWebhookInfo", {}, timeout=5)
        delivery = "Couldn’t verify"
        if hook.get("ok"):
            info = hook.get("result") or {}
            allowed = info.get("allowed_updates") or []
            if not info.get("url"):
                delivery = "Webhook not connected"
            elif allowed and "chat_join_request" not in allowed:
                delivery = "Enable chat_join_request updates"
            else:
                delivery = "Enabled"
        recorded = read(f"join_requests:{channel_id}", list)
        self.show(
            f"<b>Channel requests</b>\n{esc(channel['title'])}\n\n"
            f"Invite Users permission   <b>{permissions}</b>\n"
            f"Webhook subscription   <b>{delivery}</b>\n"
            f"Recorded requesters   <b>{len({str(uid) for uid in recorded})}</b>\n\n"
            "The invite link must require admin approval. The bot records a request "
            "without accepting or rejecting it. Only a recorded request counts for referrals.",
            [[btn("Refresh", "joinstatus")], back("settings", "‹ Settings")],
        )

    def switch(self, name, value, confirm=False):
        self.require_admin()
        if name not in SWITCHES or value not in ("on", "off"):
            raise Notice("Choose on or off in /settings.")
        if name == "joins" and value == "off" and not confirm:
            return self.show(
                "<b>Turn off join checks?</b>\n\nAnyone with a link could open it without joining. "
                "Expiry and view limits would still apply.",
                [
                    [btn("Keep checks", "settings", "primary")],
                    [btn("Turn off checks", "confirmjoins", "danger")],
                ],
            )
        self.update_options(**{name: value == "on"})
        if name == "groups":
            return self.group_panel()
        self.control_panel()

    def reaction_panel(self, args=()):
        self.require_admin()
        if args:
            if len(args) > 2 or args[0] not in SIZES or (len(args) == 2 and args[1] not in REACTIONS):
                raise Notice("Use /reactions off, /reactions normal or /reactions big fire.")
            self.update_options(
                reactions=args[0], reaction=args[1] if len(args) == 2 else self.options["reaction"]
            )
        mode, chosen = self.options["reactions"], self.options["reaction"]
        icons = [
            btn(
                f"{emoji} {name.title()}",
                f"react:{mode if mode != 'off' else 'big'}:{name}",
                "primary" if chosen == name and mode != "off" else None,
            )
            for name, emoji in REACTIONS.items()
        ]
        modes = [
            btn(SIZES[m], f"react:{m}:{chosen}", "success" if mode == m else None) for m in ("big", "normal")
        ]
        self.show(
            f"<b>Upload reactions</b>   ·   {self.reaction_summary()}\n\n"
            "One reaction after a successful private upload. Albums get one reaction. "
            "Pick an emoji to turn reactions on. Telegram controls animation playback.",
            [
                modes,
                icons[:2],
                icons[2:4],
                icons[4:],
                [btn("Turn off", f"react:off:{chosen}")],
                back("settings", "‹ Settings"),
            ],
        )

    def group_panel(self, page=0):
        self.require_admin()
        groups = self.options["allowed_groups"]
        chunk, page, pages = window(list(groups.items()), page, 5)
        text = f"<b>Group rules</b>   ·   {self.group_summary()}\n\n"
        text += (
            "Photos, files, forwards and conversations are always ignored. "
            "Join requests are handled silently.\n\n"
        )
        rows = []
        if self.options["groups"]:
            shortcut = "/vault@BotUsername"
            with suppress(Notice):
                shortcut = "/vault@" + get_me_username()
            text += f"Only <code>{esc(shortcut)}</code> can open the private vault from a selected group."
            rows.append([btn("Silence all groups", "switch:groups:off", "danger")])
            if shortcut != "/vault@BotUsername":
                rows.append([{"text": "Copy shortcut", "copy_text": {"text": shortcut}}])
        else:
            text += (
                "All group replies are off. To allow a private vault shortcut, "
                "choose a group and tap Enable selected groups."
            )
            if groups:
                rows.append([btn("Enable selected groups", "switch:groups:on", "success")])
        rows.append([btn("＋ Choose a group", "groupselect", "primary")])
        if groups:
            text += f"\n\n<b>Selected groups</b>   ·   {len(groups)}\nTap a group to remove its shortcut."
        for ident, title in chunk:
            rows.append([btn("− " + short(title, 26), f"groupremove:{ident}")])
        rows.extend(nav(page, pages, "grouppage"))
        rows.append(back("admin", "‹ Admin"))
        self.show(text, rows)

    def select_group(self):
        self.require_admin()
        request_id = int.from_bytes(os.urandom(4), "big") & 0x7FFFFFFF
        redis_set(f"ui:{self.uid}:groupselect:{request_id}", encode({"picker": True}), ttl=300)
        request_chat = {
            "request_id": request_id,
            "chat_is_channel": False,
            "bot_is_member": True,
            "request_title": True,
        }
        result = tg(
            "sendMessage",
            {
                "chat_id": self.chat_id,
                "text": "Choose a group where the bot is already a member. "
                "This won’t grant new admin rights. Use /groups to return.",
                "reply_markup": {
                    "keyboard": [
                        [{"text": "Choose group", "request_chat": request_chat}],
                        [{"text": "/groups"}],
                    ],
                    "resize_keyboard": True,
                    "one_time_keyboard": True,
                },
            },
        )
        if not result.get("ok"):
            self.notice("Use /groups add followed by the numeric group ID.")

    def shared_group(self, shared):
        self.require_admin()
        get_ticket(self.uid, "groupselect", str(shared.get("request_id", "")))
        return self.edit_group("add", str(shared.get("chat_id", "")), shared.get("title"))

    def edit_group(self, operation, gid, title=None):
        self.require_admin()
        if not re.fullmatch(r"-[1-9][0-9]{0,17}", gid) or operation not in ("add", "remove"):
            raise Notice("Use /groups add or /groups remove followed by the negative group ID.")
        if operation == "add" and not title:
            chat = tg("getChat", {"chat_id": int(gid)}).get("result") or {}
            if str(chat.get("id")) != gid or chat.get("type") not in ("group", "supergroup"):
                raise Notice("I couldn’t confirm that group. Try Choose a group in /groups.")
            title = chat.get("title") or gid

        def edit(state):
            prefs = state[OPTIONS_KEY]
            groups = prefs.setdefault("allowed_groups", {})
            if operation == "add":
                groups[gid] = short(title, 64)
            else:
                groups.pop(gid, None)
                if not groups:
                    prefs["groups"] = False
            return {**DEFAULTS, **prefs}

        self.options = change({OPTIONS_KEY: dict}, edit)
        self.group_panel()

    def sync_menu(self):
        self.require_admin()

        # Install user commands only in private chats, admin commands only in
        # this admin's private chat. Other admins can sync their own menu.
        def install(scope, commands):
            payload = {
                "scope": scope,
                "commands": [{"command": k, "description": v} for k, v in commands.items()],
            }
            return tg("setMyCommands", payload).get("ok")

        public = install({"type": "all_private_chats"}, PUBLIC_COMMANDS)
        mine = install({"type": "chat", "chat_id": self.user_id}, {**ADMIN_COMMANDS, **PUBLIC_COMMANDS})
        self.show(
            "<b>Telegram command menu</b>\n\n"
            f"Private chats   {'Updated' if public else 'Retry needed'}\n"
            f"Your admin menu   {'Updated' if mine else 'Retry needed'}\n\n"
            "Each admin can run /syncmenu in their own private chat.",
            [[btn("Sync again", "syncmenu")], back("settings", "‹ Settings")],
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
            "<b>Manage the vault</b>\n/settings · All switches\n/syncmenu · Telegram command menu\n"
            "<code>/uploads on</code> · <code>/delivery on</code>\n"
            "<code>/joins on</code> · <code>/richposts on</code>\nUse off to disable a switch.\n\n"
            "<b>Group rules</b>\n/groups · Select groups\n"
            "<code>/groups add ID</code> · <code>/groups remove ID</code>\n"
            "<code>/groups on</code> · <code>/groups off</code>\n\n"
            "<b>Private upload reactions</b>\n<code>/reactions big fire</code>\n"
            "Choose big, normal or off. Emoji choices are fire, heart, like, party, clap and bolt.\n\n"
            "<b>People and links</b>\n/users · Recent users\n<code>/user USER_ID</code>\n"
            "<code>/adminfiles USER_ID</code>\n<code>/adminbatches USER_ID</code>\n"
            "<code>/linkviewers ID</code>\n<code>/setexpiry ID 2h</code> · <code>/removeexpiry ID</code>\n"
            "<code>/setviews ID 5</code> · <code>/removeviews ID</code>\n\n"
            "<code>/referral ID 5</code> · <code>/referral ID off</code>\n"
            "Referrals need Community and Chat membership plus a recorded Channel request, even with general checks off.\n"
            "/joinstatus · Check channel request delivery\n\n"
            "<b>Posts</b>\n/studio · Private composer\n/post · Title and message\n"
            "<code>/newtext Message</code> · Share a note\n"
            "<code>/broadcast Message</code> · Review a broadcast",
            [[btn("Settings", "settings"), btn("Post studio", "studio")], back("admin", "‹ Admin")],
        )

    def prompt(self, kind):
        if kind not in PROMPTS:
            raise Notice("Choose a tool from the menu.")
        if kind != "share":
            self.require_admin()
        title, description = PROMPTS[kind]
        send_message(self.chat_id, f"{title}\n\n{description}", reply_hint=title, parse_mode=None)

    def custom_prompt(self, mode, kind, ident):
        owner, _ = lookup(kind, ident)
        self.authorize(owner)
        value = "a duration such as 45m or 3d" if mode == "expiry" else "the maximum number of views"
        send_message(
            self.chat_id,
            f"Reply with {value}.\n\n/{'setexpiry' if mode == 'expiry' else 'setviews'} {ident}",
            reply_hint="Duration" if mode == "expiry" else "Total views",
            parse_mode=None,
        )

    def reply(self, prompt, text):
        if prompt == SEARCH_PROMPT:
            self.search(text)
            return True
        for action, (title, description) in PROMPTS.items():
            if prompt == f"{title}\n\n{description}":
                self.command({"account": "user", "lookup": "link"}.get(action, action), text)
                return True
        match = re.fullmatch(r"Reply with [^\n]+\.\n\n/(setexpiry|setviews) ([A-Za-z0-9_-]{1,32})", prompt)
        if match:
            self.command(match[1], f"{match[2]} {text}")
            return True
        return False

    def studio(self):
        self.require_admin()
        style = "Native rich posts" if self.options["rich"] else "Classic formatting"
        self.show(
            f"<b>Post studio</b>\n{style}\n\n"
            "Create a private post you can forward, save text as a link or prepare a broadcast. "
            "Broadcasts always need confirmation.",
            [
                [btn("Compose post", "prompt:post", "primary")],
                [btn("Note link", "prompt:newtext"), btn("Share a file", "prompt:share")],
                [btn("Broadcast", "prompt:broadcast"), btn("Post settings", "settings")],
                back("admin", "‹ Admin"),
            ],
        )

    def share_post(self, kind, ident):
        owner, entry = lookup(kind, ident)
        self.authorize(owner, owner_only=True)
        check_access(entry)
        link = share_link(kind, ident)
        title = short(label(kind, entry), 92)
        if kind == "f":
            if entry.get("type") == "text":
                # Don't expose note text or a caption before the recipient opens the link.
                title = "Shared note"
                body = "Open this note in SeongEra File Vault."
            else:
                body = f"{format_size(entry.get('file_size'))}   ·   SeongEra File Vault"
            button = "Open file ↗" if entry.get("type") != "text" else "Open note ↗"
        else:
            body = f"{count_label(entry['files'], 'file', 'files')}   ·   SeongEra File Vault"
            button = "Open batch ↗"
        if entry.get("expires_at"):
            body += f"\nExpires {date_label(entry['expires_at'])} UTC"
        if entry.get("view_limit"):
            body += "\nThis link has a view limit."
        if kind == "f" and (goal := referral_target(entry)):
            body += (
                f"\nUnlock with {goal} verified referrals. New users join the Community and Chat "
                "and request access to the Channel. Channel approval isn’t required."
            )
        # No callback controls or private IDs on a forwardable post.
        result = send_post(
            self.chat_id, title, body, rich=self.options["rich"], rows=[[url_btn(button, link)]], link=link
        )
        if not result.get("ok"):
            raise Notice("Telegram couldn’t confirm this post. Check the chat before retrying.")

    def compose_post(self, text):
        self.require_admin()
        if not text:
            return self.prompt("post")
        title, _, body = text.partition("\n")
        if not body.strip():
            title, body = "SeongEra Community", text
        if len(title) > 96 or utf16_len(body) > 3700:
            raise Notice("Keep the title under 97 characters and the body within 3,700 characters.")
        post = {"title": title.strip(), "text": body.strip()}
        result = send_post(self.chat_id, post["title"], post["text"], rich=self.options["rich"])
        if not result.get("ok"):
            raise Notice("Telegram couldn’t confirm this post. Check the chat before retrying.")
        action = ticket(self.uid, "announce", post, ttl=900)
        self.show(
            "<b>Private post ready</b>\n\nForward the post above or review a broadcast. "
            "No one else has received it.",
            [
                [btn("Review broadcast", action, "primary")],
                [btn("New post", "prompt:post")],
                back("studio", "‹ Studio"),
            ],
        )

    def review_post(self, token):
        self.require_admin()
        post = get_ticket(self.uid, "announce", token)
        self.preview_broadcast(post["text"], post["title"])

    def preview_broadcast(self, text, title="SeongEra Community"):
        self.require_admin()
        if not text:
            return self.prompt("broadcast")
        if utf16_len(text) > 4000 or utf16_len(title + text) > 4020:
            raise Notice("Shorten the announcement to fit a single message.")
        users = [uid for uid in read("all_users", dict) if uid.isdigit() and int(uid) > 0]
        if not users:
            raise Notice("No private recipients yet.")
        data = {
            "title": title,
            "text": text,
            "users": users,
            "sent": 0,
            "failed": 0,
            "rich": self.options["rich"],
        }
        action = ticket(self.uid, "broadcast", data)
        self.show(
            f"<b>Broadcast preview</b>   ·   {len(users)} recipients\n\n<b>{esc(title)}</b>\n{esc(text)}",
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
            if not str(target).isdigit() or int(target) <= 0:
                job["failed"] += 1
                processed += 1
                continue
            result = send_post(
                int(target),
                job.get("title", "SeongEra Community"),
                job["text"],
                rich=job.get("rich", False) and self.options["rich"],
                timeout=5,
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
            case ["referral", ident]:
                self.referral_settings(ident)
            case ["referral", ident, value]:
                self.referral_settings(ident, value)
            case ["progress", ident]:
                self.referral_progress(ident)
            case ["unlocks", page]:
                self.unlock_list(number(page))
            case ["claimfile", ident]:
                self.receive(ident)
            case ["joinstatus"]:
                self.join_status()
            case ["settings"]:
                self.control_panel()
            case ["switch", name, value]:
                self.switch(name, value)
            case ["confirmjoins"]:
                self.switch("joins", "off", confirm=True)
            case ["groups"]:
                self.group_panel()
            case ["grouppage", page]:
                self.group_panel(number(page))
            case ["groupselect"]:
                self.select_group()
            case ["groupremove", gid]:
                self.edit_group("remove", gid)
            case ["reactions"]:
                self.reaction_panel()
            case ["react", size, emoji]:
                self.reaction_panel([size, emoji])
            case ["syncmenu"]:
                self.sync_menu()
            case ["studio"]:
                self.studio()
            case ["prompt", name]:
                self.prompt(name)
            case ["announce", token]:
                self.review_post(token)
            case ["custom", "views" | "expiry" as mode, kind, ident]:
                self.custom_prompt(mode, kind, ident)
            case ["share", kind, ident]:
                self.share_post(kind, ident)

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
        if name in ("start", "menu", "home", "cancel", "vault"):
            if name == "cancel":
                change(self.draft_schema(), self.reset_draft)
            else:
                self.stop_naming()
            if name == "start":
                self.pending()
                if args and args[0] != "menu":
                    return self.receive(args[0])
            return self.home()
        if name in (
            "help",
            "upload",
            "list",
            "batch",
            "mybatch",
            "newbatch",
            "stats",
            "community",
            "admin",
            "adminhelp",
            "settings",
            "joinstatus",
            "studio",
            "syncmenu",
        ):
            return self.action(name)
        if name == "search":
            return self.search(body)
        if name in ("referral", "referrals", "ref"):
            if not args:
                return self.library("f")
            if len(args) > 2:
                raise Notice("Use /referral followed by a file ID and 3, 5, 7, 10, on or off.")
            if args[0].startswith("batch_"):
                raise Notice("Referrals apply to individual files only.")
            return self.referral_settings(args[0], args[1].lower() if len(args) == 2 else None)
        if name == "progress":
            return self.referral_progress(args[0]) if args else self.unlock_list()
        if name == "clear":
            return self.confirm_delete("all")
        if name in ("editbatch", "contents", "addbatch"):
            if not args:
                return self.library("f" if name == "addbatch" else "b")
            if name == "addbatch":
                return self.library("b", choose=True, seed=args[0])
            ident = args[0].removeprefix("batch_")
            if name == "editbatch":
                return self.begin_batch("edit", target=ident)
            return self.contents(ident, 0)
        if name in (
            "link",
            "delete",
            "share",
            "setexpiry",
            "removeexpiry",
            "setviews",
            "removeviews",
            "linkviewers",
        ):
            if name == "linkviewers":
                self.require_admin()
            if not args:
                if name == "share":
                    return self.prompt("share")
                if name == "linkviewers":
                    return self.prompt("lookup")
                return self.library("f")
            kind, ident = resolve_id(args[0])
            if name == "delete":
                return self.confirm_delete(kind, ident)
            if name == "link":
                return self.details(kind, ident)
            if name == "share":
                return self.share_post(kind, ident)
            if name == "linkviewers":
                return self.history(kind, ident)
            mode = "expiry" if name.endswith("expiry") else "views"
            value = "remove" if name.startswith("remove") else (args[1] if len(args) > 1 else None)
            return self.settings(mode, kind, ident, value)
        if name not in (
            "groups",
            "reactions",
            "richposts",
            "joins",
            "uploads",
            "delivery",
            "users",
            "user",
            "adminfiles",
            "adminbatches",
            "newtext",
            "post",
            "broadcast",
        ):
            return self.info("help")
        self.require_admin()
        if name == "groups":
            words = body.lower().split()
            if not words:
                return self.group_panel()
            if len(words) == 1 and words[0] in ("off", "on"):
                return self.switch("groups", words[0])
            if words == ["add"]:
                return self.select_group()
            if len(words) == 2 and words[0] in ("add", "remove"):
                return self.edit_group(*words)
            raise Notice("Use /groups, /groups off, /groups on or /groups add followed by the group ID.")
        if name == "reactions":
            return self.reaction_panel(body.lower().split())
        if name in ("richposts", "joins", "uploads", "delivery"):
            if not args:
                return self.control_panel()
            return self.switch("rich" if name == "richposts" else name, body.lower())
        if name == "users":
            return self.users(0)
        if name in ("user", "adminfiles", "adminbatches"):
            if not args:
                return self.prompt("account")
            if not re.fullmatch(r"[0-9]{1,18}", args[0]):
                raise Notice(f"Use /{name} followed by a numeric user ID.")
            if name == "user":
                return self.profile(args[0])
            return self.library("f" if name == "adminfiles" else "b", owner=args[0])
        if name == "newtext":
            if not body:
                return self.prompt("newtext")
            entry = {
                "type": "text",
                "content": body,
                "file_name": short(body, 30),
                "file_size": 0,
                "caption": "",
                "timestamp": now().isoformat(),
            }
            return self.details("f", save_file(self.uid, entry), "✓ Note saved")
        if name == "post":
            return self.compose_post(body)
        if name == "broadcast":
            return self.preview_broadcast(body)

    def required_memberships(self):
        # Admins must be able to repair the configuration from the private panel
        # even when Telegram cannot currently verify one of the required chats.
        return missing_joins(self.user_id) if self.options["joins"] and not self.admin else []

    def handle_message(self, message):
        if not is_private(message):
            return
        if "chat_shared" in message:
            return self.shared_group(message["chat_shared"]) if self.admin else None
        text = (message.get("text") or "").strip()
        command, body = "", ""
        if text.startswith("/"):
            parts = text.split(maxsplit=1)
            command, _, mention = parts[0][1:].lower().partition("@")
            if mention and mention != get_me_username().lower():
                return
            body = parts[1] if len(parts) > 1 else ""
        # Referrals require two memberships plus the channel request,
        # independently of the general access switch.
        if command == "start" and (match := INVITE_PATTERN.fullmatch(body)):
            return self.follow_invite(match[1], sender=message["from"])
        if command == "verify":
            record_user_activity(message["from"])
            return self.verify_pending()
        if command == "start" and not body:
            claim = read(claim_key(self.uid), dict)
            if claim and not claim.get("credited_at"):
                # An expired, disabled or deleted invite must not trap /start.
                # /verify still reports the specific reason to the invitee.
                with suppress(Notice):
                    result = self.follow_invite(claim["code"], returning=True)
                    record_user_activity(message["from"])
                    return result
        media = any(message.get(kind) for kind in MEDIA)
        missing = self.required_memberships()
        can_upload = self.options["uploads"] or self.admin
        record_user_activity(message["from"], is_upload=bool(media and not missing and can_upload))
        if missing:
            if command == "start":
                self.pending([] if body == "menu" else body.split())
            return self.join_screen(missing)
        if command:
            return self.command(command, body)
        if media:
            if not can_upload:
                return self.notice(
                    "New uploads are temporarily paused. Your saved files are still available."
                )
            ident = save_file(self.uid, file_from_message(message))
            self.details("f", ident, "✅ File Saved")
            # A reaction failure must never hide or undo a successful upload.
            react_to_save(message, self.options)
            return
        if text:
            reply = message.get("reply_to_message") or {}
            if (reply.get("from") or {}).get("is_bot") and self.reply(reply.get("text") or "", text):
                return
            waiting = redis_get(f"awaiting_batch_name:{self.uid}")
            if waiting:
                return self.accept_name(text, waiting)
            return self.home()
        if any(k in message for k in ("sticker", "animation", "video_note", "contact", "location")):
            return self.info("upload")

    def handle_callback(self, data):
        if self.chat_id != self.user_id or data == "noop":
            return
        if isinstance(data, str) and data.startswith("checkref:"):
            return self.follow_invite(data.removeprefix("checkref:"))
        missing = self.required_memberships()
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
    try:
        vault = Vault(chat["id"], sender["id"], message.get("message_id") if callback else None)
        if callback:
            vault.handle_callback(callback.get("data", ""))
        else:
            vault.handle_message(message)
    except Notice as exc:
        vault.notice(str(exc))
    except StorageError:
        app.logger.warning("Storage operation failed. No record contents logged.")
        send_message(
            chat["id"],
            "Storage is temporarily unavailable. Please reopen /start and check your vault before retrying.",
            parse_mode=None,
        )
    except (TypeError, KeyError, ValueError, IndexError, AttributeError, OverflowError) as exc:
        if app.testing:
            raise
        app.logger.warning("Invalid update or stored record (%s)", type(exc).__name__)
        send_message(
            chat["id"], "I couldn’t open that item. Try /start or choose another item.", parse_mode=None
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
    # Discard shared-chat traffic before deduplication, user tracking, membership
    # calls, reactions and callback acknowledgements. Join requests are separate.
    if isinstance(callback, dict) or "message" in update:
        message = callback.get("message") if isinstance(callback, dict) else update.get("message")
        if not is_private(message, callback):
            if callback is None and isinstance(message, dict):
                try:
                    group_shortcut(message, update.get("update_id"))
                except (StorageError, Notice):
                    app.logger.warning("Group shortcut skipped. Settings unavailable.")
            return jsonify(ok=True)
    if isinstance(callback, dict) and callback.get("id"):
        # Acknowledge before any membership checks or storage round trips.
        verify = str(callback.get("data", "")).startswith(("checkjoin", "checkref:"))
        answer_callback(callback["id"], "Checking access…" if verify else None)
    if not any(isinstance(update.get(k), dict) for k in ("message", "callback_query", "chat_join_request")):
        return jsonify(ok=True)
    try:
        # A failed Redis write must not swallow a retried request. The
        # requester list and referral credit both deduplicate atomically.
        if "chat_join_request" in update or not is_duplicate_update(update.get("update_id")):
            dispatch(update)
    except StorageError:
        app.logger.warning("Could not record Telegram update")
        return jsonify(ok=False), 503
    return jsonify(ok=True)


@app.route("/api/index", methods=["GET"])
def health():
    return jsonify(status="Bot is alive", developer=DEVELOPER)
