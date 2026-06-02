"""
Telegram Userbot Management Panel
=================================

A glass (inline) button panel bot that:
  - adds multiple user accounts (login by phone + code, with 2FA support)
  - stores each login session safely in SQLite
  - sends one shared, pre-configured content (text / photo / file + caption)
    to the MUTUAL contacts of a chosen account
  - processes sends one account at a time (sequential queue)
  - asks for confirmation before sending and can be stopped mid-way
  - silently survives Telegram FloodWait
  - reports every event to a log group

Only the OWNER (your numeric Telegram ID) can use the panel.
"""
import asyncio
import os
from datetime import datetime

from telethon import TelegramClient, events, Button
from telethon.sessions import StringSession
from telethon.errors import (
    SessionPasswordNeededError,
    PhoneCodeInvalidError,
    PhoneCodeExpiredError,
    FloodWaitError,
    PhoneNumberInvalidError,
)
from telethon.tl.functions.contacts import GetContactsRequest

import config
import db

MEDIA_DIR = os.path.join(os.path.dirname(__file__), "data", "media")
os.makedirs(MEDIA_DIR, exist_ok=True)


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# The panel bot itself
bot = TelegramClient("data/panel_bot", config.API_ID, config.API_HASH)

# Per-owner conversation state, e.g. {"step": "await_phone"}
state: dict = {}
# Login clients that are mid-flow (waiting for code / password)
pending: dict = {}
# Sequential send queue + stop flags
send_queue: "asyncio.Queue[int]" = asyncio.Queue()
stop_flags: dict = {}


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def is_owner(event) -> bool:
    return event.sender_id == config.OWNER_ID


async def log(text: str):
    """Send a report to the log group (never crash the bot if it fails)."""
    try:
        await bot.send_message(config.LOG_GROUP_ID, text)
    except Exception as e:  # noqa: BLE001
        print(f"[log error] {e}")


def split_contacts(users):
    """Separate mutual (two-way) from one-way contacts."""
    mutual = [u for u in users if getattr(u, "mutual_contact", False)]
    oneway = [
        u
        for u in users
        if getattr(u, "contact", False) and not getattr(u, "mutual_contact", False)
    ]
    return mutual, oneway


def main_menu():
    return [
        [Button.inline("➕ افزودن اکانت", b"add_account")],
        [Button.inline("👥 مدیریت اکانت‌ها", b"manage_accounts")],
        [Button.inline("⚙️ تنظیم محتوای ارسالی", b"set_content")],
        [Button.inline("💾 بکاپ گرفتن", b"backup")],
    ]


def content_summary(content: dict) -> str:
    ct = content.get("content_type")
    if not ct:
        return "هنوز محتوایی تنظیم نشده ❌"
    if ct == "text":
        return f"📝 متن:\n{content.get('content_text') or ''}"
    label = "🖼 عکس" if ct == "photo" else "📎 فایل"
    cap = content.get("content_text")
    return f"{label}" + (f"\n📝 کپشن: {cap}" if cap else " (بدون کپشن)")


# --------------------------------------------------------------------------- #
# /start and main menu
# --------------------------------------------------------------------------- #
@bot.on(events.NewMessage(pattern="/start"))
async def start_handler(event):
    if not is_owner(event):
        await event.respond("⛔ شما به این ربات دسترسی ندارید.")
        return
    state.pop(config.OWNER_ID, None)
    await event.respond(
        "👋 خوش آمدی به پنل مدیریت اکانت‌ها.\nیکی از گزینه‌ها را انتخاب کن:",
        buttons=main_menu(),
    )


@bot.on(events.CallbackQuery(data=b"home"))
async def home_cb(event):
    if not is_owner(event):
        return
    state.pop(config.OWNER_ID, None)
    await event.edit("👋 منوی اصلی:", buttons=main_menu())


@bot.on(events.CallbackQuery(data=b"cancel"))
async def cancel_cb(event):
    if not is_owner(event):
        return
    # Clean up any half-finished login client
    p = pending.pop(config.OWNER_ID, None)
    if p:
        try:
            await p["client"].disconnect()
        except Exception:  # noqa: BLE001
            pass
    state.pop(config.OWNER_ID, None)
    await event.edit("لغو شد. منوی اصلی:", buttons=main_menu())


# --------------------------------------------------------------------------- #
# Add account
# --------------------------------------------------------------------------- #
@bot.on(events.CallbackQuery(data=b"add_account"))
async def add_account_cb(event):
    if not is_owner(event):
        return
    state[config.OWNER_ID] = {"step": "await_phone"}
    await event.edit(
        "📱 شماره اکانت را همراه کد کشور بفرست.\nمثال: `+989121234567`",
        buttons=[[Button.inline("🔙 لغو", b"cancel")]],
    )


# --------------------------------------------------------------------------- #
# Manage accounts
# --------------------------------------------------------------------------- #
@bot.on(events.CallbackQuery(data=b"manage_accounts"))
async def manage_cb(event):
    if not is_owner(event):
        return
    accounts = db.list_accounts()
    if not accounts:
        await event.edit(
            "هیچ اکانتی اضافه نشده. اول یک اکانت اضافه کن.",
            buttons=[[Button.inline("➕ افزودن اکانت", b"add_account")],
                     [Button.inline("🔙 بازگشت", b"home")]],
        )
        return
    buttons = []
    for i, acc in enumerate(accounts, start=1):
        mark = "" if acc["status"] == "active" else " ⚠️"
        buttons.append([Button.inline(f"{i}- {acc['phone']}{mark}", f"acc_{acc['id']}".encode())])
    buttons.append([Button.inline("🔙 بازگشت", b"home")])
    await event.edit("📋 اکانت‌های شما:", buttons=buttons)


@bot.on(events.CallbackQuery(pattern=b"acc_(\\d+)"))
async def account_menu_cb(event):
    if not is_owner(event):
        return
    account_id = int(event.pattern_match.group(1))
    acc = db.get_account(account_id)
    if not acc:
        await event.answer("اکانت پیدا نشد.", alert=True)
        return
    status = "فعال ✅" if acc["status"] == "active" else "غیرفعال ⚠️"
    text = (
        f"👤 اکانت: {acc['name'] or '-'}\n"
        f"📱 شماره: {acc['phone']}\n"
        f"🆔 آیدی: {acc['user_id']}\n"
        f"📅 افزوده‌شده: {acc['added_at']}\n"
        f"وضعیت: {status}"
    )
    buttons = [
        [Button.inline("🚀 شروع ارسال", f"send_{account_id}".encode())],
        [Button.inline("🗑 حذف اکانت", f"del_{account_id}".encode())],
        [Button.inline("🔙 بازگشت", b"manage_accounts")],
    ]
    await event.edit(text, buttons=buttons)


# --------------------------------------------------------------------------- #
# Delete account (with confirmation)
# --------------------------------------------------------------------------- #
@bot.on(events.CallbackQuery(pattern=b"del_(\\d+)"))
async def delete_confirm_cb(event):
    if not is_owner(event):
        return
    account_id = int(event.pattern_match.group(1))
    await event.edit(
        "آیا از حذف این اکانت مطمئنی؟",
        buttons=[
            [Button.inline("✅ بله، حذف کن", f"delyes_{account_id}".encode())],
            [Button.inline("🔙 خیر", f"acc_{account_id}".encode())],
        ],
    )


@bot.on(events.CallbackQuery(pattern=b"delyes_(\\d+)"))
async def delete_do_cb(event):
    if not is_owner(event):
        return
    account_id = int(event.pattern_match.group(1))
    acc = db.get_account(account_id)
    db.delete_account(account_id)
    if acc:
        await log(f"🗑 اکانت حذف شد\n📱 شماره: {acc['phone']}\n📅 تاریخ: {now()}")
    await event.edit("اکانت حذف شد. ✅", buttons=[[Button.inline("🔙 بازگشت", b"manage_accounts")]])


# --------------------------------------------------------------------------- #
# Set shared content
# --------------------------------------------------------------------------- #
@bot.on(events.CallbackQuery(data=b"set_content"))
async def set_content_cb(event):
    if not is_owner(event):
        return
    current = content_summary(db.get_content())
    state[config.OWNER_ID] = {"step": "await_content"}
    await event.edit(
        "⚙️ محتوای فعلی:\n\n"
        f"{current}\n\n"
        "حالا محتوای جدید را بفرست (متن، یا عکس/فایل با کپشن دلخواه). "
        "همین یک‌بار ست می‌شود و ذخیره می‌ماند.",
        buttons=[[Button.inline("🔙 لغو", b"cancel")]],
    )


# --------------------------------------------------------------------------- #
# Start sending (confirmation step)
# --------------------------------------------------------------------------- #
@bot.on(events.CallbackQuery(pattern=b"send_(\\d+)"))
async def send_confirm_cb(event):
    if not is_owner(event):
        return
    account_id = int(event.pattern_match.group(1))
    acc = db.get_account(account_id)
    if not acc:
        await event.answer("اکانت پیدا نشد.", alert=True)
        return
    content = db.get_content()
    if not content.get("content_type"):
        await event.answer("اول محتوای ارسالی را تنظیم کن.", alert=True)
        return
    await event.edit(
        f"🚀 شروع ارسال با اکانت {acc['phone']}؟\n\n"
        f"محتوایی که ارسال می‌شود:\n{content_summary(content)}\n\n"
        "مطمئنی؟",
        buttons=[
            [Button.inline("✅ بله، شروع کن", f"go_{account_id}".encode())],
            [Button.inline("🔙 خیر", f"acc_{account_id}".encode())],
        ],
    )


@bot.on(events.CallbackQuery(pattern=b"go_(\\d+)"))
async def send_go_cb(event):
    if not is_owner(event):
        return
    account_id = int(event.pattern_match.group(1))
    stop_flags[account_id] = False
    await send_queue.put(account_id)
    await event.edit(
        "✅ در صف ارسال قرار گرفت. گزارش‌ها در گروه لاگ می‌آید.",
        buttons=[
            [Button.inline("⏹ توقف این ارسال", f"stop_{account_id}".encode())],
            [Button.inline("🔙 بازگشت", b"manage_accounts")],
        ],
    )


@bot.on(events.CallbackQuery(pattern=b"stop_(\\d+)"))
async def stop_cb(event):
    if not is_owner(event):
        return
    account_id = int(event.pattern_match.group(1))
    stop_flags[account_id] = True
    await event.answer("درخواست توقف ثبت شد. بعد از پیام جاری متوقف می‌شود.", alert=True)


# --------------------------------------------------------------------------- #
# Backup
# --------------------------------------------------------------------------- #
@bot.on(events.CallbackQuery(data=b"backup"))
async def backup_cb(event):
    if not is_owner(event):
        return
    if os.path.exists(db.DB_PATH):
        await bot.send_file(config.OWNER_ID, db.DB_PATH, caption=f"💾 بکاپ دیتابیس - {now()}")
        await event.answer("بکاپ ارسال شد.")
    else:
        await event.answer("هنوز دیتابیسی وجود ندارد.", alert=True)


# --------------------------------------------------------------------------- #
# Text / media messages drive the active conversation step
# --------------------------------------------------------------------------- #
@bot.on(events.NewMessage)
async def message_router(event):
    if not is_owner(event):
        return
    if event.raw_text.startswith("/start"):
        return  # handled elsewhere

    st = state.get(config.OWNER_ID)
    if not st:
        return
    step = st.get("step")

    if step == "await_phone":
        await handle_phone(event)
    elif step == "await_code":
        await handle_code(event)
    elif step == "await_password":
        await handle_password(event)
    elif step == "await_content":
        await handle_content(event)


async def handle_phone(event):
    phone = event.raw_text.strip().replace(" ", "")
    client = TelegramClient(StringSession(), config.API_ID, config.API_HASH)
    try:
        await client.connect()
        sent = await client.send_code_request(phone)
    except PhoneNumberInvalidError:
        await event.respond("❌ شماره نامعتبر است. دوباره با کد کشور بفرست (مثل +98...).")
        await client.disconnect()
        return
    except Exception as e:  # noqa: BLE001
        await event.respond(f"❌ خطا در ارسال کد: {e}")
        await client.disconnect()
        return
    pending[config.OWNER_ID] = {"client": client, "phone": phone, "hash": sent.phone_code_hash}
    state[config.OWNER_ID] = {"step": "await_code"}
    await event.respond(
        "📩 کد تأیید برای اکانت ارسال شد.\n"
        "کد را بفرست. برای جلوگیری از باطل‌شدن کد، آن را به‌صورت `a1 2 3 4 5` (با فاصله) "
        "یا با کاراکتر دیگری بین ارقام بفرست.",
        buttons=[[Button.inline("🔙 لغو", b"cancel")]],
    )


async def handle_code(event):
    p = pending.get(config.OWNER_ID)
    if not p:
        state.pop(config.OWNER_ID, None)
        return
    code = "".join(ch for ch in event.raw_text if ch.isdigit())
    try:
        await p["client"].sign_in(phone=p["phone"], code=code, phone_code_hash=p["hash"])
    except SessionPasswordNeededError:
        state[config.OWNER_ID] = {"step": "await_password"}
        await event.respond(
            "🔐 این اکانت رمز دومرحله‌ای دارد. رمز را بفرست.",
            buttons=[[Button.inline("🔙 لغو", b"cancel")]],
        )
        return
    except (PhoneCodeInvalidError, PhoneCodeExpiredError):
        await event.respond("❌ کد اشتباه یا منقضی است. دوباره کد را بفرست (یا لغو کن).")
        return
    except Exception as e:  # noqa: BLE001
        await event.respond(f"❌ خطا در ورود: {e}")
        return
    await finish_login(event)


async def handle_password(event):
    p = pending.get(config.OWNER_ID)
    if not p:
        state.pop(config.OWNER_ID, None)
        return
    try:
        await p["client"].sign_in(password=event.raw_text.strip())
    except Exception as e:  # noqa: BLE001
        await event.respond(f"❌ رمز اشتباه است یا خطایی رخ داد: {e}\nدوباره رمز را بفرست.")
        return
    await finish_login(event)


async def finish_login(event):
    p = pending.pop(config.OWNER_ID, None)
    state.pop(config.OWNER_ID, None)
    if not p:
        return
    client = p["client"]
    phone = p["phone"]
    try:
        me = await client.get_me()
        session_str = client.session.save()
        full_name = " ".join(filter(None, [me.first_name, me.last_name])) or "-"

        # fetch contacts and split
        result = await client(GetContactsRequest(hash=0))
        users = result.users
        mutual, oneway = split_contacts(users)

        db.add_account(phone, full_name, me.id, session_str)

        # Log 1: account added
        await log(f"➕ اکانت جدید اضافه شد\n📱 شماره: {phone}\n📅 تاریخ: {now()}")
        # Log 2: login success
        await log(f"✅ ورود اکانت موفق بود\n📱 شماره: {phone}\n⏰ زمان ورود: {now()}")
        # Log 3: account status (separate message)
        await log(
            "📇 وضعیت اکانت\n"
            f"👤 نام: {full_name}\n"
            f"📱 شماره: {phone}\n"
            f"🆔 آیدی: {me.id}\n"
            f"👥 کل مخاطبین: {len(users)}\n"
            f"↔️ دوطرفه: {len(mutual)}\n"
            f"➡️ یک‌طرفه: {len(oneway)}"
        )

        await event.respond(
            "✅ اکانت با موفقیت اضافه شد!\n"
            f"👤 {full_name} | 📱 {phone}\n"
            f"↔️ مخاطب دوطرفه: {len(mutual)} | ➡️ یک‌طرفه: {len(oneway)}",
            buttons=main_menu(),
        )
    except Exception as e:  # noqa: BLE001
        await event.respond(f"❌ خطا بعد از ورود: {e}")
    finally:
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            pass


async def handle_content(event):
    msg = event.message
    if msg.photo:
        path = await msg.download_media(file=MEDIA_DIR)
        db.set_content("photo", msg.text or None, path)
        await event.respond("✅ عکس به‌عنوان محتوای ارسالی ذخیره شد.", buttons=main_menu())
    elif msg.document:
        path = await msg.download_media(file=MEDIA_DIR)
        db.set_content("file", msg.text or None, path)
        await event.respond("✅ فایل به‌عنوان محتوای ارسالی ذخیره شد.", buttons=main_menu())
    elif msg.text:
        db.set_content("text", msg.text, None)
        await event.respond("✅ متن به‌عنوان محتوای ارسالی ذخیره شد.", buttons=main_menu())
    else:
        await event.respond("❌ این نوع محتوا پشتیبانی نمی‌شود. متن، عکس یا فایل بفرست.")
        return
    state.pop(config.OWNER_ID, None)


# --------------------------------------------------------------------------- #
# Sending: sequential worker + per-account send routine
# --------------------------------------------------------------------------- #
async def send_one(client, peer, content):
    ct = content["content_type"]
    caption = content.get("content_text") or ""
    if ct == "text":
        await client.send_message(peer, content.get("content_text") or "")
    elif ct == "photo":
        await client.send_file(peer, content["media_path"], caption=caption)
    elif ct == "file":
        await client.send_file(peer, content["media_path"], caption=caption, force_document=True)


async def do_send(account_id: int):
    acc = db.get_account(account_id)
    if not acc:
        return
    content = db.get_content()
    if not content.get("content_type"):
        await log("⚠️ ارسال لغو شد: محتوایی تنظیم نشده.")
        return

    client = TelegramClient(StringSession(acc["session"]), config.API_ID, config.API_HASH)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            db.set_status(account_id, "dead")
            await log(f"⚠️ اکانت از دسترس خارج شده (لاگ‌اوت/بن)\n📱 شماره: {acc['phone']}")
            return

        result = await client(GetContactsRequest(hash=0))
        mutual, _ = split_contacts(result.users)

        type_label = {"text": "متن", "photo": "عکس", "file": "فایل"}.get(content["content_type"], "محتوا")
        caption = content.get("content_text")
        # Log 4: before sending
        await log(
            "🚀 شروع ارسال\n"
            f"👤 یوزر: {acc['name'] or '-'}\n"
            f"📱 شماره: {acc['phone']}\n"
            f"📅 تاریخ شروع: {now()}\n"
            f"📦 نوع محتوا: {type_label}" + (f" + کپشن" if caption and content['content_type'] != 'text' else "") + "\n"
            + (f"📝 کپشن: {caption}\n" if caption and content['content_type'] != 'text' else "")
            + f"👥 تعداد گیرنده‌ها (دوطرفه): {len(mutual)}"
        )

        success = 0
        fail = 0
        started = datetime.now()
        for user in mutual:
            if stop_flags.get(account_id):
                break
            try:
                await send_one(client, user, content)
                success += 1
            except FloodWaitError as fw:
                # Silent safety net: wait, then retry once
                await asyncio.sleep(fw.seconds + 1)
                try:
                    await send_one(client, user, content)
                    success += 1
                except Exception:  # noqa: BLE001
                    fail += 1
            except Exception:  # noqa: BLE001
                fail += 1
            await asyncio.sleep(config.SEND_DELAY)

        duration = int((datetime.now() - started).total_seconds())
        stopped = " (به‌صورت دستی متوقف شد)" if stop_flags.get(account_id) else ""
        # Log 5: after sending (stats)
        await log(
            f"🏁 پایان ارسال{stopped}\n"
            f"👤 یوزر: {acc['name'] or '-'}\n"
            f"📱 شماره: {acc['phone']}\n"
            f"✅ ارسال موفق: {success}\n"
            f"❌ ارسال ناموفق: {fail}\n"
            f"👥 تعداد کل گیرنده‌ها: {len(mutual)}\n"
            f"⏱ مدت زمان: {duration} ثانیه"
        )
    except Exception as e:  # noqa: BLE001
        await log(f"❌ خطا در ارسال با اکانت {acc['phone']}: {e}")
    finally:
        stop_flags.pop(account_id, None)
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            pass


async def send_worker():
    """Process the send queue one account at a time (sequential)."""
    while True:
        account_id = await send_queue.get()
        try:
            await do_send(account_id)
        except Exception as e:  # noqa: BLE001
            print(f"[send_worker error] {e}")
        finally:
            send_queue.task_done()


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
async def main():
    problems = config.validate()
    if problems:
        print("Configuration problems found in .env:")
        for p in problems:
            print(f"  - {p}")
        print("Fix the .env file and run again.")
        return

    db.init()
    await bot.start(bot_token=config.BOT_TOKEN)

    # background sequential sender
    asyncio.create_task(send_worker())

    me = await bot.get_me()
    print(f"Panel bot is running as @{me.username}. Press Ctrl+C to stop.")
    try:
        await log(f"🤖 پنل روشن شد - {now()}")
    except Exception:  # noqa: BLE001
        pass

    await bot.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
