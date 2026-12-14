import os
import asyncio
import logging
import tempfile
import shutil
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiohttp import web
from pymongo import MongoClient, UpdateOne
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import RetryAfter, Forbidden, BadRequest, NetworkError
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    ConversationHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger(__name__)

MASTER_BOT_TOKEN = os.getenv("MASTER_BOT_TOKEN", "").strip()
ADMIN_USER_ID = int(os.getenv("ADMIN_USER_ID", "0"))
DEST_MONGO_URI = os.getenv("DEST_MONGO_URI", "").strip()
DEST_DB = os.getenv("DEST_DB", "telegram_migration").strip()
TIMEZONE = os.getenv("TIMEZONE", "Asia/Kolkata").strip()
BROADCAST_TIME = os.getenv("BROADCAST_TIME", "10:00").strip()
BUTTON_TEXT = os.getenv("BUTTON_TEXT", "🚀 Open New Bot")
BROADCAST_TEXT = os.getenv(
    "BROADCAST_TEXT",
    "⚠️ This bot has been shut down.\n\n"
    "We have moved to our new bot.\n\n"
    "Please tap the button below to continue 👇",
)
PORT = int(os.getenv("PORT", "10000"))

(
    ADD_TOKEN,
    ADD_NEW_BOT,
    ADD_SOURCE_MONGO,
    ADD_SOURCE_DB,
    CHOOSE_COLLECTION,
    CHOOSE_UID_FIELD,
) = range(6)

mongo = None
db = None
running = {}
configs = {}

jobs = {}
job_status = {}
BROADCAST_CONCURRENCY = max(1, int(os.getenv("BROADCAST_CONCURRENCY", "5")))
IMPORT_BATCH_SIZE = max(100, int(os.getenv("IMPORT_BATCH_SIZE", "1000")))

sudo_users = set()  # extra admin user_ids, persisted in db.sudo_users, loaded at startup


def is_owner(update: Update) -> bool:
    """Only the original ADMIN_USER_ID — used to manage sudo users."""
    return bool(update.effective_user and update.effective_user.id == ADMIN_USER_ID)


def is_admin(update: Update) -> bool:
    """Owner OR any sudo user — used everywhere else (panel, broadcast, add bot, etc.)."""
    uid = update.effective_user.id if update.effective_user else None
    if uid is None:
        return False
    return uid == ADMIN_USER_ID or uid in sudo_users


def panel():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("➕ Add Bot", callback_data="add"),
            InlineKeyboardButton("📋 My Bots", callback_data="list"),
        ],
        [
            InlineKeyboardButton("📣 Broadcast All", callback_data="broadcast_all"),
            InlineKeyboardButton("🔄 Reload", callback_data="reload"),
        ],
        [
            InlineKeyboardButton("👑 Sudo Users (owner)", callback_data="sudo_menu"),
        ],
    ])


def migrate_markup(username):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(BUTTON_TEXT, url=f"https://t.me/{username}")]
    ])


def chunk_buttons(items, prefix, cols=2):
    rows = []
    row = []
    for i, label in enumerate(items):
        row.append(InlineKeyboardButton(str(label)[:45], callback_data=f"{prefix}:{i}"))
        if len(row) >= cols:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return rows


def dotted_get(document, dotted_key):
    cur = document
    for part in dotted_key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def normalize_chat_id(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        s = value.strip()
        if s.startswith("-") and s[1:].isdigit():
            return int(s)
        if s.isdigit():
            return int(s)
    return None


def flatten_keys(doc, prefix="", depth=0, max_depth=2):
    keys = []
    if not isinstance(doc, dict) or depth > max_depth:
        return keys
    for key, value in doc.items():
        if key == "_id":
            continue
        full = f"{prefix}.{key}" if prefix else key
        keys.append(full)
        if isinstance(value, dict) and depth < max_depth:
            keys.extend(flatten_keys(value, full, depth + 1, max_depth))
    return keys


def rank_uid_fields(fields):
    preferred = [
        "userId", "user_id", "chat_id", "chatId",
        "telegram_id", "telegramId", "telegram_user_id",
        "user.id", "chat.id", "id",
    ]
    scores = {}
    for f in fields:
        low = f.lower()
        score = 0
        for idx, p in enumerate(preferred):
            if low == p.lower():
                score = 1000 - idx
                break
        if score == 0:
            if "user" in low and "id" in low:
                score = 700
            elif "chat" in low and "id" in low:
                score = 650
            elif low.endswith("id"):
                score = 300
        scores[f] = score
    return sorted(fields, key=lambda x: (-scores[x], x.lower()))


async def start_cmd(update, context):
    if not is_admin(update):
        return
    await update.message.reply_text(
        "🛠 Telegram Migration Master",
        reply_markup=panel(),
    )


def sudo_menu_markup():
    rows = []
    for uid in sorted(sudo_users):
        rows.append([InlineKeyboardButton(f"❌ Remove {uid}", callback_data=f"sudorm:{uid}")])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="panel")])
    return InlineKeyboardMarkup(rows)


def sudo_menu_text():
    if not sudo_users:
        lines = ["👑 Sudo Users\n", "Abhi koi sudo user nahi hai."]
    else:
        lines = ["👑 Sudo Users\n"] + [f"• {uid}" for uid in sorted(sudo_users)]
    lines.append(
        "\nAdd karne ke liye:\n/addsudo <user_id>\n\nRemove karne ke liye:\n/delsudo <user_id>"
    )
    return "\n".join(lines)


async def sudo_list_cmd(update, context):
    if not is_owner(update):
        return
    await update.message.reply_text(sudo_menu_text(), reply_markup=sudo_menu_markup())


async def addsudo_cmd(update, context):
    if not is_owner(update):
        return
    if not context.args:
        await update.message.reply_text("Usage: /addsudo <user_id>")
        return
    try:
        uid = int(context.args[0].strip())
    except ValueError:
        await update.message.reply_text("❌ user_id numeric hona chahiye.")
        return
    if uid == ADMIN_USER_ID:
        await update.message.reply_text("ℹ️ Ye already owner hai.")
        return
    sudo_users.add(uid)
    await asyncio.to_thread(
        db.sudo_users.update_one,
        {"user_id": uid},
        {"$set": {"user_id": uid, "added_at": datetime.utcnow()}},
        upsert=True,
    )
    await update.message.reply_text(
        f"✅ {uid} ab sudo user hai.\nIske paas ab full access hai: broadcast, add/remove bot, sab kuch.",
        reply_markup=sudo_menu_markup(),
    )


async def delsudo_cmd(update, context):
    if not is_owner(update):
        return
    if not context.args:
        await update.message.reply_text("Usage: /delsudo <user_id>")
        return
    try:
        uid = int(context.args[0].strip())
    except ValueError:
        await update.message.reply_text("❌ user_id numeric hona chahiye.")
        return
    sudo_users.discard(uid)
    await asyncio.to_thread(db.sudo_users.delete_one, {"user_id": uid})
    await update.message.reply_text(f"🗑 {uid} sudo list se hata diya gaya.", reply_markup=sudo_menu_markup())


async def add_start(update, context):
    q = update.callback_query
    await q.answer()
    if not is_admin(update):
        return ConversationHandler.END

    context.user_data["cfg"] = {}
    await q.edit_message_text(
        "➕ Add Bot\n\nOld bot TOKEN bhejo.\n\n/cancel to stop"
    )
    return ADD_TOKEN


async def take_token(update, context):
    token = update.message.text.strip()
    try:
        app = Application.builder().token(token).build()
        await app.initialize()
        info = await app.bot.get_me()
        await app.shutdown()
    except Exception as e:
        await update.message.reply_text(
            f"❌ Token invalid / Telegram error:\n{e}\n\nToken dobara bhejo."
        )
        return ADD_TOKEN

    cfg = context.user_data["cfg"]
    cfg.update(
        token=token,
        bot_id=info.id,
        old_bot_username=info.username,
    )

    await update.message.reply_text(
        f"✅ Old bot: @{info.username}\n\n"
        "Ab NEW bot username bhejo.\nExample: MyNewBot"
    )
    return ADD_NEW_BOT


async def take_new_bot(update, context):
    context.user_data["cfg"]["new_bot"] = (
        update.message.text.strip().replace("@", "")
    )
    await update.message.reply_text(
        "Old/source MongoDB URL bhejo.\n\n"
        "Example:\n"
        "mongodb+srv://USER:PASSWORD@cluster.mongodb.net/"
    )
    return ADD_SOURCE_MONGO


async def take_source_mongo(update, context):
    uri = update.message.text.strip()

    try:
        client = MongoClient(uri, serverSelectionTimeoutMS=10000)
        await asyncio.to_thread(client.admin.command, "ping")
        client.close()
    except Exception as e:
        await update.message.reply_text(
            f"❌ Mongo connection failed:\n{e}\n\nURL dobara bhejo."
        )
        return ADD_SOURCE_MONGO

    context.user_data["cfg"]["source_mongo_uri"] = uri

    await update.message.reply_text(
        "✅ Mongo connected.\n\n"
        "Ab source DATABASE name bhejo.\nExample: mybotdb"
    )
    return ADD_SOURCE_DB


async def take_source_db(update, context):
    db_name = update.message.text.strip()
    cfg = context.user_data["cfg"]
    cfg["source_db"] = db_name

    client = MongoClient(cfg["source_mongo_uri"], serverSelectionTimeoutMS=10000)
    try:
        collections = await asyncio.to_thread(
            client[db_name].list_collection_names
        )
    except Exception as e:
        client.close()
        await update.message.reply_text(
            f"❌ Database read failed:\n{e}\n\nDatabase name dobara bhejo."
        )
        return ADD_SOURCE_DB
    finally:
        try:
            client.close()
        except Exception:
            pass

    collections = sorted(collections)

    if not collections:
        await update.message.reply_text(
            "❌ Is database me koi collection nahi mili.\n"
            "Database name dobara bhejo."
        )
        return ADD_SOURCE_DB

    context.user_data["collection_choices"] = collections

    rows = chunk_buttons(collections, "pickcol", cols=2)
    rows.append([InlineKeyboardButton("❌ Cancel", callback_data="addcancel")])

    await update.message.reply_text(
        f"📂 Database: {db_name}\n"
        f"Collections found: {len(collections)}\n\n"
        "Collection choose karo:",
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return CHOOSE_COLLECTION


async def choose_collection(update, context):
    q = update.callback_query
    await q.answer()

    if not is_admin(update):
        return ConversationHandler.END

    try:
        idx = int(q.data.split(":", 1)[1])
        choices = context.user_data["collection_choices"]
        collection_name = choices[idx]
    except Exception:
        await q.edit_message_text("❌ Collection selection invalid. /start se retry karo.")
        return ConversationHandler.END

    cfg = context.user_data["cfg"]
    cfg["source_collection"] = collection_name

    client = MongoClient(cfg["source_mongo_uri"], serverSelectionTimeoutMS=10000)
    try:
        col = client[cfg["source_db"]][collection_name]

        # Inspect a handful of docs to discover possible UID fields.
        samples = await asyncio.to_thread(lambda: list(col.find({}).limit(20)))
        count = await asyncio.to_thread(col.estimated_document_count)

    except Exception as e:
        await q.edit_message_text(
            f"❌ Collection read failed:\n{e}",
            reply_markup=panel(),
        )
        client.close()
        return ConversationHandler.END
    finally:
        try:
            client.close()
        except Exception:
            pass

    fields = set()
    for doc in samples:
        fields.update(flatten_keys(doc))

    fields = rank_uid_fields(list(fields))

    if not fields:
        await q.edit_message_text(
            f"📂 Collection: {collection_name}\n"
            f"Documents: ~{count}\n\n"
            "❌ Sample documents me koi usable field nahi mili.",
            reply_markup=panel(),
        )
        return ConversationHandler.END

    # Keep Telegram keyboard manageable.
    fields = fields[:30]
    context.user_data["uid_field_choices"] = fields

    rows = chunk_buttons(fields, "pickuid", cols=2)
    rows.append([InlineKeyboardButton("❌ Cancel", callback_data="addcancel")])

    await q.edit_message_text(
        f"✅ Collection: {collection_name}\n"
        f"Approx documents: {count}\n\n"
        "Ab UID field choose karo.\n"
        "Likely fields upar rakhe gaye hain:",
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return CHOOSE_UID_FIELD


async def choose_uid_field(update, context):
    q = update.callback_query
    await q.answer()

    if not is_admin(update):
        return ConversationHandler.END

    try:
        idx = int(q.data.split(":", 1)[1])
        choices = context.user_data["uid_field_choices"]
        uid_field = choices[idx]
    except Exception:
        await q.edit_message_text("❌ UID field selection invalid.", reply_markup=panel())
        return ConversationHandler.END

    cfg = context.user_data["cfg"]
    cfg["uid_fields"] = [uid_field]
    cfg["enabled"] = True
    cfg["created_at"] = datetime.utcnow()
    cfg["updated_at"] = datetime.utcnow()

    db.bot_configs.update_one(
        {"bot_id": cfg["bot_id"]},
        {"$set": cfg},
        upsert=True,
    )

    await q.edit_message_text(
        f"⏳ Saving + importing...\n\n"
        f"DB: {cfg['source_db']}\n"
        f"Collection: {cfg['source_collection']}\n"
        f"UID field: {uid_field}"
    )

    try:
        await start_managed(cfg)

        text = (
            f"✅ Bot added successfully\n\n"
            f"Old: @{cfg['old_bot_username']}\n"
            f"New: @{cfg['new_bot']}\n"
            f"DB: {cfg['source_db']}\n"
            f"Collection: {cfg['source_collection']}\n"
            f"UID field: {uid_field}\n\n"
            f"📥 Import background me start ho gaya.\n"
            f"My Bots → bot → 📊 Live Status se progress dekho."
        )
    except Exception as e:
        log.exception("New bot startup failed")
        text = (
            "⚠️ Config save ho gayi, but bot start/import failed:\n\n"
            f"{e}"
        )

    for key in ("cfg", "collection_choices", "uid_field_choices"):
        context.user_data.pop(key, None)

    await q.edit_message_text(text, reply_markup=panel())
    return ConversationHandler.END


async def cancel_add(update, context):
    if update.callback_query:
        q = update.callback_query
        await q.answer()
        for key in ("cfg", "collection_choices", "uid_field_choices"):
            context.user_data.pop(key, None)
        await q.edit_message_text("❌ Add bot cancelled.", reply_markup=panel())
    else:
        for key in ("cfg", "collection_choices", "uid_field_choices"):
            context.user_data.pop(key, None)
        await update.message.reply_text("❌ Add bot cancelled.", reply_markup=panel())
    return ConversationHandler.END


def _import_users_blocking(cfg):
    source = MongoClient(cfg["source_mongo_uri"], serverSelectionTimeoutMS=15000)
    try:
        source.admin.command("ping")
        col = source[cfg["source_db"]][cfg["source_collection"]]
        scanned = found = invalid = 0
        ops = []
        cursor = col.find({}).batch_size(IMPORT_BATCH_SIZE)
        try:
            for doc in cursor:
                scanned += 1
                chat_id = None
                for field in cfg.get("uid_fields", []):
                    candidate = normalize_chat_id(dotted_get(doc, field))
                    if candidate is not None:
                        chat_id = candidate
                        break
                if chat_id is None or chat_id <= 0:
                    invalid += 1
                    continue
                found += 1
                ops.append(UpdateOne(
                    {"bot_id": cfg["bot_id"], "chat_id": chat_id},
                    {"$set": {
                        "bot_id": cfg["bot_id"],
                        "old_bot_username": cfg["old_bot_username"],
                        "new_bot_username": cfg["new_bot"],
                        "chat_id": chat_id,
                        "chat_type": "private",
                        "active": True,
                        "source_db": cfg["source_db"],
                        "source_collection": cfg["source_collection"],
                        "updated_at": datetime.utcnow(),
                    }, "$setOnInsert": {
                        "created_at": datetime.utcnow(),
                        "imported_from_old_db": True,
                    }}, upsert=True))
                if len(ops) >= IMPORT_BATCH_SIZE:
                    db.users.bulk_write(ops, ordered=False); ops = []
                if scanned % 5000 == 0:
                    log.info("IMPORT progress bot=%s scanned=%s found=%s invalid=%s", cfg["bot_id"], scanned, found, invalid)
        finally:
            cursor.close()
        if ops: db.users.bulk_write(ops, ordered=False)
        unique_saved = db.users.count_documents({"bot_id": cfg["bot_id"]})
        db.bot_configs.update_one({"bot_id": cfg["bot_id"]}, {"$set": {
            "last_import_at": datetime.utcnow(),
            "last_import_scanned": scanned,
            "last_import_found": found,
            "last_import_invalid": invalid,
            "last_import_unique_saved": unique_saved,
        }})
        return scanned, found, invalid, unique_saved
    finally:
        source.close()

async def import_users(cfg):
    return await asyncio.to_thread(_import_users_blocking, cfg)


async def old_bot_handler(update, context):
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user

    if not message or not chat:
        return

    # Migration responder is DM-only. Never reply/save from groups,
    # supergroups, or channels.
    if chat.type != "private":
        return

    cfg = configs.get(context.bot.id)
    if not cfg:
        return

    db.users.update_one(
        {"bot_id": context.bot.id, "chat_id": chat.id},
        {
            "$set": {
                "bot_id": context.bot.id,
                "old_bot_username": cfg["old_bot_username"],
                "new_bot_username": cfg["new_bot"],
                "chat_id": chat.id,
                "chat_type": "private",
                "telegram_user_id": user.id if user else None,
                "username": user.username if user else None,
                "first_name": user.first_name if user else None,
                "last_name": user.last_name if user else None,
                "active": True,
                "last_seen_at": datetime.utcnow(),
                "updated_at": datetime.utcnow(),
            },
            "$setOnInsert": {
                "created_at": datetime.utcnow(),
                "imported_from_old_db": False,
            },
        },
        upsert=True,
    )

    try:
        await message.reply_text(
            BROADCAST_TEXT,
            reply_markup=migrate_markup(cfg["new_bot"]),
        )
    except Exception:
        log.exception("Old bot reply failed")


async def start_managed(cfg):
    bot_id = int(cfg["bot_id"])
    if bot_id in running:
        return
    app = Application.builder().token(cfg["token"]).build()
    await app.initialize()
    await app.bot.delete_webhook(drop_pending_updates=False)
    info = await app.bot.get_me()
    cfg = dict(cfg)
    cfg["bot_id"] = info.id
    cfg["old_bot_username"] = info.username
    configs[info.id] = cfg
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.ALL, old_bot_handler))
    await app.start()
    await app.updater.start_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)
    running[info.id] = app
    await asyncio.to_thread(lambda: db.bot_configs.update_one(
        {"bot_id": info.id}, {"$set": {"enabled": True, "old_bot_username": info.username, "updated_at": datetime.utcnow()}}, upsert=True))
    log.info("MANAGED BOT started bot_id=%s @%s", info.id, info.username)
    start_import_job(info.id)

async def stop_managed(bot_id):
    for kind in ("broadcast", "custom", "import"):
        task = jobs.get(f"{kind}:{bot_id}")
        if task and not task.done(): task.cancel()
    app = running.pop(bot_id, None); configs.pop(bot_id, None)
    if not app: return
    if app.updater and app.updater.running: await app.updater.stop()
    if app.running: await app.stop()
    await app.shutdown()
    log.info("MANAGED BOT stopped bot_id=%s", bot_id)

async def send_one(app, chat_id, text, markup):
    for attempt in range(1, 4):
        try:
            await app.bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)
            return "sent"
        except RetryAfter as e:
            if attempt >= 3: return "failed"
            await asyncio.sleep(min(float(e.retry_after) + 1, 30))
        except Forbidden:
            return "blocked"
        except BadRequest:
            return "failed"
        except NetworkError:
            if attempt >= 3: return "failed"
            await asyncio.sleep(attempt * 2)
        except Exception as e:
            log.warning("SEND failed chat=%s attempt=%s err=%s", chat_id, attempt, e)
            return "failed"
    return "failed"

def _load_broadcast_ids(bot_id):
    return [int(r["chat_id"]) for r in db.users.find({
        "bot_id": bot_id, "active": True, "chat_id": {"$gt": 0},
        "$or": [{"chat_type": "private"}, {"chat_type": {"$exists": False}}]
    }, {"chat_id": 1}) if r.get("chat_id") is not None and int(r["chat_id"]) > 0]

def _save_broadcast_results(bot_id, results):
    if not results: return
    now = datetime.utcnow(); ops=[]
    for chat_id, status in results:
        fields={"last_broadcast_at": now, "last_broadcast_status": status}
        if status == "blocked": fields["active"] = False
        ops.append(UpdateOne({"bot_id": bot_id, "chat_id": chat_id}, {"$set": fields}))
    if ops: db.users.bulk_write(ops, ordered=False)

async def broadcast_bot(bot_id):
    app=running.get(bot_id); cfg=configs.get(bot_id)
    if not app or not cfg: raise RuntimeError("Managed bot is not running")
    ids=await asyncio.to_thread(_load_broadcast_ids, bot_id); total=len(ids); key=f"broadcast:{bot_id}"
    st=job_status.setdefault(key,{})
    st.update({"state":"running","done":0,"total":total,"sent":0,"blocked":0,"failed":0,"started_at":datetime.utcnow()})
    log.info("BROADCAST start bot_id=%s @%s total=%s concurrency=%s", bot_id, cfg.get("old_bot_username"), total, BROADCAST_CONCURRENCY)
    if not total: return (0,0,0)
    markup=migrate_markup(cfg["new_bot"]); sem=asyncio.Semaphore(BROADCAST_CONCURRENCY)
    async def one(cid):
        async with sem: return cid, await send_one(app,cid,BROADCAST_TEXT,markup)
    sent=blocked=failed=done=0; chunk_size=max(20,BROADCAST_CONCURRENCY*5)
    for off in range(0,total,chunk_size):
        results=await asyncio.gather(*(one(cid) for cid in ids[off:off+chunk_size]))
        await asyncio.to_thread(_save_broadcast_results, bot_id, results)
        for _,res in results:
            done+=1
            if res=="sent": sent+=1
            elif res=="blocked": blocked+=1
            else: failed+=1
        st.update({"done":done,"sent":sent,"blocked":blocked,"failed":failed})
        log.info("BROADCAST progress bot_id=%s %s/%s sent=%s blocked=%s failed=%s",bot_id,done,total,sent,blocked,failed)
        await asyncio.sleep(0)
    log.info("BROADCAST complete bot_id=%s sent=%s blocked=%s failed=%s",bot_id,sent,blocked,failed)
    return sent,blocked,failed

# Custom broadcasts are independent of the scheduled migration broadcasts.
# Bot API file_ids are bot-specific, so media is uploaded once with the managed bot.
CUSTOM_MEDIA_TYPES = ("photo", "video", "document", "animation", "audio", "voice", "video_note", "sticker")

def custom_kind(message):
    if message.text is not None: return "text"
    return next((kind for kind in CUSTOM_MEDIA_TYPES if getattr(message, kind, None)), None)

def custom_file(message, kind):
    obj = getattr(message, kind)
    return obj[-1] if kind == "photo" else obj

def custom_payload(message, kind):
    if kind == "text":
        return {"text": message.text, "entities": message.entities or None}
    kw = {}
    if kind in ("photo", "video", "document", "animation", "audio", "voice"):
        kw.update(caption=message.caption, caption_entities=message.caption_entities or None)
    if kind in ("photo", "video", "animation"):
        kw["has_spoiler"] = bool(getattr(message, "has_media_spoiler", False))
    if kind == "video":
        kw.update(supports_streaming=True, duration=message.video.duration,
                  width=message.video.width, height=message.video.height)
    if kind == "audio":
        kw.update(duration=message.audio.duration,
                  performer=message.audio.performer, title=message.audio.title)
    if kind == "voice": kw["duration"] = message.voice.duration
    if kind == "video_note":
        kw.update(duration=message.video_note.duration, length=message.video_note.length)
    if kind == "document": kw["disable_content_type_detection"] = False
    return kw

def sent_file_id(sent_message, kind):
    obj = custom_file(sent_message, kind)
    return obj.file_id

async def custom_send(bot, chat_id, kind, payload, file_ref=None):
    if kind == "text":
        return await bot.send_message(chat_id=chat_id, **payload)
    methods = {"photo": ("send_photo", "photo"), "video": ("send_video", "video"),
               "document": ("send_document", "document"), "animation": ("send_animation", "animation"),
               "audio": ("send_audio", "audio"), "voice": ("send_voice", "voice"),
               "video_note": ("send_video_note", "video_note"), "sticker": ("send_sticker", "sticker")}
    method, arg = methods[kind]
    return await getattr(bot, method)(chat_id=chat_id, **{arg: file_ref}, **payload)

async def custom_one(bot, chat_id, kind, payload, ref):
    for attempt in range(3):
        try:
            result = await custom_send(bot, chat_id, kind, payload, ref)
            return "sent", result
        except RetryAfter as e:
            if attempt == 2: break
            await asyncio.sleep(min(float(e.retry_after) + 1, 60))
        except Forbidden:
            return "blocked", None
        except (BadRequest, NetworkError) as e:
            if isinstance(e, BadRequest): return "failed", None
            if attempt == 2: break
            await asyncio.sleep(2 * (attempt + 1))
        except Exception as e:
            log.warning("CUSTOM send failed bot=%s chat=%s err=%s", bot.id, chat_id, e)
            break
    return "failed", None

def custom_progress_text(bot_id, status):
    done = status.get("done", 0); total = status.get("total", 0)
    percent = (100 * done // total) if total else 0
    return (f"📨 Custom Broadcast — bot {bot_id}\n"
            f"Status: {status.get('state', 'starting')}\n"
            f"📊 {done}/{total} ({percent}%)\n"
            f"✅ Sent: {status.get('sent', 0)}\n"
            f"🚫 Blocked: {status.get('blocked', 0)}\n"
            f"❌ Failed: {status.get('failed', 0)}")

async def custom_broadcast_job(bot_id, message, progress_chat_id):
    app = running.get(bot_id)
    if not app: raise RuntimeError("Managed bot is not running")
    kind = custom_kind(message)
    if not kind: raise ValueError("Unsupported message type")
    key = f"custom:{bot_id}"
    ids = await asyncio.to_thread(_load_broadcast_ids, bot_id)
    st = job_status[key]
    st.update(state="running", total=len(ids), started_at=datetime.utcnow())
    progress = None
    last_progress = 0.0
    async def notify(force=False):
        nonlocal progress, last_progress
        now = asyncio.get_running_loop().time()
        if not force and now - last_progress < 3: return
        last_progress = now
        txt = custom_progress_text(bot_id, st)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🛑 Cancel Broadcast", callback_data=f"ccancel:{bot_id}")],
                                   [InlineKeyboardButton("🔄 Refresh", callback_data=f"cstatus:{bot_id}")]])
        try:
            if progress is None:
                progress = await master_bot_ref.send_message(progress_chat_id, txt, reply_markup=kb)
            else:
                await progress.edit_text(txt, reply_markup=kb)
        except BadRequest: pass
        except Exception as e: log.warning("Progress update failed: %s", e)
    local_path = None
    temp_dir = None
    try:
        await notify(True)
        payload = custom_payload(message, kind)
        file_ref = None
        if kind != "text" and ids:
            file = await master_bot_ref.get_file(custom_file(message, kind).file_id)
            original_name = Path(getattr(custom_file(message, kind), "file_name", "") or "media.bin").name
            temp_dir = tempfile.mkdtemp(prefix="custom_bc_")
            local_path = str(Path(temp_dir) / original_name)
            await file.download_to_drive(custom_path=local_path)
            file_ref = local_path
        sent = blocked = failed = done = 0
        # First successful upload returns a managed-bot-specific file_id.
        # Retain it so remaining recipients do not require separate uploads.
        if ids and kind != "text":
            first_index = 0
            for i, cid in enumerate(ids):
                with open(local_path, "rb") as fh:
                    result, delivered = await custom_one(app.bot, cid, kind, payload, fh)
                first_index = i + 1
                await asyncio.to_thread(_save_broadcast_results, bot_id, [(cid, result)])
                done += 1
                if result == "sent":
                    sent += 1
                    file_ref = sent_file_id(delivered, kind)
                elif result == "blocked": blocked += 1
                else: failed += 1
                st.update(done=done, sent=sent, blocked=blocked, failed=failed)
                await notify()
                if result == "sent": break
            ids = ids[first_index:]
        sem = asyncio.Semaphore(BROADCAST_CONCURRENCY)
        async def one(cid):
            async with sem:
                result, _ = await custom_one(app.bot, cid, kind, payload, file_ref)
                return cid, result
        chunk_size = max(20, BROADCAST_CONCURRENCY * 5)
        for off in range(0, len(ids), chunk_size):
            results = await asyncio.gather(*(one(cid) for cid in ids[off:off + chunk_size]))
            await asyncio.to_thread(_save_broadcast_results, bot_id, results)
            for cid, result in results:
                done += 1
                if result == "sent": sent += 1
                elif result == "blocked": blocked += 1
                else: failed += 1
            st.update(done=done, sent=sent, blocked=blocked, failed=failed)
            await notify()
        st["state"] = "done"
        await notify(True)
        return sent, blocked, failed
    except asyncio.CancelledError:
        st["state"] = "cancelled"
        await notify(True)
        raise
    except Exception:
        st["state"] = "error"
        await notify(True)
        raise
    finally:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)

master_bot_ref = None

async def custom_message_input(update, context):
    if not is_admin(update): return
    bot_id = context.user_data.get("custom_waiting")
    if not bot_id: return
    if update.message.text and update.message.text.strip() == "/cancel":
        context.user_data.pop("custom_waiting", None)
        await update.message.reply_text("✅ Custom broadcast cancelled before sending.")
        return
    msg = update.message
    if not custom_kind(msg) or msg.media_group_id:
        await msg.reply_text("Send one text, photo, video, document, audio, voice, animation, sticker or video note. Albums are not supported in this mode.")
        return
    context.user_data.pop("custom_waiting", None)
    context.user_data["custom_pending"] = (bot_id, msg)
    await msg.reply_text("📨 Message received. Formatting/caption will be preserved.\n\nConfirm broadcast to ALL active private users of this bot?",
                         reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Send Now", callback_data=f"cconfirm:{bot_id}"), InlineKeyboardButton("❌ Discard", callback_data="cdiscard")]]))

async def import_job(bot_id):
    cfg=await asyncio.to_thread(db.bot_configs.find_one,{"bot_id":bot_id})
    if not cfg: raise RuntimeError("Bot config not found")
    key=f"import:{bot_id}"; job_status[key]={"state":"running","started_at":datetime.utcnow()}
    log.info("IMPORT start bot_id=%s db=%s collection=%s",bot_id,cfg.get("source_db"),cfg.get("source_collection"))
    result=await import_users(cfg)
    scanned,found,invalid,unique=result
    job_status[key].update({"scanned":scanned,"found":found,"invalid":invalid,"unique_saved":unique})
    log.info("IMPORT complete bot_id=%s scanned=%s found=%s invalid=%s unique=%s",bot_id,scanned,found,invalid,unique)
    return result

async def broadcast_job(bot_id): return await broadcast_bot(bot_id)

def _start_job(key,factory,initial):
    cur=jobs.get(key)
    if cur and not cur.done(): return False
    job_status[key]=dict(initial)
    async def runner():
        try:
            result=await factory(); st=job_status.setdefault(key,{})
            st.update({"state":"done","result":result,"finished_at":datetime.utcnow()})
        except asyncio.CancelledError:
            job_status.setdefault(key,{})["state"]="cancelled"; log.info("JOB cancelled key=%s",key); raise
        except Exception as e:
            st=job_status.setdefault(key,{}); st.update({"state":"error","error":str(e),"finished_at":datetime.utcnow()}); log.exception("JOB failed key=%s",key)
        finally:
            jobs.pop(key,None)
    jobs[key]=asyncio.create_task(runner(),name=key); log.info("JOB scheduled key=%s",key); return True

def start_broadcast_job(bot_id):
    return _start_job(f"broadcast:{bot_id}",lambda:broadcast_job(bot_id),{"state":"starting","done":0,"total":0,"sent":0,"blocked":0,"failed":0})
def start_import_job(bot_id):
    return _start_job(f"import:{bot_id}",lambda:import_job(bot_id),{"state":"starting"})

def format_job_status(bot_id):
    parts=[]; b=job_status.get(f"broadcast:{bot_id}")
    if b:
        s=b.get("state","?")
        if s in ("starting","running"):
            total=int(b.get("total",0) or 0); done=int(b.get("done",0) or 0); pct=done*100//total if total else 0
            parts.append(f"📣 Broadcast: {s}\nProgress: {done}/{total} ({pct}%)\n✅ Sent: {b.get('sent',0)} | 🚫 Blocked: {b.get('blocked',0)} | ❌ Failed: {b.get('failed',0)}")
        elif s=="done":
            r=b.get("result") or (0,0,0); parts.append(f"✅ Last broadcast complete\nSent: {r[0]} | Blocked: {r[1]} | Failed: {r[2]}")
        elif s=="error": parts.append(f"❌ Broadcast error: {b.get('error','unknown')}")
        elif s=="cancelled": parts.append("🛑 Broadcast cancelled")
    custom=job_status.get(f"custom:{bot_id}")
    if custom: parts.append(custom_progress_text(bot_id,custom))
    imp=job_status.get(f"import:{bot_id}")
    if imp:
        s=imp.get("state","?")
        if s in ("starting","running"): parts.append(f"📥 Import: {s}")
        elif s=="done":
            r=imp.get("result") or (0,0,0,0); parts.append(f"✅ Last import\nScanned: {r[0]} | IDs: {r[1]} | Invalid: {r[2]} | Unique: {r[3]}")
        elif s=="error": parts.append(f"❌ Import error: {imp.get('error','unknown')}")
    return "\n\n".join(parts) if parts else "⚪ No job started yet"

def bot_menu_markup(bot_id):
    return InlineKeyboardMarkup([[InlineKeyboardButton("📣 Broadcast",callback_data=f"bc:{bot_id}"),InlineKeyboardButton("✉️ Custom Broadcast",callback_data=f"custom:{bot_id}")],[InlineKeyboardButton("📊 Live Status",callback_data=f"status:{bot_id}")],[InlineKeyboardButton("📥 Re-import",callback_data=f"imp:{bot_id}"),InlineKeyboardButton("🔄 Refresh",callback_data=f"bot:{bot_id}")],[InlineKeyboardButton("🛑 Stop",callback_data=f"stop:{bot_id}"),InlineKeyboardButton("🗑 Remove",callback_data=f"rm:{bot_id}")],[InlineKeyboardButton("⬅️ Back",callback_data="list")]])

async def render_bot_page(q,bot_id):
    cfg=await asyncio.to_thread(db.bot_configs.find_one,{"bot_id":bot_id})
    if not cfg: return await q.edit_message_text("Bot config nahi mili.",reply_markup=panel())
    users,active=await asyncio.gather(asyncio.to_thread(db.users.count_documents,{"bot_id":bot_id}),asyncio.to_thread(db.users.count_documents,{"bot_id":bot_id,"active":True,"chat_id":{"$gt":0}}))
    text=(f"{'🟢 Running' if bot_id in running else '🔴 Stopped'}\n\nOld: @{cfg.get('old_bot_username','-')}\nNew: @{cfg.get('new_bot','-')}\nDB: {cfg.get('source_db','-')}\nCollection: {cfg.get('source_collection','-')}\nUID: {', '.join(cfg.get('uid_fields',[]))}\n\n👥 Users: {users}\n✅ Active: {active}\n📥 Last import IDs: {cfg.get('last_import_found','-')}\n\n{format_job_status(bot_id)}")
    await q.edit_message_text(text,reply_markup=bot_menu_markup(bot_id))


async def menu_callback(update, context):
    q=update.callback_query
    if not is_admin(update):
        try: await q.answer("Not authorized",show_alert=True)
        except Exception: pass
        return
    data=q.data or ""
    try: await q.answer("OK",cache_time=0)
    except Exception: pass
    log.info("MASTER callback user=%s data=%s",update.effective_user.id,data)
    if data=="panel":
        await q.edit_message_text("🛠 Telegram Migration Master",reply_markup=panel()); return
    if data=="sudo_menu":
        if not is_owner(update):
            await q.edit_message_text("⛔ Sirf owner sudo users manage kar sakta hai.",reply_markup=panel()); return
        await q.edit_message_text(sudo_menu_text(),reply_markup=sudo_menu_markup()); return
    if data.startswith("sudorm:"):
        if not is_owner(update):
            await q.edit_message_text("⛔ Sirf owner sudo users manage kar sakta hai.",reply_markup=panel()); return
        uid=int(data.split(":",1)[1])
        sudo_users.discard(uid)
        await asyncio.to_thread(db.sudo_users.delete_one,{"user_id":uid})
        await q.edit_message_text(f"🗑 {uid} sudo list se hata diya gaya.\n\n{sudo_menu_text()}",reply_markup=sudo_menu_markup()); return
    if data=="list":
        bots=await asyncio.to_thread(lambda:list(db.bot_configs.find({}).sort("created_at",1)))
        if not bots: await q.edit_message_text("Abhi koi bot add nahi hai.",reply_markup=panel()); return
        rows=[[InlineKeyboardButton(("🟢" if i["bot_id"] in running else "🔴")+f" @{i.get('old_bot_username',i['bot_id'])}",callback_data=f"bot:{i['bot_id']}")] for i in bots]
        rows.append([InlineKeyboardButton("⬅️ Back",callback_data="panel")]); await q.edit_message_text("📋 Managed Bots",reply_markup=InlineKeyboardMarkup(rows)); return
    if data=="reload":
        async def reload_all():
            cfgs=await asyncio.to_thread(lambda:list(db.bot_configs.find({"enabled":True})))
            for cfg in cfgs:
                try: await start_managed(cfg)
                except Exception: log.exception("Reload failed bot_id=%s",cfg.get("bot_id"))
        ok=_start_job("reload:all",reload_all,{"state":"starting"})
        await q.edit_message_text("🔄 Reload background me start ho gaya." if ok else "⚠️ Reload already running.",reply_markup=panel()); return
    if data=="broadcast_all":
        started=already=0
        for bot_id in list(running):
            if start_broadcast_job(bot_id): started+=1
            else: already+=1
        await q.edit_message_text(f"📣 Broadcast jobs scheduled.\n\nStarted: {started}\nAlready running: {already}\n\nMy Bots → bot → 📊 Live Status",reply_markup=panel()); return
    if data == "cdiscard":
        context.user_data.pop("custom_pending", None)
        await q.edit_message_text("❌ Custom broadcast discarded.", reply_markup=panel()); return
    if data.startswith("custom:"):
        bot_id = int(data.split(":", 1)[1])
        if bot_id not in running:
            await q.edit_message_text("❌ Bot is stopped. Reload it first.", reply_markup=panel()); return
        context.user_data["custom_waiting"] = bot_id
        context.user_data.pop("custom_pending", None)
        await q.edit_message_text("✉️ Send the exact message you want to broadcast to this chat now.\n\nText formatting, links, captions, and supported single-file media will be kept.\n/cancel to abort."); return
    if data.startswith("cconfirm:"):
        bot_id = int(data.split(":", 1)[1]); pending = context.user_data.get("custom_pending")
        if not pending or pending[0] != bot_id:
            await q.edit_message_text("⚠️ No pending message. Start a new custom broadcast.", reply_markup=panel()); return
        if bot_id not in running:
            await q.edit_message_text("❌ Bot is stopped.", reply_markup=panel()); return
        key = f"custom:{bot_id}"
        if jobs.get(key) and not jobs[key].done():
            await q.edit_message_text("⚠️ A custom broadcast is already running.", reply_markup=panel()); return
        msg = pending[1]
        context.user_data.pop("custom_pending", None)
        ok = _start_job(key, lambda: custom_broadcast_job(bot_id, msg, q.message.chat_id),
                        {"state":"starting", "done":0,"total":0,"sent":0,"blocked":0,"failed":0})
        await q.edit_message_text("✅ Custom broadcast started. Live progress will appear here." if ok else "⚠️ Already running.", reply_markup=panel()); return
    if data.startswith("cstatus:"):
        bot_id = int(data.split(":", 1)[1]); st = job_status.get(f"custom:{bot_id}", {"state":"not started"})
        await q.message.reply_text(custom_progress_text(bot_id, st), reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🛑 Cancel", callback_data=f"ccancel:{bot_id}")]])); return
    if data.startswith("ccancel:"):
        bot_id = int(data.split(":", 1)[1]); task = jobs.get(f"custom:{bot_id}")
        if task and not task.done():
            task.cancel()
            await q.message.reply_text("🛑 Cancel requested. Already sent messages cannot be recalled.")
        else: await q.message.reply_text("No active custom broadcast.")
        return
    if data.startswith("bot:") or data.startswith("status:"):
        await render_bot_page(q,int(data.split(":",1)[1])); return
    if ":" not in data:
        await q.edit_message_text("Unknown action.",reply_markup=panel()); return
    action,raw=data.split(":",1); bot_id=int(raw)
    if action=="bc":
        if bot_id not in running:
            await q.edit_message_text("❌ Ye bot running nahi hai. Reload karo.",reply_markup=panel()); return
        ok=start_broadcast_job(bot_id)
        await q.edit_message_text("📣 Broadcast STARTED in background." if ok else "⚠️ Broadcast already running.",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📊 Live Status",callback_data=f"status:{bot_id}")],[InlineKeyboardButton("⬅️ Main Panel",callback_data="panel")]])); return
    if action=="imp":
        ok=start_import_job(bot_id)
        await q.edit_message_text("📥 Re-import STARTED in background." if ok else "⚠️ Import already running.",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📊 Live Status",callback_data=f"status:{bot_id}")],[InlineKeyboardButton("⬅️ Main Panel",callback_data="panel")]])); return
    if action=="stop":
        await stop_managed(bot_id); await asyncio.to_thread(db.bot_configs.update_one,{"bot_id":bot_id},{"$set":{"enabled":False}}); await q.edit_message_text("🛑 Bot stopped.",reply_markup=panel()); return
    if action=="rm":
        await stop_managed(bot_id); await asyncio.to_thread(db.bot_configs.delete_one,{"bot_id":bot_id}); await q.edit_message_text("🗑 Bot config removed.\nImported users retained.",reply_markup=panel()); return
    await q.edit_message_text("Unknown action.",reply_markup=panel())


def seconds_until_daily():
    tz = ZoneInfo(TIMEZONE)
    now = datetime.now(tz)
    hour, minute = map(int, BROADCAST_TIME.split(":"))
    target = now.replace(
        hour=hour,
        minute=minute,
        second=0,
        microsecond=0,
    )
    if target <= now:
        target += timedelta(days=1)
    return max(1, (target - now).total_seconds())


async def daily_loop():
    while True:
        await asyncio.sleep(seconds_until_daily())
        started=sum(1 for bid in list(running) if start_broadcast_job(bid))
        log.info("DAILY broadcast scheduled bots=%s",started)


async def start_web():
    async def health(request):
        return web.json_response({
            "status": "ok",
            "running_bots": len(running),
        })

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()


async def status_cmd(update, context):
    if not is_admin(update): return
    lines=["📊 Background Jobs"]
    if not job_status: lines.append("No jobs yet.")
    for key,st in sorted(job_status.items()):
        if key.startswith("broadcast:"):
            lines.append(f"{key}: {st.get('state','?')} {st.get('done',0)}/{st.get('total',0)} sent={st.get('sent',0)} blocked={st.get('blocked',0)} failed={st.get('failed',0)}")
        else: lines.append(f"{key}: {st.get('state','?')}")
    await update.message.reply_text("\n".join(lines)[:4000])


async def main():
    global mongo, db, master_bot_ref

    if not MASTER_BOT_TOKEN:
        raise RuntimeError("MASTER_BOT_TOKEN missing")
    if not ADMIN_USER_ID:
        raise RuntimeError("ADMIN_USER_ID missing")
    if not DEST_MONGO_URI:
        raise RuntimeError("DEST_MONGO_URI missing")

    mongo = MongoClient(
        DEST_MONGO_URI,
        serverSelectionTimeoutMS=15000,
    )
    await asyncio.to_thread(mongo.admin.command, "ping")
    db = mongo[DEST_DB]

    db.users.create_index(
        [("bot_id", 1), ("chat_id", 1)],
        unique=True,
    )
    db.bot_configs.create_index("bot_id", unique=True)
    db.sudo_users.create_index("user_id", unique=True)

    sudo_docs = await asyncio.to_thread(lambda: list(db.sudo_users.find({})))
    sudo_users.update(d["user_id"] for d in sudo_docs if "user_id" in d)
    log.info("SUDO users loaded: %s", sorted(sudo_users))

    # Safety cleanup for older versions that may have imported group/channel IDs.
    db.users.update_many(
        {"chat_id": {"$lte": 0}},
        {"$set": {"active": False, "chat_type": "non_private"}},
    )

    await start_web()

    master = Application.builder().token(MASTER_BOT_TOKEN).build()
    master_bot_ref = master.bot

    add_conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(add_start, pattern=r"^add$")
        ],
        states={
            ADD_TOKEN: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, take_token)
            ],
            ADD_NEW_BOT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, take_new_bot)
            ],
            ADD_SOURCE_MONGO: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, take_source_mongo)
            ],
            ADD_SOURCE_DB: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, take_source_db)
            ],
            CHOOSE_COLLECTION: [
                CallbackQueryHandler(
                    choose_collection,
                    pattern=r"^pickcol:\d+$",
                ),
                CallbackQueryHandler(
                    cancel_add,
                    pattern=r"^addcancel$",
                ),
            ],
            CHOOSE_UID_FIELD: [
                CallbackQueryHandler(
                    choose_uid_field,
                    pattern=r"^pickuid:\d+$",
                ),
                CallbackQueryHandler(
                    cancel_add,
                    pattern=r"^addcancel$",
                ),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_add)],
        allow_reentry=True,
    )

    master.add_handler(CommandHandler("start", start_cmd))
    master.add_handler(CommandHandler("status", status_cmd))
    master.add_handler(CommandHandler("addsudo", addsudo_cmd))
    master.add_handler(CommandHandler("delsudo", delsudo_cmd))
    master.add_handler(CommandHandler("sudolist", sudo_list_cmd))
    master.add_handler(add_conv)
    master.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, custom_message_input))
    master.add_handler(CommandHandler("cancel", custom_message_input))
    master.add_handler(
        CallbackQueryHandler(
            menu_callback,
            pattern=r"^(panel|list|reload|broadcast_all|bot:\d+|status:\d+|bc:\d+|custom:\d+|cconfirm:\d+|cdiscard|cstatus:\d+|ccancel:\d+|imp:\d+|stop:\d+|rm:\d+|sudo_menu|sudorm:\d+)$",
        )
    )

    await master.initialize()
    await master.bot.delete_webhook(drop_pending_updates=False)
    await master.start()
    await master.updater.start_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=False,
    )

    saved_cfgs = await asyncio.to_thread(lambda: list(db.bot_configs.find({"enabled": True})))
    for cfg in saved_cfgs:
        try:
            await start_managed(cfg)
        except Exception:
            log.exception("Saved bot start failed bot_id=%s", cfg.get("bot_id"))

    daily_task = asyncio.create_task(daily_loop())

    try:
        await asyncio.Event().wait()
    finally:
        daily_task.cancel()

        for bot_id in list(running):
            await stop_managed(bot_id)

        if master.updater and master.updater.running:
            await master.updater.stop()
        if master.running:
            await master.stop()
        await master.shutdown()
        mongo.close()


if __name__ == "__main__":
    asyncio.run(main())
