"""Nusantara Calm Forex live paper-trading bot for predicted.gg.

Implements a low-gross, buy-and-hold three-pair FX basket with tight race-level
profit-bank/loss-cut guards, a once-daily midday rebalance trim during
12:00-13:00 UTC, and a final pre-close flatten guard. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from pathlib import Path
from typing import Any

UNIVERSE: tuple[str, ...] = (
    "EUR-USD.MASSIVE_FX",
    "GBP-USD.MASSIVE_FX",
    "USD-JPY.MASSIVE_FX",
)
ALLOWED_ORDER_FIELDS: frozenset[str] = frozenset(
    {
        "client_order_id",
        "symbol",
        "asset_class",
        "side",
        "type",
        "qty",
        "notional",
        "limit_price",
        "time_in_force",
    }
)
DEFAULT_API_URL = "https://predicted.gg"
DEFAULT_STATE_PATH = "./bot-state.json"
DEFAULT_GROSS_FRAC = Decimal("0.03")
DEFAULT_BANK_FRAC = Decimal("0.0004")
DEFAULT_CUT_FRAC = Decimal("-0.0006")
DEFAULT_TRIM_FRAC = Decimal("0.10")
DEFAULT_MAX_ORDERS_PER_DAY = 30
DEFAULT_POLL_SEC = 300
DEFAULT_RETRY_AFTER_SEC = 30.0
MAX_RETRY_AFTER_SEC = 120.0
FINAL_GUARD_MINUTES = 45
HTTP_TIMEOUT_SEC = 30.0
DRY_RUN_EQUITY = Decimal("100000")
COMMIT8_RE = re.compile(r"^[0-9a-zA-Z_-]{1,16}$")


class OrderRefusedError(RuntimeError):
    """Raised when predicted.gg returns HTTP 422 for an order request."""


@dataclass(frozen=True)
class BotConfig:
    """Runtime configuration parsed from environment variables."""

    api_url: str
    api_key: str
    commit8: str
    state_path: Path
    gross_frac: Decimal
    bank_frac: Decimal
    cut_frac: Decimal
    start_equity_override: Decimal | None
    race_end_utc: datetime | None
    max_orders_per_day: int
    poll_sec: int
    dry_run: bool


@dataclass(frozen=True)
class Position:
    """Normalized open position for a universe FX symbol."""

    symbol: str
    qty: Decimal
    market_value: Decimal


def log(message: str) -> None:
    """Print a UTC-timestamped log line without exposing secrets."""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{ts}] {message}", flush=True)


def parse_decimal(value: Any, default: Decimal = Decimal("0")) -> Decimal:
    """Safely convert a numeric or string value into a Decimal."""
    if value is None or value == "":
        return default
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return default


def parse_utc_timestamp(raw: str) -> datetime:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    normalized = raw.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def floor_int_qty(qty: Decimal) -> int:
    """Round a positive quantity down to an integer base-currency amount."""
    if qty <= 0:
        return 0
    return int(qty.to_integral_value(rounding=ROUND_DOWN))


def format_notional(amount: Decimal) -> str:
    """Format a USD notional amount as a two-decimal string rounded down."""
    rounded = amount.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    return f"{rounded:.2f}"


def load_config() -> BotConfig:
    """Build BotConfig from environment variables with safe defaults."""
    dry_run = os.environ.get("DRY_RUN", "").strip() == "1"
    api_url = (os.environ.get("PREDICTED_API_URL", DEFAULT_API_URL).strip() or DEFAULT_API_URL).rstrip("/")
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not dry_run and not api_key:
        raise ValueError("Missing required environment variable: CT_API_KEY (or set DRY_RUN=1)")

    commit8 = os.environ.get("RACE_COMMIT8", "").strip()
    if not commit8:
        raise ValueError("Missing required environment variable: RACE_COMMIT8")
    if not COMMIT8_RE.match(commit8):
        raise ValueError(f"Invalid RACE_COMMIT8 value: {commit8!r}")

    state_path = Path(os.environ.get("BOT_STATE", DEFAULT_STATE_PATH).strip() or DEFAULT_STATE_PATH)
    gross_frac = parse_decimal(os.environ.get("GROSS_FRAC"), DEFAULT_GROSS_FRAC)
    if gross_frac <= 0 or gross_frac > Decimal("1"):
        raise ValueError(f"GROSS_FRAC must be in (0, 1], got {gross_frac}")

    bank_frac = parse_decimal(os.environ.get("BANK_FRAC"), DEFAULT_BANK_FRAC)
    cut_frac = parse_decimal(os.environ.get("CUT_FRAC"), DEFAULT_CUT_FRAC)
    start_raw = os.environ.get("START_EQUITY", "").strip()
    start_override = parse_decimal(start_raw) if start_raw else None
    if start_override is not None and start_override <= 0:
        raise ValueError(f"START_EQUITY must be positive, got {start_override}")

    race_end_raw = os.environ.get("RACE_END_UTC", "").strip()
    race_end_utc = parse_utc_timestamp(race_end_raw) if race_end_raw else None

    max_orders = int(os.environ.get("MAX_ORDERS_PER_DAY", str(DEFAULT_MAX_ORDERS_PER_DAY)).strip())
    if max_orders < 1:
        raise ValueError(f"MAX_ORDERS_PER_DAY must be >= 1, got {max_orders}")

    poll_sec = int(os.environ.get("POLL_SEC", str(DEFAULT_POLL_SEC)).strip())
    if poll_sec < 1:
        raise ValueError(f"POLL_SEC must be >= 1, got {poll_sec}")

    return BotConfig(
        api_url=api_url,
        api_key=api_key,
        commit8=commit8,
        state_path=state_path,
        gross_frac=gross_frac,
        bank_frac=bank_frac,
        cut_frac=cut_frac,
        start_equity_override=start_override,
        race_end_utc=race_end_utc,
        max_orders_per_day=max_orders,
        poll_sec=poll_sec,
        dry_run=dry_run,
    )


def default_state() -> dict[str, Any]:
    """Return a fresh empty bot state dictionary."""
    return {
        "next_order_num": 1,
        "start_equity": None,
        "halted": False,
        "halt_reason": None,
        "phases": {},
        "orders": [],
        "daily_counts": {},
    }


def load_state(path: Path) -> dict[str, Any]:
    """Load persisted bot state from JSON, or return defaults if absent."""
    if not path.is_file():
        return default_state()
    data = json.loads(path.read_text(encoding="utf-8"))
    state = default_state()
    state.update(data)
    return state


def save_state(path: Path, state: dict[str, Any], dry_run: bool) -> None:
    """Atomically persist bot state unless running in DRY_RUN mode."""
    if dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)


def _parse_retry_after(header_value: str | None) -> float:
    """Parse HTTP Retry-After header seconds with bounded fallback."""
    if not header_value:
        return DEFAULT_RETRY_AFTER_SEC
    try:
        seconds = float(header_value.strip())
    except ValueError:
        return DEFAULT_RETRY_AFTER_SEC
    if seconds <= 0:
        return DEFAULT_RETRY_AFTER_SEC
    return min(seconds, MAX_RETRY_AFTER_SEC)


class PredictedClient:
    """Minimal stdlib HTTP client for the predicted.gg v1 REST API."""

    def __init__(self, api_url: str, api_key: str) -> None:
        self.api_url = api_url.rstrip("/")
        self.api_key = api_key

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        url = f"{self.api_url}{path}"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
        }
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        for attempt in range(2):
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
                    raw = resp.read().decode("utf-8")
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                if exc.code == 429 and attempt == 0:
                    delay = _parse_retry_after(exc.headers.get("Retry-After"))
                    log(f"HTTP 429 on {method} {path}; sleeping {delay:.1f}s and retrying once")
                    time.sleep(delay)
                    continue
                if exc.code == 422:
                    raise OrderRefusedError(f"HTTP 422 on {method} {path}: {err_body}") from exc
                raise RuntimeError(f"HTTP {exc.code} on {method} {path}: {err_body}") from exc

        raise RuntimeError(f"{method} {path} failed after 429 retry")

    def get_status(self) -> Any:
        """Fetch GET /v1/status."""
        return self._request("GET", "/v1/status")

    def get_account(self) -> Any:
        """Fetch GET /v1/account."""
        return self._request("GET", "/v1/account")

    def get_positions(self) -> Any:
        """Fetch GET /v1/positions."""
        return self._request("GET", "/v1/positions")

    def get_orders(self, after: int = 0) -> Any:
        """Fetch GET /v1/orders?after=<after>."""
        return self._request("GET", f"/v1/orders?after={after}")

    def place_order(self, payload: dict[str, str]) -> dict[str, Any]:
        """Submit POST /v1/orders after checking body keys against allowlist."""
        validate_order_payload(payload)
        return self._request("POST", "/v1/orders", payload)

    def cancel_order(self, order_id: str) -> Any:
        """Submit DELETE /v1/orders/{id}."""
        return self._request("DELETE", f"/v1/orders/{order_id}")


def validate_order_payload(payload: dict[str, str]) -> None:
    """Verify order body contains only allowed API fields and qty XOR notional."""
    extra = set(payload.keys()) - ALLOWED_ORDER_FIELDS
    if extra:
        raise ValueError(f"Disallowed order fields: {sorted(extra)}")
    has_qty = "qty" in payload
    has_notional = "notional" in payload
    if has_qty == has_notional:
        raise ValueError("Order payload must include exactly one of 'qty' or 'notional'")


def extract_equity(account: Any) -> Decimal:
    """Extract account equity from the /v1/account JSON payload."""
    if not isinstance(account, dict):
        raise ValueError(f"Unexpected account payload type: {type(account).__name__}")
    for key in ("equity", "portfolio_value", "net_liquidation_value", "cash"):
        if key in account and account[key] is not None:
            return parse_decimal(account[key])
    nested = account.get("account")
    if isinstance(nested, dict):
        return extract_equity(nested)
    raise ValueError(f"Could not locate equity field in account payload keys={sorted(account.keys())}")


def extract_positions(raw_positions: Any) -> dict[str, Position]:
    """Normalize universe FX positions from the /v1/positions JSON payload."""
    items: list[Any]
    if isinstance(raw_positions, list):
        items = raw_positions
    elif isinstance(raw_positions, dict):
        candidate = raw_positions.get("positions")
        items = candidate if isinstance(candidate, list) else []
    else:
        items = []

    positions: dict[str, Position] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol", "")).strip()
        if symbol not in UNIVERSE:
            continue
        qty = parse_decimal(item.get("qty"))
        if qty <= 0:
            continue
        mv = parse_decimal(item.get("market_value"))
        if mv <= 0:
            price = parse_decimal(item.get("current_price") or item.get("mark_price") or item.get("avg_entry_price"))
            mv = qty * price
        positions[symbol] = Position(symbol=symbol, qty=qty, market_value=mv)
    return positions


def phase_key(utc_date: str, phase: str, symbol: str) -> str:
    """Build the state deduplication key for a UTC date, phase, and symbol."""
    return f"{utc_date}:{phase}:{symbol}"


def daily_order_count(state: dict[str, Any], utc_date: str) -> int:
    """Return how many order submissions have been recorded for utc_date."""
    return int(state["daily_counts"].get(utc_date, 0))


def next_client_order_id(state: dict[str, Any], commit8: str) -> str:
    """Allocate and increment the monotonic race tag mf1.<commit8>.<n>."""
    num = int(state.get("next_order_num", 1))
    state["next_order_num"] = num + 1
    return f"mf1.{commit8}.{num}"


def submit_order(
    cfg: BotConfig,
    client: PredictedClient | None,
    state: dict[str, Any],
    utc_date: str,
    phase: str,
    symbol: str,
    side: str,
    *,
    qty: str | None = None,
    notional: str | None = None,
    time_in_force: str = "day",
) -> bool:
    """Submit a single tagged FX market order with idempotency and safety guards.

    Returns True when the order was accepted (or simulated in DRY_RUN), and
    False when skipped due to deduplication, daily limit, or HTTP 422 refusal.
    """
    key = phase_key(utc_date, phase, symbol)
    if key in state["phases"]:
        log(f"skip phase={phase} symbol={symbol} reason=already_recorded status={state['phases'][key].get('status')}")
        return False

    if daily_order_count(state, utc_date) >= cfg.max_orders_per_day:
        log(f"skip phase={phase} symbol={symbol} reason=max_orders_per_day limit={cfg.max_orders_per_day}")
        return False

    coid = next_client_order_id(state, cfg.commit8)
    payload: dict[str, str] = {
        "client_order_id": coid,
        "symbol": symbol,
        "asset_class": "fx",
        "side": side,
        "type": "market",
        "time_in_force": time_in_force,
    }
    if qty is not None:
        payload["qty"] = qty
    elif notional is not None:
        payload["notional"] = notional
    else:
        raise ValueError("Either qty or notional must be provided")

    validate_order_payload(payload)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    if cfg.dry_run:
        log(f"DRY_RUN order phase={phase} payload={json.dumps(payload, sort_keys=True)}")
        state["phases"][key] = {"status": "dry_run", "client_order_id": coid, "ts": now_iso}
        state["daily_counts"][utc_date] = daily_order_count(state, utc_date) + 1
        return True

    assert client is not None
    # Persist incremented counter before sending so restarts never reuse client_order_id.
    state["daily_counts"][utc_date] = daily_order_count(state, utc_date) + 1
    save_state(cfg.state_path, state, cfg.dry_run)

    try:
        response = client.place_order(payload)
    except OrderRefusedError as exc:
        log(f"order_refused phase={phase} symbol={symbol} coid={coid} detail={exc}")
        state["phases"][key] = {"status": "refused", "client_order_id": coid, "ts": now_iso}
        save_state(cfg.state_path, state, cfg.dry_run)
        return False

    order_obj = response.get("order", {}) if isinstance(response, dict) else {}
    order_id = order_obj.get("id") or order_obj.get("order_id")
    order_status = order_obj.get("status", "accepted")
    log(f"accepted phase={phase} symbol={symbol} side={side} coid={coid} order_id={order_id} status={order_status}")
    state["phases"][key] = {"status": "accepted", "client_order_id": coid, "order_id": order_id, "ts": now_iso}
    state["orders"].append(
        {
            "date": utc_date,
            "phase": phase,
            "symbol": symbol,
            "side": side,
            "qty": qty,
            "notional": notional,
            "client_order_id": coid,
            "order_id": order_id,
            "status": order_status,
            "ts": now_iso,
        }
    )
    save_state(cfg.state_path, state, cfg.dry_run)
    return True


def flatten_positions(
    cfg: BotConfig,
    client: PredictedClient | None,
    state: dict[str, Any],
    positions: dict[str, Position],
    utc_date: str,
    phase: str,
) -> None:
    """Sell all active universe positions rounded down to integer base units."""
    for symbol in UNIVERSE:
        pos = positions.get(symbol)
        if pos is None:
            continue
        sell_qty = floor_int_qty(pos.qty)
        if sell_qty < 1:
            log(f"skip flatten phase={phase} symbol={symbol} reason=qty_lt_1 raw_qty={pos.qty}")
            continue
        submit_order(
            cfg,
            client,
            state,
            utc_date,
            phase,
            symbol,
            "sell",
            qty=str(sell_qty),
        )


def open_basket(
    cfg: BotConfig,
    client: PredictedClient | None,
    state: dict[str, Any],
    equity: Decimal,
    utc_date: str,
) -> None:
    """Open equal USD notional slices across the 3 FX pairs up to GROSS_FRAC."""
    slice_notional = (equity * cfg.gross_frac) / Decimal(len(UNIVERSE))
    notional_str = format_notional(slice_notional)
    if Decimal(notional_str) <= 0:
        log(f"skip open reason=zero_notional equity={equity} gross_frac={cfg.gross_frac}")
        return
    log(f"open basket equity={equity:.2f} gross_frac={cfg.gross_frac} slice_notional={notional_str}")
    for symbol in UNIVERSE:
        submit_order(
            cfg,
            client,
            state,
            utc_date,
            "open",
            symbol,
            "buy",
            notional=notional_str,
        )


def maybe_midday_trim(
    cfg: BotConfig,
    client: PredictedClient | None,
    state: dict[str, Any],
    positions: dict[str, Position],
    utc_date: str,
    now: datetime,
) -> None:
    """Rebalance 10% from largest to smallest position once per UTC day 12:00-13:00."""
    if not (12 <= now.hour < 13):
        return
    marker_key = phase_key(utc_date, "trim", "__all__")
    if marker_key in state["phases"]:
        return
    if len(positions) < 2:
        log(f"skip trim reason=fewer_than_2_positions count={len(positions)}")
        return

    ranked = sorted(positions.values(), key=lambda p: (p.market_value, p.symbol))
    smallest = ranked[0]
    largest = ranked[-1]
    trim_qty = floor_int_qty(largest.qty * DEFAULT_TRIM_FRAC)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    if trim_qty < 1:
        log(f"skip trim largest={largest.symbol} raw_qty={largest.qty} reason=trim_qty_lt_1")
        state["phases"][marker_key] = {"status": "skipped_small", "ts": now_iso}
        save_state(cfg.state_path, state, cfg.dry_run)
        return

    if largest.qty > 0 and largest.market_value > 0:
        buy_amount = (largest.market_value / largest.qty) * Decimal(trim_qty)
    else:
        buy_amount = largest.market_value * DEFAULT_TRIM_FRAC
    buy_notional = format_notional(buy_amount)

    log(
        f"midday_trim date={utc_date} frac={DEFAULT_TRIM_FRAC} "
        f"largest={largest.symbol}(mv={largest.market_value:.2f}) sell_qty={trim_qty} "
        f"smallest={smallest.symbol}(mv={smallest.market_value:.2f}) buy_notional={buy_notional}"
    )
    sold = submit_order(
        cfg,
        client,
        state,
        utc_date,
        "trim_sell",
        largest.symbol,
        "sell",
        qty=str(trim_qty),
    )
    if sold and Decimal(buy_notional) > 0:
        submit_order(
            cfg,
            client,
            state,
            utc_date,
            "trim_buy",
            smallest.symbol,
            "buy",
            notional=buy_notional,
        )
        state["phases"][marker_key] = {"status": "done", "ts": now_iso}
    else:
        state["phases"][marker_key] = {"status": "skipped_or_refused", "ts": now_iso}
    save_state(cfg.state_path, state, cfg.dry_run)


def ensure_start_equity(cfg: BotConfig, state: dict[str, Any], equity: Decimal) -> Decimal:
    """Resolve and persist start_equity using START_EQUITY override if provided."""
    if cfg.start_equity_override is not None:
        if state.get("start_equity") is None:
            state["start_equity"] = str(cfg.start_equity_override)
        return cfg.start_equity_override
    if state.get("start_equity") is None:
        state["start_equity"] = str(equity)
        log(f"recorded start_equity={equity:.2f}")
    return parse_decimal(state["start_equity"], equity)


def halt_permanently(cfg: BotConfig, state: dict[str, Any], reason: str) -> None:
    """Set permanent halt flag in bot state and persist it."""
    state["halted"] = True
    state["halt_reason"] = reason
    save_state(cfg.state_path, state, cfg.dry_run)
    log(f"halted permanently reason={reason}")


def run_tick(cfg: BotConfig, client: PredictedClient | None, now: datetime | None = None) -> dict[str, Any]:
    """Execute one strategy evaluation tick and return the resulting state."""
    current = now or datetime.now(timezone.utc)
    utc_date = current.strftime("%Y-%m-%d")
    state = default_state() if cfg.dry_run else load_state(cfg.state_path)

    if cfg.dry_run:
        equity = DRY_RUN_EQUITY
        positions: dict[str, Position] = {}
        log(f"DRY_RUN tick equity={equity:.2f} positions=0 commit8={cfg.commit8}")
    else:
        assert client is not None
        equity = extract_equity(client.get_account())
        positions = extract_positions(client.get_positions())

    start_equity = ensure_start_equity(cfg, state, equity)
    pnl_frac = (equity - start_equity) / start_equity if start_equity > 0 else Decimal("0")

    if cfg.race_end_utc is not None:
        guard_start = cfg.race_end_utc - timedelta(minutes=FINAL_GUARD_MINUTES)
        if current >= guard_start:
            log(f"final_guard triggered now={current.isoformat()} race_end={cfg.race_end_utc.isoformat()}")
            if not state.get("halted"):
                flatten_positions(cfg, client, state, positions, utc_date, "final_guard")
                halt_permanently(cfg, state, "final_guard")
            return state

    if state.get("halted"):
        log(f"bot halted reason={state.get('halt_reason')} equity={equity:.2f} pnl={pnl_frac * 100:.4f}%")
        return state

    if pnl_frac >= cfg.bank_frac:
        log(f"bank target hit pnl={pnl_frac * 100:.4f}% >= {cfg.bank_frac * 100:.4f}%")
        flatten_positions(cfg, client, state, positions, utc_date, "bank")
        halt_permanently(cfg, state, "bank")
        return state

    if pnl_frac <= cfg.cut_frac:
        log(f"cut threshold hit pnl={pnl_frac * 100:.4f}% <= {cfg.cut_frac * 100:.4f}%")
        flatten_positions(cfg, client, state, positions, utc_date, "cut")
        halt_permanently(cfg, state, "cut")
        return state

    if not positions:
        open_basket(cfg, client, state, equity, utc_date)
        save_state(cfg.state_path, state, cfg.dry_run)
        return state

    log(
        f"holding positions={len(positions)} equity={equity:.2f} "
        f"start_equity={start_equity:.2f} pnl={pnl_frac * 100:.4f}% "
        f"daily_orders={daily_order_count(state, utc_date)}/{cfg.max_orders_per_day}"
    )
    maybe_midday_trim(cfg, client, state, positions, utc_date, current)
    save_state(cfg.state_path, state, cfg.dry_run)
    return state


def run_status(cfg: BotConfig, client: PredictedClient | None) -> None:
    """Print current persisted state and optional live account/position summary."""
    state = default_state() if cfg.dry_run else load_state(cfg.state_path)
    summary: dict[str, Any] = {
        "dry_run": cfg.dry_run,
        "state_path": str(cfg.state_path),
        "next_order_num": state.get("next_order_num"),
        "start_equity": state.get("start_equity"),
        "halted": state.get("halted"),
        "halt_reason": state.get("halt_reason"),
        "recorded_orders": len(state.get("orders", [])),
        "daily_counts": state.get("daily_counts", {}),
    }
    if not cfg.dry_run and client is not None:
        equity = extract_equity(client.get_account())
        positions = extract_positions(client.get_positions())
        summary["live_equity"] = str(equity)
        summary["positions"] = {
            sym: {"qty": str(pos.qty), "market_value": str(pos.market_value)}
            for sym, pos in sorted(positions.items())
        }
    print(json.dumps(summary, indent=2, sort_keys=True))


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser."""
    parser = argparse.ArgumentParser(description="Nusantara Calm Forex bot for predicted.gg")
    parser.add_argument("command", choices=("tick", "run", "status"), help="Action to execute")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for tick, run, and status commands."""
    args = build_parser().parse_args(argv)
    try:
        cfg = load_config()
    except ValueError as exc:
        log(f"config error: {exc}")
        return 2

    client = None if cfg.dry_run else PredictedClient(cfg.api_url, cfg.api_key)

    if args.command == "status":
        run_status(cfg, client)
        return 0

    if args.command == "tick":
        run_tick(cfg, client)
        return 0

    log(f"starting run loop poll_sec={cfg.poll_sec} dry_run={cfg.dry_run}")
    while True:
        try:
            run_tick(cfg, client)
        except Exception as exc:
            log(f"tick error: {exc}")
        time.sleep(cfg.poll_sec)


if __name__ == "__main__":
    raise SystemExit(main())
