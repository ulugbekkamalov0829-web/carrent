"""Foydalanuvchilar ro'yxatini Supabase jadvaliga (public.users_view) nusxalash — faqat Supabase panelida KO'RISH uchun.

- Asosiy baza SQLite'da qoladi; bu faqat bir tomonlama nusxa (SQLite -> Supabase).
- Parol hash'i, avatar, bildirishnoma sozlamalari NUSXALANMAYDI.
- Server yonganda barcha foydalanuvchilar yuklanadi, keyin har USERS_SYNC_SEC soniyada o'zgarish bo'lsa yangilanadi
  (ro'yxatdan o'tish, email tasdiqlash, profil o'zgarishi — hammasi shu yerda ushlanadi).
- Shuningdek Authentication > Users ro'yxatiga ham yaratiladi (Admin API; parolsiz, xat yuborilmaydi, saytga kirishga ta'siri yo'q).
  Faqat yaratish: mavjud Auth foydalanuvchisi o'zgartirilmaydi va o'chirilmaydi.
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
_state = {"sig": None, "last_ok": None, "last_error": None, "auth_error": None, "count": 0}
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


_auth_known: set | None = None   # Supabase Auth'da allaqachon bor emaillar (kichik harfda)


def _auth_req(method: str, path: str, body: dict | None = None):
    key = settings.SUPABASE_SERVICE_KEY
    headers = {"apikey": key, "Content-Type": "application/json"}
    if key.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {key}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{settings.SUPABASE_URL}/auth/v1/{path}", data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
    return json.loads(raw) if raw else {}


def _auth_load_known() -> set:
    known, page = set(), 1
    while True:
        res = _auth_req("GET", f"admin/users?page={page}&per_page=1000")
        users = res.get("users", []) if isinstance(res, dict) else []
        known.update((u.get("email") or "").lower() for u in users)
        if len(users) < 1000:
            return known
        page += 1


def _sync_auth(rows: list[dict]) -> None:
    """Authentication > Users ro'yxatiga yo'q bo'lgan foydalanuvchilarni yaratadi (parolsiz, tasdiqlangan deb)."""
    global _auth_known
    if _auth_known is None:
        _auth_known = _auth_load_known()
    for r in rows:
        em = (r["email"] or "").strip().lower()
        if not em or r["deleted_at"] or em in _auth_known:
            continue
        body = {"email": em, "email_confirm": True,
                "user_metadata": {"full_name": r["full_name"], "carrent_id": r["id"], "phone": r["phone"], "role": r["role"]}}
        try:
            _auth_req("POST", "admin/users", body)
        except urllib.error.HTTPError as e:
            if e.code != 422:     # 422 = email allaqachon bor; boshqasi — xato
                raise
        _auth_known.add(em)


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
            try:
                _sync_auth(rows)
            except Exception as e:     # Auth xatosi jadval nusxasiga xalaqit bermasin; keyingi siklda qayta uriniladi
                _state["auth_error"] = (f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else type(e).__name__)
                log.warning("Auth ro'yxatiga qo'shishda xato: %s", _state["auth_error"])
                return False
            _state["auth_error"] = None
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
    return {"enabled": enabled(), "last_ok": _state["last_ok"], "last_error": _state["last_error"], "auth_error": _state["auth_error"], "count": _state["count"]}
