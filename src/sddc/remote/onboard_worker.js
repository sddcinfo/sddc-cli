// sddc remote-support onboarding Worker.
//
// Runs in the operator's Cloudflare account. Holds the scoped Zero Trust
// credentials SERVER-SIDE (as Worker secrets), so a customer box never carries
// any Cloudflare API credential. A box self-onboards during bootstrap by POSTing
// its service tag + SSH host public key here; the Worker creates (or reuses) that
// box's named tunnel, SSH ingress, Access app gated by the shared connect service
// token, and the DNS records, then returns ONLY that box's per-box tunnel token.
//
// Onboarding grants no access: the returned tunnel token just lets the box run a
// DISABLED connector. A session still needs the local operator to enable support
// (6-digit PIN) and the admin's SSH key. So this endpoint is safe to expose with
// no shared key. It is WRITE-ONCE (an already-registered tag is refused, so a
// token/host-key cannot be hijacked) with ONE exception: a caller that proves
// possession of the recorded host key (Ed25519 signature over a fresh
// timestamp) is the same device and may re-fetch its bundle - that heals a
// half-finished onboard or a lost token on a plain bootstrap re-run, without
// opening an impersonation path. Should be rate-limited at the route.
//
// Bindings (set by `sddc remote onboard-worker deploy`):
//   CF_TOKEN          (secret) scoped token: tunnels + Access + rs-zone DNS + service-tokens
//   ACCOUNT_ID        (var)    Cloudflare account id
//   ZONE_ID           (var)    zone id for the rs suffix
//   CONNECT_TOKEN_ID  (var)    the admin's connect service-token id (policy include)
//   ADMIN_PUBKEY      (var)    the admin's SSH public key (returned to the box)
//   RS_SUFFIX         (var)    e.g. "-rs.sddc.info" (concatenated: <tag>-rs.sddc.info)
//   SSHD_PORT         (var)    loopback support sshd port, e.g. "2222"
//   ALLOWED_TAGS      (var)    OPTIONAL comma-separated tag allowlist; when set,
//                              any other tag is refused (403) before any CF call

const API = "https://api.cloudflare.com/client/v4";

function jsonResponse(obj, status = 200) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { "content-type": "application/json" },
  });
}

async function cf(env, method, path, body) {
  const resp = await fetch(`${API}${path}`, {
    method,
    headers: {
      authorization: `Bearer ${env.CF_TOKEN}`,
      "content-type": "application/json",
    },
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await resp.json().catch(() => ({}));
  if (!data.success) {
    throw new Error(`CF ${method} ${path}: ${JSON.stringify(data.errors || data)}`);
  }
  return data.result;
}

// Valid Dell service tag: short alphanumeric. Keeps the tunnel/host names sane
// and stops anyone stuffing arbitrary content into resource names.
function cleanTag(tag) {
  if (typeof tag !== "string") return null;
  const t = tag.trim().toLowerCase();
  return /^[a-z0-9]{3,32}$/.test(t) ? t : null;
}

async function findTunnel(env, name) {
  const list = await cf(env, "GET", `/accounts/${env.ACCOUNT_ID}/cfd_tunnel?name=${encodeURIComponent(name)}&is_deleted=false`);
  return (list || []).find((t) => t.name === name) || null;
}

async function tunnelToken(env, id) {
  // GET token endpoint returns the token string as `result`.
  return await cf(env, "GET", `/accounts/${env.ACCOUNT_ID}/cfd_tunnel/${id}/token`);
}

async function setIngress(env, id, hostname) {
  await cf(env, "PUT", `/accounts/${env.ACCOUNT_ID}/cfd_tunnel/${id}/configurations`, {
    config: {
      ingress: [
        { hostname, service: `ssh://localhost:${env.SSHD_PORT || "2222"}` },
        { service: "http_status:404" },
      ],
    },
  });
}

async function upsertDns(env, type, name, content, proxied) {
  const list = await cf(env, "GET", `/zones/${env.ZONE_ID}/dns_records?type=${type}&name=${encodeURIComponent(name)}`);
  const rec = { type, name, content, proxied: !!proxied, ttl: 1 };
  if (list && list.length) {
    await cf(env, "PUT", `/zones/${env.ZONE_ID}/dns_records/${list[0].id}`, rec);
  } else {
    await cf(env, "POST", `/zones/${env.ZONE_ID}/dns_records`, rec);
  }
}

function b64ToBytes(b64) {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

// Raw 32-byte Ed25519 key out of an OpenSSH "ssh-ed25519 <b64> ..." line
// (wire format: u32-len "ssh-ed25519", u32-len key bytes).
function ed25519Raw(pubLine) {
  const parts = (pubLine || "").trim().split(/\s+/);
  if (parts[0] !== "ssh-ed25519" || !parts[1]) return null;
  let blob;
  try {
    blob = b64ToBytes(parts[1]);
  } catch {
    return null;
  }
  if (blob.length < 8) return null;
  const view = new DataView(blob.buffer, blob.byteOffset, blob.byteLength);
  const typeLen = view.getUint32(0);
  const keyLenOff = 4 + typeLen;
  if (blob.length < keyLenOff + 4) return null;
  const keyLen = view.getUint32(keyLenOff);
  if (keyLen !== 32 || blob.length < keyLenOff + 4 + keyLen) return null;
  return blob.slice(keyLenOff + 4, keyLenOff + 4 + keyLen);
}

// The box's recorded host pubkey from its `_sddc-host.<host>` TXT (the identity
// record written FIRST at registration, so it survives any partial failure).
async function readHostTxt(env, hostname) {
  const name = `_sddc-host.${hostname}`;
  const list = await cf(env, "GET", `/zones/${env.ZONE_ID}/dns_records?type=TXT&name=${encodeURIComponent(name)}`);
  if (!list || !list.length) return null;
  let content = list[0].content || "";
  try {
    const v = JSON.parse(content);
    if (typeof v === "string") content = v;
  } catch {
    // raw TXT content; fall through to quote-strip
  }
  return content.replace(/^"+|"+$/g, "").trim() || null;
}

// A box's host key may have been recorded under a PRIOR hostname scheme (the
// 2-label `<tag>.rs.sddc.info`, retired 2026-06-12 because *.sddc.info does not
// cover it). The recovery signature is over `<tag>|<ts>` (hostname-independent),
// so an existing box can prove identity against the legacy-recorded key and be
// migrated to the current 1-label hostname. This is what lets a plain
// bootstrap.sh re-run self-heal a legacy box with no manual deregister.
function recoveryCandidateHosts(tag, hostname) {
  return [hostname, `${tag}.rs.sddc.info`];
}

// Same-device proof: the recorded host key (under the current OR a legacy
// hostname) must match the posted one AND the Ed25519 signature over
// `sddc-onboard-recover|<tag>|<ts>` must verify against it, with ts within a
// 5 minute window. Anything less reads as a stranger.
async function verifyRecovery(env, tag, hostname, postedPub, recover) {
  if (!recover || typeof recover.sig !== "string" || !Number.isFinite(recover.ts)) return false;
  if (Math.abs(Date.now() / 1000 - recover.ts) > 300) return false;
  let recorded = null;
  for (const h of recoveryCandidateHosts(tag, hostname)) {
    const found = await readHostTxt(env, h);
    if (found) {
      recorded = found;
      break;
    }
  }
  if (!recorded || recorded !== postedPub.trim()) return false;
  const raw = ed25519Raw(recorded);
  if (!raw) return false;
  try {
    const key = await crypto.subtle.importKey("raw", raw, { name: "Ed25519" }, false, ["verify"]);
    const msg = new TextEncoder().encode(`sddc-onboard-recover|${tag}|${recover.ts}`);
    return await crypto.subtle.verify("Ed25519", key, b64ToBytes(recover.sig), msg);
  } catch {
    return false;
  }
}

async function ensureAccessApp(env, name, hostname) {
  const apps = await cf(env, "GET", `/accounts/${env.ACCOUNT_ID}/access/apps`);
  let app = (apps || []).find((a) => a.domain === hostname);
  if (!app) {
    app = await cf(env, "POST", `/accounts/${env.ACCOUNT_ID}/access/apps`, {
      name,
      domain: hostname,
      type: "self_hosted",
      session_duration: "1h",
      skip_interstitial: true,
      auto_redirect_to_identity: false,
      service_auth_401_redirect: false,
    });
  }
  // Gate it with the shared connect service token (non_identity). Idempotent:
  // skip if a policy with our name already exists.
  const policies = await cf(env, "GET", `/accounts/${env.ACCOUNT_ID}/access/apps/${app.id}/policies`).catch(() => []);
  if (!(policies || []).some((p) => p.name === "admin connect token")) {
    await cf(env, "POST", `/accounts/${env.ACCOUNT_ID}/access/apps/${app.id}/policies`, {
      name: "admin connect token",
      decision: "non_identity",
      precedence: 1,
      include: [{ service_token: { token_id: env.CONNECT_TOKEN_ID } }],
    });
  }
  return app.id;
}

// Optional tag allowlist (ALLOWED_TAGS, comma-separated). Unset = open (the
// current default posture); set = any other tag is refused before any CF call.
function tagAllowed(env, tag) {
  const raw = (env.ALLOWED_TAGS || "").trim();
  if (!raw) return true;
  return raw.split(",").map((s) => s.trim().toLowerCase()).filter(Boolean).includes(tag);
}

// One structured JSON line per onboard attempt so `wrangler tail` doubles as
// the service-side audit trail. Never logs tokens; pubkeys are truncated to
// 16 chars. Logging must never break onboarding.
function logOnboard(request, tag, outcome, extra) {
  try {
    console.log(JSON.stringify({
      ts: new Date().toISOString(),
      event: "onboard",
      tag: tag || null,
      outcome,
      ip: request.headers.get("cf-connecting-ip") || null,
      ...(extra || {}),
    }));
  } catch {
    // best effort only
  }
}

async function handleOnboard(request, env) {
  // Open endpoint (no shared key): onboarding grants no access, so the only
  // input guards are shape checks + write-once below. Rate-limit at the route.
  let payload;
  try {
    payload = await request.json();
  } catch {
    logOnboard(request, null, "error", { reason: "bad_json" });
    return jsonResponse({ error: "bad_json" }, 400);
  }
  const tag = cleanTag(payload.service_tag);
  if (!tag) {
    logOnboard(request, null, "error", { reason: "bad_service_tag" });
    return jsonResponse({ error: "bad_service_tag" }, 400);
  }
  if (!tagAllowed(env, tag)) {
    logOnboard(request, tag, "denied", { reason: "tag_not_allowed" });
    return jsonResponse({ error: "tag_not_allowed" }, 403);
  }
  const hostPubkey = (payload.host_pubkey || "").trim();
  if (!hostPubkey.startsWith("ssh-") && !hostPubkey.startsWith("ecdsa-")) {
    logOnboard(request, tag, "error", { reason: "bad_host_pubkey" });
    return jsonResponse({ error: "bad_host_pubkey" }, 400);
  }
  const pubkey16 = hostPubkey.slice(0, 16);

  // RS_SUFFIX is "-rs.sddc.info": a ONE-label name under sddc.info so the edge's
  // Universal SSL `*.sddc.info` cert covers it (a two-label `<tag>.rs.sddc.info`
  // has no edge cert and TLS fails). Concatenated, NOT dotted.
  const suffix = env.RS_SUFFIX || "-rs.sddc.info";
  const hostname = `${tag}${suffix}`;
  const tname = `sddc-support-${tag}`;
  try {
    // WRITE-ONCE. Never reissue a live tunnel token or overwrite a box's
    // trusted host key on this open endpoint: that would be an impersonation
    // path (anyone guessing a tag could hijack the box). The ONE exception is
    // signed recovery: a caller proving possession of the recorded host key IS
    // the box, so it may re-fetch its bundle (heals a half-finished onboard or
    // a lost token). Otherwise an already-registered tag is refused; releasing
    // a tag for a rebuilt device is an explicit operator action (deregister).
    const existing = await findTunnel(env, tname);
    if (existing) {
      if (await verifyRecovery(env, tag, hostname, hostPubkey, payload.recover)) {
        // Re-ensure every resource (idempotent) so a partial first attempt
        // heals, then hand the same device its bundle again.
        await setIngress(env, existing.id, hostname);
        await upsertDns(env, "CNAME", hostname, `${existing.id}.cfargotunnel.com`, true);
        await upsertDns(env, "TXT", `_sddc-host.${hostname}`, JSON.stringify(hostPubkey), false);
        await ensureAccessApp(env, `sddc-remote-${tag}`, hostname);
        const token = await tunnelToken(env, existing.id);
        logOnboard(request, tag, "recovered", { pubkey16 });
        return jsonResponse({
          ok: true,
          recovered: true,
          hostname,
          tunnel_id: existing.id,
          tunnel_token: token,
          admin_pubkey: env.ADMIN_PUBKEY,
        });
      }
      logOnboard(request, tag, "conflict", { pubkey16 });
      return jsonResponse({ error: "already_registered", hostname }, 409);
    }
    // Fresh registration. The TXT identity record goes FIRST: every later step
    // is idempotent or recoverable against it, so a failure anywhere below
    // leaves a state a plain bootstrap re-run can heal (retry or recovery).
    await upsertDns(env, "TXT", `_sddc-host.${hostname}`, JSON.stringify(hostPubkey), false);
    const created = await cf(env, "POST", `/accounts/${env.ACCOUNT_ID}/cfd_tunnel`, {
      name: tname,
      config_src: "cloudflare",
    });
    const tunnelId = created.id;
    await setIngress(env, tunnelId, hostname);
    await upsertDns(env, "CNAME", hostname, `${tunnelId}.cfargotunnel.com`, true);
    await ensureAccessApp(env, `sddc-remote-${tag}`, hostname);
    const token = await tunnelToken(env, tunnelId);
    logOnboard(request, tag, "created", { pubkey16 });
    return jsonResponse({
      ok: true,
      hostname,
      tunnel_id: tunnelId,
      tunnel_token: token,
      admin_pubkey: env.ADMIN_PUBKEY,
    });
  } catch (e) {
    logOnboard(request, tag, "error", { detail: String(e).slice(0, 160) });
    return jsonResponse({ error: "onboard_failed", detail: String(e).slice(0, 300) }, 502);
  }
}

// Drift probe for bootstrap: is this tag still registered? Definitive answers
// only - any CF error surfaces as a non-200 so the box never wipes local state
// on a guess.
async function handleCheck(url, env) {
  const tag = cleanTag(url.searchParams.get("tag"));
  if (!tag) return jsonResponse({ error: "bad_service_tag" }, 400);
  try {
    const t = await findTunnel(env, `sddc-support-${tag}`);
    return jsonResponse({ registered: !!t });
  } catch (e) {
    return jsonResponse({ error: "check_failed", detail: String(e).slice(0, 200) }, 502);
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/healthz") {
      return jsonResponse({ ok: true, service: "sddc-onboard" });
    }
    if (request.method === "GET" && url.pathname === "/check") {
      return handleCheck(url, env);
    }
    if (request.method === "POST" && url.pathname === "/onboard") {
      return handleOnboard(request, env);
    }
    return jsonResponse({ error: "not_found" }, 404);
  },
};
