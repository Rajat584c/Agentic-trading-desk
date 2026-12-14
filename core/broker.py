"""Broker layer: a thin wrapper over alpaca-py plus an offline MockBroker with the same API.

Only the MCP server, the EOD job and the UI approval button talk to a broker.
All methods return plain dicts / DataFrames so results are easy to JSON-encode.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import numpy as np
import pandas as pd

from core.config import RECORDS_DIR, alpaca_credentials
from core.records import ET


def _num(x, default=0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def _retry(fn, attempts: int = 3, base_sleep: float = 2.0):
    """Retry on rate limits / transient network errors with exponential backoff."""
    last = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as e:  # alpaca raises APIError; requests raises ConnectionError
            last = e
            msg = str(e).lower()
            transient = any(t in msg for t in ("429", "rate limit", "timeout", "temporarily", "connection", "502", "503", "504"))
            if not transient or i == attempts - 1:
                raise
            time.sleep(base_sleep * (2 ** i))
    raise last  # pragma: no cover


class AlpacaBroker:
    mode = "alpaca"

    def __init__(self, member_id: str, settings: dict):
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.data.historical.news import NewsClient
        from alpaca.trading.client import TradingClient

        key, secret = alpaca_credentials(member_id)
        if not key or not secret:
            raise RuntimeError(f"Missing Alpaca keys for member {member_id}. Check .env")
        self.member_id = member_id
        self.settings = settings
        self.trading = TradingClient(key, secret, paper=True)  # paper is hard-coded on purpose
        self.data = StockHistoricalDataClient(key, secret)
        self.news = NewsClient(key, secret)
        self.feed = settings["data"].get("feed", "iex")

    # ---------------- market data
    def get_daily_bars(self, symbols: list[str], lookback_days: int) -> dict[str, pd.DataFrame]:
        from alpaca.data.enums import Adjustment, DataFeed
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        req = StockBarsRequest(
            symbol_or_symbols=list(symbols),          # ONE batched request for all symbols
            timeframe=TimeFrame.Day,
            start=datetime.now(timezone.utc) - timedelta(days=lookback_days),
            adjustment=Adjustment.ALL,
            feed=DataFeed(self.feed),
        )
        df = _retry(lambda: self.data.get_stock_bars(req)).df
        out: dict[str, pd.DataFrame] = {}
        if df is None or df.empty:
            return out
        for sym, g in df.groupby(level=0):
            g = g.droplevel(0)[["open", "high", "low", "close", "volume"]].astype(float)
            g.index = pd.to_datetime(g.index).tz_convert(ET).normalize().tz_localize(None)
            out[str(sym)] = g[~g.index.duplicated(keep="last")]
        return out

    def get_latest_prices(self, symbols: list[str]) -> dict[str, float]:
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockLatestTradeRequest

        req = StockLatestTradeRequest(symbol_or_symbols=list(symbols), feed=DataFeed(self.feed))
        res = _retry(lambda: self.data.get_stock_latest_trade(req))
        return {s: _num(t.price) for s, t in res.items()}

    def get_news(self, symbols: list[str], start: datetime, limit: int = 100) -> list[dict]:
        from alpaca.data.requests import NewsRequest

        items: list[dict] = []
        token = None
        while len(items) < limit:
            req = NewsRequest(symbols=",".join(symbols), start=start, limit=50, page_token=token,
                              exclude_contentless=False)
            res = _retry(lambda: self.news.get_news(req))
            data = getattr(res, "data", {}) or {}
            batch = data.get("news", []) if isinstance(data, dict) else []
            for n in batch:
                items.append({
                    "headline": getattr(n, "headline", ""), "summary": getattr(n, "summary", "") or "",
                    "symbols": list(getattr(n, "symbols", []) or []), "source": getattr(n, "source", ""),
                    "created_at": str(getattr(n, "created_at", "")), "url": getattr(n, "url", ""),
                })
            token = getattr(res, "next_page_token", None)
            if not token or not batch:
                break
        return items[:limit]

    # ---------------- account
    def get_clock(self) -> dict:
        c = _retry(self.trading.get_clock)
        return {"is_open": bool(c.is_open), "timestamp": str(c.timestamp),
                "next_open": str(c.next_open), "next_close": str(c.next_close)}

    def get_account(self) -> dict:
        a = _retry(self.trading.get_account)
        return {"equity": _num(a.equity), "last_equity": _num(a.last_equity), "cash": _num(a.cash),
                "buying_power": _num(a.buying_power), "status": str(a.status),
                "trading_blocked": bool(a.trading_blocked), "pattern_day_trader": bool(a.pattern_day_trader)}

    def get_positions(self) -> list[dict]:
        out = []
        for p in _retry(self.trading.get_all_positions):
            out.append({"symbol": p.symbol, "qty": _num(p.qty), "qty_available": _num(getattr(p, "qty_available", p.qty)),
                        "avg_entry_price": _num(p.avg_entry_price),
                        "current_price": _num(p.current_price), "market_value": _num(p.market_value),
                        "unrealized_pl": _num(p.unrealized_pl), "unrealized_plpc": _num(p.unrealized_plpc)})
        return out

    def get_open_orders(self, symbols: list[str] | None = None) -> list[dict]:
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest

        # nested=False lists bracket legs (stop / take-profit) as their own open orders
        req = GetOrdersRequest(status=QueryOrderStatus.OPEN, nested=False, symbols=symbols, limit=500)
        flat = []
        for o in _retry(lambda: self.trading.get_orders(req)):
            for x in [o] + list(o.legs or []):
                flat.append({"id": str(x.id), "symbol": x.symbol, "side": str(x.side.value),
                             "type": str(x.order_type.value if x.order_type else x.type.value),
                             "qty": _num(x.qty), "stop_price": _num(x.stop_price, None),
                             "limit_price": _num(x.limit_price, None), "status": str(x.status.value),
                             "order_class": str(x.order_class.value if x.order_class else "simple"),
                             "client_order_id": x.client_order_id})
        # Bracket legs (stop-loss / take-profit) belong to a parent that is already FILLED, so the "open"
        # query above does not return them. Walk recent parents with nested=True and keep their open legs.
        try:
            seen = {o["id"] for o in flat}
            live = {"new", "accepted", "held", "pending_new", "partially_filled", "pending_replace", "replaced"}
            req2 = GetOrdersRequest(status=QueryOrderStatus.ALL, nested=True, symbols=symbols, limit=500,
                                    after=datetime.now(timezone.utc) - timedelta(days=14))
            for o in _retry(lambda: self.trading.get_orders(req2)):
                for x in list(o.legs or []):
                    st = str(x.status.value)
                    if str(x.id) in seen or st not in live or st == "replaced":
                        continue
                    seen.add(str(x.id))
                    flat.append({"id": str(x.id), "symbol": x.symbol, "side": str(x.side.value),
                                 "type": str(x.order_type.value if x.order_type else x.type.value),
                                 "qty": _num(x.qty), "stop_price": _num(x.stop_price, None),
                                 "limit_price": _num(x.limit_price, None), "status": st,
                                 "order_class": "bracket", "client_order_id": x.client_order_id})
        except Exception:  # noqa: BLE001  never let the leg lookup break a run
            pass
        return flat

    def get_closed_orders(self, after: datetime) -> list[dict]:
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest

        flat, seen, until = [], set(), None
        for _ in range(20):  # page backwards in time, 500 orders per page
            req = GetOrdersRequest(status=QueryOrderStatus.CLOSED, after=after, until=until, nested=False,
                                   limit=500, direction="desc")
            page = _retry(lambda: self.trading.get_orders(req))
            for x in page:
                if str(x.id) in seen or _num(x.filled_qty) <= 0:
                    continue
                seen.add(str(x.id))
                flat.append({"id": str(x.id), "symbol": x.symbol, "side": str(x.side.value),
                             "type": str(x.order_type.value if x.order_type else ""),
                             "order_class": str(x.order_class.value if x.order_class else ""),
                             "filled_qty": _num(x.filled_qty), "filled_avg_price": _num(x.filled_avg_price),
                             "filled_at": str(x.filled_at), "status": str(x.status.value),
                             "client_order_id": x.client_order_id})
            if len(page) < 500:
                break
            until = min(x.submitted_at for x in page)
        return flat

    def get_portfolio_history(self, period: str = "1M") -> pd.DataFrame:
        from alpaca.trading.requests import GetPortfolioHistoryRequest

        h = _retry(lambda: self.trading.get_portfolio_history(GetPortfolioHistoryRequest(period=period, timeframe="1D")))
        df = pd.DataFrame({"timestamp": h.timestamp, "equity": h.equity, "profit_loss": h.profit_loss,
                           "profit_loss_pct": h.profit_loss_pct})
        df["date"] = pd.to_datetime(df["timestamp"], unit="s", utc=True).dt.tz_convert(ET).dt.date
        return df.dropna(subset=["equity"])

    # ---------------- orders
    def cancel_open_orders(self, symbol: str) -> int:
        n = 0
        for o in self.get_open_orders([symbol]):
            try:
                self.trading.cancel_order_by_id(o["id"])
                n += 1
            except Exception:
                pass  # legs are cancelled with their parent
        return n

    def submit_bracket(self, symbol, qty, stop_loss, take_profit, client_order_id) -> dict:
        from alpaca.trading.enums import OrderClass, OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest, StopLossRequest, TakeProfitRequest

        req = MarketOrderRequest(symbol=symbol, qty=qty, side=OrderSide.BUY, time_in_force=TimeInForce.GTC,
                                 order_class=OrderClass.BRACKET, client_order_id=client_order_id,
                                 take_profit=TakeProfitRequest(limit_price=round(take_profit, 2)),
                                 stop_loss=StopLossRequest(stop_price=round(stop_loss, 2)))
        return self._submit(req)

    def submit_market(self, symbol, qty, side, client_order_id) -> dict:
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest

        req = MarketOrderRequest(symbol=symbol, qty=qty, side=OrderSide(side), time_in_force=TimeInForce.DAY,
                                 client_order_id=client_order_id)
        return self._submit(req)

    def submit_limit(self, symbol, qty, side, limit_price, extended_hours, client_order_id) -> dict:
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import LimitOrderRequest

        req = LimitOrderRequest(symbol=symbol, qty=qty, side=OrderSide(side), time_in_force=TimeInForce.DAY,
                                limit_price=round(limit_price, 2), extended_hours=extended_hours,
                                client_order_id=client_order_id)
        return self._submit(req)

    def submit_stop(self, symbol, qty, stop_price, client_order_id, side: str = "sell") -> dict:
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import StopOrderRequest

        req = StopOrderRequest(symbol=symbol, qty=qty, side=OrderSide(side), time_in_force=TimeInForce.GTC,
                               stop_price=round(stop_price, 2), client_order_id=client_order_id)
        return self._submit(req)

    def submit_bracket_short(self, symbol, qty, stop_loss, take_profit, client_order_id) -> dict:
        """Short sale with a protective buy-stop above and a take-profit buy-limit below."""
        from alpaca.trading.enums import OrderClass, OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest, StopLossRequest, TakeProfitRequest

        req = MarketOrderRequest(symbol=symbol, qty=qty, side=OrderSide.SELL, time_in_force=TimeInForce.GTC,
                                 order_class=OrderClass.BRACKET, client_order_id=client_order_id,
                                 take_profit=TakeProfitRequest(limit_price=round(take_profit, 2)),
                                 stop_loss=StopLossRequest(stop_price=round(stop_loss, 2)))
        return self._submit(req)

    def can_short(self, symbol: str) -> tuple[bool, str]:
        acct = _retry(self.trading.get_account)
        if not getattr(acct, "shorting_enabled", False):
            return False, "shorting is disabled on this account"
        a = _retry(lambda: self.trading.get_asset(symbol))
        if not a.shortable:
            return False, "not shortable"
        if not a.easy_to_borrow:
            return False, "not easy to borrow"
        return True, "ok"

    def replace_stop(self, order_id: str, stop_price: float) -> dict:
        """Move an open stop order (standalone or a bracket's stop leg) to a new stop price."""
        from alpaca.trading.requests import ReplaceOrderRequest

        o = _retry(lambda: self.trading.replace_order_by_id(order_id, ReplaceOrderRequest(stop_price=round(stop_price, 2))),
                   attempts=2)
        return {"id": str(o.id), "status": str(o.status.value)}

    def cancel_order(self, order_id: str) -> None:
        _retry(lambda: self.trading.cancel_order_by_id(order_id), attempts=2)

    def close_position(self, symbol: str, fraction: float | None = None) -> dict:
        """Cancel the symbol's open orders (they lock shares), then close all or part of it."""
        from alpaca.trading.requests import ClosePositionRequest

        self.cancel_open_orders(symbol)
        opts = ClosePositionRequest(percentage=str(round(fraction * 100, 2))) if fraction else None
        last = None
        for _ in range(4):  # cancels are asynchronous, so shares can stay locked briefly
            try:
                o = self.trading.close_position(symbol, close_options=opts)
                return {"id": str(o.id), "status": str(o.status.value)}
            except Exception as e:
                last = e
                time.sleep(1.5)
        raise last

    def _submit(self, req) -> dict:
        o = _retry(lambda: self.trading.submit_order(req), attempts=2)
        return {"id": str(o.id), "status": str(o.status.value)}


# =====================================================================
class MockBroker:
    """Offline simulator: synthetic prices, instant fills, state saved to records/mock/.

    Lets you test the whole pipeline (MCP server, crew, UI, records) without Alpaca keys
    and outside market hours.  Set broker.mode: mock or BROKER_MODE=mock.
    """

    mode = "mock"

    def __init__(self, member_id: str, settings: dict):
        self.member_id = member_id
        self.settings = settings
        self.path = RECORDS_DIR / "mock" / f"member_{member_id}.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            self.state = json.loads(self.path.read_text())
        else:
            self.state = {"cash": 100000.0, "positions": {}, "orders": [], "history": []}

    def _save(self):
        self.path.write_text(json.dumps(self.state, indent=1, default=str))

    @staticmethod
    def _seed(symbol: str) -> int:
        return int(hashlib.md5(symbol.encode()).hexdigest()[:8], 16)

    def _series(self, symbol: str, days: int) -> pd.DataFrame:
        """Same synthetic path for a symbol every call (fixed 600-day history, sliced)."""
        rng = np.random.default_rng(self._seed(symbol))
        idx = pd.bdate_range(end=pd.Timestamp(datetime.now(ET).date()), periods=600)
        drift = rng.uniform(-0.0004, 0.0015)
        vol = rng.uniform(0.012, 0.03)
        rets = rng.normal(drift, vol, len(idx))
        close = rng.uniform(40, 600) * np.exp(np.cumsum(rets))
        spread = np.abs(rng.normal(0, vol, len(idx))) * close
        df = pd.DataFrame({"open": close * (1 + rng.normal(0, vol / 3, len(idx))),
                           "high": close + spread, "low": close - spread, "close": close,
                           "volume": rng.integers(200_000, 3_000_000, len(idx)).astype(float)}, index=idx)
        df["high"] = df[["open", "high", "close"]].max(axis=1)
        df["low"] = df[["open", "low", "close"]].min(axis=1)
        return df.tail(days)

    def get_daily_bars(self, symbols, lookback_days):
        n = int(lookback_days * 252 / 365)
        return {s: self._series(s, n) for s in symbols}

    def get_latest_prices(self, symbols):
        return {s: float(self._series(s, 5)["close"].iloc[-1]) for s in symbols}

    def get_news(self, symbols, start, limit=100):
        heads = ["{s} beats expectations, raises guidance", "Analysts upgrade {s} on strong demand",
                 "{s} faces regulatory probe", "{s} shares slip after downgrade", "{s} announces buyback"]
        out = []
        for s in symbols:
            rng = np.random.default_rng(self._seed(s) + datetime.now(ET).toordinal())
            for h in rng.choice(heads, size=int(rng.integers(0, 3)), replace=False):
                out.append({"headline": h.format(s=s), "summary": "", "symbols": [s], "source": "mock",
                            "created_at": datetime.now(ET).isoformat(), "url": ""})
        return out[:limit]

    def get_clock(self):
        is_open = os.getenv("MOCK_MARKET_OPEN", "true").lower() in ("1", "true", "yes")
        return {"is_open": is_open, "timestamp": datetime.now(ET).isoformat(), "next_open": "", "next_close": ""}

    def _mark(self):
        syms = list(self.state["positions"])
        px = self.get_latest_prices(syms) if syms else {}
        mv = sum(p["qty"] * px[s] for s, p in self.state["positions"].items())
        return px, mv

    def get_account(self):
        _, mv = self._mark()
        eq = self.state["cash"] + mv
        return {"equity": eq, "last_equity": eq, "cash": self.state["cash"], "buying_power": self.state["cash"],
                "status": "ACTIVE", "trading_blocked": False, "pattern_day_trader": False}

    def get_positions(self):
        px, _ = self._mark()
        out = []
        for s, p in self.state["positions"].items():
            cur, q = px[s], p["qty"]
            locked = sum(o["qty"] for o in self.get_open_orders([s]) if o["side"] == ("sell" if q > 0 else "buy"))
            out.append({"symbol": s, "qty": q, "qty_available": (max(0.0, q - locked) if q > 0 else q),
                        "avg_entry_price": p["avg"], "current_price": cur,
                        "market_value": q * cur, "unrealized_pl": q * (cur - p["avg"]),
                        "unrealized_plpc": (cur / p["avg"] - 1) * (1 if q > 0 else -1)})
        return out

    def get_open_orders(self, symbols=None):
        return [o for o in self.state["orders"] if o["status"] == "open" and (not symbols or o["symbol"] in symbols)]

    def get_closed_orders(self, after):
        return [o for o in self.state["orders"] if o["status"] == "filled"]

    def get_portfolio_history(self, period="1M"):
        acct = self.get_account()
        today = datetime.now(ET).date()
        hist = [h for h in self.state["history"] if h["date"] != str(today)]
        hist.append({"date": str(today), "equity": acct["equity"]})
        self.state["history"] = hist
        self._save()
        df = pd.DataFrame(hist)
        df["date"] = pd.to_datetime(df["date"]).dt.date
        df["profit_loss"] = df["equity"].diff().fillna(0)
        df["profit_loss_pct"] = df["equity"].pct_change().fillna(0)
        return df

    def cancel_open_orders(self, symbol):
        n = 0
        for o in self.state["orders"]:
            if o["symbol"] == symbol and o["status"] == "open":
                o["status"] = "canceled"
                n += 1
        self._save()
        return n

    def cancel_order(self, order_id):
        for o in self.state["orders"]:
            if o["id"] == order_id and o["status"] == "open":
                o["status"] = "canceled"
        self._save()

    def replace_stop(self, order_id, stop_price):
        for o in self.state["orders"]:
            if o["id"] == order_id and o["status"] == "open":
                o["stop_price"] = round(stop_price, 2)
                self._save()
                return {"id": order_id, "status": "open"}
        raise RuntimeError(f"order {order_id} not open")

    def can_short(self, symbol):
        return True, "ok"

    def _fill(self, symbol, qty, side, coid, otype="market", extra=None, allow_short=False):
        if any(o.get("client_order_id") == coid for o in self.state["orders"]):
            raise RuntimeError("client_order_id must be unique")  # mimics Alpaca's duplicate guard
        price = self.get_latest_prices([symbol])[symbol]
        pos = self.state["positions"].get(symbol, {"qty": 0.0, "avg": price})
        q = pos["qty"]
        if side == "buy":
            cost = qty * price
            if q >= 0:
                if cost > self.state["cash"] + 1e-6:
                    raise RuntimeError("insufficient buying power")
                pos["avg"] = (q * pos["avg"] + cost) / (q + qty)
            pos["qty"] = q + qty
            self.state["cash"] -= cost
        else:
            if not allow_short:
                qty = min(qty, max(q, 0.0))
            elif q <= 0:
                pos["avg"] = (abs(q) * pos["avg"] + qty * price) / (abs(q) + qty)
            pos["qty"] = q - qty
            self.state["cash"] += qty * price
        if abs(pos["qty"]) > 1e-9:
            self.state["positions"][symbol] = pos
        else:
            self.state["positions"].pop(symbol, None)
        oid = hashlib.md5(coid.encode()).hexdigest()[:12]
        self.state["orders"].append({"id": oid, "symbol": symbol, "side": side, "type": otype, "qty": qty,
                                     "filled_qty": qty, "filled_avg_price": price, "status": "filled",
                                     "filled_at": datetime.now(ET).isoformat(), "client_order_id": coid,
                                     "order_class": "simple", "stop_price": None})
        for leg in extra or []:
            self.state["orders"].append(leg)
        self._save()
        return {"id": oid, "status": "filled"}

    def submit_bracket(self, symbol, qty, stop_loss, take_profit, client_order_id):
        leg = {"id": client_order_id + "-sl", "symbol": symbol, "side": "sell", "type": "stop", "qty": qty,
               "stop_price": round(stop_loss, 2), "status": "open", "order_class": "bracket",
               "client_order_id": client_order_id + "-sl"}
        return self._fill(symbol, qty, "buy", client_order_id, "market", [leg])

    def submit_bracket_short(self, symbol, qty, stop_loss, take_profit, client_order_id):
        leg = {"id": client_order_id + "-sl", "symbol": symbol, "side": "buy", "type": "stop", "qty": qty,
               "stop_price": round(stop_loss, 2), "status": "open", "order_class": "bracket",
               "client_order_id": client_order_id + "-sl"}
        return self._fill(symbol, qty, "sell", client_order_id, "market", [leg], allow_short=True)

    def submit_market(self, symbol, qty, side, client_order_id):
        return self._fill(symbol, qty, side, client_order_id)

    def submit_limit(self, symbol, qty, side, limit_price, extended_hours, client_order_id):
        return self._fill(symbol, qty, side, client_order_id, "limit")

    def submit_stop(self, symbol, qty, stop_price, client_order_id, side="sell"):
        self.state["orders"].append({"id": client_order_id, "symbol": symbol, "side": side, "type": "stop",
                                     "qty": qty, "stop_price": round(stop_price, 2), "status": "open",
                                     "order_class": "simple", "client_order_id": client_order_id})
        self._save()
        return {"id": client_order_id, "status": "open"}

    def close_position(self, symbol, fraction=None):
        self.cancel_open_orders(symbol)
        pos = self.state["positions"].get(symbol)
        if not pos:
            raise RuntimeError(f"no position in {symbol}")
        q = abs(pos["qty"])
        qty = math.floor(q * fraction) if fraction else q
        side = "sell" if pos["qty"] > 0 else "buy"
        return self._fill(symbol, qty, side, f"close-{symbol}-{time.time_ns()}")


def get_broker(member_id: str, settings: dict) -> Any:
    mode = settings["broker"].get("mode", "alpaca")
    return MockBroker(member_id, settings) if mode == "mock" else AlpacaBroker(member_id, settings)
