"""双模全兼容持久鉴权模块（v1.7.0 7天长效令牌 + 90天滑动无感续期 + 光学玻璃级 `/login` 交互页）：
- 海外网页与手机端（Gemini / ChatGPT / Perplexity / Mistral Vibe / Grok / Claude）：OAuth 2.1 动态注册 / CIMD 自动发现 + 7 天长效 `AccessToken` & 90 天滑动续期 `RefreshToken`（活跃使用期间自动无感顺延，彻底告别每小时 401 断连重绑）；
- 国内办公与云端智能体（飞书工作流 / 豆包办公 / 千问办公 / 阿里云百炼 / TRAE / Cherry Studio）：`Authorization: Bearer mcp_sk_...` 256-bit 静态密钥直连。
"""

from __future__ import annotations

import asyncio
import html
import urllib.parse

from . import control_strings
import http.client
import ipaddress
import json
import logging
import tempfile
import os
import secrets
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    RefreshToken,
    RegistrationError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from .config import (
    AppConfig,
    DEFAULT_TRUSTED_CUSTOM_SCHEMES,
    DEFAULT_TRUSTED_REDIRECT_HOSTS,
    MIN_BEARER_TOKEN_LEN,
)

MAX_CIMD_BYTES = 5 * 1024


def is_trusted_redirect_uri(uri_str: str, extra_hosts: list[str] | None = None) -> bool:
    parsed = urlparse(str(uri_str))
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()

    if scheme in DEFAULT_TRUSTED_CUSTOM_SCHEMES:
        return True
    if scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return True
    if scheme != "https" or not host:
        return False

    trusted_hosts = list(DEFAULT_TRUSTED_REDIRECT_HOSTS) + list(extra_hosts or [])
    for th in trusted_hosts:
        th_clean = th.lower().lstrip(".")
        if host == th_clean or host.endswith("." + th_clean):
            return True
    return False


def validate_and_parse_cimd_payload(
    client_id_url: str,
    raw_bytes: bytes,
    extra_hosts: list[str] | None = None,
) -> dict:
    if len(raw_bytes) > MAX_CIMD_BYTES:
        raise ValueError(f"CIMD 文档超过 {MAX_CIMD_BYTES} 字节安全上限")
    doc = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("CIMD 顶层必须是 JSON 对象")
    if doc.get("client_id") != client_id_url:
        raise ValueError("CIMD client_id 与请求 URL 不一致")
    uris = doc.get("redirect_uris")
    if not isinstance(uris, list) or not uris:
        raise ValueError("CIMD 缺少有效的 redirect_uris 列表")
    for u in uris:
        if not is_trusted_redirect_uri(str(u), extra_hosts):
            raise ValueError(f"CIMD 包含未受信任的回调地址：{u}")
    return doc


def resolve_cimd_safe_public_ip(url_str: str, extra_hosts: list[str] | None = None) -> tuple[str, int, str, str]:
    parsed = urlparse(url_str)
    host = (parsed.hostname or "").lower()
    port = int(parsed.port or 443)
    if parsed.scheme != "https" or not host:
        raise ValueError("CIMD client_id 必须是 HTTPS URL")
    if not is_trusted_redirect_uri(url_str, extra_hosts):
        raise ValueError(f"CIMD 域名 {host!r} 不在受信任的 AI 平台白名单内")

    pinned_ip = ""
    for _, _, _, _, sockaddr in socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP):
        ip_str = str(sockaddr[0])
        ip_obj = ipaddress.ip_address(ip_str)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_multicast
            or ip_obj.is_unspecified
        ):
            raise ValueError(f"SSRF 防护拦截：CIMD 域名解析到了非公网 IP {ip_obj}")
        if not pinned_ip:
            pinned_ip = ip_str

    if not pinned_ip:
        raise ValueError("CIMD 域名未能解析到有效公网 IP")
    req_target = parsed.path or "/"
    if parsed.query:
        req_target += f"?{parsed.query}"
    return host, port, pinned_ip, req_target


class _PinnedIPHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, sni_host: str, pinned_ip: str, port: int = 443, timeout: float = 3.0):
        super().__init__(sni_host, port=port, timeout=timeout, context=ssl.create_default_context())
        self._sni_host = sni_host
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=self._sni_host)


def fetch_cimd_bytes_pinned(url_str: str, extra_hosts: list[str] | None = None, timeout: float = 3.0) -> bytes | None:
    host, port, pinned_ip, req_target = resolve_cimd_safe_public_ip(url_str, extra_hosts)
    conn = _PinnedIPHTTPSConnection(sni_host=host, pinned_ip=pinned_ip, port=port, timeout=timeout)
    try:
        conn.request(
            "GET",
            req_target,
            headers={
                "Host": host if port == 443 else f"{host}:{port}",
                "Accept": "application/json",
                "User-Agent": "mac-hybrid-mcp/1.7.0",
                "Connection": "close",
            },
        )
        resp = conn.getresponse()
        if resp.status != 200:
            return None
        return resp.read(MAX_CIMD_BYTES + 1)
    finally:
        conn.close()


class LoginRateLimiter:
    """滑动时间窗防爆破限流器（同时用于 `/login` 表单口令与静态 `Authorization: Bearer` 鉴权防枚举）。"""

    def __init__(self, max_failures: int = 5, window_sec: int = 300):
        self.max_failures = max_failures
        self.window_sec = window_sec
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}

    def is_blocked(self, key: str) -> tuple[bool, int]:
        now = time.time()
        with self._lock:
            ts = [t for t in self._failures.get(key, []) if now - t < self.window_sec]
            if not ts:
                self._failures.pop(key, None)
                return False, 0
            self._failures[key] = ts
            if len(ts) >= self.max_failures:
                return True, max(1, int(self.window_sec - (now - ts[0])))
            return False, 0

    def record_failure(self, key: str) -> None:
        now = time.time()
        with self._lock:
            if len(self._failures) > 2000:
                self._failures.clear()
            ts = [t for t in self._failures.get(key, []) if now - t < self.window_sec]
            ts.append(now)
            self._failures[key] = ts

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


class MultiClientOAuthProvider:
    MAX_CLIENTS = 250
    MAX_PENDING = 200
    PENDING_TTL_SEC = 600
    ROTATION_GRACE_SEC = 60

    def __init__(self, config: AppConfig, clock_fn=time.time):
        self.config = config
        self._clock = clock_fn
        self.passcode = config.passcode
        self.bearer_token = config.bearer_token if len(config.bearer_token or "") >= MIN_BEARER_TOKEN_LEN else ""
        self.access_ttl_sec = max(300, int(getattr(config, "oauth_access_ttl_sec", 7 * 24 * 3600)))
        self.refresh_ttl_sec = max(3600, int(getattr(config, "oauth_refresh_ttl_sec", 90 * 24 * 3600)))
        self.state_file: Path = config.oauth_state_file
        self._lock = threading.RLock()
        self._global_token_limiter = LoginRateLimiter(max_failures=30, window_sec=60)

        self.clients: dict[str, OAuthClientInformationFull] = {}
        self._client_registered_at: dict[str, float] = {}
        self.pending: dict[str, tuple[str, object, float, str]] = {}
        self.auth_codes: dict[str, AuthorizationCode] = {}
        self.access_tokens: dict[str, AccessToken] = {}
        self.refresh_tokens: dict[str, RefreshToken] = {}
        self._rotated_grace: dict[str, tuple[RefreshToken, OAuthToken, float]] = {}
        self.resource = config.public_url.rstrip("/") + "/mcp"
        self._grants: dict[str, str] = {}
        self._load_state()

    def _load_state(self) -> None:
        if not self.state_file.is_file():
            return
        with self._lock:
            try:
                data = json.loads(self.state_file.read_text(encoding="utf-8"))
                for cid, c in data.get("clients", {}).items():
                    self.clients[cid] = OAuthClientInformationFull.model_validate(c)
                # Do not carry old unbound tokens across domains. Clients can pair again.
                if data.get("resource") != self.resource:
                    return
                self._grants = dict(data.get("grants", {}))
                for t, a in data.get("access_tokens", {}).items():
                    self.access_tokens[t] = AccessToken.model_validate(a)
                for t, r in data.get("refresh_tokens", {}).items():
                    self.refresh_tokens[t] = RefreshToken.model_validate(r)
                self._prune_locked()
            except Exception:
                pass

    def _prune_locked(self) -> None:
        now_f = float(self._clock())
        now_i = int(now_f)

        for req_id, (_, _, created_at, _) in list(self.pending.items()):
            if now_f - created_at > self.PENDING_TTL_SEC:
                self.pending.pop(req_id, None)
        while len(self.pending) > self.MAX_PENDING:
            self.pending.pop(next(iter(self.pending)), None)

        for code, ac in list(self.auth_codes.items()):
            if ac.expires_at and ac.expires_at < now_f:
                self.auth_codes.pop(code, None)

        for tok, at in list(self.access_tokens.items()):
            if at.expires_at and at.expires_at < now_i:
                self.access_tokens.pop(tok, None)

        for tok, rt in list(self.refresh_tokens.items()):
            if rt.expires_at and rt.expires_at < now_i:
                self.refresh_tokens.pop(tok, None)

        for old_tok, (_, _, grace_until) in list(self._rotated_grace.items()):
            if grace_until < now_f:
                self._rotated_grace.pop(old_tok, None)

        for key in list(self._grants):
            if key not in self.access_tokens and key not in self.refresh_tokens and key not in self._rotated_grace:
                del self._grants[key]

        active_cids = (
            {at.client_id for at in self.access_tokens.values()}
            | {rt.client_id for rt in self.refresh_tokens.values()}
            | {ac.client_id for ac in self.auth_codes.values()}
            | {str(v[0]) for v in self.pending.values()}
        )
        stale_unpaired_ttl = max(3600.0, float(self.PENDING_TTL_SEC) * 6.0)
        for cid in list(self.clients.keys()):
            reg_ts = self._client_registered_at.get(cid)
            if cid not in active_cids and reg_ts is not None and (now_f - reg_ts) > stale_unpaired_ttl:
                self.clients.pop(cid, None)
                self._client_registered_at.pop(cid, None)
        if len(self.clients) > self.MAX_CLIENTS:
            for cid in list(self.clients.keys()):
                if len(self.clients) <= self.MAX_CLIENTS:
                    break
                if cid not in active_cids:
                    self.clients.pop(cid, None)
                    self._client_registered_at.pop(cid, None)

    def _save_state_locked(self) -> None:
        try:
            self._prune_locked()
            data = {
                "resource": self.resource,
                "grants": self._grants,
                "clients": {cid: c.model_dump(mode="json") for cid, c in self.clients.items()},
                "access_tokens": {t: a.model_dump(mode="json") for t, a in self.access_tokens.items()},
                "refresh_tokens": {t: r.model_dump(mode="json") for t, r in self.refresh_tokens.items()},
            }
            fd, name = tempfile.mkstemp(dir=self.state_file.parent, prefix=".oauth_state.", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(data, stream, ensure_ascii=False)
                os.chmod(name, 0o600)
                os.replace(name, self.state_file)
            finally:
                Path(name).unlink(missing_ok=True)
        except Exception:
            logging.getLogger(__name__).warning("OAuth 状态未保存，请检查状态目录权限")

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = client_info.redirect_uris or []
        if not uris:
            raise RegistrationError("invalid_redirect_uri", "redirect_uris 不能为空")
        for u in uris:
            if not is_trusted_redirect_uri(str(u), self.config.extra_redirect_hosts):
                raise RegistrationError(
                    "invalid_redirect_uri",
                    f"redirect_uri '{u}' 不在允许的官方客户端域名列表内（可在 .env 设置 MCP_EXTRA_REDIRECT_HOSTS 追加）",
                )
        with self._lock:
            self._prune_locked()
            if len(self.clients) >= self.MAX_CLIENTS and client_info.client_id not in self.clients:
                active_cids = {at.client_id for at in self.access_tokens.values()} | {
                    rt.client_id for rt in self.refresh_tokens.values()
                }
                evicted = False
                for cid in list(self.clients.keys()):
                    if cid not in active_cids:
                        self.clients.pop(cid, None)
                        evicted = True
                        break
                if not evicted:
                    raise RegistrationError("invalid_client_metadata", "已达注册客户端数量上限")
            self.clients[client_info.client_id] = client_info
            self._client_registered_at[client_info.client_id] = float(self._clock())
            self._save_state_locked()

    def _try_fetch_cimd_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if not client_id.startswith("https://"):
            return None
        try:
            raw = fetch_cimd_bytes_pinned(client_id, self.config.extra_redirect_hosts, timeout=3.0)
            if raw is None:
                return None
            doc = validate_and_parse_cimd_payload(client_id, raw, self.config.extra_redirect_hosts)
            normalized = {
                "client_id": doc["client_id"],
                "client_name": doc.get("client_name", urlparse(client_id).hostname or "CIMD Client"),
                "redirect_uris": doc["redirect_uris"],
                "token_endpoint_auth_method": doc.get("token_endpoint_auth_method", "none"),
                "grant_types": doc.get("grant_types", ["authorization_code", "refresh_token"]),
                "response_types": doc.get("response_types", ["code"]),
            }
            if normalized["token_endpoint_auth_method"] not in ("none", "client_secret_post", "client_secret_basic"):
                normalized["token_endpoint_auth_method"] = "none"
            info = OAuthClientInformationFull.model_validate(normalized)
            with self._lock:
                self.clients[client_id] = info
                self._save_state_locked()
            return info
        except Exception:
            return None

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self._lock:
            existing = self.clients.get(client_id)
            if existing is not None:
                return existing
        return await asyncio.to_thread(self._try_fetch_cimd_client, client_id)

    @staticmethod
    def _notify_screen_pin(pin: str, client_name: str) -> None:
        if sys.platform != "darwin":
            return
        safe_client = (client_name or "Remote AI Client").replace('"', "'")[:40]
        if control_strings.language() == "en":
            osa = f'display notification "Pairing code: {pin} (valid for 10 min)" with title "mac-hybrid-mcp Authorization" subtitle "Client: {safe_client}"'
        else:
            osa = f'display notification "配对动态码：{pin}（10 分钟内有效）" with title "mac-hybrid-mcp 授权请求" subtitle "客户端：{safe_client}"'
        try:
            subprocess.Popen(["/usr/bin/osascript", "-e", osa], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass

    async def authorize(self, client, params) -> str:
        requested = getattr(params, "resource", None)
        if requested and str(requested) != self.resource:
            from mcp.server.auth.provider import AuthorizeError
            raise AuthorizeError("invalid_target", "Unknown MCP resource")
        req_id = secrets.token_urlsafe(16)
        pin = ""
        if self.config.require_screen_pairing_code:
            pin = f"{secrets.randbelow(1000000):06d}"
            self._notify_screen_pin(pin, getattr(client, "client_name", "") or client.client_id)
        with self._lock:
            self._prune_locked()
            self.pending[req_id] = (client.client_id, params, float(self._clock()), pin)
        return f"/login?request={req_id}"

    def describe_pending_request(self, req_id: str) -> tuple[str, str]:
        if not req_id:
            return "远程 AI", ""
        with self._lock:
            entry = self.pending.get(req_id)
            if entry is None:
                return "远程 AI", ""
            cid, params, _, _ = entry
            cinfo = self.clients.get(cid)
            cname = str(getattr(cinfo, "client_name", "") or "") if cinfo is not None else ""
            r_uri = str(getattr(params, "redirect_uri", "") or "")
        return describe_oauth_client_platform(client_name=cname, client_id=str(cid), redirect_uri=r_uri)

    def verify_and_issue_code(self, req_id: str, passcode: str, pin_input: str = "") -> tuple[str, tuple[AuthorizationCode, str | None] | None]:
        clean_pass = (passcode or "").strip()
        if not self.passcode or not secrets.compare_digest(clean_pass.encode("utf-8"), self.passcode.encode("utf-8")):
            return "bad_passcode", None

        with self._lock:
            self._prune_locked()
            entry = self.pending.get(req_id)
            if entry is None:
                return "expired", None
            client_id, params, created_at, expected_pin = entry
            now_f = float(self._clock())
            if now_f - created_at > self.PENDING_TTL_SEC:
                self.pending.pop(req_id, None)
                return "expired", None
            if expected_pin and not secrets.compare_digest(pin_input.strip().encode("utf-8"), expected_pin.encode("utf-8")):
                return "bad_pin", None

            self.pending.pop(req_id, None)
            code = secrets.token_urlsafe(32)
            ac_kwargs = dict(
                code=code,
                scopes=params.scopes or [],
                expires_at=now_f + 300,
                client_id=client_id,
                code_challenge=params.code_challenge,
                redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                resource=self.resource,
            )
            if "subject" in getattr(AuthorizationCode, "model_fields", {}):
                ac_kwargs["subject"] = "local-user"
            ac = AuthorizationCode(**ac_kwargs)
            self.auth_codes[code] = ac
            return "ok", (ac, params.state)

    async def load_authorization_code(self, client, authorization_code: str) -> AuthorizationCode | None:
        with self._lock:
            ac = self.auth_codes.get(authorization_code)
            if ac is None:
                return None
            if ac.expires_at and ac.expires_at < float(self._clock()):
                self.auth_codes.pop(authorization_code, None)
                return None
            if ac.client_id != client.client_id:
                return None
            return ac

    async def exchange_authorization_code(self, client, authorization_code) -> OAuthToken:
        with self._lock:
            code = self.auth_codes.get(authorization_code.code)
            if not code or code.client_id != client.client_id or code.expires_at <= self._clock():
                from mcp.server.auth.provider import TokenError
                raise TokenError("invalid_grant", "Authorization expired or already redeemed")
            del self.auth_codes[authorization_code.code]
            tok = self._issue_tokens_locked(client, authorization_code.scopes)
            self._save_state_locked()
            return tok

    async def load_refresh_token(self, client, refresh_token: str) -> RefreshToken | None:
        with self._lock:
            now_f = float(self._clock())
            rt = self.refresh_tokens.get(refresh_token)
            if rt is not None:
                if rt.expires_at and rt.expires_at < int(now_f):
                    self.refresh_tokens.pop(refresh_token, None)
                    self._save_state_locked()
                    return None
                if rt.client_id != client.client_id:
                    return None
                return rt

            grace = self._rotated_grace.get(refresh_token)
            if grace is not None:
                old_rt, _, grace_until = grace
                if grace_until >= now_f and old_rt.client_id == client.client_id:
                    return old_rt
                self._rotated_grace.pop(refresh_token, None)
            return None

    async def exchange_refresh_token(self, client, refresh_token, scopes) -> OAuthToken:
        with self._lock:
            now_f = float(self._clock())
            grace = self._rotated_grace.get(refresh_token.token)
            if grace is not None:
                old_rt, cached_tok, grace_until = grace
                if grace_until >= now_f and old_rt.client_id == client.client_id:
                    return cached_tok

            current = self.refresh_tokens.get(refresh_token.token)
            if not current or current.client_id != client.client_id or (current.expires_at and current.expires_at <= now_f):
                from mcp.server.auth.provider import TokenError
                raise TokenError("invalid_grant", "Refresh expired or revoked")
            popped = self.refresh_tokens.pop(refresh_token.token)
            eff_scopes = scopes if scopes else (refresh_token.scopes or [])
            tok = self._issue_tokens_locked(client, eff_scopes, self._grants.get(refresh_token.token))
            if popped is not None:
                self._rotated_grace[refresh_token.token] = (popped, tok, now_f + self.ROTATION_GRACE_SEC)
            self._save_state_locked()
            return tok

    def _issue_tokens_locked(self, client, scopes, grant: str | None = None) -> OAuthToken:
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        now = int(self._clock())
        slist = list(scopes or [])
        self._grants[access] = self._grants[refresh] = grant or secrets.token_hex(16)
        self.access_tokens[access] = AccessToken(
            token=access,
            client_id=client.client_id,
            scopes=slist,
            resource=self.resource,
            subject="local-user",
            expires_at=now + self.access_ttl_sec,
        )
        self.refresh_tokens[refresh] = RefreshToken(
            token=refresh,
            client_id=client.client_id,
            scopes=slist,
            resource=self.resource,
            subject="local-user",
            expires_at=now + self.refresh_ttl_sec,
        )
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=self.access_ttl_sec,
            scope=" ".join(slist) if slist else None,
            refresh_token=refresh,
        )

    def _sliding_extend_locked(self, at: AccessToken, now_i: int) -> None:
        """活跃会话无感滑动续期：当令牌剩余寿命低于一半时自动顺延并同步刷新同客户端的 RefreshToken（低频写盘零开销）。"""
        changed = False
        if at.expires_at and (at.expires_at - now_i) < (self.access_ttl_sec // 2):
            at.expires_at = now_i + self.access_ttl_sec
            changed = True

        target_rt_exp = now_i + self.refresh_ttl_sec
        for rt in self.refresh_tokens.values():
            if (self._grants.get(rt.token) == self._grants.get(at.token)
                    and rt.client_id == at.client_id and rt.expires_at and now_i < rt.expires_at < target_rt_exp - 3600):
                rt.expires_at = target_rt_exp
                changed = True

        if changed:
            self._save_state_locked()

    async def load_access_token(self, token: str) -> AccessToken | None:
        if not token:
            return None

        with self._lock:
            at = self.access_tokens.get(token)
            if at is not None:
                now_i = int(self._clock())
                if at.expires_at and at.expires_at < now_i:
                    self.access_tokens.pop(token, None)
                    self._save_state_locked()
                    return None
                self._sliding_extend_locked(at, now_i)
                return at

        if self.bearer_token:
            if secrets.compare_digest(token.encode("utf-8"), self.bearer_token.encode("utf-8")):
                return AccessToken(
                    token=self.bearer_token,
                    client_id="static-bearer-client",
                    resource=self.resource,
                    scopes=["mcp"],
                    expires_at=None,
                )

        return None

    async def revoke_token(self, token) -> None:
        with self._lock:
            grant = self._grants.get(token.token)
            for key, owner in list(self._grants.items()):
                if owner == grant:
                    self.access_tokens.pop(key, None)
                    self.refresh_tokens.pop(key, None)
                    self._rotated_grace.pop(key, None)
                    del self._grants[key]
            self._save_state_locked()


_PLATFORM_BRAND_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("gemini.google.com", "googleusercontent.com", "aistudio.google.com"), "Google Gemini"),
    (("chatgpt.com", "openai.com"), "ChatGPT"),
    (("perplexity.ai",), "Perplexity"),
    (("mistral.ai",), "Mistral"),
    (("grok.com", "x.ai"), "Grok"),
    (("claude.ai", "anthropic.com"), "Claude"),
    (("copilot", "microsoft.com"), "Microsoft Copilot"),
    (("cursor.com", "cursor.sh", "cursor:"), "Cursor"),
    (("vscode.dev", "vscode:"), "VS Code"),
)


def describe_oauth_client_platform(client_name: str = "", client_id: str = "", redirect_uri: str = "") -> tuple[str, str]:
    parsed_redir = urlparse(str(redirect_uri or ""))
    cb_host = (parsed_redir.hostname or parsed_redir.scheme or "").lower()
    haystack = f"{client_name} {client_id} {redirect_uri}".lower()

    for keywords, brand in _PLATFORM_BRAND_RULES:
        if any(k in haystack for k in keywords):
            return brand, cb_host

    clean_name = (client_name or "").strip()
    if clean_name and not clean_name.startswith(("http://", "https://")) and len(clean_name) <= 32:
        return clean_name, cb_host
    if cb_host:
        return cb_host, cb_host
    return "远程 AI 客户端", ""


def _default_mac_host_label() -> str:
    try:
        import platform

        raw = (platform.node() or "").split(".")[0].strip()
        return raw[:24] if raw else "Mac"
    except Exception:
        return "Mac"


_LOGIN_TEMPLATE = """<!doctype html>
<html lang="{html_lang}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{page_title}</title>
<style>
  :root {
    --bg: #f2f4f8;
    --bg-glow: radial-gradient(circle at 50% 0%, rgba(56, 139, 255, 0.14), transparent 58%);
    --card-bg: rgba(255, 255, 255, 0.86);
    --card-border: rgba(17, 19, 24, 0.08);
    --specular: inset 0 1px 0 rgba(255, 255, 255, 0.92);
    --shadow: 0 20px 48px rgba(15, 23, 42, 0.08), 0 2px 6px rgba(15, 23, 42, 0.03);
    --text-main: #111318;
    --text-sub: #616773;
    --pill-bg: rgba(46, 134, 255, 0.10);
    --pill-text: #1864d4;
    --dot: #388bff;
    --input-bg: rgba(255, 255, 255, 0.94);
    --input-border: rgba(17, 19, 24, 0.13);
    --input-focus: #388bff;
    --focus-ring: rgba(56, 139, 255, 0.18);
    --btn-bg: #111318;
    --btn-fg: #ffffff;
    --ok-bg: #16a34a;
    --toggle-fg: #5c626e;
    --err-bg: rgba(217, 48, 37, 0.09);
    --err-fg: #c5221f;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #0b0d12;
      --bg-glow: radial-gradient(circle at 50% 0%, rgba(71, 155, 255, 0.18), transparent 56%);
      --card-bg: rgba(24, 27, 34, 0.82);
      --card-border: rgba(255, 255, 255, 0.12);
      --specular: inset 0 1px 0 rgba(255, 255, 255, 0.18);
      --shadow: 0 24px 60px rgba(0, 0, 0, 0.58), 0 2px 8px rgba(0, 0, 0, 0.32);
      --text-main: #f4f5f8;
      --text-sub: #9096a4;
      --pill-bg: rgba(71, 155, 255, 0.15);
      --pill-text: #88c2ff;
      --dot: #479bff;
      --input-bg: rgba(13, 15, 20, 0.76);
      --input-border: rgba(255, 255, 255, 0.14);
      --input-focus: #5aa5ff;
      --focus-ring: rgba(90, 165, 255, 0.22);
      --btn-bg: #f4f5f8;
      --btn-fg: #0d0f14;
      --ok-bg: #22c55e;
      --toggle-fg: #9aa0ad;
      --err-bg: rgba(255, 84, 73, 0.14);
      --err-fg: #ff8982;
    }
  }
  * { box-sizing: border-box; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "SF Pro Text", "PingFang SC", sans-serif;
    background-color: var(--bg);
    background-image: var(--bg-glow);
    color: var(--text-main);
    display: flex;
    align-items: center;
    justify-content: center;
    min-height: 100vh;
    margin: 0;
    padding: 20px;
    -webkit-font-smoothing: antialiased;
  }
  .card {
    background: var(--card-bg);
    backdrop-filter: blur(30px) saturate(160%);
    -webkit-backdrop-filter: blur(30px) saturate(160%);
    border: 1px solid var(--card-border);
    box-shadow: var(--specular), var(--shadow);
    padding: 32px 28px 28px;
    border-radius: 24px;
    width: 100%;
    max-width: 376px;
    transition: transform 0.22s cubic-bezier(0.22, 1, 0.36, 1);
  }
  .top-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin-bottom: 16px;
  }
  .badge {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    background: var(--pill-bg);
    color: var(--pill-text);
    font-size: 12px;
    font-weight: 500;
    padding: 5px 11px;
    border-radius: 999px;
  }
  .lang-link {
    color: var(--text-sub);
    font-size: 12px;
    font-weight: 500;
    text-decoration: none;
    padding: 4px 8px;
    border-radius: 8px;
  }
  .lang-link:hover { color: var(--text-main); }
  .dot {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: var(--dot);
    box-shadow: 0 0 0 3px rgba(71, 155, 255, 0.24);
    animation: pulse 2.2s ease-in-out infinite;
  }
  @keyframes pulse {
    0%, 100% { opacity: 0.95; transform: scale(1); }
    50% { opacity: 0.52; transform: scale(0.84); }
  }
  h1 { font-size: 19px; font-weight: 600; letter-spacing: -0.015em; margin: 0 0 6px; line-height: 1.35; }
  p { color: var(--text-sub); font-size: 13px; margin: 0 0 22px; line-height: 1.55; }
  .field { position: relative; margin-bottom: 14px; }
  input[type=password], input[type=text] {
    width: 100%;
    padding: 12.5px 54px 12.5px 14px;
    font-size: 15px;
    color: var(--text-main);
    background: var(--input-bg);
    border: 1px solid var(--input-border);
    border-radius: 13px;
    outline: none;
    transition: border-color 0.16s ease, box-shadow 0.16s ease;
  }
  input:focus {
    border-color: var(--input-focus);
    box-shadow: 0 0 0 3.5px var(--focus-ring);
  }
  .pin-grid {
    display: grid;
    grid-template-columns: repeat(6, 1fr);
    gap: 7px;
    margin-bottom: 14px;
  }
  .pin-cell {
    width: 100%;
    height: 44px;
    padding: 0 !important;
    text-align: center;
    font-size: 17px !important;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    border-radius: 11px !important;
  }
  .toggle-btn {
    position: absolute;
    right: 8px;
    top: 50%;
    transform: translateY(-50%);
    background: transparent;
    border: none;
    color: var(--toggle-fg);
    font-size: 12px;
    font-weight: 500;
    padding: 5px 8px;
    cursor: pointer;
    border-radius: 8px;
  }
  .submit-btn {
    width: 100%;
    margin-top: 6px;
    padding: 12.5px;
    font-size: 15px;
    font-weight: 600;
    color: var(--btn-fg);
    background: var(--btn-bg);
    border: none;
    border-radius: 13px;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 8px;
    transition: opacity 0.16s ease, transform 0.12s ease, background-color 0.2s ease;
  }
  .submit-btn:active { transform: scale(0.988); }
  .submit-btn:disabled { opacity: 0.88; cursor: default; }
  .submit-btn.submitting { background: var(--ok-bg); color: #ffffff; }
  .check-svg { width: 16px; height: 16px; display: none; }
  .submit-btn.submitting .check-svg { display: inline-block; }
  .err {
    color: var(--err-fg);
    background: var(--err-bg);
    font-size: 12.5px;
    line-height: 1.45;
    margin-bottom: 16px;
    padding: 10px 12px;
    border-radius: 11px;
  }
</style>
</head>
<body>
<div class="card">
  <div class="top-row">
    <div class="badge"><span class="dot"></span><span>{safe_badge_text}</span></div>
    <a class="lang-link" href="{switch_href}">{switch_label}</a>
  </div>
  <h1>{safe_headline}</h1>
  <p>{subtitle_text}</p>
  {error_block}
  <form id="auth-form" method="post" action="/login">
    <input type="hidden" name="request" value="{safe_req_id}">
    <input type="hidden" name="lang" value="{ui_lang}">
    <div class="field">
      <input id="pw-input" type="password" name="passcode" placeholder="{passcode_placeholder}" autocomplete="current-password" autocapitalize="off" autocorrect="off" spellcheck="false" required autofocus>
      <button id="pw-toggle" class="toggle-btn" type="button" data-show="{show_label}" data-hide="{hide_label}">{show_label}</button>
    </div>
    {pin_input_block}
    <button id="sub-btn" class="submit-btn" type="submit" data-verifying="{verifying_label}">
      <svg class="check-svg" viewBox="0 0 16 16" fill="none"><path d="M3.2 8.4L6.5 11.6L12.8 4.8" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>
      <span id="sub-lbl">{submit_label}</span>
    </button>
  </form>
</div>
<script>
  (function() {
    var pw = document.getElementById('pw-input');
    var tg = document.getElementById('pw-toggle');
    var fm = document.getElementById('auth-form');
    var sb = document.getElementById('sub-btn');
    var sl = document.getElementById('sub-lbl');
    if (pw) {
      pw.addEventListener('paste', function() {
        setTimeout(function() { pw.value = (pw.value || '').trim(); }, 0);
      });
      pw.addEventListener('blur', function() { pw.value = (pw.value || '').trim(); });
    }
    if (tg && pw) {
      tg.addEventListener('click', function() {
        var hidden = pw.getAttribute('type') === 'password';
        pw.setAttribute('type', hidden ? 'text' : 'password');
        tg.textContent = hidden ? (tg.dataset.hide || 'Hide') : (tg.dataset.show || 'Show');
      });
    }
    var pinHidden = document.getElementById('pin-master');
    var pinGrid = document.getElementById('pin-grid');
    if (pinHidden && pinGrid) {
      pinHidden.style.display = 'none';
      pinGrid.style.display = 'grid';
      var cells = pinGrid.querySelectorAll('.pin-cell');
      function syncPin() {
        var s = '';
        cells.forEach(function(c) { s += (c.value || '').replace(/[^0-9]/g, '').slice(0, 1); });
        pinHidden.value = s;
        if (s.length === 6 && pw && pw.value.trim().length > 0 && fm) {
          fm.requestSubmit ? fm.requestSubmit() : fm.submit();
        }
      }
      cells.forEach(function(cell, idx) {
        cell.addEventListener('input', function() {
          cell.value = (cell.value || '').replace(/[^0-9]/g, '').slice(-1);
          if (cell.value && idx < cells.length - 1) cells[idx + 1].focus();
          syncPin();
        });
        cell.addEventListener('keydown', function(e) {
          if (e.key === 'Backspace' && !cell.value && idx > 0) cells[idx - 1].focus();
        });
        cell.addEventListener('paste', function(e) {
          var txt = ((e.clipboardData || window.clipboardData).getData('text') || '').replace(/[^0-9]/g, '').slice(0, 6);
          if (txt) {
            e.preventDefault();
            for (var i = 0; i < cells.length; i++) cells[i].value = txt[i] || '';
            syncPin();
          }
        });
      });
    }
    if (fm && sb) {
      fm.addEventListener('submit', function() {
        if (pw) pw.value = (pw.value || '').trim();
        sb.disabled = true;
        sb.classList.add('submitting');
        if (sl) sl.textContent = sb.dataset.verifying || 'Verifying...';
      });
    }
  })();
</script>
</body>
</html>"""


def resolve_login_language(lang: str | None = None, accept_language: str | None = None) -> str:
    """Resolve /login UI language from explicit param, browser Accept-Language, or local preference."""
    raw = (lang or "").strip().lower()
    if raw.startswith("en"):
        return "en"
    if raw.startswith("zh"):
        return "zh"
    header = (accept_language or "").strip().lower()
    if header:
        for part in header.split(","):
            code = part.split(";", 1)[0].strip()
            if code.startswith("zh"):
                return "zh"
            if code.startswith("en"):
                return "en"
    return control_strings.language()


def render_login_page(
    req_id: str,
    require_pin: bool = False,
    error_msg: str = "",
    client_label: str = "",
    callback_host: str = "",
    host_label: str = "",
    lang: str | None = None,
) -> str:
    ui_lang = resolve_login_language(lang=lang)
    is_en = ui_lang == "en"
    safe_req = html.escape(req_id or "", quote=True)
    eff_client = (client_label or ("Remote AI" if is_en else "远程 AI")).strip()
    eff_host = (host_label or _default_mac_host_label()).strip()
    if is_en:
        badge_raw = f"Callback · {callback_host}" if callback_host else "Encrypted Tunnel"
        headline_raw = f"{eff_client} wants to connect to {eff_host}"
        page_title = "Authorize Connection · mac-hybrid-mcp"
        subtitle_text = "Enter your local passcode to authorize long-lived access (90-day sliding renewal with privacy shield protection)."
        passcode_placeholder = "16-character local passcode (paste supported)"
        show_label, hide_label = "Show", "Hide"
        submit_label, verifying_label = "Authorize Connection", "Verifying…"
        pin_placeholder, pin_aria = "6-digit pairing code (top-right notification)", "6-digit screen pairing code"
        switch_lang, switch_label = "zh", "中文"
    else:
        badge_raw = f"回调域 · {callback_host}" if callback_host else "端到端加密隧道"
        headline_raw = f"{eff_client} 请求连接 {eff_host}"
        page_title = "授权连接 · mac-hybrid-mcp"
        subtitle_text = "输入本地口令完成长效授权（90 天滑动续期，像素级隐私护盾全程保护）。"
        passcode_placeholder = "16 位本地口令（支持直接粘贴）"
        show_label, hide_label = "显示", "隐藏"
        submit_label, verifying_label = "授权连接", "正在验证…"
        pin_placeholder, pin_aria = "屏幕右上角 6 位配对码", "6位屏幕配对码"
        switch_lang, switch_label = "en", "EN"

    switch_href = f"/login?request={urllib.parse.quote(req_id or '')}&lang={switch_lang}" if req_id else f"/login?lang={switch_lang}"
    err_html = f'<div class="err">{html.escape(error_msg)}</div>' if error_msg else ""
    pin_html = (
        '<div class="field">'
        f'<input id="pin-master" type="text" name="pin" placeholder="{html.escape(pin_placeholder, quote=True)}" inputmode="numeric" pattern="[0-9]{{6}}" required style="padding-right:14px">'
        f'<div id="pin-grid" class="pin-grid" style="display:none" aria-label="{html.escape(pin_aria, quote=True)}">'
        '<input class="pin-cell" type="text" inputmode="numeric" maxlength="1">'
        '<input class="pin-cell" type="text" inputmode="numeric" maxlength="1">'
        '<input class="pin-cell" type="text" inputmode="numeric" maxlength="1">'
        '<input class="pin-cell" type="text" inputmode="numeric" maxlength="1">'
        '<input class="pin-cell" type="text" inputmode="numeric" maxlength="1">'
        '<input class="pin-cell" type="text" inputmode="numeric" maxlength="1">'
        "</div></div>"
        if require_pin
        else ""
    )
    return (
        _LOGIN_TEMPLATE.replace("{html_lang}", "en" if is_en else "zh-CN")
        .replace("{page_title}", html.escape(page_title))
        .replace("{safe_req_id}", safe_req)
        .replace("{ui_lang}", ui_lang)
        .replace("{safe_badge_text}", html.escape(badge_raw))
        .replace("{switch_href}", html.escape(switch_href, quote=True))
        .replace("{switch_label}", html.escape(switch_label))
        .replace("{safe_headline}", html.escape(headline_raw))
        .replace("{subtitle_text}", html.escape(subtitle_text))
        .replace("{passcode_placeholder}", html.escape(passcode_placeholder, quote=True))
        .replace("{show_label}", html.escape(show_label, quote=True))
        .replace("{hide_label}", html.escape(hide_label, quote=True))
        .replace("{submit_label}", html.escape(submit_label))
        .replace("{verifying_label}", html.escape(verifying_label, quote=True))
        .replace("{error_block}", err_html)
        .replace("{pin_input_block}", pin_html)
    )
