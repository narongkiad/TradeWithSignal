import pytest

from services.signal_parser import SignalParser


@pytest.fixture
def parser() -> SignalParser:
    return SignalParser(
        symbol_map={"GOLD": "XAUUSD", "XAUUSD": "XAUUSD"},
        allowed_senders=["HT-PC"],
    )


def test_parse_real_gold_buy_signal(parser: SignalParser) -> None:
    msg = (
        "📊 Gold Buy 🟢\n\n"
        "📍จุดเข้า : 3779-77\n\n"
        "🎯 TP : 3787\n\n"
        "❌ SL : 3770\n\n"
        "⚠️ โปรดใช้วิจารณญาณและบริหารความเสี่ยง (MM) ของท่านเองทุกครั้งก่อนตัดสินใจ"
    )
    sig = parser.parse(msg, sender="HT-PC")
    assert sig is not None
    assert sig.raw_symbol == "GOLD"
    assert sig.symbol == "XAUUSD"
    assert sig.side == "BUY"
    assert sig.entry_low == 3777.0
    assert sig.entry_high == 3779.0
    assert sig.tp == 3787.0
    assert sig.sl == 3770.0
    assert sig.sender == "HT-PC"


def test_parse_real_gold_sell_signal(parser: SignalParser) -> None:
    msg = (
        "📊 Gold Sell 🔴\n\n"
        "📍จุดเข้า : 3780\n\n"
        "🎯 TP : 3772\n\n"
        "❌ SL : 3787\n\n"
        "⚠️ โปรดใช้วิจารณญาณและบริหารความเสี่ยง (MM) ของท่านเองทุกครั้งก่อนตัดสินใจ"
    )
    sig = parser.parse(msg, sender="HT-PC")
    assert sig is not None
    assert sig.raw_symbol == "GOLD"
    assert sig.symbol == "XAUUSD"
    assert sig.side == "SELL"
    assert sig.entry_low == 3780.0
    assert sig.entry_high == 3780.0
    assert sig.tp == 3772.0
    assert sig.sl == 3787.0


def test_parse_single_line_toast_with_sender_prefix(parser: SignalParser) -> None:
    # Windows Toast often collapses newlines and prefixes "Sender: ..."
    toast_body = "HT-PC: 📊 Gold Buy 🟢 📍จุดเข้า : 3779-77 🎯 TP : 3787 ❌ SL : 3770"
    sig = parser.parse(toast_body)
    assert sig is not None
    assert sig.sender == "HT-PC"
    assert sig.side == "BUY"
    assert sig.entry_low == 3777.0
    assert sig.entry_high == 3779.0
    assert sig.tp == 3787.0
    assert sig.sl == 3770.0


def test_parse_truncated_toast_without_sl_still_valid(parser: SignalParser) -> None:
    # If Windows Toast truncates before SL/TP, Entry is still enough to trigger with Emergency SL
    toast_body = "HT-PC: 📊 Gold Sell 🔴 📍จุดเข้า : 3780 🎯 TP : 3772"
    sig = parser.parse(toast_body)
    assert sig is not None
    assert sig.side == "SELL"
    assert sig.entry_low == 3780.0
    assert sig.tp == 3772.0
    assert sig.sl is None


def test_ignore_unauthorized_sender(parser: SignalParser) -> None:
    msg = "📊 Gold Buy 🟢\n📍จุดเข้า : 3779-77\n🎯 TP : 3787\n❌ SL : 3770"
    assert parser.parse(msg, sender="RandomMember") is None


@pytest.mark.parametrize(
    "casual_msg",
    [
        "Gold Buy สวยมากเลยวันนี้",
        "รอ Gold Buy แถว 3775 นะครับ TP 3787",
        "เมื่อกี้ Gold Sell 3780 ชน TP แล้วครับ เก็บกำไรกัน",
        "ปิด Gold Buy ก่อนนะครับ SL 3770",
        "Cancel Gold Sell 3780 ครับ",
        "เลื่อน SL กันทุนได้เลย Gold Buy TP 3787",
        "น่าจะขึ้นต่อนะ Gold Buy",
        "สวัสดีตอนเช้าครับทุกคน",
    ],
)
def test_ignore_casual_chat_and_updates(parser: SignalParser, casual_msg: str) -> None:
    assert parser.parse(casual_msg, sender="HT-PC") is None


def test_parse_truncated_toast_emoji_header_only(parser: SignalParser) -> None:
    # LINE PC toast may truncate right after the first line: "📊 Gold Buy 🟢..."
    sig = parser.parse("📊 Gold Buy 🟢...", sender="HT-PC")
    assert sig is not None
    assert sig.symbol == "XAUUSD"
    assert sig.side == "BUY"
    assert sig.sl is None
    assert sig.tp is None


def test_parse_decimal_abbreviated_range(parser: SignalParser) -> None:
    msg = "📊 Gold Buy 🟢\n📍จุดเข้า : 3779.5-77.5\n🎯 TP : 3787.5\n❌ SL : 3770.5"
    sig = parser.parse(msg, sender="HT-PC")
    assert sig is not None
    assert sig.entry_low == 3777.5
    assert sig.entry_high == 3779.5
    assert sig.tp == 3787.5
    assert sig.sl == 3770.5


def test_human_error_typo_in_entry_still_triggers_market_order(parser: SignalParser) -> None:
    msg = (
        "📊 Gold Buy 🟢\n"
        "📍จุดเข้า : ราคาตลาด\n"
        "🎯 TP : -\n"
        "❌ SL : พิมพ์ไม่ทัน"
    )
    sig = parser.parse(msg, sender="HT-PC")
    assert sig is not None
    assert sig.is_edit is False
    assert sig.symbol == "XAUUSD"
    assert sig.side == "BUY"
    assert sig.entry_low is None
    assert sig.tp is None
    assert sig.sl is None
    assert len(sig.warnings) >= 1


@pytest.mark.parametrize(
    "edit_msg",
    [
        "แก้ไข 📊 Gold Sell 🔴\n📍จุดเข้า : 3785\n🎯 TP : 3773\n❌ SL : 3791",
        "ขออภัยพิมพ์ผิด Gold Buy จุดเข้า : 3775 TP : 3787 SL : 3768",
        "แก้ SL Gold Sell เป็น 3792 นะครับ",
        "Update Gold Buy TP : 3790 SL : 3770",
    ],
)
def test_detect_edit_or_correction_messages(parser: SignalParser, edit_msg: str) -> None:
    sig = parser.parse(edit_msg, sender="HT-PC")
    assert sig is not None
    assert sig.is_edit is True
    assert sig.edit_keyword is not None


@pytest.mark.parametrize(
    "close_msg",
    [
        "พจป",
        "พจปปปนะครับนะ",
        "พจป ได้เลยค่ะ +800",
    ],
)
def test_match_close_keyword(parser: SignalParser, close_msg: str) -> None:
    assert parser.match_close_keyword(close_msg, sender="HT-PC") == "พจป"
    assert parser.match_close_keyword(close_msg, sender="RandomMember") is None


def test_normal_message_does_not_match_close_keyword(parser: SignalParser) -> None:
    assert parser.match_close_keyword("🔴+800", sender="HT-PC") is None
    assert parser.match_close_keyword("ส่งสติกเกอร์", sender="HT-PC") is None


@pytest.mark.parametrize(
    "hit_msg",
    [
        "Hit✅🏆+1100.",
        "Hit✅🏆986.",
        "hit tp แล้วครับ",
    ],
)
def test_match_cancel_pending_keyword(parser: SignalParser, hit_msg: str) -> None:
    assert parser.match_cancel_pending_keyword(hit_msg, sender="HT-PC") == "hit"
    assert parser.match_cancel_pending_keyword(hit_msg, sender="RandomMember") is None


def test_cancel_pending_keyword_ignores_unrelated_words(parser: SignalParser) -> None:
    assert parser.match_cancel_pending_keyword("white candle", sender="HT-PC") is None
    assert parser.match_cancel_pending_keyword("🔴+500", sender="HT-PC") is None

