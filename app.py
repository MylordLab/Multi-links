#!/usr/bin/env python3
"""Ponto de entrada do Multi-Links Converter (GUI desktop por padrão + modo CLI)."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from multi_links import APP_NAME, APP_VERSION
from multi_links.config import ConfigStore
from multi_links.core.converter import ConversionEngine
from multi_links.hosts.registry import HostRegistry
from multi_links.models import AppSettings, ConversionStatus
from multi_links.utils import format_results_text, parse_input_lines


def _run_cli(args: argparse.Namespace) -> int:
    store = ConfigStore()
    settings = store.load_settings()

    if args.timeout is not None:
        settings.timeout_seconds = args.timeout
    if args.workers is not None:
        settings.max_workers = args.workers
    if args.no_folders:
        settings.expand_folders = False
    if args.no_metadata:
        settings.fetch_metadata = False
    if args.proxy:
        settings.proxy_url = args.proxy
    if args.gofile_token:
        settings.gofile_account_token = args.gofile_token
    if args.datanodes_key:
        settings.datanodes_api_key = args.datanodes_key
    settings.normalized()

    chunks: list[str] = list(args.urls or [])
    if args.file:
        chunks.append(Path(args.file).read_text(encoding="utf-8", errors="replace"))
    if args.stdin:
        chunks.append(sys.stdin.read())

    urls, dupes = parse_input_lines("\n".join(chunks), deduplicate=True)
    if not urls:
        print("Nenhum link informado.", file=sys.stderr)
        return 1

    if dupes and not args.json:
        print(f"[info] {dupes} link(s) duplicado(s) ignorado(s).", file=sys.stderr)

    engine = ConversionEngine(HostRegistry())
    results = engine.convert_batch(urls, host_mode=args.host, settings=settings)

    if args.wait_cooldown:
        while True:
            pending_idx = [
                i for i, r in enumerate(results) if r.status == ConversionStatus.RATE_LIMITED
            ]
            if not pending_idx:
                break
            wait_s = min((results[i].retry_after or 120) for i in pending_idx) + 2
            print(
                f"[cooldown] {len(pending_idx)} link(s) em Limite 429 — aguardando ~{wait_s}s...",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(wait_s)
            retry_urls = [results[i].input_url for i in pending_idx]
            retried = engine.convert_batch(retry_urls, host_mode=args.host, settings=settings)
            progressed = False
            for idx, new_res in zip(pending_idx, retried):
                if new_res.status != ConversionStatus.RATE_LIMITED:
                    progressed = True
                results[idx] = new_res
            if not progressed and all((results[i].retry_after or 0) > 600 for i in pending_idx):
                break

    if args.json:
        print(json.dumps([r.to_dict() for r in results], indent=2, ensure_ascii=False))
    else:
        output = format_results_text(
            results,
            output_format=args.format,
            include_errors=args.include_errors,
        )
        if output:
            print(output)
        if not args.include_errors:
            failed = [r for r in results if not r.is_ok]
            for r in failed:
                print(
                    f"[{r.status.label_pt.upper()}] {r.input_url} — {r.message}",
                    file=sys.stderr,
                )

    ok_count = sum(1 for r in results if r.is_ok)
    return 0 if ok_count > 0 else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="app.py",
        description=f"{APP_NAME} v{APP_VERSION} — Abre a interface gráfica por padrão ou roda em modo CLI.",
    )
    parser.add_argument(
        "--cli",
        action="store_true",
        help="Executa no terminal (sem abrir interface gráfica).",
    )
    parser.add_argument(
        "urls",
        nargs="*",
        help="Links para converter no modo --cli.",
    )
    parser.add_argument(
        "-f", "--file",
        help="Arquivo .txt com 1 link por linha (modo --cli).",
    )
    parser.add_argument(
        "--stdin",
        action="store_true",
        help="Lê links da entrada padrão stdin (modo --cli).",
    )
    parser.add_argument(
        "--host",
        default="auto",
        help="Host específico (ex.: mediafire) ou 'auto' (padrão).",
    )
    parser.add_argument(
        "--format",
        choices=("direct_only", "name_and_url", "pair", "with_cookie", "curl", "aria2c", "decrypt"),
        default="direct_only",
        help="Formato do texto exibido no modo --cli.",
    )
    parser.add_argument(
        "--gofile-token",
        help="Cookie accountToken opcional da sua conta/navegador Gofile.",
    )
    parser.add_argument(
        "--datanodes-key",
        help="API Key opcional da sua conta DataNodes.to (Premium: /api/file/direct_link sem captcha).",
    )
    parser.add_argument(
        "--include-errors",
        action="store_true",
        help="Inclui linhas de erro na saída principal (stdout).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Imprime resultados detalhados em JSON.",
    )
    parser.add_argument("--no-folders", action="store_true", help="Não expandir pastas públicas.")
    parser.add_argument("--no-metadata", action="store_true", help="Não consultar metadados da API.")
    parser.add_argument(
        "--wait-cooldown",
        action="store_true",
        help="No modo --cli, aguarda automaticamente o retry_after quando o host retornar Limite 429 (ex.: Rootz.so).",
    )
    parser.add_argument("--timeout", type=int, help="Timeout em segundos (5..180).")
    parser.add_argument("--workers", type=int, help="Requisições simultâneas (1..8).")
    parser.add_argument("--proxy", help="Proxy HTTP/HTTPS opcional.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    use_cli = args.cli or bool(args.urls or args.file or args.stdin or args.json)
    if use_cli:
        return _run_cli(args)

    try:
        from multi_links.ui.main_window import launch_gui
    except ModuleNotFoundError as exc:
        print(
            "Tkinter não está disponível neste Python. "
            "No Linux (Ubuntu/Debian), instale com: sudo apt install python3-tk\n"
            f"Detalhe: {exc}",
            file=sys.stderr,
        )
        return 1

    return launch_gui()


if __name__ == "__main__":
    raise SystemExit(main())
