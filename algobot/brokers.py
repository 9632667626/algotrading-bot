"""Broker adapters.

KiteBroker  - real orders through Kite Connect.
PaperBroker - simulated orders. If Kite credentials work, it uses REAL live prices
              (LTP) to decide fills and exits; otherwise it fills entries at the
              trigger price straight away (pure dry-run).

Both expose the same small interface used by TradeManager. All methods are
blocking; TradeManager calls them in a worker thread.
"""

from __future__ import annotations

import itertools
import logging
import threading
from typing import Any

from .config import Settings, now_ist
from .instruments import Instrument

logger = logging.getLogger(__name__)

TERMINAL = {"COMPLETE", "CANCELLED", "REJECTED"}


class BrokerError(RuntimeError):
    pass


class KiteBroker:
    name = "kite"

    def __init__(self, settings: Settings, access_token: str | None = None):
        try:
            from kiteconnect import KiteConnect
        except ImportError as exc:  # pragma: no cover
            raise BrokerError("kiteconnect is not installed. Run: pip install kiteconnect") from exc
        token = access_token or settings.kite_access_token
        if not settings.kite_api_key or not token:
            raise BrokerError("KITE_API_KEY / Kite access token missing - log in to Kite first")
        self.kite = KiteConnect(api_key=settings.kite_api_key)
        self.kite.set_access_token(token)

    # ---- session / market data -------------------------------------------------
    def check_session(self) -> str:
        """Raise BrokerError with a clear message if today's token is not valid."""
        try:
            profile = self.kite.profile()
        except Exception as exc:
            raise BrokerError(
                f"Kite access token rejected ({exc}). Tokens expire every day - run: python generate_kite_token.py"
            ) from exc
        return str(profile.get("user_id", "?"))

    def instruments(self, exchange: str) -> list[dict]:
        return self.kite.instruments(exchange)

    def ltp(self, inst: Instrument) -> float:
        data = self.kite.ltp(inst.key)
        try:
            return float(data[inst.key]["last_price"])
        except (KeyError, TypeError, ValueError) as exc:
            raise BrokerError(f"No LTP returned for {inst.key}") from exc

    def day_quotes(self, insts: list[Instrument]) -> dict[str, dict]:
        """{key: {ltp, high, low, traded_on}} for several options in one request; high/low are the day's so far."""
        out = {}
        for key, v in self.kite.quote([i.key for i in insts]).items():
            if not v or not v.get("last_price"):
                continue
            ohlc, traded = v.get("ohlc") or {}, v.get("last_trade_time")
            out[key] = dict(ltp=float(v["last_price"]), high=ohlc.get("high"), low=ohlc.get("low"),
                            traded_on=str(traded)[:10] if traded else None)
        return out

    def minute_candles(self, token: int, start, end) -> list[dict]:
        """1-minute candles (date, open, high, low, close) from start to end."""
        return self.kite.historical_data(token, start.replace(tzinfo=None), end.replace(tzinfo=None), "minute")

    def available_funds(self) -> float | None:
        """Cash free to buy options now. `net` is already reduced by open orders and positions;
        pledged collateral is taken out because it can't pay an option premium."""
        margin = self.kite.margins("equity")
        collateral = float((margin.get("available") or {}).get("collateral") or 0)
        return float(margin["net"]) - collateral

    # ---- orders ----------------------------------------------------------------
    def place_entry(self, inst: Instrument, quantity: int, product: str, order_type: str,
                    price: float, trigger_price: float | None, tag: str) -> str:
        params: dict[str, Any] = dict(
            variety=self.kite.VARIETY_REGULAR,
            exchange=inst.exchange,
            tradingsymbol=inst.tradingsymbol,
            transaction_type=self.kite.TRANSACTION_TYPE_BUY,
            quantity=quantity,
            product=product,
            order_type=order_type,
            price=price,
            validity=self.kite.VALIDITY_DAY,
            tag=tag[:20],
        )
        if trigger_price is not None:
            params["trigger_price"] = trigger_price
        logger.info("Kite place_order %s", params)
        return str(self.kite.place_order(**params))

    def place_exit_now(self, inst: Instrument, quantity: int, product: str, price: float, tag: str) -> str:
        params = dict(
            variety=self.kite.VARIETY_REGULAR,
            exchange=inst.exchange,
            tradingsymbol=inst.tradingsymbol,
            transaction_type=self.kite.TRANSACTION_TYPE_SELL,
            quantity=quantity,
            product=product,
            order_type=self.kite.ORDER_TYPE_LIMIT,
            price=price,
            validity=self.kite.VALIDITY_DAY,
            tag=tag[:20],
        )
        logger.info("Kite place_order (exit) %s", params)
        return str(self.kite.place_order(**params))

    def orders(self) -> list[dict]:
        return self.kite.orders()

    def modify_price(self, order_id: str, price: float) -> None:
        """Move a pending LIMIT order's price (used to chase an exit that didn't fill)."""
        logger.info("Kite modify_order %s price=%s", order_id, price)
        self.kite.modify_order(variety=self.kite.VARIETY_REGULAR, order_id=order_id,
                               price=price, order_type=self.kite.ORDER_TYPE_LIMIT)

    def cancel_order(self, order_id: str) -> None:
        self.kite.cancel_order(variety=self.kite.VARIETY_REGULAR, order_id=order_id)

    # ---- GTT -------------------------------------------------------------------
    def place_oco_gtt(self, inst: Instrument, quantity: int, product: str, last_price: float,
                      sl_trigger: float, sl_limit: float, target_trigger: float, target_limit: float) -> str:
        leg = dict(
            exchange=inst.exchange,
            tradingsymbol=inst.tradingsymbol,
            transaction_type=self.kite.TRANSACTION_TYPE_SELL,
            quantity=quantity,
            order_type=self.kite.ORDER_TYPE_LIMIT,
            product=product,
        )
        resp = self.kite.place_gtt(
            trigger_type=self.kite.GTT_TYPE_OCO,
            tradingsymbol=inst.tradingsymbol,
            exchange=inst.exchange,
            trigger_values=[sl_trigger, target_trigger],
            last_price=last_price,
            orders=[dict(leg, price=sl_limit), dict(leg, price=target_limit)],
        )
        return str(resp.get("trigger_id") if isinstance(resp, dict) else resp)

    def modify_oco_gtt(self, gtt_id: str, inst: Instrument, quantity: int, product: str, last_price: float,
                       sl_trigger: float, sl_limit: float, target_trigger: float, target_limit: float) -> None:
        leg = dict(exchange=inst.exchange, tradingsymbol=inst.tradingsymbol,
                   transaction_type=self.kite.TRANSACTION_TYPE_SELL, quantity=quantity,
                   order_type=self.kite.ORDER_TYPE_LIMIT, product=product)
        logger.info("Kite modify_gtt %s SL %s/%s target %s", gtt_id, sl_trigger, sl_limit, target_trigger)
        self.kite.modify_gtt(
            trigger_id=int(gtt_id), trigger_type=self.kite.GTT_TYPE_OCO, tradingsymbol=inst.tradingsymbol,
            exchange=inst.exchange, trigger_values=[sl_trigger, target_trigger], last_price=last_price,
            orders=[dict(leg, price=sl_limit), dict(leg, price=target_limit)],
        )

    def delete_gtt(self, gtt_id: str) -> None:
        logger.info("Kite delete_gtt %s", gtt_id)
        self.kite.delete_gtt(int(gtt_id))

    def positions(self) -> list[dict]:
        """Net positions: dicts with tradingsymbol, exchange, product, quantity."""
        return self.kite.positions().get("net", [])

    def gtt_status(self, gtt_id: str) -> dict:
        """{'status': active|triggered|..., 'exit_order_id': id of the order Kite placed, if triggered}."""
        gtt = self.kite.get_gtt(int(gtt_id))
        exit_order_id = None
        for leg in gtt.get("orders") or []:
            result = (leg or {}).get("result") or {}
            order_result = result.get("order_result") or {}
            if order_result.get("order_id"):
                exit_order_id = str(order_result["order_id"])
        return {"status": gtt.get("status"), "exit_order_id": exit_order_id}


class PaperBroker:
    """Simulated broker. Uses KiteBroker only to READ instruments and prices."""

    name = "paper"

    def __init__(self, market_data: KiteBroker | None, funds: float | None = None):
        self.market = market_data
        self.funds = funds            # None = unlimited
        self._orders: dict[str, dict] = {}
        self._gtts: dict[str, dict] = {}
        self._ids = itertools.count(1)
        self._lock = threading.Lock()

    @property
    def has_prices(self) -> bool:
        return self.market is not None

    def check_session(self) -> str:
        return self.market.check_session() if self.market else "offline-paper"

    def instruments(self, exchange: str) -> list[dict]:
        if not self.market:
            raise BrokerError("offline paper mode has no instrument list")
        return self.market.instruments(exchange)

    def ltp(self, inst: Instrument) -> float:
        if not self.market:
            raise BrokerError("offline paper mode has no live prices")
        return self.market.ltp(inst)

    def day_quotes(self, insts: list[Instrument]) -> dict[str, dict]:
        if not self.market:
            raise BrokerError("offline paper mode has no live prices")
        return self.market.day_quotes(insts)

    def minute_candles(self, token: int, start, end) -> list[dict]:
        if not self.market:
            raise BrokerError("offline paper mode has no live prices")
        return self.market.minute_candles(token, start, end)

    def available_funds(self) -> float | None:
        if self.funds is None:
            return None
        with self._lock:
            free = self.funds
            for o in self._orders.values():
                if o["side"] == "SELL":
                    free += o["filled_quantity"] * o["average_price"]
                else:
                    free -= o["filled_quantity"] * o["average_price"]
                    if o["status"] not in TERMINAL:
                        free -= (o["quantity"] - o["filled_quantity"]) * o["price"]
            return free

    def _new_id(self, prefix: str) -> str:
        return f"{prefix}{now_ist():%H%M%S}{next(self._ids):04d}"

    def place_entry(self, inst, quantity, product, order_type, price, trigger_price, tag) -> str:
        with self._lock:
            oid = self._new_id("PAPER")
            status = "TRIGGER PENDING" if order_type == "SL" else "OPEN"
            self._orders[oid] = dict(
                order_id=oid, inst=inst, side="BUY", quantity=quantity, order_type=order_type,
                price=price, trigger_price=trigger_price, status=status,
                filled_quantity=0, pending_quantity=quantity, average_price=0.0, status_message=None,
            )
        logger.info("[PAPER] Entry %s %s %s qty=%s trigger=%s limit=%s", oid, order_type, inst.key,
                    quantity, trigger_price, price)
        return oid

    def place_exit_now(self, inst, quantity, product, price, tag) -> str:
        fill = price
        if self.market:
            try:
                fill = max(price, self.ltp(inst))      # like Kite: a sell limit fills at the better market price
            except Exception:
                logger.warning("[PAPER] no price for the exit of %s; using its limit", inst.key)
        with self._lock:
            oid = self._new_id("PAPERX")
            self._orders[oid] = dict(
                order_id=oid, inst=inst, side="SELL", quantity=quantity, order_type="LIMIT",
                price=price, trigger_price=None, status="COMPLETE", filled_quantity=quantity,
                pending_quantity=0, average_price=fill, status_message=None,
            )
        logger.info("[PAPER] Immediate exit %s SELL %s qty=%s @ %s", oid, inst.key, quantity, fill)
        return oid

    def _simulate(self) -> None:
        for order in self._orders.values():
            if order["status"] in TERMINAL or order["side"] != "BUY":
                continue
            inst: Instrument = order["inst"]
            if not self.market:
                # Dry-run: assume the trigger was hit and the order filled at the trigger/limit.
                fill = order["trigger_price"] or order["price"]
            else:
                try:
                    ltp = self.ltp(inst)
                except Exception:
                    logger.warning("[PAPER] Could not fetch LTP for %s", inst.key, exc_info=True)
                    continue
                if order["status"] == "TRIGGER PENDING":
                    if ltp < order["trigger_price"]:
                        continue
                    order["status"] = "OPEN"
                if ltp > order["price"]:
                    continue  # limit not reachable yet
                fill = ltp
            order.update(status="COMPLETE", filled_quantity=order["quantity"], pending_quantity=0,
                         average_price=float(fill))
            logger.info("[PAPER] Entry %s filled qty=%s @ %s", order["order_id"], order["quantity"], fill)

    def orders(self) -> list[dict]:
        with self._lock:
            self._simulate()
            return [{k: v for k, v in o.items() if k != "inst"} for o in self._orders.values()]

    def modify_price(self, order_id: str, price: float) -> None:
        with self._lock:
            order = self._orders.get(order_id)
            if order and order["status"] not in TERMINAL:
                order["price"] = price

    def cancel_order(self, order_id: str) -> None:
        with self._lock:
            order = self._orders.get(order_id)
            if order and order["status"] not in TERMINAL:
                order["status"] = "CANCELLED"
                order["pending_quantity"] = 0

    def place_oco_gtt(self, inst, quantity, product, last_price, sl_trigger, sl_limit,
                      target_trigger, target_limit) -> str:
        with self._lock:
            gid = self._new_id("PGTT")
            self._gtts[gid] = dict(id=gid, inst=inst, quantity=quantity, status="active",
                                   sl_trigger=sl_trigger, target_trigger=target_trigger,
                                   sl_limit=sl_limit, target_limit=target_limit, exit_price=None)
        logger.info("[PAPER] OCO GTT %s on %s qty=%s SL %s (limit %s) / target %s", gid, inst.key,
                    quantity, sl_trigger, sl_limit, target_trigger)
        return gid

    def gtt_status(self, gtt_id: str) -> dict:
        with self._lock:
            gtt = self._gtts[gtt_id]
            if gtt["status"] == "active" and self.market:
                try:
                    ltp = self.ltp(gtt["inst"])
                except Exception:
                    ltp = None
                price = None
                if ltp is not None and ltp <= gtt["sl_trigger"]:
                    price, leg = ltp, "STOPLOSS"
                elif ltp is not None and ltp >= gtt["target_trigger"]:
                    price, leg = gtt["target_limit"], "TARGET"
                if price is not None:
                    oid = self._new_id("PAPERX")
                    self._orders[oid] = dict(
                        order_id=oid, inst=gtt["inst"], side="SELL", quantity=gtt["quantity"], order_type="LIMIT",
                        price=price, trigger_price=None, status="COMPLETE", filled_quantity=gtt["quantity"],
                        pending_quantity=0, average_price=price, status_message=None,
                    )
                    gtt.update(status="triggered", exit_order_id=oid, leg=leg)
                    logger.info("[PAPER] GTT %s %s hit, sold @ %s", gtt_id, leg, price)
            return {"status": gtt["status"], "exit_order_id": gtt.get("exit_order_id"), "leg": gtt.get("leg")}

    def modify_oco_gtt(self, gtt_id, inst, quantity, product, last_price, sl_trigger, sl_limit,
                       target_trigger, target_limit) -> None:
        with self._lock:
            gtt = self._gtts[gtt_id]
            if gtt["status"] != "active":
                raise BrokerError(f"GTT {gtt_id} is {gtt['status']}")
            gtt.update(sl_trigger=sl_trigger, sl_limit=sl_limit, target_trigger=target_trigger,
                       target_limit=target_limit)
        logger.info("[PAPER] GTT %s modified: SL %s (limit %s) / target %s", gtt_id, sl_trigger, sl_limit,
                    target_trigger)

    def delete_gtt(self, gtt_id: str) -> None:
        with self._lock:
            gtt = self._gtts[gtt_id]
            if gtt["status"] != "active":
                raise BrokerError(f"GTT {gtt_id} is {gtt['status']}")
            gtt["status"] = "deleted"

    def positions(self) -> list[dict]:
        with self._lock:
            net: dict[str, dict] = {}
            for o in self._orders.values():
                if not o["filled_quantity"]:
                    continue
                inst: Instrument = o["inst"]
                row = net.setdefault(inst.key, dict(tradingsymbol=inst.tradingsymbol, exchange=inst.exchange,
                                                    product="NRML", quantity=0))
                row["quantity"] += o["filled_quantity"] * (1 if o["side"] == "BUY" else -1)
            return list(net.values())
