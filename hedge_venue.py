#!/usr/bin/env python3
"""Hedge venue adapters for the dashboard.

The dashboard historically treated the hedge leg as Hyperliquid and exposed it under the
`hl` wire key. These adapters keep that compatibility while allowing the data source to be
selected at runtime.
"""
from __future__ import annotations

import asyncio
import os
import time
from decimal import Decimal
from typing import Any

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
LIGHTER_BASE = "https://mainnet.zklighter.elliot.ai"
LIGHTER_WS = "wss://mainnet.zklighter.elliot.ai/stream"


def load_env_any(root: str, name: str) -> dict[str, str]:
    """Load an exchange env file from the trading root, falling back to this dashboard folder."""
    for path in (os.path.join(root, name), os.path.join(HERE, name)):
        if not os.path.exists(path):
            continue
        out: dict[str, str] = {}
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
        return out
    raise FileNotFoundError(f"{name} not found under {root!r} or {HERE!r}")


def _f(x: Any) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def _d(x: Any) -> Decimal:
    try:
        return Decimal(str(x or "0"))
    except Exception:
        return Decimal(0)


def _run(coro):
    """Run a short SDK coroutine from the synchronous dashboard refresh threads."""
    return asyncio.run(coro)


class HyperliquidVenue:
    name = "hyperliquid"
    display_name = "Hyperliquid"
    short_name = "HL"

    def __init__(self, root: str, ts, coin: str = "HYPE", symbol: str = "HYPEUSDT"):
        self.root = root
        self.ts = ts
        self.coin = coin
        self.symbol = symbol

    @property
    def account_label(self) -> str:
        return self.ts.load_env("hyperliquid.env")["subaccount_address"]

    def mids(self) -> dict[str, float]:
        return {k: _f(v) for k, v in self.ts.hl_post({"type": "allMids"}).items()}

    def state(self):
        eq, pos = self.ts.hl_state(self.account_label)
        return float(eq), pos

    def open_orders(self, mids: dict[str, float]) -> list[dict]:
        orders = []
        for o in self.ts.hl_post({"type": "frontendOpenOrders", "user": self.account_label}) or []:
            coin = o.get("coin", "")
            px = _f(o.get("limitPx"))
            mid = mids.get(coin, 0.0)
            dist = ((px - mid) / mid * 1e4) if (mid and px) else None
            orders.append({
                "venue": "hl", "venue_name": self.display_name, "hedge_venue": self.name,
                "coin": coin, "side": ("BUY" if o.get("side") == "B" else "SELL"),
                "price": px, "qty": _f(o.get("sz")),
                "dist_bps": (round(dist, 1) if dist is not None else None),
                "age_s": (round((time.time() * 1000 - _f(o.get("timestamp"))) / 1000) if o.get("timestamp") else None),
            })
        return orders

    def candles(self, coin: str, start_ms: int, end_ms: int) -> dict[int, float]:
        cs = self.ts.hl_post({"type": "candleSnapshot",
                              "req": {"coin": coin, "interval": "1m", "startTime": start_ms, "endTime": end_ms}})
        return {int(c["t"]): round(_f(c["c"]), 5) for c in (cs or [])}

    def mid(self, coin: str) -> float | None:
        return round(_f(self.ts.hl_post({"type": "allMids"}).get(coin)), 5) or None


class LighterVenue:
    name = "lighter"
    display_name = "Lighter"
    short_name = "Lighter"

    def __init__(self, root: str, ts=None, coin: str = "HYPE", symbol: str = "HYPEUSDT"):
        self.root = root
        self.ts = ts
        self.coin = coin
        self.symbol = symbol
        self.env = load_env_any(root, "lighter.env")
        self.base_url = (self.env.get("LIGHTER_BASE_URL") or self.env.get("BASE_URL") or LIGHTER_BASE).rstrip("/")
        self.ws_url = self.env.get("LIGHTER_WS_URL") or self.env.get("WEBSOCKET_URL") or LIGHTER_WS
        self.account_index = int(self.env.get("LIGHTER_ACCOUNT_INDEX") or self.env.get("ACCOUNT_INDEX") or "0")
        self.api_key_index = int(self.env.get("LIGHTER_API_KEY_INDEX") or self.env.get("API_KEY_INDEX") or "0")
        self.api_key_public_key = self.env.get("LIGHTER_API_KEY_PUBLIC_KEY") or self.env.get("API_KEY_PUBLIC_KEY")
        self.wallet_address = self.env.get("LIGHTER_WALLET_ADDRESS") or self.env.get("WALLET_ADDRESS")
        self.market_symbol = (self.env.get("MARKET_SYMBOL") or coin or symbol.replace("USDT", "")).upper()
        self.session = requests.Session()
        self._market_cache: tuple[float, dict] | None = None

    @property
    def account_label(self) -> str:
        return str(self.account_index)

    def _get(self, path: str, params: dict | None = None, timeout: float = 12.0) -> dict:
        r = self.session.get(self.base_url + path, params=params or {}, timeout=timeout,
                             headers={"User-Agent": "xemm-dashboard"})
        r.raise_for_status()
        return r.json()

    def market(self) -> dict:
        now = time.time()
        if self._market_cache and now - self._market_cache[0] < 600:
            return self._market_cache[1]
        d = self._get("/api/v1/orderBooks")
        books = d.get("order_books") or d.get("orderBooks") or []
        wanted = {self.market_symbol, self.coin.upper(), self.symbol.upper().replace("USDT", "")}
        match = next((o for o in books if str(o.get("symbol", "")).upper() in wanted), None)
        if not match:
            raise RuntimeError(f"Lighter market {self.market_symbol!r} not found")
        self._market_cache = (now, match)
        return match

    @property
    def market_id(self) -> int:
        return int(self.market().get("market_id"))

    def bbo(self) -> tuple[float | None, float | None]:
        d = self._get("/api/v1/orderBookOrders", {"market_id": self.market_id, "limit": 1})
        bids = d.get("bids") or []
        asks = d.get("asks") or []
        bid = _f(bids[0].get("price")) if bids else 0.0
        ask = _f(asks[0].get("price")) if asks else 0.0
        return (bid or None), (ask or None)

    def mids(self) -> dict[str, float]:
        bid, ask = self.bbo()
        mid = round((bid + ask) / 2, 5) if bid and ask else self.mid(self.coin)
        return {self.coin.upper(): mid} if mid else {}

    def mid(self, coin: str | None = None) -> float | None:
        try:
            bid, ask = self.bbo()
            if bid and ask:
                return round((bid + ask) / 2, 5)
        except Exception:
            pass
        try:
            d = self._get("/api/v1/orderBookDetails", {"market_id": self.market_id})
            rows = d.get("order_book_details") or []
            if rows:
                px = _f(rows[0].get("last_trade_price"))
                return round(px, 5) if px else None
        except Exception:
            pass
        return None

    def account(self) -> dict:
        d = self._get("/api/v1/account", {"by": "index", "value": str(self.account_index)})
        accounts = d.get("accounts") or []
        if not accounts:
            raise RuntimeError(f"Lighter account {self.account_index} not found")
        return accounts[0]

    def state(self):
        acc = self.account()
        equity = _f(acc.get("total_asset_value") or acc.get("cross_asset_value")
                    or acc.get("collateral") or acc.get("available_balance"))
        pos: dict[str, tuple[Decimal, Decimal]] = {}
        for p in acc.get("positions") or []:
            raw = _d(p.get("position"))
            sign = int(_f(p.get("sign")) or 0)
            qty = raw * Decimal(sign)
            if abs(qty) <= Decimal("1e-12"):
                continue
            sym = str(p.get("symbol") or self.market_symbol).upper()
            pos[sym] = (qty, _d(p.get("unrealized_pnl")))
        return equity, pos

    async def _auth_token_async(self) -> str | None:
        private_key = (self.env.get("LIGHTER_API_KEY_PRIVATE_KEY")
                       or self.env.get("LIGHTER_PRIVATE_KEY")
                       or self.env.get("API_KEY_PRIVATE_KEY"))
        if not private_key:
            return None

        import lighter
        signer = lighter.SignerClient(
            url=self.base_url,
            account_index=self.account_index,
            api_private_keys={self.api_key_index: private_key},
        )
        try:
            auth, err = signer.create_auth_token_with_expiry()
            if err:
                raise RuntimeError(err)
            return auth
        finally:
            close = getattr(signer, "close", None)
            if close:
                maybe = close()
                if hasattr(maybe, "__await__"):
                    await maybe

    def _auth_token(self) -> str | None:
        return _run(self._auth_token_async())

    def open_orders(self, mids: dict[str, float]) -> list[dict]:
        try:
            orders = self._sdk_active_orders()
        except Exception:
            return []
        out = []
        mid = mids.get(self.coin.upper()) or self.mid(self.coin) or 0.0
        for o in orders:
            px = _f(o.get("price"))
            dist = ((px - mid) / mid * 1e4) if (mid and px) else None
            is_ask = bool(o.get("is_ask")) if "is_ask" in o else str(o.get("side", "")).upper() == "SELL"
            out.append({
                "venue": "hl", "venue_name": self.display_name, "hedge_venue": self.name,
                "coin": str(o.get("symbol") or self.coin).upper(), "side": "SELL" if is_ask else "BUY",
                "price": px, "qty": _f(o.get("remaining_base_amount") or o.get("base_amount") or o.get("size")),
                "dist_bps": (round(dist, 1) if dist is not None else None),
                "age_s": None,
            })
        return out

    def _sdk_active_orders(self) -> list[dict]:
        async def fetch():
            import lighter
            api_client = lighter.ApiClient(lighter.Configuration(host=self.base_url))
            try:
                order_api = lighter.OrderApi(api_client)
                auth = await self._auth_token_async()
                if not auth:
                    return []
                resp = await order_api.account_active_orders(
                    authorization=auth,
                    account_index=self.account_index,
                    market_id=self.market_id,
                    _request_timeout=10,
                )
                return [o.model_dump(mode="json") for o in (getattr(resp, "orders", None) or [])]
            finally:
                await api_client.close()

        return _run(fetch())

    def candles(self, coin: str, start_ms: int, end_ms: int) -> dict[int, float]:
        d = self._get("/api/v1/candles", {
            "market_id": self.market_id,
            "resolution": "1m",
            "start_timestamp": int(start_ms // 1000),
            "end_timestamp": int(end_ms // 1000),
            "count_back": 500,
        })
        rows = d.get("c") or d.get("candles") or d.get("candlesticks") or []
        return {int(c["t"]): round(_f(c["c"]), 5) for c in rows if c.get("t") is not None}

    def trades(self, since_ms: int, until_ms: int, limit: int = 100) -> list[dict]:
        async def fetch():
            import lighter
            api_client = lighter.ApiClient(lighter.Configuration(host=self.base_url))
            try:
                order_api = lighter.OrderApi(api_client)
                auth = await self._auth_token_async()
                if not auth:
                    return []
                page_limit = max(1, min(int(limit), 100))
                cursor = None
                rows = []
                seen = set()
                for _ in range(500):
                    resp = await order_api.trades(
                        sort_by="timestamp",
                        sort_dir="desc",
                        limit=page_limit,
                        cursor=cursor,
                        market_id=self.market_id,
                        account_index=self.account_index,
                        authorization=auth,
                        _request_timeout=15,
                    )
                    batch = [t.model_dump(mode="json") for t in (getattr(resp, "trades", None) or [])]
                    if not batch:
                        break
                    oldest = None
                    for t in batch:
                        ts = int(t.get("timestamp") or 0)
                        oldest = ts if oldest is None else min(oldest, ts)
                        if not (since_ms <= ts <= until_ms):
                            continue
                        key = (t.get("trade_id"), t.get("tx_hash"), ts,
                               t.get("ask_order_id"), t.get("bid_order_id"))
                        if key in seen:
                            continue
                        seen.add(key)
                        rows.append(t)
                    cursor = getattr(resp, "next_cursor", None)
                    if not cursor or (oldest is not None and oldest < since_ms):
                        break
                rows.sort(key=lambda t: int(t.get("timestamp") or 0))
                return rows
            finally:
                await api_client.close()

        return _run(fetch())

    def fee_usd(self, trade: dict, account_is_ask: bool) -> Decimal:
        is_maker_ask = bool(trade.get("is_maker_ask"))
        account_is_maker = account_is_ask == is_maker_ask
        if not account_is_maker:
            return Decimal(0)
        raw = trade.get("maker_fee")
        if raw is None:
            return Decimal(0)
        val = _d(raw)
        return val / Decimal(100000) if abs(val) > Decimal("1") else val

    def to_fill(self, trade: dict) -> dict | None:
        account = int(self.account_index)
        is_ask = int(_f(trade.get("ask_account_id"))) == account
        is_bid = int(_f(trade.get("bid_account_id"))) == account
        if not is_ask and not is_bid:
            return None
        side = "A" if is_ask else "B"
        client_id = trade.get("ask_client_id") if is_ask else trade.get("bid_client_id")
        pnl = trade.get("ask_account_pnl") if is_ask else trade.get("bid_account_pnl")
        return {
            "coin": self.coin.upper(),
            "side": side,
            "sz": str(trade.get("size") or "0"),
            "px": str(trade.get("price") or "0"),
            "time": int(trade.get("timestamp") or 0),
            "fee": str(self.fee_usd(trade, is_ask)),
            "closedPnl": str(pnl or "0"),
            "client_id": str(client_id or ""),
            "trade_id": str(trade.get("trade_id") or ""),
            "hash": str(trade.get("tx_hash") or ""),
        }
