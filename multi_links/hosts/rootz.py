"""Resolvedor para Rootz.so (https://www.rootz.so/d/<shortId>).

Fluxo em modo somente texto (nunca inicia download nem segue o redirect para o R2):
1. GET na página `https://www.rootz.so/d/<shortId>` e extrai o `pageToken` do payload
   Next.js (React Server Components).
2. GET em `/api/files/download-by-short?shortId=<shortId>` enviando o cabeçalho
   `X-Page-Token: <pageToken>` para obter metadados (`fileName`, `size`, `mimeType`,
   `fileId`, `status`, `passwordProtected`, `downloadAllowed`, `cooldownRemaining`).
3. Se `data.url` já trouxer uma URL direta externa, retorna imediatamente.
4. Caso contrário, envia `HEAD` com `follow_redirects=False` para
   `/api/files/proxy-download/<fileId ou shortId>` (0 bytes baixados) e captura o
   cabeçalho `Location` com o link assinado do Cloudflare R2 (validade típica: 24h).
5. Trata com transparência: cooldown/rate limit (`?error=rate_limited&retry_after=…`,
   HTTP 429), arquivo removido (`deleted` / `?error=404`), senha (`passwordProtected`)
   e bloqueio DDoS-Guard / Cloudflare.
"""

from __future__ import annotations

import json
import re
import threading
import urllib.parse
from email.utils import parsedate_to_datetime
import time
from typing import Any

from multi_links.hosts.base import BaseHostResolver, HttpResponse, HttpSession, ResolveCancelled
from multi_links.models import (
    AppSettings,
    ConversionResult,
    ConversionStatus,
    FileInfo,
    HostMeta,
)

ROOTZ_DOMAIN = "rootz.so"
SHORT_PATH_RE = re.compile(r"^/d/([A-Za-z0-9_-]{3,40})/?$")
PROXY_PATH_RE = re.compile(r"^/api/files/proxy-download/([A-Za-z0-9_-]{3,80})/?$")
PAGE_TOKEN_RE = re.compile(r'\\?"pageToken\\?"\s*:\s*\\?"([^"\\\s]+)\\?"')
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
CTRL_CHARS_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2066-\u2069\ufeff]"
)


def _clean_text(value: str, limit: int = 300) -> str:
    cleaned = CTRL_CHARS_RE.sub(" ", value or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:limit]


def _is_rootz_domain(netloc: str) -> bool:
    host = netloc.split(":", 1)[0].lower()
    return host == ROOTZ_DOMAIN or host.endswith("." + ROOTZ_DOMAIN)


def _is_safe_external_direct_url(candidate: str | None) -> str | None:
    if not candidate:
        return None
    raw = candidate.strip()
    if not raw or CTRL_CHARS_RE.search(raw) or any(ch.isspace() for ch in raw):
        return None
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    if _is_rootz_domain(parsed.netloc):
        return None
    return raw


def parse_rootz_url(url: str) -> tuple[str, str]:
    """Identifica o tipo de URL do Rootz.so.

    Retorna `(kind, identifier)` onde kind é:
      - `'file'`: `shortId` de `/d/<shortId>`
      - `'proxy'`: `id` de `/api/files/proxy-download/<id>`
      - `'unknown'`: URL não reconhecida
    """
    raw = url.strip()
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return "unknown", ""

    if not _is_rootz_domain(parsed.netloc):
        return "unknown", ""

    m_short = SHORT_PATH_RE.match(parsed.path or "")
    if m_short:
        return "file", m_short.group(1)

    m_proxy = PROXY_PATH_RE.match(parsed.path or "")
    if m_proxy:
        return "proxy", m_proxy.group(1)

    return "unknown", ""


def extract_page_token(html: str) -> str:
    m = PAGE_TOKEN_RE.search(html or "")
    return m.group(1).strip() if m else ""


def extract_html_title(html: str) -> str:
    m = TITLE_RE.search(html or "")
    if not m:
        return ""
    title = _clean_text(m.group(1))
    if title.lower().startswith("rootz.so"):
        return ""
    return title


def detect_protection_challenge(status: int, headers: dict[str, str], body: str) -> str | None:
    server = headers.get("server", "").lower()
    low = (body or "").lower()
    if headers.get("cf-mitigated", "").lower() == "challenge":
        return "Cloudflare Managed Challenge"
    if status in (403, 503):
        if "ddos-guard" in server or "ddos-guard" in low or "check.ddos-guard.net" in low:
            return "DDoS-Guard"
        if "just a moment..." in low or "cf_chl_opt" in low or "challenges.cloudflare.com" in low:
            return "Cloudflare Challenge"
    return None


def parse_retry_after_seconds(value: str) -> int | None:
    raw = (value or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return max(1, min(3600, int(raw)))
    try:
        dt = parsedate_to_datetime(raw)
        diff = int(dt.timestamp() - time.time())
        return max(1, min(3600, diff)) if diff > 0 else None
    except Exception:
        return None


def _parse_proxy_error_redirect(location: str) -> tuple[ConversionStatus, str, int | None] | None:
    """Detecta redirects internos do tipo `/d/<id>?error=rate_limited&retry_after=110`."""
    try:
        parsed = urllib.parse.urlparse(location)
    except ValueError:
        return None
    qs = urllib.parse.parse_qs(parsed.query)
    err = (qs.get("error") or [""])[0].strip().lower()
    if not err:
        return None
    if err == "rate_limited":
        retry_raw = (qs.get("retry_after") or [""])[0].strip()
        secs = int(retry_raw) if retry_raw.isdigit() else None
        wait_txt = f" Tente novamente em ~{secs}s." if secs else ""
        return (
            ConversionStatus.RATE_LIMITED,
            f"Rootz.so aplicou cooldown temporário por IP.{wait_txt}",
            secs,
        )
    if err == "404":
        return ConversionStatus.NOT_FOUND, "Arquivo não encontrado ou removido do Rootz.so.", None
    if err == "503":
        return ConversionStatus.ERROR, "Servidor do Rootz.so temporariamente indisponível (503).", None
    return ConversionStatus.ERROR, f"Rootz.so retornou erro no redirecionamento: {_clean_text(err, 80)}.", None


def _build_file_info(short_id: str, data: dict[str, Any], page_url: str) -> FileInfo:
    size_val = data.get("size")
    try:
        size_bytes = int(size_val) if size_val is not None else None
    except (TypeError, ValueError):
        size_bytes = None

    return FileInfo(
        quickkey=str(data.get("fileId") or short_id),
        filename=_clean_text(str(data.get("fileName") or "")),
        size_bytes=size_bytes,
        mimetype=str(data.get("mimeType") or ""),
        password_protected=bool(data.get("passwordProtected")),
        normal_url=page_url,
    )


class RootzResolver(BaseHostResolver):
    meta = HostMeta(
        host_id="rootz",
        name="Rootz",
        domains=("rootz.so",),
        implemented=True,
        supports_folders=False,
        supports_metadata=True,
        serial_only=True,
        description=(
            "Converte links do rootz.so (/d/<shortId>) em links diretos assinados do "
            "Cloudflare R2 via API oficial (/api/files/download-by-short + HEAD em "
            "/api/files/proxy-download), exibindo apenas em texto."
        ),
        examples=(
            "https://www.rootz.so/d/<shortId>",
            "https://rootz.so/d/<shortId>",
        ),
        notes=(
            "O Rootz.so aplica cooldown de ~120s por IP entre requisições a proxy-download "
            "(exibido como 'Limite 429' com tempo restante). Links diretos assinados do R2 "
            "geralmente expiram em 24h."
        ),
    )

    def matches(self, url: str) -> bool:
        try:
            parsed = urllib.parse.urlparse(url.strip())
        except ValueError:
            return False
        return _is_rootz_domain(parsed.netloc)

    def resolve(
        self,
        url: str,
        settings: AppSettings,
        cancel_event: threading.Event | None = None,
    ) -> list[ConversionResult]:
        kind, ident = parse_rootz_url(url)
        if kind == "unknown":
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.INVALID_URL,
                    message=(
                        "Formato de URL do Rootz.so não reconhecido. "
                        "Use https://www.rootz.so/d/<shortId>."
                    ),
                )
            ]

        session = HttpSession(settings)
        base_origin = "https://www.rootz.so"

        if kind == "proxy":
            proxy_url = f"{base_origin}/api/files/proxy-download/{ident}"
            return [
                self._resolve_proxy_head(
                    session=session,
                    input_url=url,
                    proxy_url=proxy_url,
                    referer=f"{base_origin}/",
                    file_info=None,
                    filename="",
                    cancel_event=cancel_event,
                )
            ]

        short_id = ident
        page_url = f"{base_origin}/d/{short_id}"

        # 1) GET na página para obter o pageToken do payload Next.js
        try:
            page_resp = session.request(
                page_url,
                headers={
                    "Referer": f"{base_origin}/",
                    "Sec-Fetch-Dest": "document",
                    "Sec-Fetch-Mode": "navigate",
                    "Sec-Fetch-Site": "none",
                },
                cancel_event=cancel_event,
                follow_redirects=False,
            )
        except ResolveCancelled:
            raise
        except Exception as exc:
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.ERROR,
                    message=f"Erro de rede ao acessar página do Rootz.so: {type(exc).__name__}: {exc}",
                )
            ]

        page_html = page_resp.text()
        if page_resp.status == 429:
            secs = parse_retry_after_seconds(page_resp.headers.get("retry-after", ""))
            wait_txt = f" Tente novamente em ~{secs}s." if secs else ""
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.RATE_LIMITED,
                    message=f"Rootz.so limitou as requisições (HTTP 429).{wait_txt}",
                    retry_after=secs,
                )
            ]

        challenge = detect_protection_challenge(page_resp.status, page_resp.headers, page_html)
        if challenge:
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.BLOCKED,
                    message=(
                        f"{challenge} exigiu verificação ao acessar o Rootz.so. "
                        "Abra a página original no navegador."
                    ),
                )
            ]

        if page_resp.status == 404:
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.NOT_FOUND,
                    message="Arquivo não encontrado ou removido do Rootz.so (HTTP 404).",
                )
            ]

        page_token = extract_page_token(page_html)
        fallback_name = extract_html_title(page_html)

        # 2) GET /api/files/download-by-short?shortId=... com X-Page-Token
        api_url = f"{base_origin}/api/files/download-by-short?shortId={urllib.parse.quote(short_id)}"
        api_headers = {
            "Accept": "application/json",
            "Referer": page_url,
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
        }
        if page_token:
            api_headers["X-Page-Token"] = page_token

        file_info: FileInfo | None = None
        data: dict[str, Any] = {}
        try:
            api_resp = session.request(
                api_url,
                headers=api_headers,
                cancel_event=cancel_event,
                follow_redirects=False,
            )
            api_text = api_resp.text()
            if api_resp.status == 429:
                secs = parse_retry_after_seconds(api_resp.headers.get("retry-after", ""))
                wait_txt = f" Tente novamente em ~{secs}s." if secs else ""
                return [
                    ConversionResult(
                        input_url=url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=ConversionStatus.RATE_LIMITED,
                        filename=fallback_name,
                        message=f"Rootz.so limitou consultas à API (HTTP 429).{wait_txt}",
                        retry_after=secs,
                    )
                ]
            api_chal = detect_protection_challenge(api_resp.status, api_resp.headers, api_text)
            if api_chal:
                return [
                    ConversionResult(
                        input_url=url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=ConversionStatus.BLOCKED,
                        filename=fallback_name,
                        message=f"{api_chal} bloqueou a API do Rootz.so. Abra a página original no navegador.",
                    )
                ]
            if api_resp.status == 404:
                return [
                    ConversionResult(
                        input_url=url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=ConversionStatus.NOT_FOUND,
                        filename=fallback_name,
                        message="Arquivo não encontrado ou removido do Rootz.so.",
                    )
                ]

            payload = json.loads(api_text)
            if not isinstance(payload, dict) or not payload.get("success"):
                err_msg = _clean_text(str(payload.get("error") or "Resposta inválida da API."))
                status = (
                    ConversionStatus.NOT_FOUND
                    if "not found" in err_msg.lower() or "deleted" in err_msg.lower()
                    else ConversionStatus.ERROR
                )
                return [
                    ConversionResult(
                        input_url=url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=status,
                        filename=fallback_name,
                        message=err_msg,
                    )
                ]
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            file_info = _build_file_info(short_id, data, page_url)
        except ResolveCancelled:
            raise
        except Exception as exc:
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.ERROR,
                    filename=fallback_name,
                    message=f"Erro ao consultar API do Rootz.so: {type(exc).__name__}: {exc}",
                )
            ]

        fname = (file_info.filename if file_info else "") or fallback_name
        size_bytes = file_info.size_bytes if file_info else None

        if str(data.get("status") or "").lower() == "deleted":
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.NOT_FOUND,
                    filename=fname,
                    size_bytes=size_bytes,
                    file_info=file_info,
                    message="Arquivo marcado como removido no Rootz.so.",
                )
            ]

        if data.get("passwordProtected"):
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.PASSWORD_REQUIRED,
                    filename=fname,
                    size_bytes=size_bytes,
                    file_info=file_info,
                    message="Este arquivo do Rootz.so é protegido por senha. Abra no navegador para desbloquear.",
                )
            ]

        # Se a API já devolver uma URL direta externa, usa sem gastar cooldown
        api_direct = _is_safe_external_direct_url(data.get("url"))
        if api_direct:
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.SUCCESS,
                    direct_url=api_direct,
                    filename=fname,
                    size_bytes=size_bytes,
                    file_info=file_info,
                    method="api (data.url)",
                    message="Link direto obtido diretamente pela API do Rootz.so.",
                )
            ]

        cooldown = int(data.get("cooldownRemaining") or data.get("waitSeconds") or 0)
        if data.get("downloadAllowed") is False:
            if cooldown > 0:
                return [
                    ConversionResult(
                        input_url=url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=ConversionStatus.RATE_LIMITED,
                        filename=fname,
                        size_bytes=size_bytes,
                        file_info=file_info,
                        message=f"Rootz.so em cooldown para este arquivo/IP. Tente novamente em ~{cooldown}s.",
                        retry_after=cooldown,
                    )
                ]
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.ERROR,
                    filename=fname,
                    size_bytes=size_bytes,
                    file_info=file_info,
                    message="Download não permitido pela API do Rootz.so neste momento.",
                )
            ]

        # 3) HEAD (0 bytes baixados) em /api/files/proxy-download/<fileId ou shortId>
        target_id = str(data.get("fileId") or short_id)
        proxy_url = f"{base_origin}/api/files/proxy-download/{urllib.parse.quote(target_id)}"
        return [
            self._resolve_proxy_head(
                session=session,
                input_url=url,
                proxy_url=proxy_url,
                referer=page_url,
                file_info=file_info,
                filename=fname,
                cancel_event=cancel_event,
            )
        ]

    def _resolve_proxy_head(
        self,
        session: HttpSession,
        input_url: str,
        proxy_url: str,
        referer: str,
        file_info: FileInfo | None,
        filename: str,
        cancel_event: threading.Event | None,
    ) -> ConversionResult:
        size_bytes = file_info.size_bytes if file_info else None
        try:
            resp: HttpResponse = session.request(
                proxy_url,
                method="HEAD",
                headers={"Referer": referer},
                cancel_event=cancel_event,
                follow_redirects=False,
            )
        except ResolveCancelled:
            raise
        except Exception as exc:
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.ERROR,
                filename=filename,
                size_bytes=size_bytes,
                file_info=file_info,
                message=f"Erro ao obter redirecionamento do Rootz.so: {type(exc).__name__}: {exc}",
            )

        if resp.status in (301, 302, 303, 307, 308):
            loc = resp.headers.get("location", "").strip()
            if not loc:
                return ConversionResult(
                    input_url=input_url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.ERROR,
                    filename=filename,
                    size_bytes=size_bytes,
                    file_info=file_info,
                    message=f"Rootz.so respondeu HTTP {resp.status} sem cabeçalho Location.",
                )

            external = _is_safe_external_direct_url(loc)
            if external:
                return ConversionResult(
                    input_url=input_url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.SUCCESS,
                    direct_url=external,
                    filename=filename,
                    size_bytes=size_bytes,
                    file_info=file_info,
                    method=f"proxy-redirect ({resp.status})",
                    message="Link direto assinado obtido com sucesso (Cloudflare R2).",
                )

            err_info = _parse_proxy_error_redirect(loc)
            if err_info:
                st, msg, secs = err_info
                return ConversionResult(
                    input_url=input_url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=st,
                    filename=filename,
                    size_bytes=size_bytes,
                    file_info=file_info,
                    message=msg,
                    retry_after=secs,
                )

            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.ERROR,
                filename=filename,
                size_bytes=size_bytes,
                file_info=file_info,
                message=f"Redirecionamento inesperado do Rootz.so: {_clean_text(loc, 140)}",
            )

        if resp.status == 429:
            secs = parse_retry_after_seconds(resp.headers.get("retry-after", ""))
            wait_txt = f" Tente novamente em ~{secs}s." if secs else ""
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.RATE_LIMITED,
                filename=filename,
                size_bytes=size_bytes,
                file_info=file_info,
                message=f"Rootz.so aplicou limite de requisições (HTTP 429).{wait_txt}",
                retry_after=secs,
            )

        chal = detect_protection_challenge(resp.status, resp.headers, "")
        if chal:
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.BLOCKED,
                filename=filename,
                size_bytes=size_bytes,
                file_info=file_info,
                message=f"{chal} bloqueou proxy-download. Abra a página original no navegador.",
            )

        if resp.status == 404:
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.NOT_FOUND,
                filename=filename,
                size_bytes=size_bytes,
                file_info=file_info,
                message="Arquivo não encontrado ou removido (HTTP 404 em proxy-download).",
            )

        # Se o servidor servir diretamente via proxy-download (sem redirect) ou recusar HEAD (405)
        disp = resp.headers.get("content-disposition", "").lower()
        ctype = resp.headers.get("content-type", "").lower()
        if resp.status == 200 and ("attachment" in disp or "octet-stream" in ctype or "rar" in ctype or "zip" in ctype):
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.SUCCESS,
                direct_url=proxy_url,
                filename=filename,
                size_bytes=size_bytes,
                file_info=file_info,
                method="proxy-direct",
                message="Link direto via proxy-download do Rootz.so.",
            )

        if resp.status == 405:
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.SUCCESS,
                direct_url=proxy_url,
                filename=filename,
                size_bytes=size_bytes,
                file_info=file_info,
                method="proxy-fallback",
                message="Servidor não aceitou HEAD; retornado link proxy-download direto.",
            )

        return ConversionResult(
            input_url=input_url,
            host_id=self.meta.host_id,
            host_name=self.meta.name,
            status=ConversionStatus.ERROR,
            filename=filename,
            size_bytes=size_bytes,
            file_info=file_info,
            message=f"Resposta inesperada em proxy-download (HTTP {resp.status}).",
        )
