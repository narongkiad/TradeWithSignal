from pathlib import Path

from config import Config
from services.mt5_trader import MT5Trader, PositionSummary
from services.signal_parser import ParsedSignal
from storage.state_db import StateDB


def _make_trader(
    tmp_path: Path,
    require_entry_range: bool = True,
    entry_range_tolerance_points: int = 0,
    single_entry_tolerance_points: int = 150,
) -> MT5Trader:
    cfg = Config(
        dry_run=True,
        target_group_name="",
        allowed_senders=[],
        poll_interval_seconds=1.5,
        telegram_bot_token="test",
        allowed_telegram_user_ids={1},
        telegram_alert_chat_id=1,
        mt5_login=None,
        mt5_password=None,
        mt5_server=None,
        mt5_path=None,
        symbol_map={"GOLD": "GOLD"},
        require_entry_range=require_entry_range,
        entry_range_tolerance_points=entry_range_tolerance_points,
        single_entry_tolerance_points=single_entry_tolerance_points,
        db_path=tmp_path / "test.db",
        log_path=tmp_path / "test.log",
    )
    return MT5Trader(cfg, StateDB(cfg.db_path))


def _sig(entry_low: float | None, entry_high: float | None, side: str = "BUY") -> ParsedSignal:
    return ParsedSignal(
        raw_symbol="GOLD",
        symbol="GOLD",
        side=side,  # type: ignore[arg-type]
        entry_low=entry_low,
        entry_high=entry_high,
        tp=3787.0,
        sl=3770.0,
        sender="HT-PC",
        raw_text="test",
    )


def test_entry_range_inside_allowed(tmp_path: Path) -> None:
    trader = _make_trader(tmp_path, entry_range_tolerance_points=0)
    ok, _ = trader._check_entry_range(_sig(3777.0, 3779.0), price=3778.25, point=0.01, digits=2)
    assert ok is True


def test_entry_range_outside_rejected(tmp_path: Path) -> None:
    trader = _make_trader(tmp_path, entry_range_tolerance_points=0)
    ok_high, reason = trader._check_entry_range(_sig(3777.0, 3779.0), price=3781.50, point=0.01, digits=2)
    assert ok_high is False
    assert "3781.50" in reason

    ok_low, _ = trader._check_entry_range(_sig(3777.0, 3779.0), price=3776.50, point=0.01, digits=2)
    assert ok_low is False


def test_single_entry_uses_single_tolerance(tmp_path: Path) -> None:
    # 150 points * 0.01 = $1.50 around 3780 -> [3778.50, 3781.50]
    trader = _make_trader(tmp_path, single_entry_tolerance_points=150)
    ok_in, _ = trader._check_entry_range(_sig(3780.0, 3780.0, side="SELL"), price=3781.20, point=0.01, digits=2)
    assert ok_in is True

    ok_out, _ = trader._check_entry_range(_sig(3780.0, 3780.0, side="SELL"), price=3777.00, point=0.01, digits=2)
    assert ok_out is False


def test_missing_entry_fallback_allowed_for_human_typo(tmp_path: Path) -> None:
    trader = _make_trader(tmp_path)
    ok, _ = trader._check_entry_range(_sig(None, None), price=3785.00, point=0.01, digits=2)
    assert ok is True


def test_auto_lock_buy_triggers_at_80_pct_and_moves_sl_to_30_pct(tmp_path: Path) -> None:
    trader = _make_trader(tmp_path)
    # Entry 3780 -> TP 3792 (1200 pts >= 1000 pts)
    # 80% trigger = 3789.60, +30% SL = 3783.60
    res = trader.evaluate_auto_lock_sl(
        side="BUY",
        open_price=3780.00,
        current_price=3789.60,
        current_sl=3770.00,
        tp=3792.00,
        point=0.01,
        digits=2,
    )
    assert res == (3783.60, 1200)


def test_auto_lock_sell_triggers_at_80_pct_and_moves_sl_to_30_pct(tmp_path: Path) -> None:
    trader = _make_trader(tmp_path)
    # Entry 3780 -> TP 3768 (1200 pts >= 1000 pts)
    # 80% trigger = 3770.40, +30% SL = 3776.40
    res = trader.evaluate_auto_lock_sl(
        side="SELL",
        open_price=3780.00,
        current_price=3770.40,
        current_sl=3790.00,
        tp=3768.00,
        point=0.01,
        digits=2,
    )
    assert res == (3776.40, 1200)


def test_auto_lock_skips_when_tp_under_1000_points(tmp_path: Path) -> None:
    trader = _make_trader(tmp_path)
    # Entry 3780 -> TP 3788 (800 pts < 1000 pts)
    res = trader.evaluate_auto_lock_sl(
        side="BUY",
        open_price=3780.00,
        current_price=3787.00,
        current_sl=3770.00,
        tp=3788.00,
        point=0.01,
        digits=2,
    )
    assert res is None


def test_auto_lock_skips_before_80_pct_or_if_sl_already_better(tmp_path: Path) -> None:
    trader = _make_trader(tmp_path)
    # Only 75% of 1200 pts (3789.00 < 3789.60)
    assert (
        trader.evaluate_auto_lock_sl(
            side="BUY",
            open_price=3780.00,
            current_price=3789.00,
            current_sl=3770.00,
            tp=3792.00,
            point=0.01,
            digits=2,
        )
        is None
    )
    # Already moved SL to 3783.60 (or tighter 3785.00) -> must not move again/backwards
    assert (
        trader.evaluate_auto_lock_sl(
            side="BUY",
            open_price=3780.00,
            current_price=3790.00,
            current_sl=3785.00,
            tp=3792.00,
            point=0.01,
            digits=2,
        )
        is None
    )


def test_pending_buy_limit_when_price_ran_above_zone(tmp_path: Path) -> None:
    trader = _make_trader(tmp_path)
    # Zone 3777-3779, TP 3787, live Ask = 3782.00 -> place BUY LIMIT at 3779.00
    limit_price, kind = trader.evaluate_pending_limit_price(
        _sig(3777.0, 3779.0, side="BUY"), price=3782.00, point=0.01, digits=2, stops_level=50
    )
    assert limit_price == 3779.00
    assert kind == "BUY LIMIT"


def test_pending_sell_limit_when_price_ran_below_zone(tmp_path: Path) -> None:
    trader = _make_trader(tmp_path)
    sig = ParsedSignal(
        raw_symbol="GOLD",
        symbol="GOLD",
        side="SELL",
        entry_low=3780.0,
        entry_high=3782.0,
        tp=3770.0,
        sl=3790.0,
        sender="HT-PC",
        raw_text="test",
    )
    # Live Bid = 3777.00 -> place SELL LIMIT at 3780.00
    limit_price, kind = trader.evaluate_pending_limit_price(
        sig, price=3777.00, point=0.01, digits=2, stops_level=50
    )
    assert limit_price == 3780.00
    assert kind == "SELL LIMIT"


def test_pending_rejected_when_tp_already_hit_or_price_broke_toward_sl(tmp_path: Path) -> None:
    trader = _make_trader(tmp_path)
    # BUY zone 3777-3779, TP 3787:
    # 1) Already hit TP (3788) -> reject
    p1, _ = trader.evaluate_pending_limit_price(
        _sig(3777.0, 3779.0, side="BUY"), price=3788.00, point=0.01, digits=2
    )
    assert p1 is None

    # 2) Dropped below zone toward SL (3775) -> reject (don't catch falling knife)
    p2, _ = trader.evaluate_pending_limit_price(
        _sig(3777.0, 3779.0, side="BUY"), price=3775.00, point=0.01, digits=2
    )
    assert p2 is None


def test_order_sizing_zone_vs_single_entry(tmp_path: Path) -> None:
    trader = _make_trader(tmp_path)
    # Zone entry (3779-77) -> 0.01 lot per order, split into 2 orders
    vol_zone, split_zone = trader.determine_order_sizing(_sig(3777.0, 3779.0, side="BUY"))
    assert vol_zone == 0.01
    assert split_zone is True

    # Single price entry (3780) -> 0.02 lot, 1 order
    vol_single, split_single = trader.determine_order_sizing(_sig(3780.0, 3780.0, side="SELL"))
    assert vol_single == 0.02
    assert split_single is False

    # Missing entry (human typo) -> safe 0.01 lot, 1 order
    vol_typo, split_typo = trader.determine_order_sizing(_sig(None, None, side="BUY"))
    assert vol_typo == 0.01
    assert split_typo is False


def test_best_zone_limit_price_for_second_order(tmp_path: Path) -> None:
    trader = _make_trader(tmp_path)
    # BUY zone 3777-3779, current Ask = 3778.50 -> 2nd order BUY LIMIT at 3777.00 (best price)
    p_buy, kind_buy = trader.evaluate_best_zone_limit_price(
        _sig(3777.0, 3779.0, side="BUY"), price=3778.50, point=0.01, digits=2, stops_level=30
    )
    assert p_buy == 3777.00
    assert kind_buy == "BUY LIMIT"

    # SELL zone 3777-3779, current Bid = 3777.50 -> 2nd order SELL LIMIT at 3779.00 (best price)
    p_sell, kind_sell = trader.evaluate_best_zone_limit_price(
        _sig(3777.0, 3779.0, side="SELL"), price=3777.50, point=0.01, digits=2, stops_level=30
    )
    assert p_sell == 3779.00
    assert kind_sell == "SELL LIMIT"

    # BUY zone 3777-3779, already at bottom edge 3777.10 -> too close to 3777.00, skip 2nd limit
    p_skip, _ = trader.evaluate_best_zone_limit_price(
        _sig(3777.0, 3779.0, side="BUY"), price=3777.10, point=0.01, digits=2, stops_level=30
    )
    assert p_skip is None


def test_pick_best_position_buy_and_sell() -> None:
    # BUY: lower entry price (3777.00) is better than 3779.00
    buy_positions = [
        PositionSummary(1, "GOLD", "BUY", 0.01, 3779.00, 3784.00, 3770.0, 3787.0, 5.0),
        PositionSummary(2, "GOLD", "BUY", 0.01, 3777.00, 3784.00, 3770.0, 3787.0, 7.0),
    ]
    assert MT5Trader.pick_best_position(buy_positions).ticket == 2

    # SELL: higher entry price (3783.00) is better than 3781.00
    sell_positions = [
        PositionSummary(10, "GOLD", "SELL", 0.01, 3781.00, 3776.00, 3790.0, 3774.0, 5.0),
        PositionSummary(11, "GOLD", "SELL", 0.01, 3783.00, 3776.00, 3790.0, 3774.0, 7.0),
    ]
    assert MT5Trader.pick_best_position(sell_positions).ticket == 11


def test_compute_runner_be_sl_200_points_and_fallback(tmp_path: Path) -> None:
    trader = _make_trader(tmp_path)

    # SELL runner opened at 3781.00, live Ask = 3776.00 -> SL moves to 3781.00 - 2.00 = 3779.00
    sell_runner = PositionSummary(10, "GOLD", "SELL", 0.01, 3781.00, 3776.00, 3790.0, 3774.0, 5.0)
    sl_sell, note = trader.compute_runner_be_sl(sell_runner, bid=3775.50, ask=3776.00, point=0.01, digits=2)
    assert sl_sell == 3779.00
    assert "+200" in note

    # BUY runner opened at 3779.00, live Bid = 3784.00 -> SL moves to 3779.00 + 2.00 = 3781.00
    buy_runner = PositionSummary(1, "GOLD", "BUY", 0.01, 3779.00, 3784.00, 3770.0, 3787.0, 5.0)
    sl_buy, _ = trader.compute_runner_be_sl(buy_runner, bid=3784.00, ask=3784.50, point=0.01, digits=2)
    assert sl_buy == 3781.00

    # BUY runner only +100 pts in profit (3780.00) -> falls back to exact breakeven (3779.00)
    sl_fallback, note_fb = trader.compute_runner_be_sl(buy_runner, bid=3780.00, ask=3780.50, point=0.01, digits=2)
    assert sl_fallback == 3779.00
    assert "+0" in note_fb

    # Already has better SL (3782.00 > 3781.00) -> do not move backwards
    buy_better_sl = PositionSummary(1, "GOLD", "BUY", 0.01, 3779.00, 3784.00, 3782.0, 3787.0, 5.0)
    sl_none, _ = trader.compute_runner_be_sl(buy_better_sl, bid=3784.00, ask=3784.50, point=0.01, digits=2)
    assert sl_none is None

