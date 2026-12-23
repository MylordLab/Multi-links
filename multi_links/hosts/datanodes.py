"""Resolvedor para DataNodes.to (https://datanodes.to/).

Fluxo em modo somente texto (sem bypass de CAPTCHA/Turnstile e sem baixar arquivos):
1. Links diretos já resolvidos (`https://tunnelN.dlproxy.uk/download/...` ou
   `https://sN.datanodes.to/d/...`) são reconhecidos como `Já direto`.
2. Quando uma API Key oficial do DataNodes está configurada (`settings.datanodes_api_key`
   ou variável de ambiente `DATANODES_API_KEY`), consulta:
   `GET https://datanodes.to/api/file/direct_link?file_code=<code>&key=<key>`
   (sem navegador, sem countdown e sem Turnstile — recurso oficial Premium).
   Nota: a API retorna HTTP 200 mesmo em erros; o resultado real está no campo JSON `status`.
3. Nos links gratuitos pela web (`/{code}`, `/{code}/{filename}` ou `/d/{code}/{filename}`):
   - Usa uma sessão HTTP isolada por arquivo (o cookie `file_code` em `/download` é
     sobrescrito se vários arquivos compartilharem a mesma sessão).
   - Extrai o nome real apenas de dentro de `<form id="downloadForm">` (ignorando o input
     falso `<input type="hidden" name="fname" value="Download">` fora de formulários),
     com fallback para `<h1 class="dl-fname" title="...">` e `og:title`.
   - Envia **exatamente um** `POST /download` (`op=download1`, `method_free=Free Download >>`)
     para ler o componente `<download-countdown>` da etapa 2 (`file-size` exato, senha e captcha).
   - Se `:has-captcha="true"` (Cloudflare Turnstile), interrompe imediatamente com status
     `Cloudflare` (`BLOCKED`), preservando nome e tamanho exatos — nenhum bypass automático
     é feito. O usuário pode usar "Abrir página original" ou informar sua API Key Premium.
   - Se `:has-captcha="false"`, aguarda o `:countdown` (cancelável) e envia `op=download2`
     com `X-Dn-Dl: 1` para ler o link final retornado em JSON (`{"url": ...}`).
"""

from __future__ import annotations

import html as html_mod
import json
import os
import re
import threading
import urllib.parse
from html.parser import HTMLParser
from typing import Any, Callable

from multi_links.hosts.base import BaseHostResolver, HttpSession, ResolveCancelled
from multi_links.models import (
    AppSettings,
    ConversionResult,
    ConversionStatus,
    FileInfo,
    HostMeta,
)

DATANODES_DOMAIN = "datanodes.to"
API_DIRECT_ENDPOINT = "https://datanodes.to/api/file/direct_link"
DOWNLOAD_URL = "https://datanodes.to/download"
FREE_METHOD_DEFAULT = "Free Download >>"
MAX_WAIT_SECONDS = 30.0

CODE_RE = re.compile(r"^[A-Za-z0-9]{8,20}$")
DIRECT_SUBDOMAIN_RE = re.compile(
    r"^(?:s\d+|dl\d*|cdn\d*|node\d*|fs\d+|files?)\.datanodes\.to$", re.I
)
DLPROXY_HOST_RE = re.compile(r"^(?:[a-z0-9-]+\.)*dlproxy\.uk$", re.I)
FILE_EXT_RE = re.compile(
    r"\.(?:r(?:ar|\d{2})|zip|7z|tar|gz|xz|bz2|bin|iso|exe|msi|mkv|mp4|avi|mov|mp3|flac|pdf|apk|part\d+)$",
    re.I,
)
OG_TITLE_SIZE_RE = re.compile(
    r"^(.*?)\s*\(\s*(\d+(?:[.,]\d+)?)\s*(B|KB|KiB|MB|MiB|GB|GiB|TB|TiB)\s*\)\s*$",
    re.I,
)
ATTR_RE = re.compile(r'([:@A-Za-z0-9_-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')
COUNTDOWN_TAG_RE = re.compile(r"<download-countdown\b([^>]*)>", re.I | re.S)
CTRL_CHARS_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2066-\u2069\ufeff]"
)
RESERVED_SEGMENTS = frozenset({
    "download",
    "premium",
    "login",
    "register",
    "signup",
    "account",
    "pages",
    "api",
    "upload",
    "uploads",
    "folder",
    "folders",
    "dmca",
    "terms",
    "privacy",
    "contact",
    "faq",
    "images",
    "assets",
    "static",
    "js",
    "css",
    "cdn-cgi",
})
DEAD_MARKERS = (
    "file not found",
    "could not be found",
    "file was deleted",
    "has been removed",
    "file expired",
    "no such file",
)
SIZE_UNITS = {
    "b": 1,
    "kb": 1024,
    "kib": 1024,
    "mb": 1024 ** 2,
    "mib": 1024 ** 2,
    "gb": 1024 ** 3,
    "gib": 1024 ** 3,
    "tb": 1024 ** 4,
    "tib": 1024 ** 4,
}


def _clean_text(value: str, limit: int = 300) -> str:
    cleaned = CTRL_CHARS_RE.sub(" ", value or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:limit]


def _is_datanodes_domain(hostname: str) -> bool:
    host = (hostname or "").lower().rstrip(".")
    return host == DATANODES_DOMAIN or host.endswith("." + DATANODES_DOMAIN)


def _is_direct_host(hostname: str) -> bool:
    host = (hostname or "").lower().rstrip(".")
    return bool(DIRECT_SUBDOMAIN_RE.match(host) or DLPROXY_HOST_RE.match(host))


def _parse_human_size(num_str: str, unit: str) -> int | None:
    try:
        val = float(num_str.replace(",", "."))
        mult = SIZE_UNITS.get(unit.lower())
        if mult is None or val < 0:
            return None
        return int(round(val * mult))
    except (TypeError, ValueError):
        return None


def _parse_retry_after(raw: str | None) -> int | None:
    if not raw:
        return None
    raw = raw.strip()
    if raw.isdigit():
        val = int(raw)
        return val if val > 0 else None
    return None


def _is_cf_challenge(status: int, headers: dict[str, str], body: str) -> bool:
    if headers.get("cf-mitigated", "").lower() == "challenge":
        return True
    if status in (403, 503):
        low = body[:4000].lower()
        return (
            "just a moment" in low
            or "cf-browser-verification" in low
            or "__cf_chl_" in low
            or "checking your browser" in low
        )
    return False


def _filename_from_url(url: str) -> str:
    try:
        last = urllib.parse.unquote(urllib.parse.urlparse(url).path.rsplit("/", 1)[-1]).strip()
    except ValueError:
        return ""
    if last and FILE_EXT_RE.search(last):
        return _clean_text(last, 240)
    return ""


def parse_datanodes_url(url: str) -> tuple[str, str, str]:
    """Analisa uma URL do DataNodes.

    Retorna `(kind, file_code, hint_filename)`:
    - `kind="direct"`: link já direto (`dlproxy.uk/download/...`, `sN.datanodes.to/d/...`)
    - `kind="share"`: link de compartilhamento (`/{code}`, `/{code}/{fname}`, `/d/{code}/{fname}`)
    - `kind="invalid"`: URL do domínio sem código de arquivo válido (ex.: pasta, login, home)
    """
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except ValueError:
        return ("invalid", "", "")
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ("invalid", "", "")

    host = parsed.hostname.lower().rstrip(".")
    path = parsed.path or "/"
    parts = [p for p in path.split("/") if p]

    # CDN / proxy direto (dlproxy.uk ou sN.datanodes.to)
    if _is_direct_host(host):
        if len(parts) >= 2 and (parts[0].lower() in ("d", "dl", "download") or DLPROXY_HOST_RE.match(host)):
            return ("direct", "", _filename_from_url(url))
        return ("invalid", "", "")

    if not _is_datanodes_domain(host):
        return ("invalid", "", "")

    # URL /d/<token_longo>/<arquivo> (retornada pela API em alguns domínios)
    if len(parts) >= 2 and parts[0].lower() == "d":
        candidate = parts[1]
        if len(candidate) > 20 and re.match(r"^[A-Za-z0-9_-]+$", candidate):
            return ("direct", "", _filename_from_url(url))
        if CODE_RE.match(candidate):
            hint = urllib.parse.unquote(parts[2]).strip() if len(parts) >= 3 else ""
            if not hint and parsed.fragment:
                hint = urllib.parse.unquote(parsed.fragment).strip()
            return ("share", candidate, _clean_text(hint, 240))
        return ("invalid", "", "")

    if not parts:
        return ("invalid", "", "")

    first = parts[0]
    if first.lower() in RESERVED_SEGMENTS:
        return ("invalid", "", "")

    if CODE_RE.match(first):
        hint = urllib.parse.unquote(parts[1]).strip() if len(parts) >= 2 else ""
        if not hint and parsed.fragment:
            hint = urllib.parse.unquote(parsed.fragment).strip()
        return ("share", first, _clean_text(hint, 240))

    return ("invalid", "", "")


class _Step1Parser(HTMLParser):
    """Parser HTML minimalista para etapa 1 do DataNodes.

    Ignora intencionalmente o input solto `<input type="hidden" name="fname" value="Download">`
    fora de `<form>`, lendo apenas campos pertencentes a um `<form>`.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[tuple[dict[str, str], dict[str, str]]] = []
        self._cur_form_attrs: dict[str, str] | None = None
        self._cur_form_fields: dict[str, str] | None = None
        self._in_dl_fname = False
        self._dl_fname_chunks: list[str] = []
        self.heading_title = ""
        self.og_title = ""
        self.has_turnstile_dom = False
        self._in_script_or_style = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        ad = {k.lower(): (v or "") for k, v in attrs}

        if t in ("script", "style"):
            self._in_script_or_style = True
            return

        if not self._in_script_or_style:
            cls = ad.get("class", "").lower()
            if "cf-turnstile" in cls.split():
                self.has_turnstile_dom = True
            if t == "iframe" and "challenges.cloudflare.com" in ad.get("src", "").lower():
                self.has_turnstile_dom = True

        if t == "form":
            self._cur_form_attrs = ad
            self._cur_form_fields = {}
        elif t == "input" and self._cur_form_fields is not None:
            name = ad.get("name", "").strip()
            if name:
                self._cur_form_fields[name] = ad.get("value", "")
        elif t == "button" and self._cur_form_fields is not None:
            name = ad.get("name", "").strip()
            if name and name not in self._cur_form_fields:
                self._cur_form_fields[name] = ad.get("value", "")
        elif t == "h1" and "dl-fname" in ad.get("class", "").lower().split():
            self._in_dl_fname = True
            if ad.get("title", "").strip() and not self.heading_title:
                self.heading_title = ad["title"].strip()
        elif t == "meta":
            prop = ad.get("property", "").lower()
            if prop == "og:title" and ad.get("content", "").strip() and not self.og_title:
                self.og_title = ad["content"].strip()

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style"):
            self._in_script_or_style = False
            return
        if t == "form" and self._cur_form_attrs is not None and self._cur_form_fields is not None:
            self.forms.append((self._cur_form_attrs, self._cur_form_fields))
            self._cur_form_attrs = None
            self._cur_form_fields = None
        elif t == "h1" and self._in_dl_fname:
            self._in_dl_fname = False

    def handle_data(self, data: str) -> None:
        if self._in_dl_fname:
            self._dl_fname_chunks.append(data)

    @property
    def heading_text(self) -> str:
        return _clean_text("".join(self._dl_fname_chunks), 240)


def parse_step1_html(page_html: str) -> dict[str, Any]:
    """Extrai formulário `op=download1`, nome real, tamanho aproximado e flag de Turnstile."""
    parser = _Step1Parser()
    parser.feed(page_html or "")
    parser.close()

    download_form: dict[str, str] | None = None
    for attrs, fields in parser.forms:
        op_val = fields.get("op", "").strip().lower()
        if op_val.startswith("download") or attrs.get("id", "").lower() == "downloadform":
            download_form = fields
            break

    og_name = ""
    og_size: int | None = None
    if parser.og_title:
        m = OG_TITLE_SIZE_RE.match(parser.og_title.strip())
        if m:
            og_name = _clean_text(m.group(1), 240)
            og_size = _parse_human_size(m.group(2), m.group(3))
        else:
            cleaned = _clean_text(parser.og_title, 240)
            if cleaned.lower() not in ("datanodes", "download"):
                og_name = cleaned

    form_fname = _clean_text((download_form or {}).get("fname", ""), 240)
    heading_name = _clean_text(parser.heading_title, 240) or parser.heading_text
    filename = form_fname or heading_name or og_name

    return {
        "form": download_form,
        "filename": filename,
        "size_bytes": og_size,
        "has_turnstile_dom": parser.has_turnstile_dom,
    }


def _parse_bool_attr(raw: str | None) -> bool:
    return (raw or "").strip().lower() in ("true", "1", "yes")


def parse_download_countdown(page_html: str) -> dict[str, Any] | None:
    """Lê os atributos do componente `<download-countdown>` na etapa 2."""
    m = COUNTDOWN_TAG_RE.search(page_html or "")
    if not m:
        return None
    raw_attrs = m.group(1)
    attrs: dict[str, str] = {}
    for am in ATTR_RE.finditer(raw_attrs):
        key = am.group(1).lower()
        val = am.group(2) if am.group(2) is not None else am.group(3)
        attrs[key] = html_mod.unescape(val or "")

    size_bytes: int | None = None
    raw_size = attrs.get("file-size", "").strip()
    if raw_size.isdigit():
        size_bytes = int(raw_size)

    countdown_s = 0.0
    raw_cd = attrs.get(":countdown", attrs.get("countdown", "0")).strip()
    try:
        countdown_s = max(0.0, float(raw_cd))
    except ValueError:
        countdown_s = 0.0

    captcha_html = attrs.get("captcha-html", "")
    has_captcha = _parse_bool_attr(attrs.get(":has-captcha", attrs.get("has-captcha"))) or (
        "cf-turnstile" in captcha_html.lower()
        or "challenges.cloudflare.com" in captcha_html.lower()
    )

    return {
        "code": _clean_text(attrs.get("code", ""), 64),
        "referer": attrs.get("referer", DOWNLOAD_URL).strip() or DOWNLOAD_URL,
        "rand": attrs.get("rand", "").strip(),
        "free_method": attrs.get("free-method", FREE_METHOD_DEFAULT).strip() or FREE_METHOD_DEFAULT,
        "premium_method": attrs.get("premium-method", "").strip(),
        "dl_token": attrs.get("dl-token", "").strip(),
        "filename": _clean_text(attrs.get("name", ""), 240),
        "size_bytes": size_bytes,
        "countdown_s": countdown_s,
        "has_captcha": has_captcha,
        "has_password": _parse_bool_attr(attrs.get(":has-password", attrs.get("has-password"))),
        "message": _clean_text(attrs.get("message", ""), 200),
    }


def read_download2_payload(payload: Any) -> tuple[str | None, bool, str]:
    """Interpreta resposta JSON do POST `op=download2`: `(url, needs_reload, erro)`."""
    if not isinstance(payload, dict):
        return (None, False, "Resposta inesperada (não JSON).")
    raw_url = payload.get("url")
    if isinstance(raw_url, str) and raw_url.strip():
        decoded = urllib.parse.unquote(raw_url.strip())
        parsed = urllib.parse.urlparse(decoded)
        if parsed.scheme in ("http", "https") and parsed.hostname:
            return (decoded, False, "")
        return (None, False, f"URL inválida retornada pelo servidor: {_clean_text(raw_url, 80)}")
    if payload.get("reload"):
        err_msg = _clean_text(str(payload.get("error") or "Verificação anti-robô exigida."), 200)
        return (None, True, err_msg)
    if payload.get("error"):
        return (None, False, _clean_text(str(payload["error"]), 200))
    return (None, False, "Resposta JSON sem URL de download.")


def _has_dead_marker(body: str) -> bool:
    low = (body or "")[:12000].lower()
    return any(marker in low for marker in DEAD_MARKERS)


class DataNodesResolver(BaseHostResolver):
    """Resolvedor modular para links do DataNodes.to."""

    meta = HostMeta(
        host_id="datanodes",
        name="DataNodes.to",
        domains=("datanodes.to",),
        implemented=True,
        supports_folders=False,
        supports_metadata=True,
        serial_only=False,
        description=(
            "Suporta API oficial (API Key Premium sem captcha) e extração de metadados "
            "(nome real e tamanho exato) dos links gratuitos pela web."
        ),
        examples=(
            "https://datanodes.to/AbCd1234EfGh/exemplo.rar",
            "https://datanodes.to/AbCd1234EfGh",
        ),
        notes=(
            "Links gratuitos exigem Cloudflare Turnstile (CAPTCHA) na etapa 2 — nenhum bypass "
            "automático é feito. Use 'Abrir página original' no navegador ou informe uma API Key "
            "Premium (datanodes.to/account) em Configurações."
        ),
    )

    def __init__(self, session_factory: Callable[[AppSettings], HttpSession] | None = None) -> None:
        self._session_factory = session_factory or HttpSession

    def matches(self, url: str) -> bool:
        try:
            parsed = urllib.parse.urlparse(url.strip())
        except ValueError:
            return False
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        host = parsed.hostname.lower().rstrip(".")
        return _is_datanodes_domain(host) or (
            DLPROXY_HOST_RE.match(host) is not None and "/download/" in parsed.path.lower()
        )

    def resolve(
        self,
        url: str,
        settings: AppSettings,
        cancel_event: threading.Event | None = None,
    ) -> list[ConversionResult]:
        clean_url = url.strip()
        kind, code, url_hint = parse_datanodes_url(clean_url)

        if kind == "direct":
            return [
                ConversionResult(
                    input_url=clean_url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.ALREADY_DIRECT,
                    direct_url=clean_url,
                    filename=url_hint,
                    method="already_direct",
                    message="Este link já aponta diretamente para o servidor de download.",
                )
            ]

        if kind != "share" or not code:
            return [
                ConversionResult(
                    input_url=clean_url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.INVALID_URL,
                    message=(
                        "URL do DataNodes inválida ou não suportada (use /<codigo> ou "
                        "/<codigo>/<arquivo>; pastas e páginas internas não são suportadas)."
                    ),
                )
            ]

        # Sessão isolada por arquivo: o cookie `file_code` em `/download` é sobrescrito
        # caso dois links do DataNodes compartilhem o mesmo CookieJar simultaneamente.
        session = self._session_factory(settings)

        api_key = (settings.datanodes_api_key or os.environ.get("DATANODES_API_KEY", "")).strip()
        if any(ch in api_key for ch in ("\r", "\n", ";", " ", "\t")):
            api_key = ""

        api_note = ""
        if api_key:
            api_result, api_note = self._try_api_direct_link(
                session, clean_url, code, url_hint, api_key, cancel_event
            )
            if api_result is not None:
                return [api_result]

        return [
            self._resolve_web_flow(
                session, clean_url, code, url_hint, api_note, cancel_event
            )
        ]

    def _try_api_direct_link(
        self,
        session: HttpSession,
        input_url: str,
        code: str,
        url_hint: str,
        api_key: str,
        cancel_event: threading.Event | None,
    ) -> tuple[ConversionResult | None, str]:
        qs = urllib.parse.urlencode({"file_code": code, "key": api_key})
        endpoint = f"{API_DIRECT_ENDPOINT}?{qs}"
        try:
            resp = session.request(
                endpoint,
                headers={"Accept": "application/json"},
                cancel_event=cancel_event,
                follow_redirects=False,
            )
        except ResolveCancelled:
            raise
        except Exception as exc:
            return None, f"API DataNodes falhou ({type(exc).__name__})."

        if resp.status == 429:
            retry_after = _parse_retry_after(resp.headers.get("retry-after"))
            return (
                ConversionResult(
                    input_url=input_url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.RATE_LIMITED,
                    filename=url_hint,
                    retry_after=retry_after,
                    file_info=FileInfo(quickkey=code, filename=url_hint, normal_url=input_url),
                    message="API DataNodes retornou limite 429. Aguarde antes de tentar novamente.",
                ),
                "",
            )

        try:
            payload = json.loads(resp.text())
        except ValueError:
            return None, f"API DataNodes respondeu formato inesperado (HTTP {resp.status})."

        if not isinstance(payload, dict):
            return None, "API DataNodes retornou JSON inválido."

        # Atenção: o endpoint responde HTTP 200 mesmo em erros; confira sempre payload["status"].
        if payload.get("status") != 200:
            msg = _clean_text(str(payload.get("msg") or "erro desconhecido"), 160)
            low = msg.lower()
            if "not found" in low or "no such file" in low:
                return (
                    ConversionResult(
                        input_url=input_url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=ConversionStatus.NOT_FOUND,
                        filename=url_hint,
                        file_info=FileInfo(quickkey=code, filename=url_hint, normal_url=input_url),
                        message=f"Arquivo não encontrado no DataNodes ({msg}).",
                    ),
                    "",
                )
            if "not allowed" in low or "premium" in low:
                return None, "API Key recusada: /api/file/direct_link exige conta Premium."
            return None, f"API Key recusada: {msg}."

        result = payload.get("result")
        direct_url = ""
        size_bytes: int | None = None
        if isinstance(result, str):
            direct_url = result.strip()
        elif isinstance(result, dict):
            direct_url = str(result.get("url") or "").strip()
            raw_size = result.get("size")
            if isinstance(raw_size, int) and raw_size >= 0:
                size_bytes = raw_size
            elif isinstance(raw_size, str) and raw_size.isdigit():
                size_bytes = int(raw_size)

        if not direct_url:
            return None, "API DataNodes não retornou URL de download."

        parsed = urllib.parse.urlparse(direct_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None, "API DataNodes retornou URL inválida."

        filename = _filename_from_url(direct_url) or url_hint or code
        return (
            ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.SUCCESS,
                direct_url=direct_url,
                filename=filename,
                size_bytes=size_bytes,
                method="api_direct_link",
                file_info=FileInfo(
                    quickkey=code,
                    filename=filename,
                    size_bytes=size_bytes,
                    normal_url=input_url,
                ),
                message="Link direto obtido via API oficial do DataNodes (sem captcha).",
            ),
            "",
        )

    def _resolve_web_flow(
        self,
        session: HttpSession,
        input_url: str,
        code: str,
        url_hint: str,
        api_note: str,
        cancel_event: threading.Event | None,
    ) -> ConversionResult:
        share_url = f"https://{DATANODES_DOMAIN}/{code}"
        if url_hint:
            share_url = f"{share_url}/{urllib.parse.quote(url_hint, safe='._-(),[]+@ ')}"

        def _with_api_note(msg: str) -> str:
            return f"{api_note} {msg}".strip() if api_note else msg

        try:
            resp1 = session.request(
                share_url,
                cancel_event=cancel_event,
                follow_redirects=True,
            )
        except ResolveCancelled:
            raise
        except Exception as exc:
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.ERROR,
                filename=url_hint,
                message=_with_api_note(f"Erro ao acessar DataNodes: {type(exc).__name__}: {exc}"),
            )

        body1 = resp1.text()
        if resp1.status == 429:
            retry_after = _parse_retry_after(resp1.headers.get("retry-after"))
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.RATE_LIMITED,
                filename=url_hint,
                retry_after=retry_after,
                file_info=FileInfo(quickkey=code, filename=url_hint, normal_url=input_url),
                message=_with_api_note("DataNodes retornou limite 429. Aguarde antes de tentar novamente."),
            )

        if resp1.status == 404 or _has_dead_marker(body1):
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.NOT_FOUND,
                filename=url_hint,
                file_info=FileInfo(quickkey=code, filename=url_hint, normal_url=input_url),
                message=_with_api_note("Arquivo não encontrado ou removido no DataNodes."),
            )

        if _is_cf_challenge(resp1.status, resp1.headers, body1):
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.BLOCKED,
                filename=url_hint,
                method="cloudflare_challenge",
                file_info=FileInfo(quickkey=code, filename=url_hint, normal_url=input_url),
                message=_with_api_note(
                    "Bloqueado por verificação do Cloudflare. Use 'Abrir página original' "
                    "ou configure uma API Key (Premium) em Configurações."
                ),
            )

        step1 = parse_step1_html(body1)
        filename = step1["filename"] or url_hint or code
        size_bytes: int | None = step1["size_bytes"]

        # Caso o servidor já devolva a etapa 2 diretamente (sem etapa 1)
        cd = parse_download_countdown(body1)
        body2 = body1
        if cd is None:
            if step1["has_turnstile_dom"]:
                return ConversionResult(
                    input_url=input_url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.BLOCKED,
                    filename=filename,
                    size_bytes=size_bytes,
                    method="web_turnstile_blocked",
                    file_info=FileInfo(
                        quickkey=code,
                        filename=filename,
                        size_bytes=size_bytes,
                        normal_url=input_url,
                    ),
                    message=_with_api_note(
                        "DataNodes exige Cloudflare Turnstile (CAPTCHA) nos links gratuitos — "
                        "nenhum bypass automático é feito. Use 'Abrir página original' no navegador "
                        "ou configure uma API Key (Premium) em Configurações."
                    ),
                )

            form = step1["form"]
            if not form:
                return ConversionResult(
                    input_url=input_url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.ERROR,
                    filename=filename,
                    size_bytes=size_bytes,
                    file_info=FileInfo(
                        quickkey=code,
                        filename=filename,
                        size_bytes=size_bytes,
                        normal_url=input_url,
                    ),
                    message=_with_api_note(
                        f"Formulário de download não encontrado na página (HTTP {resp1.status})."
                    ),
                )

            post1 = {
                "op": form.get("op", "download1") or "download1",
                "usr_login": form.get("usr_login", ""),
                "id": form.get("id", code) or code,
                "fname": form.get("fname", filename) or filename,
                "referer": form.get("referer", ""),
                "method_free": form.get("method_free", FREE_METHOD_DEFAULT) or FREE_METHOD_DEFAULT,
            }
            # Exatamente UM POST /download: um segundo POST invalida o token da etapa 2.
            try:
                resp2 = session.request(
                    DOWNLOAD_URL,
                    method="POST",
                    data=post1,
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Origin": f"https://{DATANODES_DOMAIN}",
                        "Referer": resp1.url or DOWNLOAD_URL,
                    },
                    cancel_event=cancel_event,
                    follow_redirects=True,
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
                    file_info=FileInfo(
                        quickkey=code,
                        filename=filename,
                        size_bytes=size_bytes,
                        normal_url=input_url,
                    ),
                    message=_with_api_note(f"Erro na etapa 2 do DataNodes: {type(exc).__name__}: {exc}"),
                )

            body2 = resp2.text()
            if resp2.status == 429:
                return ConversionResult(
                    input_url=input_url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.RATE_LIMITED,
                    filename=filename,
                    size_bytes=size_bytes,
                    retry_after=_parse_retry_after(resp2.headers.get("retry-after")),
                    file_info=FileInfo(
                        quickkey=code,
                        filename=filename,
                        size_bytes=size_bytes,
                        normal_url=input_url,
                    ),
                    message=_with_api_note("DataNodes retornou limite 429 na etapa 2."),
                )
            if resp2.status == 404 or _has_dead_marker(body2):
                return ConversionResult(
                    input_url=input_url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.NOT_FOUND,
                    filename=filename,
                    size_bytes=size_bytes,
                    file_info=FileInfo(
                        quickkey=code,
                        filename=filename,
                        size_bytes=size_bytes,
                        normal_url=input_url,
                    ),
                    message=_with_api_note("Arquivo não encontrado ou removido no DataNodes."),
                )
            if _is_cf_challenge(resp2.status, resp2.headers, body2):
                return ConversionResult(
                    input_url=input_url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.BLOCKED,
                    filename=filename,
                    size_bytes=size_bytes,
                    method="cloudflare_challenge",
                    file_info=FileInfo(
                        quickkey=code,
                        filename=filename,
                        size_bytes=size_bytes,
                        normal_url=input_url,
                    ),
                    message=_with_api_note(
                        "Cloudflare bloqueou a etapa 2 do DataNodes. Use 'Abrir página original' "
                        "ou configure uma API Key (Premium)."
                    ),
                )
            cd = parse_download_countdown(body2)

        if cd is None:
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.ERROR,
                filename=filename,
                size_bytes=size_bytes,
                file_info=FileInfo(
                    quickkey=code,
                    filename=filename,
                    size_bytes=size_bytes,
                    normal_url=input_url,
                ),
                message=_with_api_note("Etapa 2 do DataNodes não retornou os dados esperados."),
            )

        if cd["filename"]:
            filename = cd["filename"]
        if cd["size_bytes"] is not None:
            size_bytes = cd["size_bytes"]
        fi = FileInfo(
            quickkey=code,
            filename=filename,
            size_bytes=size_bytes,
            normal_url=input_url,
            password_protected=bool(cd["has_password"]),
        )

        if cd["has_password"]:
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.PASSWORD_REQUIRED,
                filename=filename,
                size_bytes=size_bytes,
                method="web_password",
                file_info=fi,
                message=_with_api_note(
                    "Arquivo protegido por senha no DataNodes. Abra no navegador para baixar."
                ),
            )

        if cd["has_captcha"]:
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.BLOCKED,
                filename=filename,
                size_bytes=size_bytes,
                method="web_turnstile_blocked",
                file_info=fi,
                message=_with_api_note(
                    "DataNodes exige Cloudflare Turnstile (CAPTCHA) nos links gratuitos — "
                    "nenhum bypass automático é feito. Use 'Abrir página original' no navegador "
                    "ou configure uma API Key (Premium) em Configurações."
                ),
            )

        # Sem captcha ativo: respeita o countdown e envia POST op=download2 (X-Dn-Dl: 1)
        wait_s = min(MAX_WAIT_SECONDS, max(0.0, cd["countdown_s"]))
        if wait_s > 0:
            HttpSession._sleep_cancelable(wait_s + 0.25, cancel_event)

        post2 = {
            "op": "download2",
            "id": cd["code"] or code,
            "rand": cd["rand"],
            "referer": cd["referer"] or DOWNLOAD_URL,
            "method_free": cd["free_method"] or FREE_METHOD_DEFAULT,
            "method_premium": cd["premium_method"],
        }
        if cd["dl_token"]:
            post2["dl_token"] = cd["dl_token"]

        try:
            resp3 = session.request(
                DOWNLOAD_URL,
                method="POST",
                data=post2,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Origin": f"https://{DATANODES_DOMAIN}",
                    "Referer": DOWNLOAD_URL,
                    "X-Dn-Dl": "1",
                    "Accept": "application/json, text/plain, */*",
                },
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
                file_info=fi,
                message=_with_api_note(f"Erro ao obter link final: {type(exc).__name__}: {exc}"),
            )

        if resp3.status in (301, 302, 303, 307, 308):
            loc = resp3.headers.get("location", "").strip()
            if loc:
                parsed_loc = urllib.parse.urlparse(loc)
                if parsed_loc.scheme in ("http", "https") and parsed_loc.hostname and not _is_datanodes_domain(parsed_loc.hostname):
                    return ConversionResult(
                        input_url=input_url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=ConversionStatus.SUCCESS,
                        direct_url=loc,
                        filename=filename,
                        size_bytes=size_bytes,
                        method="web_download2_redirect",
                        file_info=fi,
                        message="Link direto obtido via etapa 2 do DataNodes.",
                    )

        try:
            payload = json.loads(resp3.text())
        except ValueError:
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.ERROR,
                filename=filename,
                size_bytes=size_bytes,
                file_info=fi,
                message=_with_api_note(f"Etapa 2 não retornou JSON (HTTP {resp3.status})."),
            )

        direct_url, needs_reload, err_msg = read_download2_payload(payload)
        if direct_url:
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.SUCCESS,
                direct_url=direct_url,
                filename=filename,
                size_bytes=size_bytes,
                method="web_download2",
                file_info=fi,
                message="Link direto obtido via etapa 2 do DataNodes.",
            )

        if needs_reload or "robot" in err_msg.lower() or "captcha" in err_msg.lower():
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.BLOCKED,
                filename=filename,
                size_bytes=size_bytes,
                method="web_turnstile_blocked",
                file_info=fi,
                message=_with_api_note(
                    f"Verificação anti-robô exigida ({err_msg}). Use 'Abrir página original' "
                    "ou configure uma API Key (Premium) em Configurações."
                ),
            )

        return ConversionResult(
            input_url=input_url,
            host_id=self.meta.host_id,
            host_name=self.meta.name,
            status=ConversionStatus.ERROR,
            filename=filename,
            size_bytes=size_bytes,
            file_info=fi,
            message=_with_api_note(f"DataNodes recusou a etapa 2: {err_msg}"),
        )
