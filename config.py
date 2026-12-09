"""Application configuration and logging setup."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent


@dataclass(frozen=True)
class ERPConfig:
    """Configuration for Desire iERP browser automation."""

    mode: str
    base_url: str
    login_url: str
    dashboard_url: str
    finance_default_url: str
    cash_pay_vouchers_url: str
    cash_pay_voucher_detail_url: str
    view_upload_files_url: str
    username: str
    password: str
    company: str
    year: str
    date_format: str
    headless: bool
    slow_mo_ms: int
    navigation_timeout_ms: int
    download_timeout_ms: int
    block_heavy_resources: bool
    restart_browser_every: int
    memory_stop_percent: int

    def __repr__(self) -> str:
        return (
            f"ERPConfig(mode={self.mode!r}, base_url={self.base_url!r}, "
            f"username={self.username!r}, company={self.company!r}, "
            f"year={self.year!r}, headless={self.headless!r})"
        )


@dataclass(frozen=True)
class PathConfig:
    """Local filesystem paths used by the application."""

    base_dir: Path
    storage_dir: Path
    downloaded_vouchers_dir: Path
    supporting_documents_dir: Path
    extracted_data_dir: Path
    output_dir: Path
    logs_dir: Path
    master_rules_path: Path
    database_path: Path
    database_url: str

    def ensure_directories(self) -> None:
        """Create required runtime directories if they do not exist."""
        for directory in (
            self.storage_dir,
            self.downloaded_vouchers_dir,
            self.supporting_documents_dir,
            self.extracted_data_dir,
            self.output_dir,
            self.logs_dir,
            self.master_rules_path.parent,
            self.database_path.parent,
        ):
            directory.mkdir(parents=True, exist_ok=True)


@dataclass(frozen=True)
class GeminiConfig:
    """Configuration for Gemini API usage."""

    api_key: str
    model: str
    enabled: bool
    timeout_seconds: int
    max_retries: int
    # Tried in order when the primary model stays overloaded (503/429) after retries.
    fallback_models: tuple[str, ...] = ()
    # Documents of one voucher read in parallel. Keep low on a free-tier key
    # (a few requests per minute); 4-8 is comfortable on a paid key.
    max_concurrency: int = 4
    # Extraction is reading, not reasoning: low thinking is much faster and
    # accurate enough. "" leaves the model default.
    thinking_level: str = "low"
    # Phone photos are often 3000-4000 px; text stays legible at this size and
    # the upload and token count drop several-fold.
    image_max_side: int = 1800

    def __repr__(self) -> str:
        masked = "***SET***" if self.api_key else "***UNSET***"
        return (
            f"GeminiConfig(model={self.model!r}, enabled={self.enabled!r}, "
            f"api_key={masked})"
        )


@dataclass(frozen=True)
class AuthConfig:
    """Authentication and CORS settings for the Accounts Web UI & FastAPI."""

    username: str
    password: str
    secret_key: str
    cors_origins: tuple[str, ...]

    def __repr__(self) -> str:
        return f"AuthConfig(username={self.username!r}, cors_origins={self.cors_origins!r})"


@dataclass(frozen=True)
class AppConfig:
    """Top-level application configuration."""

    app_name: str
    erp: ERPConfig
    paths: PathConfig
    gemini: GeminiConfig
    auth: AuthConfig


def _parse_bool(value: str | bool | None, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _resolve_path(base_dir: Path, raw_path: str) -> Path:
    path = Path(raw_path)
    return path if path.is_absolute() else (base_dir / path)


def load_config(
    settings_path: Path | None = None,
    env_path: Path | None = None,
) -> AppConfig:
    """Load settings from settings.json and environment variables from .env."""
    root = BASE_DIR
    resolved_env = env_path or (root / ".env")
    if resolved_env.exists():
        load_dotenv(dotenv_path=resolved_env, override=False)

    resolved_settings = settings_path or (root / "settings.json")
    with resolved_settings.open("r", encoding="utf-8") as fh:
        raw: dict[str, Any] = json.load(fh)

    erp_raw = raw["erp"]
    paths_raw = raw["paths"]
    gemini_raw = raw["gemini"]

    base_url = os.getenv("ERP_BASE_URL", erp_raw["base_url"]).rstrip("/")
    # The agent runs against live Desire iERP only. There is no synthetic data path.
    erp_mode = "live"

    headless = _parse_bool(os.getenv("ERP_HEADLESS"), bool(erp_raw.get("headless", False)))

    erp_cfg = ERPConfig(
        mode=erp_mode,
        base_url=base_url,
        login_url=erp_raw["login_url"],
        dashboard_url=erp_raw["dashboard_url"],
        finance_default_url=erp_raw["finance_default_url"],
        cash_pay_vouchers_url=erp_raw["cash_pay_vouchers_url"],
        cash_pay_voucher_detail_url=erp_raw["cash_pay_voucher_detail_url"],
        view_upload_files_url=erp_raw["view_upload_files_url"],
        username=os.getenv("ERP_USERNAME", ""),
        password=os.getenv("ERP_PASSWORD", ""),
        company=os.getenv("ERP_COMPANY", "DESIRE ENERGY SOLUTIONS PVT LTD"),
        year=os.getenv("ERP_YEAR", "2026-27"),
        date_format=erp_raw.get("date_format", "%d-%b-%Y"),
        headless=headless,
        # slow_mo pauses before EVERY Playwright action. It exists so a developer
        # can watch the browser work; on a headless server it is hundreds of
        # pointless pauses per run, so it defaults to off there.
        slow_mo_ms=int(
            os.getenv("ERP_SLOW_MO_MS") or (0 if headless else erp_raw.get("slow_mo_ms", 150))
        ),
        # Overridable per environment: a server reaching iERP over the internet
        # is slower than a laptop on the office network, and a timeout that is
        # comfortable locally can expire in production.
        navigation_timeout_ms=int(
            os.getenv("ERP_NAVIGATION_TIMEOUT_MS") or erp_raw.get("navigation_timeout_ms", 45000)
        ),
        download_timeout_ms=int(
            os.getenv("ERP_DOWNLOAD_TIMEOUT_MS") or erp_raw.get("download_timeout_ms", 45000)
        ),
        # Fonts and video are never read by this agent, so a small instance
        # need not spend memory or bandwidth on them. Images are still fetched:
        # iERP's attach-document control is an <img> that has to be clicked.
        block_heavy_resources=_parse_bool(os.getenv("ERP_BLOCK_HEAVY_RESOURCES"), headless),
        # Chromium's memory grows with every page it loads, so a long run on a
        # small host is eventually killed for using too much. Closing and
        # reopening the browser every N vouchers gives that memory back, at the
        # cost of one extra iERP login per batch. 0 = never, which is right on a
        # machine with memory to spare.
        restart_browser_every=max(0, int(os.getenv("ERP_RESTART_BROWSER_EVERY") or
                                         erp_raw.get("restart_browser_every", 0))),
        # Stop the run when the container is this full, rather than be killed
        # for going over. Only has an effect where there is a limit to read,
        # so it is inert on a laptop. 0 turns it off.
        memory_stop_percent=max(0, min(99, int(os.getenv("MEMORY_STOP_PERCENT") or
                                               erp_raw.get("memory_stop_percent", 85)))),
    )

    storage_override = os.getenv("STORAGE_DIR", "").strip()
    storage_root = _resolve_path(root, storage_override) if storage_override else root

    db_path = (
        storage_root / "voucher_agent.db"
        if storage_override
        else _resolve_path(root, paths_raw["database_path"])
    )
    raw_db_url = os.getenv("DATABASE_URL", "").strip()
    if raw_db_url.startswith("postgres://"):
        raw_db_url = raw_db_url.replace("postgres://", "postgresql+psycopg://", 1)
    database_url = raw_db_url or f"sqlite:///{db_path.as_posix()}"

    path_cfg = PathConfig(
        base_dir=root,
        storage_dir=storage_root,
        downloaded_vouchers_dir=storage_root / "downloaded_data" / "vouchers"
        if storage_override
        else _resolve_path(root, paths_raw["downloaded_vouchers_dir"]),
        supporting_documents_dir=storage_root / "downloaded_data" / "supporting_documents"
        if storage_override
        else _resolve_path(root, paths_raw["supporting_documents_dir"]),
        extracted_data_dir=storage_root / "downloaded_data" / "extracted_data"
        if storage_override
        else _resolve_path(root, paths_raw["extracted_data_dir"]),
        output_dir=storage_root / "output"
        if storage_override
        else _resolve_path(root, paths_raw["output_dir"]),
        logs_dir=storage_root / "logs"
        if storage_override
        else _resolve_path(root, paths_raw["logs_dir"]),
        master_rules_path=_resolve_path(root, paths_raw["master_rules_path"]),
        database_path=db_path,
        database_url=database_url,
    )
    path_cfg.ensure_directories()

    gemini_enabled = _parse_bool(
        os.getenv("ENABLE_GEMINI_API"),
        bool(gemini_raw.get("enabled", False)),
    )
    gemini_cfg = GeminiConfig(
        api_key=os.getenv("GEMINI_API_KEY", ""),
        model=os.getenv("GEMINI_MODEL", gemini_raw.get("model", "gemini-3.8-flash")),
        enabled=gemini_enabled,
        timeout_seconds=int(gemini_raw.get("timeout_seconds", 60)),
        max_retries=int(gemini_raw.get("max_retries", 3)),
        fallback_models=tuple(
            m.strip()
            for m in (
                os.getenv("GEMINI_FALLBACK_MODELS")
                or ",".join(gemini_raw.get("fallback_models", []))
            ).split(",")
            if m.strip()
        ),
        max_concurrency=max(1, int(os.getenv("GEMINI_MAX_CONCURRENCY") or gemini_raw.get("max_concurrency", 8))),
        thinking_level=str(os.getenv("GEMINI_THINKING_LEVEL", gemini_raw.get("thinking_level", "low"))).strip().lower(),
        image_max_side=int(gemini_raw.get("image_max_side", 1800)),
    )

    raw_cors = os.getenv(
        "CORS_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173,http://localhost:8000,http://127.0.0.1:8000",
    )
    cors_origins = tuple(o.strip() for o in raw_cors.split(",") if o.strip())
    auth_cfg = AuthConfig(
        username=os.getenv("APP_AUTH_USERNAME", ""),
        password=os.getenv("APP_AUTH_PASSWORD", ""),
        secret_key=os.getenv("APP_SECRET_KEY", "local-dev-change-me"),
        cors_origins=cors_origins,
    )

    return AppConfig(
        app_name=raw.get("app_name", "Desire Energy AI Expense Voucher Agent"),
        erp=erp_cfg,
        paths=path_cfg,
        gemini=gemini_cfg,
        auth=auth_cfg,
    )


def setup_logging(logs_dir: Path, level: int = logging.INFO) -> logging.Logger:
    """Configure root file and console logging without leaking credentials."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = logs_dir / "application.log"

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    if not root_logger.handlers:
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(formatter)
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)
        root_logger.addHandler(console_handler)

    return logging.getLogger("voucher_agent")
