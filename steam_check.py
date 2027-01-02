"""Steam loginni tekshirish.

Odatda BEPUL: Steam'ning ro'yxatdan o'tish sahifasidagi "bu nom band emasmi?" so'rovi ishlatiladi.
Nom band bo'lsa, demak shunday akkaunt bor. Bu rasmiy API emas: Steam uni o'zgartirishi yoki cheklashi mumkin.

Render → Environment:
  FAZER_API_KEY   qo'yilsa, o'rniga FazerCards (pullik) tekshiruvi ishlaydi
  STEAM_CHECK=off tekshiruv o'chadi (faqat login yozilishi tekshiriladi)
"""
import asyncio
import os
import time

from aiohttp import ClientSession, ClientTimeout

cache: dict[str, tuple[float, bool]] = {}
lock = asyncio.Lock()


def fazer_key() -> str:
    return os.getenv("FAZER_API_KEY", "").strip()


def configured() -> bool:
    return os.getenv("STEAM_CHECK", "").strip().lower() != "off"


async def _steam(s: ClientSession, login: str) -> bool:
    url = os.getenv("STEAM_URL", "https://store.steampowered.com/join/checkavail/")
    async with lock:  # Steam bizni bloklamasligi uchun so'rovlar navbat bilan
        async with s.get(url, params={"accountname": login, "count": "1"},
                         headers={"User-Agent": "Mozilla/5.0", "X-Requested-With": "XMLHttpRequest"}) as r:
            d = await r.json(content_type=None) if r.status == 200 else None
        await asyncio.sleep(0.3)
    if not isinstance(d, dict) or not isinstance(d.get("bAvailable"), bool):
        raise RuntimeError(f"Steam javobi {r.status}: {str(d)[:150]}")
    return d["bAvailable"] is False  # band = akkaunt bor


async def _fazer(s: ClientSession, login: str) -> bool:
    base = os.getenv("FAZER_URL", "https://api.fzr.cards/api/v2").rstrip("/")
    async with s.post(f"{base}/steam-topup/check-login", json={"steamLogin": login},
                      headers={"X-API-Key": fazer_key()}) as r:
        d = await r.json(content_type=None)
        if r.status != 200 or not isinstance(d, dict) or not d.get("ok") or "can_refill" not in d:
            raise RuntimeError(f"{r.status}: {str(d)[:200]}")
    return d["can_refill"] is True


async def can_refill(login: str) -> bool:
    """True — akkaunt bor; False — topilmadi. Xizmat ishlamasa xato beradi."""
    key = login.lower()
    hit = cache.get(key)
    if hit and time.monotonic() - hit[0] < 300:
        return hit[1]
    async with ClientSession(timeout=ClientTimeout(total=12)) as s:
        found = await (_fazer if fazer_key() else _steam)(s, login)
    if len(cache) > 2000:
        cache.clear()
    cache[key] = (time.monotonic(), found)
    return found
