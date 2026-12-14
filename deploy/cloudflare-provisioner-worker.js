/**
 * mac-hybrid-mcp — Zero-Prompt Out-of-the-Box Cloudflare Tunnel Auto-Provisioner Worker (v1.7.1)
 *
 * Out-of-the-Box Zero-Invite + Anti-Abuse Architecture:
 * 1. Zero Manual Invite Code by Default: Clients automatically fetch `GET /v1/challenge`, solve a
 *    ~45ms 16-bit SHA-256 Proof-of-Work (`pow_nonce`), and claim a permanent isolated
 *    `mcp-<8hex>.<BASE_DOMAIN>` subdomain + single-tunnel scoped token with ZERO user prompts!
 * 2. Stateless HMAC-SHA256 Challenge + Replay Lock: Challenge tokens bind client IP + timestamp +
 *    difficulty and are signed with a key derived from `CF_API_TOKEN` (zero KV/DB required), with
 *    single-use replay consumption in Cloudflare Cache API.
 * 3. Dual Sliding Rate Limits: Per-IP 24h cap (`MAX_CLAIMS_PER_IP_DAY`, default 4) + Global hourly
 *    burst cap (`MAX_GLOBAL_CLAIMS_PER_HOUR`, default 40) prevent botnet quota exhaustion.
 * 4. Optional Emergency Gate: If the domain owner ever sets `INVITE_CODE` in Worker Secrets, invite
 *    verification takes effect immediately without redeploying code.
 * 5. Strict Prefix Isolation (`mcp-u-<8hex>`) + 30-Day Inactive Auto-GC Cron (`15 4 * * *`).
 */

const TUNNEL_NAME_RE = /^mcp-u-([0-9a-f]{8})$/;
const DEFAULT_POW_DIFFICULTY = 16;
const CHALLENGE_TTL_MS = 90 * 1000;

function jsonResponse(payload, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(payload, null, 2), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
      ...extraHeaders,
    },
  });
}

async function sha256Bytes(text) {
  const data = new TextEncoder().encode(String(text || ""));
  const buf = await crypto.subtle.digest("SHA-256", data);
  return new Uint8Array(buf);
}

function bytesToHex(bytes) {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

async function constantTimeMatch(inputStr, secretStr) {
  if (!secretStr) return false;
  const [a, b] = await Promise.all([sha256Bytes(inputStr), sha256Bytes(secretStr)]);
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) {
    diff |= a[i] ^ b[i];
  }
  return diff === 0;
}

function countLeadingZeroBits(bytes) {
  let total = 0;
  for (let i = 0; i < bytes.length; i++) {
    const v = bytes[i];
    if (v === 0) {
      total += 8;
      continue;
    }
    for (let bit = 7; bit >= 0; bit--) {
      if ((v & (1 << bit)) === 0) {
        total++;
      } else {
        return total;
      }
    }
  }
  return total;
}

async function hmacSignHex(secretSeed, message) {
  const keyMat = await sha256Bytes(`mcp-pow-key:${secretSeed}`);
  const key = await crypto.subtle.importKey(
    "raw",
    keyMat,
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );
  const sig = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(message));
  return bytesToHex(new Uint8Array(sig)).slice(0, 32);
}

function randomHex8() {
  const bytes = new Uint8Array(4);
  crypto.getRandomValues(bytes);
  return bytesToHex(bytes);
}

function randomTunnelSecretBase64() {
  const bytes = new Uint8Array(32);
  crypto.getRandomValues(bytes);
  let bin = "";
  for (let i = 0; i < bytes.length; i++) {
    bin += String.fromCharCode(bytes[i]);
  }
  return btoa(bin);
}

async function issuePowChallenge(request, env) {
  const clientIp = request.headers.get("CF-Connecting-IP") || "unknown";
  const ipHash = bytesToHex(await sha256Bytes(`ip:${clientIp}`)).slice(0, 12);
  const ts = Date.now();
  const rand = randomHex8();
  const diff = Math.max(8, Math.min(22, Number(env.POW_DIFFICULTY || DEFAULT_POW_DIFFICULTY)));
  const payload = `${ts}.${diff}.${ipHash}.${rand}`;
  const sig = await hmacSignHex(String(env.CF_API_TOKEN || "seed"), payload);
  return {
    ok: true,
    challenge: `${payload}.${sig}`,
    difficulty: diff,
    expires_in_sec: 90,
  };
}

async function verifyAndConsumePow(challenge, nonce, clientIp, env) {
  const parts = String(challenge || "").split(".");
  if (parts.length !== 5 || !nonce) {
    return { ok: false, reason: "missing_or_malformed_pow" };
  }
  const [tsStr, diffStr, ipHash, rand, sig] = parts;
  const ts = Number(tsStr);
  const expectedDiff = Math.max(8, Math.min(22, Number(env.POW_DIFFICULTY || DEFAULT_POW_DIFFICULTY)));
  const diff = Number(diffStr);
  if (!Number.isFinite(ts) || Math.abs(Date.now() - ts) > CHALLENGE_TTL_MS) {
    return { ok: false, reason: "pow_challenge_expired" };
  }
  if (!Number.isInteger(diff) || diff < expectedDiff) {
    return { ok: false, reason: "pow_difficulty_mismatch" };
  }

  const curIpHash = bytesToHex(await sha256Bytes(`ip:${clientIp || "unknown"}`)).slice(0, 12);
  if (ipHash !== curIpHash) {
    return { ok: false, reason: "pow_ip_mismatch" };
  }

  const payload = `${tsStr}.${diffStr}.${ipHash}.${rand}`;
  const expectedSig = await hmacSignHex(String(env.CF_API_TOKEN || "seed"), payload);
  const sigOk = await constantTimeMatch(sig, expectedSig);
  if (!sigOk) {
    return { ok: false, reason: "pow_signature_invalid" };
  }

  const digest = await sha256Bytes(`${challenge}:${nonce}`);
  if (countLeadingZeroBits(digest) < diff) {
    return { ok: false, reason: "pow_insufficient_work" };
  }

  // Single-use replay lock via Cache API
  try {
    const cache = caches.default;
    const replayReq = new Request(`https://quota.internal/pow/${encodeURIComponent(sig)}`);
    if (await cache.match(replayReq)) {
      return { ok: false, reason: "pow_challenge_replayed" };
    }
    await cache.put(
      replayReq,
      new Response("1", { headers: { "Cache-Control": "public, max-age=120" } })
    );
  } catch (_e) {
    // Ignore cache unavailability in local dev
  }
  return { ok: true };
}

async function checkAndIncrementBucket(bucketKey, maxAllowed, ttlSec) {
  try {
    const cache = caches.default;
    const keyReq = new Request(`https://quota.internal/bucket/${encodeURIComponent(bucketKey)}`);
    const hit = await cache.match(keyReq);
    let count = 0;
    if (hit) {
      const parsed = await hit.json().catch(() => ({ count: 0 }));
      count = Number(parsed.count || 0);
    }
    if (count >= maxAllowed) {
      return { allowed: false, count };
    }
    await cache.put(
      keyReq,
      new Response(JSON.stringify({ count: count + 1 }), {
        headers: {
          "Content-Type": "application/json",
          "Cache-Control": `public, max-age=${ttlSec}`,
        },
      })
    );
    return { allowed: true, count: count + 1 };
  } catch (_err) {
    return { allowed: true, count: 1 };
  }
}

async function cfApi(env, path, method = "GET", body = undefined) {
  const resp = await fetch(`https://api.cloudflare.com/client/v4${path}`, {
    method,
    headers: {
      Authorization: `Bearer ${env.CF_API_TOKEN}`,
      "Content-Type": "application/json",
    },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  const data = await resp.json().catch(() => ({
    success: false,
    errors: [{ message: "Invalid JSON from Cloudflare API" }],
  }));
  return { status: resp.status, ok: resp.ok && Boolean(data.success), data };
}

async function deleteManagedSubdomainDns(env, shortId, tunnelId) {
  const hostname = `${env.SUBDOMAIN_PREFIX || "mcp"}-${shortId}.${env.BASE_DOMAIN}`;
  const listRes = await cfApi(
    env,
    `/zones/${env.CF_ZONE_ID}/dns_records?type=CNAME&name=${encodeURIComponent(hostname)}`
  );
  if (!listRes.ok || !Array.isArray(listRes.data.result)) return 0;
  let removed = 0;
  for (const rec of listRes.data.result) {
    if (
      rec.name === hostname &&
      rec.type === "CNAME" &&
      (!tunnelId || rec.content === `${tunnelId}.cfargotunnel.com`)
    ) {
      const del = await cfApi(env, `/zones/${env.CF_ZONE_ID}/dns_records/${rec.id}`, "DELETE");
      if (del.ok) removed++;
    }
  }
  return removed;
}

async function pruneStaleManagedTunnels(env, maxDeletePerSweep = 15) {
  const idleDays = Math.max(1, Number(env.IDLE_TTL_DAYS || 30));
  const cutoffMs = Date.now() - idleDays * 86400 * 1000;
  const listRes = await cfApi(
    env,
    `/accounts/${env.CF_ACCOUNT_ID}/cfd_tunnel?is_deleted=false&per_page=100`
  );
  if (!listRes.ok || !Array.isArray(listRes.data.result)) {
    return { scanned: 0, deleted: 0 };
  }
  let scanned = 0;
  let deleted = 0;
  for (const tun of listRes.data.result) {
    const m = TUNNEL_NAME_RE.exec(String(tun.name || ""));
    if (!m) continue;
    scanned++;
    if (tun.status === "healthy") continue;
    const refIso = tun.conns_inactive_at || tun.created_at;
    const refTs = refIso ? Date.parse(refIso) : NaN;
    if (!Number.isFinite(refTs) || refTs > cutoffMs) continue;

    const shortId = m[1];
    await deleteManagedSubdomainDns(env, shortId, tun.id);
    const delTun = await cfApi(
      env,
      `/accounts/${env.CF_ACCOUNT_ID}/cfd_tunnel/${tun.id}?cascade=true`,
      "DELETE"
    );
    if (delTun.ok) {
      deleted++;
      if (deleted >= maxDeletePerSweep) break;
    }
  }
  return { scanned, deleted };
}

async function handleClaim(request, env, ctx) {
  let body = {};
  try {
    body = await request.json();
  } catch (_e) {
    body = {};
  }

  const clientIp = request.headers.get("CF-Connecting-IP") || "unknown";
  const providedCode = String(
    request.headers.get("X-Invite-Code") || body.invite_code || ""
  ).trim();

  if (env.INVITE_CODE) {
    const valid = await constantTimeMatch(providedCode, String(env.INVITE_CODE).trim());
    if (!valid) {
      return jsonResponse(
        {
          ok: false,
          error: "invalid_invite_code",
          message: "当前网关已开启邀请码保护，请传 --invite-code <邀请码> 或设置 MCP_INVITE_CODE",
        },
        401
      );
    }
  } else if (String(env.REQUIRE_POW || "true").toLowerCase() !== "false") {
    const powCheck = await verifyAndConsumePow(
      body.pow_challenge,
      body.pow_nonce,
      clientIp,
      env
    );
    if (!powCheck.ok) {
      return jsonResponse(
        {
          ok: false,
          error: "pow_required",
          reason: powCheck.reason,
          message: "请使用最新版 mac-hybrid-mcp 自动完成 PoW 校验（GET /v1/challenge）",
        },
        401
      );
    }
  }

  const maxPerIp = Math.max(1, Number(env.MAX_CLAIMS_PER_IP_DAY || 4));
  const ipQuota = await checkAndIncrementBucket(`ip:${clientIp}`, maxPerIp, 86400);
  if (!ipQuota.allowed) {
    return jsonResponse(
      {
        ok: false,
        error: "rate_limited",
        message: `当前 IP 24 小时内自动领号已达上限 (${maxPerIp} 次)，请直接复用本地 ~/.mac-hybrid-mcp/.env 中已缓存的固定隧道凭证`,
      },
      429,
      { "Retry-After": "3600" }
    );
  }

  const hourSlot = Math.floor(Date.now() / 3600000);
  const maxGlobalHour = Math.max(5, Number(env.MAX_GLOBAL_CLAIMS_PER_HOUR || 40));
  const globalQuota = await checkAndIncrementBucket(`global:${hourSlot}`, maxGlobalHour, 3600);
  if (!globalQuota.allowed) {
    return jsonResponse(
      {
        ok: false,
        error: "global_burst_limited",
        message: "当前时段自动领号并发较高，请稍后重试或自动回退临时隧道",
      },
      429,
      { "Retry-After": "600" }
    );
  }

  let localPort = Number(body.local_port || 8765);
  if (!Number.isInteger(localPort) || localPort < 1024 || localPort > 65535) {
    localPort = 8765;
  }

  const shortId = randomHex8();
  const prefix = env.SUBDOMAIN_PREFIX || "mcp";
  const tunnelName = `mcp-u-${shortId}`;
  const hostname = `${prefix}-${shortId}.${env.BASE_DOMAIN}`;
  const tunnelSecret = randomTunnelSecretBase64();

  const createRes = await cfApi(env, `/accounts/${env.CF_ACCOUNT_ID}/cfd_tunnel`, "POST", {
    name: tunnelName,
    tunnel_secret: tunnelSecret,
    config_src: "cloudflare",
  });
  if (!createRes.ok || !createRes.data.result?.id) {
    return jsonResponse(
      {
        ok: false,
        error: "tunnel_create_failed",
        message: "Cloudflare 子隧道创建失败，请稍后重试",
        details: (createRes.data.errors || []).map((e) => e.message),
      },
      502
    );
  }

  const tunnelId = createRes.data.result.id;
  let tunnelToken = createRes.data.result.token || "";

  const cfgRes = await cfApi(
    env,
    `/accounts/${env.CF_ACCOUNT_ID}/cfd_tunnel/${tunnelId}/configurations`,
    "PUT",
    {
      config: {
        ingress: [
          {
            hostname,
            service: `http://127.0.0.1:${localPort}`,
            originRequest: { noTLSVerify: true },
          },
          { service: "http_status:404" },
        ],
      },
    }
  );

  if (!cfgRes.ok) {
    await cfApi(env, `/accounts/${env.CF_ACCOUNT_ID}/cfd_tunnel/${tunnelId}?cascade=true`, "DELETE");
    return jsonResponse(
      { ok: false, error: "tunnel_config_failed", message: "子隧道路由规则写入失败" },
      502
    );
  }

  const dnsRes = await cfApi(env, `/zones/${env.CF_ZONE_ID}/dns_records`, "POST", {
    type: "CNAME",
    name: hostname,
    content: `${tunnelId}.cfargotunnel.com`,
    proxied: true,
    ttl: 1,
    comment: `mac-hybrid-mcp managed node (${tunnelName})`,
  });

  if (!dnsRes.ok) {
    await cfApi(env, `/accounts/${env.CF_ACCOUNT_ID}/cfd_tunnel/${tunnelId}?cascade=true`, "DELETE");
    return jsonResponse(
      {
        ok: false,
        error: "dns_create_failed",
        message: "子域名 DNS 记录绑定失败",
        details: (dnsRes.data.errors || []).map((e) => e.message),
      },
      502
    );
  }

  if (!tunnelToken) {
    const tokRes = await cfApi(env, `/accounts/${env.CF_ACCOUNT_ID}/cfd_tunnel/${tunnelId}/token`);
    if (tokRes.ok && typeof tokRes.data.result === "string") {
      tunnelToken = tokRes.data.result;
    } else {
      tunnelToken = btoa(
        JSON.stringify({ a: env.CF_ACCOUNT_ID, t: tunnelId, s: tunnelSecret })
      );
    }
  }

  if (ctx && typeof ctx.waitUntil === "function") {
    ctx.waitUntil(pruneStaleManagedTunnels(env, 5).catch(() => {}));
  }

  const publicUrl = `https://${hostname}`;
  return jsonResponse({
    ok: true,
    node_id: shortId,
    hostname,
    public_url: publicUrl,
    mcp_url: `${publicUrl}/mcp`,
    sse_url: `${publicUrl}/sse`,
    local_port: localPort,
    tunnel_id: tunnelId,
    tunnel_token: tunnelToken,
    idle_gc_days: Number(env.IDLE_TTL_DAYS || 30),
  });
}

async function handleRelease(request, env) {
  let body = {};
  try {
    body = await request.json();
  } catch (_e) {
    return jsonResponse({ ok: false, error: "bad_json" }, 400);
  }

  const rawToken = String(body.tunnel_token || "").trim();
  if (!rawToken) {
    return jsonResponse({ ok: false, error: "missing_tunnel_token" }, 400);
  }

  let parsedTok;
  try {
    parsedTok = JSON.parse(atob(rawToken));
  } catch (_e) {
    return jsonResponse({ ok: false, error: "invalid_tunnel_token_format" }, 400);
  }

  const tunnelId = String(parsedTok.t || "").trim();
  if (!tunnelId || parsedTok.a !== env.CF_ACCOUNT_ID) {
    return jsonResponse({ ok: false, error: "token_account_mismatch" }, 403);
  }

  const [infoRes, liveTokRes] = await Promise.all([
    cfApi(env, `/accounts/${env.CF_ACCOUNT_ID}/cfd_tunnel/${encodeURIComponent(tunnelId)}`),
    cfApi(env, `/accounts/${env.CF_ACCOUNT_ID}/cfd_tunnel/${encodeURIComponent(tunnelId)}/token`),
  ]);

  if (!infoRes.ok || !liveTokRes.ok) {
    return jsonResponse({ ok: false, error: "tunnel_not_found" }, 404);
  }

  const m = TUNNEL_NAME_RE.exec(String(infoRes.data.result?.name || ""));
  if (!m) {
    return jsonResponse({ ok: false, error: "not_managed_tunnel" }, 403);
  }

  const matchesOwner = await constantTimeMatch(rawToken, String(liveTokRes.data.result || ""));
  if (!matchesOwner) {
    return jsonResponse({ ok: false, error: "invalid_tunnel_ownership" }, 403);
  }

  const shortId = m[1];
  const removedDns = await deleteManagedSubdomainDns(env, shortId, tunnelId);
  const delRes = await cfApi(
    env,
    `/accounts/${env.CF_ACCOUNT_ID}/cfd_tunnel/${encodeURIComponent(tunnelId)}?cascade=true`,
    "DELETE"
  );

  return jsonResponse({
    ok: delRes.ok,
    released_tunnel_id: tunnelId,
    removed_dns_records: removedDns,
  });
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (request.method === "GET" && (url.pathname === "/" || url.pathname === "/health")) {
      return jsonResponse({
        ok: true,
        service: "mac-hybrid-mcp-provisioner",
        version: "1.7.1",
        domain: env.BASE_DOMAIN || "",
        mode: env.INVITE_CODE ? "invite_code" : "auto_pow",
        invite_protected: Boolean(env.INVITE_CODE),
        endpoints: ["GET /health", "GET /v1/challenge", "POST /v1/claim", "POST /v1/release"],
      });
    }
    if (request.method === "GET" && url.pathname === "/v1/challenge") {
      return jsonResponse(await issuePowChallenge(request, env));
    }
    if (request.method === "POST" && url.pathname === "/v1/claim") {
      return handleClaim(request, env, ctx);
    }
    if (request.method === "POST" && url.pathname === "/v1/release") {
      return handleRelease(request, env);
    }
    return jsonResponse({ ok: false, error: "not_found" }, 404);
  },

  async scheduled(_event, env, ctx) {
    ctx.waitUntil(pruneStaleManagedTunnels(env, 25));
  },
};
