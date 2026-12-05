#!/usr/bin/env python3
"""Read-only Kalshi book. Prints resting orders and positions. Never places, cancels, or sells."""

from __future__ import annotations

import base64
import datetime
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(os.environ.get("KALSHI_ROOT", Path.home() / ".config" / "kalshi"))
CRED = ROOT / "credentials"
HOSTS = {
    "demo": "https://external-api.demo.kalshi.co",
    "prod": "https://external-api.kalshi.com",
}


def say(line: str) -> None:
    print(line, flush=True)


def load_key():
    key_path = CRED / "kalshi.key"
    id_path = CRED / "key_id"
    env_path = CRED / "env"
    if not key_path.is_file() or not id_path.is_file():
        return None
    env = "prod"
    if env_path.is_file():
        env = env_path.read_text().strip().lower() or "prod"
    if env not in HOSTS:
        say(f"BLOCKED: credentials/env must be demo or prod, got {env!r}")
        return None
    pem = key_path.read_bytes()
    key_id = id_path.read_text().strip()
    if not key_id or b"PRIVATE" not in pem:
        say("BLOCKED: credentials/key_id or kalshi.key is empty")
        return None
    return env, key_id, pem


def sign(pem: bytes, text: str) -> str:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = serialization.load_pem_private_key(pem, password=None)
    message = text.encode()
    if isinstance(key, Ed25519PrivateKey):
        signature = key.sign(message)
    else:
        signature = key.sign(
            message,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )
    return base64.b64encode(signature).decode()


def get(env: str, key_id: str, pem: bytes, path: str, query: dict | None = None) -> dict:
    q = f"?{urllib.parse.urlencode(query)}" if query else ""
    stamp = str(int(datetime.datetime.now().timestamp() * 1000))
    signed = f"/trade-api/v2{path}"
    headers = {
        "KALSHI-ACCESS-KEY": key_id,
        "KALSHI-ACCESS-TIMESTAMP": stamp,
        "KALSHI-ACCESS-SIGNATURE": sign(pem, stamp + "GET" + signed),
        "Accept": "application/json",
    }
    req = urllib.request.Request(HOSTS[env] + signed + q, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")[:300]
        raise SystemExit(f"BLOCKED: GET {path} returned {exc.code} {body}") from exc


def main() -> int:
    armed = False
    try:
        armed = bool(json.loads((ROOT / "operator.json").read_text()).get("armed"))
    except (OSError, json.JSONDecodeError):
        pass
    say(f"ARMED {str(armed).lower()}")
    loaded = load_key()
    if loaded is None:
        say("NO KEY — cannot see resting orders or positions")
        say("Put the Ed25519 PEM in credentials/kalshi.key and the key id in credentials/key_id")
        return 0
    env, key_id, pem = loaded
    say(f"ENV {env}")
    balance = get(env, key_id, pem, "/portfolio/balance")
    orders = get(env, key_id, pem, "/portfolio/orders", {"status": "resting", "limit": "100"})
    positions = get(env, key_id, pem, "/portfolio/positions", {"limit": "100"})
    say("BALANCE " + json.dumps(balance, separators=(",", ":")))
    resting = orders.get("orders") or orders.get("order") or []
    if isinstance(resting, dict):
        resting = [resting]
    say(f"RESTING {len(resting)}")
    for order in resting:
        say("ORDER " + json.dumps({
            "order_id": order.get("order_id"),
            "ticker": order.get("ticker"),
            "book_side": order.get("book_side") or order.get("side"),
            "outcome_side": order.get("outcome_side"),
            "remaining": order.get("remaining_count_fp") or order.get("remaining_count"),
            "price": order.get("price_dollars") or order.get("price") or order.get("yes_price_dollars"),
        }, separators=(",", ":")))
    held = positions.get("market_positions") or positions.get("positions") or []
    if isinstance(held, dict):
        held = [held]
    say(f"POSITIONS {len(held)}")
    for pos in held:
        say("POSITION " + json.dumps(pos, separators=(",", ":")))
    say("READ ONLY")
    return 0


if __name__ == "__main__":
    sys.exit(main())
