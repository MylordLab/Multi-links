"""Resolvedor Pixeldrain para arquivos (/u/) e listas (/l/), sem baixar bytes."""
from __future__ import annotations

import json
import re
import threading
import urllib.parse
from typing import Any

from multi_links.hosts.base import BaseHostResolver, HttpSession
from multi_links.models import AppSettings, ConversionResult, ConversionStatus, FileInfo, HostMeta

_ID = r"[A-Za-z0-9_-]{2,80}"
FILE_RE = re.compile(rf"^/(?:u|api/file)/({_ID})(?:/)?$", re.I)
LIST_RE = re.compile(rf"^/(?:l|api/list)/({_ID})(?:/)?$", re.I)
DIRECT_RE = re.compile(rf"^/({_ID})(?:/)?$", re.I)
MIRROR_HOST = "cdn.pixeldrain.eu.cc"


def _host(url: str) -> str:
    try:
        return (urllib.parse.urlparse(url.strip()).hostname or "").lower()
    except ValueError:
        return ""


def _parse(url: str) -> tuple[str, str] | None:
    try:
        p = urllib.parse.urlparse(url.strip())
    except ValueError:
        return None
    host = (p.hostname or "").lower()
    if host == "pixeldrain.com" or host.endswith(".pixeldrain.com"):
        m = FILE_RE.match(p.path)
        if m:
            return "file", m.group(1)
        m = LIST_RE.match(p.path)
        if m:
            return "list", m.group(1)
    if host == MIRROR_HOST or host.endswith(".pixeldrain.eu.cc"):
        m = DIRECT_RE.match(p.path)
        if m:
            return "direct", m.group(1)
    return None


def _mirror(file_id: str) -> str:
    # Formato usado por nazdridoy/pixeldrain-bypass v2.1.
    return f"https://{MIRROR_HOST}/{file_id}?download"


def _error(input_url: str, message: str, status: ConversionStatus = ConversionStatus.ERROR) -> ConversionResult:
    return ConversionResult(input_url=input_url, host_id="pixeldrain", host_name="Pixeldrain", status=status, message=message)


class PixeldrainResolver(BaseHostResolver):
    meta = HostMeta(
        host_id="pixeldrain",
        name="Pixeldrain",
        domains=("pixeldrain.com", "pixeldrain.eu.cc"),
        implemented=True,
        supports_folders=True,
        supports_metadata=True,
        description="Arquivos /u e listas /l via API oficial; saída pelo CDN comunitário.",
        examples=("https://pixeldrain.com/u/XXXXXX", "https://pixeldrain.com/l/XXXXXX"),
    )

    def matches(self, url: str) -> bool:
        return _parse(url) is not None

    def resolve(self, url: str, settings: AppSettings, cancel_event: threading.Event | None = None) -> list[ConversionResult]:
        parsed = _parse(url)
        if not parsed:
            return [_error(url, "URL Pixeldrain inválida. Use /u/<id> ou /l/<id>.", ConversionStatus.INVALID_URL)]
        kind, item_id = parsed
        if kind == "direct":
            return [ConversionResult(input_url=url, host_id="pixeldrain", host_name="Pixeldrain", status=ConversionStatus.ALREADY_DIRECT, direct_url=url, method="already_direct")]
        session = HttpSession(settings)
        if kind == "file":
            return [self._file(url, item_id, session, cancel_event)]
        return self._list(url, item_id, session, settings, cancel_event)

    def _json(self, session: HttpSession, url: str, cancel_event: threading.Event | None) -> tuple[int, Any]:
        resp = session.request(url, headers={"Accept": "application/json"}, cancel_event=cancel_event)
        try:
            return resp.status, json.loads(resp.text())
        except (ValueError, TypeError):
            return resp.status, {}

    def _file(self, input_url: str, file_id: str, session: HttpSession, cancel_event: threading.Event | None) -> ConversionResult:
        status, data = self._json(session, f"https://pixeldrain.com/api/file/{file_id}/info", cancel_event)
        if status == 404 or (isinstance(data, dict) and data.get("success") is False and data.get("value") == "not_found"):
            return _error(input_url, "Arquivo não encontrado.", ConversionStatus.NOT_FOUND)
        if status == 429:
            return _error(input_url, "Limite do Pixeldrain atingido.", ConversionStatus.RATE_LIMITED)
        if status >= 400 or not isinstance(data, dict):
            return _error(input_url, f"API Pixeldrain respondeu HTTP {status}.")
        return ConversionResult(
            input_url=input_url, host_id="pixeldrain", host_name="Pixeldrain",
            status=ConversionStatus.SUCCESS, direct_url=_mirror(file_id),
            filename=str(data.get("name") or file_id), size_bytes=int(data.get("size") or 0) or None,
            file_info=FileInfo(filename=str(data.get("name") or file_id), size_bytes=int(data.get("size") or 0) or None, mimetype=str(data.get("mime_type") or ""), normal_url=input_url), method="community_cdn",
            message="CDN comunitário de terceiros; fallback oficial: https://pixeldrain.com/api/file/" + file_id + "?download",
        )

    def _list(self, input_url: str, list_id: str, session: HttpSession, settings: AppSettings, cancel_event: threading.Event | None) -> list[ConversionResult]:
        status, data = self._json(session, f"https://pixeldrain.com/api/list/{list_id}", cancel_event)
        if status == 404:
            return [_error(input_url, "Lista não encontrada.", ConversionStatus.NOT_FOUND)]
        if status >= 400 or not isinstance(data, dict):
            return [_error(input_url, f"API Pixeldrain respondeu HTTP {status}.")]
        files = data.get("files") or []
        if not isinstance(files, list) or not files:
            return [_error(input_url, "A lista Pixeldrain está vazia.", ConversionStatus.NOT_FOUND)]
        if not settings.expand_folders:
            return [ConversionResult(input_url=input_url, host_id="pixeldrain", host_name="Pixeldrain", status=ConversionStatus.SUCCESS, direct_url=f"https://pixeldrain.com/api/file/{','.join(str(x.get('id')) for x in files if isinstance(x, dict) and x.get('id'))}?download", filename=(str(data.get("title") or list_id) + ".zip"), method="official_list_zip")]
        out=[]
        for item in files:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            fid=str(item["id"])
            out.append(ConversionResult(input_url=input_url, host_id="pixeldrain", host_name="Pixeldrain", status=ConversionStatus.SUCCESS, direct_url=_mirror(fid), filename=str(item.get("name") or fid), size_bytes=int(item.get("size") or 0) or None, file_info=FileInfo(filename=str(item.get("name") or fid), size_bytes=int(item.get("size") or 0) or None, mimetype=str(item.get("mime_type") or ""), normal_url=input_url), method="community_cdn", message=f"Lista {list_id}; CDN comunitário de terceiros"))
        return out or [_error(input_url, "Nenhum arquivo válido na lista.")]
