"""Gerenciamento de configurações e histórico local em JSON."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Iterable

from multi_links.models import AppSettings, ConversionResult


def get_data_dir() -> Path:
    """Retorna uma pasta gravável para settings.json e history.json.

    Usa uma pasta `data/` ao lado do app se for gravável (modo portátil — ideal
    para quem baixa o projeto no PC); caso contrário, usa o diretório padrão do SO.
    """
    override = os.environ.get("MULTILINKS_DATA_DIR")
    if override:
        path = Path(override)
        path.mkdir(parents=True, exist_ok=True)
        return path

    app_root = Path(__file__).resolve().parent.parent
    portable = app_root / "data"
    try:
        portable.mkdir(parents=True, exist_ok=True)
        probe = portable / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return portable
    except OSError:
        pass

    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))

    fallback = base / "MultiLinksConverter"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


class ConfigStore:
    """Lê e salva settings.json e history.json de forma atômica e tolerante a falhas."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else get_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings_path = self.data_dir / "settings.json"
        self.history_path = self.data_dir / "history.json"

    def _atomic_write(self, path: Path, content: str) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(path)

    def load_settings(self) -> AppSettings:
        if not self.settings_path.exists():
            return AppSettings()
        try:
            raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return AppSettings.from_dict(raw)
        except (OSError, json.JSONDecodeError, ValueError):
            pass
        return AppSettings()

    def save_settings(self, settings: AppSettings) -> None:
        clean = settings.normalized()
        self._atomic_write(
            self.settings_path,
            json.dumps(clean.to_dict(), indent=2, ensure_ascii=False),
        )

    def load_history(self) -> list[ConversionResult]:
        if not self.history_path.exists():
            return []
        try:
            raw = json.loads(self.history_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                return [
                    ConversionResult.from_dict(item)
                    for item in raw
                    if isinstance(item, dict)
                ]
        except (OSError, json.JSONDecodeError, ValueError):
            pass
        return []

    def save_history(
        self, items: Iterable[ConversionResult], max_items: int = 1000
    ) -> None:
        limited = list(items)[-max_items:]
        payload = [item.to_dict() for item in limited]
        self._atomic_write(
            self.history_path,
            json.dumps(payload, indent=2, ensure_ascii=False),
        )

    def clear_history(self) -> None:
        if self.history_path.exists():
            try:
                self.history_path.unlink()
            except OSError:
                self._atomic_write(self.history_path, "[]")
