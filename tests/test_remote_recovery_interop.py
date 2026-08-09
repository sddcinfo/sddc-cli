"""Cross-validates the signed-recovery handshake end to end.

The box signs with `cryptography` (Python); the onboarding Worker verifies with
WebCrypto Ed25519 (JS). A unit test on either side alone cannot catch a
mismatch in the SSH-wire pubkey parsing or the canonical message string, so
this test runs the Worker's EXACT verification code under node against a real
signature produced by the box-side signer. Skips when node is unavailable.
"""

from __future__ import annotations

import base64
import json
import shutil
import subprocess

import pytest

from sddc.remote import paths

# Mirrors onboard_worker.js verbatim: b64ToBytes + ed25519Raw + the verify call.
_NODE_VERIFY = r"""
const fs = require("fs");
const input = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));

function b64ToBytes(b64) {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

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

(async () => {
  const raw = ed25519Raw(input.pub_line);
  if (!raw) { console.log("PARSE_FAIL"); return; }
  const key = await crypto.subtle.importKey("raw", raw, { name: "Ed25519" }, false, ["verify"]);
  const msg = new TextEncoder().encode(`sddc-onboard-recover|${input.tag}|${input.ts}`);
  const ok = await crypto.subtle.verify("Ed25519", key, b64ToBytes(input.sig), msg);
  console.log(ok ? "VERIFY_OK" : "VERIFY_FAIL");
  const bad = await crypto.subtle.verify(
    "Ed25519", key, b64ToBytes(input.sig),
    new TextEncoder().encode(`sddc-onboard-recover|${input.tag}|${input.ts + 1}`));
  console.log(bad ? "TAMPER_ACCEPTED" : "TAMPER_REJECTED");
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_recovery_signature_verifies_under_worker_logic(tmp_path, monkeypatch):
    pytest.importorskip("cryptography")
    from sddc.commands import remote as rcmd

    ssh = tmp_path / "ssh"
    ssh.mkdir()
    monkeypatch.setattr(paths, "SSH_RS_DIR", ssh)
    monkeypatch.setattr(paths, "HOST_KEY", ssh / "host_key")
    subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-f", str(paths.HOST_KEY), "-N", "", "-C", "interop"],
        check=True,
        capture_output=True,
    )
    rec = rcmd._sign_recovery("abc123")
    assert rec is not None
    # sanity: the signature is a raw 64-byte Ed25519 signature
    assert len(base64.b64decode(rec["sig"])) == 64

    payload = tmp_path / "payload.json"
    payload.write_text(
        json.dumps(
            {
                "pub_line": (ssh / "host_key.pub").read_text().strip(),
                "tag": "abc123",
                "ts": rec["ts"],
                "sig": rec["sig"],
            }
        )
    )
    script = tmp_path / "verify.js"
    script.write_text(_NODE_VERIFY)
    out = subprocess.run(["node", str(script), str(payload)], check=True, capture_output=True, text=True).stdout
    assert "VERIFY_OK" in out, out
    assert "TAMPER_REJECTED" in out, out
