"""Interface base para resolvedores de host e sessão HTTP sem dependências externas."""

from __future__ import annotations

import http.cookiejar
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from multi_links.models import AppSettings, ConversionResult, HostMeta


class ResolveCancelled(Exception):
    """Lançada quando o usuário cancela a conversão em andamento."""


@dataclass
class HttpResponse:
    url: str
    status: int
    headers: dict[str, str]
    body: bytes

    def text(self, encoding: str = "utf-8") -> str:
        charset = encoding
        ct = self.headers.get("content-type", "")
        if "charset=" in ct.lower():
            part = ct.lower().split("charset=", 1)[1].split(";", 1)[0].strip()
            if part:
                charset = part
        try:
            return self.body.decode(charset, errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")


def build_ssl_context() -> ssl.SSLContext:
    """Cria contexto SSL usando certificados do sistema (ou certifi se disponível)."""
    ctx = ssl.create_default_context()
    try:
        import certifi  # type: ignore

        ctx.load_verify_locations(cafile=certifi.where())
    except Exception:
        pass
    return ctx


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Impede seguir redirecionamentos 3xx (evita baixar binários acidentalmente)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


class HttpSession:
    """Sessão HTTP baseada em stdlib com cookies, proxy opcional e retentativas."""

    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings
        self.cookie_jar = http.cookiejar.CookieJar()
        base_handlers: list[Any] = [
            urllib.request.HTTPCookieProcessor(self.cookie_jar),
            urllib.request.HTTPSHandler(context=build_ssl_context()),
        ]
        if settings.proxy_url:
            base_handlers.append(
                urllib.request.ProxyHandler(
                    {"http": settings.proxy_url, "https": settings.proxy_url}
                )
            )
        self._opener = urllib.request.build_opener(*base_handlers)
        self._no_redirect_opener = urllib.request.build_opener(
            *base_handlers, _NoRedirectHandler()
        )

    def _base_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "User-Agent": self.settings.user_agent,
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "application/json;q=0.8,*/*;q=0.7"
            ),
            "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        }
        if extra:
            headers.update(extra)
        return headers

    def request(
        self,
        url: str,
        *,
        method: str = "GET",
        data: dict[str, str] | bytes | None = None,
        headers: dict[str, str] | None = None,
        cancel_event: threading.Event | None = None,
        follow_redirects: bool = True,
        max_body_bytes: int | None = None,
    ) -> HttpResponse:
        if isinstance(data, dict):
            payload: bytes | None = urllib.parse.urlencode(data).encode("utf-8")
        else:
            payload = data

        req_headers = self._base_headers(headers)
        attempts = self.settings.retries + 1
        last_exc: Exception | None = None
        opener = self._opener if follow_redirects else self._no_redirect_opener

        for attempt in range(attempts):
            if cancel_event and cancel_event.is_set():
                raise ResolveCancelled("Operação cancelada pelo usuário.")
            req = urllib.request.Request(
                url, data=payload, headers=req_headers, method=method
            )
            try:
                with opener.open(req, timeout=self.settings.timeout_seconds) as resp:
                    body = resp.read(max_body_bytes + 1) if max_body_bytes is not None else resp.read()
                    if max_body_bytes is not None and len(body) > max_body_bytes:
                        raise ValueError(f"Resposta excede o limite seguro de {max_body_bytes} bytes.")
                    hdrs = {k.lower(): v for k, v in resp.headers.items()}
                    return HttpResponse(
                        url=resp.geturl(),
                        status=getattr(resp, "status", resp.getcode()),
                        headers=hdrs,
                        body=body,
                    )
            except urllib.error.HTTPError as err:
                hdrs = {k.lower(): v for k, v in (err.headers.items() if err.headers else [])}
                # Quando follow_redirects=False, 301/302/303/307/308 chegam como HTTPError
                if not follow_redirects and err.code in (301, 302, 303, 307, 308):
                    try:
                        err.close()
                    except Exception:
                        pass
                    return HttpResponse(
                        url=err.geturl() or url,
                        status=err.code,
                        headers=hdrs,
                        body=b"",
                    )
                # 4xx/5xx com corpo HTML (ex.: Cloudflare 403 ou página de erro)
                body = b""
                try:
                    body = err.read()
                except Exception:
                    pass
                # Retry apenas em 429/502/503/504
                if err.code in (429, 502, 503, 504) and attempt + 1 < attempts:
                    self._sleep_cancelable(1.2 * (attempt + 1), cancel_event)
                    continue
                return HttpResponse(
                    url=err.geturl() or url,
                    status=err.code,
                    headers=hdrs,
                    body=body,
                )
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = exc
                if attempt + 1 < attempts:
                    self._sleep_cancelable(1.0 * (attempt + 1), cancel_event)
                    continue
                raise

        if last_exc:
            raise last_exc
        raise RuntimeError("Falha inesperada na requisição HTTP.")

    @staticmethod
    def _sleep_cancelable(seconds: float, cancel_event: threading.Event | None) -> None:
        if cancel_event is None:
            time.sleep(seconds)
        else:
            if cancel_event.wait(timeout=seconds):
                raise ResolveCancelled("Operação cancelada pelo usuário.")


class BaseHostResolver(ABC):
    """Contrato que todo novo host (Gofile, Pixeldrain, etc.) deve implementar."""

    meta: HostMeta

    @abstractmethod
    def matches(self, url: str) -> bool:
        """Retorna True se a URL pertence a este host."""

    @abstractmethod
    def resolve(
        self,
        url: str,
        settings: AppSettings,
        cancel_event: threading.Event | None = None,
    ) -> list[ConversionResult]:
        """Converte uma URL (arquivo ou pasta) em um ou mais ConversionResult."""
