"""Bot: xabarlar, admin tugmalari va buyurtma jarayonlari."""
import asyncio
import html
import json
import time
import logging
import os

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandStart
from aiogram.types import (BufferedInputFile, CallbackQuery, ChatJoinRequest, ChatMemberUpdated, InlineKeyboardButton, InlineKeyboardMarkup,
                           Message, WebAppInfo)

import db
import fragment_auto

log = logging.getLogger("bot")

ADMINS = [int(x) for x in os.getenv("ADMIN_IDS", "6563439963").replace(" ", "").split(",") if x]
APP_URL = (os.getenv("APP_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")

bot: Bot
router = Router()
tasks: set[asyncio.Task] = set()


def create() -> tuple[Bot, Dispatcher]:
    global bot
    bot = Bot(os.environ["BOT_TOKEN"], default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher()
    dp.include_router(router)
    return bot, dp


def background(coro):
    t = asyncio.create_task(coro)
    tasks.add(t)
    t.add_done_callback(tasks.discard)


def esc(v) -> str:
    return html.escape(str(v))


def money(v: int) -> str:
    return f"{v:,}".replace(",", " ") + " so'm"


def kb(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows])


def app_button(text="🛍 Do'konni ochish") -> InlineKeyboardMarkup | None:
    if not APP_URL.startswith("https://"):
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=text, web_app=WebAppInfo(url=APP_URL))]])


async def say(uid: int, text: str, markup=None):
    try:
        return await bot.send_message(uid, text, reply_markup=markup)
    except Exception as e:  # foydalanuvchi botni bloklagan bo'lishi mumkin
        log.warning("Xabar yuborilmadi (%s): %s", uid, e)


async def notify(uid: int, text: str, order: int | None = None):
    """Mijozga qisqa ogohlantirish. Raqam, kod va tafsilotlar faqat mini appda ko'rinadi."""
    markup = None
    if APP_URL.startswith("https://"):
        url = f"{APP_URL}/?order={order}" if order else APP_URL
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="📲 Ilovada ko'rish", web_app=WebAppInfo(url=url))]])
    await say(uid, text, markup)


async def say_admins(text: str, markup=None) -> list[list[int]]:
    sent = []
    for a in ADMINS:
        m = await say(a, text, markup)
        if m:
            sent.append([a, m.message_id])
    return sent


async def who(uid: int) -> str:
    u = await db.user(uid)
    tag = f"@{u['username']}" if u["username"] else "username yo'q"
    return f"👤 <a href='tg://user?id={uid}'>{esc(u['name'])}</a> ({esc(tag)})\n🆔 <code>{uid}</code>"


# ---------------- Buyurtmalar ----------------

async def order_text(o) -> str:
    d = o["data"]
    lines = [f"🧾 <b>Buyurtma #{o['id']}</b>", f"📦 {esc(o['title'])}", f"💵 {money(o['price'])}", await who(o["user_id"])]
    for key, label in [("target", "🎯 Kimga"), ("login", "🔑 Login"), ("password", "🔒 Parol"),
                       ("player_id", "🎮 PUBG ID"), ("field_value", "📝 Ma'lumot"), ("note", "💬 Izoh"),
                       ("number", "📱 Raqam"), ("steam_login", "🎮 Steam login"), ("usd", "💲 Summa ($)"),
                       ("warranty", "🛡 Kafolat")]:
        if d.get(key):
            lines.append(f"{label}: <code>{esc(d[key])}</code>")
    return "\n".join(lines)


def order_keyboard(o) -> InlineKeyboardMarkup | None:
    i, st, kind = o["id"], o["status"], o["kind"]
    cancel = ("❌ Bekor qilish (pul qaytadi)", f"o:cancel:{i}")
    if kind == "number":
        if st == "wait_number":
            return kb([("📞 Raqam yozish", f"o:num:{i}")], [cancel])
        if st == "number_sent":
            return kb([("🔁 Raqamni almashtirish", f"o:num:{i}")], [cancel])
        if st == "code_requested":
            return kb([("🔢 Kod yozish", f"o:code:{i}")], [("🔁 Raqamni almashtirish", f"o:num:{i}")], [cancel])
        return None
    if st != "manual":
        return None
    if kind == "capcut":
        return kb([("🔑 Login va parol yuborish", f"o:acc:{i}")], [cancel])
    if kind in ("stars", "premium"):
        rows = [[("✅ Qo'lda yubordim", f"o:done:{i}")]]
        if fragment_auto.configured():
            rows.append([("🤖 Avto qayta urinish", f"o:retry:{i}")])
        return kb(*rows, [cancel])
    return kb([("✅ Tasdiqlash (yuborildi)", f"o:done:{i}")], [cancel])


async def notify_order(o, head: str = "🆕 Yangi buyurtma"):
    sent = await say_admins(f"{head}\n\n{await order_text(o)}", order_keyboard(o))
    await db.pool.execute(
        "UPDATE orders SET data = jsonb_set(data, '{msgs}', COALESCE(data->'msgs','[]'::jsonb) || $2::jsonb) "
        "WHERE id=$1", o["id"], sent)


async def scrub(o):
    """Buyurtma yopilgach admin chatidagi parollarni va tugmalarni o'chiradi."""
    mark = "✅ BAJARILDI" if o["status"] == "done" else "❌ BEKOR QILINDI"
    clean = dict(o)
    clean["data"] = {k: v for k, v in o["data"].items() if k not in ("password", "login")}
    text = f"{mark}\n\n{await order_text(clean)}"
    for chat_id, msg_id in o["data"].get("msgs", []):
        try:
            await bot.edit_message_text(text, chat_id=chat_id, message_id=msg_id)
        except Exception as e:
            log.info("Xabarni tahrirlab bo'lmadi: %s", e)
    await db.pool.execute("UPDATE orders SET data = data - 'password' - 'login' WHERE id=$1", o["id"])


async def place_order(o):
    """Yangi ochilgan buyurtmani tegishli yo'lga yuboradi."""
    if o["status"] == "processing":
        background(run_auto(o["id"]))
    else:
        await notify_order(o)


async def run_auto(oid: int):
    o = await db.order(oid)
    if not o or o["status"] != "processing":
        return
    try:
        tx = await fragment_auto.send(o["kind"], o["data"]["target"], int(o["data"]["value"]))
    except Exception as e:
        log.exception("Fragment xatosi, buyurtma #%s", oid)
        o = await db.move(oid, ("processing",), "manual", {"error": str(e)[:500]})
        if o:
            warning = ("" if getattr(e, "retryable", False) else
                       "\n\n⚠️ Qayta yuborishdan OLDIN hamyon tarixini tekshiring — pul ketgan bo'lishi mumkin.")
            await notify_order(o, f"🚨 Avto yuborilmadi: <code>{esc(str(e)[:500])}</code>{warning}")
        return
    o = await db.move(oid, ("processing", "manual"), "done", {"tx": tx})  # pul ketgan: har holda yopiladi
    if o:
        await finish_message(o)
        await say_admins(f"🤖 Avto yuborildi\n\n{await order_text(o)}\n🔗 <code>{esc(tx)}</code>")


async def finish_message(o):
    await notify(o["user_id"], f"✅ Admin #{o['id']} buyurtmangizni bajardi.", o["id"])
    background(publish_review(o["id"]))


# ---------------- Otziv guruhi ----------------

REVIEW_HEAD = {"stars": "STARS SOTIB OLDI", "premium": "PREMIUM SOTIB OLDI", "roblox": "ROBUX SOTIB OLDI",
               "pubg": "UC SOTIB OLDI", "number": "TELEGRAM RAQAM SOTIB OLDI", "steam": "STEAM TO'LDIRDI",
               "capcut": "CAPCUT PRO SOTIB OLDI"}
review_lock = asyncio.Lock()


def review_text(o, no: int) -> str:
    d = o["data"]
    product = f"{d['value']} Stars" if o["kind"] == "stars" else o["title"]
    lines = ["<b>AXISRA.UZ ORDERS</b>", f"✅ <b>{REVIEW_HEAD.get(o['kind'], 'BUYURTMA BAJARILDI')}</b> | #{no}", "",
             f"👤 Sotib oluvchi: <code>{o['user_id']}</code>"]
    if o["kind"] in ("stars", "premium"):  # login/ID kabi maxfiy ma'lumotlar guruhga chiqmaydi
        lines.append(f"🌀 Qabul qiluvchi: @{esc(d['target'])}")
    lines += [f"⭐ Mahsulot: {esc(product)}", f"💳 To'lov summasi: {o['price']:,} UZS"]
    if d.get("review"):
        lines.append(f"📝 Xulosa: {esc(d['review'])}")
    return "\n".join(lines)


async def publish_review(oid: int):
    """Bajarilgan buyurtmani guruhga chiqaradi yoki chiqqan postga mijoz xulosasini qo'shadi."""
    async with review_lock:
        chat = (await db.settings()).get("review_chat", "")
        o = await db.order(oid)
        if not chat or not o or o["status"] != "done":
            return
        d = o["data"]
        try:
            me = await bot.me()
            button = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🛒 Do'konni ochish", url=f"https://t.me/{me.username}?start=shop")]])
            if d.get("review_msg"):
                await bot.edit_message_text(review_text(o, d["review_no"]), chat_id=d["review_chat"],
                                            message_id=d["review_msg"], reply_markup=button)
                return
            no = await db.pool.fetchval("SELECT nextval('review_seq')")
            m = await bot.send_message(chat, review_text(o, no), reply_markup=button)
            await db.pool.execute("UPDATE orders SET data = data || $2::jsonb WHERE id=$1", oid,
                                  {"review_no": no, "review_msg": m.message_id, "review_chat": chat})
        except Exception as e:
            log.warning("Otziv guruhiga yuborilmadi: %s", e)
            await say_admins(f"⚠️ Otziv guruhiga post chiqmadi: <code>{esc(str(e)[:300])}</code>\n"
                             "Bot guruhga admin qilinganini va guruh ID'sini tekshiring.")


async def send_account(oid: int, login: str, password: str) -> bool:
    o = await db.move(oid, ("manual",), "done", {"acc_login": login, "acc_pass": password})
    if not o:
        return False
    await notify(o["user_id"], f"🔑 Admin #{oid} uchun login va parol yubordi.", oid)
    await scrub(o)
    background(publish_review(oid))
    return True


async def complete_order(oid: int) -> bool:
    before = await db.order(oid)
    if before and before["kind"] == "capcut":  # CapCut faqat login/parol yuborish bilan yopiladi
        return False
    o = await db.move(oid, ("manual",), "done")
    if not o:
        return False
    await scrub(o)
    await finish_message(o)
    return True


async def cancel_order(oid: int) -> bool:
    before = await db.order(oid)
    if not before:
        return False
    o = await db.refund(oid, ("manual", "wait_number", "number_sent", "code_requested"))
    if not o:
        return False
    merged = dict(o)
    merged["data"] = before["data"]
    await scrub(merged)
    await notify(o["user_id"], f"❌ #{o['id']} buyurtma bekor qilindi, pul balansga qaytdi.", o["id"])
    return True


async def request_code(oid: int, uid: int) -> bool:
    o = await db.order(oid)
    if not o or o["user_id"] != uid or o["kind"] != "number":
        return False
    o = await db.move(oid, ("number_sent",), "code_requested")
    if not o:
        return False
    await notify_order(o, "📩 Mijoz KOD so'rayapti")
    return True


# ---------------- Balans to'ldirish ----------------

async def submit_receipt(topup_id: int, uid: int, content: bytes | str, filename: str, is_photo: bool) -> bool:
    """content: fayl baytlari yoki Telegram file_id."""
    t = await db.pool.fetchrow(
        "UPDATE topups SET status='pending' WHERE id=$1 AND user_id=$2 AND status='waiting' RETURNING *", topup_id, uid)
    if not t:
        return False
    caption = (f"💳 <b>Balans to'ldirish #{t['id']}</b>\n💵 To'lov: <b>{money(t['pay_amount'])}</b>\n{await who(uid)}")
    markup = kb([("✅ Tasdiqlash", f"t:ok:{t['id']}"), ("❌ Rad etish", f"t:no:{t['id']}")])
    delivered = 0
    for a in ADMINS:
        file = content if isinstance(content, str) else BufferedInputFile(content, filename)
        try:
            if is_photo:
                try:
                    await bot.send_photo(a, file, caption=caption, reply_markup=markup)
                except Exception:
                    if isinstance(file, str):
                        raise
                    await bot.send_document(a, BufferedInputFile(content, filename), caption=caption, reply_markup=markup)
            else:
                await bot.send_document(a, file, caption=caption, reply_markup=markup)
            delivered += 1
        except Exception as e:
            log.error("Chek adminga yuborilmadi: %s", e)
    if not delivered:
        await db.pool.execute("UPDATE topups SET status='waiting' WHERE id=$1", topup_id)
        return False
    if isinstance(content, str):  # chek botga rasm qilib yuborilgan
        await notify(uid, "🧾 Chek qabul qilindi. Admin tekshiradi.")
    return True


async def decide_topup(tid: int, approve: bool) -> bool:
    async with db.pool.acquire() as c, c.transaction():
        t = await c.fetchrow("UPDATE topups SET status=$2 WHERE id=$1 AND status='pending' RETURNING *",
                             tid, "approved" if approve else "rejected")
        if not t:
            return False
        if approve:
            await c.execute("UPDATE users SET balance=balance+$2 WHERE id=$1", t["user_id"], t["pay_amount"])
    await notify(t["user_id"], "✅ Admin to'lovingizni tasdiqladi, balans to'ldirildi." if approve
                 else f"❌ Admin #{t['id']} to'lov chekini rad etdi.")
    return True


async def broadcast(text: str):
    ids = [r["id"] for r in await db.pool.fetch("SELECT id FROM users WHERE NOT banned")]
    ok = 0
    for uid in ids:
        try:
            await bot.send_message(uid, text, parse_mode=None, reply_markup=app_button())
            ok += 1
        except Exception as e:
            wait = getattr(e, "retry_after", None)
            if wait:
                await asyncio.sleep(wait)
                if await say(uid, esc(text)):
                    ok += 1
        await asyncio.sleep(0.05)
    await say_admins(f"📣 Xabar yuborildi: {ok}/{len(ids)}")


# ---------------- Admin kiritadigan matnlar (raqam, kod, parol) ----------------

async def set_state(admin: int, state: dict | None):
    key = f"state:{admin}"
    if state is None:
        await db.pool.execute("DELETE FROM settings WHERE key=$1", key)
    else:
        await db.pool.execute("INSERT INTO settings VALUES($1,$2) ON CONFLICT(key) DO UPDATE SET value=$2",
                              key, json.dumps(state))


async def get_state(admin: int) -> dict | None:
    v = await db.pool.fetchval("SELECT value FROM settings WHERE key=$1", f"state:{admin}")
    return json.loads(v) if v else None


async def send_code(oid: int, code: str, password: str | None) -> bool:
    full = f"{code}, {password}" if password else code
    o = await db.move(oid, ("code_requested",), "done", {"code": full})
    if not o:
        return False
    await notify(o["user_id"], f"🔐 Admin #{o['id']} uchun kodni yubordi.", o["id"])
    await scrub(o)
    background(publish_review(oid))
    return True


# ---------------- Majburiy obuna ----------------

member_cache: dict[tuple[int, int], tuple[float, bool]] = {}
sub_alerts: dict[int, float] = {}


def forget(uid: int, chat_id: int):
    member_cache.pop((uid, chat_id), None)


async def is_subscribed(ch, uid: int, fresh: bool) -> bool:
    chat_id, now = ch["chat_id"], time.monotonic()
    hit = member_cache.get((uid, chat_id))
    if hit and not fresh and now - hit[0] < (60 if hit[1] else 5):
        return hit[1]
    try:
        m = await bot.get_chat_member(chat_id, uid)
        status = m.status
        ok = status in ("member", "administrator", "creator") or (status == "restricted" and m.is_member)
    except Exception as e:
        text = str(e).lower()
        if "user not found" in text or "participant" in text:
            status, ok = "left", False
        else:  # bot kanaldan chiqarilgan bo'lsa do'kon yopilib qolmasin, adminga xabar beramiz
            log.warning("Obunani tekshirib bo'lmadi (%s): %s", chat_id, e)
            if now - sub_alerts.get(chat_id, -1e9) > 900:
                sub_alerts[chat_id] = now
                background(say_admins(f"⚠️ <b>{esc(ch['title'])}</b> obunasini tekshirib bo'lmayapti. "
                                      "Botni u yerga qayta admin qiling yoki ro'yxatdan o'chiring."))
            return True
    if not ok and status == "left" and ch["request"]:  # zayavka yuborgan bo'lsa yetarli
        ok = bool(await db.pool.fetchval("SELECT 1 FROM join_requests WHERE chat_id=$1 AND user_id=$2", chat_id, uid))
    if len(member_cache) > 20000:
        member_cache.clear()
    member_cache[(uid, chat_id)] = (now, ok)
    return ok


async def missing_subs(uid: int, fresh: bool = False) -> list[dict]:
    if uid in ADMINS:
        return []
    channels = await db.pool.fetch("SELECT * FROM channels ORDER BY id")
    return [{"title": ch["title"], "link": ch["link"], "request": ch["request"]}
            for ch in channels if not await is_subscribed(ch, uid, fresh)]


def sub_keyboard(missing: list[dict]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=("📝 Zayavka: " if c["request"] else "📢 ") + c["title"][:40], url=c["link"])]
            for c in missing]
    rows.append([InlineKeyboardButton(text="✅ Tekshirish", callback_data="sub:check")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


SUB_TEXT = ("🔒 <b>Botdan foydalanish uchun avval obuna bo'ling.</b>\n\n"
            "Pastdagi tugmalar orqali kiring (zayavkali bo'lsa, so'rov yuborish kifoya), "
            "keyin <b>Tekshirish</b> ni bosing.")


async def add_channel(ref: str, link: str, request: bool) -> str:
    """Kanal/guruhni majburiy obunaga qo'shadi. Xato bo'lsa ValueError (o'zbekcha matn bilan)."""
    ref, link = str(ref).strip(), str(link).strip()
    if ref.startswith("https://t.me/"):
        ref = ref.removeprefix("https://t.me/").strip("/")
    if ref.startswith("+") or ref.startswith("joinchat"):
        raise ValueError("Yopiq havoladan kanalni aniqlab bo'lmaydi. Botni kanalga admin qiling: bot sizga qo'shish tugmasini yuboradi")
    if link and not link.startswith("https://t.me/"):
        raise ValueError("Havola https://t.me/ bilan boshlansin")
    chat_ref = int(ref) if ref.lstrip("-").isdigit() else "@" + ref.lstrip("@")
    try:
        chat = await bot.get_chat(chat_ref)
        me = await bot.me()
        mine = await bot.get_chat_member(chat.id, me.id)
    except Exception:
        raise ValueError("Kanal topilmadi yoki bot unga qo'shilmagan. Avval botni admin qiling")
    if chat.type not in ("channel", "group", "supergroup"):
        raise ValueError("Faqat kanal yoki guruh qo'shiladi")
    if mine.status != "administrator":
        raise ValueError("Bot bu kanal/guruhda admin emas")
    if await db.pool.fetchval("SELECT count(*) FROM channels WHERE chat_id<>$1", chat.id) >= 10:
        raise ValueError("Ko'pi bilan 10 ta")
    if request and not mine.can_invite_users:
        raise ValueError("Zayavkalarni ko'rishi uchun botga 'foydalanuvchi taklif qilish' huquqini bering")
    if not link:
        if chat.username and not request:
            link = f"https://t.me/{chat.username}"
        else:
            try:
                invite = await bot.create_chat_invite_link(chat.id, name="Majburiy obuna", creates_join_request=request)
            except Exception:
                raise ValueError("Havola yaratib bo'lmadi. Botga 'foydalanuvchi taklif qilish' huquqini bering")
            link = invite.invite_link
    await db.pool.execute(
        "INSERT INTO channels(chat_id,title,link,request) VALUES($1,$2,$3,$4) "
        "ON CONFLICT(chat_id) DO UPDATE SET title=$2, link=$3, request=$4", chat.id, chat.title or "Kanal", link, request)
    member_cache.clear()
    return chat.title or "Kanal"


@router.chat_join_request()
async def join_request(r: ChatJoinRequest):
    if await db.pool.fetchval("SELECT 1 FROM channels WHERE chat_id=$1", r.chat.id):
        await db.pool.execute("INSERT INTO join_requests VALUES($1,$2) ON CONFLICT DO NOTHING", r.chat.id, r.from_user.id)
        forget(r.from_user.id, r.chat.id)


@router.chat_member()
async def member_changed(u: ChatMemberUpdated):
    uid = u.new_chat_member.user.id  # qo'shildi yoki chiqib ketdi: eski zayavka endi hisobga olinmaydi
    await db.pool.execute("DELETE FROM join_requests WHERE chat_id=$1 AND user_id=$2", u.chat.id, uid)
    forget(uid, u.chat.id)


@router.my_chat_member()
async def bot_promoted(u: ChatMemberUpdated):
    if u.chat.type == "private" or u.from_user.id not in ADMINS:
        return
    if u.new_chat_member.status != "administrator" or u.old_chat_member.status == "administrator":
        return
    await say(u.from_user.id, f"✅ Bot <b>{esc(u.chat.title)}</b> ga admin bo'ldi.\n🆔 <code>{u.chat.id}</code>\n\n"
              "Majburiy obunaga qo'shaymi?",
              kb([("➕ Oddiy obuna", f"sub:add:{u.chat.id}:0")], [("➕ Zayavkali obuna", f"sub:add:{u.chat.id}:1")]))


@router.callback_query(F.data.startswith("sub:add:"))
async def sub_add_button(c: CallbackQuery):
    if c.from_user.id not in ADMINS:
        return await c.answer("Ruxsat yo'q", show_alert=True)
    _, _, chat_id, request = c.data.split(":")
    try:
        title = await add_channel(chat_id, "", request == "1")
    except ValueError as e:
        return await c.answer(str(e)[:190], show_alert=True)
    await c.answer("Qo'shildi ✅")
    if isinstance(c.message, Message):
        await c.message.edit_text(f"✅ <b>{esc(title)}</b> majburiy obunaga qo'shildi.")


@router.callback_query(F.data == "sub:check")
async def sub_check(c: CallbackQuery):
    missing = await missing_subs(c.from_user.id, fresh=True)
    if missing:
        await c.answer("Hali hammasiga obuna bo'lmadingiz ❗️", show_alert=True)
        if isinstance(c.message, Message):
            try:
                await c.message.edit_reply_markup(reply_markup=sub_keyboard(missing))
            except Exception:
                pass  # tugmalar o'zgarmagan
        return
    await c.answer("Rahmat ✅")
    u = await db.user(c.from_user.id)
    if isinstance(c.message, Message):
        await c.message.delete()
    await say(c.from_user.id, welcome(c.from_user.first_name, u["balance"] if u else 0), app_button())


async def sub_gate(handler, m: Message, data):
    if m.chat.type == "private" and m.from_user and m.from_user.id not in ADMINS:
        u = await db.upsert_user(m.from_user.id, m.from_user.username, m.from_user.full_name)
        if not u["banned"]:
            missing = await missing_subs(m.from_user.id)
            if missing:
                return await m.answer(SUB_TEXT, reply_markup=sub_keyboard(missing))
    return await handler(m, data)


router.message.outer_middleware(sub_gate)


def welcome(first_name: str, balance: int) -> str:
    return (f"❄️ <b>Assalomu alaykum, {esc(first_name)}!</b>\n\n"
            "⭐ Telegram Stars va 💎 Premium\n🎮 Roblox Robux, PUBG UC, Steam\n📱 Telegram raqamlar, CapCut Pro\n\n"
            f"💰 Balansingiz: <b>{money(balance)}</b>")


@router.message(CommandStart())
async def start(m: Message):
    u = await db.upsert_user(m.from_user.id, m.from_user.username, m.from_user.full_name)
    if u["banned"]:
        return await m.answer("⛔️ Siz bloklangansiz.")
    await m.answer(welcome(m.from_user.first_name, u["balance"]), reply_markup=app_button())


@router.message(Command("cancel"), F.from_user.id.in_(ADMINS))
async def cancel_input(m: Message):
    await set_state(m.from_user.id, None)
    await m.answer("Bekor qilindi.")


@router.message(Command("admin"), F.from_user.id.in_(ADMINS))
async def admin_cmd(m: Message):
    await m.answer("⚙️ Admin panel do'kon ichida: pastdagi <b>Admin</b> bo'limi.", reply_markup=app_button("⚙️ Admin panel"))


@router.message(F.photo | F.document, F.chat.type == "private")
async def receipt(m: Message):
    t = await db.pool.fetchrow(
        "SELECT * FROM topups WHERE user_id=$1 AND status='waiting' AND created > now() - interval '2 hours' "
        "ORDER BY id DESC LIMIT 1", m.from_user.id)
    if not t:
        return await m.answer("Avval do'konda <b>Balansni to'ldirish</b> ni bosing.", reply_markup=app_button())
    file_id = m.photo[-1].file_id if m.photo else m.document.file_id
    await submit_receipt(t["id"], m.from_user.id, file_id, "chek", bool(m.photo))


@router.message(F.text, F.from_user.id.in_(ADMINS), F.chat.type == "private")
async def admin_text(m: Message):
    st = await get_state(m.from_user.id)
    if not st:
        return await m.answer("Do'konni ochish uchun tugmani bosing.", reply_markup=app_button())
    value, oid = m.text.strip()[:100], st["order"]
    if st["step"] == "num":
        o = await db.move(oid, ("wait_number", "number_sent", "code_requested"), "number_sent", {"number": value})
        await set_state(m.from_user.id, None)
        if not o:
            return await m.answer("Bu buyurtma allaqachon yopilgan.")
        await notify(o["user_id"], f"📱 Admin #{oid} uchun raqam yubordi.", oid)
        await m.answer(f"✅ Raqam mijozga yuborildi (#{oid}).")
    elif st["step"] == "acc":
        await set_state(m.from_user.id, {"step": "accpass", "order": oid, "login": value})
        await m.answer("🔒 Endi shu akkaunt <b>parolini</b> yozing:")
    elif st["step"] == "accpass":
        ok = await send_account(oid, st["login"], value)
        await set_state(m.from_user.id, None)
        await m.answer("✅ Login va parol mijozga yuborildi." if ok else "Bu buyurtma allaqachon yopilgan.")
    elif st["step"] == "code":
        await set_state(m.from_user.id, {"step": "2fa", "order": oid, "code": value})
        await m.answer("🔒 2FA parol bo'lsa yozing, bo'lmasa tugmani bosing:", reply_markup=kb([("Parol yo'q", f"o:no2fa:{oid}")]))
    else:
        ok = await send_code(oid, st["code"], value)
        await set_state(m.from_user.id, None)
        await m.answer("✅ Kod va parol yuborildi." if ok else "Bu buyurtma allaqachon yopilgan.")


@router.message(F.chat.type == "private")
async def fallback(m: Message):
    await m.answer("Do'konni ochish uchun tugmani bosing 👇", reply_markup=app_button())


@router.callback_query(F.data.startswith("u:code:"))
async def user_code(c: CallbackQuery):
    ok = await request_code(int(c.data.split(":")[2]), c.from_user.id)
    await c.answer("So'rov yuborildi" if ok else "So'rov allaqachon yuborilgan yoki buyurtma yopilgan", show_alert=not ok)


@router.callback_query(F.data.startswith("t:"))
async def topup_buttons(c: CallbackQuery):
    if c.from_user.id not in ADMINS:
        return await c.answer("Ruxsat yo'q", show_alert=True)
    _, act, tid = c.data.split(":")
    ok = await decide_topup(int(tid), act == "ok")
    await c.answer("Bajarildi" if ok else "Allaqachon ko'rib chiqilgan")
    if ok and isinstance(c.message, Message):
        mark = "✅ TASDIQLANDI" if act == "ok" else "❌ RAD ETILDI"
        await c.message.edit_caption(caption=f"{c.message.html_text}\n\n{mark}")


@router.callback_query(F.data.startswith("o:"))
async def order_buttons(c: CallbackQuery):
    if c.from_user.id not in ADMINS:
        return await c.answer("Ruxsat yo'q", show_alert=True)
    _, act, oid = c.data.split(":")
    oid, admin = int(oid), c.from_user.id
    stale = "Buyurtma holati o'zgargan"
    if act in ("done", "cancel"):
        ok = await (complete_order if act == "done" else cancel_order)(oid)
        return await c.answer("Bajarildi ✅" if ok else stale)
    if act == "retry":
        o = await db.move(oid, ("manual",), "processing")
        if o:
            background(run_auto(oid))
        return await c.answer("Qayta urinilmoqda..." if o else stale)
    if act == "no2fa":
        st = await get_state(admin)
        if not st or st.get("step") != "2fa" or st["order"] != oid:
            return await c.answer(stale)
        ok = await send_code(oid, st["code"], None)
        await set_state(admin, None)
        await c.answer("Kod yuborildi ✅" if ok else stale)
        if isinstance(c.message, Message):
            await c.message.edit_text("✅ Kod mijozga yuborildi." if ok else stale)
        return
    o = await db.order(oid)
    allowed = {"num": ("wait_number", "number_sent", "code_requested"), "code": ("code_requested",), "acc": ("manual",)}
    if not o or o["status"] not in allowed.get(act, ()):
        return await c.answer(stale)
    await set_state(admin, {"step": act, "order": oid})
    await c.answer()
    await say(admin, f"✍️ #{oid} uchun {dict(num='raqamni', code='Telegram kodini', acc='CapCut loginini')[act]} yozing.\nBekor qilish: /cancel")
