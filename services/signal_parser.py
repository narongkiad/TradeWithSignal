from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

Side = Literal["BUY", "SELL"]

# Casual chat / trade-update keywords that should NOT open a new order
DEFAULT_BLACKLIST_KEYWORDS: tuple[str, ...] = (
    "รอ",
    "น่าจะ",
    "เมื่อกี้",
    "ปิด",
    "cancel",
    "ยกเลิก",
    "เก็บกำไร",
    "ชน tp",
    "ชน sl",
    "ถึง tp",
    "โดน sl",
    "กันทุน",
    "เลื่อน sl",
    "หน้าทุน",
    "สรุป",
    "บวกแล้ว",
    "ไม่เข้า",
    "ระวัง",
)

# Keywords indicating a correction/edit to an existing signal (never open a duplicate order)
DEFAULT_EDIT_KEYWORDS: tuple[str, ...] = (
    "แก้ไข",
    "แก้เป็น",
    "แก้จุดเข้า",
    "แก้ sl",
    "แก้ tp",
    "แก้",
    "เปลี่ยน",
    "ปรับ",
    "พิมพ์ผิด",
    "ขออภัย",
    "edit",
    "update",
    "fix",
    "correction",
)

# Known instrument token: GOLD, XAUUSD, EURUSD, GBPJPY, etc. (with optional broker suffix)
_SYMBOL_TOKEN = r"(?:GOLD|XAUUSD[A-Z0-9._-]*|XAGUSD[A-Z0-9._-]*|[A-Z]{6}[A-Z0-9._-]*)"

# Matches "Gold Buy", "📊 Gold Sell 🔴", "XAUUSD BUY"
_SYMBOL_FIRST_RE = re.compile(
    rf"\b({_SYMBOL_TOKEN})\s+(BUY|SELL)\b",
    re.IGNORECASE,
)

# Matches "BUY Gold", "SELL XAUUSD"
_SIDE_FIRST_RE = re.compile(
    rf"\b(BUY|SELL)\s+({_SYMBOL_TOKEN})\b",
    re.IGNORECASE,
)

# Matches "📍จุดเข้า : 3779-77", "จุดเข้า : 3780", "Entry: 2650.5 - 2648.5"
_ENTRY_RE = re.compile(
    r"(?:จุดเข้า|entry)\s*[:：=]?\s*(\d+(?:\.\d+)?)(?:\s*[-–~ถึง]\s*(\d+(?:\.\d+)?))?",
    re.IGNORECASE,
)

# Matches "🎯 TP : 3787", "TP1: 3787.5"
_TP_RE = re.compile(
    r"\bTP\d?\s*[:：=]?\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)

# Matches "❌ SL : 3770", "SL: 3770.5"
_SL_RE = re.compile(
    r"\bSL\s*[:：=]?\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)

# Detects signal field labels even if the sender made a typo in the number (e.g. "จุดเข้า : 378o")
_SIGNAL_LABEL_RE = re.compile(
    r"(?:จุดเข้า|entry|\bTP\d?|\bSL)\s*[:：=]",
    re.IGNORECASE,
)

# Disclaimer line in HT-PC signals (stripped before blacklist/edit check)
_DISCLAIMER_RE = re.compile(
    r"^(?:⚠️\s*)?.*โปรดใช้วิจารณญาณ.*$",
    re.MULTILINE,
)

# Exact HT-PC emoji signal header (still matches if Windows Toast truncates after line 1)
_EMOJI_HEADER_RE = re.compile(
    rf"📊\s*({_SYMBOL_TOKEN})\s+(BUY|SELL)\s*[🟢🔴]",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ParsedSignal:
    raw_symbol: str
    symbol: str
    side: Side
    entry_low: float | None
    entry_high: float | None
    tp: float | None
    sl: float | None
    sender: str | None
    raw_text: str
    is_edit: bool = False
    edit_keyword: str | None = None
    warnings: tuple[str, ...] = ()


def _safe_float(value: str | None) -> float | None:
    if not value:
        return None
    try:
        num = float(value)
        return num if num > 0 else None
    except ValueError:
        return None


def _expand_abbreviated_price(first_str: str, second_str: str) -> float | None:
    """
    Expand shorthand range like '3779-77' -> 3777.0 or '3779.5-77.5' -> 3777.5.
    Returns None if malformed instead of raising.
    """
    try:
        first_int = first_str.split(".", 1)[0]
        second_int = second_str.split(".", 1)[0]
        if len(second_int) < len(first_int):
            prefix = first_int[: len(first_int) - len(second_int)]
            return float(prefix + second_str)
        return float(second_str)
    except ValueError:
        return None


def _strip_disclaimer(text: str) -> str:
    return _DISCLAIMER_RE.sub("", text).strip()


def _find_keyword(text: str, keywords: tuple[str, ...]) -> str | None:
    lowered = text.lower()
    for word in keywords:
        if word.lower() in lowered:
            return word
    return None


class SignalParser:
    """
    Parses LINE signal messages (such as HT-PC Gold Buy/Sell format) into structured signals.
    Tolerates human typos in Entry/TP/SL numbers (still executes BUY/SELL at market price)
    and flags correction/edit messages so duplicate orders are never opened.
    """

    def __init__(
        self,
        symbol_map: dict[str, str] | None = None,
        allowed_senders: list[str] | None = None,
        blacklist_keywords: tuple[str, ...] = DEFAULT_BLACKLIST_KEYWORDS,
        edit_keywords: tuple[str, ...] = DEFAULT_EDIT_KEYWORDS,
        close_keywords: tuple[str, ...] = ("พจป",),
        cancel_pending_keywords: tuple[str, ...] = ("hit",),
        require_structured_field: bool = True,
    ) -> None:
        self.symbol_map = {
            k.upper(): v for k, v in (symbol_map or {"GOLD": "XAUUSD", "XAUUSD": "XAUUSD"}).items()
        }
        self.allowed_senders = [s.strip().lower() for s in (allowed_senders or []) if s.strip()]
        self.blacklist_keywords = blacklist_keywords
        self.edit_keywords = edit_keywords
        self.close_keywords = tuple(k.strip() for k in close_keywords if k.strip())
        self.cancel_pending_keywords = tuple(k.strip() for k in cancel_pending_keywords if k.strip())
        self.require_structured_field = require_structured_field

    def _extract_sender_and_body(self, text: str, sender: str | None) -> tuple[str | None, str]:
        cleaned = text.strip()
        detected_sender = sender.strip() if sender else None
        if detected_sender is None:
            sender_match = re.match(r"^([^:\n]{1,40}):\s+(.+)$", cleaned, re.DOTALL)
            if sender_match:
                candidate_sender = sender_match.group(1).strip()
                if candidate_sender.upper() not in {"TP", "SL", "ENTRY", "จุดเข้า"}:
                    detected_sender = candidate_sender
                    cleaned = sender_match.group(2).strip()
        return detected_sender, cleaned

    def match_close_keyword(self, text: str, sender: str | None = None) -> str | None:
        """
        Return the matched close keyword (e.g. 'พจป' in 'พจปปปนะครับนะ') if the message
        instructs closing/managing active positions, respecting allowed_senders. Otherwise None.
        """
        if not text or not text.strip() or not self.close_keywords:
            return None

        detected_sender, cleaned = self._extract_sender_and_body(text, sender)
        if self.allowed_senders:
            if not detected_sender or detected_sender.lower() not in self.allowed_senders:
                return None

        return _find_keyword(cleaned, self.close_keywords)

    def match_cancel_pending_keyword(self, text: str, sender: str | None = None) -> str | None:
        """
        Return the matched cancel-pending keyword (e.g. 'hit' in 'Hit✅🏆+1100.') if the message
        indicates a previous signal hit TP and unfilled pending limit orders should be cancelled.
        """
        if not text or not text.strip() or not self.cancel_pending_keywords:
            return None

        detected_sender, cleaned = self._extract_sender_and_body(text, sender)
        if self.allowed_senders:
            if not detected_sender or detected_sender.lower() not in self.allowed_senders:
                return None

        lowered = cleaned.lower()
        for kw in self.cancel_pending_keywords:
            kw_low = kw.lower()
            if kw_low.isascii() and kw_low.isalpha():
                if re.search(rf"(?<![a-z]){re.escape(kw_low)}(?![a-z])", lowered):
                    return kw
            elif kw_low in lowered:
                return kw
        return None

    def parse(self, text: str, sender: str | None = None) -> ParsedSignal | None:
        """
        Parse raw LINE message text into a ParsedSignal, or return None if ignored.
        Handles multiline messages, single-line Windows Toast previews, typos in price fields,
        and edit/correction notices.
        """
        if not text or not text.strip():
            return None

        cleaned = text.strip()
        detected_sender = sender.strip() if sender else None

        # LINE PC group notifications often format body as "SenderName: message..."
        if detected_sender is None:
            sender_match = re.match(r"^([^:\n]{1,40}):\s+(.+)$", cleaned, re.DOTALL)
            if sender_match:
                candidate_sender = sender_match.group(1).strip()
                if candidate_sender.upper() not in {"TP", "SL", "ENTRY", "จุดเข้า"}:
                    detected_sender = candidate_sender
                    cleaned = sender_match.group(2).strip()

        # Check allowed senders if configured
        if self.allowed_senders:
            if not detected_sender or detected_sender.lower() not in self.allowed_senders:
                return None

        # Remove disclaimer before checking blacklist & edit keywords
        body_for_checks = _strip_disclaimer(cleaned)
        if _find_keyword(body_for_checks, self.blacklist_keywords):
            return None

        edit_kw = _find_keyword(body_for_checks, self.edit_keywords)

        # Extract symbol and side
        raw_symbol: str | None = None
        side: Side | None = None

        m1 = _SYMBOL_FIRST_RE.search(body_for_checks)
        if m1:
            raw_symbol = m1.group(1).upper()
            side = m1.group(2).upper()  # type: ignore[assignment]
        else:
            m2 = _SIDE_FIRST_RE.search(body_for_checks)
            if m2:
                side = m2.group(1).upper()  # type: ignore[assignment]
                raw_symbol = m2.group(2).upper()

        if not raw_symbol or not side:
            return None

        warnings: list[str] = []

        # Extract Entry (defensively, tolerating human typos)
        entry_low: float | None = None
        entry_high: float | None = None
        entry_match = _ENTRY_RE.search(body_for_checks)
        if entry_match:
            first_str = entry_match.group(1)
            second_str = entry_match.group(2)
            p1 = _safe_float(first_str)
            if p1 is not None:
                if second_str:
                    p2 = _expand_abbreviated_price(first_str, second_str)
                    if p2 is not None:
                        entry_low, entry_high = min(p1, p2), max(p1, p2)
                    else:
                        entry_low, entry_high = p1, p1
                        warnings.append("ช่วงราคาจุดเข้าไม่สมบูรณ์ — ใช้ราคาตลาดเข้าออเดอร์แทน")
                else:
                    entry_low, entry_high = p1, p1
        elif re.search(r"(?:จุดเข้า|entry)", body_for_checks, re.IGNORECASE):
            warnings.append("ตัวเลขจุดเข้าไม่ถูกต้อง/พิมพ์ผิด — ใช้ราคาตลาดเข้าออเดอร์แทน")

        tp_match = _TP_RE.search(body_for_checks)
        tp = _safe_float(tp_match.group(1)) if tp_match else None
        if tp is None and re.search(r"\bTP\d?\s*[:：=]", body_for_checks, re.IGNORECASE):
            warnings.append("ตัวเลข TP ไม่ถูกต้อง/พิมพ์ผิด — ข้าม TP")

        sl_match = _SL_RE.search(body_for_checks)
        sl = _safe_float(sl_match.group(1)) if sl_match else None
        if sl is None and re.search(r"\bSL\s*[:：=]", body_for_checks, re.IGNORECASE):
            warnings.append("ตัวเลข SL ไม่ถูกต้อง/พิมพ์ผิด — จะใช้ Emergency SL แทน")

        # Strict guard against casual chat mentioning "Gold Buy" without signal fields
        has_emoji_header = _EMOJI_HEADER_RE.search(body_for_checks) is not None
        has_signal_label = _SIGNAL_LABEL_RE.search(body_for_checks) is not None
        if (
            self.require_structured_field
            and not has_emoji_header
            and not has_signal_label
            and entry_low is None
            and tp is None
            and sl is None
            and edit_kw is None
        ):
            return None

        mapped_symbol = self.symbol_map.get(raw_symbol, raw_symbol)
        return ParsedSignal(
            raw_symbol=raw_symbol,
            symbol=mapped_symbol,
            side=side,
            entry_low=entry_low,
            entry_high=entry_high,
            tp=tp,
            sl=sl,
            sender=detected_sender,
            raw_text=text.strip(),
            is_edit=edit_kw is not None,
            edit_keyword=edit_kw,
            warnings=tuple(warnings),
        )
