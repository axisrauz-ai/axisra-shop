"""Web server: mini app, API va Telegram webhook. Ishga tushirish: python main.py"""
import asyncio
import csv
import hashlib
import hmac
import io
import json
import logging
import os
import random
import re
import time
from collections import defaultdict
from pathlib import Path
from urllib.parse import parse_qsl

from aiogram.types import BufferedInputFile, MenuButtonWebApp, WebAppInfo
from aiogram.webhook.aiohttp_server import SimpleRequestHandler
from aiohttp import web

import bot as tg
import db
import fragment_auto
import steam_check

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("web")
ROOT = Path(__file__).parent
locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
STEAM_LOGIN = re.compile(r"^[A-Za-z0-9_]{3,64}$")
CHECK_DOWN = "Loginni hozir tekshirib bo'lmadi. Birozdan keyin urinib ko'ring"
last_check: dict[int, float] = {}
last_alert = 0.0


async def login_exists(login: str) -> bool:
    global last_alert
    try:
        return await steam_check.can_refill(login)
    except Exception as e:
        log.warning("Steam login tekshiruvi ishlamadi: %r", e)
        if time.monotonic() - last_alert > 900 or not last_alert:
            last_alert = time.monotonic()
            tg.background(tg.say_admins("⚠️ Steam login tekshiruvi ishlamayapti (FAZER_API_KEY yoki tarifni tekshiring):\n"
                                        f"<code>{tg.esc(str(e)[:250] or type(e).__name__)}</code>"))
        raise Fail(CHECK_DOWN)


async def steam_login_check(request) -> web.Response:
    body, uid = await request.json(), request["user"]["id"]
    login = str(body.get("login", "")).strip()
    if not steam_check.configured() or not STEAM_LOGIN.match(login):
        raise Fail("Tekshirib bo'lmaydi")
    if time.monotonic() - last_check.get(uid, -9.0) < 1:
        raise Fail("Biroz kuting va qayta yozing")
    last_check[uid] = time.monotonic()
    return web.json_response({"found": await login_exists(login)})


USERNAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")


class Fail(Exception):
    pass


def validate_init_data(init_data: str, token: str) -> dict:
    """Telegram initData imzosini tekshiradi va foydalanuvchini qaytaradi."""
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received = pairs.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    if not received or not hmac.compare_digest(hmac.new(secret, check.encode(), hashlib.sha256).hexdigest(), received):
        raise Fail("Do'konni Telegram bot ichidan oching")
    if time.time() - int(pairs.get("auth_date", 0)) > 86400:
        raise Fail("Sessiya eskirdi. Do'konni yopib qayta oching")
    return json.loads(pairs["user"])


@web.middleware
async def api_guard(request: web.Request, handler):
    if not request.path.startswith("/api/"):
        return await handler(request)
    try:
        tu = validate_init_data(request.headers.get("X-Init-Data", ""), os.environ["BOT_TOKEN"])
        name = f"{tu.get('first_name', '')} {tu.get('last_name', '')}".strip()
        user = await db.upsert_user(tu["id"], tu.get("username"), name)
        is_admin = user["id"] in tg.ADMINS
        if user["banned"] and not is_admin:
            raise Fail("Siz bloklangansiz")
        if request.path.startswith("/api/admin/") and not is_admin:
            raise Fail("Ruxsat yo'q")
        request["user"], request["admin"] = user, is_admin
        return await handler(request)
    except Fail as e:
        return web.json_response({"error": str(e)}, status=400)
    except (KeyError, ValueError, TypeError):
        log.exception("Noto'g'ri so'rov")
        return web.json_response({"error": "Ma'lumot noto'g'ri kiritildi"}, status=400)
    except web.HTTPException:
        raise
    except Exception:
        log.exception("Server xatosi")
        return web.json_response({"error": "Server xatosi, birozdan keyin urinib ko'ring"}, status=500)


def rows(records) -> list[dict]:
    return [{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in r.items()} for r in records]


async def state(request) -> web.Response:
    user, admin = await db.user(request["user"]["id"]), request["admin"]
    s = await db.settings()
    cats = await db.pool.fetch("SELECT * FROM categories WHERE active OR $1 ORDER BY sort,id", admin)
    prods = await db.pool.fetch("SELECT * FROM products WHERE active ORDER BY sort,id")
    orders = await db.pool.fetch(
        "SELECT id,kind,title,price,status,created, data->>'number' AS number, "
        "data->>'code' AS code, data->>'target' AS target, "
        "data->>'acc_login' AS acc_login, data->>'acc_pass' AS acc_pass, data->>'review' AS review, "
        "data->>'warranty' AS warranty FROM orders "
        "WHERE user_id=$1 ORDER BY id DESC LIMIT 30", user["id"])
    topup = await db.pool.fetchrow(
        "SELECT id,pay_amount,status FROM topups WHERE user_id=$1 AND status='waiting' "
        "AND created > now() - interval '30 minutes' ORDER BY id DESC LIMIT 1", user["id"])
    keys = ["star_price", "star_min", "star_max", "topup_min", "topup_max", "support", "maintenance",
            "usd_rate", "steam_min", "steam_max", "ny_banner"]
    if topup:
        keys += ["card_number", "card_holder"]
    return web.json_response({
        "user": {"id": user["id"], "username": user["username"], "name": user["name"], "balance": user["balance"]},
        "admin": admin, "settings": {k: s[k] for k in keys},
        "categories": rows(cats), "products": rows(prods), "orders": rows(orders),
        "topup": dict(topup) if topup else None,
        "steam_check": steam_check.configured(),
        "ads": rows(await db.pool.fetch("SELECT id,link FROM ads WHERE active ORDER BY id")),
    })


def clean_username(raw: str) -> str:
    u = str(raw).strip().removeprefix("https://t.me/").lstrip("@")
    if not USERNAME.match(u):
        raise Fail("Username noto'g'ri. Masalan: @username")
    return u


def text_field(body, key, label, max_len=100, required=True) -> str:
    v = str(body.get(key, "")).strip()
    if required and not v:
        raise Fail(f"{label} kiriting")
    if len(v) > max_len:
        raise Fail(f"{label} juda uzun")
    return v


async def auto_enabled(s: dict) -> bool:
    return s["auto_fragment"] == "1" and fragment_auto.configured()


async def check_user(request) -> web.Response:
    body, s = await request.json(), await db.settings()
    username = clean_username(body["username"])
    kind = body["kind"]
    if kind not in ("stars", "premium"):
        raise Fail("Noto'g'ri so'rov")
    name = None
    if await auto_enabled(s):
        try:
            value = int(body.get("value") or (50 if kind == "stars" else 3))
            name = await asyncio.wait_for(fragment_auto.check(kind, username, value), 25)
        except Exception as e:
            log.warning("Username tekshiruvi: %s", e)
            if type(e).__name__ == "UserNotFoundError":
                raise Fail("Bunday foydalanuvchi topilmadi")
            if type(e).__name__ == "AlreadySubscribedError":
                raise Fail("Bu foydalanuvchida Premium allaqachon bor")
    return web.json_response({"username": username, "name": name})


async def buy(request) -> web.Response:
    body, uid = await request.json(), request["user"]["id"]
    async with locks[uid]:
        s = await db.settings()
        if s["maintenance"] == "1" and not request["admin"]:
            raise Fail("Do'konda texnik ishlar ketmoqda")
        data, status = {}, "manual"
        if body.get("kind") == "stars":
            if not await db.pool.fetchval("SELECT 1 FROM categories WHERE kind='stars' AND active"):
                raise Fail("Bu xizmat vaqtincha o'chirilgan")
            qty = int(body["quantity"])
            lo, hi = int(s["star_min"]), int(s["star_max"])
            if not lo <= qty <= hi:
                raise Fail(f"Miqdor {lo} dan {hi} gacha bo'lishi kerak")
            kind, title, price, value = "stars", f"{qty} Telegram Stars", qty * int(s["star_price"]), str(qty)
        elif body.get("kind") == "steam":
            if not await db.pool.fetchval("SELECT 1 FROM categories WHERE kind='steam' AND active"):
                raise Fail("Bu xizmat vaqtincha o'chirilgan")
            cents = round(float(body["usd"]) * 100)
            lo, hi = int(s["steam_min"]), int(s["steam_max"])
            if not lo * 100 <= cents <= hi * 100:
                raise Fail(f"Summa {lo}$ dan {hi}$ gacha bo'lishi kerak")
            usd = f"{cents / 100:.2f}".removesuffix(".00")
            kind, title, value = "steam", f"Steam {usd}$", usd
            price = (cents * int(s["usd_rate"]) + 50) // 100
        else:
            p = await db.pool.fetchrow(
                "SELECT p.*, c.kind, c.title AS cat, c.field FROM products p JOIN categories c ON c.id=p.category_id "
                "WHERE p.id=$1 AND p.active AND c.active", int(body["product_id"]))
            if not p:
                raise Fail("Mahsulot topilmadi")
            kind, price, value = p["kind"], p["price"], p["value"]
            title = f"{p['cat']} — {p['title']}"
        # narx o'zgargan bo'lsa mijoz eski narxni ko'rib turgan holda pul yechilmasin
        if "price" in body and int(body["price"]) != price:
            raise Fail("Narx o'zgardi. Sahifani yangilang")
        if kind in ("stars", "premium"):
            data["target"], data["value"] = clean_username(body["username"]), value
            if await auto_enabled(s):
                status = "processing"
        elif kind == "roblox":
            data["login"] = text_field(body, "login", "Login")
            data["password"] = text_field(body, "password", "Parol")
            data["note"] = text_field(body, "note", "Izoh", 200, required=False)
        elif kind == "pubg":
            pid = text_field(body, "player_id", "PUBG ID", 20)
            if not re.fullmatch(r"\d{5,15}", pid):
                raise Fail("PUBG ID faqat raqamlardan iborat bo'ladi")
            data["player_id"] = pid
        elif kind == "number":
            status = "wait_number"
        elif kind == "capcut":
            data["warranty"] = "1 hafta" if value == "1" else "yo'q"
        elif kind == "steam":
            login = text_field(body, "login", "Steam login", 64)
            if not STEAM_LOGIN.match(login):
                raise Fail("Email emas, Steam loginini yozing (lotin harf, raqam, _)")
            if steam_check.configured() and not await login_exists(login):
                raise Fail("Bunday Steam login topilmadi yoki uni to'ldirib bo'lmaydi")
            data["steam_login"], data["usd"] = login, value
            data["checked"] = "avtomatik o'tgan" if steam_check.configured() else ""
        else:
            data["field_value"] = text_field(body, "field_value", "Ma'lumot", 300)
        o = await db.buy(uid, kind, title, price, data, status)
        if not o:
            raise Fail("NO_MONEY")
    tg.background(tg.place_order(o))
    return web.json_response({"ok": True, "id": o["id"]})


async def order_code(request) -> web.Response:
    body = await request.json()
    if not await tg.request_code(int(body["id"]), request["user"]["id"]):
        raise Fail("So'rov allaqachon yuborilgan yoki buyurtma yopilgan")
    return web.json_response({"ok": True})


async def review(request) -> web.Response:
    body, uid = await request.json(), request["user"]["id"]
    text = " ".join(str(body.get("text", "")).split())
    if not 2 <= len(text) <= 200:
        raise Fail("Xulosa 2 dan 200 belgigacha bo'lsin")
    if re.search(r"https?:|t\.me|www\.|@", text, re.I):
        raise Fail("Xulosada havola yoki username bo'lmasin")
    oid = await db.pool.fetchval(
        "UPDATE orders SET data = data || $3::jsonb WHERE id=$1 AND user_id=$2 AND status='done' "
        "AND NOT data ? 'review' RETURNING id", int(body["id"]), uid, {"review": text})
    if not oid:
        raise Fail("Bu buyurtmaga xulosa yozib bo'lmaydi")
    tg.background(tg.publish_review(oid))
    return web.json_response({"ok": True})


# ---------------- Reklamalar ----------------

def image_type(b: bytes) -> str | None:
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"


async def ad_upload(request) -> web.Response:
    form = await request.post()
    f = form.get("file")
    content = f.file.read() if isinstance(f, web.FileField) else b""
    mime = image_type(content)
    if not mime or len(content) > 3 * 1024 * 1024:
        raise Fail("JPG, PNG, GIF yoki WEBP rasm tanlang (3 MB gacha)")
    if await db.pool.fetchval("SELECT count(*) FROM ads") >= 8:
        raise Fail("Ko'pi bilan 8 ta reklama. Avval eskisini o'chiring")
    link = str(form.get("link", ""))
    if link not in ("", "stars", "premium", "number", "steam", "roblox", "pubg", "capcut"):
        raise Fail("Bo'lim noto'g'ri")
    await db.pool.execute("INSERT INTO ads(image,mime,link) VALUES($1,$2,$3)", content, mime, link)
    return web.json_response({"ok": True})


async def ad_image(request) -> web.Response:
    r = await db.pool.fetchrow("SELECT image,mime FROM ads WHERE id=$1", int(request.match_info["id"]))
    if not r:
        raise web.HTTPNotFound()
    return web.Response(body=r["image"], content_type=r["mime"],
                        headers={"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"})


async def topup_create(request) -> web.Response:
    body, uid = await request.json(), request["user"]["id"]
    s = await db.settings()
    amount = int(body["amount"])
    lo, hi = int(s["topup_min"]), int(s["topup_max"])
    if not lo <= amount <= hi:
        raise Fail(f"Summa {tg.money(lo)} dan {tg.money(hi)} gacha bo'lishi kerak")
    if not s["card_number"]:
        raise Fail("Karta hali kiritilmagan. Adminga yozing")
    async with db.pool.acquire() as c, c.transaction():
        await c.execute("SELECT pg_advisory_xact_lock(777)")  # bir xil summa ikki kishiga tushmasin
        if await c.fetchval("SELECT count(*) FROM topups WHERE user_id=$1 AND status='pending'", uid) >= 3:
            raise Fail("Oldingi cheklaringiz tekshirilmoqda, biroz kuting")
        await c.execute("UPDATE topups SET status='expired' WHERE user_id=$1 AND status='waiting'", uid)
        busy = {r[0] for r in await c.fetch(
            "SELECT pay_amount FROM topups WHERE status IN ('waiting','pending') AND created > now() - interval '1 day'")}
        free = [amount + x for x in range(1, 1000) if amount + x not in busy]
        if not free:
            raise Fail("Boshqa summa kiriting")
        t = await c.fetchrow("INSERT INTO topups(user_id,amount,pay_amount) VALUES($1,$2,$3) RETURNING id,pay_amount,status",
                             uid, amount, random.choice(free))
    return web.json_response({"topup": dict(t), "card_number": s["card_number"], "card_holder": s["card_holder"]})


async def topup_receipt(request) -> web.Response:
    form = await request.post()
    f = form.get("file")
    if not isinstance(f, web.FileField):
        raise Fail("Chek faylini tanlang")
    content = f.file.read()
    is_photo = f.content_type.startswith("image/")
    if not content or not (is_photo or f.content_type == "application/pdf"):
        raise Fail("Chek rasm yoki PDF bo'lishi kerak")
    ok = await tg.submit_receipt(int(form["id"]), request["user"]["id"], content,
                                 (f.filename or "chek.jpg")[-60:], is_photo and len(content) < 9_000_000)
    if not ok:
        raise Fail("Chek yuborilmadi. Yangi to'lov oching yoki chekni botga rasm qilib yuboring")
    return web.json_response({"ok": True})


async def topup_cancel(request) -> web.Response:
    await db.pool.execute("UPDATE topups SET status='expired' WHERE user_id=$1 AND status='waiting'", request["user"]["id"])
    return web.json_response({"ok": True})


# ---------------- Admin API ----------------

TODAY = "(created AT TIME ZONE 'Asia/Tashkent')::date = (now() AT TIME ZONE 'Asia/Tashkent')::date"


async def admin_api(request) -> web.Response:
    action, q = request.match_info["action"], db.pool
    body = await request.json()
    out: dict = {"ok": True}

    if action == "stats":
        out["stats"] = dict(await q.fetchrow(f"""SELECT
          (SELECT count(*) FROM users) users,
          (SELECT count(*) FROM users WHERE {TODAY}) users_today,
          (SELECT count(*) FROM users WHERE banned) banned,
          (SELECT COALESCE(sum(balance),0)::bigint FROM users) balances,
          (SELECT count(*) FROM orders WHERE {TODAY} AND status<>'cancelled') orders_today,
          (SELECT COALESCE(sum(price),0)::bigint FROM orders WHERE {TODAY} AND status='done') sales_today,
          (SELECT COALESCE(sum(price),0)::bigint FROM orders WHERE status='done') sales_total,
          (SELECT COALESCE(sum(pay_amount),0)::bigint FROM topups WHERE {TODAY} AND status='approved') topups_today,
          (SELECT COALESCE(sum(pay_amount),0)::bigint FROM topups WHERE status='approved') topups_total"""))
        out["by_kind"] = rows(await q.fetch(
            f"SELECT kind, count(*) n, sum(price)::bigint total FROM orders WHERE {TODAY} AND status='done' GROUP BY kind"))
    elif action == "users":
        term = str(body.get("q", "")).strip().lstrip("@")
        out["users"] = rows(await q.fetch(
            "SELECT id,username,name,balance,banned FROM users WHERE $1='' OR id::text=$1 OR "
            "strpos(lower(username), lower($1))>0 OR strpos(lower(name), lower($1))>0 ORDER BY created DESC LIMIT 40", term))
    elif action == "ban":
        uid = int(body["id"])
        if uid in tg.ADMINS:
            raise Fail("Adminni bloklab bo'lmaydi")
        await q.execute("UPDATE users SET banned=$2 WHERE id=$1", uid, bool(body["banned"]))
    elif action == "balance":
        uid, delta = int(body["id"]), int(body["delta"])
        bal = await q.fetchval("UPDATE users SET balance=balance+$2 WHERE id=$1 AND balance+$2>=0 RETURNING balance", uid, delta)
        if bal is None:
            raise Fail("Balans yetarli emas yoki foydalanuvchi topilmadi")
        sign = "qo'shildi" if delta > 0 else "yechildi"
        await tg.notify(uid, f"💰 Admin balansingizga o'zgartirish kiritdi: {tg.money(abs(delta))} {sign}.")
    elif action == "orders":
        out["orders"] = rows(await q.fetch(
            "SELECT o.id,o.kind,o.title,o.price,o.status,o.created,o.user_id,u.username,u.name,o.data->>'target' target "
            "FROM orders o JOIN users u ON u.id=o.user_id "
            "ORDER BY (o.status IN ('done','cancelled')), o.id DESC LIMIT 60"))
        out["topups"] = rows(await q.fetch(
            "SELECT t.id,t.pay_amount,t.user_id,u.username,u.name FROM topups t JOIN users u ON u.id=t.user_id "
            "WHERE t.status='pending' ORDER BY t.id"))
    elif action == "order_action":
        oid = int(body["id"])
        if body["do"] == "resend":
            o = await db.order(oid)
            if not o or not tg.order_keyboard(o):
                raise Fail("Bu buyurtmada amal yo'q")
            await tg.notify_order(o, "🔔 Buyurtma")
        elif not await (tg.complete_order if body["do"] == "done" else tg.cancel_order)(oid):
            raise Fail("Buyurtma holati mos emas")
    elif action == "topup_action":
        if not await tg.decide_topup(int(body["id"]), bool(body["approve"])):
            raise Fail("Allaqachon ko'rib chiqilgan")
    elif action == "broadcast":
        tg.background(tg.broadcast(text_field(body, "text", "Xabar", 3500)))
    elif action == "ads":
        out["ads"] = rows(await q.fetch("SELECT id,link FROM ads ORDER BY id"))
    elif action == "ad_delete":
        await q.execute("DELETE FROM ads WHERE id=$1", int(body["id"]))
    elif action == "review_test":
        chat = (await db.settings())["review_chat"]
        if not chat:
            raise Fail("Avval guruh ID'sini kiritib, saqlang")
        try:
            await tg.bot.send_message(chat, "✅ AXISRA.UZ ORDERS: guruh ulandi.")
        except Exception as e:
            raise Fail(f"Guruhga yuborilmadi: {str(e)[:150]}")
    elif action == "category_save":
        title = text_field(body, "title", "Nomi", 50)
        emoji = text_field(body, "emoji", "Emoji", 20, required=False) or "1f381"
        field = text_field(body, "field", "Maydon", 60, required=False)
        if body.get("id"):
            await q.execute("UPDATE categories SET title=$2, field=$3, active=$4 WHERE id=$1",
                            int(body["id"]), title, field, bool(body.get("active", True)))
        else:
            await q.execute("INSERT INTO categories(kind,title,emoji,field,sort) VALUES('custom',$1,$2,$3,100)",
                            title, emoji, field)
    elif action == "product_save":
        title, price = text_field(body, "title", "Nomi", 60), int(body["price"])
        if price <= 0:
            raise Fail("Narx 0 dan katta bo'lishi kerak")
        value = text_field(body, "value", "Qiymat", 20, required=False)
        if body.get("id"):
            p = await q.fetchrow("SELECT c.kind FROM products p JOIN categories c ON c.id=p.category_id WHERE p.id=$1", int(body["id"]))
        else:
            p = await q.fetchrow("SELECT kind FROM categories WHERE id=$1", int(body["category_id"]))
        if not p or p["kind"] in ("stars", "steam"):
            raise Fail("Bu kategoriyaga mahsulot qo'shib bo'lmaydi")
        if p["kind"] == "premium" and value not in ("3", "6", "12"):
            raise Fail("Premium uchun qiymat 3, 6 yoki 12 (oy) bo'lishi kerak")
        if p["kind"] == "capcut" and not (value.isdigit() and int(value) > 0):
            raise Fail("CapCut uchun qiymat oylar soni: 1, 6, 12")
        if p["kind"] == "number":
            value = value.lower()
            if not re.fullmatch("[a-z]{2}", value):
                raise Fail("Raqam uchun qiymat — davlat kodi, masalan uz, us, tr")
        if body.get("id"):
            await q.execute("UPDATE products SET title=$2, price=$3, value=$4 WHERE id=$1", int(body["id"]), title, price, value)
        else:
            await q.execute("INSERT INTO products(category_id,title,price,value,sort) VALUES($1,$2,$3,$4,1000)",
                            int(body["category_id"]), title, price, value)
    elif action == "product_delete":
        await q.execute("UPDATE products SET active=FALSE WHERE id=$1", int(body["id"]))
    elif action == "settings_get":
        s = await db.settings()
        out["settings"] = {k: s[k] for k in db.DEFAULT_SETTINGS}
        out["fragment"] = fragment_auto.configured()
    elif action == "settings_save":
        new = {k: str(v).strip()[:100] for k, v in body["settings"].items() if k in db.DEFAULT_SETTINGS}
        for k in ("star_price", "star_min", "star_max", "topup_min", "topup_max", "usd_rate", "steam_min", "steam_max"):
            if k in new and (not new[k].isdigit() or int(new[k]) <= 0):
                raise Fail("Narx va limitlar musbat son bo'lishi kerak")
        if int(new.get("star_min", 50)) < 50:
            raise Fail("Fragment 50 tadan kam Stars sotmaydi")
        for k, v in new.items():
            await q.execute("UPDATE settings SET value=$2 WHERE key=$1", k, v)
    elif action == "wallet":
        if not fragment_auto.configured():
            raise Fail("Fragment sozlanmagan (Render → Environment)")
        try:
            out["wallet"] = await asyncio.wait_for(fragment_auto.wallet(), 30)
        except Exception as e:
            raise Fail(f"Hamyon xatosi: {e}")
    elif action == "export":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["id", "username", "name", "balance", "banned", "created"])
        for r in await q.fetch("SELECT id,username,name,balance,banned,created FROM users ORDER BY created"):
            # Excel formulasi sifatida ochilmasin
            w.writerow([f"'{v}" if isinstance(v, str) and v[:1] in "=+-@" else v for v in r.values()])
        await tg.bot.send_document(request["user"]["id"], BufferedInputFile(buf.getvalue().encode("utf-8-sig"), "userlar.csv"))
    else:
        raise Fail("Noma'lum amal")
    return web.json_response(out)


# ---------------- Ishga tushirish ----------------

async def index(_):
    return web.FileResponse(ROOT / "index.html", headers={"Cache-Control": "no-cache"})


async def health(_):
    return web.Response(text="ok")


IMAGES = ("roblox.png", "robux.png", "pubg.png",
          "uc.jpg", "phone.jpg", "phone1.jpg", "stars1.jpg", "stars2.jpg", "premium1.jpg", "premium2.jpg",
          "capcut.png", "steam1.jpg", "axisrauzlogo.jpg", "capcutvideo.mp4")


def find_file(name: str) -> Path | None:
    """Katta-kichik harf farqi va .jpg/.jpeg/.png adashishini kechiradi."""
    name = name.lower()
    if name not in IMAGES:
        return None
    files = {p.name.lower(): p for p in ROOT.iterdir() if p.is_file()}
    stem, ext = name.rsplit(".", 1)
    options = [name] + ([f"{stem}.{e}" for e in ("jpg", "jpeg", "png")] if ext in ("jpg", "png") else [])
    if name == "premium1.jpg":
        options += ["premiun1.jpg", "premiun1.jpeg", "premiun1.png"]
    return next((files[o] for o in options if o in files), None)


async def image(request):
    path = find_file(request.match_info["name"])
    if not path:
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Cache-Control": "public, max-age=3600"})


async def recover():
    """Server qayta ishga tushganda yarim qolgan avto buyurtmalar adminga o'tadi (ikki marta yubormaslik uchun)."""
    for r in await db.pool.fetch("SELECT id FROM orders WHERE status='processing'"):
        o = await db.move(r["id"], ("processing",), "manual")
        if o:
            await tg.notify_order(o, "⚠️ Server qayta ishga tushdi. Hamyon tarixini TEKSHIRING: yuborilgan bo'lishi mumkin.")


def make_app() -> web.Application:
    app = web.Application(middlewares=[api_guard], client_max_size=12 * 1024 * 1024)
    app.router.add_get("/", index)
    app.router.add_get("/health", health)
    app.router.add_get("/img/{name}", image)
    app.router.add_post("/api/state", state)
    app.router.add_post("/api/check_user", check_user)
    app.router.add_post("/api/buy", buy)
    app.router.add_post("/api/order/code", order_code)
    app.router.add_post("/api/topup", topup_create)
    app.router.add_post("/api/topup/receipt", topup_receipt)
    app.router.add_post("/api/topup/cancel", topup_cancel)
    app.router.add_post("/api/review", review)
    app.router.add_post("/api/steam_check", steam_login_check)
    app.router.add_post("/api/admin/ad_upload", ad_upload)
    app.router.add_post("/api/admin/{action}", admin_api)
    app.router.add_get("/ad/{id:\\d+}", ad_image)
    return app


async def main():
    database = os.getenv("DATABASE_URL", "").strip()
    if not database or not os.getenv("BOT_TOKEN"):
        raise SystemExit("BOT_TOKEN va DATABASE_URL o'zgaruvchilarini kiriting (QOLLANMA.md ga qarang)")
    await db.init(database)
    bot, dp = tg.create()
    app = make_app()
    secret = hashlib.sha256(("hook" + os.environ["BOT_TOKEN"]).encode()).hexdigest()[:40]
    if tg.APP_URL.startswith("https://"):
        SimpleRequestHandler(dp, bot, secret_token=secret).register(app, path="/webhook")

    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()
    await recover()

    if tg.APP_URL.startswith("https://"):
        await bot.set_webhook(f"{tg.APP_URL}/webhook", secret_token=secret,
                              allowed_updates=dp.resolve_used_update_types())
        await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Do'kon", web_app=WebAppInfo(url=tg.APP_URL)))
        log.info("Tayyor! Mini app manzili: %s", tg.APP_URL)
        try:
            await asyncio.Event().wait()
        finally:
            await fragment_auto.close()
            await runner.cleanup()
            await bot.session.close()
    else:
        await bot.delete_webhook()
        log.info("Lokal rejim (polling)")
        await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
