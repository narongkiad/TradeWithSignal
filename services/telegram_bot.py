from __future__ import annotations

import asyncio
import logging
import re

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import Config
from services.mt5_trader import MT5Trader, TradeResult
from services.signal_parser import ParsedSignal
from storage.state_db import StateDB

logger = logging.getLogger(__name__)

_TWO_NUMBERS_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*[,\s]\s*(\d+(?:\.\d+)?)\s*$")


class TelegramBotService:
    """Async Telegram bot for trade alerts and interactive SL/TP management."""

    def __init__(self, config: Config, trader: MT5Trader, state_db: StateDB) -> None:
        self.config = config
        self.trader = trader
        self.state_db = state_db
        self.app: Application = (
            Application.builder()
            .token(config.telegram_bot_token)
            .build()
        )
        self._register_handlers()

    def _register_handlers(self) -> None:
        self.app.add_handler(CommandHandler(["start", "help"], self._cmd_help))
        self.app.add_handler(CommandHandler("status", self._cmd_status))
        self.app.add_handler(CommandHandler("sltp", self._cmd_sltp))
        self.app.add_handler(CommandHandler("close", self._cmd_close))
        self.app.add_handler(
            MessageHandler(filters.TEXT & filters.REPLY & ~filters.COMMAND, self._handle_reply_sltp)
        )

    def _is_authorized(self, update: Update) -> bool:
        user = update.effective_user
        if user is None:
            return False
        if user.id not in self.config.allowed_telegram_user_ids:
            logger.warning("Unauthorized Telegram access attempt from user_id=%s", user.id)
            return False
        return True

    async def start(self) -> None:
        await self.app.initialize()
        await self.app.start()
        if self.app.updater is None:
            raise RuntimeError("Telegram Application updater is not available.")
        await self.app.updater.start_polling(drop_pending_updates=True)
        logger.info("Telegram bot polling started.")

    async def stop(self) -> None:
        if self.app.updater is not None and self.app.updater.running:
            await self.app.updater.stop()
        await self.app.stop()
        await self.app.shutdown()
        logger.info("Telegram bot stopped.")

    async def send_alert(self, text: str) -> int | None:
        if self.config.telegram_alert_chat_id is None:
            logger.warning("TELEGRAM_ALERT_CHAT_ID is not configured; cannot send alert.")
            return None
        try:
            msg = await self.app.bot.send_message(
                chat_id=self.config.telegram_alert_chat_id,
                text=text,
            )
            return int(msg.message_id)
        except Exception:
            logger.exception("Failed to send Telegram alert.")
            return None

    async def send_order_alert(self, result: TradeResult, signal: ParsedSignal) -> None:
        badge = "🧪 [DRY_RUN] " if result.is_dry_run else ""
        side_icon = "🟢" if result.side == "BUY" else "🔴"
        sl_note = f" ({result.sl_source})" if result.sl > 0 and result.sl_source else ""

        entry_zone_line = ""
        if signal.entry_low is not None and signal.entry_high is not None:
            if signal.entry_low == signal.entry_high:
                entry_zone_line = f"📍 Signal Entry: {signal.entry_low:g}\n"
            else:
                entry_zone_line = f"📍 Signal Entry: {signal.entry_high:g} - {signal.entry_low:g}\n"

        warnings_block = ""
        if result.warnings:
            warn_lines = "\n".join(f"⚠️ {w}" for w in result.warnings)
            warnings_block = f"\n{warn_lines}\n"

        if result.is_pending:
            title_line = f"{badge}⏳ Pending {result.order_kind} Placed {side_icon}"
            price_label = f"🎯 Limit Price: {result.entry_price}"
            expire_line = (
                f"⏱️ Expire: {result.expire_minutes} นาที (ยกเลิกอัตโนมัติถ้าไม่เกี่ยว)\n"
                if result.expire_minutes > 0
                else "⏱️ Expire: GTC (ยกเลิกอัตโนมัติเมื่อกลุ่มแจ้ง พจป / hit)\n"
            )
        else:
            title_line = f"{badge}✅ Order Opened {side_icon}"
            price_label = f"💵 Fill Price: {result.entry_price}"
            expire_line = ""

        text = (
            f"{title_line}\n"
            f"🎫 Ticket: #{result.ticket}\n"
            f"📊 Symbol: {result.symbol} ({result.side})\n"
            f"📦 Lot: {result.volume}\n"
            f"{price_label}\n"
            f"{expire_line}"
            f"{entry_zone_line}"
            f"🛑 SL: {result.sl}{sl_note}\n"
            f"🎯 TP: {result.tp}\n"
            f"{warnings_block}\n"
            f"↩️ Reply ข้อความนี้ด้วย: SL TP\n"
            f"ตัวอย่าง: 3770 3787 (หรือ 3770 0 เพื่อตั้งแค่ SL)"
        )

        msg_id = await self.send_alert(text)
        if msg_id is not None and result.ticket is not None:
            self.state_db.link_telegram_message(result.ticket, msg_id)

    async def _cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or update.message is None:
            return
        mode = "DRY_RUN (Simulation)" if self.config.dry_run else "ACTIVE (MT5 Execution)"
        await update.message.reply_text(
            f"🤖 LINE-MT5 Bot [{mode}]\n\n"
            "คำสั่งที่ใช้ได้:\n"
            "• Reply ข้อความออเดอร์ด้วย `SL TP` (เช่น `3770 3787` หรือ `3770 0`)\n"
            "• /sltp <ticket> <sl> <tp> — แก้ SL/TP ตามเลข Ticket\n"
            "• /status — ดูออเดอร์ที่บอทเปิดค้างอยู่\n"
            "• /close <ticket> — ปิดออเดอร์ฉุกเฉิน\n"
            "• /help — แสดงวิธีใช้งาน"
        )

    async def _cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or update.message is None:
            return

        if self.config.dry_run:
            recent = self.state_db.list_recent_orders(limit=5)
            if not recent:
                await update.message.reply_text("🧪 [DRY_RUN] ยังไม่มีออเดอร์จำลองในระบบ")
                return
            lines = ["🧪 [DRY_RUN] ออเดอร์จำลองล่าสุด:"]
            for rec in recent:
                lines.append(
                    f"• #{rec.ticket} {rec.symbol} {rec.side} {rec.volume} @ {rec.entry_price} "
                    f"| SL={rec.sl} TP={rec.tp}"
                )
            await update.message.reply_text("\n".join(lines))
            return

        positions = await asyncio.to_thread(self.trader.get_open_positions)
        pendings = await asyncio.to_thread(self.trader.get_pending_orders)
        if not positions and not pendings:
            await update.message.reply_text("📭 ไม่มีออเดอร์หรือ Pending Order ของบอทค้างอยู่ใน MT5")
            return

        total_active = len(positions) + len(pendings)
        lines = [f"📊 สถานะออเดอร์บอท ({total_active}/{self.config.max_open_positions}):"]
        total_profit = 0.0
        for p in positions:
            total_profit += p.profit
            icon = "🟢" if p.side == "BUY" else "🔴"
            lines.append(
                f"{icon} #{p.ticket} {p.symbol} {p.side} {p.volume}\n"
                f"   Open: {p.open_price} | Now: {p.current_price}\n"
                f"   SL: {p.sl} | TP: {p.tp} | P/L: {p.profit:+.2f}"
            )
        if pendings:
            lines.append("\n⏳ Pending Orders:")
            for o in pendings:
                icon = "🟢" if o.side == "BUY" else "🔴"
                lines.append(
                    f"{icon} #{o.ticket} {o.symbol} {o.order_kind} {o.volume} @ {o.price}\n"
                    f"   SL: {o.sl} | TP: {o.tp}"
                )
        if positions:
            lines.append(f"\n💰 Total P/L: {total_profit:+.2f}")
        await update.message.reply_text("\n".join(lines))

    async def _cmd_sltp(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or update.message is None:
            return
        args = context.args or []
        if len(args) != 3:
            await update.message.reply_text("รูปแบบไม่ถูกต้อง ใช้: /sltp <ticket> <sl> <tp>")
            return

        try:
            ticket = int(args[0])
            sl = float(args[1])
            tp = float(args[2])
        except ValueError:
            await update.message.reply_text("❌ กรุณากรอกเป็นตัวเลขเท่านั้น เช่น /sltp 123456 3770 3787")
            return

        if sl < 0 or tp < 0:
            await update.message.reply_text("❌ ค่า SL และ TP ต้องไม่ติดลบ (ใส่ 0 เพื่อไม่ตั้ง)")
            return

        ok, msg = await asyncio.to_thread(self.trader.modify_sltp, ticket, sl, tp)
        prefix = "✅" if ok else "❌"
        await update.message.reply_text(f"{prefix} {msg}")

    async def _cmd_close(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or update.message is None:
            return
        args = context.args or []
        if len(args) != 1:
            await update.message.reply_text("รูปแบบไม่ถูกต้อง ใช้: /close <ticket>")
            return

        try:
            ticket = int(args[0])
        except ValueError:
            await update.message.reply_text("❌ เลข Ticket ต้องเป็นตัวเลขเท่านั้น")
            return

        ok, msg = await asyncio.to_thread(self.trader.close_position, ticket)
        prefix = "✅" if ok else "❌"
        await update.message.reply_text(f"{prefix} {msg}")

    async def _handle_reply_sltp(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or update.message is None:
            return
        reply = update.message.reply_to_message
        if reply is None:
            return

        record = self.state_db.get_order_by_telegram_msg(reply.message_id)
        if record is None:
            return  # Replied to an unrelated message

        raw_text = (update.message.text or "").strip()
        match = _TWO_NUMBERS_RE.match(raw_text)
        if not match:
            await update.message.reply_text(
                "❌ รูปแบบราคาไม่ถูกต้อง\nกรุณาพิมพ์ตัวเลข 2 ค่า: `SL TP` (เช่น `3770 3787` หรือ `3770 0`)"
            )
            return

        sl = float(match.group(1))
        tp = float(match.group(2))
        ok, msg = await asyncio.to_thread(self.trader.modify_sltp, record.ticket, sl, tp)
        prefix = "✅" if ok else "❌"
        await update.message.reply_text(f"{prefix} {msg}")

