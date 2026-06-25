#!/usr/bin/env python3
"""Direct-from-exchange data collectors for the XEMM live dashboard.

Order history, PnL and stats come STRAIGHT from Aster + the configured hedge venue — never from the replay
tape or the modelling DB. We reuse `scripts/trade_stats.py` verbatim (same EIP-712 signing, same
deterministic hedge-cloid matching) so the numbers are byte-for-byte what `pnl.py` would print.

Two tiers:

  * `fast_snapshot()`  — a handful of cheap signed calls (positions, equity, mids, open orders,
    recent maker fills). Cheap enough to run on the 5-second live cadence.
  * `heavy_stats()`    — shells out to `scripts/trade_stats.py --json` (the full paginated
    fill history + hedge matching + latency). Slower; run on a background timer and cached.

`heavy_stats()` also derives the SAME "net P&L" headline `pnl.py` shows: when the book is
delta-neutral the venue-reported realized PnL can be misleading (hedge venue close-PnL books on close),
so the per-round matched sum is authoritative.
"""
from __future__ import annotations

import importlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from decimal import Decimal

import hedge_venue

_TS = None  # cached trade_stats module
_VENUES: dict[tuple[str, str, str, str], object] = {}
_HISTORY_DBS: dict[str, sqlite3.Connection] = {}


def load_trade_stats(root: str):
    """Import the repo's scripts/trade_stats.py once and cache it. `root` = the trading repo root."""
    global _TS
    if _TS is not None:
        return _TS
    scripts = os.path.join(root, "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    _TS = importlib.import_module("trade_stats")
    orig_load_env = _TS.load_env

    def load_env_with_dashboard_fallback(name):
        try:
            return orig_load_env(name)
        except Exception:
            return hedge_venue.load_env_any(root, name)

    _TS.load_env = load_env_with_dashboard_fallback
    return _TS


def normalize_hedge_venue(name: str | None = None) -> str:
    v = (name or os.environ.get("XEMM_HEDGE_VENUE") or "lighter").strip().lower()
    if v in ("hl", "hyperliquid"):
        return "hyperliquid"
    if v in ("lighter", "light"):
        return "lighter"
    return "lighter"


def get_hedge_venue(root: str, name: str | None = None, coin: str = "HYPE", symbol: str = "HYPEUSDT"):
    ts = load_trade_stats(root)
    venue_name = normalize_hedge_venue(name)
    key = (os.path.abspath(root), venue_name, coin.upper(), symbol.upper())
    if key not in _VENUES:
        if venue_name == "hyperliquid":
            _VENUES[key] = hedge_venue.HyperliquidVenue(root, ts, coin=coin, symbol=symbol)
        else:
            _VENUES[key] = hedge_venue.LighterVenue(root, ts, coin=coin, symbol=symbol)
    return _VENUES[key]


def _coin_of(symbol: str) -> str:
    return symbol[:-4] if symbol.endswith("USDT") else symbol


def _f(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def _aster_lighter_commission(t: dict) -> Decimal:
    if t.get("maker"):
        return Decimal(0)
    return Decimal(str(t.get("commission", "0")))


# --- Aster equity: signed multi-collateral balance -------------------------------------------
# Aster is multi-collateral cross-margin and can settle fees/losses into a negative USDT row while
# USDC remains positive. Filtering to positive rows overstates account equity. Mirror the trading
# repo's trade_stats.aster_equity(): signed USDC + USDF + USDT, plus positionRisk uPnL.
_ASTER_EQUITY_ASSETS = ("USDC", "USDF", "USDT")
_ASTER_TRADE_WINDOW_MS = 6 * 24 * 3600 * 1000


def aster_equity_full(ts, roles) -> float:
    """Aster equity: signed USDC/USDF/USDT collateral + open-position uPnL."""
    bal = Decimal(0)
    for row in ts.aster_get("/fapi/v3/balance", {}, roles):
        if str(row.get("asset", "")).upper() not in _ASTER_EQUITY_ASSETS:
            continue
        b = Decimal(str(row.get("balance", "0")))
        bal += b
    upnl = Decimal(0)
    for row in ts.aster_get("/fapi/v3/positionRisk", {}, roles):
        upnl += Decimal(str(row.get("unRealizedProfit", "0")))
    return float(bal + upnl)


# ----------------------------------------------------------------- fast tier (5s) ------------
def fast_snapshot(root: str, hedge_venue_name: str | None = None, coin: str = "HYPE", symbol: str = "HYPEUSDT") -> dict:
    """Cheap signed snapshot: per-coin position/delta, equity, open orders, recent maker fills.

    Never raises; on a venue error returns {'ok': False, 'error': ...} with whatever was gathered.
    """
    ts = load_trade_stats(root)
    venue = get_hedge_venue(root, hedge_venue_name, coin, symbol)
    out: dict = {"ok": True, "ts": int(time.time() * 1000), "errors": []}
    try:
        roles = ts.aster_roles()
        user, signer, _ = roles
        hedge_user = venue.account_label
        out["accounts"] = {
            "aster_user": user, "aster_signer": signer,
            "hl_user": hedge_user, "hedge_user": hedge_user,
            "hedge_venue": venue.name, "hedge_display": venue.display_name,
        }
        out["hedge_venue"] = venue.name
        out["hedge_display"] = venue.display_name
        out["hedge_short"] = venue.short_name
    except (Exception, SystemExit) as e:  # SystemExit: trade_stats._req exits on request failure
        return {"ok": False, "error": f"creds/env: {e!r}", "ts": int(time.time() * 1000)}

    # --- mids (one public call) ---
    mids = {}
    try:
        mids = venue.mids()
    except (Exception, SystemExit) as e:  # SystemExit: trade_stats._req exits on request failure
        out["errors"].append(f"mids: {e!r}")

    # --- positions + equity ---
    a_pos, a_eq = {}, None
    h_pos, h_eq = {}, None
    try:
        a_pos = ts.aster_positions(roles)              # {symbol: (Decimal amt, Decimal upnl)}
        a_eq = aster_equity_full(ts, roles)            # signed USDC+USDF+USDT (+uPnL)
    except (Exception, SystemExit) as e:  # SystemExit: trade_stats._req exits on request failure
        out["errors"].append(f"aster positions/equity: {e!r}")
    try:
        h_eq, h_pos = venue.state()                    # (float equity, {coin: (Decimal szi, upnl)})
    except (Exception, SystemExit) as e:  # SystemExit: trade_stats._req exits on request failure
        out["errors"].append(f"{venue.name} state: {e!r}")

    # --- open orders (resting maker quotes) ---
    a_orders, h_orders = [], []
    try:
        for o in ts.aster_get("/fapi/v3/openOrders", {}, roles) or []:
            coin = _coin_of(o.get("symbol", ""))
            px = _f(o.get("price"))
            mid = mids.get(coin, 0.0)
            dist = ((px - mid) / mid * 1e4) if (mid and px) else None
            a_orders.append({
                "venue": "aster", "coin": coin, "symbol": o.get("symbol"),
                "side": o.get("side"), "price": px,
                "qty": _f(o.get("origQty")), "filled": _f(o.get("executedQty")),
                "type": o.get("type"), "dist_bps": (round(dist, 1) if dist is not None else None),
                "age_s": (round((time.time() * 1000 - _f(o.get("time"))) / 1000) if o.get("time") else None),
            })
    except (Exception, SystemExit) as e:  # SystemExit: trade_stats._req exits on request failure
        out["errors"].append(f"aster openOrders: {e!r}")
    try:
        h_orders = venue.open_orders(mids)
    except (Exception, SystemExit) as e:  # SystemExit: trade_stats._req exits on request failure
        out["errors"].append(f"{venue.name} openOrders: {e!r}")

    # --- per-coin net delta (the neutrality crux) ---
    coins = sorted({_coin_of(s) for s in a_pos} | set(h_pos)
                   | {o["coin"] for o in a_orders} | {o["coin"] for o in h_orders})
    per_coin = []
    worst_net_usd = 0.0
    for c in coins:
        a_qty = float(a_pos.get(c + "USDT", (Decimal(0), Decimal(0)))[0])
        a_up = float(a_pos.get(c + "USDT", (Decimal(0), Decimal(0)))[1])
        h_qty = float(h_pos.get(c, (Decimal(0), Decimal(0)))[0])
        h_up = float(h_pos.get(c, (Decimal(0), Decimal(0)))[1])
        mid = mids.get(c)                       # None if the public mids call failed
        net = a_qty + h_qty
        net_usd = (abs(net) * mid) if mid else None
        # Neutrality boolean matches pnl.py's qty convention (abs(net) < 0.001 coins), NOT a $ band,
        # so the live DELTA tile agrees with the heavy per-round-vs-MTM P&L decision. net_usd is for display only.
        neutral = abs(net) < 0.001
        if net_usd is not None:
            worst_net_usd = max(worst_net_usd, net_usd)
        per_coin.append({
            "coin": c, "aster_qty": a_qty, "hl_qty": h_qty, "net": net,
            "net_usd": net_usd, "neutral": neutral, "mid": mid,
            "aster_upnl": a_up, "hl_upnl": h_up,
            "hedge_qty": h_qty, "hedge_upnl": h_up,
            "hedge_notional": (abs(h_qty) * mid) if mid else None,
            "hedge_venue": venue.name,
            "a_orders": sum(1 for o in a_orders if o["coin"] == c),
            "h_orders": sum(1 for o in h_orders if o["coin"] == c),
        })

    total_eq = (a_eq or 0.0) + (h_eq or 0.0)
    out.update({
        "per_coin": per_coin,
        "neutral": all(p["neutral"] for p in per_coin) if per_coin else True,
        "worst_net_usd": round(worst_net_usd, 2),
        "equity": {
            "aster": a_eq, "hl": h_eq, "hedge": h_eq,
            "total": (round(total_eq, 2) if (a_eq is not None and h_eq is not None) else None),
            "hedge_venue": venue.name,
        },
        "open_orders": a_orders + h_orders,
        "open_orders_count": len(a_orders) + len(h_orders),
    })

    # --- recent maker fills, for instant trade-trigger detection (server reconciles win/loss) ---
    out["recent_fills"] = _recent_maker_fills(ts, roles, a_pos, a_orders, mids)
    return out


def _recent_maker_fills(ts, roles, a_pos, a_orders, mids, lookback_ms: int = 20 * 60 * 1000):
    """Aster MAKER fills in the last ~20 min for the actively-quoted/held symbols.

    The set of symbols to scan = those with open orders or open positions (usually just HYPEUSDT),
    so this stays to one or two extra calls on the 5s cadence.
    """
    symbols = {o["symbol"] for o in a_orders if o.get("symbol")} | set(a_pos.keys())
    if not symbols:
        symbols = {"HYPEUSDT"}  # the live market by default; cheap and avoids a blind gap
    start_ms = int(time.time() * 1000) - lookback_ms
    fills = []
    for sym in sorted(symbols)[:6]:  # hard cap: never fan out unboundedly
        try:
            rows = ts.aster_get("/fapi/v3/userTrades",
                                {"symbol": sym, "startTime": str(start_ms), "limit": "200"}, roles)
        except (Exception, SystemExit):  # SystemExit: trade_stats._req exits on request failure
            continue
        for t in rows if isinstance(rows, list) else []:
            if not t.get("maker"):
                continue
            fills.append({
                "id": str(t.get("id")), "order_id": str(t.get("orderId")),
                "symbol": sym, "coin": _coin_of(sym), "side": t.get("side"),
                "qty": _f(t.get("qty")), "price": _f(t.get("price")),
                "time": int(t.get("time", 0)),
                "commission": _f(t.get("commission")),
            })
    fills.sort(key=lambda x: x["time"])
    return fills


# ----------------------------------------------------------------- heavy tier (~45s) ---------
def heavy_stats(root: str, since: str, until: str | None = None, timeout: float = 90.0,
                hedge_venue_name: str | None = None, coin: str = "HYPE", symbol: str = "HYPEUSDT",
                history_db_path: str | None = None) -> dict:
    """Run scripts/trade_stats.py --json and return its dict, augmented with pnl.py-style derived
    fields (delta-neutral net P&L, per-round win/loss feed). Direct-from-exchange ground truth."""
    venue_name = normalize_hedge_venue(hedge_venue_name)
    if venue_name == "lighter":
        return _heavy_stats_lighter(root, since, until, coin=coin, symbol=symbol,
                                    history_db_path=history_db_path)

    script = os.path.join(root, "scripts", "trade_stats.py")
    fd, jpath = tempfile.mkstemp(suffix=".json", prefix="xemm_stats_")
    os.close(fd)
    cmd = [sys.executable, script, "--since", since, "--json", jpath]
    if until:
        cmd += ["--until", until]
    # Pin the capital base to the signed live equity incl. the Aster USDT balance, so return.capital
    # (the dashboard's headline equity + the return%/CAGR/today-P&L% denominator) reflects the whole
    # account and matches the fast headline calculation for this refresh.
    try:
        ts = load_trade_stats(root)
        roles = ts.aster_roles()
        hl_user = ts.load_env("hyperliquid.env")["subaccount_address"]
        cap = aster_equity_full(ts, roles) + float(ts.hl_state(hl_user)[0])
        if cap > 0:
            cmd += ["--capital", f"{cap:.8f}"]
    except (Exception, SystemExit):
        pass  # fall back to trade_stats' default capital (USDC/USDF + HL) on any venue/creds error
    try:
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                           text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        _rm(jpath)
        return {"ok": False, "error": f"trade_stats.py timed out after {timeout}s", "since": since}
    except (Exception, SystemExit) as e:  # SystemExit: trade_stats._req exits on request failure
        _rm(jpath)
        return {"ok": False, "error": repr(e), "since": since}

    if not os.path.exists(jpath) or os.path.getsize(jpath) == 0:
        # trade_stats exits early (no JSON) when the window has zero trades.
        _rm(jpath)
        msg = (r.stderr or "").strip()
        if r.returncode == 0:
            return {"ok": True, "empty": True, "since": since,
                    "note": "no trades in window yet", "raw": None}
        return {"ok": False, "error": (msg or f"trade_stats exited {r.returncode}")[:400], "since": since}

    try:
        with open(jpath) as f:
            d = json.load(f)
    finally:
        _rm(jpath)

    d["ok"] = True
    d["empty"] = False
    d["hedge_venue"] = "hyperliquid"
    d["hedge_display"] = "Hyperliquid"
    d["derived"] = _derive(d)
    return d


def _heavy_stats_lighter(root: str, since: str, until: str | None = None,
                         coin: str = "HYPE", symbol: str = "HYPEUSDT",
                         history_db_path: str | None = None) -> dict:
    ts = load_trade_stats(root)
    venue = get_hedge_venue(root, "lighter", coin, symbol)
    history_db = _raw_history_db(history_db_path)
    history_meta = {
        "path": history_db_path,
        "aster_added": 0, "hedge_added": 0,
        "aster_archived": 0, "hedge_archived": 0,
    }
    since_ms = ts.parse_since(since)
    until_ms = ts.parse_since(until) if until else int(time.time() * 1000)
    if until_ms <= since_ms:
        return {"ok": False, "error": "until must be after since", "since": since}
    end_is_now = until is None or until_ms >= int(time.time() * 1000) - 120_000

    roles = ts.aster_roles()
    try:
        a_symbols = ts.resolve_aster_symbols([coin], {symbol.upper()})
    except Exception:
        a_symbols = {symbol.upper()}
    try:
        a_symbols |= set(ts.aster_positions(roles).keys())
    except Exception:
        pass

    fetch_warnings = []
    aster_all = []
    for sym in sorted(a_symbols):
        try:
            aster_all.extend(_fetch_aster_trades_windowed(
                ts, sym, since_ms - ts.CUM_LOOKBACK_MS, until_ms, roles))
        except (Exception, SystemExit) as e:
            fetch_warnings.append(f"Aster {sym} trades: {e!r}")
            continue
    history_meta["aster_added"] = _archive_raw_trades(
        history_db, "aster", aster_all, _aster_trade_key, _aster_trade_time, _aster_trade_market)
    archived_aster = _load_raw_trades(
        history_db, "aster", since_ms - ts.CUM_LOOKBACK_MS, until_ms, a_symbols)
    history_meta["aster_archived"] = len(archived_aster)
    aster_all = _merge_raw_trades(
        aster_all, archived_aster, _aster_trade_key, _aster_trade_time, _aster_trade_market)
    aster_all.sort(key=lambda t: (int(t.get("time", 0)), int(t.get("id", 0))))
    aster_trades = [t for t in aster_all if since_ms <= int(t.get("time", 0)) <= until_ms]
    aster_makers = [t for t in aster_trades if t.get("maker")]

    lighter_trades = []
    try:
        lighter_trades = venue.trades(since_ms, until_ms, limit=100)
    except Exception as e:
        fetch_warnings.append(f"{venue.display_name} trades: {e!r}")
        lighter_trades = []
    lighter_market = {str(venue.market_id)}
    history_meta["hedge_added"] = _archive_raw_trades(
        history_db, "lighter", lighter_trades, _lighter_trade_key,
        _lighter_trade_time, _lighter_trade_market)
    archived_lighter = _load_raw_trades(history_db, "lighter", since_ms, until_ms, lighter_market)
    history_meta["hedge_archived"] = len(archived_lighter)
    lighter_trades = _merge_raw_trades(
        lighter_trades, archived_lighter, _lighter_trade_key, _lighter_trade_time, _lighter_trade_market)
    hedge_fills = [f for f in (venue.to_fill(t) for t in lighter_trades) if f]

    if not aster_trades and not hedge_fills:
        return {"ok": True, "empty": True, "since": since,
                "note": "no trades in window yet", "raw": None,
                "hedge_venue": venue.name, "hedge_display": venue.display_name,
                "history": history_meta}

    cum_map = ts.reconstruct_cum_filled(aster_all)
    rounds, primary_used, fallback_used = _match_lighter_rounds(ts, aster_makers, hedge_fills, cum_map)

    a_realized = sum(Decimal(str(t.get("realizedPnl", "0"))) for t in aster_trades)
    a_comm = sum(_aster_lighter_commission(t) for t in aster_trades)
    h_pnl = sum(Decimal(str(fl.get("closedPnl", "0"))) for fl in hedge_fills)
    h_fee = sum(Decimal(str(fl.get("fee", "0"))) for fl in hedge_fills)
    net_realized = a_realized - a_comm + h_pnl - h_fee
    gross = a_realized + h_pnl
    fees = a_comm + h_fee

    try:
        a_pos = ts.aster_positions(roles)
    except Exception:
        a_pos = {}
    try:
        a_eq = Decimal(str(aster_equity_full(ts, roles)))
    except Exception:
        a_eq = Decimal(0)
    try:
        h_eq_float, h_pos = venue.state()
        h_eq = Decimal(str(h_eq_float))
    except Exception:
        h_eq, h_pos = Decimal(0), {}
    unrealized = sum((u for _, u in a_pos.values()), Decimal(0)) + sum((u for _, u in h_pos.values()), Decimal(0))
    mtm = (net_realized + unrealized) if end_is_now else None

    a_flow, h_flow = {}, {}
    for t in aster_trades:
        c = _coin_of(t.get("symbol", ""))
        q = Decimal(str(t.get("qty", "0")))
        a_flow[c] = a_flow.get(c, Decimal(0)) + (q if t.get("side") == "BUY" else -q)
    for fl in hedge_fills:
        c = fl.get("coin", coin)
        q = Decimal(str(fl.get("sz", "0")))
        h_flow[c] = h_flow.get(c, Decimal(0)) + (q if fl.get("side") == "B" else -q)

    px_now = {}
    try:
        px_now = {k: Decimal(str(v)) for k, v in venue.mids().items()}
    except Exception:
        pass
    warnings = fetch_warnings[:]
    for c in sorted(set(a_flow) | set(h_flow)):
        px = px_now.get(c, Decimal(0))
        residual = a_flow.get(c, Decimal(0)) + h_flow.get(c, Decimal(0))
        if px and abs(residual * px) > Decimal(str(getattr(ts, "FLAT_EPS_USD", 1.0))):
            warnings.append(f"{c}: in-window Aster+{venue.display_name} flow leaves residual {float(residual):+.4f}")

    volume = sum(abs(Decimal(str(t.get("quoteQty", "0")))) for t in aster_trades)
    per_coin: dict[str, dict[str, Decimal | int]] = {}

    def coin_row(c):
        return per_coin.setdefault(c, {"a_realized": Decimal(0), "a_comm": Decimal(0),
                                       "h_pnl": Decimal(0), "h_fee": Decimal(0),
                                       "makers": 0, "vol": Decimal(0)})

    for t in aster_trades:
        d = coin_row(_coin_of(t.get("symbol", "")))
        d["a_realized"] += Decimal(str(t.get("realizedPnl", "0")))
        d["a_comm"] += _aster_lighter_commission(t)
        d["vol"] += abs(Decimal(str(t.get("quoteQty", "0"))))
        if t.get("maker"):
            d["makers"] += 1
    for fl in hedge_fills:
        d = coin_row(fl.get("coin", coin))
        d["h_pnl"] += Decimal(str(fl.get("closedPnl", "0")))
        d["h_fee"] += Decimal(str(fl.get("fee", "0")))

    priced = [r for r in rounds if r.get("round_net") is not None]
    wins = [r for r in priced if r["round_net"] > 0]
    win_rate = (len(wins) / len(priced)) if priced else None
    primary = [r for r in rounds if r.get("hedge_method") == "primary-client-id"]
    fallback = [r for r in rounds if r.get("hedge_method") == "fallback-time"]
    unhedged = [r for r in rounds if r.get("hedge_method") is None]
    lat_all = sorted(x for x in (r.get("latency_ms") for r in rounds) if x is not None and x >= 0)
    neg_lat = [x for x in (r.get("latency_ms") for r in rounds) if x is not None and x < 0]

    nonprimary_detail = []
    for fl in hedge_fills:
        if id(fl) in primary_used:
            continue
        tag = "fallback" if id(fl) in fallback_used else "manual/unmatched"
        nonprimary_detail.append({
            "time": ts.ms_to_str(int(fl["time"])), "time_ms": int(fl["time"]),
            "coin": fl.get("coin", "?"), "side": fl.get("side", "?"),
            "sz": fl.get("sz", "?"), "px": fl.get("px", "?"),
            "client_id": fl.get("client_id") or "(none)", "tag": tag,
            "fee": fl.get("fee", "?"), "closedPnl": fl.get("closedPnl", "?"),
        })

    times = [int(t["time"]) for t in aster_trades] + [int(fl["time"]) for fl in hedge_fills]
    span_s = (max(times) - min(times)) / 1000 if len(times) >= 2 else 0
    capital = a_eq + h_eq
    ret = float(net_realized / capital) if capital > 0 else None
    cagr = ts.projected_cagr(ret, span_s) if ret is not None else None

    out = {
        "ok": True, "empty": False,
        "hedge_venue": venue.name, "hedge_display": venue.display_name,
        "history": history_meta,
        "window": {"since_ms": since_ms, "until_ms": until_ms,
                   "since": ts.ms_to_str(since_ms), "until": ts.ms_to_str(until_ms), "end_is_now": end_is_now},
        "boundary_warnings": warnings,
        "pnl": {"net_realized": float(net_realized), "gross": float(gross), "fees": float(fees),
                "aster_realized": float(a_realized), "aster_comm": float(a_comm),
                "hl_closed": float(h_pnl), "hl_fee": float(h_fee),
                "hedge_closed": float(h_pnl), "hedge_fee": float(h_fee),
                "unrealized": (float(unrealized) if end_is_now else None),
                "mark_to_market": (float(mtm) if mtm is not None else None)},
        "activity": {"aster_trades": len(aster_trades), "aster_makers": len(aster_makers),
                     "hl_fills": len(hedge_fills), "hedge_fills": len(hedge_fills),
                     "rounds": len(rounds), "volume": float(volume), "span_hours": span_s / 3600},
        "hedge_quality": {"primary": len(primary), "fallback": len(fallback), "unhedged": len(unhedged),
                          "hl_primary": len(primary), "hl_fallback": len(fallback),
                          "hl_other_cloid": 0, "hl_nocloid": max(0, len(hedge_fills) - len(primary) - len(fallback)),
                          "hedge_primary": len(primary), "hedge_fallback": len(fallback),
                          "hedge_other_client_id": 0,
                          "hedge_noclient": max(0, len(hedge_fills) - len(primary) - len(fallback)),
                          "nonprimary_detail": nonprimary_detail},
        "rounds_econ": {"win_rate": win_rate, "wins": len(wins), "priced": len(priced),
                         "round_net_sum": float(sum((r["round_net"] for r in priced), Decimal(0))),
                         "round_gross_sum": float(sum((r["basis"] * r["qty"] for r in priced if r["basis"] is not None), Decimal(0))),
                         "round_fee_sum": float(sum((r["aster_comm"] + r["hedge_fee"] for r in priced), Decimal(0)))},
        "latency_ms_primary": lat_all, "latency_neg_skew": neg_lat,
        "return": {"capital": float(capital), "period_return": ret, "span_seconds": span_s,
                   "projected_cagr": (None if cagr is None else (cagr if cagr != float("inf") else "inf"))},
        "rounds": [{k: (float(v) if isinstance(v, Decimal) else v) for k, v in r.items()} for r in rounds],
        "positions": {
            "aster": {sym: float(qty) for sym, (qty, _) in a_pos.items()},
            "hl": {c: float(qty) for c, (qty, _) in h_pos.items()},
            "hedge": {c: float(qty) for c, (qty, _) in h_pos.items()},
        } if end_is_now else None,
    }
    out["derived"] = _derive(out)
    return out


def _fetch_aster_trades_windowed(ts, symbol, start_ms: int, until_ms: int, roles) -> list[dict]:
    """Fetch Aster userTrades over long windows without tripping exchange range caps."""
    out: list[dict] = []
    seen = set()
    cur = int(start_ms)
    end = int(until_ms)
    while cur <= end:
        chunk_end = min(end, cur + _ASTER_TRADE_WINDOW_MS - 1)
        for t in ts.fetch_aster_trades(symbol, cur, chunk_end, roles):
            key = t.get("id")
            if key in seen:
                continue
            seen.add(key)
            out.append(t)
        cur = chunk_end + 1
    out.sort(key=lambda t: (int(t.get("time", 0)), int(t.get("id", 0))))
    return out


def _raw_history_db(path: str | None):
    if not path:
        return None
    ap = os.path.abspath(path)
    if ap in _HISTORY_DBS:
        return _HISTORY_DBS[ap]
    try:
        d = os.path.dirname(ap)
        if d:
            os.makedirs(d, exist_ok=True)
        conn = sqlite3.connect(ap, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("""CREATE TABLE IF NOT EXISTS raw_trades (
            venue TEXT NOT NULL,
            market TEXT NOT NULL,
            trade_key TEXT NOT NULL,
            ts INTEGER NOT NULL,
            payload TEXT NOT NULL,
            first_seen_ms INTEGER NOT NULL,
            PRIMARY KEY (venue, market, trade_key)
        )""")
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_raw_trades_venue_market_ts
            ON raw_trades (venue, market, ts)""")
        conn.commit()
        _HISTORY_DBS[ap] = conn
        return conn
    except sqlite3.Error as e:
        print(f"[archive] raw trade DB open failed ({ap}): {e!r}", file=sys.stderr)
        return None


def _archive_raw_trades(conn, venue: str, trades: list[dict], key_fn, time_fn, market_fn) -> int:
    if conn is None or not trades:
        return 0
    now_ms = int(time.time() * 1000)
    added = 0
    for t in trades:
        market = str(market_fn(t) or "")
        key = str(key_fn(t) or "")
        ts = int(time_fn(t) or 0)
        if not market or not key or ts <= 0:
            continue
        try:
            exists = conn.execute(
                "SELECT 1 FROM raw_trades WHERE venue=? AND market=? AND trade_key=?",
                (venue, market, key),
            ).fetchone()
            if exists:
                continue
            payload = json.dumps(t, sort_keys=True, separators=(",", ":"), default=str)
            cur = conn.execute(
                """INSERT OR IGNORE INTO raw_trades
                   (venue, market, trade_key, ts, payload, first_seen_ms)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (venue, market, key, ts, payload, now_ms),
            )
            if cur.rowcount:
                added += 1
        except (TypeError, ValueError, sqlite3.Error) as e:
            print(f"[archive] raw {venue} trade skipped: {e!r}", file=sys.stderr)
            continue
    if added:
        try:
            conn.commit()
        except sqlite3.Error as e:
            print(f"[archive] raw trade commit failed: {e!r}", file=sys.stderr)
    return added


def _load_raw_trades(conn, venue: str, start_ms: int, until_ms: int, markets) -> list[dict]:
    if conn is None:
        return []
    market_list = sorted(str(m) for m in (markets or []) if str(m))
    if not market_list:
        return []
    placeholders = ",".join("?" for _ in market_list)
    params = [venue, *market_list, int(start_ms), int(until_ms)]
    try:
        rows = conn.execute(
            f"""SELECT payload FROM raw_trades
                WHERE venue=? AND market IN ({placeholders}) AND ts BETWEEN ? AND ?
                ORDER BY ts ASC, trade_key ASC""",
            params,
        ).fetchall()
    except sqlite3.Error as e:
        print(f"[archive] raw {venue} load failed: {e!r}", file=sys.stderr)
        return []
    out = []
    for (payload,) in rows:
        try:
            row = json.loads(payload)
            if isinstance(row, dict):
                out.append(row)
        except (TypeError, json.JSONDecodeError):
            continue
    return out


def _merge_raw_trades(live: list[dict], archived: list[dict], key_fn, time_fn, market_fn) -> list[dict]:
    merged = {}
    for t in archived:
        key = (str(market_fn(t) or ""), str(key_fn(t) or ""))
        if key[0] and key[1]:
            merged[key] = t
    for t in live:
        key = (str(market_fn(t) or ""), str(key_fn(t) or ""))
        if key[0] and key[1]:
            merged[key] = t
    return sorted(merged.values(), key=lambda t: (int(time_fn(t) or 0), str(key_fn(t) or "")))


def _aster_trade_key(t: dict) -> str:
    return str(t.get("id") or "")


def _aster_trade_time(t: dict) -> int:
    try:
        return int(t.get("time") or 0)
    except (TypeError, ValueError):
        return 0


def _aster_trade_market(t: dict) -> str:
    return str(t.get("symbol") or "").upper()


def _lighter_trade_key(t: dict) -> str:
    return str(t.get("trade_id_str") or t.get("trade_id") or "")


def _lighter_trade_time(t: dict) -> int:
    try:
        return int(t.get("timestamp") or 0)
    except (TypeError, ValueError):
        return 0


def _lighter_trade_market(t: dict) -> str:
    return str(t.get("market_id") or "")


def _match_lighter_rounds(ts, aster_makers, hedge_fills, cum_map):
    used = set()
    primary_used = set()
    fallback_used = set()
    rounds = []
    by_client: dict[str, list[dict]] = {}
    for f in hedge_fills:
        cid = str(f.get("client_id") or "").lower()
        if cid:
            by_client.setdefault(cid, []).append(f)

    for t in aster_makers:
        coin = _coin_of(t["symbol"])
        a_qty = Decimal(str(t["qty"]))
        a_px = Decimal(str(t["price"]))
        a_side = t["side"]
        a_time = int(t["time"])
        cumf = cum_map.get((t["orderId"], t["id"]), a_qty)
        expect_hex = ts.hedge_cloid_hex(t["orderId"], t["id"], ts.cum_scaled(cumf))
        expect_int = str(int(expect_hex, 16))
        expect_lo64 = str(int(expect_hex[-16:], 16))
        hedge_matches, method = [], None
        fresh = [f for key in (expect_hex.lower(), expect_int, expect_lo64)
                 for f in by_client.get(key, []) if id(f) not in used]
        if fresh:
            hedge_matches, method = fresh, "primary-client-id"
            for f in fresh:
                used.add(id(f))
                primary_used.add(id(f))
        else:
            want_buy = (a_side == "SELL")
            best = None
            for f in hedge_fills:
                if id(f) in used or f.get("coin") != coin or (f.get("side") == "B") != want_buy:
                    continue
                dt = int(f["time"]) - a_time
                if dt < -1500 or dt > 60_000:
                    continue
                if Decimal(str(f["sz"])) < a_qty / 2:
                    continue
                if best is None or dt < best[0]:
                    best = (dt, f)
            if best is not None:
                hedge_matches, method = [best[1]], "fallback-time"
                used.add(id(best[1]))
                fallback_used.add(id(best[1]))

        hsz = sum(Decimal(str(f["sz"])) for f in hedge_matches)
        hfee = sum(Decimal(str(f.get("fee", "0"))) for f in hedge_matches)
        hpnl = sum(Decimal(str(f.get("closedPnl", "0"))) for f in hedge_matches)
        h_first = min((int(f["time"]) for f in hedge_matches), default=None)
        hpx = (sum(Decimal(str(f["px"])) * Decimal(str(f["sz"])) for f in hedge_matches) / hsz) if hsz > 0 else None
        a_comm = _aster_lighter_commission(t)
        basis = None
        round_net = None
        if hpx is not None:
            basis = (a_px - hpx) if a_side == "SELL" else (hpx - a_px)
            round_net = basis * a_qty - hfee - a_comm
        rounds.append({
            "coin": coin, "aster_side": a_side, "qty": a_qty, "aster_px": a_px, "aster_time": a_time,
            "order_id": t["orderId"], "trade_id": t["id"], "aster_comm": a_comm,
            "hedge_method": method, "hedge_sz": hsz, "hedge_px": hpx, "hedge_fee": hfee,
            "hedge_pnl": hpnl, "hedge_time": h_first,
            "latency_ms": (h_first - a_time) if h_first is not None else None,
            "basis": basis, "round_net": round_net,
        })
    return rounds, primary_used, fallback_used


def _derive(d: dict) -> dict:
    """Compute the headline net P&L the way pnl.py does, plus the per-round win/loss feed."""
    rounds = d.get("rounds", []) or []
    pnl = d.get("pnl", {}) or {}
    pos = d.get("positions")            # trade_stats emits None for a historical (--until) window

    priced = [r for r in rounds if r.get("round_net") is not None]
    round_net_sum = sum(r["round_net"] for r in priced) if priced else None
    wins = [r for r in priced if r["round_net"] > 0]

    # neutral if every coin's aster+hl nets to ~0 (matches pnl.py threshold 0.001). When positions
    # are None (historical window: mark_to_market is also None) we CANNOT confirm neutrality, so we
    # must NOT default to True — fall back to mark-to-market exactly as pnl.py does.
    if pos is None:
        neutral = False
    else:
        neutral = True
        coins = sorted(set(c.replace("USDT", "") for c in pos.get("aster", {})) | set(pos.get("hl", {})))
        for c in coins:
            if abs(_f(pos.get("aster", {}).get(c + "USDT", 0)) + _f(pos.get("hl", {}).get(c, 0))) >= 0.001:
                neutral = False
                break

    if neutral and round_net_sum is not None:
        net_pnl = round_net_sum
        net_pnl_basis = "per-round matched (delta neutral)"
    else:
        net_pnl = pnl.get("mark_to_market")
        net_pnl_basis = "mark-to-market (realized + unrealized)"

    # per-round feed (newest first), each tagged win/loss for the trade-trigger notifications
    feed = []
    for r in sorted(priced, key=lambda x: x.get("aster_time", 0), reverse=True):
        feed.append({
            "key": f'{r.get("order_id")}-{r.get("trade_id")}',
            "order_id": str(r.get("order_id")), "trade_id": str(r.get("trade_id")),
            "coin": r.get("coin"), "side": r.get("aster_side"),
            "qty": _f(r.get("qty")), "price": _f(r.get("aster_px")),
            "net": _f(r.get("round_net")), "win": r["round_net"] > 0,
            "time": r.get("aster_time"), "latency_ms": r.get("latency_ms"),
            "hedge_method": r.get("hedge_method"),
            "basis_bps": (round(_f(r.get("basis")) / _f(r.get("aster_px")) * 1e4, 2)
                          if r.get("basis") is not None and _f(r.get("aster_px")) else None),
        })

    return {
        "net_pnl": net_pnl,
        "net_pnl_basis": net_pnl_basis,
        "round_net_sum": round_net_sum,
        "neutral": neutral,
        "wins": len(wins),
        "priced": len(priced),
        "win_rate": (len(wins) / len(priced)) if priced else None,
        "feed": feed,
    }


# ----------------------------------------------------------------- price series -------------
def seed_prices(root: str, coin: str, symbol: str, minutes: int = 90, hedge_venue_name: str | None = None) -> list:
    """Seed the chart with the last `minutes` of 1-minute closes from BOTH venues, merged by
    minute timestamp. Public endpoints only (no signing). Returns [{t, aster, hl}] (either may be None)."""
    ts = load_trade_stats(root)
    venue = get_hedge_venue(root, hedge_venue_name, coin, symbol)
    now = int(time.time() * 1000)
    start = now - minutes * 60_000
    aster, hl = {}, {}
    try:
        kl = ts.aster_public("/fapi/v1/klines", symbol=symbol, interval="1m", limit=min(minutes + 5, 1000))
        aster = {int(k[0]): round(_f(k[4]), 5) for k in (kl or [])}
    except (Exception, SystemExit):  # SystemExit: trade_stats._req exits on request failure
        pass
    try:
        hl = venue.candles(coin, start, now)
    except (Exception, SystemExit):  # SystemExit: trade_stats._req exits on request failure
        pass
    keys = sorted(k for k in (set(aster) | set(hl)) if k >= start)
    return [{"t": k, "aster": aster.get(k), "hl": hl.get(k),
             "hedge": hl.get(k), "hedge_venue": venue.name} for k in keys]


def price_tick(root: str, coin: str, symbol: str, hedge_venue_name: str | None = None) -> dict:
    """One live mid for each venue (Aster bookTicker mid, HL allMids). Public; cheap enough for 5s."""
    ts = load_trade_stats(root)
    venue = get_hedge_venue(root, hedge_venue_name, coin, symbol)
    a = h = None
    try:
        bt = ts.aster_public("/fapi/v1/ticker/bookTicker", symbol=symbol)
        bid, ask = _f(bt.get("bidPrice")), _f(bt.get("askPrice"))
        if bid and ask:
            a = round((bid + ask) / 2, 5)
    except (Exception, SystemExit):  # SystemExit: trade_stats._req exits on request failure
        pass
    try:
        h = venue.mid(coin)
    except (Exception, SystemExit):  # SystemExit: trade_stats._req exits on request failure
        pass
    return {"t": int(time.time() * 1000), "aster": a, "hl": h,
            "hedge": h, "hedge_venue": venue.name}


def _rm(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


if __name__ == "__main__":  # debug: python collectors.py [since]
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    print("== fast ==")
    print(json.dumps(fast_snapshot(root), indent=2, default=str))
    since = sys.argv[1] if len(sys.argv) > 1 else "2026-06-16 21:57:00"
    print("== heavy ==")
    print(json.dumps(heavy_stats(root, since), indent=2, default=str))
