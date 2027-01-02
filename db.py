"""PostgreSQL bilan ishlash (jadvallar, boshlang'ich narxlar, balans)."""
import json
import re
from pathlib import Path

import asyncpg

pool: asyncpg.Pool | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id BIGINT PRIMARY KEY, username TEXT, name TEXT, balance BIGINT NOT NULL DEFAULT 0 CHECK (balance >= 0),
  banned BOOLEAN NOT NULL DEFAULT FALSE, created TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS categories(
  id SERIAL PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, emoji TEXT NOT NULL DEFAULT '1f381',
  field TEXT NOT NULL DEFAULT '', sort INT NOT NULL DEFAULT 0, active BOOLEAN NOT NULL DEFAULT TRUE);
CREATE TABLE IF NOT EXISTS products(
  id SERIAL PRIMARY KEY, category_id INT NOT NULL REFERENCES categories(id), title TEXT NOT NULL,
  price BIGINT NOT NULL, value TEXT NOT NULL DEFAULT '', sort INT NOT NULL DEFAULT 0,
  active BOOLEAN NOT NULL DEFAULT TRUE);
CREATE TABLE IF NOT EXISTS orders(
  id SERIAL PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id), kind TEXT NOT NULL, title TEXT NOT NULL,
  price BIGINT NOT NULL, data JSONB NOT NULL DEFAULT '{}', status TEXT NOT NULL,
  created TIMESTAMPTZ NOT NULL DEFAULT now(), updated TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS topups(
  id SERIAL PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id), amount BIGINT NOT NULL,
  pay_amount BIGINT NOT NULL, status TEXT NOT NULL DEFAULT 'waiting',
  created TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ads(
  id SERIAL PRIMARY KEY, image BYTEA NOT NULL, mime TEXT NOT NULL, link TEXT NOT NULL DEFAULT '',
  active BOOLEAN NOT NULL DEFAULT TRUE);
CREATE SEQUENCE IF NOT EXISTS review_seq;
CREATE TABLE IF NOT EXISTS channels(
  id SERIAL PRIMARY KEY, chat_id BIGINT UNIQUE NOT NULL, title TEXT NOT NULL, link TEXT NOT NULL,
  request BOOLEAN NOT NULL DEFAULT FALSE);
ALTER TABLE channels ADD COLUMN IF NOT EXISTS photo BYTEA;
CREATE TABLE IF NOT EXISTS join_requests(chat_id BIGINT NOT NULL, user_id BIGINT NOT NULL, PRIMARY KEY(chat_id, user_id));
"""

DEFAULT_SETTINGS = {
    "card_number": "5614 6826 1949 0776", "card_holder": "", "star_price": "200", "star_min": "50", "star_max": "10000",
    "topup_min": "5000", "topup_max": "10000000", "auto_fragment": "1", "maintenance": "0", "support": "axisra",
    "usd_rate": "13000", "steam_min": "100", "steam_max": "500", "review_chat": "", "ny_banner": "1",
}

SEED = [
    # kind, title, emoji, products[(title, price, value)]
    ("stars", "Telegram Stars", "2b50", []),
    ("premium", "Telegram Premium", "1f48e",
     [("3 oy", 165000, "3"), ("6 oy", 230000, "6"), ("12 oy", 395000, "12")]),
    ("roblox", "Roblox Robux", "1f3ae",
     [(f"{v} Robux", p, str(v)) for v, p in [(40, 13000), (80, 19000), (120, 26000), (160, 32500),
                                            (200, 38500), (240, 46000), (800, 145000)]]),
    ("pubg", "PUBG Mobile UC", "1f3af",
     [(f"{v} UC", p, str(v)) for v, p in [
         (60, 12000), (120, 23500), (180, 35200), (660, 114500), (720, 127000), (985, 173000),
         (1320, 231500), (1800, 288500), (1920, 310000), (2125, 348990), (3120, 510000), (3850, 560000),
         (5170, 785000), (5650, 850000), (8100, 1090000), (11950, 1640000), (16200, 2165000),
         (24300, 3215000)]]),
    ("number", "Telegram raqam", "1f4f1",
     [("O'zbekiston", 15000, "uz"), ("Amerika", 15000, "us"), ("Kanada", 10000, "ca"),
      ("Bangladesh", 10000, "bd"), ("Kenya", 12000, "ke"), ("Xitoy", 10000, "cn"),
      ("Buyuk Britaniya", 15000, "gb"), ("Yaponiya", 15000, "jp"), ("Argentina", 17000, "ar")]),
]


async def _init_conn(conn):
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def init(url: str):
    global pool
    # Neon manzilidagi channel_binding parametrini asyncpg tushunmaydi
    url = re.sub(r"([?&])channel_binding=[^&]*&?", r"\1", url.strip().strip("'\"")).rstrip("?&")
    # statement_cache_size=0: Neon/Supabase "pooler" manzillari bilan ham ishlashi uchun
    pool = await asyncpg.create_pool(url, min_size=1, max_size=8, init=_init_conn,
                                     statement_cache_size=0, max_inactive_connection_lifetime=60)
    async with pool.acquire() as c, c.transaction():
        await c.execute(SCHEMA)
        for k, v in DEFAULT_SETTINGS.items():
            await c.execute("INSERT INTO settings VALUES($1,$2) ON CONFLICT DO NOTHING", k, v)
        # oldingi versiyada karta bo'sh saqlangan bo'lsa to'ldiriladi (admin kiritganiga tegilmaydi)
        await c.execute("UPDATE settings SET value=$1 WHERE key='card_number' AND value=''",
                        DEFAULT_SETTINGS["card_number"])
        if not await c.fetchval("SELECT count(*) FROM categories"):
            for i, (kind, title, emoji, products) in enumerate(SEED):
                cid = await c.fetchval(
                    "INSERT INTO categories(kind,title,emoji,sort) VALUES($1,$2,$3,$4) RETURNING id",
                    kind, title, emoji, i)
                for j, (t, price, value) in enumerate(products):
                    await c.execute(
                        "INSERT INTO products(category_id,title,price,value,sort) VALUES($1,$2,$3,$4,$5)",
                        cid, t, price, value, j)
        await _add_new(c)


async def _add_new(c):
    """Keyin qo'shilgan bo'limlar: eski bazaga ham bir marta qo'shiladi."""
    if not await c.fetchval("SELECT 1 FROM categories WHERE kind='steam'"):
        await c.execute("INSERT INTO categories(kind,title,emoji,sort) VALUES('steam','Steam to''ldirish','1f3ae',5)")
    if not await c.fetchval("SELECT 1 FROM categories WHERE kind='capcut'"):
        cid = await c.fetchval("INSERT INTO categories(kind,title,emoji,sort) VALUES('capcut','CapCut Pro','1f3ac',6) RETURNING id")
        for j, (months, price) in enumerate([(1, 45000), (6, 155000), (12, 290000)]):
            await c.execute("INSERT INTO products(category_id,title,price,value,sort) VALUES($1,$2,$3,$4,$5)",
                            cid, f"{months} oylik", price, str(months), j)
    # tayyor reklamalar faqat bir marta qo'yiladi (admin o'chirsa qaytib kelmaydi)
    for name, link in (("reklama_steam.jpg", "steam"), ("reklama_stars.jpg", "stars")):
        path, key = Path(__file__).parent / name, "seeded:" + name
        if path.is_file() and not await c.fetchval("SELECT 1 FROM settings WHERE key=$1", key):
            await c.execute("INSERT INTO ads(image,mime,link) VALUES($1,'image/jpeg',$2)", path.read_bytes(), link)
            await c.execute("INSERT INTO settings VALUES($1,'1')", key)


async def settings() -> dict:
    return {r["key"]: r["value"] for r in await pool.fetch("SELECT * FROM settings")}


async def upsert_user(uid: int, username: str | None, name: str):
    return await pool.fetchrow(
        "INSERT INTO users(id,username,name) VALUES($1,$2,$3) "
        "ON CONFLICT(id) DO UPDATE SET username=$2, name=$3 RETURNING *", uid, username, name)


async def user(uid: int):
    return await pool.fetchrow("SELECT * FROM users WHERE id=$1", uid)


async def order(oid: int):
    return await pool.fetchrow("SELECT * FROM orders WHERE id=$1", oid)


async def move(oid: int, old: tuple, new: str, extra: dict | None = None):
    """Buyurtma holatini faqat kutilgan holatdan o'zgartiradi (ikki marta bosishdan himoya)."""
    return await pool.fetchrow(
        "UPDATE orders SET status=$3, data = data || $4::jsonb, updated=now() "
        "WHERE id=$1 AND status = ANY($2::text[]) RETURNING *", oid, list(old), new, extra or {})


async def refund(oid: int, old: tuple):
    """Bekor qilish + pulni qaytarish bitta tranzaksiyada."""
    async with pool.acquire() as c, c.transaction():
        o = await c.fetchrow(
            "UPDATE orders SET status='cancelled', data = data - 'password' - 'login', updated=now() "
            "WHERE id=$1 AND status = ANY($2::text[]) RETURNING *", oid, list(old))
        if o:
            await c.execute("UPDATE users SET balance=balance+$2 WHERE id=$1", o["user_id"], o["price"])
        return o


async def buy(uid: int, kind: str, title: str, price: int, data: dict, status: str):
    """Balansdan yechadi va buyurtma ochadi. Pul yetmasa None."""
    async with pool.acquire() as c, c.transaction():
        ok = await c.fetchval(
            "UPDATE users SET balance=balance-$2 WHERE id=$1 AND balance>=$2 AND NOT banned RETURNING id",
            uid, price)
        if not ok:
            return None
        return await c.fetchrow(
            "INSERT INTO orders(user_id,kind,title,price,data,status) VALUES($1,$2,$3,$4,$5,$6) RETURNING *",
            uid, kind, title, price, data, status)
