from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from config import Config
from services.signal_parser import ParsedSignal
from storage.state_db import StateDB

logger = logging.getLogger(__name__)

try:
    import MetaTrader5 as mt5  # type: ignore[import-untyped]
except ImportError:
    mt5 = None  # Allows unit tests / dry-run inspection without MT5 installed


@dataclass
class TradeResult:
    success: bool
    message: str
    ticket: int | None = None
    existing_ticket: int | None = None
    symbol: str = ""
    side: str = ""
    volume: float = 0.0
    entry_price: float = 0.0
    sl: float = 0.0
    tp: float = 0.0
    sl_source: str = ""  # "signal" | "emergency" | "none"
    retcode: int | None = None
    is_dry_run: bool = False
    is_pending: bool = False
    order_kind: str = "MARKET"  # "MARKET" | "BUY LIMIT" | "SELL LIMIT"
    expire_minutes: int = 0
    warnings: tuple[str, ...] = ()


@dataclass
class PendingOrderSummary:
    ticket: int
    symbol: str
    side: str
    order_kind: str
    volume: float
    price: float
    sl: float
    tp: float


@dataclass
class PositionSummary:
    ticket: int
    symbol: str
    side: str
    volume: float
    open_price: float
    current_price: float
    sl: float
    tp: float
    profit: float


@dataclass
class AutoLockEvent:
    ticket: int
    symbol: str
    side: str
    open_price: float
    current_price: float
    old_sl: float
    new_sl: float
    tp: float
    tp_points: int
    trigger_pct: float
    sl_pct: float


class MT5Trader:
    """Handles MetaTrader 5 connectivity, risk guardrails, order execution, and SL/TP updates."""

    def __init__(self, config: Config, state_db: StateDB) -> None:
        self.config = config
        self.state_db = state_db
        self._connected = False
        self._last_close_keyword_at: float = 0.0

    def connect(self) -> tuple[bool, str]:
        if mt5 is None:
            if self.config.dry_run:
                return True, "DRY_RUN mode (MetaTrader5 package not installed; using simulated prices)."
            return False, "MetaTrader5 package is not installed. Run: pip install MetaTrader5"

        init_kwargs: dict[str, Any] = {}
        if self.config.mt5_path:
            init_kwargs["path"] = self.config.mt5_path
        if self.config.mt5_login is not None:
            init_kwargs["login"] = self.config.mt5_login
        if self.config.mt5_password:
            init_kwargs["password"] = self.config.mt5_password
        if self.config.mt5_server:
            init_kwargs["server"] = self.config.mt5_server

        if not mt5.initialize(**init_kwargs):
            err = mt5.last_error()
            self._connected = False
            if self.config.dry_run:
                return True, f"DRY_RUN mode (MT5 not attached: {err}; using simulated prices)."
            return False, f"MT5 initialize failed: {err}"

        term = mt5.terminal_info()
        acct = mt5.account_info()
        if term is None or acct is None:
            self._connected = False
            return False, f"MT5 terminal/account info unavailable: {mt5.last_error()}"

        self._connected = True
        trade_mode_label = {0: "DEMO", 1: "CONTEST", 2: "REAL"}.get(acct.trade_mode, str(acct.trade_mode))
        algo_status = "ON" if term.trade_allowed else "OFF"
        summary = (
            f"MT5 connected [{trade_mode_label}] login={acct.login} server={acct.server} "
            f"balance={acct.balance:.2f} {acct.currency} | AlgoTrading={algo_status}"
        )
        logger.info(summary)
        return True, summary

    def shutdown(self) -> None:
        if mt5 is not None and self._connected:
            mt5.shutdown()
            self._connected = False

    def ensure_connected(self) -> tuple[bool, str]:
        if mt5 is None:
            if self.config.dry_run:
                return True, "DRY_RUN"
            return False, "MetaTrader5 library not installed."
        if mt5.terminal_info() is not None:
            self._connected = True
            return True, "OK"
        return self.connect()

    def _detect_filling_mode(self, symbol_info: Any) -> int:
        filling_flags = int(getattr(symbol_info, "filling_mode", 0))
        if filling_flags & 1:  # SYMBOL_FILLING_FOK
            return mt5.ORDER_FILLING_FOK
        if filling_flags & 2:  # SYMBOL_FILLING_IOC
            return mt5.ORDER_FILLING_IOC
        return mt5.ORDER_FILLING_RETURN

    def _validate_sltp_prices(
        self,
        side: str,
        bid: float,
        ask: float,
        point: float,
        stops_level: int,
        sl: float,
        tp: float,
    ) -> tuple[bool, str]:
        min_dist = stops_level * point
        side = side.upper()

        if side == "BUY":
            if sl > 0:
                if sl >= bid:
                    return False, f"BUY SL ({sl}) must be below current Bid ({bid})."
                if min_dist > 0 and (bid - sl) < min_dist:
                    return False, f"BUY SL ({sl}) is too close to Bid ({bid}); min stop distance is {min_dist:.5f}."
            if tp > 0:
                if tp <= ask:
                    return False, f"BUY TP ({tp}) must be above current Ask ({ask})."
                if min_dist > 0 and (tp - ask) < min_dist:
                    return False, f"BUY TP ({tp}) is too close to Ask ({ask}); min stop distance is {min_dist:.5f}."
        elif side == "SELL":
            if sl > 0:
                if sl <= ask:
                    return False, f"SELL SL ({sl}) must be above current Ask ({ask})."
                if min_dist > 0 and (sl - ask) < min_dist:
                    return False, f"SELL SL ({sl}) is too close to Ask ({ask}); min stop distance is {min_dist:.5f}."
            if tp > 0:
                if tp >= bid:
                    return False, f"SELL TP ({tp}) must be below current Bid ({bid})."
                if min_dist > 0 and (bid - tp) < min_dist:
                    return False, f"SELL TP ({tp}) is too close to Bid ({bid}); min stop distance is {min_dist:.5f}."
        else:
            return False, f"Unknown order side: {side}"

        return True, "OK"

    def _check_entry_range(
        self,
        signal: ParsedSignal,
        price: float,
        point: float,
        digits: int,
    ) -> tuple[bool, str]:
        """
        Verify current market price is inside the signal's entry range.
        - If REQUIRE_ENTRY_RANGE is False, always allow.
        - If signal has no valid numeric entry (e.g. human typo), allow (fallback to market order).
        - For range entries (entry_low < entry_high), use ENTRY_RANGE_TOLERANCE_POINTS.
        - For single-price entries (entry_low == entry_high), use SINGLE_ENTRY_TOLERANCE_POINTS.
        """
        if not self.config.require_entry_range:
            return True, "OK"
        if signal.entry_low is None or signal.entry_high is None:
            return True, "OK"

        is_single_price = abs(signal.entry_high - signal.entry_low) < 1e-9
        tol_points = (
            self.config.single_entry_tolerance_points
            if is_single_price
            else self.config.entry_range_tolerance_points
        )
        tol = max(0, tol_points) * point

        min_allowed = round(signal.entry_low - tol, digits)
        max_allowed = round(signal.entry_high + tol, digits)

        if min_allowed <= price <= max_allowed:
            return True, "OK"

        if is_single_price:
            zone_desc = f"{signal.entry_low:.{digits}f} (±{tol:.{digits}f} => {min_allowed:.{digits}f}-{max_allowed:.{digits}f})"
        elif tol > 0:
            zone_desc = f"{signal.entry_low:.{digits}f}-{signal.entry_high:.{digits}f} (รวมเผื่อ {min_allowed:.{digits}f}-{max_allowed:.{digits}f})"
        else:
            zone_desc = f"{signal.entry_low:.{digits}f}-{signal.entry_high:.{digits}f}"

        return (
            False,
            f"ราคาปัจจุบัน ({price:.{digits}f}) อยู่นอกโซนจุดเข้า ({zone_desc}) — ข้ามเพื่อไม่ให้ได้ราคาเสียเปรียบ",
        )

    def evaluate_pending_limit_price(
        self,
        signal: ParsedSignal,
        price: float,
        point: float,
        digits: int,
        stops_level: int = 0,
    ) -> tuple[float | None, str]:
        """
        Decide whether an out-of-range signal should become a BUY LIMIT / SELL LIMIT order.
        Returns (limit_price, order_kind_or_reason).
        - Only places a limit order when price moved past the entry zone in the signal's direction
          (and has NOT already hit TP).
        - Refuses to place a limit order when price moved against the signal (toward SL).
        """
        if signal.entry_low is None or signal.entry_high is None:
            return None, "ไม่มีราคาจุดเข้าสำหรับวาง Pending Order"

        side = signal.side.upper()
        min_dist = max(0, stops_level) * point

        if side == "BUY":
            if price < signal.entry_low:
                return (
                    None,
                    f"ราคาปัจจุบัน ({price:.{digits}f}) หลุดโซนจุดเข้าลงฝั่ง SL ({signal.entry_low:.{digits}f}) — ไม่วาง BUY LIMIT กันรับมีด",
                )
            if signal.tp is not None and price >= signal.tp:
                return (
                    None,
                    f"ราคาปัจจุบัน ({price:.{digits}f}) วิ่งถึง/เลย TP ({signal.tp:.{digits}f}) แล้ว — ไม่วาง BUY LIMIT",
                )
            limit_price = round(signal.entry_high, digits)
            if limit_price >= price - min_dist:
                return (
                    None,
                    f"ราคาปัจจุบัน ({price:.{digits}f}) ใกล้ขอบโซน ({limit_price:.{digits}f}) เกินระยะ stops_level ของโบรกเกอร์",
                )
            return limit_price, "BUY LIMIT"

        if side == "SELL":
            if price > signal.entry_high:
                return (
                    None,
                    f"ราคาปัจจุบัน ({price:.{digits}f}) หลุดโซนจุดเข้าขึ้นฝั่ง SL ({signal.entry_high:.{digits}f}) — ไม่วาง SELL LIMIT กันรับมีด",
                )
            if signal.tp is not None and price <= signal.tp:
                return (
                    None,
                    f"ราคาปัจจุบัน ({price:.{digits}f}) วิ่งถึง/เลย TP ({signal.tp:.{digits}f}) แล้ว — ไม่วาง SELL LIMIT",
                )
            limit_price = round(signal.entry_low, digits)
            if limit_price <= price + min_dist:
                return (
                    None,
                    f"ราคาปัจจุบัน ({price:.{digits}f}) ใกล้ขอบโซน ({limit_price:.{digits}f}) เกินระยะ stops_level ของโบรกเกอร์",
                )
            return limit_price, "SELL LIMIT"

        return None, f"Unknown side: {side}"

    def determine_order_sizing(self, signal: ParsedSignal) -> tuple[float, bool]:
        """
        Return (volume_per_order, is_zone_split):
        - Entry zone (entry_low < entry_high): DEFAULT_LOT_SIZE (0.01) x 2 orders if ZONE_SPLIT_ORDERS=true
        - Single entry price (entry_low == entry_high): SINGLE_ENTRY_LOT_SIZE (0.02) x 1 order
        - Missing entry (human typo): DEFAULT_LOT_SIZE (0.01) x 1 order
        """
        if signal.entry_low is not None and signal.entry_high is not None:
            is_zone = abs(signal.entry_high - signal.entry_low) >= 1e-9
            if is_zone:
                return self.config.default_lot_size, self.config.zone_split_orders
            return self.config.single_entry_lot_size, False
        return self.config.default_lot_size, False

    def evaluate_best_zone_limit_price(
        self,
        signal: ParsedSignal,
        price: float,
        point: float,
        digits: int,
        stops_level: int = 0,
    ) -> tuple[float | None, str]:
        """
        Determine the 2nd-order Pending Limit price at the best edge of an entry zone:
        - BUY zone (e.g. 3779-77): BUY LIMIT at entry_low (3777.00)
        - SELL zone (e.g. 3779-77): SELL LIMIT at entry_high (3779.00)
        """
        if signal.entry_low is None or signal.entry_high is None:
            return None, "ไม่มีโซนจุดเข้า"
        if abs(signal.entry_high - signal.entry_low) < 1e-9:
            return None, "จุดเข้าเป็นราคาเดียว (ไม่ใช่โซน)"

        side = signal.side.upper()
        min_dist = max(0, stops_level) * point

        if side == "BUY":
            best_price = round(signal.entry_low, digits)
            if best_price >= price - min_dist:
                return (
                    None,
                    f"ราคาปัจจุบัน ({price:.{digits}f}) อยู่ที่ขอบล่างโซน ({best_price:.{digits}f}) แล้ว — ไม่วาง BUY LIMIT ไม้ที่ 2",
                )
            return best_price, "BUY LIMIT"

        if side == "SELL":
            best_price = round(signal.entry_high, digits)
            if best_price <= price + min_dist:
                return (
                    None,
                    f"ราคาปัจจุบัน ({price:.{digits}f}) อยู่ที่ขอบบนโซน ({best_price:.{digits}f}) แล้ว — ไม่วาง SELL LIMIT ไม้ที่ 2",
                )
            return best_price, "SELL LIMIT"

        return None, f"Unknown side: {side}"

    def open_order(self, signal: ParsedSignal) -> TradeResult:
        return self.open_orders(signal)[0]

    def open_orders(self, signal: ParsedSignal) -> list[TradeResult]:
        symbol = self.config.resolve_symbol(signal.raw_symbol)
        side = signal.side.upper()
        volume, is_zone_split = self.determine_order_sizing(signal)

        # 0. Never open a new order on edit/correction messages
        if signal.is_edit:
            existing = self.find_open_position(symbol, side)
            msg = (
                f"ตรวจพบข้อความแก้ไขซิกแนล ('{signal.edit_keyword}') — ข้ามการเปิดไม้ซ้ำ"
            )
            logger.warning("%s (%s %s)", msg, symbol, side)
            return [
                TradeResult(
                    success=False,
                    message=msg,
                    existing_ticket=existing.ticket if existing else None,
                    symbol=symbol,
                    side=side,
                )
            ]

        # 1. Cooldown check
        in_cd, remaining = self.state_db.is_in_cooldown(symbol, side, self.config.cooldown_seconds)
        if in_cd:
            existing = self.find_open_position(symbol, side)
            msg = f"Skipped {symbol} {side}: cooldown active ({remaining:.0f}s remaining)."
            logger.warning(msg)
            return [
                TradeResult(
                    success=False,
                    message=msg,
                    existing_ticket=existing.ticket if existing else None,
                    symbol=symbol,
                    side=side,
                )
            ]

        # 2. Dry-Run path
        if self.config.dry_run:
            return [self._simulate_open_order(signal, symbol, side, volume)]

        # 3. Live/Demo MT5 connection check
        ok, conn_msg = self.ensure_connected()
        if not ok:
            return [TradeResult(success=False, message=conn_msg, symbol=symbol, side=side)]

        term = mt5.terminal_info()
        if term is None or not term.trade_allowed:
            return [
                TradeResult(
                    success=False,
                    message="MT5 Algo Trading is disabled. Enable 'Algo Trading' in MT5.",
                    symbol=symbol,
                    side=side,
                )
            ]

        # 4. Duplicate same-side position/pending & Max open positions guardrails
        bot_positions = self.get_open_positions()
        bot_pendings = self.get_pending_orders()
        if self.config.prevent_duplicate_same_side:
            for pos in bot_positions:
                if pos.symbol.upper() == symbol.upper() and pos.side.upper() == side:
                    msg = (
                        f"มีออเดอร์ {symbol} {side} เปิดอยู่แล้ว (#{pos.ticket}) — "
                        "ข้ามเพื่อกันเข้าไม้ซ้ำ (หากเป็นการแก้ไขซิกแนล ให้ใช้ /sltp หรือ Reply แก้ SL/TP)"
                    )
                    logger.warning(msg)
                    return [
                        TradeResult(
                            success=False,
                            message=msg,
                            existing_ticket=pos.ticket,
                            symbol=symbol,
                            side=side,
                        )
                    ]
            for pend in bot_pendings:
                if pend.symbol.upper() == symbol.upper() and pend.side.upper() == side:
                    msg = (
                        f"มี {pend.order_kind} {symbol} รอเกี่ยวอยู่แล้ว (#{pend.ticket} @ {pend.price}) — "
                        "ข้ามเพื่อกันวางไม้ซ้ำ"
                    )
                    logger.warning(msg)
                    return [
                        TradeResult(
                            success=False,
                            message=msg,
                            existing_ticket=pend.ticket,
                            symbol=symbol,
                            side=side,
                        )
                    ]

        total_active = len(bot_positions) + len(bot_pendings)
        if total_active >= self.config.max_open_positions:
            msg = (
                f"Skipped {symbol} {side}: max open positions/pending reached "
                f"({total_active}/{self.config.max_open_positions})."
            )
            logger.warning(msg)
            return [TradeResult(success=False, message=msg, symbol=symbol, side=side)]

        # 5. Symbol info & Spread filter
        if not mt5.symbol_select(symbol, True):
            return [
                TradeResult(
                    success=False,
                    message=f"Symbol '{symbol}' not found or cannot be selected in MT5.",
                    symbol=symbol,
                    side=side,
                )
            ]

        sym_info = mt5.symbol_info(symbol)
        tick = mt5.symbol_info_tick(symbol)
        if sym_info is None or tick is None:
            return [
                TradeResult(
                    success=False,
                    message=f"Failed to read symbol/tick info for '{symbol}'.",
                    symbol=symbol,
                    side=side,
                )
            ]

        point = float(sym_info.point)
        digits = int(sym_info.digits)
        stops_level = int(sym_info.trade_stops_level)
        spread_points = round((tick.ask - tick.bid) / point) if point > 0 else 0

        if self.config.max_spread_points > 0 and spread_points > self.config.max_spread_points:
            msg = (
                f"Skipped {symbol} {side}: spread too high "
                f"({spread_points} pts > max {self.config.max_spread_points} pts)."
            )
            logger.warning(msg)
            return [TradeResult(success=False, message=msg, symbol=symbol, side=side)]

        price = float(tick.ask if side == "BUY" else tick.bid)

        def _maybe_place_second_zone_limit(first_res: TradeResult) -> list[TradeResult]:
            results = [first_res]
            if not first_res.success or not is_zone_split:
                return results
            if total_active + 1 >= self.config.max_open_positions:
                logger.info(
                    "Skipping 2nd zone limit order: max_open_positions (%d) reached.",
                    self.config.max_open_positions,
                )
                return results
            best_price, best_kind_or_reason = self.evaluate_best_zone_limit_price(
                signal, price, point, digits, stops_level
            )
            if best_price is None:
                logger.info("2nd zone limit skipped: %s", best_kind_or_reason)
                return results
            if abs(best_price - first_res.entry_price) < point:
                return results
            second_res = self._place_pending_limit_order(
                signal=signal,
                symbol=symbol,
                side=side,
                volume=volume,
                limit_price=best_price,
                order_kind=best_kind_or_reason,
                sym_info=sym_info,
                tick=tick,
            )
            results.append(second_res)
            return results

        # 5b. Entry range check (avoid bad fill after notification delay)
        in_range, range_reason = self._check_entry_range(signal, price, point, digits)
        if not in_range:
            if self.config.place_pending_on_out_of_range:
                limit_price, kind_or_reason = self.evaluate_pending_limit_price(
                    signal, price, point, digits, stops_level
                )
                if limit_price is not None:
                    first_pend = self._place_pending_limit_order(
                        signal=signal,
                        symbol=symbol,
                        side=side,
                        volume=volume,
                        limit_price=limit_price,
                        order_kind=kind_or_reason,
                        sym_info=sym_info,
                        tick=tick,
                    )
                    return _maybe_place_second_zone_limit(first_pend)
                msg = f"Skipped {symbol} {side}: {kind_or_reason}"
            else:
                msg = f"Skipped {symbol} {side}: {range_reason}"
            logger.warning(msg)
            return [TradeResult(success=False, message=msg, symbol=symbol, side=side)]

        # 6. Determine SL & TP (signal SL/TP if valid, else Emergency SL)
        sl = 0.0
        tp = 0.0
        sl_source = "none"
        warnings: list[str] = list(signal.warnings)

        if self.config.use_signal_sltp:
            cand_sl = round(signal.sl, digits) if signal.sl is not None else 0.0
            cand_tp = round(signal.tp, digits) if signal.tp is not None else 0.0

            if cand_sl > 0:
                valid_sl, reason = self._validate_sltp_prices(
                    side, tick.bid, tick.ask, point, stops_level, cand_sl, 0.0
                )
                if valid_sl:
                    sl = cand_sl
                    sl_source = "signal"
                else:
                    logger.warning("Signal SL rejected (%s); falling back to Emergency SL.", reason)
                    warnings.append(f"SL จากซิกแนลไม่ถูกต้อง ({cand_sl}) — ใส่ Emergency SL แทนให้แล้ว")

            if cand_tp > 0:
                valid_tp, reason = self._validate_sltp_prices(
                    side, tick.bid, tick.ask, point, stops_level, 0.0, cand_tp
                )
                if valid_tp:
                    tp = cand_tp
                else:
                    logger.warning("Signal TP rejected (%s); leaving TP unset.", reason)
                    warnings.append(f"TP จากซิกแนลไม่ถูกต้อง ({cand_tp}) — ข้าม TP ไปก่อน")

        if sl == 0.0 and self.config.emergency_sl_points > 0:
            dist = self.config.emergency_sl_points * point
            sl = round(price - dist if side == "BUY" else price + dist, digits)
            sl_source = "emergency"

        order_type = mt5.ORDER_TYPE_BUY if side == "BUY" else mt5.ORDER_TYPE_SELL
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": volume,
            "type": order_type,
            "price": price,
            "sl": sl,
            "tp": tp,
            "deviation": self.config.mt5_deviation_points,
            "magic": self.config.mt5_magic_number,
            "comment": "LINE-MT5-Bot",
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": self._detect_filling_mode(sym_info),
        }

        result = mt5.order_send(request)
        if result is None:
            return [
                TradeResult(
                    success=False,
                    message=f"mt5.order_send returned None: {mt5.last_error()}",
                    symbol=symbol,
                    side=side,
                )
            ]

        if result.retcode != mt5.TRADE_RETCODE_DONE:
            return [
                TradeResult(
                    success=False,
                    message=f"MT5 order failed: retcode={result.retcode} ({result.comment})",
                    symbol=symbol,
                    side=side,
                    retcode=int(result.retcode),
                )
            ]

        ticket = int(result.order)
        fill_price = float(result.price) if result.price else price

        self.state_db.save_order(
            ticket=ticket,
            symbol=symbol,
            side=side,
            volume=volume,
            entry_price=fill_price,
            sl=sl,
            tp=tp,
            raw_signal=signal.raw_text,
            is_dry_run=False,
        )
        self.state_db.record_cooldown(symbol, side)

        logger.info(
            "Order opened: ticket=%s %s %s %.2f @ %s (SL=%s [%s], TP=%s)",
            ticket,
            symbol,
            side,
            volume,
            fill_price,
            sl,
            sl_source,
            tp,
        )
        first_res = TradeResult(
            success=True,
            message="Order executed successfully.",
            ticket=ticket,
            symbol=symbol,
            side=side,
            volume=volume,
            entry_price=fill_price,
            sl=sl,
            tp=tp,
            sl_source=sl_source,
            retcode=int(result.retcode),
            is_dry_run=False,
            warnings=tuple(warnings),
        )
        return _maybe_place_second_zone_limit(first_res)

    def _simulate_open_order(
        self, signal: ParsedSignal, symbol: str, side: str, volume: float
    ) -> TradeResult:
        fake_ticket = int(time.time() * 10) % 900000 + 100000
        entry_price = signal.entry_high or signal.entry_low or 0.0

        # If MT5 happens to be connected, grab live price for realistic dry-run output
        if mt5 is not None and mt5.terminal_info() is not None:
            if mt5.symbol_select(symbol, True):
                tick = mt5.symbol_info_tick(symbol)
                if tick is not None:
                    entry_price = float(tick.ask if side == "BUY" else tick.bid)

        sl = signal.sl if (self.config.use_signal_sltp and signal.sl is not None) else 0.0
        tp = signal.tp if (self.config.use_signal_sltp and signal.tp is not None) else 0.0
        sl_source = "signal" if sl > 0 else "emergency"

        if sl == 0.0 and entry_price > 0 and self.config.emergency_sl_points > 0:
            # Approximate 0.01 point size for Gold if MT5 not attached
            approx_dist = self.config.emergency_sl_points * 0.01
            sl = round(entry_price - approx_dist if side == "BUY" else entry_price + approx_dist, 2)

        self.state_db.save_order(
            ticket=fake_ticket,
            symbol=symbol,
            side=side,
            volume=volume,
            entry_price=entry_price,
            sl=sl,
            tp=tp,
            raw_signal=signal.raw_text,
            is_dry_run=True,
        )
        self.state_db.record_cooldown(symbol, side)

        logger.info(
            "[DRY_RUN] Simulated order: ticket=%s %s %s %.2f @ %s (SL=%s, TP=%s)",
            fake_ticket,
            symbol,
            side,
            volume,
            entry_price,
            sl,
            tp,
        )
        return TradeResult(
            success=True,
            message="[DRY_RUN] Order simulated (not sent to MT5).",
            ticket=fake_ticket,
            symbol=symbol,
            side=side,
            volume=volume,
            entry_price=entry_price,
            sl=sl,
            tp=tp,
            sl_source=sl_source,
            is_dry_run=True,
            warnings=signal.warnings,
        )

    def _place_pending_limit_order(
        self,
        signal: ParsedSignal,
        symbol: str,
        side: str,
        volume: float,
        limit_price: float,
        order_kind: str,
        sym_info: Any,
        tick: Any,
    ) -> TradeResult:
        point = float(sym_info.point)
        digits = int(sym_info.digits)
        stops_level = int(sym_info.trade_stops_level)

        sl = 0.0
        tp = 0.0
        sl_source = "none"
        warnings: list[str] = list(signal.warnings)

        if self.config.use_signal_sltp:
            cand_sl = round(signal.sl, digits) if signal.sl is not None else 0.0
            cand_tp = round(signal.tp, digits) if signal.tp is not None else 0.0

            if cand_sl > 0:
                valid_sl, reason = self._validate_sltp_prices(
                    side, limit_price, limit_price, point, stops_level, cand_sl, 0.0
                )
                if valid_sl:
                    sl = cand_sl
                    sl_source = "signal"
                else:
                    logger.warning("Pending signal SL rejected (%s); falling back to Emergency SL.", reason)
                    warnings.append(f"SL จากซิกแนลไม่ถูกต้อง ({cand_sl}) — ใส่ Emergency SL แทนให้แล้ว")

            if cand_tp > 0:
                valid_tp, reason = self._validate_sltp_prices(
                    side, limit_price, limit_price, point, stops_level, 0.0, cand_tp
                )
                if valid_tp:
                    tp = cand_tp
                else:
                    logger.warning("Pending signal TP rejected (%s); leaving TP unset.", reason)
                    warnings.append(f"TP จากซิกแนลไม่ถูกต้อง ({cand_tp}) — ข้าม TP ไปก่อน")

        if sl == 0.0 and self.config.emergency_sl_points > 0:
            dist = self.config.emergency_sl_points * point
            sl = round(limit_price - dist if side == "BUY" else limit_price + dist, digits)
            sl_source = "emergency"

        order_type = mt5.ORDER_TYPE_BUY_LIMIT if side == "BUY" else mt5.ORDER_TYPE_SELL_LIMIT
        expire_minutes = max(0, self.config.pending_order_expire_minutes)

        request: dict[str, Any] = {
            "action": mt5.TRADE_ACTION_PENDING,
            "symbol": symbol,
            "volume": volume,
            "type": order_type,
            "price": limit_price,
            "sl": sl,
            "tp": tp,
            "deviation": self.config.mt5_deviation_points,
            "magic": self.config.mt5_magic_number,
            "comment": "LINE-MT5-Bot Limit",
            "type_filling": mt5.ORDER_FILLING_RETURN,
        }

        if expire_minutes > 0:
            # Use broker server timestamp from tick.time so timezone offset never causes retcode 10022
            server_now = int(getattr(tick, "time", 0)) or int(time.time())
            request["type_time"] = mt5.ORDER_TIME_SPECIFIED
            request["expiration"] = server_now + (expire_minutes * 60)
        else:
            request["type_time"] = mt5.ORDER_TIME_GTC

        result = mt5.order_send(request)
        if result is None:
            return TradeResult(
                success=False,
                message=f"MT5 pending order returned None: {mt5.last_error()}",
                symbol=symbol,
                side=side,
            )

        if result.retcode != mt5.TRADE_RETCODE_DONE:
            return TradeResult(
                success=False,
                message=f"MT5 pending {order_kind} failed: retcode={result.retcode} ({result.comment})",
                symbol=symbol,
                side=side,
                retcode=int(result.retcode),
            )

        ticket = int(result.order)
        self.state_db.save_order(
            ticket=ticket,
            symbol=symbol,
            side=side,
            volume=volume,
            entry_price=limit_price,
            sl=sl,
            tp=tp,
            raw_signal=signal.raw_text,
            is_dry_run=False,
        )
        self.state_db.record_cooldown(symbol, side)

        logger.info(
            "Pending order placed: ticket=%s %s %s %.2f @ %s (SL=%s [%s], TP=%s, expire=%dm)",
            ticket,
            symbol,
            order_kind,
            volume,
            limit_price,
            sl,
            sl_source,
            tp,
            expire_minutes,
        )
        return TradeResult(
            success=True,
            message=f"{order_kind} placed successfully.",
            ticket=ticket,
            symbol=symbol,
            side=side,
            volume=volume,
            entry_price=limit_price,
            sl=sl,
            tp=tp,
            sl_source=sl_source,
            retcode=int(result.retcode),
            is_dry_run=False,
            is_pending=True,
            order_kind=order_kind,
            expire_minutes=expire_minutes,
            warnings=tuple(warnings),
        )

    def modify_sltp(self, ticket: int, sl: float, tp: float) -> tuple[bool, str]:
        record = self.state_db.get_order_by_ticket(ticket)

        # Support testing Telegram SL/TP replies on DRY_RUN tickets
        if self.config.dry_run or (record is not None and record.is_dry_run):
            if record is None:
                return False, f"Ticket {ticket} not found in local database."
            if record.entry_price > 0:
                valid, reason = self._validate_sltp_prices(
                    record.side, record.entry_price, record.entry_price, 0.01, 0, sl, tp
                )
                if not valid:
                    return False, f"[DRY_RUN] Validation failed: {reason}"
            self.state_db.update_order_sltp(ticket, sl, tp)
            return True, f"[DRY_RUN] Updated ticket #{ticket} -> SL={sl}, TP={tp}"

        ok, conn_msg = self.ensure_connected()
        if not ok:
            return False, conn_msg

        positions = mt5.positions_get(ticket=ticket)
        if not positions:
            # Check if ticket is an active Pending Order
            pending_orders = mt5.orders_get(ticket=ticket)
            if not pending_orders:
                return False, f"Position/Order #{ticket} is not open in MT5."
            pend = pending_orders[0]
            symbol = pend.symbol
            side = (
                "BUY"
                if pend.type in {mt5.ORDER_TYPE_BUY_LIMIT, mt5.ORDER_TYPE_BUY_STOP}
                else "SELL"
            )
            sym_info = mt5.symbol_info(symbol)
            if sym_info is None:
                return False, f"Cannot read symbol info for {symbol}."
            digits = int(sym_info.digits)
            point = float(sym_info.point)
            stops_level = int(sym_info.trade_stops_level)
            sl_val = round(sl, digits) if sl > 0 else 0.0
            tp_val = round(tp, digits) if tp > 0 else 0.0
            valid, reason = self._validate_sltp_prices(
                side, float(pend.price_open), float(pend.price_open), point, stops_level, sl_val, tp_val
            )
            if not valid:
                return False, reason
            req_mod: dict[str, Any] = {
                "action": mt5.TRADE_ACTION_MODIFY,
                "order": ticket,
                "symbol": symbol,
                "price": float(pend.price_open),
                "sl": sl_val,
                "tp": tp_val,
                "type_time": int(pend.type_time),
                "expiration": int(pend.time_expiration),
            }
            res_mod = mt5.order_send(req_mod)
            if res_mod is None:
                return False, f"MT5 modify pending failed: {mt5.last_error()}"
            if res_mod.retcode != mt5.TRADE_RETCODE_DONE:
                return False, f"MT5 rejected pending SL/TP update: retcode={res_mod.retcode} ({res_mod.comment})"
            self.state_db.update_order_sltp(ticket, sl_val, tp_val)
            return True, f"Updated Pending #{ticket} ({symbol} {side}) -> SL={sl_val}, TP={tp_val}"

        pos = positions[0]
        symbol = pos.symbol
        side = "BUY" if pos.type == mt5.POSITION_TYPE_BUY else "SELL"

        sym_info = mt5.symbol_info(symbol)
        tick = mt5.symbol_info_tick(symbol)
        if sym_info is None or tick is None:
            return False, f"Cannot read live market price for {symbol}."

        digits = int(sym_info.digits)
        point = float(sym_info.point)
        stops_level = int(sym_info.trade_stops_level)

        sl_val = round(sl, digits) if sl > 0 else 0.0
        tp_val = round(tp, digits) if tp > 0 else 0.0

        valid, reason = self._validate_sltp_prices(
            side, tick.bid, tick.ask, point, stops_level, sl_val, tp_val
        )
        if not valid:
            return False, reason

        request = {
            "action": mt5.TRADE_ACTION_SLTP,
            "position": ticket,
            "symbol": symbol,
            "sl": sl_val,
            "tp": tp_val,
        }
        result = mt5.order_send(request)
        if result is None:
            return False, f"MT5 modify failed: {mt5.last_error()}"
        if result.retcode != mt5.TRADE_RETCODE_DONE:
            return False, f"MT5 rejected SL/TP update: retcode={result.retcode} ({result.comment})"

        self.state_db.update_order_sltp(ticket, sl_val, tp_val)
        return True, f"Updated #{ticket} ({symbol} {side}) -> SL={sl_val}, TP={tp_val}"

    def find_open_position(self, symbol: str, side: str) -> PositionSummary | None:
        for pos in self.get_open_positions():
            if pos.symbol.upper() == symbol.upper() and pos.side.upper() == side.upper():
                return pos
        return None

    def get_pending_orders(self) -> list[PendingOrderSummary]:
        if self.config.dry_run or mt5 is None:
            return []
        ok, _ = self.ensure_connected()
        if not ok:
            return []

        orders = mt5.orders_get()
        if not orders:
            return []

        kind_map = {
            mt5.ORDER_TYPE_BUY_LIMIT: ("BUY", "BUY LIMIT"),
            mt5.ORDER_TYPE_SELL_LIMIT: ("SELL", "SELL LIMIT"),
            mt5.ORDER_TYPE_BUY_STOP: ("BUY", "BUY STOP"),
            mt5.ORDER_TYPE_SELL_STOP: ("SELL", "SELL STOP"),
        }
        result: list[PendingOrderSummary] = []
        for o in orders:
            if int(o.magic) != self.config.mt5_magic_number:
                continue
            side, kind = kind_map.get(int(o.type), ("BUY", str(o.type)))
            result.append(
                PendingOrderSummary(
                    ticket=int(o.ticket),
                    symbol=str(o.symbol),
                    side=side,
                    order_kind=kind,
                    volume=float(o.volume_current),
                    price=float(o.price_open),
                    sl=float(o.sl),
                    tp=float(o.tp),
                )
            )
        return result

    def get_open_positions(self) -> list[PositionSummary]:
        if self.config.dry_run or mt5 is None:
            return []
        ok, _ = self.ensure_connected()
        if not ok:
            return []

        positions = mt5.positions_get()
        if not positions:
            return []

        result: list[PositionSummary] = []
        for pos in positions:
            if int(pos.magic) != self.config.mt5_magic_number:
                continue
            result.append(
                PositionSummary(
                    ticket=int(pos.ticket),
                    symbol=str(pos.symbol),
                    side="BUY" if pos.type == mt5.POSITION_TYPE_BUY else "SELL",
                    volume=float(pos.volume),
                    open_price=float(pos.price_open),
                    current_price=float(pos.price_current),
                    sl=float(pos.sl),
                    tp=float(pos.tp),
                    profit=float(pos.profit),
                )
            )
        return result

    def close_position(self, ticket: int) -> tuple[bool, str]:
        if self.config.dry_run:
            return True, f"[DRY_RUN] Simulated close for ticket #{ticket}."

        ok, conn_msg = self.ensure_connected()
        if not ok:
            return False, conn_msg

        positions = mt5.positions_get(ticket=ticket)
        if not positions:
            # Allow /close <ticket> to also cancel an active Pending Order
            pending_orders = mt5.orders_get(ticket=ticket)
            if not pending_orders:
                return False, f"Position/Order #{ticket} is not open in MT5."
            req_rm = {
                "action": mt5.TRADE_ACTION_REMOVE,
                "order": ticket,
            }
            res_rm = mt5.order_send(req_rm)
            if res_rm is None:
                return False, f"MT5 cancel pending failed: {mt5.last_error()}"
            if res_rm.retcode != mt5.TRADE_RETCODE_DONE:
                return False, f"MT5 rejected cancel: retcode={res_rm.retcode} ({res_rm.comment})"
            return True, f"Cancelled Pending Order #{ticket} ({pending_orders[0].symbol})"

        pos = positions[0]
        symbol = pos.symbol
        sym_info = mt5.symbol_info(symbol)
        tick = mt5.symbol_info_tick(symbol)
        if sym_info is None or tick is None:
            return False, f"Cannot read live price to close {symbol}."

        is_buy = pos.type == mt5.POSITION_TYPE_BUY
        close_type = mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY
        close_price = float(tick.bid if is_buy else tick.ask)

        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": float(pos.volume),
            "type": close_type,
            "position": ticket,
            "price": close_price,
            "deviation": self.config.mt5_deviation_points,
            "magic": self.config.mt5_magic_number,
            "comment": "LINE-MT5-Bot Close",
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": self._detect_filling_mode(sym_info),
        }
        result = mt5.order_send(request)
        if result is None:
            return False, f"MT5 close failed: {mt5.last_error()}"
        if result.retcode != mt5.TRADE_RETCODE_DONE:
            return False, f"MT5 rejected close: retcode={result.retcode} ({result.comment})"

        exec_price = float(result.price) if result.price else close_price
        return True, f"Closed #{ticket} ({symbol}) @ {exec_price}"

    def cancel_all_pending_orders(self) -> list[tuple[int, bool, str]]:
        """Cancel all active pending limit/stop orders managed by this bot."""
        results: list[tuple[int, bool, str]] = []
        for pend in self.get_pending_orders():
            ok, msg = self.close_position(pend.ticket)
            results.append((pend.ticket, ok, msg))
        return results

    def close_all_bot_orders(self) -> list[tuple[int, bool, str]]:
        """Close all open positions and cancel all pending orders managed by this bot."""
        results: list[tuple[int, bool, str]] = []
        for pos in self.get_open_positions():
            ok, msg = self.close_position(pos.ticket)
            results.append((pos.ticket, ok, msg))
        for pend in self.get_pending_orders():
            ok, msg = self.close_position(pend.ticket)
            results.append((pend.ticket, ok, msg))
        return results

    @staticmethod
    def pick_best_position(positions: list[PositionSummary]) -> PositionSummary:
        """
        Pick the position with the best entry price:
        - All BUY: lowest open_price (tie-break by highest profit)
        - All SELL: highest open_price (tie-break by highest profit)
        - Mixed sides: highest profit
        """
        sides = {p.side.upper() for p in positions}
        if sides == {"BUY"}:
            return min(positions, key=lambda p: (p.open_price, -p.profit))
        if sides == {"SELL"}:
            return max(positions, key=lambda p: (p.open_price, p.profit))
        return max(positions, key=lambda p: p.profit)

    def compute_runner_be_sl(
        self,
        pos: PositionSummary,
        bid: float,
        ask: float,
        point: float,
        digits: int,
        stops_level: int = 0,
    ) -> tuple[float | None, str]:
        """
        Compute breakeven+ SL for the remaining runner position (+CLOSE_KEYWORD_RUNNER_BE_POINTS).
        Falls back to exact breakeven (+0 pts) if price has not reached +N pts yet.
        Never moves SL backwards if current SL is already better.
        """
        be_pts = max(0, self.config.close_keyword_runner_be_points)
        side = pos.side.upper()

        def _is_already_better(target: float) -> bool:
            if pos.sl <= 0:
                return False
            if side == "BUY":
                return pos.sl >= target - (point * 0.5)
            return pos.sl <= target + (point * 0.5)

        # 1. Try breakeven + N points (e.g. +200 pts)
        offset = be_pts * point
        target_sl = round(pos.open_price + offset if side == "BUY" else pos.open_price - offset, digits)
        if _is_already_better(target_sl):
            return None, f"SL ปัจจุบัน ({pos.sl}) ดีกว่า/เท่ากับ +{be_pts} จุด ({target_sl}) อยู่แล้ว"

        valid, _ = self._validate_sltp_prices(side, bid, ask, point, stops_level, target_sl, 0.0)
        if valid:
            return target_sl, f"+{be_pts} จุด"

        # 2. Fallback: exact breakeven (+0 pts) if price is in profit but < +be_pts
        if be_pts > 0:
            be_zero = round(pos.open_price, digits)
            if _is_already_better(be_zero):
                return None, f"SL ปัจจุบัน ({pos.sl}) กันหน้าทุนอยู่แล้ว (ราคายังไม่ถึง +{be_pts} จุด)"
            valid_zero, _ = self._validate_sltp_prices(side, bid, ask, point, stops_level, be_zero, 0.0)
            if valid_zero:
                return be_zero, f"หน้าทุน +0 จุด (ราคายังไม่ถึง +{be_pts} จุด)"

        return None, f"ราคายังไม่บวกพอสำหรับกันหน้าทุน +{be_pts} จุด"

    def handle_close_keyword(self) -> list[tuple[int, bool, str]]:
        """
        Smart close-keyword handler (e.g. "พจป"):
        - Debounced by CLOSE_KEYWORD_COOLDOWN_SECONDS so repeated messages don't close the runner.
        - Always cancels active bot pending orders.
        - If 1 open position: closes it.
        - If 2+ open positions: closes the best-price position and moves remaining position(s)
          SL to breakeven + CLOSE_KEYWORD_RUNNER_BE_POINTS (default +200 pts).
        """
        now = time.time()
        cd = max(0, self.config.close_keyword_cooldown_seconds)
        if cd > 0 and (now - self._last_close_keyword_at) < cd:
            logger.info(
                "Close keyword ignored: cooldown active (%.0fs remaining).",
                cd - (now - self._last_close_keyword_at),
            )
            return []

        open_positions = self.get_open_positions()
        pendings = self.get_pending_orders()
        if not open_positions and not pendings:
            return []

        results: list[tuple[int, bool, str]] = []

        # Cancel any unfilled pending orders first
        for pend in pendings:
            ok, msg = self.close_position(pend.ticket)
            results.append((pend.ticket, ok, msg))

        if len(open_positions) == 1:
            pos = open_positions[0]
            ok, msg = self.close_position(pos.ticket)
            results.append((pos.ticket, ok, msg))
        elif len(open_positions) >= 2:
            best_pos = self.pick_best_position(open_positions)
            ok_close, msg_close = self.close_position(best_pos.ticket)
            results.append((best_pos.ticket, ok_close, f"ปิดไม้ราคาดีกว่า: {msg_close}"))

            for runner in open_positions:
                if runner.ticket == best_pos.ticket:
                    continue
                if mt5 is None or self.config.dry_run:
                    results.append((runner.ticket, True, f"[DRY_RUN] กันหน้าทุน #{runner.ticket}"))
                    continue
                sym_info = mt5.symbol_info(runner.symbol)
                tick = mt5.symbol_info_tick(runner.symbol)
                if sym_info is None or tick is None:
                    results.append((runner.ticket, False, f"ไม่สามารถอ่านราคา {runner.symbol} เพื่อกันหน้าทุน #{runner.ticket}"))
                    continue
                target_sl, note = self.compute_runner_be_sl(
                    runner,
                    bid=float(tick.bid),
                    ask=float(tick.ask),
                    point=float(sym_info.point),
                    digits=int(sym_info.digits),
                    stops_level=int(sym_info.trade_stops_level),
                )
                if target_sl is None:
                    results.append((runner.ticket, True, f"ไม้รัน #{runner.ticket} (เปิด {runner.open_price}): {note}"))
                else:
                    ok_mod, msg_mod = self.modify_sltp(runner.ticket, target_sl, runner.tp)
                    results.append(
                        (
                            runner.ticket,
                            ok_mod,
                            f"กันหน้าทุน ({note}) #{runner.ticket}: SL {runner.sl} → {target_sl}"
                            if ok_mod
                            else msg_mod,
                        )
                    )

        if results:
            self._last_close_keyword_at = now
        return results

    def evaluate_auto_lock_sl(
        self,
        side: str,
        open_price: float,
        current_price: float,
        current_sl: float,
        tp: float,
        point: float,
        digits: int,
    ) -> tuple[float, int] | None:
        """
        Return (target_sl, tp_points) if position qualifies for auto-lock profit SL move, else None.
        Conditions:
        - AUTO_LOCK_PROFIT_ENABLED is True
        - TP is set and TP distance >= AUTO_LOCK_MIN_TP_POINTS
        - Current price has reached >= AUTO_LOCK_TRIGGER_PCT% of entry -> TP
        - New SL at entry + AUTO_LOCK_SL_PCT% is strictly better than current_sl
        """
        if not self.config.auto_lock_profit_enabled:
            return None
        if tp <= 0 or point <= 0 or open_price <= 0:
            return None

        side_u = side.upper()
        if side_u == "BUY":
            tp_dist = tp - open_price
            profit_dist = current_price - open_price
        elif side_u == "SELL":
            tp_dist = open_price - tp
            profit_dist = open_price - current_price
        else:
            return None

        if tp_dist <= 0:
            return None

        tp_points = tp_dist / point
        if tp_points < (self.config.auto_lock_min_tp_points - 1e-6):
            return None

        progress_pct = (profit_dist / tp_dist) * 100.0
        if progress_pct < (self.config.auto_lock_trigger_pct - 1e-6):
            return None

        lock_ratio = self.config.auto_lock_sl_pct / 100.0
        if side_u == "BUY":
            target_sl = round(open_price + tp_dist * lock_ratio, digits)
            # Only move SL upward (never worsen an already tighter SL)
            if current_sl > 0 and current_sl >= target_sl - (point * 0.5):
                return None
        else:
            target_sl = round(open_price - tp_dist * lock_ratio, digits)
            # Only move SL downward (never worsen an already tighter SL)
            if current_sl > 0 and current_sl <= target_sl + (point * 0.5):
                return None

        return target_sl, int(round(tp_points))

    def check_and_apply_auto_lock_profit(self) -> list[AutoLockEvent]:
        """Scan open bot positions and move SL to lock profit when criteria are met."""
        if not self.config.auto_lock_profit_enabled or self.config.dry_run or mt5 is None:
            return []

        positions = self.get_open_positions()
        if not positions:
            return []

        events: list[AutoLockEvent] = []
        for pos in positions:
            sym_info = mt5.symbol_info(pos.symbol)
            if sym_info is None:
                continue
            point = float(sym_info.point)
            digits = int(sym_info.digits)

            decision = self.evaluate_auto_lock_sl(
                side=pos.side,
                open_price=pos.open_price,
                current_price=pos.current_price,
                current_sl=pos.sl,
                tp=pos.tp,
                point=point,
                digits=digits,
            )
            if decision is None:
                continue

            target_sl, tp_points = decision
            ok, msg = self.modify_sltp(pos.ticket, target_sl, pos.tp)
            if ok:
                logger.info(
                    "Auto-lock profit triggered on #%s (%s %s): SL %s -> %s (TP=%s, %d pts)",
                    pos.ticket,
                    pos.symbol,
                    pos.side,
                    pos.sl,
                    target_sl,
                    pos.tp,
                    tp_points,
                )
                events.append(
                    AutoLockEvent(
                        ticket=pos.ticket,
                        symbol=pos.symbol,
                        side=pos.side,
                        open_price=pos.open_price,
                        current_price=pos.current_price,
                        old_sl=pos.sl,
                        new_sl=target_sl,
                        tp=pos.tp,
                        tp_points=tp_points,
                        trigger_pct=self.config.auto_lock_trigger_pct,
                        sl_pct=self.config.auto_lock_sl_pct,
                    )
                )
            else:
                logger.warning("Auto-lock SL move failed for #%s: %s", pos.ticket, msg)

        return events

