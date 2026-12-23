"""Resolvedor para Gofile (https://gofile.io/d/<contentId>).

Fluxo em modo somente texto (nunca inicia downloads):
1. Link já direto (`store*.gofile.io/download/...` ou `file-*.gofile.io/download/...`)
   é reconhecido como `Já direto`.
2. Cria (e reutiliza em cache) um token de conta guest via `POST https://api.gofile.io/accounts`.
3. Gera o cabeçalho dinâmico `X-Website-Token`:
   `sha256(f"{user_agent}::{language}::{account_token}::{floor(epoch/14400)}::{salt}")`
   (o salt padrão é o público atual; pode ser sobrescrito via env `GOFILE_WT_SALT`).
4. Consulta `GET https://api.gofile.io/contents/<contentId>?page=...&pageSize=1000`
   com `Authorization: Bearer <token>`, `X-Website-Token` e `X-BL: en-US`.
5. Expande pastas públicas recursivamente (quando `expand_folders` está ativo),
   retornando todos os links diretos e metadados (`name`, `size`, `mimetype`, data, `md5`).
6. Observação transparente: links `file-*.gofile.io/download/web/...` exigem o cookie
   `accountToken=<token>` no downloader externo (`curl`/`aria2c`/`IDM`). O token guest
   usado é informado na coluna Mensagem (aba Detalhes) e no JSON exportado.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from typing import Any

from multi_links.hosts.base import BaseHostResolver, HttpSession, ResolveCancelled
from multi_links.models import (
    AppSettings,
    ConversionResult,
    ConversionStatus,
    FileInfo,
    HostMeta,
)

GOFILE_DOMAIN = "gofile.io"
API_BASE = "https://api.gofile.io"
DEFAULT_WT_SALT = "12af056dacea0b"
DEFAULT_LANG = "en-US"
WT_WINDOW_SECONDS = 14400  # 4 horas
MAX_FOLDER_DEPTH = 6
MAX_PAGES_PER_FOLDER = 50

CONTENT_PATH_RE = re.compile(r"^/d/([A-Za-z0-9_-]{4,40})/?$")
DIRECT_SUBDOMAIN_RE = re.compile(r"^(?:store[a-z0-9-]*|file-[a-z0-9-]+|cold[a-z0-9-]*)\.gofile\.io$", re.I)
CTRL_CHARS_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2066-\u2069\ufeff]"
)

# Cache simples em memória do token guest (por User-Agent) para evitar criar 1 conta por link
_TOKEN_CACHE_LOCK = threading.Lock()
_CACHED_GUEST_TOKEN: dict[str, tuple[str, float]] = {}
_TOKEN_TTL_SECONDS = 3600.0


def _clean_text(value: str, limit: int = 300) -> str:
    cleaned = CTRL_CHARS_RE.sub(" ", value or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:limit]


def _is_gofile_domain(netloc: str) -> bool:
    host = netloc.split(":", 1)[0].lower()
    return host == GOFILE_DOMAIN or host.endswith("." + GOFILE_DOMAIN)


def _format_utc_ts(ts: Any) -> str:
    try:
        val = int(ts)
        if val <= 0:
            return ""
        return datetime.fromtimestamp(val, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return ""


def get_wt_salt() -> str:
    return os.getenv("GOFILE_WT_SALT", "").strip() or DEFAULT_WT_SALT


def generate_website_token(
    user_agent: str,
    account_token: str,
    language: str = DEFAULT_LANG,
    timestamp: float | None = None,
    salt: str | None = None,
) -> str:
    """Calcula o X-Website-Token dinâmico exigido pela API do Gofile."""
    now = time.time() if timestamp is None else timestamp
    time_slot = int(now) // WT_WINDOW_SECONDS
    active_salt = salt if salt is not None else get_wt_salt()
    raw = f"{user_agent}::{language}::{account_token}::{time_slot}::{active_salt}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def parse_gofile_url(url: str) -> tuple[str, str, str]:
    """Identifica o tipo de URL do Gofile.

    Retorna `(kind, value, password_plain)` onde kind é:
      - `'direct'`: link direto `file-*.gofile.io/download/...` ou `store*.gofile.io/download/...`
      - `'content'`: `contentId` de `/d/<contentId>`
      - `'unknown'`: URL não reconhecida
    """
    raw = url.strip()
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return "unknown", "", ""

    if not _is_gofile_domain(parsed.netloc):
        return "unknown", "", ""

    host = (parsed.hostname or "").lower()
    path = parsed.path or ""

    if DIRECT_SUBDOMAIN_RE.match(host) and "/download/" in path.lower():
        if CTRL_CHARS_RE.search(raw) or any(ch.isspace() for ch in raw):
            return "unknown", "", ""
        fname = _clean_text(urllib.parse.unquote(path.rsplit("/", 1)[-1]))
        return "direct", raw, fname

    m = CONTENT_PATH_RE.match(path)
    if m:
        qs = urllib.parse.parse_qs(parsed.query)
        pw = (qs.get("password") or [""])[0]
        return "content", m.group(1), pw

    return "unknown", "", ""


def clear_token_cache() -> None:
    with _TOKEN_CACHE_LOCK:
        _CACHED_GUEST_TOKEN.clear()


def _is_safe_download_url(candidate: str | None) -> str | None:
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
    if not _is_gofile_domain(parsed.netloc):
        return None
    return raw


class GofileResolver(BaseHostResolver):
    meta = HostMeta(
        host_id="gofile",
        name="Gofile",
        domains=("gofile.io",),
        implemented=True,
        supports_folders=True,
        supports_metadata=True,
        description=(
            "Converte links de arquivos e pastas públicas do Gofile (/d/<id>) via API "
            "oficial (conta guest + X-Website-Token dinâmico), exibindo apenas em texto."
        ),
        examples=("https://gofile.io/d/<contentId>",),
        notes=(
            "O Gofile exige 'Cookie: accountToken=<token>' em /download/web/ (sem cookie, redireciona 302). "
            "Use os botões 'Copiar curl'/'Copiar aria2c'/'Copiar Cookie' no Conversor ou cole seu próprio "
            "accountToken em Configurações para abrir o link no mesmo navegador."
        ),
    )

    def matches(self, url: str) -> bool:
        try:
            parsed = urllib.parse.urlparse(url.strip())
        except ValueError:
            return False
        return _is_gofile_domain(parsed.netloc)

    def resolve(
        self,
        url: str,
        settings: AppSettings,
        cancel_event: threading.Event | None = None,
    ) -> list[ConversionResult]:
        kind, value, password_plain = parse_gofile_url(url)

        if kind == "direct":
            custom_tok = (settings.gofile_account_token or "").strip()
            cookie_hdr = f"accountToken={custom_tok}" if custom_tok else ""
            msg = (
                "Link direto do Gofile (com seu accountToken configurado — abra no mesmo navegador ou use curl/aria2c)."
                if custom_tok
                else "Link direto do Gofile exige Cookie: accountToken=<token> — colar só a URL sem cookie redireciona (302)."
            )
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.ALREADY_DIRECT,
                    direct_url=value,
                    filename=password_plain,
                    method="direct-passthrough",
                    cookie_header=cookie_hdr,
                    message=msg,
                )
            ]

        if kind != "content":
            return [
                ConversionResult(
                    input_url=url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.INVALID_URL,
                    message=(
                        "Formato de URL do Gofile não reconhecido. "
                        "Use https://gofile.io/d/<contentId>."
                    ),
                )
            ]

        session = HttpSession(settings)
        ua = settings.user_agent
        password_hash = hashlib.sha256(password_plain.encode("utf-8")).hexdigest() if password_plain else None
        custom_token = (settings.gofile_account_token or "").strip()

        if custom_token:
            token = custom_token
            is_custom_token = True
        else:
            is_custom_token = False
            token, tok_err = self._get_or_create_guest_token(
                session, ua, force_refresh=False, cancel_event=cancel_event
            )
            if not token:
                return [
                    ConversionResult(
                        input_url=url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=tok_err[0] if tok_err else ConversionStatus.ERROR,
                        message=tok_err[1] if tok_err else "Não foi possível obter token guest do Gofile.",
                    )
                ]

        results, retry_token = self._collect_content(
            session=session,
            ua=ua,
            token=token,
            input_url=url,
            content_id=value,
            password_hash=password_hash,
            expand_folders=settings.expand_folders,
            cancel_event=cancel_event,
            depth=0,
            source_folder="",
            is_custom_token=is_custom_token,
        )

        # Se o token guest expirou/foi rejeitado, renova uma vez e tenta novamente
        if retry_token and not is_custom_token:
            new_token, tok_err2 = self._get_or_create_guest_token(
                session, ua, force_refresh=True, cancel_event=cancel_event
            )
            if new_token:
                results, _ = self._collect_content(
                    session=session,
                    ua=ua,
                    token=new_token,
                    input_url=url,
                    content_id=value,
                    password_hash=password_hash,
                    expand_folders=settings.expand_folders,
                    cancel_event=cancel_event,
                    depth=0,
                    source_folder="",
                    is_custom_token=False,
                )
            elif tok_err2:
                results = [
                    ConversionResult(
                        input_url=url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=tok_err2[0],
                        message=tok_err2[1],
                    )
                ]

        return results

    def _get_or_create_guest_token(
        self,
        session: HttpSession,
        user_agent: str,
        force_refresh: bool,
        cancel_event: threading.Event | None,
    ) -> tuple[str | None, tuple[ConversionStatus, str] | None]:
        now = time.time()
        if not force_refresh:
            with _TOKEN_CACHE_LOCK:
                cached = _CACHED_GUEST_TOKEN.get(user_agent)
                if cached and (now - cached[1]) < _TOKEN_TTL_SECONDS:
                    return cached[0], None

        try:
            resp = session.request(
                f"{API_BASE}/accounts",
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "Origin": "https://gofile.io",
                    "Referer": "https://gofile.io/",
                },
                cancel_event=cancel_event,
                follow_redirects=True,
            )
        except ResolveCancelled:
            raise
        except Exception as exc:
            return None, (
                ConversionStatus.ERROR,
                f"Erro de rede ao criar sessão guest no Gofile: {type(exc).__name__}: {exc}",
            )

        if resp.status == 429:
            return None, (
                ConversionStatus.RATE_LIMITED,
                "Gofile limitou criação de contas guest (HTTP 429). Aguarde alguns instantes.",
            )

        try:
            payload = json.loads(resp.text())
        except ValueError:
            return None, (
                ConversionStatus.ERROR,
                f"Resposta inválida ao criar sessão guest no Gofile (HTTP {resp.status}).",
            )

        status_str = str(payload.get("status") or "")
        if status_str == "error-rateLimit":
            return None, (
                ConversionStatus.RATE_LIMITED,
                "Gofile aplicou limite de requisições (error-rateLimit) ao criar sessão guest.",
            )
        if status_str != "ok":
            return None, (
                ConversionStatus.ERROR,
                f"Falha ao criar sessão guest no Gofile: {_clean_text(status_str or 'desconhecido', 80)}.",
            )

        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        token = str(data.get("token") or "").strip()
        if not token:
            return None, (ConversionStatus.ERROR, "API do Gofile retornou token guest vazio.")

        with _TOKEN_CACHE_LOCK:
            _CACHED_GUEST_TOKEN[user_agent] = (token, time.time())
        return token, None

    def _fetch_content_page(
        self,
        session: HttpSession,
        user_agent: str,
        token: str,
        content_id: str,
        page: int,
        password_hash: str | None,
        cancel_event: threading.Event | None,
    ) -> tuple[dict[str, Any] | None, int, str]:
        wt = generate_website_token(user_agent, token, language=DEFAULT_LANG)
        params = {
            "contentFilter": "",
            "page": str(page),
            "pageSize": "1000",
            "sortField": "name",
            "sortDirection": "1",
        }
        if password_hash:
            params["password"] = password_hash
        api_url = f"{API_BASE}/contents/{urllib.parse.quote(content_id)}?{urllib.parse.urlencode(params)}"

        resp = session.request(
            api_url,
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {token}",
                "X-Website-Token": wt,
                "X-BL": DEFAULT_LANG,
                "Origin": "https://gofile.io",
                "Referer": "https://gofile.io/",
            },
            cancel_event=cancel_event,
            follow_redirects=True,
        )
        raw_text = resp.text()
        try:
            payload = json.loads(raw_text)
        except ValueError:
            return None, resp.status, raw_text[:160]
        return payload if isinstance(payload, dict) else None, resp.status, ""

    def _collect_content(
        self,
        session: HttpSession,
        ua: str,
        token: str,
        input_url: str,
        content_id: str,
        password_hash: str | None,
        expand_folders: bool,
        cancel_event: threading.Event | None,
        depth: int,
        source_folder: str,
        is_custom_token: bool = False,
    ) -> tuple[list[ConversionResult], bool]:
        if depth > MAX_FOLDER_DEPTH:
            return [], False

        all_children: list[dict[str, Any]] = []
        root_data: dict[str, Any] | None = None

        for page in range(1, MAX_PAGES_PER_FOLDER + 1):
            try:
                payload, status_code, raw_err = self._fetch_content_page(
                    session, ua, token, content_id, page, password_hash, cancel_event
                )
            except ResolveCancelled:
                raise
            except Exception as exc:
                return [
                    ConversionResult(
                        input_url=input_url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=ConversionStatus.ERROR,
                        source_folder=source_folder,
                        message=f"Erro ao consultar API do Gofile: {type(exc).__name__}: {exc}",
                    )
                ], False

            if status_code == 429:
                return [
                    ConversionResult(
                        input_url=input_url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=ConversionStatus.RATE_LIMITED,
                        source_folder=source_folder,
                        retry_after=60,
                        message="Gofile aplicou limite de requisições (HTTP 429). Tente novamente em ~60s.",
                    )
                ], False

            if payload is None:
                return [
                    ConversionResult(
                        input_url=input_url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=ConversionStatus.ERROR,
                        source_folder=source_folder,
                        message=f"Resposta inesperada do Gofile (HTTP {status_code}): {_clean_text(raw_err, 120)}",
                    )
                ], False

            api_status = str(payload.get("status") or "")
            if api_status != "ok":
                if api_status in ("error-wrongToken", "error-notPremium"):
                    if is_custom_token:
                        return [
                            ConversionResult(
                                input_url=input_url,
                                host_id=self.meta.host_id,
                                host_name=self.meta.name,
                                status=ConversionStatus.ERROR,
                                source_folder=source_folder,
                                message=(
                                    f"Seu accountToken configurado em Configurações foi recusado pelo Gofile "
                                    f"({api_status}). Atualize-o ou deixe o campo vazio para usar sessão guest automática."
                                ),
                            )
                        ], False
                    # Tenta renovar token apenas no nível raiz
                    if depth == 0 and page == 1:
                        return [
                            ConversionResult(
                                input_url=input_url,
                                host_id=self.meta.host_id,
                                host_name=self.meta.name,
                                status=ConversionStatus.ERROR,
                                message=(
                                    f"Gofile recusou o token ({api_status}). "
                                    "Se persistir, o salt de /js/wt.obf.js pode ter mudado "
                                    "(defina GOFILE_WT_SALT)."
                                ),
                            )
                        ], True
                    return [
                        ConversionResult(
                            input_url=input_url,
                            host_id=self.meta.host_id,
                            host_name=self.meta.name,
                            status=ConversionStatus.ERROR,
                            source_folder=source_folder,
                            message=f"Gofile recusou o token ({api_status}).",
                        )
                    ], False

                if api_status == "error-notFound":
                    return [
                        ConversionResult(
                            input_url=input_url,
                            host_id=self.meta.host_id,
                            host_name=self.meta.name,
                            status=ConversionStatus.NOT_FOUND,
                            source_folder=source_folder,
                            message="Conteúdo não encontrado ou removido do Gofile.",
                        )
                    ], False

                if api_status == "error-rateLimit":
                    return [
                        ConversionResult(
                            input_url=input_url,
                            host_id=self.meta.host_id,
                            host_name=self.meta.name,
                            status=ConversionStatus.RATE_LIMITED,
                            source_folder=source_folder,
                            retry_after=60,
                            message="Gofile aplicou limite de requisições (error-rateLimit). Aguarde ~60s.",
                        )
                    ], False

                if api_status in ("error-passwordRequired", "error-passwordWrong", "error-notPublic"):
                    msg = (
                        "Conteúdo privado/não público no Gofile."
                        if api_status == "error-notPublic"
                        else "Conteúdo protegido por senha no Gofile. Adicione ?password=SUA_SENHA ou abra no navegador."
                    )
                    return [
                        ConversionResult(
                            input_url=input_url,
                            host_id=self.meta.host_id,
                            host_name=self.meta.name,
                            status=ConversionStatus.PASSWORD_REQUIRED,
                            source_folder=source_folder,
                            message=msg,
                        )
                    ], False

                return [
                    ConversionResult(
                        input_url=input_url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=ConversionStatus.ERROR,
                        source_folder=source_folder,
                        message=f"Erro da API do Gofile: {_clean_text(api_status, 100)}.",
                    )
                ], False

            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            if root_data is None:
                root_data = data

            # Checa proteção por senha no payload de sucesso parcial
            if "password" in data and data.get("passwordStatus") and data.get("passwordStatus") != "passwordOk":
                return [
                    ConversionResult(
                        input_url=input_url,
                        host_id=self.meta.host_id,
                        host_name=self.meta.name,
                        status=ConversionStatus.PASSWORD_REQUIRED,
                        filename=_clean_text(str(data.get("name") or "")),
                        source_folder=source_folder,
                        message=(
                            "Pasta/arquivo protegido por senha no Gofile. "
                            "Adicione ?password=SUA_SENHA à URL ou abra no navegador."
                        ),
                    )
                ], False

            if str(data.get("type") or "") != "folder":
                return [self._file_result(data, input_url, token, source_folder, is_custom_token)], False

            children = data.get("children")
            if isinstance(children, dict):
                all_children.extend(v for v in children.values() if isinstance(v, dict))
            elif isinstance(children, list):
                all_children.extend(v for v in children if isinstance(v, dict))

            if not data.get("hasNextPage"):
                break

        assert root_data is not None
        folder_name = _clean_text(str(root_data.get("name") or content_id))
        cur_folder = source_folder or f"https://gofile.io/d/{content_id}"

        if not expand_folders and depth == 0:
            return [
                ConversionResult(
                    input_url=input_url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.ERROR,
                    filename=folder_name,
                    message=(
                        f"Este link é uma pasta do Gofile ({len(all_children)} item(ns)). "
                        "Marque 'Pastas públicas' para extrair os links diretos."
                    ),
                )
            ], False

        if not all_children:
            return [
                ConversionResult(
                    input_url=input_url,
                    host_id=self.meta.host_id,
                    host_name=self.meta.name,
                    status=ConversionStatus.NOT_FOUND,
                    filename=folder_name,
                    source_folder=cur_folder,
                    message="Pasta pública do Gofile está vazia.",
                )
            ], False

        # Ordena por nome para manter part1 antes de part2
        all_children.sort(key=lambda c: str(c.get("name") or "").lower())

        collected: list[ConversionResult] = []
        for child in all_children:
            if cancel_event and cancel_event.is_set():
                raise ResolveCancelled()
            ctype = str(child.get("type") or "")
            if ctype == "folder":
                child_id = str(child.get("id") or child.get("code") or "")
                if child_id:
                    sub, _ = self._collect_content(
                        session=session,
                        ua=ua,
                        token=token,
                        input_url=f"https://gofile.io/d/{child_id}",
                        content_id=child_id,
                        password_hash=password_hash,
                        expand_folders=True,
                        cancel_event=cancel_event,
                        depth=depth + 1,
                        source_folder=cur_folder,
                        is_custom_token=is_custom_token,
                    )
                    collected.extend(sub)
            elif ctype == "file":
                collected.append(self._file_result(child, input_url, token, cur_folder, is_custom_token))

        return collected, False

    def _file_result(
        self,
        item: dict[str, Any],
        input_url: str,
        token: str,
        source_folder: str,
        is_custom_token: bool = False,
    ) -> ConversionResult:
        fid = str(item.get("id") or "")
        fname = _clean_text(str(item.get("name") or fid))
        raw_size = item.get("size")
        try:
            size_bytes = int(raw_size) if raw_size is not None else None
        except (TypeError, ValueError):
            size_bytes = None
        mimetype = str(item.get("mimetype") or "")
        created = _format_utc_ts(item.get("createTime"))
        direct_url = _is_safe_download_url(item.get("link"))

        fi = FileInfo(
            quickkey=fid,
            filename=fname,
            size_bytes=size_bytes,
            mimetype=mimetype,
            created=created,
            normal_url=input_url,
        )

        if not direct_url:
            return ConversionResult(
                input_url=input_url,
                host_id=self.meta.host_id,
                host_name=self.meta.name,
                status=ConversionStatus.ERROR,
                filename=fname,
                size_bytes=size_bytes,
                source_folder=source_folder,
                file_info=fi,
                message="Arquivo listado pelo Gofile, mas sem URL direta disponível.",
            )

        cookie_hdr = f"accountToken={token}"
        msg = (
            "Link direto pronto (seu accountToken foi usado — abra no mesmo navegador ou copie curl/aria2c)."
            if is_custom_token
            else (
                f"Gofile exige Cookie: {cookie_hdr} — colar só a URL no navegador/IDM redireciona (302). "
                "Use 'Copiar curl'/'Copiar aria2c'/'Copiar Cookie' ou configure seu token em Configurações."
            )
        )
        return ConversionResult(
            input_url=input_url,
            host_id=self.meta.host_id,
            host_name=self.meta.name,
            status=ConversionStatus.SUCCESS,
            direct_url=direct_url,
            filename=fname,
            size_bytes=size_bytes,
            method="api (contents + X-WT)" + (" [token próprio]" if is_custom_token else ""),
            source_folder=source_folder,
            file_info=fi,
            cookie_header=cookie_hdr,
            message=msg,
        )
