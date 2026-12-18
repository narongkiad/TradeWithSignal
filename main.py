from __future__ import annotations

import asyncio
import ctypes
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from config import Config, load_config
from services.line_watcher import LineNotification, LineNotificationWatcher
from services.mt5_trader import MT5Trader
from services.signal_parser import SignalParser
from services.telegram_bot import TelegramBotService
from storage.state_db import StateDB

logger = logging.getLogger("line_mt5_bot")

_MUTEX_NAME = "Local\\LINE_MT5_BOT_SINGLE_INSTANCE_MUTEX"
_ERROR_ALREADY_EXISTS = 183
_mutex_handle = None


def acquire_single_instance_lock() -> bool:
    """Acquire a Windows Named Mutex so only one bot process can ever run at a time."""
    global _mutex_handle
    if sys.platform != "win32":
        return True
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, _MUTEX_NAME)
    if not handle:
        return True
    if kernel32.GetLastError() == _ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return False
    _mutex_handle = handle
    return True


def setup_logging(log_path: Path, level_name: str) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    level = getattr(logging, level_name.upper(), logging.INFO)

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    root_logger.handlers.clear()
    root_logger.addHandler(file_handler)
    root_logger.addHandler(console_handler)

    # Keep noisy HTTP polling logs quiet
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.WARNING)


async def run_bot(config: Config) -> None:
    state_db = StateDB(config.db_path)
    parser = SignalParser(
        symbol_map=config.symbol_map,
        allowed_senders=config.allowed_senders,
        close_keywords=tuple(config.close_keywords),
        cancel_pending_keywords=tuple(config.cancel_pending_keywords),
    )
    trader = MT5Trader(config=config, state_db=state_db)
    tg_bot = TelegramBotService(config=config, trader=trader, state_db=state_db)
    watcher = LineNotificationWatcher(
        target_group_name=config.target_group_name,
        poll_interval_seconds=config.poll_interval_seconds,
    )

    mt5_ok, mt5_status = await asyncio.to_thread(trader.connect)
    if not mt5_ok:
        logger.error("MT5 startup failed: %s", mt5_status)

    await tg_bot.start()

    mode_label = "DRY_RUN (Simulation)" if config.dry_run else "ACTIVE (MT5)"
    await tg_bot.send_alert(
        f"🚀 LINE-MT5 Bot Started\n"
        f"Mode: {mode_label}\n"
        f"MT5: {mt5_status}\n"
        f"Target Group: {config.target_group_name or '<ALL>'}\n"
        f"Allowed Senders: {', '.join(config.allowed_senders) or '<ALL>'}"
    )

    async def handle_line_notification(notif: LineNotification) -> None:
        logger.info("LINE notification received from [%s]: %s", notif.title, notif.body)

        # Check close-on-keyword trigger first (e.g. "พจป")
        if config.close_on_keyword_enabled:
            close_kw = parser.match_close_keyword(notif.body, sender=notif.sender)
            if close_kw is not None:
                logger.info(
                    "Close keyword %r detected from [%s]: handling open positions/pendings.",
                    close_kw,
                    notif.title,
                )
                actions = await asyncio.to_thread(trader.handle_close_keyword)
                if actions:
                    summary_lines = [
                        f"{'✅' if ok else '❌'} {msg}" for _, ok, msg in actions
                    ]
                    await tg_bot.send_alert(
                        f"🚨 พบคำสั่งปิด/จัดการออเดอร์ ({close_kw}) จาก [{notif.title}]\n"
                        + "\n".join(summary_lines)
                    )
                return

            cancel_kw = parser.match_cancel_pending_keyword(notif.body, sender=notif.sender)
            if cancel_kw is not None:
                logger.info(
                    "Cancel-pending keyword %r detected from [%s]: cancelling bot pending orders.",
                    cancel_kw,
                    notif.title,
                )
                cancelled = await asyncio.to_thread(trader.cancel_all_pending_orders)
                if cancelled:
                    summary_lines = [
                        f"{'✅' if ok else '❌'} {msg}" for _, ok, msg in cancelled
                    ]
                    await tg_bot.send_alert(
                        f"🧹 พบข้อความ ({cancel_kw}) จาก [{notif.title}] — ยกเลิก Pending Order ที่ค้างอยู่:\n"
                        + "\n".join(summary_lines)
                    )
                return

        signal = parser.parse(notif.body, sender=notif.sender)
        if signal is None:
            logger.debug("Ignored non-signal message from [%s].", notif.title)
            return

        logger.info(
            "Parsed signal: %s %s (entry=%s-%s, TP=%s, SL=%s, sender=%s)",
            signal.symbol,
            signal.side,
            signal.entry_low,
            signal.entry_high,
            signal.tp,
            signal.sl,
            signal.sender,
        )

        results = await asyncio.to_thread(trader.open_orders, signal)
        for result in results:
            if result.success:
                await tg_bot.send_order_alert(result, signal)
            else:
                logger.warning("Order not executed: %s", result.message)
                header = (
                    "📝 Edit/Duplicate Signal Ignored"
                    if (signal.is_edit or result.existing_ticket)
                    else "⚠️ Signal Not Executed"
                )
                extra = ""
                if result.existing_ticket is not None and (signal.sl is not None or signal.tp is not None):
                    sl_hint = signal.sl if signal.sl is not None else 0
                    tp_hint = signal.tp if signal.tp is not None else 0
                    extra = f"\n💡 หากต้องการแก้ SL/TP ไม้เดิม พิมพ์:\n/sltp {result.existing_ticket} {sl_hint:g} {tp_hint:g}"
                await tg_bot.send_alert(
                    f"{header} ({signal.symbol} {signal.side})\n"
                    f"Reason: {result.message}{extra}"
                )

    async def position_monitor_loop() -> None:
        if not config.auto_lock_profit_enabled:
            logger.info("Auto-lock profit monitor is disabled.")
            return
        interval = max(0.5, config.position_monitor_interval_seconds)
        logger.info(
            "Auto-lock profit monitor started (min_tp=%d pts, trigger=%.0f%%, lock_sl=+%.0f%%, interval=%.1fs)",
            config.auto_lock_min_tp_points,
            config.auto_lock_trigger_pct,
            config.auto_lock_sl_pct,
            interval,
        )
        while True:
            try:
                events = await asyncio.to_thread(trader.check_and_apply_auto_lock_profit)
                if config.auto_lock_notify_telegram:
                    for ev in events:
                        await tg_bot.send_alert(
                            f"🛡️ Auto Lock Profit ({ev.symbol} {ev.side})\n"
                            f"🎫 Ticket: #{ev.ticket}\n"
                            f"📈 ราคาปัจจุบัน: {ev.current_price} (ถึง {ev.trigger_pct:g}% ของ TP {ev.tp_points} pts)\n"
                            f"🛑 ขยับ SL กันกำไร (+{ev.sl_pct:g}%): {ev.old_sl} → {ev.new_sl}\n"
                            f"🎯 TP: {ev.tp}"
                        )
            except asyncio.CancelledError:
                logger.info("Auto-lock profit monitor cancelled.")
                raise
            except Exception:
                logger.exception("Error in position monitor loop.")
            await asyncio.sleep(interval)

    monitor_task = asyncio.create_task(position_monitor_loop())
    try:
        await watcher.start(handle_line_notification)
    finally:
        monitor_task.cancel()
        try:
            await monitor_task
        except asyncio.CancelledError:
            pass
        watcher.stop()
        await tg_bot.stop()
        await asyncio.to_thread(trader.shutdown)
        logger.info("LINE-MT5 Bot shut down cleanly.")


def main() -> None:
    config = load_config()
    setup_logging(config.log_path, config.log_level)

    if not acquire_single_instance_lock():
        logger.error(
            "Another instance of LINE-MT5 Bot is already running on this machine! "
            "Exiting to prevent duplicate orders and Telegram conflicts."
        )
        sys.exit(1)

    errors = config.validate()
    if errors:
        logger.error("Configuration errors found in .env:")
        for err in errors:
            logger.error("  - %s", err)
        logger.error("Copy .env.example to .env and fill in the required values.")
        sys.exit(1)

    try:
        asyncio.run(run_bot(config))
    except KeyboardInterrupt:
        logger.info("Interrupted by user (Ctrl+C). Exiting...")


if __name__ == "__main__":
    main()

