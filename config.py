from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _parse_int_set(value: str | None) -> set[int]:
    if not value:
        return set()
    result: set[int] = set()
    for part in value.split(","):
        part = part.strip()
        if part:
            result.add(int(part))
    return result


def _parse_str_list(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in value.split(",") if part.strip()]


def _parse_symbol_map(value: str | None) -> dict[str, str]:
    mapping: dict[str, str] = {"GOLD": "XAUUSD", "XAUUSD": "XAUUSD"}
    if not value:
        return mapping
    for item in value.split(","):
        item = item.strip()
        if ":" in item:
            key, val = item.split(":", 1)
            key = key.strip().upper()
            val = val.strip()
            if key and val:
                mapping[key] = val
    return mapping


@dataclass(frozen=True)
class Config:
    dry_run: bool

    # LINE watcher
    target_group_name: str
    allowed_senders: list[str]
    poll_interval_seconds: float

    # Telegram
    telegram_bot_token: str
    allowed_telegram_user_ids: set[int]
    telegram_alert_chat_id: int | None

    # MT5
    mt5_login: int | None
    mt5_password: str | None
    mt5_server: str | None
    mt5_path: str | None

    # Trading & Guardrails
    symbol_map: dict[str, str] = field(default_factory=dict)
    default_lot_size: float = 0.01
    single_entry_lot_size: float = 0.02
    zone_split_orders: bool = True
    mt5_magic_number: int = 20260401
    mt5_deviation_points: int = 30
    use_signal_sltp: bool = True
    emergency_sl_points: int = 800
    cooldown_seconds: int = 120
    max_open_positions: int = 3
    max_spread_points: int = 80
    prevent_duplicate_same_side: bool = True
    require_entry_range: bool = True
    entry_range_tolerance_points: int = 0
    single_entry_tolerance_points: int = 150
    place_pending_on_out_of_range: bool = True
    pending_order_expire_minutes: int = 0

    # Auto-lock profit (breakeven+)
    auto_lock_profit_enabled: bool = True
    auto_lock_min_tp_points: int = 1000
    auto_lock_trigger_pct: float = 80.0
    auto_lock_sl_pct: float = 30.0
    auto_lock_notify_telegram: bool = True
    position_monitor_interval_seconds: float = 2.0

    # Close-on-keyword (e.g. "พจป") & Cancel-pending-on-keyword (e.g. "hit")
    close_on_keyword_enabled: bool = True
    close_keywords: list[str] = field(default_factory=lambda: ["พจป"])
    cancel_pending_keywords: list[str] = field(default_factory=lambda: ["hit"])
    close_keyword_runner_be_points: int = 200
    close_keyword_cooldown_seconds: int = 60

    # Paths & Logging
    db_path: Path = BASE_DIR / "storage" / "bot_state.db"
    log_path: Path = BASE_DIR / "logs" / "bot.log"
    log_level: str = "INFO"

    def resolve_symbol(self, raw_symbol: str) -> str:
        key = raw_symbol.strip().upper()
        return self.symbol_map.get(key, key)

    def validate(self) -> list[str]:
        """Return list of configuration errors (empty if valid)."""
        errors: list[str] = []
        if not self.telegram_bot_token or self.telegram_bot_token == "your_telegram_bot_token_here":
            errors.append("TELEGRAM_BOT_TOKEN is not set.")
        if not self.allowed_telegram_user_ids:
            errors.append("ALLOWED_TELEGRAM_USER_IDS must contain at least one Telegram user ID.")
        if self.telegram_alert_chat_id is None:
            errors.append("TELEGRAM_ALERT_CHAT_ID is not set.")
        if self.default_lot_size <= 0:
            errors.append("DEFAULT_LOT_SIZE must be greater than 0.")
        if self.emergency_sl_points < 0:
            errors.append("EMERGENCY_SL_POINTS cannot be negative.")
        if self.cooldown_seconds < 0:
            errors.append("COOLDOWN_SECONDS cannot be negative.")
        if self.max_open_positions <= 0:
            errors.append("MAX_OPEN_POSITIONS must be greater than 0.")
        return errors


def load_config(env_file: str | Path | None = None) -> Config:
    load_dotenv(dotenv_path=env_file or (BASE_DIR / ".env"))

    mt5_login_raw = os.getenv("MT5_LOGIN", "").strip()
    alert_chat_raw = os.getenv("TELEGRAM_ALERT_CHAT_ID", "").strip()

    db_rel = os.getenv("DB_PATH", "storage/bot_state.db").strip()
    log_rel = os.getenv("LOG_PATH", "logs/bot.log").strip()

    db_path = Path(db_rel)
    if not db_path.is_absolute():
        db_path = BASE_DIR / db_path

    log_path = Path(log_rel)
    if not log_path.is_absolute():
        log_path = BASE_DIR / log_path

    return Config(
        dry_run=_parse_bool(os.getenv("DRY_RUN"), default=True),
        target_group_name=os.getenv("TARGET_GROUP_NAME", "").strip(),
        allowed_senders=_parse_str_list(os.getenv("ALLOWED_SENDERS", "HT-PC")),
        poll_interval_seconds=float(os.getenv("POLL_INTERVAL_SECONDS", "1.5")),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        allowed_telegram_user_ids=_parse_int_set(os.getenv("ALLOWED_TELEGRAM_USER_IDS")),
        telegram_alert_chat_id=int(alert_chat_raw) if alert_chat_raw else None,
        mt5_login=int(mt5_login_raw) if mt5_login_raw else None,
        mt5_password=os.getenv("MT5_PASSWORD", "").strip() or None,
        mt5_server=os.getenv("MT5_SERVER", "").strip() or None,
        mt5_path=os.getenv("MT5_PATH", "").strip() or None,
        symbol_map=_parse_symbol_map(os.getenv("SYMBOL_MAP")),
        default_lot_size=float(os.getenv("DEFAULT_LOT_SIZE", "0.01")),
        single_entry_lot_size=float(os.getenv("SINGLE_ENTRY_LOT_SIZE", "0.02")),
        zone_split_orders=_parse_bool(os.getenv("ZONE_SPLIT_ORDERS"), default=True),
        mt5_magic_number=int(os.getenv("MT5_MAGIC_NUMBER", "20260401")),
        mt5_deviation_points=int(os.getenv("MT5_DEVIATION_POINTS", "30")),
        use_signal_sltp=_parse_bool(os.getenv("USE_SIGNAL_SLTP"), default=True),
        emergency_sl_points=int(os.getenv("EMERGENCY_SL_POINTS", "800")),
        cooldown_seconds=int(os.getenv("COOLDOWN_SECONDS", "120")),
        max_open_positions=int(os.getenv("MAX_OPEN_POSITIONS", "3")),
        max_spread_points=int(os.getenv("MAX_SPREAD_POINTS", "80")),
        prevent_duplicate_same_side=_parse_bool(
            os.getenv("PREVENT_DUPLICATE_SAME_SIDE"), default=True
        ),
        require_entry_range=_parse_bool(
            os.getenv("REQUIRE_ENTRY_RANGE"), default=True
        ),
        entry_range_tolerance_points=int(os.getenv("ENTRY_RANGE_TOLERANCE_POINTS", "0")),
        single_entry_tolerance_points=int(os.getenv("SINGLE_ENTRY_TOLERANCE_POINTS", "150")),
        place_pending_on_out_of_range=_parse_bool(
            os.getenv("PLACE_PENDING_ON_OUT_OF_RANGE"), default=True
        ),
        pending_order_expire_minutes=int(os.getenv("PENDING_ORDER_EXPIRE_MINUTES", "0")),
        auto_lock_profit_enabled=_parse_bool(
            os.getenv("AUTO_LOCK_PROFIT_ENABLED"), default=True
        ),
        auto_lock_min_tp_points=int(os.getenv("AUTO_LOCK_MIN_TP_POINTS", "1000")),
        auto_lock_trigger_pct=float(os.getenv("AUTO_LOCK_TRIGGER_PCT", "80")),
        auto_lock_sl_pct=float(os.getenv("AUTO_LOCK_SL_PCT", "30")),
        auto_lock_notify_telegram=_parse_bool(
            os.getenv("AUTO_LOCK_NOTIFY_TELEGRAM"), default=True
        ),
        position_monitor_interval_seconds=float(
            os.getenv("POSITION_MONITOR_INTERVAL_SECONDS", "2.0")
        ),
        close_on_keyword_enabled=_parse_bool(
            os.getenv("CLOSE_ON_KEYWORD_ENABLED"), default=True
        ),
        close_keywords=_parse_str_list(os.getenv("CLOSE_KEYWORDS", "พจป")),
        cancel_pending_keywords=_parse_str_list(os.getenv("CANCEL_PENDING_KEYWORDS", "hit")),
        close_keyword_runner_be_points=int(os.getenv("CLOSE_KEYWORD_RUNNER_BE_POINTS", "200")),
        close_keyword_cooldown_seconds=int(os.getenv("CLOSE_KEYWORD_COOLDOWN_SECONDS", "60")),
        db_path=db_path,
        log_path=log_path,
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
    )

