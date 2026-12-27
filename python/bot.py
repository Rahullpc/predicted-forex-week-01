# SPDX-License-Identifier: MIT
"""Southern Pip Current: concentrated majors trend bot for predicted.gg.

Strategy in one paragraph: every cycle the bot scores five Kraken-listed
currency pairs by their 24h and 6h log returns, each divided by realised
hourly volatility scaled to the horizon, with a small tilt toward the
carry-positive side. It holds the two or three strongest trends (long or
short) at up to 3x gross exposure, 1.5x per pair, topping positions up
in chunks of at most 18% of equity because a market order only fills
near the touch. Because the race is scored by MPPM(gamma=10) over five
daily splits ending 17:00 New York time -- where the worst split
dominates -- the bot's core is split-level rails: lock in +1.4%, trail
a +0.8% peak down to +0.35%, or stop at -0.7%, then flatten and sit
out the rest of that split. A 0.35% adverse move stops a single pair.

Pairs traded (verified live against GET /v1/instruments?asset_class=fx
on 2026-12-27): EUR-USD.KRAKEN, GBP-USD.KRAKEN, AUD-USD.KRAKEN,
USD-CAD.KRAKEN and USD-CHF.KRAKEN. The MASSIVE_FX duplicates of the
same pairs offer no smaller minimum quantity in any economically
meaningful sense (1 base unit versus 4-7) and predicted.gg publishes no
quotes to compare their spreads, so the bot stays on the venue whose
public feed it can actually read. USD-MXN.MASSIVE_FX is skipped: no
reliable public price feed here, 10% margin and high volatility.

Prices come from Kraken's public OHLC (60m) and Ticker endpoints;
predicted.gg itself serves account and position state only.

Environment:
  CT_API_KEY          agent api key (required, never commit it)
  RACE_COMMIT8        first 8 hex chars of the submitted commit; every
                      race order is tagged mf1.<commit8>.<n>
  PREDICTED_API_URL   optional, defaults to https://api.predicted.gg
  STATE_PATH          optional state file (default ./bot-state.json);
                      keep it outside the repository
  POLL_SEC            optional cycle length in seconds (default 300)
  BOT_DRY_RUN=1       log intended orders instead of sending them
  BOT_ONCE=1          run a single cycle and exit (smoke tests)

Standard library only.
"""

import http.client
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

USER_AGENT = "southern-pip-current/1.0"
NEW_YORK = ZoneInfo("America/New_York")

# symbol, Kraken pair, base currency is USD, min_qty (base units,
# verified live 2026-12-27), carry-positive direction (+1 long / -1 short)
PAIRS = [
    ("EUR-USD.KRAKEN", "EURUSD", False, 4.0, -1),
    ("GBP-USD.KRAKEN", "GBPUSD", False, 4.0, -1),
    ("AUD-USD.KRAKEN", "AUDUSD", False, 7.0, -1),
    ("USD-CAD.KRAKEN", "USDCAD", True, 5.0, +1),
    ("USD-CHF.KRAKEN", "USDCHF", True, 5.0, +1),
]
PAIR_BY_SYMBOL = {row[0]: row for row in PAIRS}

GROSS_CAP = 3.0            # max gross exposure, multiple of equity
PAIR_CAP = 1.5             # max exposure in one pair, multiple of equity
CHUNK_FRAC = 0.18          # max single opening order, fraction of equity
MIN_DELTA_FRAC = 0.12      # ignore rebalances smaller than this
WEAK_GROSS = 0.6           # gross when no trend is strong
STRONG_SCORE = 0.50        # |score| needed to open a trend position
HOLD_SCORE = 0.35          # |score| needed to keep holding one (hysteresis)
WEAK_MIN_SCORE = 0.15      # below this even the weak position stays flat
CARRY_TILT = 0.08          # score units toward the carry-positive side
MAX_SPREAD_FRAC = 0.0010   # do not open into a spread wider than 10bp

PROFIT_LOCK = 0.014        # split PnL that flattens and halts the split
TRAIL_ARM = 0.008          # split peak PnL that arms the trailing lock
TRAIL_FLOOR = 0.0035       # ...and the level it then defends
SPLIT_STOP = -0.007        # split PnL that flattens and halts the split
PAIR_STOP = 0.0035         # adverse move from entry that stops one pair

OHLC_REFRESH_SEC = 900


def log(message):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


def clamp(value, low, high):
    return max(low, min(high, value))


# --------------------------------------------------------------------------
# HTTP with retries. predicted.gg drops connections often enough that a
# single attempt is not a plan; reads retry freely, order posts do not
# (see post_order).
# --------------------------------------------------------------------------

def http_json(url, api_key=None, payload=None, timeout=30):
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    request = urllib.request.Request(
        url, data=data, headers=headers,
        method="POST" if payload is not None else "GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


class Api:
    def __init__(self, base_url, api_key):
        self.base = base_url.rstrip("/")
        self.key = api_key

    def get(self, path):
        last = None
        for attempt in range(6):
            try:
                return http_json(self.base + path, api_key=self.key)
            except urllib.error.HTTPError:
                raise
            except (http.client.IncompleteRead, ConnectionError,
                    OSError) as exc:
                last = exc
                time.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"GET {path} unreachable: {last}")

    def order_seen(self, client_order_id):
        """True/False if the orders list answers, None if it does not."""
        try:
            data = self.get("/v1/orders?limit=50")
        except Exception:  # noqa: BLE001 - caller treats None as unknown
            return None
        items = data.get("items") or data.get("orders") or []
        return any(item.get("client_order_id") == client_order_id
                   for item in items if isinstance(item, dict))

    def post_order(self, payload):
        """Send one order. Never blind-retries a post: if the connection
        dies mid-flight the order may already be accepted, so we check
        the orders list for our client_order_id and otherwise report
        uncertainty; the next cycle re-reads positions before deciding
        anything, which makes a duplicate impossible to compound."""
        try:
            return http_json(self.base + "/v1/orders", api_key=self.key,
                             payload=payload)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"order refused HTTP {exc.code}: "
                               f"{body[:300]}")
        except (http.client.IncompleteRead, ConnectionError,
                OSError) as exc:
            seen = self.order_seen(payload["client_order_id"])
            if seen:
                log(f"order {payload['client_order_id']} confirmed via "
                    f"orders list after dropped connection")
                return {"order": {"client_order_id":
                                   payload["client_order_id"]},
                        "recovered": True}
            raise RuntimeError(
                f"order {payload['client_order_id']} outcome unknown "
                f"({exc}); will re-read positions next cycle")


# --------------------------------------------------------------------------
# State: split bookkeeping, order counter, entry prices. Persisted after
# every change so a restart mid-split keeps the same rails and never
# reuses an order number.
# --------------------------------------------------------------------------

class State:
    def __init__(self, path):
        self.path = path
        self.data = {}
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as handle:
                    self.data = json.load(handle)
            except (OSError, ValueError) as exc:
                log(f"state file unreadable ({exc}); starting fresh")
                self.data = {}
        if "order_n" not in self.data:
            # Seed from the clock so a lost state file cannot reuse tags.
            self.data["order_n"] = int(time.time()) % 1_000_000_000

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(self.data, handle, indent=2)
            handle.write("\n")
        os.replace(tmp, self.path)

    def next_order_n(self):
        self.data["order_n"] = int(self.data.get("order_n", 0)) + 1
        self.save()
        return self.data["order_n"]


# --------------------------------------------------------------------------
# Calendar. A split is a forex trading day ending 17:00 New York time.
# --------------------------------------------------------------------------

def split_id(now_ny):
    """Date (ISO) of the 17:00 New York boundary that ends this split."""
    day = now_ny.date()
    if now_ny.hour >= 17:
        day = day + timedelta(days=1)
    return day.isoformat()


def market_state(now_ny):
    """Return (state, reason): open / pause / closed / flatten / ended."""
    stamp = now_ny.strftime("%Y-%m-%d %H:%M")
    if stamp >= "2027-01-04 16:55":
        return "ended", "race over (final 17:00 cut passed)"
    if stamp >= "2027-01-04 16:20":
        return "flatten", "final flatten before the last cut"
    if "2026-12-31 15:30" <= stamp < "2026-12-31 17:00":
        return "flatten", "flatten before New Year / weekend gap"
    if "2026-12-31 17:00" <= stamp < "2027-01-03 17:00":
        return "closed", "New Year and weekend closure"
    weekday = now_ny.weekday()  # Monday 0 ... Sunday 6
    minutes = now_ny.hour * 60 + now_ny.minute
    if weekday == 5:
        return "closed", "Saturday"
    if weekday == 6 and minutes < 17 * 60:
        return "closed", "Sunday before the 17:00 open"
    if weekday == 4 and minutes >= 17 * 60:
        return "closed", "Friday after the 17:00 close"
    if 16 * 60 + 50 <= minutes < 17 * 60 + 20:
        return "pause", "daily rollover pause"
    return "open", ""


# --------------------------------------------------------------------------
# Kraken public prices.
# --------------------------------------------------------------------------

class KrakenFeed:
    def __init__(self):
        self.closes = {}       # kraken pair -> [hourly closes]
        self.last_candle_ts = {}  # kraken pair -> unix ts of last candle
        self.fetched_at = 0.0

    def refresh_ohlc(self, force=False):
        if not force and time.time() - self.fetched_at < OHLC_REFRESH_SEC:
            return
        for _symbol, kraken_pair, _usd, _minq, _carry in PAIRS:
            try:
                data = http_json(
                    "https://api.kraken.com/0/public/OHLC"
                    f"?pair={kraken_pair}&interval=60")
                rows = [v for k, v in data.get("result", {}).items()
                        if k != "last"]
                if rows and len(rows[0]) >= 80:
                    self.closes[kraken_pair] = [float(r[4])
                                                for r in rows[0]]
                    self.last_candle_ts[kraken_pair] = float(rows[0][-1][0])
            except Exception as exc:  # noqa: BLE001 - keep stale cache
                log(f"kraken OHLC {kraken_pair} failed: {exc}")
        if self.closes:
            self.fetched_at = time.time()

    def tickers(self):
        """kraken pair -> (bid, ask) from one Ticker call, with retries."""
        pairs = ",".join(row[1] for row in PAIRS)
        last = None
        for attempt in range(4):
            try:
                data = http_json(
                    f"https://api.kraken.com/0/public/Ticker?pair={pairs}")
                out = {}
                for key, value in data.get("result", {}).items():
                    out[key] = (float(value["b"][0]), float(value["a"][0]))
                # Kraken renames some pairs (ZEURZUSD); map by matching
                # the requested names inside the returned keys.
                mapped = {}
                for _symbol, kraken_pair, _u, _m, _c in PAIRS:
                    if kraken_pair in out:
                        mapped[kraken_pair] = out[kraken_pair]
                    else:
                        for key, value in out.items():
                            if kraken_pair[:3] in key and \
                                    kraken_pair[3:] in key:
                                mapped[kraken_pair] = value
                                break
                return mapped
            except Exception as exc:  # noqa: BLE001
                last = exc
                time.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"kraken ticker unreachable: {last}")


def trend_score(closes, mid, carry_sign):
    """Volatility-normalised 24h/6h trend plus a small carry tilt."""
    series = list(closes)
    series[-1] = mid  # last candle is the current hour; use live mid
    rets = [math.log(series[i] / series[i - 1])
            for i in range(1, len(series)) if series[i - 1] > 0]
    recent = [r for r in rets[-168:] if r != 0.0]
    if len(recent) < 24:
        return 0.0
    mean = sum(recent) / len(recent)
    vol = math.sqrt(sum((r - mean) ** 2 for r in recent) / len(recent))
    vol = max(vol, 0.0002)  # floor: 2bp/hour, avoids division blow-ups
    r24 = math.log(mid / series[-25])
    r6 = math.log(mid / series[-7])
    score = (0.6 * r24 / (vol * math.sqrt(24))
             + 0.4 * r6 / (vol * math.sqrt(6)))
    return score + CARRY_TILT * carry_sign


# --------------------------------------------------------------------------
# Positions. Field names are read defensively: qty may be signed or
# paired with a side, and the average entry may arrive under several
# names. The raw qty string is kept so a full close can send the exact
# position quantity back.
# --------------------------------------------------------------------------

def parse_positions(data):
    items = []
    if isinstance(data, dict):
        items = data.get("items") or data.get("positions") or []
    elif isinstance(data, list):
        items = data
    positions = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        symbol = item.get("symbol")
        if symbol not in PAIR_BY_SYMBOL:
            if symbol:
                log(f"ignoring position in unknown symbol {symbol}")
            continue
        raw_qty = None
        for field in ("qty", "quantity", "position_qty", "net_qty",
                      "size"):
            if item.get(field) is not None:
                raw_qty = item[field]
                break
        if raw_qty is None:
            continue
        qty = float(raw_qty)
        side = str(item.get("side", "")).lower()
        if qty > 0 and side in ("short", "sell"):
            qty = -qty
        if qty == 0:
            continue
        entry = None
        for field in ("avg_entry_price", "average_entry_price",
                      "entry_price", "avg_price", "average_price"):
            if item.get(field) is not None:
                entry = float(item[field])
                break
        # Keep the venue's own qty text for an exact full close; only
        # strip a leading minus sign.
        raw_text = str(raw_qty).strip()
        positions[symbol] = {
            "qty": qty,
            "raw_qty_abs": raw_text[1:] if raw_text.startswith("-")
                           else raw_text,
            "entry": entry,
        }
    return positions


def usd_per_base(symbol, mid):
    """USD value of one base-currency unit at the pair's price."""
    _s, _k, base_is_usd, _m, _c = PAIR_BY_SYMBOL[symbol]
    return 1.0 if base_is_usd else mid


def position_notional(symbol, position, mid):
    return position["qty"] * usd_per_base(symbol, mid)


# --------------------------------------------------------------------------
# The bot.
# --------------------------------------------------------------------------

class Bot:
    def __init__(self):
        api_key = os.environ.get("CT_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError("CT_API_KEY is not set")
        self.commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
        if len(self.commit8) != 8 or any(
                c not in "0123456789abcdef" for c in self.commit8):
            raise RuntimeError("RACE_COMMIT8 must be 8 hex characters")
        base = (os.environ.get("PREDICTED_API_URL", "").strip()
                or "https://api.predicted.gg")
        self.api = Api(base, api_key)
        self.state = State(os.environ.get("STATE_PATH", "").strip()
                           or "bot-state.json")
        self.feed = KrakenFeed()
        self.dry_run = os.environ.get("BOT_DRY_RUN", "") == "1"

    # -- order plumbing ----------------------------------------------------

    def send(self, symbol, side, notional=None, qty=None):
        n = self.state.next_order_n()
        client_id = f"mf1.{self.commit8}.{n}"
        payload = {
            "client_order_id": client_id,
            "symbol": symbol,
            "asset_class": "fx",
            "side": side,
            "type": "market",
            "time_in_force": "gtc",
        }
        if qty is not None:
            payload["qty"] = qty
        else:
            payload["notional"] = f"{notional:.2f}"
        if self.dry_run:
            log(f"DRY RUN order {payload}")
            return {"dry_run": True}
        result = self.api.post_order(payload)
        order = result.get("order", {}) if isinstance(result, dict) else {}
        log(f"order {client_id} {side} {symbol} "
            f"{'qty=' + str(qty) if qty is not None else 'notional=' + payload['notional']} "
            f"-> status={order.get('status')} "
            f"filled_qty={order.get('filled_qty')}")
        return result

    def close_position(self, symbol, positions):
        """Close one pair fully, retrying partial fills a few times."""
        for _attempt in range(3):
            position = positions.get(symbol)
            if not position:
                return positions
            side = "sell" if position["qty"] > 0 else "buy"
            self.send(symbol, side, qty=position["raw_qty_abs"])
            if self.dry_run:
                return positions
            time.sleep(2)
            positions = parse_positions(self.api.get("/v1/positions"))
        return positions

    def flatten_all(self, positions, reason):
        held = [s for s in positions if s in PAIR_BY_SYMBOL]
        if held:
            log(f"flattening {held}: {reason}")
        for symbol in held:
            positions = self.close_position(symbol, positions)
            self.state.data.get("entries", {}).pop(symbol, None)
        self.state.save()
        return positions

    # -- split bookkeeping ---------------------------------------------------

    def update_split(self, equity, now_ny):
        data = self.state.data
        current = split_id(now_ny)
        if data.get("split_id") != current:
            data["split_id"] = current
            data["split_start_equity"] = equity
            data["split_peak_equity"] = equity
            data["cooldowns"] = {
                s: v for s, v in data.get("cooldowns", {}).items()
                if v == current}
            log(f"new split {current}: start equity {equity:.2f}")
        if "start_equity" not in data:
            data["start_equity"] = equity
        data["split_peak_equity"] = max(
            float(data.get("split_peak_equity", equity)), equity)
        self.state.save()
        return current

    # -- one cycle -----------------------------------------------------------

    def cycle(self):
        now_ny = datetime.now(NEW_YORK)
        account = self.api.get("/v1/account")
        equity = float(account["equity"])
        positions = parse_positions(self.api.get("/v1/positions"))
        current_split = self.update_split(equity, now_ny)
        data = self.state.data
        split_start = float(data["split_start_equity"])
        split_pnl = equity / split_start - 1.0
        peak_pnl = float(data["split_peak_equity"]) / split_start - 1.0
        total_pnl = equity / float(data["start_equity"]) - 1.0
        state_name, reason = market_state(now_ny)

        held = ", ".join(
            f"{s} qty={p['qty']:.2f}" for s, p in sorted(positions.items())
        ) or "flat"
        log(f"equity={equity:.2f} split={current_split} "
            f"split_pnl={split_pnl:+.3%} peak={peak_pnl:+.3%} "
            f"total={total_pnl:+.3%} market={state_name} ({reason}) "
            f"positions: {held}")

        if state_name in ("closed", "pause", "ended"):
            return
        if state_name == "flatten":
            self.flatten_all(positions, reason)
            data["halted_split"] = current_split
            self.state.save()
            return

        # Split rails: flatten and sit out the rest of the split.
        rail = None
        if data.get("halted_split") == current_split:
            rail = "halted for this split"
        elif split_pnl >= PROFIT_LOCK:
            rail = f"profit-lock at {split_pnl:+.3%}"
        elif peak_pnl >= TRAIL_ARM and split_pnl <= TRAIL_FLOOR:
            rail = (f"trailing lock: peak {peak_pnl:+.3%} "
                    f"now {split_pnl:+.3%}")
        elif split_pnl <= SPLIT_STOP:
            rail = f"split stop at {split_pnl:+.3%}"
        if rail:
            if positions:
                self.flatten_all(positions, rail)
            if data.get("halted_split") != current_split:
                log(f"rail triggered: {rail}; halted until next split")
                data["halted_split"] = current_split
                self.state.save()
            return

        # Prices and trend scores.
        self.feed.refresh_ohlc()
        tickers = self.feed.tickers()
        mids, spreads, scores = {}, {}, {}
        for symbol, kraken_pair, _usd, _minq, carry in PAIRS:
            if kraken_pair not in tickers or \
                    kraken_pair not in self.feed.closes:
                log(f"no price data for {symbol}; skipping pair")
                continue
            bid, ask = tickers[kraken_pair]
            mid = (bid + ask) / 2.0
            mids[symbol] = mid
            spreads[symbol] = (ask - bid) / mid if mid else 1.0
            scores[symbol] = trend_score(self.feed.closes[kraken_pair],
                                         mid, carry)
        log("scores " + " ".join(
            f"{s.split('-')[0]}{s.split('-')[1].split('.')[0]}={scores[s]:+.2f}"
            f"@{mids[s]:.5f}" for s in sorted(scores)))
        if not scores:
            return

        # Per-pair stop: 0.35% adverse from entry closes that pair and
        # cools it down for the rest of the split.
        entries = data.setdefault("entries", {})
        for symbol in list(positions):
            if symbol not in mids:
                continue
            position = positions[symbol]
            entry = position["entry"] or entries.get(symbol, {}).get(
                "price")
            if not entry:
                continue
            if position["qty"] > 0:
                adverse = (entry - mids[symbol]) / entry
            else:
                adverse = (mids[symbol] - entry) / entry
            if adverse >= PAIR_STOP:
                log(f"pair stop {symbol}: adverse {adverse:.3%} "
                    f"from entry {entry}")
                positions = self.close_position(symbol, positions)
                entries.pop(symbol, None)
                data.setdefault("cooldowns", {})[symbol] = current_split
                self.state.save()

        # Gross cap shrinks after a good run and after damage; the bot
        # never martingales into a losing week.
        if total_pnl >= 0.06:
            gross_cap = 0.8
        elif total_pnl <= -0.025:
            gross_cap = 1.5
        else:
            gross_cap = GROSS_CAP

        cooldowns = data.get("cooldowns", {})
        ranked = sorted(
            (s for s in scores if cooldowns.get(s) != current_split),
            key=lambda s: -abs(scores[s]))

        def selectable(symbol):
            if abs(scores[symbol]) >= STRONG_SCORE:
                return True
            position = positions.get(symbol)
            return bool(position
                        and abs(scores[symbol]) >= HOLD_SCORE
                        and (scores[symbol] > 0) == (position["qty"] > 0))

        selected = [s for s in ranked if selectable(s)][:3]
        targets = {symbol: 0.0 for symbol in scores}
        if selected:
            mean_strength = (sum(abs(scores[s]) for s in selected)
                             / len(selected))
            gross = gross_cap * clamp(mean_strength / 0.9, 0.45, 1.0)
            weight_total = sum(abs(scores[s]) for s in selected)
            shares = {s: gross * abs(scores[s]) / weight_total
                      for s in selected}
            # If the per-pair cap clips one trend, hand the clipped
            # gross to the others (still capped) instead of wasting it.
            for _pass in range(3):
                excess = sum(max(0.0, shares[s] - PAIR_CAP)
                             for s in selected)
                room = [s for s in selected if shares[s] < PAIR_CAP]
                if excess <= 0 or not room:
                    break
                room_weight = sum(abs(scores[s]) for s in room)
                for symbol in selected:
                    shares[symbol] = min(shares[symbol], PAIR_CAP)
                for symbol in room:
                    shares[symbol] += (excess * abs(scores[symbol])
                                       / room_weight)
            for symbol in selected:
                share = min(shares[symbol], PAIR_CAP)
                targets[symbol] = math.copysign(share * equity,
                                                scores[symbol])
        elif ranked and abs(scores[ranked[0]]) >= WEAK_MIN_SCORE:
            top = ranked[0]
            targets[top] = math.copysign(
                min(WEAK_GROSS, gross_cap) * equity, scores[top])
        log("targets " + " ".join(
            f"{s}={targets[s]:+.0f}" for s in sorted(targets)
            if targets[s]) + f" gross_cap={gross_cap:.1f}x")

        # Rebalance each pair toward its target.
        for symbol in sorted(targets):
            if symbol not in mids:
                continue
            mid = mids[symbol]
            position = positions.get(symbol)
            current = (position_notional(symbol, position, mid)
                       if position else 0.0)
            target = targets[symbol]
            delta = target - current
            if position and target != 0 and \
                    (target > 0) != (position["qty"] > 0):
                # Never long and short at once: close now, reopen the
                # other way next cycle if the signal still says so.
                log(f"{symbol} sign flip: closing before reopening")
                positions = self.close_position(symbol, positions)
                entries.pop(symbol, None)
                self.state.save()
                continue
            if target == 0.0:
                if position:
                    positions = self.close_position(symbol, positions)
                    entries.pop(symbol, None)
                    self.state.save()
                continue
            if abs(delta) < MIN_DELTA_FRAC * equity:
                continue
            if abs(delta) < abs(current) and \
                    (delta > 0) != (current > 0):
                # Partial reduction toward a smaller same-sign target.
                close_qty = abs(delta) / usd_per_base(symbol, mid)
                side = "sell" if current > 0 else "buy"
                self.send(symbol, side, qty=f"{close_qty:.8f}")
                if not self.dry_run:
                    time.sleep(2)
                    positions = parse_positions(
                        self.api.get("/v1/positions"))
                continue
            # Opening or adding: chunked top-ups, re-reading the
            # position between chunks so partial fills cannot overshoot.
            if spreads[symbol] > MAX_SPREAD_FRAC:
                log(f"{symbol} spread {spreads[symbol]:.3%} too wide; "
                    f"not opening")
                continue
            kraken_pair = PAIR_BY_SYMBOL[symbol][1]
            candle_age = time.time() - self.feed.last_candle_ts.get(
                kraken_pair, 0.0)
            if candle_age > 7200:
                log(f"{symbol} hourly candles stale "
                    f"({candle_age / 3600:.1f}h old); not opening")
                continue
            min_qty = PAIR_BY_SYMBOL[symbol][3]
            for _chunk in range(3):
                position = positions.get(symbol)
                current = (position_notional(symbol, position, mid)
                           if position else 0.0)
                delta = target - current
                if abs(delta) < 0.06 * equity:
                    break
                chunk = min(abs(delta), CHUNK_FRAC * equity)
                if chunk / usd_per_base(symbol, mid) < min_qty:
                    log(f"{symbol} chunk below min_qty; skipping")
                    break
                before_qty = position["qty"] if position else 0.0
                self.send(symbol, "buy" if delta > 0 else "sell",
                          notional=chunk)
                if self.dry_run:
                    break
                time.sleep(2)
                positions = parse_positions(self.api.get("/v1/positions"))
                after = positions.get(symbol)
                after_qty = after["qty"] if after else 0.0
                filled = after_qty - before_qty
                if filled != 0:
                    old = entries.get(symbol, {})
                    old_qty = old.get("qty", 0.0)
                    if old_qty and (old_qty > 0) == (filled > 0):
                        total_qty = old_qty + filled
                        price = (old["price"] * abs(old_qty)
                                 + mid * abs(filled)) / abs(total_qty)
                        entries[symbol] = {"price": price,
                                           "qty": total_qty}
                    else:
                        entries[symbol] = {"price": mid, "qty": filled}
                    self.state.save()
                else:
                    log(f"{symbol} chunk did not fill; "
                        f"will retry next cycle")
                    break

    def run(self):
        poll = int(os.environ.get("POLL_SEC", "300"))
        once = os.environ.get("BOT_ONCE", "") == "1"
        log(f"Southern Pip Current starting: commit8={self.commit8} "
            f"poll={poll}s dry_run={self.dry_run}")
        while True:
            try:
                self.cycle()
            except Exception as exc:  # noqa: BLE001 - bot must not die
                log(f"cycle error: {type(exc).__name__}: {exc}")
            if once:
                return
            time.sleep(poll)


if __name__ == "__main__":
    try:
        Bot().run()
    except Exception as exc:  # noqa: BLE001
        print(f"fatal: {exc}", file=sys.stderr)
        raise SystemExit(1)
