"""Ilovaning kirish nuqtasi: marshrutlar, middleware'lar, xatolarni qayta ishlash, statik fayllar."""
import logging
import mimetypes
from contextlib import asynccontextmanager

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import settings
from .db import init_db
from .i18n import current_lang, detect_lang, tr
from .routes import applock, growth, passkeys, admin_users, advisor, analytics, auth, bookings, cars, dashboard, drill, rental, trust, ops, payments, smart, social
from .utils import ApiValidationError

log = logging.getLogger("carrent")
mimetypes.add_type("application/manifest+json", ".webmanifest")

SECURITY_HEADERS = {
    b"x-content-type-options": b"nosniff",
    b"x-frame-options": b"DENY",
    b"referrer-policy": b"strict-origin-when-cross-origin",
    b"permissions-policy": b"camera=(self), microphone=(), geolocation=(self)",
    b"content-security-policy": (
        b"default-src 'self'; img-src 'self' data: blob: https://tile.openstreetmap.org https://*.tile.openstreetmap.org; style-src 'self' 'unsafe-inline'; "
        b"script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'; "
        b"object-src 'none'; manifest-src 'self'; worker-src 'self'"
    ),
    b"cross-origin-opener-policy": b"same-origin",
    b"cross-origin-resource-policy": b"same-origin",
}
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
# To'lov provayderlari serverdan-serverga chaqiradi: ularda CSRF sarlavhasi yo'q, o'rniga imzo/parol tekshiriladi
CSRF_EXEMPT = ("/api/payments/click", "/api/payments/payme", "/api/channels/eskiz/callback")
UPLOAD_PATHS = ("/images", "/avatar", "/documents", "/handover")


class BodyTooLarge(Exception):
    pass


class SecurityMiddleware:
    """1) Har javobga xavfsizlik sarlavhalarini qo'shadi.
    2) CSRF himoyasi: API'ga o'zgartiruvchi so'rovlar faqat 'X-Requested-With' sarlavhasi bilan qabul qilinadi.
       Begona sayt brauzer orqali bunday sarlavha qo'sha olmaydi (CORS buni taqiqlaydi)."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        headers = dict(scope.get("headers") or [])
        # So'rov tili: `lang` cookie yoki Accept-Language -> server xabarlari shu tilda qaytadi
        current_lang.set(detect_lang(headers.get(b"cookie", b"").decode("latin-1"),
                                     headers.get(b"accept-language", b"").decode("latin-1")))
        path = scope["path"]
        if scope["method"] in UNSAFE_METHODS and path.startswith("/api/"):
            if headers.get(b"x-requested-with") != b"fetch" and not path.startswith(CSRF_EXEMPT):
                resp = JSONResponse({"detail": tr("CSRF tekshiruvidan o'tmadi")}, status_code=403)
                return await resp(scope, receive, send)
            # So'rov hajmi chegarasi (DoS'dan himoya): JSON uchun 64 KB, rasm yuklash uchun 25 MB
            limit = settings.MAX_UPLOAD_BODY if path.endswith(UPLOAD_PATHS) else settings.MAX_JSON_BODY
            try:
                declared = int(headers.get(b"content-length", b"0") or 0)
            except ValueError:
                declared = 0
            if declared > limit:
                resp = JSONResponse({"detail": tr("So'rov hajmi juda katta")}, status_code=413)
                return await resp(scope, receive, send)
            received = {"n": 0}
            inner_receive = receive

            async def receive():  # Content-Length ko'rsatilmagan oqimli so'rovlar uchun ham sanaymiz
                message = await inner_receive()
                if message["type"] == "http.request":
                    received["n"] += len(message.get("body", b""))
                    if received["n"] > limit:
                        raise BodyTooLarge()
                return message

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                hdrs = list(message.get("headers", []))
                existing = {k.lower() for k, _ in hdrs}
                for k, v in SECURITY_HEADERS.items():
                    if k not in existing:
                        hdrs.append((k, v))
                if scope["path"].startswith("/api/"):
                    hdrs.append((b"cache-control", b"no-store"))
                elif b"cache-control" not in existing and not scope["path"].startswith("/uploads/"):
                    # Sahifa, JS, CSS: har safar serverdan tekshiriladi (ETag) — yangi versiya darhol ko'rinadi
                    hdrs.append((b"cache-control", b"no-cache"))
                if settings.COOKIE_SECURE:
                    hdrs.append((b"strict-transport-security", b"max-age=31536000; includeSubDomains"))
                message["headers"] = hdrs
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except BodyTooLarge:
            resp = JSONResponse({"detail": tr("So'rov hajmi juda katta")}, status_code=413)
            await resp(scope, receive, send)


async def http_error(request: Request, exc: HTTPException):
    if not request.url.path.startswith("/api/") and exc.status_code == 404:
        page = settings.STATIC_DIR / "404.html"
        from starlette.responses import FileResponse
        return FileResponse(page, status_code=404)
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)


async def validation_error(request: Request, exc: ApiValidationError):
    first = exc.errors[0] if exc.errors else {"msg": tr("Ma'lumotlar noto'g'ri")}
    return JSONResponse({"detail": first["msg"], "errors": exc.errors}, status_code=422)


async def server_error(request: Request, exc: Exception):
    log.exception("Kutilmagan xato: %s %s", request.method, request.url.path)
    return JSONResponse({"detail": tr("Serverda kutilmagan xato yuz berdi")}, status_code=500)


async def health(request: Request):
    from . import persist
    st = persist.status()
    return JSONResponse({"status": "ok", "version": APP_VERSION, "storage": "supabase" if st["enabled"] else "local",
                         "storage_ok": st["last_error"] is None if st["enabled"] else None})


async def moved(request: Request):
    """Eski sahifalar birlashtirildi: Biz haqimizda, Tariflar, Aloqa -> Ma'lumot markazi."""
    return RedirectResponse("/info.html", status_code=301)


async def api_not_found(request: Request):
    raise HTTPException(404, tr("API manzili topilmadi"))


@asynccontextmanager
async def lifespan(app):
    from . import persist
    persist.restore()          # Supabase sozlangan bo'lsa: oxirgi nusxani tiklash
    init_db()
    seed_if_requested()
    ensure_personal_accounts()
    try:   # kurs ishi uchun: sinov akkauntlari bo'limlari ma'lumot bilan to'ladi (bir martalik)
        from scripts.enrich_demo import enrich
        if enrich():
            log.info("Sinov akkauntlari namunaviy ma'lumotlar bilan to'ldirildi")
    except Exception:
        log.exception("Namunaviy ma'lumotlarni qo'shib bo'lmadi")
    log.info("Ma'lumotlar bazasi tayyor: %s", settings.DB_PATH)
    persist.start()
    from . import usersync
    usersync.start()    # Supabase'da users_view jadvalini yangilab turadi (faqat ko'rish uchun)
    yield
    usersync.stop()
    persist.stop()


APP_VERSION = "v10.0 (2026-11-22)"


def ensure_personal_accounts() -> None:
    """ADMIN_EMAILS va DEMO_EMAILS dagi akkauntlar bazada bo'lmasa — yaratadi (baza oldindan to'lgan bo'lsa ham).
    Demo ma'lumot bor bo'lsa, tayyor demo akkauntlar (Jasur — owner, Aziz — ijarachi, Nodira — owner) shu emaillarga o'tkaziladi,
    shunda mashinalar, bronlar va shartnomalar bilan birga keladi. Parol: SEED_PASSWORD (hammasi uchun bitta).
    SEED_PASSWORD_RESET=true bo'lsa — mavjud akkauntlar paroli ham SEED_PASSWORD ga o'rnatiladi (parol esdan chiqqanda)."""
    import os
    from .db import get_db
    from .security import hash_password, normalize_phone  # noqa: F401
    import secrets
    from scripts.seed import USERS
    pw = os.getenv("SEED_PASSWORD", "").strip()
    admins = [e.strip().lower() for e in os.getenv("ADMIN_EMAILS", "").split(",") if e.strip()][:1]
    demos = [e.strip().lower() for e in os.getenv("DEMO_EMAILS", "").split(",") if e.strip() and e.strip().lower() not in admins]
    mine = set(admins) | set(demos)
    # Bir martalik tuzatish: faqat Render'dagi sinov akkauntlari (ADMIN_EMAILS + DEMO_EMAILS) paroli SEED_PASSWORD ga qaytariladi.
    # Boshqa namunaviy (@carrent.uz) akkauntlar kerak emas — ularga tasodifiy parol qo'yiladi, ular bilan kirib bo'lmaydi.
    with get_db() as db:
        if not db.execute("SELECT 1 FROM settings WHERE key = 'demo_pw_fixed_v2'").fetchone():
            if pw:
                hh = hash_password(pw)
                for em in mine:
                    db.execute("UPDATE users SET password_hash = ?, must_change_pw = 0 WHERE lower(email) = ?", (hh, em))
            for em in {u[1] for u in USERS} - mine:
                db.execute("UPDATE users SET password_hash = ? WHERE lower(email) = ?", (hash_password(secrets.token_urlsafe(24)), em))
            db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('demo_pw_fixed_v2', datetime('now'))")
            log.info("Sinov akkauntlari paroli SEED_PASSWORD ga qaytarildi, boshqa namunaviy akkauntlar yopildi")
    if not pw or not (admins or demos):
        return
    force = os.getenv("SEED_PASSWORD_RESET", "").lower() == "true"
    h = hash_password(pw)
    plan = [(e, "admin@carrent.uz", "admin") for e in admins] + list(zip(demos, ["jasur@carrent.uz", "aziz@carrent.uz", "nodira@carrent.uz"], ["user"] * 3))
    with get_db() as db:
        for email, demo_email, role in plan:
            have = db.execute("SELECT id FROM users WHERE lower(email) = ?", (email,)).fetchone()
            if have:
                if force:
                    db.execute("UPDATE users SET password_hash = ?, is_active = 1, email_verified = 1 WHERE id = ?", (h, have[0]))
                if role == "admin":
                    db.execute("UPDATE users SET role = 'admin' WHERE id = ?", (have[0],))
                continue
            demo = db.execute("SELECT id FROM users WHERE lower(email) = ?", (demo_email,)).fetchone()
            if demo:   # tayyor demo akkaunt (ma'lumotlari bilan) shu emailga o'tadi
                db.execute("UPDATE users SET email = ?, password_hash = ?, email_verified = 1, is_active = 1, role = ? WHERE id = ?",
                           (email, h, role, demo[0]))
            else:
                db.execute("INSERT INTO users (full_name, email, phone, password_hash, role, email_verified) VALUES (?, ?, '', ?, ?, 1)",
                           ("Administrator" if role == "admin" else email.split("@")[0], email, h, role))
            log.info("Sinov akkaunti tayyorlandi: %s (%s)", email, role)


def seed_if_requested() -> None:
    """SEED_DEMO=true bo'lsa va baza bo'sh bo'lsa — namuna ma'lumotlar (endi Dockerfile emas, shu yerda: tiklashdan keyin)."""
    import os
    if os.getenv("SEED_DEMO", "").lower() != "true":
        return
    from .db import get_db
    with get_db() as db:
        if db.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
            return
    from scripts import seed
    seed.seed()


def create_app() -> Starlette:
    routes = [
        Route("/api/health", health),
        Route("/about.html", moved),
        *auth.routes, *passkeys.routes, *applock.routes, *cars.routes, *bookings.routes, *social.routes, *dashboard.routes, *smart.routes, *payments.routes, *analytics.routes, *advisor.routes, *ops.routes, *drill.routes, *admin_users.routes, *trust.routes, *rental.routes, *growth.routes,
        Route("/api/{rest:path}", api_not_found, methods=["GET", "POST", "PUT", "PATCH", "DELETE"]),
        Mount("/uploads", StaticFiles(directory=settings.UPLOAD_DIR), name="uploads"),
        Mount("/", StaticFiles(directory=settings.STATIC_DIR, html=True), name="static"),
    ]
    return Starlette(
        debug=False,
        routes=routes,
        middleware=[Middleware(SecurityMiddleware), Middleware(GZipMiddleware, minimum_size=800)],
        exception_handlers={HTTPException: http_error, ApiValidationError: validation_error, Exception: server_error},
        lifespan=lifespan,
    )


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
app = create_app()
