"""Motor de conversão em lote com concorrência, atraso e cancelamento seguro."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable

from multi_links.hosts.base import ResolveCancelled
from multi_links.hosts.registry import HostRegistry
from multi_links.models import AppSettings, ConversionResult, ConversionStatus
from multi_links.utils import is_http_url

ResultCallback = Callable[[ConversionResult, int, int], None]


class ConversionEngine:
    """Executa conversões preservando a ordem de entrada sempre que possível."""

    def __init__(self, registry: HostRegistry | None = None) -> None:
        self.registry = registry or HostRegistry()

    def convert_batch(
        self,
        urls: list[str],
        host_mode: str,
        settings: AppSettings,
        cancel_event: threading.Event | None = None,
        on_result: ResultCallback | None = None,
    ) -> list[ConversionResult]:
        total = len(urls)
        if total == 0:
            return []

        workers = max(1, min(settings.max_workers, total))
        results_by_index: dict[int, list[ConversionResult]] = {}
        completed = 0
        lock = threading.Lock()

        def worker(index: int, url: str) -> tuple[int, list[ConversionResult]]:
            if cancel_event and cancel_event.is_set():
                return index, [
                    ConversionResult(
                        input_url=url,
                        host_id="",
                        host_name="—",
                        status=ConversionStatus.CANCELLED,
                        message="Cancelado antes de iniciar.",
                    )
                ]
            if index > 0 and workers == 1 and settings.delay_ms > 0:
                if cancel_event:
                    if cancel_event.wait(settings.delay_ms / 1000.0):
                        return index, [
                            ConversionResult(
                                input_url=url,
                                host_id="",
                                host_name="—",
                                status=ConversionStatus.CANCELLED,
                                message="Cancelado pelo usuário.",
                            )
                        ]
                else:
                    time.sleep(settings.delay_ms / 1000.0)
            return index, self._convert_one(url, host_mode, settings, cancel_event)

        if workers == 1:
            for idx, url in enumerate(urls):
                i, batch = worker(idx, url)
                results_by_index[i] = batch
                completed += 1
                if on_result:
                    for item in batch:
                        on_result(item, completed, total)
        else:
            serial_indices: list[tuple[int, str]] = []
            parallel_indices: list[tuple[int, str]] = []
            for idx, url in enumerate(urls):
                target_res = (
                    self.registry.detect_resolver(url)
                    if host_mode == "auto"
                    else self.registry.get(host_mode)
                )
                if target_res is not None and target_res.meta.serial_only:
                    serial_indices.append((idx, url))
                else:
                    parallel_indices.append((idx, url))

            def _run_serial_group() -> None:
                nonlocal completed
                for idx, url in serial_indices:
                    i, batch = worker(idx, url)
                    with lock:
                        results_by_index[i] = batch
                        completed += 1
                        cur_completed = completed
                    if on_result:
                        for item in batch:
                            on_result(item, cur_completed, total)

            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures = [executor.submit(worker, idx, url) for idx, url in parallel_indices]
                serial_future = executor.submit(_run_serial_group) if serial_indices else None
                for future in as_completed(futures):
                    idx, batch = future.result()
                    with lock:
                        results_by_index[idx] = batch
                        completed += 1
                        cur_completed = completed
                    if on_result:
                        for item in batch:
                            on_result(item, cur_completed, total)
                if serial_future is not None:
                    serial_future.result()

        ordered: list[ConversionResult] = []
        for idx in range(total):
            ordered.extend(results_by_index.get(idx, []))
        return ordered

    def _convert_one(
        self,
        url: str,
        host_mode: str,
        settings: AppSettings,
        cancel_event: threading.Event | None,
    ) -> list[ConversionResult]:
        if not is_http_url(url):
            return [
                ConversionResult(
                    input_url=url,
                    host_id="",
                    host_name="—",
                    status=ConversionStatus.INVALID_URL,
                    message="URL inválida. Certifique-se de informar um link http:// ou https://.",
                )
            ]

        if host_mode == "auto":
            resolver = self.registry.detect_resolver(url)
            if resolver is None:
                active_names = ", ".join(r.meta.name for r in self.registry.active_resolvers())
                planned = self.registry.find_planned_match(url)
                if planned is not None:
                    return [
                        ConversionResult(
                            input_url=url,
                            host_id=planned.host_id,
                            host_name=planned.name,
                            status=ConversionStatus.UNSUPPORTED_HOST,
                            message=(
                                f"O host {planned.name} está planejado para uma próxima versão. "
                                f"Ativos no momento: {active_names}."
                            ),
                        )
                    ]
                return [
                    ConversionResult(
                        input_url=url,
                        host_id="",
                        host_name="Desconhecido",
                        status=ConversionStatus.UNSUPPORTED_HOST,
                        message=f"Host não suportado ainda. Ativos no momento: {active_names}.",
                    )
                ]
        else:
            resolver = self.registry.get(host_mode)
            if resolver is None:
                return [
                    ConversionResult(
                        input_url=url,
                        host_id=host_mode,
                        host_name=host_mode,
                        status=ConversionStatus.UNSUPPORTED_HOST,
                        message="O host selecionado ainda não foi implementado.",
                    )
                ]
            if not resolver.matches(url):
                return [
                    ConversionResult(
                        input_url=url,
                        host_id=resolver.meta.host_id,
                        host_name=resolver.meta.name,
                        status=ConversionStatus.INVALID_URL,
                        message=f"Este link não parece pertencer ao host {resolver.meta.name}.",
                    )
                ]

        try:
            return resolver.resolve(url, settings, cancel_event=cancel_event)
        except ResolveCancelled:
            return [
                ConversionResult(
                    input_url=url,
                    host_id=resolver.meta.host_id,
                    host_name=resolver.meta.name,
                    status=ConversionStatus.CANCELLED,
                    message="Conversão cancelada pelo usuário.",
                )
            ]
        except Exception as exc:
            return [
                ConversionResult(
                    input_url=url,
                    host_id=resolver.meta.host_id,
                    host_name=resolver.meta.name,
                    status=ConversionStatus.ERROR,
                    message=f"Erro inesperado: {type(exc).__name__}: {exc}",
                )
            ]
