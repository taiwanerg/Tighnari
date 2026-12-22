"""Hoshi backend for a few operators. Credentials never enter public responses.

Uses its own credential file holding one scrypt-hash line per account (see hash_line
and the ``hoshi-passwd`` / ``hoshi-deluser`` commands); the GDMS login file is never
read here. No account creation over the web. Sessions are opaque, persisted as hashes,
expire, and invalidate when their own account's password changes or the account is
deleted. Each session carries its verified account name, which is written into the edit
audit and into successful login/logout records; a failed attempt records no name. Turnstile is verified server-side and fails closed when
configured. Login outcomes are recorded without the submitted username or password.
"""

import hashlib
import ipaddress
import json
import logging
from pathlib import Path
import secrets
import time
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from typing import Literal

from ..config import load_settings
from .review import ReviewConflict, review_of

COOKIE = "hoshi_session"
SESSION_SECONDS = 8 * 3600
WINDOW_SECONDS = 15 * 60
MAX_ATTEMPTS = 5
ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PASSWORD_FILE = "hoshi-admin.txt"
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**15, 8, 1
SCRYPT_MAXMEM = 2**28
LOG_DAYS, LOG_ROWS = 90, 5000
OUTCOMES = {
    401: "bad_credentials",
    403: "rejected",
    413: "invalid_request",
    422: "invalid_request",
    429: "rate_limited",
    503: "unavailable",
}
log = logging.getLogger(__name__)


def scrypt(password, salt, n, r, p):
    return hashlib.scrypt(
        password.encode(), salt=salt, n=n, r=r, p=p, maxmem=SCRYPT_MAXMEM, dklen=32
    )


def hash_line(username, password, n=SCRYPT_N):
    """One credential-file line: ``username:scrypt:N:r:p:salt_hex:hash_hex``."""
    if not username or ":" in username or username.strip() != username or len(username) > 256:
        raise ValueError("帳號不可空白、不可含冒號或前後空白")
    if not password or len(password) > 512:
        raise ValueError("密碼長度須為 1–512 字元")
    salt = secrets.token_bytes(16)
    digest_ = scrypt(password, salt, n, SCRYPT_R, SCRYPT_P).hex()
    return f"{username}:scrypt:{n}:{SCRYPT_R}:{SCRYPT_P}:{salt.hex()}:{digest_}"


def read_accounts(path):
    """Raw bytes' lines keyed by username. Any malformed or duplicate line fails closed."""
    accounts = {}
    for line in path.read_bytes().decode("utf-8-sig").splitlines():
        if not (line := line.strip()):
            continue
        username = parse_line(line)[0]
        if username in accounts:
            raise ValueError("duplicate account")
        accounts[username] = line
    return accounts


def line_version(line):
    """Session binding of one account: changes when that account's password does."""
    return hashlib.sha256(line.encode()).hexdigest()


def parse_line(line):
    username, kind, n, r, p, salt, expected = line.split(":")
    n, r, p = int(n), int(r), int(p)
    if (
        not username
        or kind != "scrypt"
        or n < 2**14
        or n > 2**18
        or n & (n - 1)
        or not 1 <= r <= 16
        or not 1 <= p <= 4
        or len(salt) < 32
        or len(expected) != 64
    ):
        raise ValueError()
    return username, n, r, p, bytes.fromhex(salt), bytes.fromhex(expected)


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    username: str = Field(min_length=1, max_length=256)
    password: str = Field(min_length=1, max_length=512)
    turnstile_token: str = Field(default="", max_length=2048)


class EditBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    expected_revision: int = Field(ge=1)
    reason: str = Field(default="", max_length=1000)
    status: Literal["pending", "automatic", "confirmed"] | None = None
    comment: str | None = Field(default=None, max_length=5000)
    magnitude_override: float | None = Field(
        default=None, ge=-3, le=10, allow_inf_nan=False, strict=True
    )
    error: StrictBool | None = None
    expire_details: StrictBool | None = None
    deleted: StrictBool | None = None


class StationBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    excluded: StrictBool
    reason: str = Field(default="", max_length=1000)


class ExclusionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    rule: str = Field(min_length=5, max_length=64)
    excluded: StrictBool
    reason: str = Field(default="", max_length=1000)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def local_host(host):
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
        return (
            ip.is_loopback
            or ip in ipaddress.ip_network("192.168.0.0/16")
            or ip in ipaddress.ip_network("10.0.0.0/8")
            or ip in ipaddress.ip_network("172.16.0.0/12")
        )
    except ValueError:
        return False


class AdminAuth:
    def __init__(self, settings, store):
        self.settings, self.store = settings, store
        self.config = load_settings(settings.root)
        self.site_key = self.config.get("TURNSTILE_SITE_KEY", "")
        self.secret_key = self.config.get("TURNSTILE_SECRET_KEY", "")
        self.frame_origin = self.config.get("TURNSTILE_FRAME_ORIGIN", "").rstrip("/")
        self.lan_origins = self.config.get("ADMIN_LAN_ORIGINS", "").split()
        if self.frame_origin:
            parsed = urlsplit(self.frame_origin)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.path
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("TURNSTILE_FRAME_ORIGIN must be an HTTPS origin")
        for origin in self.lan_origins:
            parsed = urlsplit(origin)
            if (
                parsed.scheme not in ("http", "https")
                or not local_host(parsed.hostname)
                or parsed.username
                or parsed.password
                or parsed.path
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("ADMIN_LAN_ORIGINS must contain local HTTP(S) origins")
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS admin_logins (
                    created_at REAL NOT NULL, client TEXT NOT NULL, outcome TEXT NOT NULL,
                    user_agent TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS admin_login_time ON admin_logins(created_at);
                CREATE TABLE IF NOT EXISTS admin_sessions (
                    token_hash TEXT PRIMARY KEY, csrf TEXT NOT NULL, credential_version TEXT NOT NULL,
                    expires REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS admin_attempts (client TEXT NOT NULL, created_at REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS admin_attempt_time ON admin_attempts(client,created_at);
                CREATE TABLE IF NOT EXISTS admin_challenges (token_hash TEXT PRIMARY KEY, expires REAL NOT NULL);
            """)
            # Verified account names only; never what a failed attempt typed.
            for table in ("admin_logins", "admin_sessions"):
                if "username" not in {row[1] for row in db.execute(f"PRAGMA table_info({table})")}:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN username TEXT")
        if self.config.get("ADMIN_CREDENTIALS_FILE") and not self.config.get("ADMIN_PASSWORD_FILE"):
            log.warning(
                "TIGHNARI_ADMIN_CREDENTIALS_FILE is no longer read; Hoshi uses "
                "TIGHNARI_ADMIN_PASSWORD_FILE (run: tighnari-seisloc hoshi-passwd)"
            )

    def resolve(self, name):
        path = Path(name)
        return (path if path.is_absolute() else self.settings.root / path).resolve()

    def password_file(self):
        return self.resolve(self.config.get("ADMIN_PASSWORD_FILE", DEFAULT_PASSWORD_FILE))

    def read_credentials(self):
        """Account lines keyed by username. Never plaintext."""
        path = self.password_file()
        try:
            accounts = read_accounts(path)
        except (OSError, UnicodeError, ValueError):
            accounts = {}
        if not accounts:
            raise HTTPException(503, "管理員憑證尚未設定或格式無效")
        return accounts

    def credentials(self):
        """Session versions of every current account."""
        return {line_version(line) for line in self.read_credentials().values()}

    def verify(self, username, password):
        accounts = self.read_credentials()
        # An unknown username still pays the scrypt cost of a real account, so it is not faster.
        line = accounts.get(username) or next(iter(accounts.values()))
        _, n, r, p, salt, expected = parse_line(line)
        supplied = scrypt(password, salt, n, r, p)
        if not (secrets.compare_digest(supplied, expected) and username in accounts):
            raise HTTPException(401, "帳號或密碼錯誤")
        return line_version(line)

    def record(self, request, outcome, username=None):
        client = request.client.host if request.client else "unknown"
        agent = request.headers.get("user-agent", "")[:200]
        now = time.time()
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO admin_logins(created_at,client,outcome,user_agent,username)"
                " VALUES (?,?,?,?,?)",
                (now, client, outcome, agent, username),
            )
            db.execute("DELETE FROM admin_logins WHERE created_at<?", (now - LOG_DAYS * 86400,))
            db.execute(
                "DELETE FROM admin_logins WHERE rowid NOT IN "
                "(SELECT rowid FROM admin_logins ORDER BY created_at DESC LIMIT ?)",
                (LOG_ROWS,),
            )
        if username:
            log.info("hoshi login %s by %s from %s", outcome, username, client)
        else:
            log.warning("hoshi login %s from %s", outcome, client)

    def logins(self, limit):
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT created_at,client,outcome,user_agent,username FROM admin_logins "
                "ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            dict(created_at=a, client=b, outcome=c, user_agent=d, username=e)
            for a, b, c, d, e in rows
        ]

    def same_origin(self, request):
        origin = request.headers.get("origin")
        if not origin or origin != str(request.base_url).rstrip("/"):
            raise HTTPException(403, "請從同一網站操作後台")
        if request.url.scheme != "https" and not local_host(request.url.hostname):
            raise HTTPException(403, "公開網域的後台登入必須使用 HTTPS")

    def reserve_attempt(self, request):
        # Use the ASGI client's address. Never trust arbitrary forwarded headers.
        client = digest(request.client.host if request.client else "unknown")
        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM admin_attempts WHERE created_at<?", (now - WINDOW_SECONDS,))
            count = db.execute(
                "SELECT count(*) FROM admin_attempts WHERE client=?", (client,)
            ).fetchone()[0]
            total = db.execute("SELECT count(*) FROM admin_attempts").fetchone()[0]
            if count >= MAX_ATTEMPTS or total >= 100:
                raise HTTPException(
                    429, "登入嘗試過多，請於 15 分鐘後再試", headers={"Retry-After": "900"}
                )
            db.execute("INSERT INTO admin_attempts VALUES (?,?)", (client, now))
        return client

    def session(self, request, write=False):
        token = request.cookies.get(COOKIE, "")
        if not token or len(token) > 128:
            raise HTTPException(401, "請先登入後台")
        with self.store.connect() as db:
            db.execute("DELETE FROM admin_sessions WHERE expires<=?", (time.time(),))
            row = db.execute(
                "SELECT csrf,credential_version,expires,username FROM admin_sessions"
                " WHERE token_hash=?",
                (digest(token),),
            ).fetchone()
        # Sessions from before accounts were recorded carry no name; they must sign in again.
        if not row or not row[3] or row[1] not in self.credentials():
            raise HTTPException(401, "登入已到期，請重新登入")
        if write:
            self.same_origin(request)
            if not secrets.compare_digest(request.headers.get("x-csrf-token", ""), row[0]):
                raise HTTPException(403, "操作驗證失敗，請重新登入")
        return row

    async def captcha(self, token, request):
        if not (self.site_key or self.secret_key):
            return
        if not (self.site_key and self.secret_key):
            raise HTTPException(503, "Turnstile 尚未完成設定")
        if not token:
            raise HTTPException(403, "請先完成人機驗證")
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(
                    "https://challenges.cloudflare.com/turnstile/v0/siteverify",
                    data={"secret": self.secret_key, "response": token},
                )
                response.raise_for_status()
                result = response.json()
        except (httpx.HTTPError, ValueError):
            raise HTTPException(503, "人機驗證服務暫時無法使用，請稍後重試") from None
        expected_hostname = request.url.hostname
        if self.frame_origin and request.headers.get("origin") in self.lan_origins:
            expected_hostname = urlsplit(self.frame_origin).hostname
        if (
            not isinstance(result, dict)
            or result.get("success") is not True
            or result.get("action") != "hoshi_login"
            or result.get("hostname") != expected_hostname
        ):
            raise HTTPException(403, "人機驗證失敗，請重新驗證")
        # Also reject concurrent replay locally, before a session can be created.
        with self.store.connect() as db:
            db.execute("DELETE FROM admin_challenges WHERE expires<?", (time.time(),))
            row = db.execute(
                "INSERT OR IGNORE INTO admin_challenges VALUES (?,?)",
                (digest(token), time.time() + 300),
            )
            if not row.rowcount:
                raise HTTPException(403, "人機驗證已使用，請重新驗證")


def install_admin(app, settings, store, publication_lock):
    auth = AdminAuth(settings, store)
    app.state.admin_auth = auth
    router = APIRouter(prefix="/hoshi", include_in_schema=False)

    @app.middleware("http")
    async def admin_headers(request, call_next):
        response = await call_next(request)
        if request.url.path == "/hoshi" or request.url.path.startswith("/hoshi/"):
            response.headers.update(
                {
                    "Cache-Control": "no-store",
                    "X-Robots-Tag": "noindex, nofollow",
                    "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "same-origin",
                    "Content-Security-Policy": "default-src 'self'; script-src 'self' https://challenges.cloudflare.com; frame-src https://challenges.cloudflare.com; connect-src 'self' https://challenges.cloudflare.com; style-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
                }
            )
            if request.url.path == "/hoshi/challenge":
                response.headers["Content-Security-Policy"] = response.headers[
                    "Content-Security-Policy"
                ].replace(
                    "frame-ancestors 'none'", "frame-ancestors 'self' " + " ".join(auth.lan_origins)
                )
            elif auth.frame_origin:
                response.headers["Content-Security-Policy"] = response.headers[
                    "Content-Security-Policy"
                ].replace(
                    "frame-src https://challenges.cloudflare.com;",
                    "frame-src https://challenges.cloudflare.com " + auth.frame_origin + ";",
                )
        return response

    @router.get("")
    @router.get("/")
    def page():
        return HTMLResponse((ROOT / "web/hoshi.html").read_text(encoding="utf-8"))

    @router.get("/api/config")
    def config():
        return dict(
            turnstile_site_key=auth.site_key,
            turnstile_required=bool(auth.site_key or auth.secret_key),
            turnstile_frame_origin=auth.frame_origin,
        )

    @router.get("/challenge")
    def challenge(request: Request, parent_origin: str = ""):
        if (
            not auth.frame_origin
            or str(request.base_url).rstrip("/") != auth.frame_origin
            or parent_origin not in auth.lan_origins
        ):
            raise HTTPException(403, "不允許此驗證來源")
        return HTMLResponse((ROOT / "web/hoshi-challenge.html").read_text(encoding="utf-8"))

    @router.post("/api/login")
    async def login(request: Request):
        try:
            return await attempt_login(request)
        except HTTPException as exc:
            auth.record(request, OUTCOMES.get(exc.status_code, "failed"))
            raise

    async def attempt_login(request):
        auth.same_origin(request)
        # Do not use automatic FastAPI validation here: its default 422 response
        # includes rejected inputs, which can contain a password.
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 8192:
                raise HTTPException(413, "登入資料過大")
            raw.extend(chunk)
        try:
            body = LoginBody.model_validate_json(bytes(raw))
        except ValueError:
            raise HTTPException(422, "登入資料格式無效") from None
        auth.credentials()
        client = auth.reserve_attempt(request)
        await auth.captcha(body.turnstile_token, request)
        version = auth.verify(body.username, body.password)
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with store.connect() as db:
            db.execute("DELETE FROM admin_attempts WHERE client=?", (client,))
            db.execute("DELETE FROM admin_sessions WHERE expires<=?", (time.time(),))
            db.execute(
                "INSERT INTO admin_sessions(token_hash,csrf,credential_version,expires,username)"
                " VALUES (?,?,?,?,?)",
                (digest(token), csrf, version, time.time() + SESSION_SECONDS, body.username),
            )
        auth.record(request, "success", body.username)
        response = JSONResponse(dict(authenticated=True, csrf_token=csrf, username=body.username))
        response.set_cookie(
            COOKIE,
            token,
            max_age=SESSION_SECONDS,
            httponly=True,
            secure=request.url.scheme == "https",
            samesite="strict",
            path="/hoshi",
        )
        return response

    @router.get("/api/session")
    def session(request: Request):
        row = auth.session(request)
        return dict(authenticated=True, csrf_token=row[0], expires=row[2], username=row[3])

    @router.post("/api/logout")
    def logout(request: Request):
        row = auth.session(request, write=True)
        with store.connect() as db:
            db.execute(
                "DELETE FROM admin_sessions WHERE token_hash=?", (digest(request.cookies[COOKIE]),)
            )
        auth.record(request, "logout", row[3])
        response = JSONResponse(dict(authenticated=False))
        response.delete_cookie(
            COOKIE,
            path="/hoshi",
            secure=request.url.scheme == "https",
            httponly=True,
            samesite="strict",
        )
        return response

    @router.get("/api/logins")
    def logins(request: Request, limit: int = Query(50, ge=1, le=200)):
        auth.session(request)
        return dict(items=auth.logins(limit))

    @router.get("/api/events")
    def events(
        request: Request,
        q: str = Query("", max_length=256),
        review: Literal["all", "pending", "automatic", "confirmed", "error", "deleted"] = "all",
        limit: int = Query(30, ge=1, le=100),
        offset: int = Query(0, ge=0),
    ):
        auth.session(request)
        result = store.admin_listing(q, review, limit, offset)
        from .cwa_reports import matched_ids

        with store.connect() as db:
            matched = matched_ids(db, (item["id"] for item in result["items"]))
        for item in result["items"]:
            item["review"] = review_of(item)
            item["cwa_matched"] = item["id"] in matched
        return result

    @router.get("/api/events/{eid}")
    def detail(eid: str, request: Request):
        auth.session(request)
        event = store.get(eid, include_deleted=True)
        if event is None:
            raise HTTPException(404, "找不到事件")
        from .cwa_reports import report_for

        return dict(
            event={
                **store.summary(event),
                "review": review_of(event),
                "cwa_report": report_for(store, eid),
            },
            audit=store.admin_audit(eid),
        )

    @router.get("/api/events/{eid}/mechanisms")
    def mechanisms(eid: str, request: Request):
        auth.session(request)
        event = store.get(eid, include_deleted=True)
        if event is None:
            raise HTTPException(404, "找不到事件")
        return app.state.adaptive_cmt.diagnostics(event)

    @router.get("/api/events/{eid}/mechanisms/{candidate_id}.png")
    def mechanism_card(eid: str, candidate_id: str, request: Request):
        from io import BytesIO

        from .mechanism_plot import beachball

        result = mechanisms(eid, request) or {}
        candidate = next(
            (
                row
                for row in result.get("candidates", [])
                if row["id"] == candidate_id and row.get("tensor_ned_nm")
            ),
            None,
        )
        if candidate is None:
            raise HTTPException(404, "找不到機制候選")
        image = BytesIO()
        beachball(candidate["tensor_ned_nm"], 120).save(image, format="PNG")
        return Response(image.getvalue(), media_type="image/png")

    @router.get("/api/events/{eid}/mechanisms/{candidate_id}/fits.png")
    def mechanism_fits(eid: str, candidate_id: str, request: Request):
        result = mechanisms(eid, request) or {}
        candidate = next(
            (
                row
                for row in result.get("candidates", [])
                if row["id"] == candidate_id and row.get("fit_image")
            ),
            None,
        )
        event = store.get(eid, include_deleted=True)
        path = candidate and app.state.adaptive_cmt.fit_path(event, candidate_id)
        if not path:
            raise HTTPException(404, "找不到波形擬合圖")
        return Response(path.read_bytes(), media_type="image/png")

    def palert_state(eid):
        """Every station of the computed record, each marked used or excluded."""
        from ..processing.intensity import MIN_FELT_STATIONS, summary
        from .palert import apply_exclusions, load_exclusions, raw_record

        if store.get(eid, include_deleted=True) is None:
            raise HTTPException(404, "找不到事件")
        record = raw_record(settings.root, eid)
        if record is None:
            raise HTTPException(404, "此事件沒有 P-Alert 震度紀錄")
        exclusions = load_exclusions(settings.root, eid)
        manual = exclusions["stations"]
        rows = [
            dict(
                row,
                excluded=row["id"] in manual,
                exclusion_reason=(manual.get(row["id"]) or {}).get("reason", ""),
                excluded_at=(manual.get(row["id"]) or {}).get("excluded_at"),
            )
            for row in record.get("stations", []) + record.get("quiet_stations", [])
        ]
        published = apply_exclusions(record, exclusions)
        return dict(
            stations=rows,
            published=summary(published),
            min_felt=MIN_FELT_STATIONS,
            updated_at=exclusions["updated_at"],
        )

    @router.get("/api/events/{eid}/intensity")
    def palert_stations(eid: str, request: Request):
        auth.session(request)
        return palert_state(eid)

    @router.put("/api/events/{eid}/intensity/stations/{station_id}")
    def palert_station(eid: str, station_id: str, body: StationBody, request: Request):
        from .palert import load_exclusions, set_excluded

        actor = auth.session(request, write=True)[3]
        state = palert_state(eid)
        if not any(row["id"] == station_id for row in state["stations"]):
            raise HTTPException(404, "此事件的 P-Alert 紀錄沒有這個測站")
        before = station_id in load_exclusions(settings.root, eid)["stations"]
        reason = body.reason.strip()
        if before != body.excluded:
            set_excluded(settings.root, eid, station_id, body.excluded, reason)
            with store.connect() as db:
                db.execute(
                    "INSERT INTO admin_audit(event_id,created_at,action,reason,before_json,after_json,actor)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (
                        eid,
                        time.time(),
                        "palert-station",
                        reason,
                        json.dumps(dict(palert_station=station_id, palert_excluded=before)),
                        json.dumps(dict(palert_station=station_id, palert_excluded=body.excluded)),
                        actor,
                    ),
                )
            log.info(
                "hoshi P-Alert 測站 %s %s（%s，%s）",
                station_id,
                "不採用" if body.excluded else "恢復採用",
                eid,
                actor,
            )
        return dict(palert_state(eid), audit=store.admin_audit(eid))

    @router.get("/api/events/{eid}/intensity-image")
    def palert_image(
        eid: str,
        request: Request,
        view: str = Query("overview", pattern="^(overview|closeup|social)$"),
    ):
        from .intensity_plot import intensity_image as render_intensity
        from .palert import load_record

        auth.session(request)
        event = store.get(eid, include_deleted=True)
        record = load_record(settings.root, eid) if event else None
        if record is None:
            raise HTTPException(404, "目前沒有可發布的 P-Alert 震度紀錄")
        target = render_intensity(event, record, settings.root / "runtime/reports", view)
        return Response(target.read_bytes(), media_type="image/png")

    def station_state():
        from .station_admin import overview

        return overview(store, getattr(app.state, "monitor", None))

    @router.get("/api/stations")
    def stations(request: Request):
        auth.session(request)
        return station_state()

    @router.put("/api/stations/exclusions")
    def station_exclusion(body: ExclusionBody, request: Request):
        from ..processing import exclusions

        actor = auth.session(request, write=True)[3]
        try:
            rule = exclusions.normalize(body.rule)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if not body.excluded and rule in {
            f"{n}.{s}.{loc}.{f}{c or ''}" for n, s, loc, f, c in exclusions.env_rules()
        }:
            raise HTTPException(
                409, "此規則來自 .env 的 TIGHNARI_EXCLUDED_CHANNELS，需在主機上移除"
            )
        try:
            changed = exclusions.set_admin_rule(rule, body.excluded, body.reason.strip(), actor)
        except (OSError, ValueError):
            log.exception("station exclusion file could not be updated")
            raise HTTPException(
                503, "測站規則檔無法讀寫，請檢查主機上的 runtime/station-exclusions.json"
            ) from None
        if changed:
            log.info("hoshi 測站規則 %s %s（%s）", rule, "停用" if body.excluded else "恢復", actor)
        return station_state()

    @router.patch("/api/events/{eid}")
    def edit(eid: str, body: EditBody, request: Request):
        actor = auth.session(request, write=True)[3]
        changes = body.model_dump(exclude_unset=True, exclude={"expected_revision", "reason"})
        if not changes or any(v is None for k, v in changes.items() if k != "magnitude_override"):
            raise HTTPException(422, "請提供有效的變更")
        with publication_lock:
            try:
                event = store.review_edit(
                    eid, changes, body.expected_revision, body.reason.strip(), actor
                )
            except KeyError:
                raise HTTPException(404, "找不到事件") from None
            except ReviewConflict as exc:
                raise HTTPException(409, str(exc)) from None
        return dict(
            event={**store.summary(event), "review": review_of(event)}, audit=store.admin_audit(eid)
        )

    app.include_router(router)
