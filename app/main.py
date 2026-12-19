import os
import hmac
import time
import hashlib
import base64
import secrets
from fastapi import FastAPI, Request, Form
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.responses import HTMLResponse, Response, RedirectResponse, JSONResponse
from app.config import settings
from app.routers import menu_router, key_router
from app.services.key_manager import key_manager

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    description="Automated Menu Extraction & Excel Generator"
)

SESSION_COOKIE_NAME = "menuflow_session"
SESSION_TTL_SECONDS = 7 * 24 * 3600  # 7 days
_LOGIN_FAILURES: dict[str, list[float]] = {}
MAX_LOGIN_ATTEMPTS = 5
LOGIN_WINDOW_SECONDS = 60

def _get_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"

def _is_login_rate_limited(ip: str) -> bool:
    now = time.time()
    recent = [ts for ts in _LOGIN_FAILURES.get(ip, []) if now - ts < LOGIN_WINDOW_SECONDS]
    _LOGIN_FAILURES[ip] = recent
    return len(recent) >= MAX_LOGIN_ATTEMPTS

def _record_login_failure(ip: str) -> None:
    now = time.time()
    recent = [ts for ts in _LOGIN_FAILURES.get(ip, []) if now - ts < LOGIN_WINDOW_SECONDS]
    recent.append(now)
    _LOGIN_FAILURES[ip] = recent

def _get_signing_key() -> bytes:
    secret = settings.KEY_ENCRYPTION_SECRET or settings.APP_ACCESS_PASSWORD or "menuflow-default"
    return hashlib.sha256(secret.encode("utf-8")).digest()

def _create_session_token(password: str) -> str:
    exp = str(int(time.time()) + SESSION_TTL_SECONDS)
    pw_hash = hashlib.sha256(password.encode("utf-8")).hexdigest()[:16]
    payload = f"{exp}.{pw_hash}"
    sig = hmac.new(_get_signing_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"

def _verify_session_token(token: str, expected_password: str) -> bool:
    if not token or not expected_password:
        return False
    parts = token.split(".")
    if len(parts) != 3:
        return False
    exp_str, pw_hash, sig = parts
    try:
        if int(exp_str) < int(time.time()):
            return False
    except ValueError:
        return False
    expected_pw_hash = hashlib.sha256(expected_password.encode("utf-8")).hexdigest()[:16]
    if not secrets.compare_digest(pw_hash, expected_pw_hash):
        return False
    payload = f"{exp_str}.{pw_hash}"
    expected_sig = hmac.new(_get_signing_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return secrets.compare_digest(sig, expected_sig)

@app.middleware("http")
async def security_and_access_middleware(request: Request, call_next):
    expected_pw = settings.APP_ACCESS_PASSWORD
    path = request.url.path

    if expected_pw and path not in ("/api/health", "/login") and not path.startswith("/static/"):
        authorized = False

        # 1. Check signed HttpOnly session cookie
        session_cookie = request.cookies.get(SESSION_COOKIE_NAME, "")
        if _verify_session_token(session_cookie, expected_pw):
            authorized = True

        # 2. Fallback: HTTP Basic Auth for API/programmatic clients
        if not authorized:
            auth_header = request.headers.get("Authorization", "")
            if auth_header.startswith("Basic "):
                try:
                    decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
                    _, _, provided_pw = decoded.partition(":")
                    authorized = secrets.compare_digest(provided_pw, expected_pw)
                except Exception:
                    authorized = False

        if not authorized:
            if path.startswith("/api/"):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Authentication required."}
                )
            return RedirectResponse(url="/login", status_code=302)

    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    return response

# Mount static files
app.mount("/static", StaticFiles(directory=str(settings.STATIC_DIR)), name="static")

# Templates
templates = Jinja2Templates(directory=str(settings.TEMPLATES_DIR))

# Include API Routers
app.include_router(menu_router)
app.include_router(key_router)

@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    expected_pw = settings.APP_ACCESS_PASSWORD
    if not expected_pw or _verify_session_token(request.cookies.get(SESSION_COOKIE_NAME, ""), expected_pw):
        return RedirectResponse(url="/", status_code=302)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"project_name": settings.PROJECT_NAME, "error": None}
    )

@app.post("/login")
async def login_submit(request: Request, password: str = Form(...)):
    expected_pw = settings.APP_ACCESS_PASSWORD
    if not expected_pw:
        return RedirectResponse(url="/", status_code=303)

    client_ip = _get_client_ip(request)
    if _is_login_rate_limited(client_ip):
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"project_name": settings.PROJECT_NAME, "error": "Too many failed login attempts. Please wait 60 seconds."},
            status_code=429
        )

    if secrets.compare_digest(password, expected_pw):
        _LOGIN_FAILURES.pop(client_ip, None)
        token = _create_session_token(expected_pw)
        is_https = (request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https")
        resp = RedirectResponse(url="/", status_code=303)
        resp.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            secure=is_https,
            samesite="lax"
        )
        return resp

    _record_login_failure(client_ip)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"project_name": settings.PROJECT_NAME, "error": "Invalid dashboard password. Please try again."},
        status_code=401
    )

@app.get("/logout")
async def logout():
    resp = RedirectResponse(url="/login", status_code=302)
    resp.delete_cookie(SESSION_COOKIE_NAME)
    return resp

@app.get("/", response_class=HTMLResponse)
async def serve_dashboard(request: Request):
    """
    Serves the unified frontend application dashboard.
    """
    key_summary = key_manager.get_pool_summary()
    has_gemini = key_summary.get("has_any_key", False)
    
    # Pre-fetch reference template & categories for instant rendering (no loading flash)
    from app.services.category_service import category_service
    cats = category_service.get_all()
    category_count = len(cats)

    ref_file = "actual_menu_format.xlsx" if (settings.REFERENCE_DIR / "actual_menu_format.xlsx").exists() else None
    if not ref_file:
        existing_xlsx = list(settings.REFERENCE_DIR.glob("*.xlsx"))
        ref_file = existing_xlsx[0].name if existing_xlsx else None

    # Cache busting timestamp
    js_path = settings.STATIC_DIR / "js" / "app.js"
    cache_id = int(os.path.getmtime(js_path)) if js_path.exists() else 1

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "project_name": settings.PROJECT_NAME,
            "version": settings.VERSION,
            "has_gemini_key": has_gemini,
            "key_summary": key_summary,
            "category_count": category_count,
            "storage_info": key_manager.get_storage_info(),
            "active_template": ref_file,
            "cache_id": cache_id,
            "auth_enabled": bool(settings.APP_ACCESS_PASSWORD)
        }
    )

@app.get("/api/health")
async def health_check():
    summary = key_manager.get_pool_summary()
    return {
        "status": "healthy",
        "active_keys": summary.get("active_keys", 0),
        "storage": key_manager.get_storage_info(),
        "version": settings.VERSION
    }
