"""Fragment.com orqali Stars / Premium'ni avtomatik yuborish (pyfragment kutubxonasi)."""
import logging
import os

log = logging.getLogger("fragment")
_client = None


def _env(name: str) -> str:
    return os.getenv(name, "").strip()


def configured() -> bool:
    return all(_env(n) for n in ("WALLET_SEED", "TONAPI_KEY", "STEL_TOKEN", "STEL_TON_TOKEN"))


def client():
    global _client
    if _client is None:
        from pyfragment import FragmentClient
        cookies = {"stel_token": _env("STEL_TOKEN"), "stel_ton_token": _env("STEL_TON_TOKEN")}
        for key in ("STEL_SSID", "STEL_DT"):
            if _env(key):
                cookies[key.lower()] = _env(key)
        _client = FragmentClient(seed=_env("WALLET_SEED"), api_key=_env("TONAPI_KEY"), cookies=cookies,
                                 wallet_version=_env("WALLET_VERSION") or "V5R1")
    return _client


async def send(kind: str, username: str, value: int) -> str:
    """Muvaffaqiyatli bo'lsa tranzaksiya hashini qaytaradi, aks holda xato chiqaradi."""
    c = client()
    if kind == "stars":
        result = await c.purchase_stars(username, amount=value)
    else:
        result = await c.purchase_premium(username, months=value)
    return result.transaction_id


async def check(kind: str, username: str, value: int) -> str | None:
    """Qabul qiluvchining ismini qaytaradi. Topilmasa xato chiqaradi."""
    c = client()
    if kind == "stars":
        r = await c.check_stars_recipient(username)
    else:
        r = await c.check_premium_recipient(username, value)
    return getattr(r, "name", None)


async def wallet() -> str:
    w = await client().get_wallet()
    return f"GRAM: {w.gram_balance}\nUSDT: {w.usdt_balance}\nManzil: {w.address}"


async def close():
    if _client is not None:
        await _client.aclose()
