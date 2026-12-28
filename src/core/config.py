from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv
from psycopg import ProgrammingError
from psycopg.conninfo import conninfo_to_dict


@dataclass(slots=True)
class Settings:
    bot_token: str
    alert_bot_token: str
    ficbook_login: str
    ficbook_password: str
    ficbook_backup_login: str
    ficbook_backup_password: str
    ficbook_account_3_login: str
    ficbook_account_3_password: str
    ficbook_account_4_login: str
    ficbook_account_4_password: str
    ficbook_account_5_login: str
    ficbook_account_5_password: str
    ao3_login: str
    ao3_password: str
    wattpad_login: str
    wattpad_password: str
    hogwartsnet_login: str
    hogwartsnet_password: str
    litnet_login: str
    litnet_password: str
    ranobelib_login: str
    ranobelib_password: str
    admin_chat_id: int | None
    log_level: str
    data_dir: Path
    database_url: str
    metrics_host: str
    metrics_port: int
    ficbook_max_concurrent_downloads: int
    ficbook_download_interval_seconds: float
    ficbook_request_delay_seconds: float
    ficbook_retry_attempts: int
    ficbook_retry_base_delay_seconds: float
    ficbook_retry_max_delay_seconds: float
    premium_queue_user_ids: frozenset[int]
    history_retention_days: int = 30
    telegram_test_mode: bool = False
    ao3_browser_first: bool = False


def load_settings() -> Settings:
    load_dotenv()
    token = os.getenv("BOT_TOKEN", "").strip()
    database_url = os.getenv('DATABASE_URL', '').strip()
    data_dir = Path(os.getenv('DATA_DIR', 'data')).resolve()
    alert_token = os.getenv('ALERT_BOT_TOKEN', '').strip()
    admin_id = _parse_chat_id(os.getenv('ADMIN_CHAT_ID', '').strip())
    mode = os.getenv('TELEGRAM_TEST_MODE', '0').strip()
    if mode not in {'0', '1'}:
        raise RuntimeError('TELEGRAM_TEST_MODE must be 0 or 1')
    if mode == '1':
        test_token = os.getenv('TEST_BOT_TOKEN', '').strip()
        test_database = os.getenv('TEST_DATABASE_URL', '').strip()
        test_directory = os.getenv('TEST_DATA_DIR', '').strip()
        if not (test_token and test_database and test_directory):
            raise RuntimeError('Test mode requires TEST_BOT_TOKEN, TEST_DATABASE_URL and TEST_DATA_DIR')
        test_dir = Path(test_directory).resolve()
        try:
            test_name = conninfo_to_dict(test_database).get('dbname')
            production = conninfo_to_dict(database_url) if database_url else {}
            production_name = production.get('dbname') or production.get('user')
        except (ProgrammingError, ValueError):
            raise RuntimeError('Invalid database configuration for test mode') from None
        if (test_token.split(':')[0] in {token.split(':')[0], alert_token.split(':')[0]} or not test_name
                or test_name == production_name or test_dir == data_dir
                or test_dir in data_dir.parents or data_dir in test_dir.parents):
            raise RuntimeError('Test mode requires a separate bot, database name and data directory')
        token, database_url, data_dir, alert_token = test_token, test_database, test_dir, ''
        admin_id = _parse_chat_id(os.getenv('TEST_ADMIN_CHAT_ID', '').strip())
    if not token:
        raise RuntimeError("BOT_TOKEN is required")
    if not database_url:
        raise RuntimeError('DATABASE_URL is required')
    backup_login = os.getenv("FICBOOK_ACCOUNT_2_LOGIN", "").strip()
    backup_password = os.getenv("FICBOOK_ACCOUNT_2_PASSWORD", "").strip()
    if not (backup_login or backup_password):
        backup_login = os.getenv("FICBOOK_BACKUP_LOGIN", "").strip()
        backup_password = os.getenv("FICBOOK_BACKUP_PASSWORD", "").strip()
    return Settings(
        bot_token=token,
        alert_bot_token=alert_token,
        ficbook_login=os.getenv("FICBOOK_LOGIN", "").strip(),
        ficbook_password=os.getenv("FICBOOK_PASSWORD", "").strip(),
        ficbook_backup_login=backup_login,
        ficbook_backup_password=backup_password,
        ficbook_account_3_login=os.getenv("FICBOOK_ACCOUNT_3_LOGIN", "").strip(),
        ficbook_account_3_password=os.getenv("FICBOOK_ACCOUNT_3_PASSWORD", "").strip(),
        ficbook_account_4_login=os.getenv("FICBOOK_ACCOUNT_4_LOGIN", "").strip(),
        ficbook_account_4_password=os.getenv("FICBOOK_ACCOUNT_4_PASSWORD", "").strip(),
        ficbook_account_5_login=os.getenv("FICBOOK_ACCOUNT_5_LOGIN", "").strip(),
        ficbook_account_5_password=os.getenv("FICBOOK_ACCOUNT_5_PASSWORD", "").strip(),
        ao3_login=os.getenv("AO3_LOGIN", "").strip(),
        ao3_password=os.getenv("AO3_PASSWORD", "").strip(),
        wattpad_login=os.getenv("WATTPAD_LOGIN", "").strip(),
        wattpad_password=os.getenv("WATTPAD_PASSWORD", "").strip(),
        hogwartsnet_login=os.getenv("HOGWARTSNET_LOGIN", "").strip(),
        hogwartsnet_password=os.getenv("HOGWARTSNET_PASSWORD", "").strip(),
        litnet_login=os.getenv("LITNET_LOGIN", "").strip(),
        litnet_password=os.getenv("LITNET_PASSWORD", "").strip(),
        ranobelib_login=os.getenv("RANOBELIB_LOGIN", "").strip(),
        ranobelib_password=os.getenv("RANOBELIB_PASSWORD", "").strip(),
        admin_chat_id=admin_id,
        log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        data_dir=data_dir,
        database_url=database_url,
        metrics_host=os.getenv("METRICS_HOST", "0.0.0.0").strip(),
        metrics_port=int(os.getenv("METRICS_PORT", "8000")),
        ficbook_max_concurrent_downloads=max(1, int(os.getenv("FICBOOK_MAX_CONCURRENT_DOWNLOADS", "1"))),
        ficbook_download_interval_seconds=max(0.0, float(os.getenv("FICBOOK_DOWNLOAD_INTERVAL_SECONDS", "8"))),
        ficbook_request_delay_seconds=max(0.0, float(os.getenv("FICBOOK_REQUEST_DELAY_SECONDS", "1.5"))),
        ficbook_retry_attempts=max(1, int(os.getenv("FICBOOK_RETRY_ATTEMPTS", "3"))),
        ficbook_retry_base_delay_seconds=max(0.0, float(os.getenv("FICBOOK_RETRY_BASE_DELAY_SECONDS", "8"))),
        ficbook_retry_max_delay_seconds=max(0.0, float(os.getenv("FICBOOK_RETRY_MAX_DELAY_SECONDS", "45"))),
        premium_queue_user_ids=_parse_user_ids(os.getenv("PREMIUM_QUEUE_USER_IDS", "")),
        history_retention_days=history_retention_days(),
        telegram_test_mode=mode == '1',
        ao3_browser_first=os.getenv('AO3_BROWSER_FIRST', '0').strip() == '1',
    )


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _parse_chat_id(value: str) -> int | None:
    if not value:
        return None
    return int(value)


def history_retention_days() -> int:
    days = int(os.getenv("HISTORY_RETENTION_DAYS", "30"))
    if days < 30:
        raise ValueError("HISTORY_RETENTION_DAYS must be at least 30 to preserve active_users_30d")
    return days


def _parse_user_ids(value: str) -> frozenset[int]:
    user_ids: set[int] = set()
    for chunk in value.replace(";", ",").split(","):
        text = chunk.strip()
        if text:
            user_ids.add(int(text))
    return frozenset(user_ids)
