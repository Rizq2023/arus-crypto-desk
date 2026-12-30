"""Arus Crypto Desk - live crypto basket bot for predicted-crypto-week-02.

Sandbox mode (no CT_API_KEY): copies PREDICTED.json to the output directory,
which is all the make.fun grader runs (no network, env_secrets: false).

Live mode (CT_API_KEY + RACE_COMMIT8 set): runs a diversified spot basket on
predicted.gg. Design choices are tuned for annualized MPPM(gamma=10), where
variance and left-tail drawdowns are penalized far more than raw return:

* 16 liquid spot coins, long-only, no leverage, no perps -> no liquidation
  path and no funding bleed; the worst case is ordinary spot drawdown.
* Weights start from inverse realized volatility (Kraken 4h OHLC, ~7 days),
  then tilt toward 7-day momentum and away from negative momentum, with a
  hard per-name cap so no single coin can dominate the daily splits.
* Total target exposure is deliberately partial (about half of equity):
  cash is the par floor for paid places, and gamma=10 punishes swings, so
  steady compounding at moderate exposure beats full-size variance.
* Opening orders are small slices, one per name, each tagged
  mf1.<commit8>.<n> for repo-to-tape attribution; the tag counter is
  persisted before every send so a restart never reuses a client_order_id.
* Market-regime brake: crypto drawdowns are correlated, so when BTC's own
  7-day momentum is deeply negative or breadth (share of the basket with
  positive 7-day momentum) collapses, total exposure scales down before
  the daily guard ever has to fire. Diversification inside one asset
  class does not protect against a class-wide slide; size does.
* Daily guard: if equity falls more than DAILY_STOP_FRAC below the day's
  opening equity, the bot trims every position by half and stops adding;
  if it rises more than DAILY_LOCK_FRAC, it trims a quarter to lock gains
  into the daily split instead of giving them back.
* Rebalance only on meaningful drift (relative band), never churn: fees
  and variance from constant re-trading are pure MPPM drag.

Environment (live mode only, never commit keys):
  CT_API_KEY        predicted.gg API key for the bound agent (required)
  RACE_COMMIT8      first 8 hex chars of the submitted commit (required)
  PREDICTED_API_URL API base (default https://api.predicted.gg)
  ONCE=1            run one cycle and exit (default: loop every POLL_SEC)
  POLL_SEC          seconds between cycles (default 900)
  TARGET_EXPOSURE   fraction of equity deployed (default 0.48, cap 0.70)
  STATE_FILE        tag-counter / day-guard state (default .arus-state.json)
"""

from __future__ import annotations

import json
import math
import os
import shutil
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# 16 liquid spot coins. Kraken pair names equal "<BASE>/USD" for all of these
# under assetVersion=1, which keeps the price feed a single public call.
SYMBOLS = [
    "BTC-USD", "ETH-USD", "SOL-USD", "XRP-USD",
    "DOGE-USD", "ADA-USD", "AVAX-USD", "LINK-USD",
    "DOT-USD", "LTC-USD", "BCH-USD", "NEAR-USD",
    "UNI-USD", "ATOM-USD", "FIL-USD", "APT-USD",
]
ASSET_CLASS = "crypto"
TIME_IN_FORCE = "gtc"
MAX_NAME_FRAC = 0.055        # per-name cap as a fraction of equity
MIN_ORDER_USD = 25.0         # below this an order is noise, not signal
DRIFT_BAND = 0.35            # rebalance only beyond 35% relative drift
DAILY_STOP_FRAC = 0.025      # -2.5% day: halve exposure, stop adding
DAILY_LOCK_FRAC = 0.03       # +3.0% day: trim a quarter, lock the split
MOMENTUM_TILT = 1.6          # strength of the 7d momentum tilt
VOL_FLOOR = 0.004            # floor for 4h realized vol in inverse-vol weights


def sandbox_copy() -> int:
    """Grader entrypoint: copy PREDICTED.json to /output and exit."""
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    if not (bot_dir / "PREDICTED.json").exists():
        bot_dir = Path(__file__).resolve().parent
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copyfile(bot_dir / "PREDICTED.json", output_dir / "PREDICTED.json")
    except OSError as exc:
        print(f"PREDICTED.json could not be copied from {bot_dir}: {exc}", file=sys.stderr)
        return 1
    return 0


class Predicted:
    def __init__(self, base_url: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def call(self, method: str, path: str, payload: dict | None = None) -> dict:
        data = json.dumps(payload).encode() if payload is not None else None
        last_err: Exception | None = None
        for attempt in range(3):
            req = urllib.request.Request(
                self.base_url + path,
                data=data,
                method=method,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    return json.load(resp)
            except Exception as exc:  # slow venue: retry reads, never blind-retry orders
                last_err = exc
                if method != "GET":
                    raise
                time.sleep(5 * (attempt + 1))
        raise RuntimeError(f"{method} {path} failed: {last_err}")


def kraken_history() -> dict[str, list[float]]:
    """~7 days of 4h closes per symbol from Kraken's public OHLC endpoint."""
    out: dict[str, list[float]] = {}
    for symbol in SYMBOLS:
        pair = symbol.replace("-", "/")
        url = f"https://api.kraken.com/0/public/OHLC?assetVersion=1&pair={pair}&interval=240"
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                doc = json.load(resp)
            rows = next(v for k, v in doc["result"].items() if k != "last")
            closes = [float(r[4]) for r in rows if float(r[4]) > 0]
            if len(closes) >= 13:
                out[symbol] = closes[-43:]
        except Exception as exc:
            print(f"price history unavailable for {symbol}: {exc}", file=sys.stderr)
    return out


def regime_scale(history: dict[str, list[float]]) -> float:
    """Exposure multiplier from BTC trend + basket breadth, in [0.45, 1.0].

    A deeply negative BTC week or collapsing breadth means the whole class
    is sliding together; inverse-vol weights cannot fix correlation, so
    the desk simply carries less of it until the tape stabilizes.
    """
    momenta = {s: c[-1] / c[0] - 1.0 for s, c in history.items() if len(c) >= 2}
    if not momenta:
        return 0.45
    breadth = sum(1 for m in momenta.values() if m > 0) / len(momenta)
    btc = momenta.get("BTC-USD", 0.0)
    scale = 1.0
    if btc < -0.08:
        scale *= 0.60
    elif btc < -0.04:
        scale *= 0.80
    if breadth < 0.30:
        scale *= 0.75
    elif breadth < 0.45:
        scale *= 0.90
    return max(0.45, scale)


def target_weights(history: dict[str, list[float]]) -> dict[str, float]:
    """Inverse-vol weights tilted by 7d momentum, normalized to sum to 1."""
    raw: dict[str, float] = {}
    for symbol, closes in history.items():
        rets = [math.log(b / a) for a, b in zip(closes, closes[1:])]
        mean = sum(rets) / len(rets)
        vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
        momentum = closes[-1] / closes[0] - 1.0
        # Negative momentum is damped harder than positive is rewarded:
        # catching falling knives is the classic gamma=10 killer.
        tilt = math.exp(MOMENTUM_TILT * momentum) if momentum >= 0 else math.exp(2.2 * momentum)
        raw[symbol] = tilt / max(vol, VOL_FLOOR)
    total = sum(raw.values())
    if total <= 0:
        return {}
    return {s: w / total for s, w in raw.items()}


class Desk:
    def __init__(self) -> None:
        self.api = Predicted(
            os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg"),
            os.environ["CT_API_KEY"],
        )
        commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
        if len(commit8) != 8 or any(c not in "0123456789abcdef" for c in commit8):
            raise SystemExit("RACE_COMMIT8 must be 8 hex chars of the submitted commit")
        self.commit8 = commit8
        self.exposure = min(0.70, max(0.10, float(os.environ.get("TARGET_EXPOSURE", "0.48"))))
        self.state_path = Path(os.environ.get("STATE_FILE", ".arus-state.json"))
        self.state = self._load_state()

    def _load_state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text())
        except Exception:
            return {"seq": int(time.time()), "day": "", "day_open_equity": 0.0, "guard": ""}

    def _save_state(self) -> None:
        self.state_path.write_text(json.dumps(self.state))

    def next_tag(self) -> str:
        self.state["seq"] = int(self.state.get("seq", int(time.time()))) + 1
        self._save_state()  # persist before sending: never reuse a client_order_id
        return f"mf1.{self.commit8}.{self.state['seq']}"

    def order(self, symbol: str, side: str, notional: float | None = None,
              qty_text: str | None = None) -> bool:
        payload: dict = {
            "client_order_id": self.next_tag(),
            "symbol": symbol,
            "asset_class": ASSET_CLASS,
            "side": side,
            "type": "market",
            "time_in_force": TIME_IN_FORCE,
        }
        if notional is not None:
            payload["notional"] = f"{notional:.2f}"
        else:
            payload["qty"] = qty_text
        try:
            accepted = self.api.call("POST", "/v1/orders", payload)
        except Exception as exc:
            print(f"{side} {symbol} refused: {exc}", file=sys.stderr)
            return False
        status = (accepted.get("order") or {}).get("status", "accepted")
        print(f"{side} {symbol} {payload.get('notional') or payload.get('qty')} "
              f"tag={payload['client_order_id']} status={status}")
        return True

    def cycle(self) -> None:
        account = self.api.call("GET", "/v1/account")
        equity = float(account.get("equity") or 0)
        if equity <= 0:
            raise RuntimeError("account equity unavailable")
        positions = {
            str(p["symbol"]): (float(p.get("qty") or 0), str(p.get("qty") or "0"))
            for p in (self.api.call("GET", "/v1/positions").get("items") or [])
        }
        history = kraken_history()
        prices = {s: c[-1] for s, c in history.items()}
        weights = target_weights(history)
        if not weights:
            print("no usable price history; cycle skipped")
            return

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.state.get("day") != today:
            self.state.update(day=today, day_open_equity=equity, guard="")
            self._save_state()
        day_open = float(self.state.get("day_open_equity") or equity)
        day_ret = equity / day_open - 1.0 if day_open > 0 else 0.0
        guard = self.state.get("guard", "")
        if day_ret <= -DAILY_STOP_FRAC and guard != "stop":
            guard = "stop"
        elif day_ret >= DAILY_LOCK_FRAC and guard != "lock":
            guard = "lock"
        if guard != self.state.get("guard", ""):
            self.state["guard"] = guard
            self._save_state()
            print(f"daily guard -> {guard} (day return {day_ret:+.2%})")

        exposure = self.exposure * regime_scale(history)
        if guard == "stop":
            exposure *= 0.5
        elif guard == "lock":
            exposure *= 0.75

        for symbol in SYMBOLS:
            if symbol not in weights or symbol not in prices:
                continue
            qty, qty_text = positions.get(symbol, (0.0, "0"))
            current = qty * prices[symbol]
            target = min(equity * exposure * weights[symbol], equity * MAX_NAME_FRAC)
            delta = target - current
            if current == 0 and target >= MIN_ORDER_USD and guard != "stop":
                self.order(symbol, "buy", notional=target)
            elif delta > max(MIN_ORDER_USD, DRIFT_BAND * target) and guard != "stop":
                self.order(symbol, "buy", notional=delta)
            elif delta < -max(MIN_ORDER_USD, DRIFT_BAND * max(target, 1.0)) and qty > 0:
                if target <= MIN_ORDER_USD:
                    self.order(symbol, "sell", qty_text=qty_text)
                else:
                    sell_qty = min(qty, abs(delta) / prices[symbol])
                    self.order(symbol, "sell", qty_text=f"{sell_qty:.6f}".rstrip("0").rstrip("."))


def main() -> int:
    if not os.environ.get("CT_API_KEY"):
        return sandbox_copy()
    desk = Desk()
    poll = max(60, int(os.environ.get("POLL_SEC", "900")))
    while True:
        try:
            desk.cycle()
        except Exception as exc:
            print(f"cycle error: {exc}", file=sys.stderr)
        if os.environ.get("ONCE") == "1":
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    raise SystemExit(main())
