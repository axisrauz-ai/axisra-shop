"""Steam loginni FazerCards API orqali tekshirish. Kalit faqat Render → Environment da turadi."""
import os
import time

from aiohttp import ClientSession, ClientTimeout

cache: dict[str, tuple[float, bool]] = {}


def configured() -> bool:
    return bool(os.getenv("FAZER_API_KEY", "").strip())


async def can_refill(login: str) -> bool:
    """True — to'ldirsa bo'ladi; False — bunday login yo'q yoki to'ldirib bo'lmaydi. Xizmat ishlamasa xato beradi."""
    key = login.lower()
    hit = cache.get(key)
    if hit and time.monotonic() - hit[0] < 300:
        return hit[1]
    base = os.getenv("FAZER_URL", "https://api.fzr.cards/api/v2").rstrip("/")
    async with ClientSession(timeout=ClientTimeout(total=12)) as s:
        async with s.post(f"{base}/steam-topup/check-login", json={"steamLogin": login},
                          headers={"X-API-Key": os.environ["FAZER_API_KEY"].strip()}) as r:
            d = await r.json(content_type=None)
            if r.status != 200 or not isinstance(d, dict) or not d.get("ok") or "can_refill" not in d:
                raise RuntimeError(f"{r.status}: {str(d)[:200]}")
    if len(cache) > 2000:
        cache.clear()
    cache[key] = (time.monotonic(), d["can_refill"] is True)
    return d["can_refill"] is True
