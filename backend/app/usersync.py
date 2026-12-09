"""Foydalanuvchilar ro'yxatini Supabase jadvaliga (public.users_view) nusxalash — faqat Supabase panelida KO'RISH uchun.

- Asosiy baza SQLite'da qoladi; bu faqat bir tomonlama nusxa (SQLite -> Supabase).
- Parol hash'i, avatar, bildirishnoma sozlamalari NUSXALANMAYDI.
- Server yonganda barcha foydalanuvchilar yuklanadi, keyin har USERS_SYNC_SEC soniyada o'zgarish bo'lsa yangilanadi
  (ro'yxatdan o'tish, email tasdiqlash, profil o'zgarishi — hammasi shu yerda ushlanadi).
- O'chirilgan akkauntlar deleted_at ustuni bilan ko'rinadi; Supabase'dan hech narsa o'chirilmaydi.
- Jadvalni bir marta yaratish: backend/scripts/supabase_users.sql (Supabase > SQL Editor).
"""
import hashlib
import json
import logging
import threading
import urllib.error
import urllib.request

from .config import settings
from .db import get_db

log = logging.getLogger("carrent.usersync")
_stop = threading.Event()
_state = {"sig": None, "last_ok": None, "last_error": None, "count": 0}
_lock = threading.Lock()
_TABLE = "users_view"


def enabled() -> bool:
    return bool(settings.SUPABASE_URL and settings.SUPABASE_SERVICE_KEY)


def _ts(v):
    """SQLite 'YYYY-MM-DD HH:MM:SS' (UTC) -> ISO 8601."""
    if not v:
        return None
    s = str(v).replace(" ", "T")
    return s if s.endswith("Z") or "+" in s[10:] else s + "Z"


def _rows() -> list[dict]:
    with get_db() as db:
        cur = db.execute("SELECT id, full_name, email, phone, phone_norm, region, district, role, active_mode, lang, "
                         "is_active, email_verified, phone_verified, created_at, deleted_at FROM users ORDER BY id")
        out = []
        for r in cur.fetchall():
            out.append({
                "id": r["id"], "full_name": r["full_name"], "email": r["email"], "phone": r["phone"] or None,
                "phone_norm": r["phone_norm"], "region": r["region"], "district": r["district"], "role": r["role"],
                "active_mode": r["active_mode"], "lang": r["lang"], "is_active": bool(r["is_active"]),
                "email_verified": bool(r["email_verified"]), "phone_verified": bool(r["phone_verified"]),
                "created_at": _ts(r["created_at"]), "deleted_at": _ts(r["deleted_at"]),
            })
        return out


def _post(rows: list[dict]) -> None:
    key = settings.SUPABASE_SERVICE_KEY
    headers = {"apikey": key, "Content-Type": "application/json", "Prefer": "resolution=merge-duplicates,return=minimal"}
    if key.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {key}"
    url = f"{settings.SUPABASE_URL}/rest/v1/{_TABLE}?on_conflict=id"
    req = urllib.request.Request(url, data=json.dumps(rows).encode(), method="POST", headers=headers)
    urllib.request.urlopen(req, timeout=30).read()


def sync_now(force: bool = False) -> bool:
    if not enabled():
        return False
    with _lock:
        try:
            rows = _rows()
            sig = hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()
            if not force and sig == _state["sig"]:
                return True
            for i in range(0, len(rows), 500):
                _post(rows[i:i + 500])
            _state.update(sig=sig, last_ok=True, last_error=None, count=len(rows))
            log.info("Foydalanuvchilar Supabase'ga nusxalandi: %d ta", len(rows))
            return True
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read(300).decode("utf-8", "replace")
            except Exception:
                pass
            hint = " — jadval yo'q: backend/scripts/supabase_users.sql ni Supabase SQL Editor'da ishga tushiring" if e.code == 404 else ""
            _state["last_error"] = f"HTTP {e.code}{hint}"
            log.warning("Users sinxronizatsiyasi xato: HTTP %s%s %s", e.code, hint, " ".join(body.split())[:150])
            return False
        except Exception as e:
            _state["last_error"] = type(e).__name__
            log.warning("Users sinxronizatsiyasi xato: %s", type(e).__name__)
            return False


def _loop():
    while not _stop.wait(max(10, settings.USERS_SYNC_SEC)):
        sync_now()


def start() -> None:
    if enabled():
        threading.Thread(target=sync_now, kwargs={"force": True}, name="users-sync-first", daemon=True).start()
        threading.Thread(target=_loop, name="users-sync", daemon=True).start()
        log.info("Users sinxronizatsiyasi yoqilgan (har %d soniyada)", settings.USERS_SYNC_SEC)


def stop() -> None:
    _stop.set()
    sync_now()


def status() -> dict:
    return {"enabled": enabled(), "last_ok": _state["last_ok"], "last_error": _state["last_error"], "count": _state["count"]}
