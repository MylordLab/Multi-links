"""Resolvedor MegaUp.net: extrai metadados e o handoff download.megaup.net."""
from __future__ import annotations

import html
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import urllib.parse

from multi_links.hosts.base import BaseHostResolver, HttpSession
from multi_links.hosts.megaup_browser import resolve_app
from multi_links.models import AppSettings, ConversionResult, ConversionStatus, HostMeta

PAGE_RE = re.compile(r"^/([A-Za-z0-9_-]{3,80})(?:/([^?#]+))?/?$")
DOWNLOAD_RE = re.compile(r"https://download\.megaup\.net/\?url=[^\"'<>\s]+", re.I)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)\s*-\s*MegaUp\s*</title>", re.I | re.S)
H2_RE = re.compile(r"<h2[^>]*>(.*?)</h2>", re.I | re.S)
DESC_RE = re.compile(r'<meta[^>]+name=["\']description["\'][^>]+content=["\']Download file\s*-\s*(.*?)["\']', re.I | re.S)
SIZE_RE = re.compile(r"\(([0-9]+(?:\.[0-9]+)?)\s*(B|KB|MB|GB|TB)\)", re.I)
TAG_RE = re.compile(r"<[^>]+>")
JS_ARRAY_RE = re.compile(r"(?:const|var|let)\s+_0x[a-f0-9]+\s*=\s*\[(.*?)\];", re.I | re.S)
JS_STRING_RE = re.compile(r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"")


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(TAG_RE.sub(" ", s or ""))).strip()


def _size_bytes(text: str) -> int | None:
    m = SIZE_RE.search(text or "")
    if not m:
        return None
    power = {"B": 0, "KB": 1, "MB": 2, "GB": 3, "TB": 4}[m.group(2).upper()]
    return int(float(m.group(1)) * (1024 ** power))


def _parse_page(url: str) -> tuple[str, str] | None:
    try:
        p = urllib.parse.urlparse(url.strip())
    except ValueError:
        return None
    host = (p.hostname or "").lower()
    if host not in ("megaup.net", "www.megaup.net"):
        return None
    m = PAGE_RE.match(p.path)
    return (m.group(1), urllib.parse.unquote(m.group(2) or "")) if m else None


def _js_unescape(value: str) -> str:
    value = re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), value)
    value = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), value)
    return value.replace(r"\/", "/").replace(r"\'", "'").replace(r'\"', '"').replace(r"\\", "\\")


def parse_stage2_html(page: str) -> str:
    """Extrai somente a URL final com download_token de arrays JS ofuscados."""
    for array in JS_ARRAY_RE.findall(page):
        for literal in JS_STRING_RE.findall(array):
            candidate = html.unescape(_js_unescape(literal[1:-1])).strip()
            try:
                parsed = urllib.parse.urlparse(candidate)
                query = urllib.parse.parse_qs(parsed.query)
            except ValueError:
                continue
            if parsed.scheme == "https" and parsed.hostname and parsed.hostname != "download.megaup.net" and query.get("download_token"):
                return candidate
    return ""


def _find_headless_browser() -> str:
    candidates = [shutil.which(x) for x in ("chrome", "google-chrome", "chromium", "chromium-browser", "msedge")]
    if os.name == "nt":
        roots = [os.environ.get("PROGRAMFILES", ""), os.environ.get("PROGRAMFILES(X86)", ""), os.environ.get("LOCALAPPDATA", "")]
        for root in filter(None, roots):
            candidates.extend([
                str(Path(root) / "Google/Chrome/Application/chrome.exe"),
                str(Path(root) / "Microsoft/Edge/Application/msedge.exe"),
            ])
    return next((str(p) for p in candidates if p and Path(p).is_file()), "")


def _headless_stage2(url: str, timeout: int = 35) -> str:
    """Renderiza a etapa 2 em Chrome/Edge headless; nenhuma janela é mostrada."""
    browser = _find_headless_browser()
    if not browser:
        return ""
    with tempfile.TemporaryDirectory(prefix="multi-links-megaup-") as profile:
        command = [
            browser, "--headless=new", "--disable-gpu", "--no-first-run",
            "--no-default-browser-check", "--disable-extensions", "--disable-background-networking",
            "--disable-component-update", "--disable-sync", "--mute-audio",
            f"--user-data-dir={profile}", "--virtual-time-budget=20000", "--dump-dom", url,
        ]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            done = subprocess.run(command, capture_output=True, timeout=timeout, creationflags=flags, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return ""
    return done.stdout.decode("utf-8", errors="replace")[: 2 * 1024 * 1024]


def parse_rendered_stage2(page: str) -> str:
    final = parse_stage2_html(page)
    if final:
        return final
    # O CDP acrescenta location.href ao snapshot; valide download_token e HTTPS.
    for raw in re.findall(r"https://[^\"'<>\s]+", html.unescape(page)):
        candidate = raw.replace(r"\/", "/")
        try:
            p = urllib.parse.urlparse(candidate)
            if p.hostname and p.hostname != "download.megaup.net" and urllib.parse.parse_qs(p.query).get("download_token"):
                return candidate
        except ValueError:
            pass
    return ""


def parse_megaup_html(page: str, fallback_name: str = "") -> tuple[str, int | None, str]:
    name = ""
    for rx in (TITLE_RE, H2_RE, DESC_RE):
        m = rx.search(page)
        if m:
            name = _clean(m.group(1))
            if name:
                break
    name = name or fallback_name
    size = _size_bytes(page)
    m = DOWNLOAD_RE.search(html.unescape(page))
    direct = html.unescape(m.group(0)) if m else ""
    return name, size, direct


class MegaUpResolver(BaseHostResolver):
    meta = HostMeta(
        host_id="megaup", name="MegaUp", domains=("megaup.net", "download.megaup.net"),
        implemented=True, supports_metadata=True,
        description="Extrai nome, tamanho e URL download.megaup.net do timer da página.",
        examples=("https://megaup.net/1HKpp/PK_LA",),
    )

    def matches(self, url: str) -> bool:
        try:
            p = urllib.parse.urlparse(url.strip())
            host = (p.hostname or "").lower()
        except ValueError:
            return False
        return _parse_page(url) is not None or (host == "download.megaup.net" and bool(p.query))

    def resolve(self, url: str, settings: AppSettings, cancel_event: threading.Event | None = None) -> list[ConversionResult]:
        try:
            p = urllib.parse.urlparse(url.strip())
        except ValueError:
            p = urllib.parse.ParseResult("", "", "", "", "", "")
        stage2_input = (p.hostname or "").lower() == "download.megaup.net" and bool(p.query)
        parsed = _parse_page(url)
        if not parsed and not stage2_input:
            return [ConversionResult(input_url=url, host_id="megaup", host_name="MegaUp", status=ConversionStatus.INVALID_URL, message="URL MegaUp inválida.")]
        session = HttpSession(settings)
        name = size = None
        handoff = url if stage2_input else ""
        if not stage2_input:
            _code, fallback = parsed
            resp = session.request(url, headers={"Referer": "https://megaup.net/"}, cancel_event=cancel_event)
            if resp.status == 404:
                return [ConversionResult(input_url=url, host_id="megaup", host_name="MegaUp", status=ConversionStatus.NOT_FOUND, message="Arquivo não encontrado.")]
            if resp.status in (403, 429, 503):
                return [ConversionResult(input_url=url, host_id="megaup", host_name="MegaUp", status=ConversionStatus.BLOCKED if resp.status != 429 else ConversionStatus.RATE_LIMITED, message=f"MegaUp bloqueou a consulta (HTTP {resp.status}).")]
            page_html = resp.text()
            name, size, handoff = parse_megaup_html(page_html, fallback)
            if not handoff:
                return [ConversionResult(input_url=url, host_id="megaup", host_name="MegaUp", status=ConversionStatus.ERROR, filename=name, size_bytes=size, message="Dados de download não foram encontrados na página.")]

        # O handoff é uma segunda página HTML, não a URL direta. Busca no máximo
        # 2 MiB, sem seguir redirects, e extrai a URL com download_token do array JS.
        stage2 = session.request(handoff, headers={"Referer": "https://megaup.net/"}, cancel_event=cancel_event, follow_redirects=False, max_body_bytes=2 * 1024 * 1024)
        final = ""
        method = "stage2_js_array"
        if stage2.status in (301, 302, 303, 307, 308):
            candidate = urllib.parse.urljoin(handoff, stage2.headers.get("location", ""))
            q = urllib.parse.parse_qs(urllib.parse.urlparse(candidate).query)
            if urllib.parse.urlparse(candidate).scheme == "https" and q.get("download_token"):
                final, method = candidate, "stage2_redirect"
        elif stage2.status == 200:
            final = parse_stage2_html(stage2.text())
        if not final:
            # Fallback Elxss: abre Chrome/Edge VISÍVEL em modo App, espera o
            # Cloudflare e clica #btndownload assim que o botão ficar habilitado.
            browser = _find_headless_browser()
            if browser:
                final = resolve_app(browser, handoff, parse_rendered_stage2, 60)
                if final:
                    method = "visible_app_cdp_elxss"
        if not final:
            status = ConversionStatus.BLOCKED if stage2.status in (403, 503) else ConversionStatus.ERROR
            browser_note = "" if _find_headless_browser() else " Chrome ou Edge não foi encontrado."
            return [ConversionResult(input_url=url, host_id="megaup", host_name="MegaUp", status=status, filename=name or "", size_bytes=size, message="MegaUp bloqueou a etapa final; o modo App visível não obteve o download_token." + browser_note)]
        return [ConversionResult(input_url=url, host_id="megaup", host_name="MegaUp", status=ConversionStatus.SUCCESS, direct_url=final, filename=name or "", size_bytes=size, method=method)]
