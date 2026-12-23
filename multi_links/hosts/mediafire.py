"""Resolvedor completo para MediaFire (arquivos individuais e pastas públicas).

Estratégias encadeadas (somente resolução em texto, sem iniciar downloads):
1. Link já direto (`download*.mediafire.com/...`) -> retorna imediatamente.
2. API pública `file/get_info.php` -> metadados (nome, tamanho, SHA-256, senha/privacidade).
3. HTML da página do arquivo:
   a) `#download_link a[aria-label="Download file"]` (padrão clássico / userscript)
   b) `<a id="downloadButton" href="...">`
   c) `data-scrambled-url` (Base64) no botão ou widget de download
   d) `data-security-token` (JWT) -> POST `/download_link.php` mantendo o cookie `ukey`
   e) Regex fallback para `https://download<N>.mediafire.com/...`
4. Pastas públicas (`/folder/<key>`) via `api/1.5/folder/get_content.php` com paginação.
"""

from __future__ import annotations

import base64
import html as html_lib
import json
import re
import threading
import time
import urllib.parse
from html.parser import HTMLParser
from typing import Any

from multi_links.hosts.base import BaseHostResolver, HttpSession, ResolveCancelled
from multi_links.models import (
    AppSettings,
    ConversionResult,
    ConversionStatus,
    FileInfo,
    HostMeta,
)
from multi_links.utils import extract_filename_from_url

BASE_URL = "https://www.mediafire.com"

FILE_PATH_RE = re.compile(
    r"^/(?:file|file_premium|download|view)/([A-Za-z0-9]{8,25})(?:/|$)",
    re.IGNORECASE,
)
FOLDER_PATH_RE = re.compile(
    r"^/folder/([A-Za-z0-9,]{8,200})(?:/|$)",
    re.IGNORECASE,
)
QUERY_KEY_RE = re.compile(r"^[A-Za-z0-9]{10,25}$")
DIRECT_HOST_RE = re.compile(r"^download\d*\.mediafire\.com$", re.IGNORECASE)
DIRECT_URL_RE = re.compile(
    r"https?://download\d*\.mediafire\.com/[^\s\"'<>\\]+",
    re.IGNORECASE,
)
ESCAPED_DIRECT_URL_RE = re.compile(
    r"https?:\\/\\/download\d*\.mediafire\.com\\/[^\s\"'<>]+",
    re.IGNORECASE,
)
JWT_TOKEN_RE = re.compile(r'data-security-token\s*=\s*["\'](eyJ[A-Za-z0-9_\-\.]{40,})["\']')
ERRNO_RE = re.compile(r"error\.php\?[^\"'<>]*\berrno=(\d+)", re.IGNORECASE)

ERRNO_MESSAGES = {
    "320": "Arquivo inválido ou removido (errno 320).",
    "378": "Arquivo bloqueado ou removido por violação dos termos (errno 378).",
    "380": "Arquivo não encontrado ou excluído pelo proprietário (errno 380).",
    "386": "Arquivo temporariamente indisponível (errno 386).",
    "388": "Arquivo excluído permanentemente (errno 388).",
    "394": "Arquivo privado ou com acesso restrito (errno 394).",
    "999": "Acesso temporariamente bloqueado pelo MediaFire (errno 999).",
}


def _is_mediafire_domain(netloc: str) -> bool:
    host = netloc.split(":", 1)[0].lower()
    return host == "mediafire.com" or host.endswith(".mediafire.com")


def _is_direct_url(candidate: str) -> bool:
    if not candidate:
        return False
    candidate = candidate.strip()
    if not candidate.lower().startswith(("http://", "https://")):
        return False
    try:
        parsed = urllib.parse.urlparse(candidate)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if not host.endswith(".mediafire.com"):
        return False
    if host in ("www.mediafire.com", "mediafire.com", "static.mediafire.com", "app.mediafire.com"):
        return False
    if DIRECT_HOST_RE.match(host):
        return bool(parsed.path and parsed.path != "/")
    # Fallback conservador para subdomínios CDN do MediaFire com path de arquivo
    if "error.php" in parsed.path.lower() or "upgrade" in parsed.path.lower():
        return False
    return host.startswith("download") and bool(parsed.path and parsed.path != "/")


def _decode_scrambled_url(encoded: str) -> str | None:
    raw = (encoded or "").strip()
    if not raw:
        return None
    padding = (-len(raw)) % 4
    try:
        decoded = base64.b64decode(raw + ("=" * padding)).decode("utf-8", errors="ignore").strip()
    except Exception:
        return None
    decoded = html_lib.unescape(decoded)
    return decoded if _is_direct_url(decoded) else None


class _MediaFireLinkParser(HTMLParser):
    """Parser HTML tolerante a variações de ordem de atributos e aspas."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._div_stack: list[str] = []
        self.in_download_link_box = False

        self.download_link_aria_href: str | None = None
        self.download_link_aria_scrambled: str | None = None
        self.download_button_href: str | None = None
        self.download_button_scrambled: str | None = None
        self.any_aria_href: str | None = None
        self.any_aria_scrambled: str | None = None
        self.any_scrambled: str | None = None
        self.security_token: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if tag_l == "div":
            div_id = attr_map.get("id", "").strip().lower()
            self._div_stack.append(div_id)
            if div_id == "download_link":
                self.in_download_link_box = True

        # Token deferido em qualquer elemento (geralmente #deferredDownloadButton)
        sec_token = attr_map.get("data-security-token", "").strip()
        if sec_token.startswith("eyJ") and len(sec_token) >= 40 and not self.security_token:
            self.security_token = sec_token

        scrambled = attr_map.get("data-scrambled-url", "").strip()
        if scrambled and not self.any_scrambled:
            decoded = _decode_scrambled_url(scrambled)
            if decoded:
                self.any_scrambled = decoded

        if tag_l != "a":
            return

        href = attr_map.get("href", "").strip()
        el_id = attr_map.get("id", "").strip().lower()
        aria = attr_map.get("aria-label", "").strip().lower()
        is_download_aria = aria == "download file"

        decoded_local = _decode_scrambled_url(scrambled) if scrambled else None
        valid_href = href if _is_direct_url(href) else None

        # Prioridade 1: #download_link a[aria-label="Download file"]
        if self.in_download_link_box and is_download_aria:
            if valid_href and not self.download_link_aria_href:
                self.download_link_aria_href = valid_href
            if decoded_local and not self.download_link_aria_scrambled:
                self.download_link_aria_scrambled = decoded_local

        # Prioridade 2: <a id="downloadButton">
        if el_id == "downloadbutton":
            if valid_href and not self.download_button_href:
                self.download_button_href = valid_href
            if decoded_local and not self.download_button_scrambled:
                self.download_button_scrambled = decoded_local

        # Prioridade 3: qualquer a[aria-label="Download file"]
        if is_download_aria:
            if valid_href and not self.any_aria_href:
                self.any_aria_href = valid_href
            if decoded_local and not self.any_aria_scrambled:
                self.any_aria_scrambled = decoded_local

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "div" and self._div_stack:
            popped = self._div_stack.pop()
            if popped == "download_link":
                self.in_download_link_box = "download_link" in self._div_stack


def parse_mediafire_url(url: str) -> tuple[str, str]:
    """Identifica o tipo de URL MediaFire.

    Retorna (kind, value) onde kind é:
      - 'direct': já é link download*.mediafire.com
      - 'file': quickkey do arquivo
      - 'folder': folderkey(s) separados por vírgula
      - 'error_page': URL de error.php com errno opcional
      - 'unknown': não reconhecido
    """
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except ValueError:
        return "unknown", ""

    if not _is_mediafire_domain(parsed.netloc):
        return "unknown", ""

    host = (parsed.hostname or "").lower()
    path = parsed.path or "/"

    if DIRECT_HOST_RE.match(host) and path != "/":
        return "direct", url.strip()

    if "error.php" in path.lower():
        qs = urllib.parse.parse_qs(parsed.query)
        return "error_page", (qs.get("errno") or [""])[0]

    m_folder = FOLDER_PATH_RE.match(path)
    if m_folder:
        return "folder", m_folder.group(1)

    m_file = FILE_PATH_RE.match(path)
    if m_file:
        return "file", m_file.group(1)

    qs = urllib.parse.parse_qs(parsed.query)
    if path.lower() == "/download_repair.php" and qs.get("qkey"):
        key = qs["qkey"][0].strip()
        if QUERY_KEY_RE.match(key):
            return "file", key

    if path.lower() == "/file.php":
        key = (qs.get("quickkey") or qs.get("quick_key") or [""])[0].strip()
        if QUERY_KEY_RE.match(key):
            return "file", key

    if path in ("", "/"):
        raw_q = parsed.query.strip()
        if QUERY_KEY_RE.match(raw_q):
            return "file", raw_q
        key = (qs.get("quickkey") or qs.get("qkey") or [""])[0].strip()
        if QUERY_KEY_RE.match(key):
            return "file", key

    return "unknown", ""


def extract_direct_url_from_html(html: str) -> tuple[str | None, str | None, str | None]:
    """Extrai (direct_url, method, security_token) de uma página HTML do MediaFire."""
    parser = _MediaFireLinkParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        pass

    token = parser.security_token
    if not token:
        mt = JWT_TOKEN_RE.search(html)
        if mt:
            token = mt.group(1)

    candidates = [
        (parser.download_link_aria_href, '#download_link a[aria-label="Download file"]'),
        (parser.download_link_aria_scrambled, "#download_link data-scrambled-url"),
        (parser.download_button_href, "#downloadButton href"),
        (parser.download_button_scrambled, "#downloadButton data-scrambled-url"),
        (parser.any_aria_href, 'a[aria-label="Download file"]'),
        (parser.any_aria_scrambled, "aria-label data-scrambled-url"),
        (parser.any_scrambled, "data-scrambled-url"),
    ]
    for url, method in candidates:
        if url and _is_direct_url(url):
            return url, method, token

    # Regex fallback: URL direta crua ou escapada em JSON/JS inline
    for match in DIRECT_URL_RE.finditer(html):
        url = html_lib.unescape(match.group(0)).rstrip(".,;)")
        if _is_direct_url(url):
            return url, "regex", token

    for match in ESCAPED_DIRECT_URL_RE.finditer(html):
        url = html_lib.unescape(match.group(0).replace("\\/", "/")).rstrip(".,;)")
        if _is_direct_url(url):
            return url, "regex-json", token

    return None, None, token


def extract_errno(url: str, html: str) -> str | None:
    for source in (url, html):
        m = ERRNO_RE.search(source)
        if m:
            return m.group(1)
    return None


def detect_challenge(status_code: int, headers: dict[str, str], html: str) -> str | None:
    """Detecta bloqueio Cloudflare / CAPTCHA na resposta."""
    cf_mitigated = headers.get("cf-mitigated", "").lower()
    low = html.lower()

    if cf_mitigated == "challenge":
        return "Cloudflare Managed Challenge"
    if status_code in (403, 503) and (
        "just a moment..." in low
        or "cf_chl_opt" in low
        or "_cf_chl_tk" in low
        or "challenges.cloudflare.com" in low
    ):
        return "Cloudflare Challenge"
    if "cf-browser-verification" in low or ("attention required!" in low and "cloudflare" in low):
        return "Cloudflare Verification"
    if "g-recaptcha" in low and "downloadbutton" not in low:
        return "reCAPTCHA"
    if "h-captcha" in low and "downloadbutton" not in low:
        return "hCaptcha"
    return None


class MediaFireResolver(BaseHostResolver):
    meta = HostMeta(
        host_id="mediafire",
        name="MediaFire",
        domains=("mediafire.com", "www.mediafire.com"),
        implemented=True,
        supports_folders=True,
        supports_metadata=True,
        description=(
            "Converte links de arquivos e pastas públicas do MediaFire em links diretos "
            "(download*.mediafire.com) apenas em texto, sem iniciar downloads."
        ),
        examples=(
            "https://www.mediafire.com/file/<key>/arquivo.rar/file",
            "https://www.mediafire.com/download/<key>",
            "https://www.mediafire.com/?<key>",
            "https://www.mediafire.com/folder/<folder_key>/pasta",
        ),
        notes=(
            "Os links diretos gerados são temporários e vinculados ao IP/sessão. "
            "Se o Cloudflare ativar verificação em algum link, os metadados pela API pública "
            "ainda são exibidos e você pode abrir a página manualmente no navegador."
        ),
    )

    def matches(self, url: str) -> bool:
        try:
            parsed = urllib.parse.urlparse(url.strip())
        except ValueError:
            return False
        return _is_mediafire_domain(parsed.netloc)

    def resolve(
        self,
        url: str,
        settings: AppSettings,
        cancel_event: threading.Event | None = None,
    ) -> list[ConversionResult]:
        kind, value = parse_mediafire_url(url)

        if kind == "direct":
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.ALREADY_DIRECT,
                    direct_url=value,
                    filename=extract_filename_from_url(value),
                    method="direct-passthrough",
                    message="O link informado já é um link direto do MediaFire.",
                )
            ]

        if kind == "error_page":
            msg = ERRNO_MESSAGES.get(
                value,
                f"Página de erro do MediaFire (errno {value or 'desconhecido'}).",
            )
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.NOT_FOUND,
                    message=msg,
                )
            ]

        if kind == "folder":
            return self._resolve_folder_input(url, value, settings, cancel_event)

        if kind == "file":
            session = HttpSession(settings)
            return [
                self._resolve_single_file(
                    session=session,
                    input_url=url,
                    quickkey=value,
                    settings=settings,
                    cancel_event=cancel_event,
                )
            ]

        return [
            ConversionResult(
                input_url=url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.INVALID_URL,
                message=(
                    "Formato de URL do MediaFire não reconhecido. "
                    "Use /file/<key>/..., /download/<key>, /?<key> ou /folder/<key>."
                ),
            )
        ]

    # ------------------------------------------------------------------
    # API de metadados
    # ------------------------------------------------------------------
    def _fetch_file_info(
        self,
        session: HttpSession,
        quickkey: str,
        cancel_event: threading.Event | None,
    ) -> tuple[FileInfo | None, int | None, str]:
        api_url = (
            f"{BASE_URL}/api/1.5/file/get_info.php"
            f"?quick_key={urllib.parse.quote(quickkey)}&response_format=json"
        )
        try:
            resp = session.request(
                api_url,
                headers={"Accept": "application/json", "Referer": f"{BASE_URL}/"},
                cancel_event=cancel_event,
            )
            data = json.loads(resp.text())
        except ResolveCancelled:
            raise
        except Exception:
            return None, None, ""

        r = data.get("response", {}) if isinstance(data, dict) else {}
        if r.get("result") != "Success":
            try:
                err_code = int(r.get("error")) if r.get("error") is not None else None
            except (TypeError, ValueError):
                err_code = None
            return None, err_code, str(r.get("message", ""))

        raw = r.get("file_info") or {}
        size_val: int | None = None
        if raw.get("size") not in (None, ""):
            try:
                size_val = int(raw["size"])
            except (TypeError, ValueError):
                size_val = None

        links = raw.get("links") or {}
        info = FileInfo(
            quickkey=str(raw.get("quickkey") or quickkey),
            filename=str(raw.get("filename") or ""),
            size_bytes=size_val,
            mimetype=str(raw.get("mimetype") or ""),
            filetype=str(raw.get("filetype") or ""),
            sha256=str(raw.get("hash") or ""),
            created=str(raw.get("created") or ""),
            privacy=str(raw.get("privacy") or ""),
            password_protected=str(raw.get("password_protected", "")).lower() == "yes",
            normal_url=str(links.get("normal_download") or ""),
        )
        return info, None, ""

    # ------------------------------------------------------------------
    # Resolução de arquivo individual
    # ------------------------------------------------------------------
    def _resolve_single_file(
        self,
        session: HttpSession,
        input_url: str,
        quickkey: str,
        settings: AppSettings,
        cancel_event: threading.Event | None = None,
        source_folder: str = "",
        prefetched_info: FileInfo | None = None,
    ) -> ConversionResult:
        if cancel_event and cancel_event.is_set():
            raise ResolveCancelled()

        file_info = prefetched_info
        api_err_code: int | None = None
        api_err_msg = ""

        if file_info is None and settings.fetch_metadata:
            file_info, api_err_code, api_err_msg = self._fetch_file_info(
                session, quickkey, cancel_event
            )

        if api_err_code == 110:
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.NOT_FOUND,
                message="Arquivo não encontrado ou removido (API MediaFire 110).",
                source_folder=source_folder,
            )
        if api_err_code in (111, 112):
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.INVALID_URL,
                message=f"Chave de arquivo inválida (API MediaFire {api_err_code}).",
                source_folder=source_folder,
            )
        if api_err_code == 114:
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.ERROR,
                message=api_err_msg or "Acesso negado ao arquivo (API MediaFire 114).",
                source_folder=source_folder,
            )

        if file_info and file_info.password_protected:
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.PASSWORD_REQUIRED,
                filename=file_info.filename,
                size_bytes=file_info.size_bytes,
                file_info=file_info,
                source_folder=source_folder,
                message="Este arquivo é protegido por senha no MediaFire.",
            )

        if file_info and file_info.privacy.lower() == "private":
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.ERROR,
                filename=file_info.filename,
                size_bytes=file_info.size_bytes,
                file_info=file_info,
                source_folder=source_folder,
                message="Este arquivo está marcado como privado no MediaFire.",
            )

        # Tenta primeiro a URL canônica (ou /download/<key>) mantendo cookies da sessão
        page_candidates: list[str] = []
        if file_info and file_info.normal_url:
            page_candidates.append(file_info.normal_url)
        if input_url not in page_candidates and "/file" in input_url.lower():
            page_candidates.append(input_url)
        canonical_dl = f"{BASE_URL}/download/{quickkey}"
        if canonical_dl not in page_candidates:
            page_candidates.append(canonical_dl)

        last_challenge: str | None = None
        last_errno: str | None = None
        last_error_msg = ""

        for page_url in page_candidates:
            try:
                resp = session.request(
                    page_url,
                    headers={
                        "Referer": f"{BASE_URL}/",
                        "Sec-Fetch-Dest": "document",
                        "Sec-Fetch-Mode": "navigate",
                        "Sec-Fetch-Site": "same-origin",
                    },
                    cancel_event=cancel_event,
                )
            except ResolveCancelled:
                raise
            except Exception as exc:
                last_error_msg = f"Erro de rede ao acessar página: {type(exc).__name__}: {exc}"
                continue

            html_body = resp.text()
            errno = extract_errno(resp.url, html_body)
            if errno:
                last_errno = errno
                break

            direct_url, method, token = extract_direct_url_from_html(html_body)

            # Estratégia C: troca de JWT `data-security-token` por download_url via POST
            if not direct_url and token:
                exchanged = self._exchange_security_token(
                    session, page_url, token, cancel_event
                )
                if exchanged[0]:
                    direct_url, method = exchanged[0], "download_link.php"
                elif exchanged[1]:
                    last_error_msg = exchanged[1]

            if direct_url:
                filename = (
                    (file_info.filename if file_info and file_info.filename else "")
                    or extract_filename_from_url(direct_url)
                    or extract_filename_from_url(input_url)
                )
                return ConversionResult(
                    input_url=input_url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.SUCCESS,
                    direct_url=direct_url,
                    filename=filename,
                    size_bytes=file_info.size_bytes if file_info else None,
                    method=method or "html",
                    message="Link direto obtido com sucesso.",
                    source_folder=source_folder,
                    file_info=file_info,
                )

            challenge = detect_challenge(resp.status, resp.headers, html_body)
            if challenge:
                last_challenge = challenge
                # Se a primeira URL já caiu em Cloudflare Managed Challenge, evita flood
                break

            if resp.status == 404:
                last_errno = "380"
                break

            if not last_error_msg:
                last_error_msg = f"Link direto não encontrado na página (HTTP {resp.status})."

        # Se houve erro/challenge e ainda não consultamos metadados da API, busca agora
        if file_info is None:
            file_info, api_err_code, _ = self._fetch_file_info(
                session, quickkey, cancel_event
            )
            if api_err_code == 110:
                return ConversionResult(
                    input_url=input_url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.NOT_FOUND,
                    message="Arquivo não encontrado ou removido (API MediaFire 110).",
                    source_folder=source_folder,
                )

        if last_errno:
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.NOT_FOUND,
                filename=file_info.filename if file_info else extract_filename_from_url(input_url),
                size_bytes=file_info.size_bytes if file_info else None,
                file_info=file_info,
                source_folder=source_folder,
                message=ERRNO_MESSAGES.get(
                    last_errno, f"Erro retornado pelo MediaFire (errno {last_errno})."
                ),
            )

        if last_challenge:
            extra = (
                " Metadados consultados pela API pública."
                if file_info and file_info.filename
                else ""
            )
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.BLOCKED,
                filename=file_info.filename if file_info else extract_filename_from_url(input_url),
                size_bytes=file_info.size_bytes if file_info else None,
                file_info=file_info,
                source_folder=source_folder,
                message=(
                    f"{last_challenge} exigiu verificação nesta conexão.{extra} "
                    "Clique com o botão direito → Abrir página original no navegador."
                ),
            )

        return ConversionResult(
            input_url=input_url,
            host_id=self.meta.host_id,
            host_name=self.meta.name,
            status=ConversionStatus.ERROR,
            filename=file_info.filename if file_info else extract_filename_from_url(input_url),
            size_bytes=file_info.size_bytes if file_info else None,
            file_info=file_info,
            source_folder=source_folder,
            message=last_error_msg or "Não foi possível extrair o link direto.",
        )

    def _exchange_security_token(
        self,
        session: HttpSession,
        referer_url: str,
        token: str,
        cancel_event: threading.Event | None,
    ) -> tuple[str | None, str]:
        try:
            resp = session.request(
                f"{BASE_URL}/download_link.php",
                method="POST",
                data={"security_token": token},
                headers={
                    "Accept": "application/json, text/javascript, */*; q=0.01",
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": referer_url,
                    "Origin": BASE_URL,
                },
                cancel_event=cancel_event,
            )
            payload: dict[str, Any] = json.loads(resp.text())
        except ResolveCancelled:
            raise
        except Exception as exc:
            return None, f"Falha ao consultar download_link.php: {type(exc).__name__}"

        if payload.get("result") == "success":
            raw_url = str(payload.get("download_url") or "").replace("\\/", "/")
            if _is_direct_url(raw_url):
                return raw_url, ""
        err_msg = str(payload.get("error_message") or "").strip()
        if err_msg:
            return None, f"download_link.php: {err_msg}"
        return None, "download_link.php não retornou link direto válido."

    # ------------------------------------------------------------------
    # Expansão de pastas públicas
    # ------------------------------------------------------------------
    def _resolve_folder_input(
        self,
        url: str,
        folder_keys_raw: str,
        settings: AppSettings,
        cancel_event: threading.Event | None,
    ) -> list[ConversionResult]:
        if not settings.expand_folders:
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.ERROR,
                    message=(
                        "Expansão de pastas está desativada. "
                        "Ative 'Expandir pastas' para converter links /folder/."
                    ),
                )
            ]

        session = HttpSession(settings)
        folder_keys = [k.strip() for k in folder_keys_raw.split(",") if k.strip()]
        results: list[ConversionResult] = []
        visited: set[str] = set()
        remaining = settings.max_folder_files

        for fk in folder_keys:
            if cancel_event and cancel_event.is_set():
                raise ResolveCancelled()
            files, folder_label, err_msg = self._list_folder_files(
                session=session,
                folder_key=fk,
                settings=settings,
                cancel_event=cancel_event,
                visited=visited,
                depth=0,
                limit=remaining,
            )
            if err_msg and not files:
                results.append(
                    ConversionResult(
                        input_url=url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=ConversionStatus.ERROR,
                        message=err_msg,
                    )
                )
                continue

            if not files:
                results.append(
                    ConversionResult(
                        input_url=url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=ConversionStatus.NOT_FOUND,
                        message="Pasta pública vazia ou sem arquivos acessíveis.",
                    )
                )
                continue

            for idx, fi in enumerate(files):
                if cancel_event and cancel_event.is_set():
                    raise ResolveCancelled()
                if idx > 0 and settings.delay_ms > 0:
                    if cancel_event:
                        if cancel_event.wait(settings.delay_ms / 1000.0):
                            raise ResolveCancelled()
                    else:
                        time.sleep(settings.delay_ms / 1000.0)
                file_url = (
                    fi.normal_url
                    or f"{BASE_URL}/file/{fi.quickkey}/{urllib.parse.quote(fi.filename)}/file"
                )
                results.append(
                    self._resolve_single_file(
                        session=session,
                        input_url=file_url,
                        quickkey=fi.quickkey,
                        settings=settings,
                        cancel_event=cancel_event,
                        source_folder=folder_label or fk,
                        prefetched_info=fi,
                    )
                )
                remaining -= 1
                if remaining <= 0:
                    break
            if remaining <= 0:
                break

        return results

    def _list_folder_files(
        self,
        session: HttpSession,
        folder_key: str,
        settings: AppSettings,
        cancel_event: threading.Event | None,
        visited: set[str],
        depth: int,
        limit: int,
    ) -> tuple[list[FileInfo], str, str]:
        if folder_key in visited or limit <= 0 or depth > 5:
            return [], "", ""
        visited.add(folder_key)

        collected: list[FileInfo] = []
        folder_name = folder_key

        chunk = 1
        while chunk <= 50 and len(collected) < limit:
            if cancel_event and cancel_event.is_set():
                raise ResolveCancelled()
            api_url = (
                f"{BASE_URL}/api/1.5/folder/get_content.php"
                f"?response_format=json&content_type=files"
                f"&folder_key={urllib.parse.quote(folder_key)}&chunk={chunk}"
            )
            try:
                resp = session.request(
                    api_url,
                    headers={"Accept": "application/json", "Referer": f"{BASE_URL}/"},
                    cancel_event=cancel_event,
                )
                data = json.loads(resp.text())
            except ResolveCancelled:
                raise
            except Exception as exc:
                return collected, folder_name, f"Erro ao listar pasta: {type(exc).__name__}: {exc}"

            r = data.get("response", {}) if isinstance(data, dict) else {}
            if r.get("result") != "Success":
                msg = str(r.get("message") or f"Erro da API da pasta ({r.get('error', '?')}).")
                return collected, folder_name, msg

            fc = r.get("folder_content") or {}
            if fc.get("name"):
                folder_name = str(fc["name"])

            for item in fc.get("files") or []:
                qk = str(item.get("quickkey") or "")
                if not qk:
                    continue
                size_val: int | None = None
                if item.get("size") not in (None, ""):
                    try:
                        size_val = int(item["size"])
                    except (TypeError, ValueError):
                        size_val = None
                links = item.get("links") or {}
                collected.append(
                    FileInfo(
                        quickkey=qk,
                        filename=str(item.get("filename") or ""),
                        size_bytes=size_val,
                        mimetype=str(item.get("mimetype") or ""),
                        filetype=str(item.get("filetype") or ""),
                        sha256=str(item.get("hash") or ""),
                        created=str(item.get("created") or ""),
                        privacy=str(item.get("privacy") or ""),
                        password_protected=str(item.get("password_protected", "")).lower()
                        == "yes",
                        normal_url=str(links.get("normal_download") or ""),
                    )
                )
                if len(collected) >= limit:
                    break

            if str(fc.get("more_chunks", "")).lower() != "yes":
                break
            chunk += 1

        # Subpastas recursivas (opcional)
        if settings.recursive_folders and len(collected) < limit and depth < 5:
            sub_api = (
                f"{BASE_URL}/api/1.5/folder/get_content.php"
                f"?response_format=json&content_type=folders"
                f"&folder_key={urllib.parse.quote(folder_key)}"
            )
            try:
                resp = session.request(
                    sub_api,
                    headers={"Accept": "application/json", "Referer": f"{BASE_URL}/"},
                    cancel_event=cancel_event,
                )
                data = json.loads(resp.text())
                fc = (data.get("response") or {}).get("folder_content") or {}
                for sub in fc.get("folders") or []:
                    if len(collected) >= limit:
                        break
                    sub_key = str(sub.get("folderkey") or "")
                    if not sub_key:
                        continue
                    sub_files, _, _ = self._list_folder_files(
                        session=session,
                        folder_key=sub_key,
                        settings=settings,
                        cancel_event=cancel_event,
                        visited=visited,
                        depth=depth + 1,
                        limit=limit - len(collected),
                    )
                    collected.extend(sub_files)
            except ResolveCancelled:
                raise
            except Exception:
                pass

        return collected, folder_name, ""
