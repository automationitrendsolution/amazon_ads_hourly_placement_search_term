"""Settings from .env. Values already in the environment win, so a managed host can inject
secrets without touching the file. Nothing here is ever printed: `describe()` masks secrets.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .errors import ConfigError

HERE = Path(__file__).resolve().parent.parent
DEFAULT_REPORT_NAME = "hourly_placment_search_term_Automation"  # spelled as the report is saved in Amazon
ADS_HOST = re.compile(r"^advertising\.amazon\.[a-z.]{2,8}$")

# Each database setting under its documented name first, then the name the PPC backend uses.
DB_KEYS = {
    "host": ("SOURCE_DB_HOST", "ITREND_DB_HOST"),
    "port": ("SOURCE_DB_PORT", "ITREND_DB_PORT"),
    "name": ("SOURCE_DB_NAME", "ITREND_DB_NAME"),
    "user": ("SOURCE_DB_USER", "ITREND_DB_USER"),
    "password": ("SOURCE_DB_PASSWORD", "ITREND_DB_PASSWORD"),
}


def load_env(path: str | Path) -> None:
    """Read KEY=value lines. A quoted value is taken whole (a password may hold '#'); in an
    unquoted one a trailing ' #' comment is dropped."""
    path = Path(path)
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[7:].strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if value[:1] in ("'", '"') and value.find(value[0], 1) > 0:
            value = value[1 : value.find(value[0], 1)]
        elif value.startswith("#"):
            value = ""
        else:
            value = value.split(" #")[0].strip()
        if key and key not in os.environ:
            os.environ[key] = value


def env(*names: str, default: str = "") -> str:
    for name in names:
        value = os.environ.get(name)
        if value:
            return value.strip()
    return default


def _number(name: str, default: float, minimum: float) -> float:
    raw = env(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number, not {raw!r}") from None
    if value < minimum:
        raise ConfigError(f"{name} must be at least {minimum:g}")
    return value


def _path(name: str, default: str) -> Path:
    path = Path(env(name, default=default)).expanduser()
    return path if path.is_absolute() else HERE / path


@dataclass
class Settings:
    report_url: str
    report_name: str
    email: str
    password: str = field(repr=False)
    account_id: str = ""
    countries: tuple[str, ...] = ()
    db_host: str = ""
    db_port: int = 3306
    db_name: str = ""
    db_user: str = ""
    db_password: str = field(repr=False, default="")
    data_dir: Path = HERE / "data"
    log_file: Path = HERE / "logs" / "cron.log"
    profile_dir: Path = HERE / "data" / "browser-profile"
    download_dir: Path = HERE / "data" / "downloads"
    headless: bool = True
    interval_minutes: int = 20
    max_retries: int = 3
    timeout_seconds: int = 120
    batch_size: int = 2000
    db_workers: int = 6
    report_wait_minutes: float = 10
    poll_seconds: float = 60
    run_timeout_minutes: int = 180
    max_invalid_pct: float = 5
    date_order: str = "MDY"
    keep_download_days: int = 14
    delete_loaded_files: bool = True
    log_max_mb: float = 20
    column_map: dict[str, str] = field(default_factory=dict)
    alert_webhook: str = field(repr=False, default="")

    @property
    def secrets(self) -> tuple[str, ...]:
        return tuple(x for x in (self.password, self.db_password, self.alert_webhook) if x)

    @property
    def screenshot_dir(self) -> Path:
        return self.data_dir / "screenshots"

    def ensure_dirs(self) -> None:
        """The profile holds a live session and downloads hold ad data: owner-only."""
        for folder in (self.data_dir, self.profile_dir, self.download_dir, self.screenshot_dir):
            folder.mkdir(parents=True, exist_ok=True)
            try:
                folder.chmod(0o700)
            except OSError:
                pass

    def describe(self) -> list[tuple[str, str]]:
        def masked(v: str) -> str:
            return f"set ({len(v)} chars)" if v else "MISSING"

        def short(path: Path) -> str:
            return str(path.relative_to(HERE)) if path.is_relative_to(HERE) else str(path)

        return [
            ("Report", self.report_name),
            ("Report URL", self.report_url.split("?")[0] or "MISSING"),
            ("Amazon account", mask_email(self.email) if self.email else "MISSING"),
            ("Amazon password", masked(self.password)),
            ("Entity ID", self.account_id or "not pinned"),
            ("Database", f"{self.db_user}@{self.db_host}:{self.db_port}/{self.db_name}" if self.db_host else "MISSING"),
            ("Browser profile", short(self.profile_dir)),
            ("Log file", short(self.log_file)),
        ]


def mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    if not domain:
        return "***"
    return f"{local[:2]}***@{domain}"


def from_env(*, need_ads: bool = False, need_db: bool = False) -> Settings:
    db = {k: env(*names) for k, names in DB_KEYS.items()}
    url, email = env("AMAZON_ADS_REPORT_URL"), env("AMAZON_ADS_EMAIL")
    missing = []
    if need_ads:
        missing += [n for n, v in (("AMAZON_ADS_REPORT_URL", url), ("AMAZON_ADS_EMAIL", email)) if not v]
    if need_db:
        missing += [DB_KEYS[k][0] for k in ("host", "name", "user", "password") if not db[k]]
    if missing:
        raise ConfigError("missing in .env: " + ", ".join(missing))
    if url:
        parts = urlsplit(url)
        if parts.scheme != "https" or not ADS_HOST.match(parts.hostname or ""):
            raise ConfigError("AMAZON_ADS_REPORT_URL must be an https://advertising.amazon.* page")

    column_map = {}
    for pair in env("AMAZON_ADS_COLUMN_MAP").split(";"):
        if pair.strip():
            header, sep, column = pair.rpartition("=")
            if not sep or not header.strip() or not column.strip():
                raise ConfigError("AMAZON_ADS_COLUMN_MAP entries must look like 'Header=column; Header=column'")
            column_map[header.strip()] = column.strip()
    date_order = env("AMAZON_ADS_DATE_ORDER", default="MDY").upper()
    if date_order not in ("MDY", "DMY"):
        raise ConfigError("AMAZON_ADS_DATE_ORDER must be MDY or DMY")

    return Settings(
        report_url=url,
        report_name=env("AMAZON_ADS_REPORT_NAME", default=DEFAULT_REPORT_NAME),
        email=email,
        password=os.environ.get("AMAZON_ADS_PASSWORD", ""),
        account_id=env("AMAZON_ADS_ACCOUNT_ID"),
        countries=tuple(c.strip().upper() for c in env("AMAZON_ADS_COUNTRIES").split(",") if c.strip()),
        db_host=db["host"],
        db_port=int(_number(DB_KEYS["port"][0], float(db["port"] or 3306), 1)),
        db_name=db["name"],
        db_user=db["user"],
        db_password=db["password"],
        data_dir=_path("AMAZON_ADS_DATA_DIR", "data"),
        log_file=HERE / "logs" / "cron.log",
        profile_dir=_path("AMAZON_ADS_BROWSER_PROFILE_DIR", "data/browser-profile"),
        download_dir=_path("AMAZON_ADS_DOWNLOAD_DIR", "data/downloads"),
        headless=env("AMAZON_ADS_HEADLESS", default="true").lower() not in ("0", "false", "no", "off"),
        interval_minutes=int(_number("AMAZON_ADS_CRON_INTERVAL_MINUTES", 20, 1)),
        max_retries=int(_number("AMAZON_ADS_MAX_RETRIES", 3, 1)),
        timeout_seconds=int(_number("AMAZON_ADS_REQUEST_TIMEOUT", 120, 5)),
        batch_size=int(_number("AMAZON_ADS_BATCH_SIZE", 2000, 1)),
        db_workers=min(int(_number("AMAZON_ADS_DB_WORKERS", 6, 1)), 16),
        report_wait_minutes=_number("AMAZON_ADS_REPORT_WAIT_MINUTES", 10, 0),
        poll_seconds=_number("AMAZON_ADS_POLL_SECONDS", 60, 10),
        run_timeout_minutes=int(_number("AMAZON_ADS_RUN_TIMEOUT_MINUTES", 180, 5)),
        max_invalid_pct=_number("AMAZON_ADS_MAX_INVALID_PCT", 5, 0),
        date_order=date_order,
        keep_download_days=int(_number("AMAZON_ADS_KEEP_DOWNLOAD_DAYS", 14, 1)),
        delete_loaded_files=env("AMAZON_ADS_DELETE_LOADED_FILES", default="true").lower()
        not in ("0", "false", "no", "off"),
        log_max_mb=_number("AMAZON_ADS_LOG_MAX_MB", 20, 1),
        column_map=column_map,
        alert_webhook=env("CRON_ALERT_WEBHOOK"),
    )
