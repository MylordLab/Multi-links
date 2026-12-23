"""Resolvedor para FuckingFast (fuckingfast.net e domínio legado fuckingfast.co).

Fluxo em modo somente texto (nunca inicia downloads nem segue redirecionamento para ts.*/dl.*):
1. Link já direto (`ts.fuckingfast.net/d/...`, `dl.fuckingfast.net/...`, `dl.fuckingfast.co/...`).
2. GET na página da parte mantendo cookies da sessão (`follow_redirects=False` para
   nunca seguir acidentalmente um redirect para o binário).
3. Layout antigo / link direto embutido: `window.open("https://dl.fuckingfast...")`,
   `<a class="link-button" href="...">` ou regex para `(dl|ts).fuckingfast.(net|co)`.
4. Layout atual HTMX (`fuckingfast.net`, dez/2026): detecta `<a class="download-btn gay-button"
   hx-get="/<id>/download?t=...">` (ignorando botões `/preview` e `/notfound`), envia
   `GET` com cabeçalhos HTMX (`HX-Request: true`, `HX-Current-URL`, `Referer`) e lê o
   link direto em `HX-Redirect` (HTTP 204/200), `HX-Location`, `Location` ou corpo.
   Também mantém fallback para o fluxo legado `POST /f/<id>/go` do `fuckingfast.co`.
5. Diagnósticos claros para HTTP 429 (rate limit com `Retry-After`), arquivo removido
   e Cloudflare / Turnstile (CAPTCHA).
"""

from __future__ import annotations

import html as html_lib
import json
import re
import threading
import time
import urllib.parse
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any

from multi_links.hosts.base import BaseHostResolver, HttpResponse, HttpSession, ResolveCancelled
from multi_links.models import (
    AppSettings,
    ConversionResult,
    ConversionStatus,
    HostMeta,
)

BASE_DOMAINS = ("fuckingfast.net", "fuckingfast.co")
PART_PATH_RE = re.compile(r"^/([A-Za-z0-9_-]{4,40})/?$")
STRICT_DL_RE = re.compile(
    r"https?://(?:dl|ts)\.fuckingfast\.(?:net|co)/[^\s\"'<>\\]+",
    re.IGNORECASE,
)
ESCAPED_DL_RE = re.compile(
    r"https?:\\/\\/(?:dl|ts)\.fuckingfast\.(?:net|co)\\/[^\s\"'<>]+",
    re.IGNORECASE,
)
WINDOW_OPEN_RE = re.compile(r"""window\.open\(\s*["']([^"']+)["']\s*\)""", re.IGNORECASE)
COPY_LINK_RE = re.compile(
    r"""copyDownloadLink\(\s*["']([^"']+)["']\s*\)""",
    re.IGNORECASE,
)
SIZE_RE = re.compile(r"^\s*([0-9]+(?:[.,][0-9]+)?)\s*([KMGTP]?I?B)\s*$", re.IGNORECASE)
CTRL_CHARS_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2066-\u2069\ufeff]"
)
_SIZE_UNITS = {
    "b": 1,
    "kb": 1024,
    "kib": 1024,
    "mb": 1024**2,
    "mib": 1024**2,
    "gb": 1024**3,
    "gib": 1024**3,
    "tb": 1024**4,
    "tib": 1024**4,
    "pb": 1024**5,
    "pib": 1024**5,
}


def _clean_text(value: str, limit: int = 300) -> str:
    cleaned = CTRL_CHARS_RE.sub(" ", value or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:limit]


def _parse_size_bytes(raw: str) -> int | None:
    m = SIZE_RE.match((raw or "").strip())
    if not m:
        return None
    try:
        num = float(m.group(1).replace(",", "."))
    except ValueError:
        return None
    mult = _SIZE_UNITS.get(m.group(2).lower())
    if not mult or num < 0:
        return None
    return int(round(num * mult))


def _is_fuckingfast_domain(netloc: str) -> bool:
    host = netloc.split(":", 1)[0].lower()
    return any(host == d or host.endswith("." + d) for d in BASE_DOMAINS)


def _is_direct_host_or_path(host: str, path: str) -> bool:
    host_l = host.lower()
    path_l = path.lower()
    if host_l.startswith(("dl.", "ts.")):
        return True
    if path_l.startswith(("/dl/", "/d/")):
        return True
    return False


def _to_direct_url(candidate: str | None, base_url: str = "https://fuckingfast.net/") -> str | None:
    if not candidate:
        return None
    raw = html_lib.unescape(candidate).replace("\\/", "/").strip().rstrip(".,;)")
    if not raw or raw.startswith(("#", "javascript:")):
        return None
    try:
        resolved = urllib.parse.urljoin(base_url, raw)
        parsed = urllib.parse.urlparse(resolved)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower()
    if not _is_fuckingfast_domain(host):
        return None
    if _is_direct_host_or_path(host, parsed.path):
        # Rejeita caracteres de controle para evitar injeção de linha em .txt
        if CTRL_CHARS_RE.search(resolved) or any(ch.isspace() for ch in resolved):
            return None
        return resolved
    return None


def _is_ignored_hx_endpoint(endpoint: str, hx_target: str | None) -> bool:
    """Ignora botões que não são de download (ex.: /preview, /notfound)."""
    target_l = (hx_target or "").lower()
    if target_l == "#preview" or "preview" in target_l:
        return True
    try:
        path_l = urllib.parse.urlparse(endpoint).path.lower()
    except ValueError:
        path_l = endpoint.lower()
    return (
        "/notfound" in path_l
        or path_l.endswith("/preview")
        or "/preview/" in path_l
        or "/report" in path_l
    )


def _hx_priority(endpoint: str, is_primary_btn: bool) -> int | None:
    """Menor número = maior prioridade. None = não é endpoint de download."""
    try:
        parsed = urllib.parse.urlparse(endpoint)
    except ValueError:
        return None
    path_l = parsed.path.rstrip("/").lower()
    query_l = parsed.query.lower()

    if path_l.endswith("/download"):
        is_alt = "alt=true" in query_l or "alt=1" in query_l
        if is_alt:
            return 3
        return 1 if is_primary_btn else 2
    if path_l.endswith("/go"):
        return 2
    if is_primary_btn:
        return 4
    return None


def _filename_from_fragment(url: str, fallback: str = "") -> str:
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return _clean_text(fallback)
    if parsed.fragment:
        raw = parsed.fragment
        try:
            raw = urllib.parse.unquote(raw)
        except Exception:
            pass
        cleaned = _clean_text(raw)
        if cleaned:
            return cleaned
    return _clean_text(fallback)


def parse_fuckingfast_url(url: str) -> tuple[str, str, str]:
    """Identifica o tipo de URL do FuckingFast.

    Retorna `(kind, value, filename)` onde kind é:
      - `'direct'`: já é link `ts.fuckingfast.*`, `dl.fuckingfast.*`, `/dl/...` ou `/d/...`
      - `'file'`: ID da parte (ex.: `m7xpfxwzxy7k`)
      - `'unknown'`: URL não reconhecida
    """
    raw = url.strip()
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return "unknown", "", ""

    if not _is_fuckingfast_domain(parsed.netloc):
        return "unknown", "", ""

    host = (parsed.hostname or "").lower()
    path = parsed.path or "/"

    if _is_direct_host_or_path(host, path):
        direct = _to_direct_url(raw, raw)
        if direct:
            fname = _filename_from_fragment(raw, urllib.parse.unquote(path.rsplit("/", 1)[-1]))
            return "direct", direct, fname

    m = PART_PATH_RE.match(path)
    if m:
        file_id = m.group(1)
        fname = _filename_from_fragment(raw, file_id)
        return "file", file_id, fname

    return "unknown", "", ""


class _FuckingFastPageParser(HTMLParser):
    """Extrai candidatos HTMX ordenados por prioridade, nome, tamanho e Turnstile."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.in_title = False
        self.title_parts: list[str] = []
        self.in_filename = False
        self.filename_parts: list[str] = []
        self.in_size = False
        self.size_parts: list[str] = []

        # (priority, method, endpoint, hx_target, hx_trigger, hx_vals)
        self.hx_candidates: list[tuple[int, str, str, str | None, str | None, dict[str, str]]] = []
        self._seen_endpoints: set[tuple[str, str]] = set()
        self.direct_href: str | None = None
        self.has_download_button = False
        self.has_turnstile = False
        self.has_form_action: str | None = None
        self.hidden_inputs: dict[str, str] = {}

    def _add_candidate(
        self,
        priority: int,
        method: str,
        endpoint: str,
        hx_target: str | None = None,
        hx_trigger: str | None = None,
        hx_vals: dict[str, str] | None = None,
    ) -> None:
        clean_ep = html_lib.unescape(endpoint).replace("\\/", "/").strip()
        if not clean_ep:
            return
        key = (method.upper(), clean_ep)
        if key in self._seen_endpoints:
            return
        self._seen_endpoints.add(key)
        self.hx_candidates.append(
            (priority, method.upper(), clean_ep, hx_target, hx_trigger, dict(hx_vals or {}))
        )

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        cls = attr_map.get("class", "").lower()
        src = attr_map.get("src", "").lower()

        if tag_l == "title":
            self.in_title = True
        elif tag_l == "p" and "file-name" in cls:
            self.in_filename = True
        elif tag_l == "span" and "size" in cls.split():
            self.in_size = True

        if "cf-turnstile" in cls or "challenges.cloudflare.com/turnstile" in src:
            self.has_turnstile = True

        if tag_l == "form":
            act = attr_map.get("action", "").strip()
            if act and not _is_ignored_hx_endpoint(act, None):
                act_path = urllib.parse.urlparse(act).path.rstrip("/").lower()
                if act_path.endswith(("/go", "/download")) or "/f/" in act_path:
                    self.has_form_action = act
            hx_post = attr_map.get("hx-post", "").strip()
            hx_get = attr_map.get("hx-get", "").strip()
            hx_target = attr_map.get("hx-target") or None
            if hx_post and not _is_ignored_hx_endpoint(hx_post, hx_target):
                prio = _hx_priority(hx_post, is_primary_btn=False)
                if prio is not None:
                    self._add_candidate(prio, "POST", hx_post, hx_target)
            elif hx_get and not _is_ignored_hx_endpoint(hx_get, hx_target):
                prio = _hx_priority(hx_get, is_primary_btn=False)
                if prio is not None:
                    self._add_candidate(prio, "GET", hx_get, hx_target)

        if tag_l == "input":
            inp_type = attr_map.get("type", "").lower()
            name = attr_map.get("name", "").strip()
            if inp_type == "hidden" and name:
                self.hidden_inputs[name] = attr_map.get("value", "")

        if tag_l in ("a", "button"):
            hx_post = attr_map.get("hx-post", "").strip()
            hx_get = attr_map.get("hx-get", "").strip()
            hx_target = attr_map.get("hx-target") or None
            hx_trigger = attr_map.get("id") or None
            href = attr_map.get("href", "").strip()
            is_primary_btn = "download-btn" in cls
            is_dl_btn = is_primary_btn or "link-button" in cls or "gay-button" in cls
            hx_vals = self._parse_hx_vals(attr_map.get("hx-vals", ""))

            if hx_get and not _is_ignored_hx_endpoint(hx_get, hx_target):
                prio = _hx_priority(hx_get, is_primary_btn=is_primary_btn)
                if prio is not None:
                    self._add_candidate(prio, "GET", hx_get, hx_target, hx_trigger, hx_vals)
                    self.has_download_button = True
            elif hx_post and not _is_ignored_hx_endpoint(hx_post, hx_target):
                prio = _hx_priority(hx_post, is_primary_btn=is_primary_btn)
                if prio is not None:
                    self._add_candidate(prio, "POST", hx_post, hx_target, hx_trigger, hx_vals)
                    self.has_download_button = True
            elif is_dl_btn:
                # Botão visual sem hx-get/hx-post (pode conter onclick copyDownloadLink ou href direto)
                onclick = attr_map.get("onclick", "")
                if "copydownloadlink" in onclick.lower():
                    m_copy = COPY_LINK_RE.search(onclick)
                    if m_copy:
                        ep = m_copy.group(1).replace("\\/", "/")
                        if not _is_ignored_hx_endpoint(ep, None):
                            prio = _hx_priority(ep, is_primary_btn=False) or 4
                            self._add_candidate(prio, "GET", ep, None, hx_trigger)
                            self.has_download_button = True
                elif not _is_ignored_hx_endpoint("", hx_target):
                    self.has_download_button = True

            if href and not self.direct_href:
                maybe_dl = _to_direct_url(href)
                if maybe_dl:
                    self.direct_href = maybe_dl
                    self.has_download_button = True

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l == "title":
            self.in_title = False
        elif tag_l == "p" and self.in_filename:
            self.in_filename = False
        elif tag_l == "span" and self.in_size:
            self.in_size = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)
        if self.in_filename:
            self.filename_parts.append(data)
        if self.in_size:
            self.size_parts.append(data)

    @staticmethod
    def _parse_hx_vals(raw: str) -> dict[str, str]:
        raw = raw.strip()
        if not raw or raw.startswith("js:"):
            return {}
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return {str(k): str(v) for k, v in obj.items()}
        except (ValueError, TypeError):
            pass
        return {}

    @property
    def title(self) -> str:
        return _clean_text("".join(self.title_parts))

    @property
    def file_name(self) -> str:
        return _clean_text("".join(self.filename_parts))

    @property
    def size_bytes(self) -> int | None:
        return _parse_size_bytes("".join(self.size_parts))

    @property
    def ordered_hx_candidates(self) -> list[tuple[int, str, str, str | None, str | None, dict[str, str]]]:
        return sorted(self.hx_candidates, key=lambda c: c[0])


def extract_from_fuckingfast_html(html: str, page_url: str) -> tuple[str | None, str | None, _FuckingFastPageParser]:
    """Tenta extrair (direct_url, method, parsed_page) diretamente do HTML."""
    parser = _FuckingFastPageParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        pass

    # 1) <a href="https://(dl|ts).fuckingfast...">
    if parser.direct_href:
        return parser.direct_href, "a.href", parser

    # 2) Layout legado: window.open("https://dl.fuckingfast...")
    for m in WINDOW_OPEN_RE.finditer(html):
        direct = _to_direct_url(m.group(1), page_url)
        if direct:
            return direct, "window.open", parser

    # 3) URL direta crua ou escapada em JSON/JS
    for m in STRICT_DL_RE.finditer(html):
        direct = _to_direct_url(m.group(0), page_url)
        if direct:
            return direct, "regex", parser

    for m in ESCAPED_DL_RE.finditer(html):
        direct = _to_direct_url(m.group(0).replace("\\/", "/"), page_url)
        if direct:
            return direct, "regex-json", parser

    return None, None, parser


def extract_direct_from_htmx_response(resp: HttpResponse, base_url: str) -> tuple[str | None, str | None]:
    """Extrai o link direto de HX-Redirect, HX-Location, Location ou corpo."""
    for hdr_name in ("hx-redirect", "hx-location", "location"):
        raw = resp.headers.get(hdr_name, "").strip()
        if not raw:
            continue
        candidate = raw
        if hdr_name == "hx-location" and raw.startswith("{"):
            try:
                obj: dict[str, Any] = json.loads(raw)
                candidate = str(obj.get("path") or obj.get("url") or "")
            except ValueError:
                candidate = raw
        direct = _to_direct_url(candidate, base_url)
        if direct:
            return direct, hdr_name

    body = resp.text()
    for m in WINDOW_OPEN_RE.finditer(body):
        direct = _to_direct_url(m.group(1), base_url)
        if direct:
            return direct, "htmx-window.open"

    for m in STRICT_DL_RE.finditer(body):
        direct = _to_direct_url(m.group(0), base_url)
        if direct:
            return direct, "htmx-body"

    for m in ESCAPED_DL_RE.finditer(body):
        direct = _to_direct_url(m.group(0).replace("\\/", "/"), base_url)
        if direct:
            return direct, "htmx-body-json"

    return None, None


def detect_cf_challenge(status: int, headers: dict[str, str], html: str) -> str | None:
    low = html.lower()
    if headers.get("cf-mitigated", "").lower() == "challenge":
        return "Cloudflare Managed Challenge"
    if status in (403, 503) and (
        "just a moment..." in low
        or "cf_chl_opt" in low
        or "_cf_chl_tk" in low
        or "challenges.cloudflare.com" in low
    ):
        return "Cloudflare Challenge"
    if "cf-browser-verification" in low:
        return "Cloudflare Verification"
    return None


def parse_retry_after_seconds(header: str) -> int | None:
    raw = (header or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return max(1, min(900, int(raw)))
    try:
        dt = parsedate_to_datetime(raw)
        diff = int(dt.timestamp() - time.time())
        return max(1, min(900, diff)) if diff > 0 else None
    except Exception:
        return None


class FuckingFastResolver(BaseHostResolver):
    meta = HostMeta(
        host_id="fuckingfast",
        name="FuckingFast",
        domains=("fuckingfast.net", "fuckingfast.co"),
        implemented=True,
        supports_folders=False,
        supports_metadata=True,
        description=(
            "Converte links do fuckingfast.net (e do domínio legado fuckingfast.co) "
            "para links diretos ts.fuckingfast.* / dl.fuckingfast.* em texto via HTMX "
            "(GET /<id>/download?t=… ou legado POST /f/<id>/go → HX-Redirect), sem iniciar downloads."
        ),
        examples=(
            "https://fuckingfast.net/<id>#arquivo.part01.rar",
            "https://fuckingfast.co/<id>#arquivo.part01.rar",
        ),
        notes=(
            "Ignora botões de /preview e captura o cabeçalho HX-Redirect sem baixar o arquivo. "
            "Se o Cloudflare Turnstile (CAPTCHA) exigir verificação manual em algum link, "
            "o app avisa claramente (Cloudflare) para abrir no navegador."
        ),
    )

    def matches(self, url: str) -> bool:
        try:
            parsed = urllib.parse.urlparse(url.strip())
        except ValueError:
            return False
        return _is_fuckingfast_domain(parsed.netloc)

    def resolve(
        self,
        url: str,
        settings: AppSettings,
        cancel_event: threading.Event | None = None,
    ) -> list[ConversionResult]:
        kind, value, filename = parse_fuckingfast_url(url)

        if kind == "direct":
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.ALREADY_DIRECT,
                    direct_url=value,
                    filename=filename,
                    method="direct-passthrough",
                    message="O link informado já é um link direto do FuckingFast.",
                )
            ]

        if kind != "file":
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.INVALID_URL,
                    message=(
                        "Formato de URL do FuckingFast não reconhecido. "
                        "Use https://fuckingfast.net/<id>#nome_do_arquivo."
                    ),
                )
            ]

        session = HttpSession(settings)
        parsed = urllib.parse.urlparse(url.strip())
        host = (parsed.hostname or "fuckingfast.net").lower()
        if host.startswith("www."):
            host = host[4:]
        page_url = f"https://{host}/{value}"

        resp, redirect_direct, net_err = self._safe_get_page(session, page_url, cancel_event)
        if redirect_direct:
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.SUCCESS,
                    direct_url=redirect_direct,
                    filename=filename,
                    method="redirect-location",
                    message="Link direto obtido via cabeçalho Location.",
                )
            ]
        if resp is None:
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.ERROR,
                    filename=filename,
                    message=net_err or "Erro de rede ao acessar página do FuckingFast.",
                )
            ]

        effective_url = resp.url or page_url
        eff_parsed = urllib.parse.urlparse(effective_url)
        origin = f"{eff_parsed.scheme or 'https'}://{eff_parsed.netloc or host}"
        html_body = resp.text()

        # 1) Rate limit HTTP 429
        if resp.status == 429:
            retry_s = parse_retry_after_seconds(resp.headers.get("retry-after", ""))
            wait_txt = f" Tente novamente em ~{retry_s}s." if retry_s else ""
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.RATE_LIMITED,
                    filename=filename,
                    message=f"FuckingFast limitou as requisições (HTTP 429).{wait_txt}",
                    retry_after=retry_s,
                )
            ]

        # 2) Cloudflare Managed Challenge na landing page
        challenge = detect_cf_challenge(resp.status, resp.headers, html_body)
        if challenge:
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.BLOCKED,
                    filename=filename,
                    message=(
                        f"{challenge} exigiu verificação nesta conexão. "
                        "Clique com o botão direito → Abrir página original no navegador."
                    ),
                )
            ]

        # 3) Extração direta do HTML (layout clássico / window.open / regex)
        direct_url, method, parsed_page = extract_from_fuckingfast_html(html_body, effective_url)
        resolved_name = filename if "#" in url else (parsed_page.file_name or parsed_page.title or filename)
        size_bytes = parsed_page.size_bytes
        if direct_url:
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.SUCCESS,
                    direct_url=direct_url,
                    filename=resolved_name,
                    size_bytes=size_bytes,
                    method=method or "html",
                    message="Link direto obtido com sucesso.",
                )
            ]

        candidates = parsed_page.ordered_hx_candidates
        # Fallback para copyDownloadLink(...) no HTML bruto se o parser não capturou
        if not candidates:
            for m_copy in COPY_LINK_RE.finditer(html_body):
                ep = m_copy.group(1).replace("\\/", "/")
                if not _is_ignored_hx_endpoint(ep, None):
                    prio = _hx_priority(ep, is_primary_btn=False) or 4
                    candidates.append((prio, "GET", ep, None, None, {}))

        # 4) Checagem de arquivo removido / 404 / rate limit textual
        sample_text = re.sub(r"<[^>]+>", " ", html_lib.unescape(html_body[:4000]))
        sample_text = _clean_text(f"{parsed_page.title} {sample_text}", limit=500).lower()
        if not candidates and not parsed_page.has_form_action:
            if "rate limit" in sample_text or "too many requests" in sample_text:
                return [
                    ConversionResult(
                        input_url=url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=ConversionStatus.RATE_LIMITED,
                        filename=resolved_name,
                        size_bytes=size_bytes,
                        message="FuckingFast limitou as requisições temporariamente (rate limit).",
                    )
                ]
            if (
                resp.status == 404
                or "/notfound" in html_body.lower()
                or any(
                    kw in sample_text
                    for kw in (
                        "not found",
                        "file deleted",
                        "file removed",
                        "deleted files",
                        "404",
                    )
                )
            ):
                return [
                    ConversionResult(
                        input_url=url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=ConversionStatus.NOT_FOUND,
                        filename=resolved_name,
                        message="Arquivo não encontrado ou removido do FuckingFast.",
                    )
                ]
            if parsed_page.has_turnstile:
                return [
                    ConversionResult(
                        input_url=url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=ConversionStatus.BLOCKED,
                        filename=resolved_name,
                        size_bytes=size_bytes,
                        message=(
                            "Cloudflare Turnstile (CAPTCHA) detectado na página. "
                            "Abra a página original no navegador para resolver manualmente."
                        ),
                    )
                ]
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.ERROR,
                    filename=resolved_name,
                    size_bytes=size_bytes,
                    message=f"Botão de download não encontrado na página (HTTP {resp.status}).",
                )
            ]

        if not candidates and parsed_page.has_form_action:
            candidates = [(2, "POST", parsed_page.has_form_action, None, None, {})]

        # 5) Executa os candidatos HTMX em ordem de prioridade (GET /<id>/download -> POST /f/<id>/go -> alt=true)
        last_error: ConversionResult | None = None
        for _prio, hx_method, endpoint_rel, hx_target, hx_trigger, hx_vals in candidates:
            endpoint_url = urllib.parse.urljoin(effective_url, endpoint_rel)
            hx_headers = {
                "Accept": "*/*",
                "HX-Request": "true",
                "HX-Current-URL": effective_url,
                "Referer": effective_url,
                "Sec-Fetch-Dest": "empty",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Site": "same-origin",
            }
            if hx_method == "POST":
                hx_headers["Origin"] = origin
            if hx_target:
                hx_headers["HX-Target"] = hx_target
            if hx_trigger:
                hx_headers["HX-Trigger"] = hx_trigger

            form_data: dict[str, str] = {}
            if hx_method == "POST":
                form_data.update(parsed_page.hidden_inputs)
                form_data.update(hx_vals)

            try:
                go_resp = session.request(
                    endpoint_url,
                    method=hx_method,
                    data=form_data if hx_method == "POST" else None,
                    headers=hx_headers,
                    cancel_event=cancel_event,
                    follow_redirects=False,
                )
            except ResolveCancelled:
                raise
            except Exception as exc:
                last_error = ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.ERROR,
                    filename=resolved_name,
                    size_bytes=size_bytes,
                    message=f"Erro ao consultar {endpoint_rel}: {type(exc).__name__}: {exc}",
                )
                continue

            direct_url, method = extract_direct_from_htmx_response(go_resp, effective_url)
            if direct_url:
                return [
                    ConversionResult(
                        input_url=url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=ConversionStatus.SUCCESS,
                        direct_url=direct_url,
                        filename=resolved_name,
                        size_bytes=size_bytes,
                        method=f"htmx ({method})",
                        message="Link direto obtido com sucesso via HTMX.",
                    )
                ]

            go_text = go_resp.text()
            go_low = go_text.lower()
            if go_resp.status == 429:
                retry_s = parse_retry_after_seconds(go_resp.headers.get("retry-after", ""))
                wait_txt = f" Tente novamente em ~{retry_s}s." if retry_s else ""
                return [
                    ConversionResult(
                        input_url=url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=ConversionStatus.RATE_LIMITED,
                        filename=resolved_name,
                        size_bytes=size_bytes,
                        message=f"FuckingFast limitou as requisições em {endpoint_rel} (HTTP 429).{wait_txt}",
                        retry_after=retry_s,
                    )
                ]
            if (
                detect_cf_challenge(go_resp.status, go_resp.headers, go_text)
                or (
                    go_resp.status == 403
                    and (parsed_page.has_turnstile or "captcha" in go_low or "turnstile" in go_low)
                )
            ):
                return [
                    ConversionResult(
                        input_url=url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=ConversionStatus.BLOCKED,
                        filename=resolved_name,
                        size_bytes=size_bytes,
                        message=(
                            "O FuckingFast exigiu Cloudflare Turnstile (CAPTCHA) em "
                            f"{endpoint_rel}. Abra a página original no navegador para resolver manualmente."
                        ),
                    )
                ]
            if go_resp.status == 404:
                last_error = ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.NOT_FOUND,
                    filename=resolved_name,
                    message=f"Arquivo não encontrado ou removido (HTTP 404 em {endpoint_rel}).",
                )
                continue

            snippet = _clean_text(html_lib.unescape(re.sub(r"<[^>]+>", " ", go_text)), limit=120)
            extra = f" ({snippet})" if snippet else ""
            last_error = ConversionResult(
                input_url=url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.ERROR,
                filename=resolved_name,
                size_bytes=size_bytes,
                message=f"Resposta sem link direto em {endpoint_rel} (HTTP {go_resp.status}){extra}.",
            )

        assert last_error is not None
        return [last_error]

    def _safe_get_page(
        self,
        session: HttpSession,
        page_url: str,
        cancel_event: threading.Event | None,
    ) -> tuple[HttpResponse | None, str | None, str]:
        """Faz GET seguindo até 5 redirects de página, mas para se apontar para dl.* / ts.*."""
        current = page_url
        for _ in range(5):
            try:
                resp = session.request(
                    current,
                    headers={
                        "Referer": f"https://{urllib.parse.urlparse(current).netloc}/",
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
                return None, None, f"Erro de rede ao acessar página: {type(exc).__name__}: {exc}"

            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location", "").strip()
                if not loc:
                    return resp, None, ""
                direct = _to_direct_url(loc, current)
                if direct:
                    return None, direct, ""
                nxt = urllib.parse.urljoin(current, loc)
                if not _is_fuckingfast_domain(urllib.parse.urlparse(nxt).netloc):
                    return resp, None, ""
                current = nxt
                continue

            return resp, None, ""

        return None, None, "Muitos redirecionamentos ao acessar a página."
