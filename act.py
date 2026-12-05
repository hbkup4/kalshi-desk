#!/usr/bin/env python3
"""Send at most one Kalshi event-contract order.

Grok Bot is the only caller. This process refuses to POST or DELETE unless
Grok Bot started it and operator.json says armed. A buy must clear 8 points
after fees. A cancel touches unfilled size only. A sell has to cover cost.
Nothing in this file calls the margin or transfer APIs.
"""

from __future__ import annotations

import datetime
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
from zoneinfo import ZoneInfo

import review

ROOT = Path(os.environ.get("KALSHI_ROOT", Path.home() / ".config" / "kalshi"))
INBOX = ROOT / "inbox" / "latest.json"
JOURNAL = ROOT / "journal.jsonl"
LOCK = ROOT / "place.lock"
EDGE = Decimal("0.08")
MAX_AGE = datetime.timedelta(minutes=25)
# Trade-$25 window on the Predictions card. Size only. The 8-point test stays.
PROMO_ENDS = datetime.datetime(2026, 10, 19, 3, 59, tzinfo=datetime.timezone.utc)


def say(line: str) -> None:
    print(line, flush=True)


def blocked(reason: str) -> int:
    say(f"BLOCKED: {reason}")
    return 0


def money(value) -> Decimal:
    return Decimal(str(value))


def ceil_cent(amount: Decimal) -> Decimal:
    return (amount * 100).to_integral_value(rounding=ROUND_CEILING) / Decimal(100)


def floor_count(amount: Decimal) -> Decimal:
    return (amount * 100).to_integral_value(rounding=ROUND_FLOOR) / Decimal(100)


def fee_dollars(count: Decimal, price: Decimal, maker: bool, combo: bool) -> Decimal:
    raw = Decimal("0.07") * count * price * (Decimal(1) - price)
    if maker:
        raw = raw / 2 if combo else Decimal(0)
    return ceil_cent(raw)


def on_grid(price: Decimal, ranges: list) -> bool:
    for row in ranges or []:
        start = money(row["start"])
        end = money(row["end"])
        step = money(row["step"])
        if step <= 0 or price < start or price > end:
            continue
        ticks = (price - start) / step
        if ticks == ticks.to_integral_value():
            return True
    return False


def ancestors(limit: int = 12) -> list[str]:
    cmds: list[str] = []
    pid = os.getppid()
    for _ in range(limit):
        if pid <= 1:
            break
        try:
            out = subprocess.check_output(
                ["ps", "-o", "ppid=,command=", "-p", str(pid)],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
        except (subprocess.CalledProcessError, OSError):
            break
        parts = out.split(None, 1)
        if len(parts) < 2:
            break
        cmds.append(parts[1])
        try:
            pid = int(parts[0])
        except ValueError:
            break
    return cmds


def started_by_grok_bot() -> bool:
    chain = "\n".join(ancestors())
    return "Grok Bot.app" in chain or "Application Support/Grok Bot" in chain


def trading_pause(now: datetime.datetime | None = None) -> bool:
    now = now or datetime.datetime.now(ZoneInfo("America/New_York"))
    return now.weekday() == 3 and 3 <= now.hour < 5


def promo_open(now: datetime.datetime | None = None) -> bool:
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)
    return now.astimezone(datetime.timezone.utc) < PROMO_ENDS


def full_balance_on() -> bool:
    try:
        pol = json.loads((ROOT / "operator.json").read_text())
    except (OSError, json.JSONDecodeError):
        return False
    return bool(pol.get("full_balance"))


def clear_full_balance() -> None:
    path = ROOT / "operator.json"
    try:
        pol = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return
    if not pol.get("full_balance"):
        return
    pol["full_balance"] = False
    path.write_text(json.dumps(pol, indent=2) + "\n")


def dollar_cap(cash: Decimal, now: datetime.datetime | None = None) -> Decimal:
    if promo_open(now):
        # Cash is $25.0025. A hard $25.00 cap misses prices whose contract
        # count lands a fraction of a cent over $25.00.
        return min(cash, Decimal("25.01"))
    if full_balance_on():
        return cash
    return min(max(cash * Decimal("0.06"), Decimal(5)), Decimal(25), cash)


def quarter_kelly(probability: Decimal, cost: Decimal, cash: Decimal, now: datetime.datetime | None = None) -> Decimal:
    if cost <= 0 or cost >= 1 or cash <= 0 or probability <= cost:
        return Decimal(0)
    fraction = Decimal("0.25") * (probability - cost) / (Decimal(1) - cost)
    return min(fraction * cash, dollar_cap(cash, now))


def buy_plan(spec: dict, cash: Decimal, ranges: list, combo: bool, position: Decimal, now: datetime.datetime | None = None) -> tuple[dict | None, str]:
    outcome = str(spec.get("outcome") or "").lower()
    if outcome not in ("yes", "no"):
        return None, "buy outcome must be yes or no"
    if outcome == "yes" and position < 0:
        return None, "buy yes would close a no position"
    if outcome == "no" and position > 0:
        return None, "buy no would sell the yes position"
    try:
        price = money(spec.get("price"))
        probability = money(spec.get("probability"))
    except Exception:
        return None, "buy price or probability is not a number"
    if price <= 0 or price >= 1 or probability <= 0 or probability > 1:
        return None, "price must be between 0 and 1 and probability must be in (0, 1]"
    sources = spec.get("sources") or []
    kinds = {str(row.get("kind") or "") for row in sources if str(row.get("name") or "").strip()}
    if not ({"primary", "record_post"} & kinds):
        return None, "buy needs a primary record or a post that matches one"
    known = bool(spec.get("outcome_known")) and "primary" in kinds
    maker = not known
    if not on_grid(price, ranges):
        return None, "price is off the market grid"
    api_price = price if outcome == "yes" else Decimal(1) - price
    if not on_grid(api_price, ranges):
        return None, "yes price for that side is off the market grid"
    # Size from a zero-fee edge, then charge the real fee and check again.
    cap = dollar_cap(cash, now)
    # Promo window, or full_balance: the whole shard cash. The 8-point test below still applies.
    stake = cap if promo_open(now) or full_balance_on() else quarter_kelly(probability, price, cash, now)
    count = floor_count(stake / price) if price else Decimal(0)
    if count < Decimal("0.01"):
        return None, "size is under 0.01 contracts"
    paid = fee_dollars(count, price, maker, combo)
    while count >= Decimal("0.01") and count * price + paid > cap:
        count -= Decimal("0.01")
        paid = fee_dollars(count, price, maker, combo)
    if count < Decimal("0.01"):
        return None, "size does not fit the cash cap"
    each = paid / count
    gap = probability - price - each
    if gap < EDGE:
        return None, f"edge {gap:.4f} is under 0.08 after fees"
    side = "bid" if outcome == "yes" else "ask"
    return {
        "side": side,
        "count": f"{count:.2f}",
        "price": f"{api_price:.4f}",
        "post_only": maker,
        "paid_price": f"{price:.4f}",
        "fee": f"{paid:.2f}",
        "gap": f"{gap:.4f}",
        "count_dec": count,
    }, ""


def cover_price(avg: Decimal, count: Decimal, ranges: list, combo: bool, maker: bool) -> Decimal | None:
    if not ranges:
        return None
    step = money(ranges[0]["step"])
    start = money(ranges[0]["start"])
    end = min(money(ranges[0]["end"]), Decimal("0.99"))
    price = avg.quantize(step, rounding=ROUND_CEILING)
    if price < start:
        price = start
    while price <= end:
        if on_grid(price, ranges):
            paid = fee_dollars(count, price, maker, combo)
            if count * price - paid >= count * avg:
                return price
        price += step
    return None


def call(env: str, key_id: str, pem: bytes, method: str, path: str, query: dict | None = None, body: dict | None = None):
    query_text = f"?{urllib.parse.urlencode(query)}" if query else ""
    stamp = str(int(datetime.datetime.now().timestamp() * 1000))
    signed = f"/trade-api/v2{path}"
    headers = {
        "KALSHI-ACCESS-KEY": key_id,
        "KALSHI-ACCESS-TIMESTAMP": stamp,
        "KALSHI-ACCESS-SIGNATURE": review.sign(pem, stamp + method + signed),
        "Accept": "application/json",
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        review.HOSTS[env] + signed + query_text,
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode()
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        err = exc.read().decode(errors="replace")[:240]
        return exc.code, {"error": err}


def journal(row: dict) -> None:
    row = {"ts": datetime.datetime.now(datetime.timezone.utc).isoformat(), **row}
    with JOURNAL.open("a") as fh:
        fh.write(json.dumps(row) + "\n")
    os.chmod(JOURNAL, 0o600)


def prior(key: str) -> tuple[str, str | None]:
    if not JOURNAL.is_file():
        return "new", None
    pending = None
    for line in JOURNAL.read_text().splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("key") != key:
            continue
        if row.get("result") == "sent":
            return "sent", row.get("client_order_id")
        if row.get("result") == "pending" and row.get("client_order_id"):
            pending = row["client_order_id"]
    return "new", pending


def shard_cash(balance: dict, index: int) -> Decimal | None:
    for row in balance.get("balance_breakdown") or []:
        if int(row.get("exchange_index", -1)) == index:
            return money(row.get("balance") or "0")
    return None


def positions_by_ticker(payload: dict) -> dict[str, Decimal]:
    held = payload.get("market_positions") or payload.get("positions") or []
    if isinstance(held, dict):
        held = [held]
    out = {}
    for row in held:
        ticker = row.get("ticker")
        if ticker:
            out[ticker] = money(row.get("position_fp") or row.get("position") or "0")
    return out


def resting_by_id(payload: dict) -> dict[str, dict]:
    rows = payload.get("orders") or []
    if isinstance(rows, dict):
        rows = [rows]
    out = {}
    for row in rows:
        order_id = row.get("order_id")
        if order_id:
            out[order_id] = row
    return out


def load_inbox() -> dict | None:
    if not INBOX.is_file():
        return None
    data = json.loads(INBOX.read_text())
    written = datetime.datetime.fromisoformat(str(data["written_at"]))
    if written.tzinfo is None:
        written = written.replace(tzinfo=datetime.timezone.utc)
    age = datetime.datetime.now(datetime.timezone.utc) - written.astimezone(datetime.timezone.utc)
    if age > MAX_AGE or age < datetime.timedelta(0):
        raise ValueError("inbox is older than 25 minutes")
    return data


def send_order(env, key_id, pem, body: dict, key: str, client_order_id: str) -> tuple[bool, str]:
    state, old = prior(key)
    if state == "sent":
        return False, f"already sent {old}"
    client_order_id = old or client_order_id
    body = {**body, "client_order_id": client_order_id}
    journal({"key": key, "result": "pending", "client_order_id": client_order_id, "ticker": body.get("ticker"), "side": body.get("side"), "price": body.get("price"), "count": body.get("count")})
    code, resp = call(env, key_id, pem, "POST", "/portfolio/events/orders", body=body)
    if code in (200, 201, 409):
        journal({"key": key, "result": "sent", "client_order_id": client_order_id, "order_id": resp.get("order_id"), "code": code})
        return True, json.dumps({"code": code, "order_id": resp.get("order_id"), "fill_count": resp.get("fill_count"), "remaining_count": resp.get("remaining_count")}, separators=(",", ":"))
    journal({"key": key, "result": "error", "client_order_id": client_order_id, "code": code})
    return False, f"POST returned {code}"


def main() -> int:
    pol = {}
    try:
        pol = json.loads((ROOT / "operator.json").read_text())
    except (OSError, json.JSONDecodeError):
        return blocked("operator.json missing")
    if not pol.get("armed"):
        return blocked("desk disarmed")
    if not (pol.get("delegates") or {}).get("grok-bot", {}).get("may_place"):
        return blocked("grok-bot may not place")
    if not started_by_grok_bot():
        return blocked("grok-bot place must be started by Grok Bot")
    loaded = review.load_key()
    if loaded is None:
        return blocked("no key")
    env, key_id, pem = loaded
    try:
        inbox = load_inbox()
    except (OSError, json.JSONDecodeError, KeyError, ValueError) as exc:
        return blocked(str(exc) or "inbox unreadable")
    if not inbox:
        say("SENT NOTHING")
        return 0
    pause = trading_pause()
    balance = review.get(env, key_id, pem, "/portfolio/balance")
    orders = review.get(env, key_id, pem, "/portfolio/orders", {"status": "resting", "limit": "100"})
    held = review.get(env, key_id, pem, "/portfolio/positions", {"limit": "200"})
    book = resting_by_id(orders)
    pos = positions_by_ticker(held)
    sent = []

    for row in inbox.get("cancels") or []:
        order_id = str(row.get("order_id") or "")
        ticker = str(row.get("ticker") or "")
        live = book.get(order_id)
        if not live or live.get("ticker") != ticker:
            say(f"LEAVE cancel {ticker or order_id}")
            continue
        remaining = money(live.get("remaining_count_fp") or live.get("remaining_count") or "0")
        if remaining <= 0 or not row.get("rechecked") or row.get("reason") != "case_gone":
            say(f"LEAVE cancel {ticker}")
            continue
        code, resp = call(
            env, key_id, pem, "DELETE",
            f"/portfolio/events/orders/{order_id}",
            query={"market_ticker": ticker},
        )
        if code in (200, 204):
            sent.append(order_id)
            say(f"CANCEL FREE {ticker} reduced {resp.get('reduced_by')}")
        else:
            say(f"BLOCKED: cancel {ticker} returned {code}")

    if not pause:
        for row in inbox.get("sells") or []:
            ticker = str(row.get("ticker") or "")
            kind = str(row.get("record_kind") or "")
            if not ticker or not str(row.get("record") or "").strip():
                say(f"LEAVE sell {ticker or 'missing'}")
                continue
            if not row.get("will_not_pay") or kind not in ("primary", "probability"):
                say(f"LEAVE sell {ticker}")
                continue
            code, market_body = call(env, key_id, pem, "GET", f"/markets/{urllib.parse.quote(ticker, safe='')}")
            market = market_body.get("market") or {}
            if code != 200 or market.get("status") != "active":
                say(f"LEAVE sell {ticker}")
                continue
            position = pos.get(ticker, Decimal(0))
            if position == 0:
                say(f"LEAVE sell {ticker}")
                continue
            yes_bid = money(market.get("yes_bid_dollars") or "0")
            yes_ask = money(market.get("yes_ask_dollars") or "1")
            ranges = market.get("price_ranges") or []
            combo = "COMBO" in ticker.upper()
            count = floor_count(abs(position))
            exposure = Decimal(0)
            for item in (held.get("market_positions") or held.get("positions") or []):
                if item.get("ticker") == ticker:
                    exposure = money(item.get("market_exposure_dollars") or "0")
            avg = exposure / count if count else Decimal(0)
            if position > 0:
                live_bid = yes_bid
                if kind == "probability" and money(row.get("probability")) > live_bid - Decimal("0.02"):
                    say(f"LEAVE sell {ticker}")
                    continue
                maker_px = cover_price(avg, count, ranges, combo, True)
                taker_fee = fee_dollars(count, live_bid, False, combo)
                taker_ok = live_bid > 0 and count * live_bid - taker_fee >= count * avg
                if avg <= 0:
                    say(f"LEAVE sell {ticker}")
                    continue
                if taker_ok:
                    body = {"ticker": ticker, "side": "ask", "count": f"{count:.2f}", "price": f"{live_bid:.4f}", "time_in_force": "immediate_or_cancel", "self_trade_prevention_type": "taker_at_cross", "post_only": False, "cancel_order_on_pause": True, "exchange_index": market.get("exchange_index", 0)}
                elif maker_px and maker_px > live_bid:
                    body = {"ticker": ticker, "side": "ask", "count": f"{count:.2f}", "price": f"{maker_px:.4f}", "time_in_force": "good_till_canceled", "self_trade_prevention_type": "taker_at_cross", "post_only": True, "cancel_order_on_pause": True, "exchange_index": market.get("exchange_index", 0)}
                else:
                    say(f"LEAVE sell {ticker}")
                    continue
            else:
                no_bid = Decimal(1) - yes_ask
                if kind == "probability" and money(row.get("probability")) > no_bid - Decimal("0.02"):
                    say(f"LEAVE sell {ticker}")
                    continue
                maker_no = cover_price(avg, count, ranges, combo, True)
                taker_fee = fee_dollars(count, no_bid, False, combo)
                taker_ok = no_bid > 0 and count * no_bid - taker_fee >= count * avg
                if avg <= 0:
                    say(f"LEAVE sell {ticker}")
                    continue
                if taker_ok:
                    body = {"ticker": ticker, "side": "bid", "count": f"{count:.2f}", "price": f"{yes_ask:.4f}", "time_in_force": "immediate_or_cancel", "self_trade_prevention_type": "taker_at_cross", "post_only": False, "cancel_order_on_pause": True, "exchange_index": market.get("exchange_index", 0)}
                elif maker_no and (Decimal(1) - maker_no) < yes_ask:
                    body = {"ticker": ticker, "side": "bid", "count": f"{count:.2f}", "price": f"{(Decimal(1) - maker_no):.4f}", "time_in_force": "good_till_canceled", "self_trade_prevention_type": "taker_at_cross", "post_only": True, "cancel_order_on_pause": True, "exchange_index": market.get("exchange_index", 0)}
                else:
                    say(f"LEAVE sell {ticker}")
                    continue
            key = hashlib.sha256(f"sell|{ticker}|{body['side']}|{body['price']}|{inbox.get('written_at')}".encode()).hexdigest()
            ok, detail = send_order(env, key_id, pem, body, key, str(uuid.uuid4()))
            say(("SELL COVERS COST " if ok else "BLOCKED: sell ") + f"{ticker} {detail}")
            if ok:
                sent.append(ticker)

    buy = inbox.get("buy")
    if buy and not pause and buy.get("ticker") not in sent:
        ticker = str(buy.get("ticker") or "")
        code, market_body = call(env, key_id, pem, "GET", f"/markets/{urllib.parse.quote(ticker, safe='')}")
        market = market_body.get("market") or {}
        if code != 200 or market.get("status") != "active":
            return blocked(f"{ticker} is not an active event market")
        index = int(market.get("exchange_index") or 0)
        cash = shard_cash(balance, index)
        if cash is None:
            return blocked(f"no cash balance for shard {index}")
        combo = "COMBO" in ticker.upper()
        plan, why = buy_plan(buy, cash, market.get("price_ranges") or [], combo, pos.get(ticker, Decimal(0)))
        if plan is None:
            return blocked(why)
        if plan["count_dec"] * money(plan["paid_price"]) + money(plan["fee"]) > cash:
            return blocked("shard cash does not cover the order")
        idem = hashlib.sha256(json.dumps({
            "ticker": ticker,
            "outcome": buy.get("outcome"),
            "price": plan["paid_price"],
            "probability": str(buy.get("probability")),
            "written_at": inbox.get("written_at"),
        }, sort_keys=True).encode()).hexdigest()
        state, old_id = prior(idem)
        if state == "sent":
            clear_full_balance()
            say(f"SENT NOTHING already sent {old_id}")
            return 0
        group_code, group = call(env, key_id, pem, "POST", "/portfolio/order_groups/create", body={
            "contracts_limit": max(1, int(plan["count_dec"].to_integral_value(rounding=ROUND_CEILING))),
            "exchange_index": index,
        })
        if group_code not in (200, 201) or not group.get("order_group_id"):
            return blocked("order group was not created")
        client_order_id = str(buy.get("client_order_id") or uuid.uuid4())
        try:
            uuid.UUID(client_order_id)
        except ValueError:
            client_order_id = str(uuid.uuid4())
        body = {
            "ticker": ticker,
            "side": plan["side"],
            "count": plan["count"],
            "price": plan["price"],
            "time_in_force": "good_till_canceled",
            "self_trade_prevention_type": "taker_at_cross",
            "post_only": plan["post_only"],
            "cancel_order_on_pause": True,
            "order_group_id": group["order_group_id"],
            "exchange_index": index,
        }
        ok, detail = send_order(env, key_id, pem, body, idem, client_order_id)
        if not ok and detail.startswith("already"):
            say(f"SENT NOTHING {detail}")
            return 0
        if not ok:
            return blocked(detail)
        clear_full_balance()
        say(f"BUY {ticker} {buy.get('outcome')} {plan['count']} @ {plan['paid_price']} fee {plan['fee']} gap {plan['gap']} {detail}")
        return 0
    if pause and buy:
        return blocked("Thursday 3:00–5:00am ET pause")
    if not sent:
        say("SENT NOTHING")
    return 0


if __name__ == "__main__":
    sys.exit(main())
