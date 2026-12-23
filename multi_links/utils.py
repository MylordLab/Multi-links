"""Funções utilitárias para URLs, formatação de texto e exportação."""

from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path
from typing import Iterable
from urllib.parse import urlparse, unquote

from multi_links.models import ConversionResult


def normalize_url(raw: str) -> str:
    """Limpa espaços, aspas e adiciona https:// quando o usuário omite o esquema."""
    text = raw.strip().strip('"').strip("'").strip("<>")
    if not text:
        return ""
    if text.startswith("//"):
        return "https:" + text
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", text):
        # Adiciona https:// apenas se parecer um domínio com ponto
        first = text.split("/", 1)[0]
        if "." in first and " " not in first:
            text = "https://" + text
    return text


def is_http_url(url: str) -> bool:
    """Verifica se a string é uma URL HTTP/HTTPS sintaticamente válida."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)


def parse_input_lines(raw_text: str, deduplicate: bool = True) -> tuple[list[str], int]:
    """Separa linhas não vazias/comentários e opcionalmente remove duplicados.

    Retorna (urls_normalizadas, quantidade_duplicados_removidos).
    """
    urls: list[str] = []
    seen: set[str] = set()
    duplicates = 0

    for line in raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        cleaned = line.strip()
        if not cleaned or cleaned.startswith("#"):
            continue
        url = normalize_url(cleaned)
        if not url:
            continue
        if deduplicate:
            if url in seen:
                duplicates += 1
                continue
            seen.add(url)
        urls.append(url)

    return urls, duplicates


def extract_filename_from_url(url: str) -> str:
    """Extrai o nome provável do arquivo a partir do path da URL."""
    try:
        path = urlparse(url).path
    except ValueError:
        return ""
    if not path or path == "/":
        return ""
    parts = [p for p in path.split("/") if p]
    if not parts:
        return ""
    last = unquote(parts[-1])
    if last.lower() == "file" and len(parts) >= 2:
        last = unquote(parts[-2])
    return last


def human_size(size_bytes: int | None) -> str:
    """Formata bytes em unidade legível (B, KB, MB, GB, TB)."""
    if size_bytes is None:
        return "—"
    try:
        n = float(size_bytes)
    except (TypeError, ValueError):
        return "—"
    if n < 0:
        return "—"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{int(n)} B" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024.0
    return f"{n:.2f} PB"


def _safe_cli_filename(name: str) -> str:
    """Mantém apenas o nome do arquivo, sem diretórios nem caracteres de controle."""
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = re.sub(r"[\x00-\x1f\x7f]+", "", base).strip()
    return base if base not in ("", ".", "..") else ""


def _cmd_double_quote(value: str) -> str:
    """Aspas duplas compatíveis com Windows CMD, PowerShell, bash e zsh."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def format_curl_command(r: ConversionResult) -> str:
    """Monta comando curl pronto para copiar (sem executar download)."""
    parts = ["curl", "-L", "-g"]
    if r.cookie_header:
        parts.extend(["-H", _cmd_double_quote(f"Cookie: {r.cookie_header}")])
    fname = _safe_cli_filename(r.filename or extract_filename_from_url(r.direct_url))
    if fname:
        parts.extend(["-o", _cmd_double_quote(fname)])
    else:
        parts.append("-O")
    parts.append(_cmd_double_quote(r.direct_url))
    return " ".join(parts)


def format_aria2c_command(r: ConversionResult) -> str:
    """Monta comando aria2c pronto para copiar (sem executar download)."""
    parts = ["aria2c"]
    if r.cookie_header:
        parts.append(f"--header={_cmd_double_quote(f'Cookie: {r.cookie_header}')}")
    fname = _safe_cli_filename(r.filename or extract_filename_from_url(r.direct_url))
    if fname:
        parts.extend(["-o", _cmd_double_quote(fname)])
    parts.append(_cmd_double_quote(r.direct_url))
    return " ".join(parts)


def format_decrypt_command(r: ConversionResult) -> str:
    """Monta comando streaming curl | openssl para arquivos AES-128-CTR (Transfer.it/MEGA)."""
    ci = r.crypto_info or {}
    key_hex = str(ci.get("key_hex") or "").strip()
    iv_hex = str(ci.get("iv_hex") or "").strip()
    if not key_hex or not iv_hex:
        return format_curl_command(r)
    fname = _safe_cli_filename(r.filename or extract_filename_from_url(r.direct_url)) or "arquivo.bin"
    return (
        f"curl -sSL -g {_cmd_double_quote(r.direct_url)} "
        f"| openssl enc -d -aes-128-ctr -K {key_hex} -iv {iv_hex} "
        f"-out {_cmd_double_quote(fname)}"
    )


def format_results_text(
    results: Iterable[ConversionResult],
    output_format: str = "direct_only",
    include_errors: bool = False,
) -> str:
    """Gera a saída em texto puro pronta para copiar e colar."""
    lines: list[str] = []

    for r in results:
        if r.is_ok:
            if output_format == "name_and_url":
                label = r.filename or extract_filename_from_url(r.direct_url) or "arquivo"
                size_txt = f" [{human_size(r.size_bytes)}]" if r.size_bytes is not None else ""
                lines.append(f"{label}{size_txt}: {r.direct_url}")
            elif output_format == "pair":
                lines.append(f"{r.input_url} -> {r.direct_url}")
            elif output_format == "with_cookie":
                if r.cookie_header:
                    lines.append(f"{r.direct_url}\n  Cookie: {r.cookie_header}")
                else:
                    lines.append(r.direct_url)
            elif output_format == "curl":
                lines.append(format_curl_command(r))
            elif output_format == "aria2c":
                lines.append(format_aria2c_command(r))
            elif output_format == "decrypt":
                lines.append(format_decrypt_command(r))
            else:
                lines.append(r.direct_url)
        elif include_errors:
            tag = r.status.label_pt.upper()
            detail = r.message or "Falha na conversão"
            lines.append(f"[{tag}] {r.input_url} — {detail}")

    return "\n".join(lines)


def format_results_csv(results: Iterable[ConversionResult]) -> str:
    """Serializa resultados em CSV UTF-8 (delimitador ';', amigável ao Excel BR)."""
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";", lineterminator="\n")
    writer.writerow(
        [
            "Data/Hora",
            "Host",
            "Status",
            "Arquivo",
            "Tamanho (bytes)",
            "Tamanho",
            "Link Original",
            "Link Direto",
            "Cookie",
            "Método",
            "SHA-256",
            "Pasta de Origem",
            "Mensagem",
        ]
    )
    for r in results:
        sha = r.file_info.sha256 if r.file_info else ""
        writer.writerow(
            [
                r.timestamp,
                r.host_name,
                r.status.label_pt,
                r.filename,
                r.size_bytes if r.size_bytes is not None else "",
                human_size(r.size_bytes),
                r.input_url,
                r.direct_url,
                r.cookie_header,
                r.method,
                sha,
                r.source_folder,
                r.message,
            ]
        )
    return buf.getvalue()


def format_results_ef2(results: Iterable[ConversionResult]) -> str:
    """Gera conteúdo no formato oficial IDM Export File (.ef2), usando apenas CRLF (\\r\\n)."""
    crlf = "\r\n"
    blocks: list[str] = []
    for r in results:
        if not r.is_ok:
            continue
        url = r.direct_url.strip()
        if not url or "\r" in url or "\n" in url:
            continue
        lines = ["<", url]
        if r.cookie_header:
            cookie = r.cookie_header.strip()
            if cookie and "\r" not in cookie and "\n" not in cookie:
                lines.append(f"cookie: {cookie}")
        lines.append(">")
        blocks.append(crlf.join(lines) + crlf)
    return "".join(blocks)


def export_ef2(path: Path | str, results: Iterable[ConversionResult]) -> None:
    """Salva arquivo .ef2 em UTF-8 sem BOM garantindo CRLF exato em qualquer SO."""
    payload = format_results_ef2(results).encode("utf-8")
    Path(path).write_bytes(payload)


def export_text(path: Path | str, content: str) -> None:
    Path(path).write_text(content, encoding="utf-8")


def export_json(path: Path | str, results: Iterable[ConversionResult]) -> None:
    payload = [r.to_dict() for r in results]
    Path(path).write_text(
        json.dumps(payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def export_csv(path: Path | str, results: Iterable[ConversionResult]) -> None:
    # UTF-8 com BOM para abrir acentos corretamente no Excel do Windows
    Path(path).write_text(format_results_csv(results), encoding="utf-8-sig")
