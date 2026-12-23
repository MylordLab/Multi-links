"""Modelos de dados compartilhados entre o motor, hosts e interface."""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime
from enum import Enum
from typing import Any


class ConversionStatus(str, Enum):
    SUCCESS = "success"
    ALREADY_DIRECT = "already_direct"
    BLOCKED = "blocked"
    RATE_LIMITED = "rate_limited"
    PASSWORD_REQUIRED = "password_required"
    NOT_FOUND = "not_found"
    INVALID_URL = "invalid_url"
    UNSUPPORTED_HOST = "unsupported_host"
    CANCELLED = "cancelled"
    ERROR = "error"

    @property
    def label_pt(self) -> str:
        return {
            self.SUCCESS: "OK",
            self.ALREADY_DIRECT: "Já direto",
            self.BLOCKED: "Cloudflare",
            self.RATE_LIMITED: "Limite 429",
            self.PASSWORD_REQUIRED: "Senha",
            self.NOT_FOUND: "Não encontrado",
            self.INVALID_URL: "Inválido",
            self.UNSUPPORTED_HOST: "Sem suporte",
            self.CANCELLED: "Cancelado",
            self.ERROR: "Erro",
        }[self]

    @property
    def is_ok(self) -> bool:
        return self in (self.SUCCESS, self.ALREADY_DIRECT)


@dataclass
class FileInfo:
    """Metadados opcionais obtidos do host (ex.: API pública do MediaFire)."""

    quickkey: str = ""
    filename: str = ""
    size_bytes: int | None = None
    mimetype: str = ""
    filetype: str = ""
    sha256: str = ""
    created: str = ""
    privacy: str = ""
    password_protected: bool = False
    normal_url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ConversionResult:
    """Resultado individual de uma conversão de link."""

    input_url: str
    host_id: str
    host_name: str
    status: ConversionStatus
    direct_url: str = ""
    filename: str = ""
    size_bytes: int | None = None
    method: str = ""
    message: str = ""
    source_folder: str = ""
    file_info: FileInfo | None = None
    retry_after: int | None = None
    cookie_header: str = ""
    crypto_info: dict[str, str] | None = None
    timestamp: str = field(
        default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    )

    @property
    def is_ok(self) -> bool:
        return self.status.is_ok and bool(self.direct_url)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "timestamp": self.timestamp,
            "input_url": self.input_url,
            "host_id": self.host_id,
            "host_name": self.host_name,
            "status": self.status.value,
            "status_label": self.status.label_pt,
            "direct_url": self.direct_url,
            "filename": self.filename,
            "size_bytes": self.size_bytes,
            "method": self.method,
            "message": self.message,
            "source_folder": self.source_folder,
            "file_info": self.file_info.to_dict() if self.file_info else None,
        }
        if self.retry_after is not None:
            data["retry_after"] = self.retry_after
        if self.cookie_header:
            data["cookie_header"] = self.cookie_header
        if self.crypto_info:
            data["crypto_info"] = dict(self.crypto_info)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ConversionResult":
        raw_status = data.get("status", ConversionStatus.ERROR.value)
        try:
            status = ConversionStatus(raw_status)
        except ValueError:
            status = ConversionStatus.ERROR
        raw_fi = data.get("file_info")
        fi = None
        if isinstance(raw_fi, dict):
            valid_keys = set(FileInfo.__dataclass_fields__.keys())
            fi = FileInfo(**{k: v for k, v in raw_fi.items() if k in valid_keys})
        raw_retry = data.get("retry_after")
        retry_after = int(raw_retry) if isinstance(raw_retry, (int, float)) and raw_retry > 0 else None
        raw_crypto = data.get("crypto_info")
        crypto_info = raw_crypto if isinstance(raw_crypto, dict) else None
        return cls(
            input_url=str(data.get("input_url", "")),
            host_id=str(data.get("host_id", "")),
            host_name=str(data.get("host_name", "")),
            status=status,
            direct_url=str(data.get("direct_url", "")),
            filename=str(data.get("filename", "")),
            size_bytes=data.get("size_bytes"),
            method=str(data.get("method", "")),
            message=str(data.get("message", "")),
            source_folder=str(data.get("source_folder", "")),
            file_info=fi,
            retry_after=retry_after,
            cookie_header=str(data.get("cookie_header", "") or ""),
            crypto_info=crypto_info,
            timestamp=str(data.get("timestamp", "")),
        )


@dataclass
class HostMeta:
    """Metadados exibidos no seletor e na tela de Hosts."""

    host_id: str
    name: str
    domains: tuple[str, ...]
    implemented: bool
    supports_folders: bool = False
    supports_metadata: bool = False
    serial_only: bool = False
    description: str = ""
    examples: tuple[str, ...] = ()
    notes: str = ""


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/134.0.0.0 Safari/537.36"
)


@dataclass
class AppSettings:
    """Configurações persistentes da aplicação."""

    timeout_seconds: int = 30
    max_workers: int = 3
    retries: int = 1
    delay_ms: int = 200
    user_agent: str = DEFAULT_USER_AGENT
    proxy_url: str = ""
    fetch_metadata: bool = True
    expand_folders: bool = True
    recursive_folders: bool = False
    max_folder_files: int = 200
    output_format: str = "direct_only"  # direct_only | name_and_url | pair | with_cookie | curl | aria2c
    include_errors_in_text: bool = False
    save_history: bool = True
    max_history_items: int = 1000
    last_host: str = "auto"
    gofile_account_token: str = ""
    show_gofile_tutorial: bool = True
    datanodes_api_key: str = ""

    def normalized(self) -> "AppSettings":
        """Garante limites seguros em todos os campos."""
        self.timeout_seconds = max(5, min(180, int(self.timeout_seconds or 30)))
        self.max_workers = max(1, min(8, int(self.max_workers or 3)))
        self.retries = max(0, min(5, int(self.retries or 0)))
        self.delay_ms = max(0, min(10000, int(self.delay_ms or 0)))
        self.max_folder_files = max(1, min(5000, int(self.max_folder_files or 200)))
        self.max_history_items = max(50, min(10000, int(self.max_history_items or 1000)))
        if self.output_format not in ("direct_only", "name_and_url", "pair", "with_cookie", "curl", "aria2c", "decrypt"):
            self.output_format = "direct_only"
        self.user_agent = (self.user_agent or "").strip() or DEFAULT_USER_AGENT
        self.proxy_url = (self.proxy_url or "").strip()
        tok = (self.gofile_account_token or "").strip()
        if tok.lower().startswith("accounttoken="):
            tok = tok.split("=", 1)[1].strip()
        # Evita injeção de cabeçalho HTTP (rejeita CR/LF, ';' e espaços)
        if any(ch in tok for ch in ("\r", "\n", ";", " ", "\t")):
            tok = ""
        self.gofile_account_token = tok
        dn_key = (self.datanodes_api_key or "").strip()
        if any(ch in dn_key for ch in ("\r", "\n", ";", " ", "\t")):
            dn_key = ""
        self.datanodes_api_key = dn_key
        return self

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AppSettings":
        valid_keys = set(cls.__dataclass_fields__.keys())
        filtered = {k: v for k, v in data.items() if k in valid_keys}
        try:
            return cls(**filtered).normalized()
        except (TypeError, ValueError):
            return cls()
