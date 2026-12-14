"""HTTP 安全响应头、代理链真实客户端 IP 提取、登录页 CSRF 校验、GZip 与 Bearer 防爆破 ASGI 中间件及路由注册模块。"""

from __future__ import annotations
import contextlib
import secrets
import time
from .session_mux import SessionNamespaceASGI

import asyncio
import html
import json
from typing import Any, Mapping
from urllib.parse import urlparse

from .auth import LoginRateLimiter, render_login_page, resolve_login_language
from .fast_json import AuditLogger

LOGIN_SECURITY_HEADERS: dict[str, str] = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'; form-action 'self'",
    "Cache-Control": "no-store, max-age=0",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


def _browser_return_page(destination: str) -> Any:
    nonce = secrets.token_hex(16)
    headers = {
        **LOGIN_SECURITY_HEADERS,
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": (
            "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
            f"form-action 'none'; script-src 'nonce-{nonce}'"
        ),
    }
    from starlette.responses import HTMLResponse
    return HTMLResponse(
        '<!doctype html><html lang="zh"><meta charset="utf-8"><title>授权成功</title>'
        '<p>授权成功，正在返回客户端。</p>'
        f'<a id="back" rel="noreferrer" href="{html.escape(destination, quote=True)}">继续返回客户端</a>'
        f'<script nonce="{nonce}">location.replace(document.getElementById("back").href)</script></html>',
        headers=headers,
    )


def extract_trusted_client_ip(
    headers: Mapping[str, str],
    peer_host: str,
    tunnel_provider: str = "none",
) -> str:
    peer = (peer_host or "").strip() or "unknown"
    is_loopback_peer = peer in ("127.0.0.1", "::1", "localhost")
    if not is_loopback_peer:
        return peer

    prov = (tunnel_provider or "").strip().lower()
    lower_headers = {k.lower(): v for k, v in headers.items()}

    if prov in ("quick", "cloudflare", "hosted"):
        cf_ip = lower_headers.get("cf-connecting-ip", "").strip()
        if cf_ip:
            return cf_ip

    if prov in ("ngrok", "tailscale", "quick", "cloudflare", "hosted", "auto"):
        xff = lower_headers.get("x-forwarded-for", "")
        hops = [h.strip() for h in xff.split(",") if h.strip()]
        if hops:
            return hops[-1]

    return peer


def is_valid_login_post_origin(headers: Mapping[str, str], public_url: str) -> bool:
    lower_headers = {k.lower(): v for k, v in headers.items()}
    origin = lower_headers.get("origin", "").strip()
    if not origin or origin == "null":
        if origin == "null":
            return False
        ref = lower_headers.get("referer", "").strip()
        if not ref:
            return True
        origin = ref

    origin_host = (urlparse(origin).hostname or "").lower()
    if not origin_host:
        return False

    allowed_hosts = {"127.0.0.1", "localhost", "::1"}
    pub_host = (urlparse(public_url).hostname or "").lower()
    if pub_host:
        allowed_hosts.add(pub_host)
    if origin_host not in allowed_hosts:
        return False
    if origin_host in ("127.0.0.1", "localhost", "::1"):
        return pub_host == origin_host
    try:
        source, expected = urlparse(origin), urlparse(public_url)
        return source.scheme == expected.scheme and source.port == expected.port
    except ValueError:
        return False


class SelectiveGZipASGI:
    def __init__(self, app: Any, minimum_size: int = 1024, sse_keepalive_sec: float = 15.0):
        self.raw_app = app
        self.sse_keepalive_sec = max(0.0, float(sse_keepalive_sec))
        self.session_app = SessionNamespaceASGI(app)
        from starlette.middleware.gzip import GZipMiddleware
        self.gzip_app = GZipMiddleware(self.session_app, minimum_size=minimum_size)

    async def _serve_sse_with_keepalive(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if self.sse_keepalive_sec <= 0.0:
            await self.session_app(scope, receive, send)
            return

        send_lock = asyncio.Lock()
        state: dict[str, Any] = {
            "streaming": False,
            "closed": False,
            "last_emit_mono": time.monotonic(),
            "heartbeat_task": None,
        }

        async def _heartbeat_worker() -> None:
            interval = max(0.02, self.sse_keepalive_sec)
            try:
                while not state["closed"]:
                    await asyncio.sleep(interval)
                    if state["closed"] or not state["streaming"]:
                        continue
                    idle_for = time.monotonic() - float(state["last_emit_mono"])
                    if idle_for + 1e-4 < interval:
                        continue
                    async with send_lock:
                        if state["closed"] or not state["streaming"]:
                            break
                        await send(
                            {
                                "type": "http.response.body",
                                "body": b": keepalive\n\n",
                                "more_body": True,
                            }
                        )
                        state["last_emit_mono"] = time.monotonic()
            except Exception:
                state["closed"] = True

        async def _guarded_send(message: dict[str, Any]) -> None:
            mtype = message.get("type", "")
            async with send_lock:
                if mtype == "http.response.start":
                    status = int(message.get("status", 200))
                    is_event_stream = False
                    for hk, hv in message.get("headers") or []:
                        if hk.lower() == b"content-type" and b"text/event-stream" in hv.lower():
                            is_event_stream = True
                            break
                    if status == 200 and is_event_stream and state["heartbeat_task"] is None:
                        state["streaming"] = True
                        state["last_emit_mono"] = time.monotonic()
                        state["heartbeat_task"] = asyncio.create_task(_heartbeat_worker())
                elif mtype == "http.response.body":
                    state["last_emit_mono"] = time.monotonic()
                    if not message.get("more_body", False):
                        state["closed"] = True
                        state["streaming"] = False
                await send(message)

        try:
            await self.session_app(scope, receive, _guarded_send)
        finally:
            state["closed"] = True
            state["streaming"] = False
            hb_task = state.get("heartbeat_task")
            if hb_task is not None and not hb_task.done():
                hb_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await hb_task

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            path = str(scope.get("path", ""))
            if path.startswith("/sse"):
                await self._serve_sse_with_keepalive(scope, receive, send)
                return
            if path.startswith("/messages"):
                await self.session_app(scope, receive, send)
                return
        await self.gzip_app(scope, receive, send)


class BearerBruteForceGuardASGI:
    def __init__(
        self,
        app: Any,
        limiter: LoginRateLimiter,
        audit: AuditLogger,
        tunnel_provider: str = "none",
    ):
        self.app = app
        self.limiter = limiter
        self.audit = audit
        self.tunnel_provider = tunnel_provider

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        raw_headers = scope.get("headers") or []
        headers_map: dict[str, str] = {}
        has_bearer = False
        for k_bytes, v_bytes in raw_headers:
            k_str = k_bytes.decode("latin-1").lower()
            v_str = v_bytes.decode("latin-1")
            headers_map[k_str] = v_str
            if k_str == "authorization" and v_str.strip().lower().startswith("bearer "):
                has_bearer = True

        if not has_bearer:
            await self.app(scope, receive, send)
            return

        client_tuple = scope.get("client")
        peer_host = str(client_tuple[0]) if client_tuple else "unknown"
        ip = extract_trusted_client_ip(headers_map, peer_host, self.tunnel_provider)
        path = str(scope.get("path", ""))

        blocked, retry_after = self.limiter.is_blocked(ip)
        if blocked:
            self.audit.record("bearer_auth_rate_limited", "http", False, {"ip": ip, "path": path})
            body = json.dumps(
                {"error": "too_many_requests", "error_description": f"Bearer 密钥尝试过于频繁，请 {retry_after} 秒后再试"},
                ensure_ascii=False,
            ).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 429,
                    "headers": [
                        (b"content-type", b"application/json; charset=utf-8"),
                        (b"retry-after", str(retry_after).encode("ascii")),
                        (b"cache-control", b"no-store"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        async def _wrapped_send(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                status = int(message.get("status", 200))
                if status in (401, 403):
                    self.limiter.record_failure(ip)
                    self.audit.record("bearer_auth_invalid", "http", False, {"ip": ip, "path": path, "status": status})
                elif 200 <= status < 300:
                    self.limiter.reset(ip)
            await send(message)

        await self.app(scope, receive, _wrapped_send)


def register_http_routes(self: Any) -> None:
    from mcp.server.auth.provider import construct_redirect_uri
    from starlette.requests import Request
    from pydantic import AnyHttpUrl
    from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

    mcp = self.mcp
    provider = self.oauth_provider
    assert provider is not None

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_request: Request):
        return JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})

    @mcp.custom_route("/login", methods=["GET", "POST"])
    async def login(request: Request):
        req_pin = self.config.require_screen_pairing_code
        accept_lang = request.headers.get("accept-language", "")
        if request.method == "GET":
            req_id = request.query_params.get("request", "")
            ui_lang = resolve_login_language(request.query_params.get("lang"), accept_lang)
            c_lbl, cb_host = provider.describe_pending_request(req_id)
            return HTMLResponse(
                render_login_page(req_id, require_pin=req_pin, client_label=c_lbl, callback_host=cb_host, lang=ui_lang),
                headers=dict(LOGIN_SECURITY_HEADERS),
            )

        peer_host = request.client.host if request.client else "unknown"
        ip = extract_trusted_client_ip(request.headers, peer_host, self.config.tunnel_provider)
        ui_lang = resolve_login_language(request.query_params.get("lang"), accept_lang)

        if not is_valid_login_post_origin(request.headers, self.config.public_url):
            self.audit.record("oauth_login_csrf_blocked", "http", False, {"ip": ip, "origin": request.headers.get("origin", "")})
            csrf_msg = (
                "Could not verify form origin. Close this page and restart authorization from your AI client."
                if ui_lang == "en"
                else "无法验证表单来源，请关闭本页，从原客户端重新发起授权"
            )
            return HTMLResponse(
                render_login_page("", require_pin=req_pin, error_msg=csrf_msg, lang=ui_lang),
                status_code=403,
                headers=dict(LOGIN_SECURITY_HEADERS),
            )

        blocked, retry_after = self.login_limiter.is_blocked(ip)
        form = await request.form()
        ui_lang = resolve_login_language(str(form.get("lang", "")) or request.query_params.get("lang"), accept_lang)
        req_id = str(form.get("request", ""))
        c_lbl, cb_host = provider.describe_pending_request(req_id)
        if blocked:
            hdrs = {**LOGIN_SECURITY_HEADERS, "Retry-After": str(retry_after)}
            rate_msg = (
                f"Too many attempts. Try again in {retry_after} seconds."
                if ui_lang == "en"
                else f"尝试过于频繁，请 {retry_after} 秒后再试"
            )
            return HTMLResponse(
                render_login_page(req_id, require_pin=req_pin, error_msg=rate_msg, client_label=c_lbl, callback_host=cb_host, lang=ui_lang),
                status_code=429,
                headers=hdrs,
            )

        passcode = str(form.get("passcode", ""))
        pin = str(form.get("pin", ""))
        reason, issued = provider.verify_and_issue_code(req_id=req_id, passcode=passcode, pin_input=pin)
        if reason in ("bad_passcode", "bad_pin"):
            self.login_limiter.record_failure(ip)
            if ui_lang == "en":
                msg = (
                    "Incorrect passcode. Please try again."
                    if reason == "bad_passcode"
                    else "6-digit pairing code did not match. Check the top-right macOS notification."
                )
            else:
                msg = "口令错误，请重试" if reason == "bad_passcode" else "6 位屏幕动态配对码不匹配，请查看 Mac 右上角通知"
            self.audit.record("oauth_login", "http", False, {"ip": ip}, reason)
            return HTMLResponse(
                render_login_page(req_id, require_pin=req_pin, error_msg=msg, client_label=c_lbl, callback_host=cb_host, lang=ui_lang),
                status_code=401,
                headers=dict(LOGIN_SECURITY_HEADERS),
            )

        if reason != "ok" or issued is None:
            exp_msg = (
                "Authorization session not found or expired. Restart pairing from your AI client."
                if ui_lang == "en"
                else "授权会话不存在或已过期，请从 AI 客户端重新发起连接"
            )
            return HTMLResponse(
                render_login_page(req_id, require_pin=req_pin, error_msg=exp_msg, lang=ui_lang),
                status_code=400,
                headers=dict(LOGIN_SECURITY_HEADERS),
            )

        self.login_limiter.reset(ip)
        ac, state = issued
        self.audit.record("oauth_login", "http", True, {"ip": ip, "client_id": ac.client_id})
        iss = str(AnyHttpUrl(self.config.public_url))
        destination = construct_redirect_uri(str(ac.redirect_uri), code=ac.code, state=state, iss=iss)
        if "text/html" in request.headers.get("accept", "").lower():
            return _browser_return_page(destination)
        return RedirectResponse(destination, status_code=302, headers=dict(LOGIN_SECURITY_HEADERS))
