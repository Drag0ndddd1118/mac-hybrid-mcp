"""Real SDK smoke test. Run in its own interpreter, apart from test_core's fake SDK."""

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx

from mac_hybrid_mcp.config import AppConfig
from mac_hybrid_mcp.server import RuntimeContainer, MacGUIEngine

PUBLIC = "https://example.invalid"
CALLBACK = "http://127.0.0.1:4567/complete"


async def authorize(client, config, browser=False):
    meta = (await client.get("/.well-known/oauth-authorization-server")).json()
    assert meta["revocation_endpoint"]
    response = await client.post(
        "/register",
        json={
            "client_name": "Smoke",
            "redirect_uris": [CALLBACK],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
    )
    assert response.status_code == 201
    cid = response.json()["client_id"]
    verifier = secrets.token_urlsafe(60)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    auth = await client.get(
        "/authorize",
        params={
            "client_id": cid,
            "redirect_uri": CALLBACK,
            "response_type": "code",
            "state": "test",
            "code_challenge_method": "S256",
            "code_challenge": challenge,
            "resource": PUBLIC + "/mcp",
        },
    )
    req_id = parse_qs(urlsplit(auth.headers["location"]).query)["request"][0]
    page = await client.get("/login", params={"request": req_id})
    assert page.headers["referrer-policy"] == "same-origin"
    assert (await client.post("/login", headers={"Origin": "null"})).status_code == 403
    login = await client.post(
        "/login", data={"request": req_id, "passcode": config.passcode}, headers={"Origin": PUBLIC, "Accept": "text/html" if browser else "*/*"}
    )
    if browser:
        import html
        import re
        assert login.status_code == 200
        assert login.headers["referrer-policy"] == "no-referrer"
        dest = html.unescape(re.search(r'href="([^"]+)"', login.text).group(1))
        assert dest.startswith(CALLBACK + "?") and parse_qs(urlsplit(dest).query)["state"] == ["test"]
    else:
        assert login.status_code == 302
        dest = login.headers["location"]
    assert parse_qs(urlsplit(dest).query)["iss"] == [meta["issuer"]]
    code = parse_qs(urlsplit(dest).query)["code"][0]
    tokens = await client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CALLBACK,
            "client_id": cid,
            "code_verifier": verifier,
            "resource": PUBLIC + "/mcp",
        },
    )
    assert tokens.status_code == 200
    return cid, tokens.json()


async def smoke(path: Path, quick=False):
    env = {
        "MCP_TRANSPORT": "http",
        "MCP_PUBLIC_URL": PUBLIC,
        "MCP_HUD": "false",
        "MCP_WORKSPACE_DIR": str(path / "out"),
        "MCP_TUNNEL": "quick" if quick else "none",
        "HOME": str(path),
    }
    with (
        patch.dict(os.environ, env, clear=True),
        patch.object(MacGUIEngine, "warmup_frameworks"),
        patch("mac_hybrid_mcp.presence.PresenceCoordinator.start_background_listener"),
        patch(
            "mac_hybrid_mcp.presence.PresenceCoordinator.prevent_idle_sleep_scope",
            return_value=contextlib.nullcontext(),
        ),
    ):
        cfg = AppConfig.load(path)
        rt = RuntimeContainer(cfg)
        app = rt.build_asgi_app()
        async with (
            app.app.raw_app.router.lifespan_context(app.app.raw_app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=PUBLIC, trust_env=False
            ) as client,
        ):
            cid, token = await authorize(client, cfg, browser=not quick)
            headers = {
                "accept": "application/json, text/event-stream",
                "authorization": "Bearer " + token["access_token"],
            }
            init = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "smoke", "version": "1"},
                },
            }

            def result(r):
                assert r.status_code == 200, r.status_code
                if "application/json" in r.headers["content-type"]:
                    return r.json()["result"]
                assert not quick
                return json.loads(r.text.split("data: ")[1].strip())["result"]

            first = await client.post("/mcp", headers=headers, json=init)
            assert result(first)["protocolVersion"] == "2025-11-25"
            if first.headers.get("mcp-session-id"):
                headers["mcp-session-id"] = first.headers["mcp-session-id"]
            headers["mcp-protocol-version"] = "2025-11-25"
            await client.post(
                "/mcp", headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"}
            )
            listing = result(
                await client.post(
                    "/mcp",
                    headers=headers,
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                )
            )
            assert len(listing["tools"]) == 13

            async def call(name, args, num):
                answer = result(
                    await client.post(
                        "/mcp",
                        headers=headers,
                        json={
                            "jsonrpc": "2.0",
                            "method": "tools/call",
                            "id": num,
                            "params": {"name": name, "arguments": args},
                        },
                    )
                )
                assert not answer.get("isError")
                return json.loads(answer["content"][0]["text"])

            with (
                patch.object(rt.browser, "capabilities_status", return_value={}),
                patch.object(rt.presence, "seconds_since_human_input", return_value=60),
            ):
                tasks = [await call("get_runtime_and_presence_status", {"new_task": True}, i) for i in (3, 4)]
                assert tasks[0]["task_space"] != tasks[1]["task_space"]

                async def job(i):
                    return await call(
                        "run_hybrid_pipeline",
                        {
                            "task_space": tasks[i]["task_space"],
                            "steps": [
                                {"step_type": "file_write", "rel_path": "check.txt", "content": str(i)},
                                {
                                    "step_type": "file_read",
                                    "rel_path": "check.txt",
                                    "save_output_as": "value",
                                },
                            ],
                        },
                        i + 5,
                    )

                a, b = await asyncio.gather(job(0), job(1))
                assert a["vars"]["value"] == "0" and b["vars"]["value"] == "1"
                assert a["steps"][0]["output"] != b["steps"][0]["output"]
                assert "output" not in a["steps"][1]
                rt.presence.set_manual_pause(True)
                assert (await call("write_workspace_file", {"rel_path": "paused.txt"}, 7))["blocked"]
                assert not list(path.rglob("paused.txt"))
            refresh = await client.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": token["refresh_token"],
                    "client_id": cid,
                },
            )
            assert refresh.status_code == 200
            rotated = refresh.json()
            assert await rt.oauth_provider.load_access_token(rotated["access_token"])
            revoked = await client.post(
                "/revoke", data={"token": rotated["refresh_token"], "client_id": cid, "client_secret": ""}
            )
            assert revoked.status_code == 200
            assert not await rt.oauth_provider.load_access_token(rotated["access_token"])
            assert not await rt.oauth_provider.load_access_token(token["access_token"])
            assert not await rt.oauth_provider.load_refresh_token(
                type("Client", (), {"client_id": cid}), token["refresh_token"]
            )
            bearer = {**headers, "authorization": "Bearer " + cfg.bearer_token}
            bearer.pop("mcp-session-id", None)
            assert result(await client.post("/mcp", headers=bearer, json=init))["protocolVersion"]
        rt.hud.shutdown()


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    for quick in (False, True):
        with TemporaryDirectory() as td:
            asyncio.run(smoke(Path(td), quick))
            print("SDK integration passed", "quick" if quick else "standard")
