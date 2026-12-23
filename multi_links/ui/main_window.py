"""Janela principal do Multi-Links Desktop Converter (Tkinter)."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Callable

from multi_links import APP_NAME, APP_VERSION
from multi_links.config import ConfigStore
from multi_links.core.converter import ConversionEngine
from multi_links.hosts.registry import HostRegistry
from multi_links.models import (
    AppSettings,
    ConversionResult,
    ConversionStatus,
    DEFAULT_USER_AGENT,
)
from multi_links.ui.theme import PALETTE, apply_theme, create_app_photoimage
from multi_links.utils import (
    export_csv,
    export_ef2,
    export_json,
    export_text,
    format_aria2c_command,
    format_curl_command,
    format_decrypt_command,
    format_results_text,
    human_size,
    parse_input_lines,
)

FORMAT_LABELS = {
    "direct_only": "Somente links diretos",
    "with_cookie": "Link + Cookie (Gofile)",
    "curl": "Comando curl (pronto)",
    "aria2c": "Comando aria2c (pronto)",
    "decrypt": "curl + openssl (AES-CTR)",
    "name_and_url": "Nome + tamanho + link",
    "pair": "Original → Direto",
}
LABEL_TO_FORMAT = {v: k for k, v in FORMAT_LABELS.items()}

PLACEHOLDER_TEXT = (
    "Cole aqui seus links do MediaFire, FuckingFast, Rootz, Gofile, Transfer.it ou DataNodes (1 por linha)...\n"
    "Exemplos:\n"
    "https://www.mediafire.com/file/seu_codigo/arquivo.rar/file\n"
    "https://fuckingfast.net/seu_codigo#arquivo.part01.rar\n"
    "https://www.rootz.so/d/seu_codigo\n"
    "https://gofile.io/d/seu_codigo\n"
    "https://transfer.it/t/seu_codigo\n"
    "https://datanodes.to/AbCd1234EfGh/arquivo.rar"
)


class FlatButton(tk.Button):
    """Botão estilizado com hover suave compatível com Linux/Windows/macOS."""

    def __init__(
        self,
        master: tk.Misc,
        *,
        variant: str = "secondary",
        font: tuple | None = None,
        padx: int = 12,
        pady: int = 6,
        **kwargs,
    ) -> None:
        p = PALETTE
        styles = {
            "primary": (p["accent"], "#ffffff", p["accent_hover"], p["accent_active"], p["accent"]),
            "secondary": (p["surface_alt"], p["text"], p["surface_hover"], p["border"], p["border"]),
            "danger": (p["error_bg"], p["error"], "#4d1b20", "#5e2127", p["error"]),
            "ghost": (p["surface"], p["text_muted"], p["surface_hover"], p["surface_alt"], p["surface"]),
            "blue": (p["info_bg"], p["blue"], "#193152", "#203f6b", "#2a4c78"),
        }
        bg, fg, hover_bg, active_bg, border = styles.get(variant, styles["secondary"])
        self._base_bg = bg
        self._hover_bg = hover_bg
        self._base_fg = fg
        self._disabled_fg = p["text_dim"]
        self._disabled_bg = p["surface_alt"]

        super().__init__(
            master,
            bg=bg,
            fg=fg,
            activebackground=active_bg,
            activeforeground=fg,
            disabledforeground=self._disabled_fg,
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=border,
            highlightcolor=p["blue"],
            cursor="hand2",
            padx=padx,
            pady=pady,
            font=font,
            takefocus=True,
            **kwargs,
        )
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)

    def _on_enter(self, _event: tk.Event) -> None:
        if str(self["state"]) != "disabled":
            self.configure(bg=self._hover_bg)

    def _on_leave(self, _event: tk.Event) -> None:
        if str(self["state"]) != "disabled":
            self.configure(bg=self._base_bg)

    def set_enabled(self, enabled: bool) -> None:
        if enabled:
            self.configure(state="normal", bg=self._base_bg, fg=self._base_fg, cursor="hand2")
        else:
            self.configure(
                state="disabled",
                bg=self._disabled_bg,
                fg=self._disabled_fg,
                cursor="arrow",
            )


class ScrollableFrame(tk.Frame):
    """Frame com rolagem vertical suave (Windows/macOS/Linux)."""

    def __init__(self, master: tk.Misc, bg: str) -> None:
        super().__init__(master, bg=bg)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0)
        self.scrollbar = ttk.Scrollbar(
            self, orient="vertical", command=self.canvas.yview, style="Dark.Vertical.TScrollbar"
        )
        self.inner = tk.Frame(self.canvas, bg=bg)
        self._win_id = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")

        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.scrollbar.pack(side="right", fill="y")

        self.inner.bind("<Configure>", self._on_inner_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.canvas.bind("<Enter>", self._bind_wheel)
        self.canvas.bind("<Leave>", self._unbind_wheel)

    def _on_inner_configure(self, _event: tk.Event) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas_configure(self, event: tk.Event) -> None:
        self.canvas.itemconfigure(self._win_id, width=event.width)

    def _on_wheel(self, event: tk.Event) -> None:
        if event.num == 4:
            self.canvas.yview_scroll(-3, "units")
        elif event.num == 5:
            self.canvas.yview_scroll(3, "units")
        elif event.delta:
            step = -1 if event.delta > 0 else 1
            self.canvas.yview_scroll(step * 3, "units")

    def _bind_wheel(self, _event: tk.Event) -> None:
        self.canvas.bind_all("<MouseWheel>", self._on_wheel)
        self.canvas.bind_all("<Button-4>", self._on_wheel)
        self.canvas.bind_all("<Button-5>", self._on_wheel)

    def _unbind_wheel(self, _event: tk.Event) -> None:
        self.canvas.unbind_all("<MouseWheel>")
        self.canvas.unbind_all("<Button-4>")
        self.canvas.unbind_all("<Button-5>")


class MultiLinksApp:
    """Controlador principal da GUI desktop."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.p = PALETTE
        self.fonts = apply_theme(root)

        self.store = ConfigStore()
        self.settings: AppSettings = self.store.load_settings()
        self.history: list[ConversionResult] = self.store.load_history()
        self.registry = HostRegistry()
        self.engine = ConversionEngine(self.registry)

        self.results: list[ConversionResult] = []
        self._result_by_iid: dict[str, ConversionResult] = {}
        self._history_by_iid: dict[str, ConversionResult] = {}
        self._filtered_history: list[ConversionResult] = []

        self._worker_thread: threading.Thread | None = None
        self._cancel_event = threading.Event()
        self._event_queue: queue.Queue[tuple] = queue.Queue()
        self._is_running = False
        self._placeholder_active = False
        self._current_page = "converter"
        self._output_tab = "text"
        self._status_reset_job: str | None = None

        self._configure_window()
        self._build_topbar()
        self._build_banner()
        self._build_statusbar()
        self._build_pages()
        self._bind_shortcuts()

        self._show_page("converter")
        self._refresh_output_tab()
        self._refresh_history_view()
        self._set_placeholder()
        self.root.after(60, self._drain_queue)

    # ------------------------------------------------------------------
    # Configuração da janela
    # ------------------------------------------------------------------
    def _configure_window(self) -> None:
        self.root.title(f"{APP_NAME} — v{APP_VERSION}")
        w, h = 1140, 770
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2 - 15)
        self.root.geometry(f"{w}x{h}+{x}+{y}")
        self.root.minsize(900, 620)
        try:
            self._icon = create_app_photoimage(self.root)
            self.root.iconphoto(True, self._icon)
        except Exception:
            pass
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _on_close(self) -> None:
        if self._is_running:
            if not messagebox.askyesno(
                "Conversão em andamento",
                "Há uma conversão em andamento. Deseja cancelar e sair?",
                parent=self.root,
            ):
                return
            self._cancel_event.set()
        try:
            self.settings.last_host = self._selected_host_id()
            self.store.save_settings(self.settings)
        except Exception:
            pass
        self.root.destroy()

    # ------------------------------------------------------------------
    # Topbar / Banner / Statusbar
    # ------------------------------------------------------------------
    def _build_topbar(self) -> None:
        bar = tk.Frame(
            self.root, bg=self.p["surface"], highlightthickness=0, bd=0, height=58
        )
        bar.pack(fill="x", side="top")
        bar.pack_propagate(False)

        border = tk.Frame(self.root, bg=self.p["border"], height=1)
        border.pack(fill="x", side="top")

        # Esquerda: marca + título
        brand = tk.Frame(bar, bg=self.p["surface"])
        brand.pack(side="left", padx=18)

        try:
            icon_lbl = tk.Label(brand, image=self._icon, bg=self.p["surface"])
            icon_lbl.pack(side="left", padx=(0, 10))
        except Exception:
            pass

        title_wrap = tk.Frame(brand, bg=self.p["surface"])
        title_wrap.pack(side="left")

        title_row = tk.Frame(title_wrap, bg=self.p["surface"])
        title_row.pack(anchor="w")
        tk.Label(
            title_row,
            text=APP_NAME,
            bg=self.p["surface"],
            fg=self.p["text"],
            font=self.fonts["title"],
        ).pack(side="left")
        tk.Label(
            title_row,
            text=f"v{APP_VERSION}",
            bg=self.p["surface_alt"],
            fg=self.p["text_muted"],
            font=self.fonts["badge"],
            padx=6,
            pady=2,
        ).pack(side="left", padx=(8, 0))

        active_count = len(self.registry.active_resolvers())
        active_summary = f"{active_count} hosts ativos • Veja a aba Hosts"
        tk.Label(
            title_wrap,
            text=active_summary,
            bg=self.p["surface"],
            fg=self.p["text_muted"],
            font=self.fonts["small"],
        ).pack(anchor="w")

        # Direita: badge "SOMENTE TEXTO" (empacotado antes da navegação para nunca ser cortado)
        mode_pill = tk.Frame(
            bar,
            bg=self.p["success_bg"],
            highlightthickness=1,
            highlightbackground="#215c36",
            padx=9,
            pady=4,
        )
        mode_pill.pack(side="right", padx=(8, 14))
        tk.Label(
            mode_pill,
            text="● SOMENTE TEXTO",
            bg=self.p["success_bg"],
            fg=self.p["success"],
            font=self.fonts["badge"],
        ).pack()

        # Centro: navegação
        nav = tk.Frame(bar, bg=self.p["surface"])
        nav.pack(side="left", padx=(14, 6), fill="y")

        self._nav_buttons: dict[str, tuple[tk.Label, tk.Frame]] = {}
        nav_items = [
            ("converter", "Conversor"),
            ("history", "Histórico"),
            ("hosts", "Hosts"),
            ("settings", "Configurações"),
            ("terms", "Termos"),
        ]
        for key, label in nav_items:
            wrap = tk.Frame(nav, bg=self.p["surface"], cursor="hand2")
            wrap.pack(side="left", fill="y", padx=1)
            lbl = tk.Label(
                wrap,
                text=label,
                bg=self.p["surface"],
                fg=self.p["text_muted"],
                font=self.fonts["ui_bold"],
                padx=7,
                cursor="hand2",
            )
            lbl.pack(fill="both", expand=True)
            underline = tk.Frame(wrap, bg=self.p["surface"], height=2)
            underline.pack(fill="x", side="bottom")
            for w in (wrap, lbl):
                w.bind("<Button-1>", lambda _e, k=key: self._show_page(k))
                w.bind("<Enter>", lambda _e, k=key: self._hover_nav(k, True))
                w.bind("<Leave>", lambda _e, k=key: self._hover_nav(k, False))
            self._nav_buttons[key] = (lbl, underline)

    def _hover_nav(self, key: str, entering: bool) -> None:
        if key == self._current_page:
            return
        lbl, _ = self._nav_buttons[key]
        lbl.configure(fg=self.p["text"] if entering else self.p["text_muted"])

    def _build_banner(self) -> None:
        banner = tk.Frame(
            self.root,
            bg=self.p["info_bg"],
            highlightthickness=0,
            padx=18,
            pady=5,
        )
        banner.pack(fill="x", side="top")
        tk.Label(
            banner,
            text=(
                "⚠  Não hospedamos arquivos e nenhum download é iniciado automaticamente — "
                "os links diretos são exibidos em texto para copiar e colar."
            ),
            bg=self.p["info_bg"],
            fg=self.p["link"],
            font=self.fonts["small"],
            anchor="w",
        ).pack(side="left")

    def _build_statusbar(self) -> None:
        border = tk.Frame(self.root, bg=self.p["border"], height=1)
        border.pack(fill="x", side="bottom")
        bar = tk.Frame(self.root, bg=self.p["surface"], height=28, padx=14)
        bar.pack(fill="x", side="bottom")
        bar.pack_propagate(False)

        self.status_var = tk.StringVar(
            value="Pronto. Cole seus links e clique em Converter."
        )
        tk.Label(
            bar,
            textvariable=self.status_var,
            bg=self.p["surface"],
            fg=self.p["text_muted"],
            font=self.fonts["small"],
            anchor="w",
        ).pack(side="left")

        tk.Label(
            bar,
            text="Ctrl+Enter: converter  •  Ctrl+L: limpar entrada  •  Duplo clique na tabela: copiar link",
            bg=self.p["surface"],
            fg=self.p["text_dim"],
            font=self.fonts["small"],
            anchor="e",
        ).pack(side="right")

    def _set_status(self, text: str, temp_ms: int | None = None) -> None:
        self.status_var.set(text)
        if self._status_reset_job:
            self.root.after_cancel(self._status_reset_job)
            self._status_reset_job = None
        if temp_ms:
            self._status_reset_job = self.root.after(
                temp_ms,
                lambda: self.status_var.set("Pronto."),
            )

    # ------------------------------------------------------------------
    # Container de páginas
    # ------------------------------------------------------------------
    def _build_pages(self) -> None:
        self.content = tk.Frame(self.root, bg=self.p["bg"])
        self.content.pack(fill="both", expand=True)

        self._pages: dict[str, tk.Frame] = {}
        self._pages["converter"] = self._build_converter_page(self.content)
        self._pages["history"] = self._build_history_page(self.content)
        self._pages["hosts"] = self._build_hosts_page(self.content)
        self._pages["settings"] = self._build_settings_page(self.content)
        self._pages["terms"] = self._build_terms_page(self.content)

    def _show_page(self, key: str) -> None:
        self._current_page = key
        for name, frame in self._pages.items():
            if name == key:
                frame.pack(fill="both", expand=True)
            else:
                frame.pack_forget()
        for name, (lbl, underline) in self._nav_buttons.items():
            if name == key:
                lbl.configure(fg=self.p["text"])
                underline.configure(bg=self.p["blue"])
            else:
                lbl.configure(fg=self.p["text_muted"])
                underline.configure(bg=self.p["surface"])
        if key == "history":
            self._refresh_history_view()
        elif key == "settings":
            self._load_settings_into_form()

    def _make_card(self, parent: tk.Misc, pad: int = 12) -> tk.Frame:
        return tk.Frame(
            parent,
            bg=self.p["surface"],
            highlightthickness=1,
            highlightbackground=self.p["border"],
            padx=pad,
            pady=pad,
        )

    # ------------------------------------------------------------------
    # Página 1: Conversor
    # ------------------------------------------------------------------
    def _build_converter_page(self, parent: tk.Misc) -> tk.Frame:
        page = tk.Frame(parent, bg=self.p["bg"], padx=16, pady=12)

        # Card de seleção de host
        host_card = self._make_card(page, pad=10)
        host_card.pack(fill="x", pady=(0, 10))

        tk.Label(
            host_card,
            text="Host:",
            bg=self.p["surface"],
            fg=self.p["text"],
            font=self.fonts["ui_bold"],
        ).pack(side="left", padx=(2, 8))

        self._host_options: list[tuple[str, str]] = [("auto", "Auto-detectar (recomendado)")]
        for meta in self.registry.all_host_meta():
            tag = "Ativo" if meta.implemented else "Em breve"
            self._host_options.append((meta.host_id, f"{meta.name} — {tag}"))
        self._label_to_host_id = {lbl: hid for hid, lbl in self._host_options}
        self._host_id_to_label = {hid: lbl for hid, lbl in self._host_options}

        initial_label = self._host_id_to_label.get(
            self.settings.last_host, self._host_options[0][1]
        )
        self.host_var = tk.StringVar(value=initial_label)
        self.host_combo = ttk.Combobox(
            host_card,
            textvariable=self.host_var,
            values=[lbl for _, lbl in self._host_options],
            state="readonly",
            width=30,
            style="Dark.TCombobox",
            font=self.fonts["ui"],
        )
        self.host_combo.pack(side="left")
        self.host_combo.bind("<<ComboboxSelected>>", self._on_host_change)

        self.host_badge = tk.Label(
            host_card,
            text="● MediaFire pronto",
            bg=self.p["success_bg"],
            fg=self.p["success"],
            font=self.fonts["badge"],
            padx=8,
            pady=4,
        )
        self.host_badge.pack(side="left", padx=(12, 0))

        self.host_hint_var = tk.StringVar()
        tk.Label(
            host_card,
            textvariable=self.host_hint_var,
            bg=self.p["surface"],
            fg=self.p["text_muted"],
            font=self.fonts["small"],
            anchor="e",
        ).pack(side="right", padx=(10, 2))
        self._on_host_change()

        # Área principal redimensionável (Entrada em cima / Saída embaixo)
        paned = tk.PanedWindow(
            page,
            orient="vertical",
            bg=self.p["bg"],
            sashwidth=7,
            sashrelief="flat",
            bd=0,
            showhandle=False,
        )
        paned.pack(fill="both", expand=True)

        # ---- Card Entrada ----
        input_card = self._make_card(paned, pad=12)
        self.input_card = input_card

        in_header = tk.Frame(input_card, bg=self.p["surface"])
        in_header.pack(fill="x", pady=(0, 8))

        tk.Label(
            in_header,
            text="Links de entrada",
            bg=self.p["surface"],
            fg=self.p["text"],
            font=self.fonts["heading"],
        ).pack(side="left")

        self.input_count_var = tk.StringVar(value="0 links")
        tk.Label(
            in_header,
            textvariable=self.input_count_var,
            bg=self.p["surface_alt"],
            fg=self.p["text_muted"],
            font=self.fonts["badge"],
            padx=8,
            pady=3,
        ).pack(side="left", padx=(8, 0))

        in_actions = tk.Frame(in_header, bg=self.p["surface"])
        in_actions.pack(side="right")

        for text, cmd in [
            ("Colar", self._paste_input),
            ("Importar .txt", self._import_txt),
            ("Exemplo", self._fill_example),
            ("Limpar", self._clear_input),
        ]:
            FlatButton(
                in_actions,
                text=text,
                command=cmd,
                variant="secondary",
                font=self.fonts["small"],
                padx=9,
                pady=3,
            ).pack(side="left", padx=(6, 0))

        self.top_convert_btn = FlatButton(
            in_actions,
            text="Converter (Ctrl+Enter)",
            command=self._start_conversion,
            variant="primary",
            font=self.fonts["small_bold"],
            padx=12,
            pady=3,
        )
        self.top_convert_btn.pack(side="left", padx=(10, 0))

        # Barra de ação abaixo da entrada (empacotada ANTES de in_wrap para nunca sumir em janelas menores)
        ctrl_bar = tk.Frame(input_card, bg=self.p["surface"])
        ctrl_bar.pack(side="bottom", fill="x", pady=(10, 0))

        self.convert_btn = FlatButton(
            ctrl_bar,
            text="Converter Links (Ctrl+Enter)",
            command=self._start_conversion,
            variant="primary",
            font=self.fonts["ui_bold"],
            padx=16,
            pady=7,
        )
        self.convert_btn.pack(side="left")

        self.cancel_btn = FlatButton(
            ctrl_bar,
            text="Cancelar",
            command=self._cancel_conversion,
            variant="danger",
            font=self.fonts["ui"],
            padx=10,
            pady=6,
        )
        self.cancel_btn.pack(side="left", padx=(8, 0))
        self.cancel_btn.set_enabled(False)

        self.expand_folders_var = tk.BooleanVar(value=self.settings.expand_folders)
        ttk.Checkbutton(
            ctrl_bar,
            text="Pastas públicas",
            variable=self.expand_folders_var,
            style="Dark.TCheckbutton",
        ).pack(side="left", padx=(12, 0))

        self.fetch_meta_var = tk.BooleanVar(value=self.settings.fetch_metadata)
        ttk.Checkbutton(
            ctrl_bar,
            text="Metadados/SHA-256",
            variable=self.fetch_meta_var,
            style="Dark.TCheckbutton",
        ).pack(side="left", padx=(10, 0))

        # Resumo à direita + barra de progresso
        self.summary_var = tk.StringVar(value="Aguardando links")
        tk.Label(
            ctrl_bar,
            textvariable=self.summary_var,
            bg=self.p["surface"],
            fg=self.p["text_muted"],
            font=self.fonts["small"],
        ).pack(side="right", padx=(8, 0))

        self.progress_var = tk.DoubleVar(value=0.0)
        self.progress = ttk.Progressbar(
            ctrl_bar,
            variable=self.progress_var,
            maximum=100.0,
            mode="determinate",
            length=100,
            style="Emerald.Horizontal.TProgressbar",
        )
        self.progress.pack(side="right")

        in_wrap = tk.Frame(
            input_card,
            bg=self.p["input_bg"],
            highlightthickness=1,
            highlightbackground=self.p["border"],
            highlightcolor=self.p["blue"],
        )
        in_wrap.pack(fill="both", expand=True)

        self.input_text = tk.Text(
            in_wrap,
            bg=self.p["input_bg"],
            fg=self.p["text"],
            insertbackground=self.p["blue"],
            selectbackground=self.p["select_bg"],
            selectforeground="#ffffff",
            font=self.fonts["mono"],
            relief="flat",
            bd=0,
            padx=10,
            pady=8,
            height=5,
            wrap="none",
            undo=True,
        )
        in_vsb = ttk.Scrollbar(
            in_wrap, orient="vertical", command=self.input_text.yview, style="Dark.Vertical.TScrollbar"
        )
        in_hsb = ttk.Scrollbar(
            in_wrap, orient="horizontal", command=self.input_text.xview, style="Dark.Horizontal.TScrollbar"
        )
        self.input_text.configure(yscrollcommand=in_vsb.set, xscrollcommand=in_hsb.set)
        in_vsb.pack(side="right", fill="y")
        in_hsb.pack(side="bottom", fill="x")
        self.input_text.pack(side="left", fill="both", expand=True)

        self.input_text.bind("<FocusIn>", self._on_input_focus_in)
        self.input_text.bind("<FocusOut>", self._on_input_focus_out)
        self.input_text.bind("<KeyRelease>", lambda _e: self._update_input_count())
        self.input_text.bind("<<Paste>>", lambda _e: self.root.after(20, self._on_input_pasted))
        self._build_input_context_menu()

        # Painel DataNodes: cobre toda a caixa de entrada quando esse host está
        # selecionado (ou quando um link DataNodes foi colado).
        self.dn_input_overlay = tk.Frame(
            in_wrap,
            bg=self.p["warn_bg"],
            highlightthickness=2,
            highlightbackground=self.p["warn"],
        )
        self.dn_external_btn = FlatButton(
            self.dn_input_overlay,
            text="[ ABRIR DATANODES ]",
            command=self._launch_external_datanodes,
            variant="primary",
            font=self.fonts["heading"], padx=28, pady=12,
        )
        self.dn_external_btn.place(relx=0.5, rely=0.5, anchor="center")

        # ---- Card Saída ----
        output_card = self._make_card(paned, pad=12)

        out_header = tk.Frame(output_card, bg=self.p["surface"])
        out_header.pack(fill="x", pady=(0, 8))

        # Abas internas da saída (Texto direto vs Detalhes)
        tab_strip = tk.Frame(out_header, bg=self.p["surface_alt"], padx=2, pady=2)
        tab_strip.pack(side="left")
        self._out_tab_btns: dict[str, tk.Label] = {}
        for tab_key, tab_label in [
            ("text", "Links Diretos (Texto)"),
            ("table", "Detalhes (Tabela)"),
        ]:
            b = tk.Label(
                tab_strip,
                text=tab_label,
                bg=self.p["surface_alt"],
                fg=self.p["text_muted"],
                font=self.fonts["small_bold"],
                padx=12,
                pady=5,
                cursor="hand2",
            )
            b.pack(side="left")
            b.bind("<Button-1>", lambda _e, k=tab_key: self._switch_output_tab(k))
            self._out_tab_btns[tab_key] = b

        # Controles de formatação do texto
        fmt_wrap = tk.Frame(out_header, bg=self.p["surface"])
        fmt_wrap.pack(side="right")

        self.include_errors_var = tk.BooleanVar(value=self.settings.include_errors_in_text)
        ttk.Checkbutton(
            fmt_wrap,
            text="Incluir erros no texto",
            variable=self.include_errors_var,
            command=self._render_text_output,
            style="Dark.TCheckbutton",
        ).pack(side="left", padx=(0, 12))

        tk.Label(
            fmt_wrap,
            text="Formato:",
            bg=self.p["surface"],
            fg=self.p["text_muted"],
            font=self.fonts["small"],
        ).pack(side="left", padx=(0, 6))

        self.output_format_var = tk.StringVar(
            value=FORMAT_LABELS.get(self.settings.output_format, FORMAT_LABELS["direct_only"])
        )
        fmt_combo = ttk.Combobox(
            fmt_wrap,
            textvariable=self.output_format_var,
            values=list(FORMAT_LABELS.values()),
            state="readonly",
            width=22,
            style="Dark.TCombobox",
            font=self.fonts["small"],
        )
        fmt_combo.pack(side="left")
        fmt_combo.bind("<<ComboboxSelected>>", lambda _e: self._render_text_output())

        # Rodapé de ações da saída (empacotado antes de out_body para nunca sumir!)
        out_footer = tk.Frame(output_card, bg=self.p["surface"])
        out_footer.pack(side="bottom", fill="x", pady=(10, 0))

        self.copy_all_btn = FlatButton(
            out_footer,
            text="Copiar Links Diretos",
            command=self._copy_all_direct,
            variant="blue",
            font=self.fonts["ui_bold"],
            padx=14,
            pady=6,
        )
        self.copy_all_btn.pack(side="left")

        FlatButton(
            out_footer,
            text="Copiar Texto Exibido",
            command=self._copy_displayed_text,
            variant="secondary",
            font=self.fonts["small"],
            padx=10,
            pady=6,
        ).pack(side="left", padx=(6, 0))

        FlatButton(
            out_footer,
            text="Salvar .txt",
            command=self._save_txt,
            variant="secondary",
            font=self.fonts["small"],
            padx=10,
            pady=6,
        ).pack(side="left", padx=(14, 0))

        FlatButton(
            out_footer,
            text="Exportar .json",
            command=self._save_json,
            variant="secondary",
            font=self.fonts["small"],
            padx=10,
            pady=6,
        ).pack(side="left", padx=(6, 0))

        FlatButton(
            out_footer,
            text="Exportar .csv",
            command=self._save_csv,
            variant="secondary",
            font=self.fonts["small"],
            padx=10,
            pady=6,
        ).pack(side="left", padx=(6, 0))

        FlatButton(
            out_footer,
            text="Limpar saída",
            command=self._clear_output,
            variant="ghost",
            font=self.fonts["small"],
            padx=10,
            pady=6,
        ).pack(side="right")

        self.open_page_btn = FlatButton(
            out_footer,
            text="Abrir página original",
            command=self._open_selected_original_page,
            variant="secondary",
            font=self.fonts["small"],
            padx=10,
            pady=6,
        )
        self.open_page_btn.pack(side="right", padx=(0, 8))

        # Banner contextual de cooldown (visível apenas quando há itens RATE_LIMITED)
        self.cooldown_banner = tk.Frame(
            output_card,
            bg=self.p["warn_bg"],
            highlightthickness=1,
            highlightbackground=self.p["warn"],
            padx=10,
            pady=6,
        )
        self.cooldown_msg_var = tk.StringVar(value="")
        tk.Label(
            self.cooldown_banner,
            textvariable=self.cooldown_msg_var,
            bg=self.p["warn_bg"],
            fg=self.p["warn"],
            font=self.fonts["small_bold"],
            anchor="w",
            justify="left",
            wraplength=540,
        ).pack(side="left", fill="x", expand=True)
        self.cooldown_table_btn = FlatButton(
            self.cooldown_banner,
            text="Ver na tabela",
            command=lambda: self._switch_output_tab("table"),
            variant="secondary",
            font=self.fonts["small"],
            padx=9,
            pady=3,
        )
        self.cooldown_table_btn.pack(side="right", padx=(6, 0))
        self.cooldown_retry_btn = FlatButton(
            self.cooldown_banner,
            text="Aguardar e tentar 429",
            command=self._start_cooldown_retry,
            variant="primary",
            font=self.fonts["small_bold"],
            padx=10,
            pady=3,
        )
        self.cooldown_retry_btn.pack(side="right")

        # Banner contextual Gofile (visível apenas quando há links com cookie_header)
        self.gofile_banner = tk.Frame(
            output_card,
            bg=self.p["info_bg"],
            highlightthickness=1,
            highlightbackground=self.p["blue"],
            padx=10,
            pady=6,
        )
        self.gofile_msg_var = tk.StringVar(value="")
        tk.Label(
            self.gofile_banner,
            textvariable=self.gofile_msg_var,
            bg=self.p["info_bg"],
            fg=self.p["link"],
            font=self.fonts["small_bold"],
            anchor="w",
            justify="left",
            wraplength=360,
        ).pack(side="left", fill="x", expand=True)
        gf_btns = tk.Frame(self.gofile_banner, bg=self.p["info_bg"])
        gf_btns.pack(side="right", padx=(8, 0))
        FlatButton(
            gf_btns,
            text="Exportar .ef2 (IDM)",
            command=self._export_gofile_ef2,
            variant="primary",
            font=self.fonts["small_bold"],
            padx=9,
            pady=3,
        ).pack(side="left")
        FlatButton(
            gf_btns,
            text="Copiar curl",
            command=self._copy_gofile_curl,
            variant="blue",
            font=self.fonts["small_bold"],
            padx=8,
            pady=3,
        ).pack(side="left", padx=(5, 0))
        FlatButton(
            gf_btns,
            text="Copiar aria2c",
            command=self._copy_gofile_aria2c,
            variant="secondary",
            font=self.fonts["small"],
            padx=7,
            pady=3,
        ).pack(side="left", padx=(5, 0))
        FlatButton(
            gf_btns,
            text="Copiar Cookie",
            command=self._copy_gofile_cookie,
            variant="secondary",
            font=self.fonts["small"],
            padx=7,
            pady=3,
        ).pack(side="left", padx=(5, 0))
        FlatButton(
            gf_btns,
            text="?",
            command=lambda: self._show_gofile_tutorial_dialog(force=True),
            variant="secondary",
            font=self.fonts["small_bold"],
            padx=7,
            pady=3,
        ).pack(side="left", padx=(5, 0))

        # Banner contextual Transfer.it (visível apenas quando há itens com AES-128-CTR)
        self.transferit_banner = tk.Frame(
            output_card,
            bg=self.p["warn_bg"],
            highlightthickness=1,
            highlightbackground=self.p["warn"],
            padx=10,
            pady=6,
        )
        self.transferit_msg_var = tk.StringVar(value="")
        tk.Label(
            self.transferit_banner,
            textvariable=self.transferit_msg_var,
            bg=self.p["warn_bg"],
            fg=self.p["warn"],
            font=self.fonts["small_bold"],
            anchor="w",
            justify="left",
            wraplength=390,
        ).pack(side="left", fill="x", expand=True)
        ti_btns = tk.Frame(self.transferit_banner, bg=self.p["warn_bg"])
        ti_btns.pack(side="right", padx=(8, 0))
        FlatButton(
            ti_btns,
            text="Copiar curl+openssl",
            command=self._copy_transferit_decrypt,
            variant="primary",
            font=self.fonts["small_bold"],
            padx=9,
            pady=3,
        ).pack(side="left")
        FlatButton(
            ti_btns,
            text="Copiar chaves JSON",
            command=self._copy_transferit_keys,
            variant="secondary",
            font=self.fonts["small"],
            padx=8,
            pady=3,
        ).pack(side="left", padx=(5, 0))
        FlatButton(
            ti_btns,
            text="?",
            command=self._show_transferit_tutorial_dialog,
            variant="secondary",
            font=self.fonts["small_bold"],
            padx=7,
            pady=3,
        ).pack(side="left", padx=(5, 0))

        # Banner contextual DataNodes (visível quando há links gratuitos bloqueados por Turnstile)
        self.datanodes_banner = tk.Frame(
            output_card,
            bg=self.p["warn_bg"],
            highlightthickness=1,
            highlightbackground=self.p["warn"],
            padx=10,
            pady=6,
        )
        self.datanodes_msg_var = tk.StringVar(value="")
        tk.Label(
            self.datanodes_banner,
            textvariable=self.datanodes_msg_var,
            bg=self.p["warn_bg"],
            fg=self.p["warn"],
            font=self.fonts["small_bold"],
            anchor="w",
            justify="left",
            wraplength=420,
        ).pack(side="left", fill="x", expand=True)

        # Container que alterna Texto vs Tabela
        self.out_body = tk.Frame(output_card, bg=self.p["surface"])
        self.out_body.pack(fill="both", expand=True)

        # Sub-view Texto
        self.text_out_frame = tk.Frame(
            self.out_body,
            bg=self.p["input_bg"],
            highlightthickness=1,
            highlightbackground=self.p["border"],
            highlightcolor=self.p["blue"],
        )
        self.output_text = tk.Text(
            self.text_out_frame,
            bg=self.p["input_bg"],
            fg=self.p["link"],
            insertbackground=self.p["blue"],
            selectbackground=self.p["select_bg"],
            selectforeground="#ffffff",
            font=self.fonts["mono"],
            relief="flat",
            bd=0,
            padx=10,
            pady=8,
            wrap="none",
        )
        out_vsb = ttk.Scrollbar(
            self.text_out_frame,
            orient="vertical",
            command=self.output_text.yview,
            style="Dark.Vertical.TScrollbar",
        )
        out_hsb = ttk.Scrollbar(
            self.text_out_frame,
            orient="horizontal",
            command=self.output_text.xview,
            style="Dark.Horizontal.TScrollbar",
        )
        self.output_text.configure(yscrollcommand=out_vsb.set, xscrollcommand=out_hsb.set)
        out_vsb.pack(side="right", fill="y")
        out_hsb.pack(side="bottom", fill="x")
        self.output_text.pack(side="left", fill="both", expand=True)

        self.output_text.tag_configure("url", foreground=self.p["link"])
        self.output_text.tag_configure("meta", foreground=self.p["text"])
        self.output_text.tag_configure("error", foreground=self.p["error"])
        self.output_text.tag_configure("blocked", foreground=self.p["warn"])
        self.output_text.tag_configure("empty", foreground=self.p["text_dim"])
        self.output_text.bind("<Key>", self._readonly_key_guard)
        self._build_output_context_menu()

        # Sub-view Tabela (Detalhes)
        self.table_out_frame = tk.Frame(self.out_body, bg=self.p["surface"])

        # Barra de metadados (empacotada antes da tabela para nunca sumir!)
        self.detail_bar_var = tk.StringVar(
            value="Selecione uma linha para ver metadados (SHA-256, data de upload, MIME e diagnóstico)."
        )
        detail_bar = tk.Frame(
            self.table_out_frame,
            bg=self.p["surface_alt"],
            highlightthickness=1,
            highlightbackground=self.p["border"],
            padx=10,
            pady=6,
        )
        detail_bar.pack(side="bottom", fill="x", pady=(6, 0))
        tk.Label(
            detail_bar,
            textvariable=self.detail_bar_var,
            bg=self.p["surface_alt"],
            fg=self.p["text_muted"],
            font=self.fonts["mono_small"],
            anchor="w",
            justify="left",
            wraplength=980,
        ).pack(fill="x")

        tree_wrap = tk.Frame(
            self.table_out_frame,
            bg=self.p["input_bg"],
            highlightthickness=1,
            highlightbackground=self.p["border"],
        )
        tree_wrap.pack(fill="both", expand=True)

        cols = ("status", "filename", "size", "host", "direct", "info")
        self.tree = ttk.Treeview(
            tree_wrap, columns=cols, show="headings", style="Dark.Treeview", selectmode="extended"
        )
        headings = [
            ("status", "Status", 95, "center"),
            ("filename", "Arquivo", 230, "w"),
            ("size", "Tamanho", 90, "e"),
            ("host", "Host", 90, "center"),
            ("direct", "Link Direto", 310, "w"),
            ("info", "Método / Diagnóstico", 240, "w"),
        ]
        for cid, title, width, anchor in headings:
            self.tree.heading(cid, text=title, anchor=anchor)
            self.tree.column(cid, width=width, anchor=anchor, minwidth=65)

        self.tree.tag_configure("ok", foreground=self.p["success"])
        self.tree.tag_configure("already", foreground=self.p["link"])
        self.tree.tag_configure("blocked", foreground=self.p["warn"])
        self.tree.tag_configure("error", foreground=self.p["error"])

        t_vsb = ttk.Scrollbar(
            tree_wrap, orient="vertical", command=self.tree.yview, style="Dark.Vertical.TScrollbar"
        )
        t_hsb = ttk.Scrollbar(
            tree_wrap, orient="horizontal", command=self.tree.xview, style="Dark.Horizontal.TScrollbar"
        )
        self.tree.configure(yscrollcommand=t_vsb.set, xscrollcommand=t_hsb.set)
        t_vsb.pack(side="right", fill="y")
        t_hsb.pack(side="bottom", fill="x")
        self.tree.pack(side="left", fill="both", expand=True)

        self.tree.bind("<Double-1>", lambda _e: self._copy_selected_tree_links())
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._update_detail_bar())
        self._build_tree_context_menu()

        paned.add(input_card, minsize=185, height=225)
        paned.add(output_card, minsize=270, height=340)

        self._render_text_output()
        return page

    # ------------------------------------------------------------------
    # Página 2: Histórico
    # ------------------------------------------------------------------
    def _build_history_page(self, parent: tk.Misc) -> tk.Frame:
        page = tk.Frame(parent, bg=self.p["bg"], padx=16, pady=12)

        top = self._make_card(page, pad=10)
        top.pack(fill="x", pady=(0, 10))

        tk.Label(
            top,
            text="Buscar:",
            bg=self.p["surface"],
            fg=self.p["text"],
            font=self.fonts["ui_bold"],
        ).pack(side="left", padx=(2, 8))

        self.hist_search_var = tk.StringVar()
        self.hist_search_var.trace_add("write", lambda *_: self._refresh_history_view())
        search_entry = tk.Entry(
            top,
            textvariable=self.hist_search_var,
            bg=self.p["input_bg"],
            fg=self.p["text"],
            insertbackground=self.p["blue"],
            relief="flat",
            highlightthickness=1,
            highlightbackground=self.p["border"],
            highlightcolor=self.p["blue"],
            font=self.fonts["ui"],
            width=36,
        )
        search_entry.pack(side="left", ipady=5)

        tk.Label(
            top,
            text="Status:",
            bg=self.p["surface"],
            fg=self.p["text_muted"],
            font=self.fonts["small"],
        ).pack(side="left", padx=(14, 6))

        self.hist_filter_var = tk.StringVar(value="Todos")
        hf = ttk.Combobox(
            top,
            textvariable=self.hist_filter_var,
            values=["Todos", "OK", "Já direto", "Cloudflare", "Limite 429", "Erro"],
            state="readonly",
            width=14,
            style="Dark.TCombobox",
            font=self.fonts["small"],
        )
        hf.pack(side="left")
        hf.bind("<<ComboboxSelected>>", lambda _e: self._refresh_history_view())

        self.hist_count_var = tk.StringVar(value="0 registros")
        tk.Label(
            top,
            textvariable=self.hist_count_var,
            bg=self.p["surface_alt"],
            fg=self.p["text_muted"],
            font=self.fonts["badge"],
            padx=8,
            pady=3,
        ).pack(side="right")

        card = self._make_card(page, pad=10)
        card.pack(fill="both", expand=True)

        wrap = tk.Frame(
            card,
            bg=self.p["input_bg"],
            highlightthickness=1,
            highlightbackground=self.p["border"],
        )
        wrap.pack(fill="both", expand=True)

        cols = ("time", "host", "status", "filename", "size", "direct")
        self.hist_tree = ttk.Treeview(
            wrap, columns=cols, show="headings", style="Dark.Treeview", selectmode="extended"
        )
        for cid, label, width, anchor in [
            ("time", "Data/Hora", 145, "center"),
            ("host", "Host", 90, "center"),
            ("status", "Status", 95, "center"),
            ("filename", "Arquivo", 240, "w"),
            ("size", "Tamanho", 90, "e"),
            ("direct", "Link Direto / Erro", 360, "w"),
        ]:
            self.hist_tree.heading(cid, text=label, anchor=anchor)
            self.hist_tree.column(cid, width=width, anchor=anchor, minwidth=65)

        self.hist_tree.tag_configure("ok", foreground=self.p["success"])
        self.hist_tree.tag_configure("already", foreground=self.p["link"])
        self.hist_tree.tag_configure("blocked", foreground=self.p["warn"])
        self.hist_tree.tag_configure("error", foreground=self.p["error"])

        h_vsb = ttk.Scrollbar(
            wrap, orient="vertical", command=self.hist_tree.yview, style="Dark.Vertical.TScrollbar"
        )
        h_hsb = ttk.Scrollbar(
            wrap, orient="horizontal", command=self.hist_tree.xview, style="Dark.Horizontal.TScrollbar"
        )
        self.hist_tree.configure(yscrollcommand=h_vsb.set, xscrollcommand=h_hsb.set)
        h_vsb.pack(side="right", fill="y")
        h_hsb.pack(side="bottom", fill="x")
        self.hist_tree.pack(side="left", fill="both", expand=True)
        self.hist_tree.bind("<Double-1>", lambda _e: self._copy_history_selected())

        actions = tk.Frame(card, bg=self.p["surface"])
        actions.pack(fill="x", pady=(10, 0))

        FlatButton(
            actions,
            text="Copiar link selecionado",
            command=self._copy_history_selected,
            variant="blue",
            font=self.fonts["small_bold"],
            padx=12,
            pady=6,
        ).pack(side="left")

        FlatButton(
            actions,
            text="Copiar links filtrados",
            command=self._copy_history_filtered,
            variant="secondary",
            font=self.fonts["small"],
            padx=10,
            pady=6,
        ).pack(side="left", padx=(6, 0))

        FlatButton(
            actions,
            text="Reenviar para o Conversor",
            command=self._send_history_to_converter,
            variant="secondary",
            font=self.fonts["small"],
            padx=10,
            pady=6,
        ).pack(side="left", padx=(6, 0))

        FlatButton(
            actions,
            text="Exportar CSV",
            command=self._export_history_csv,
            variant="secondary",
            font=self.fonts["small"],
            padx=10,
            pady=6,
        ).pack(side="left", padx=(6, 0))

        FlatButton(
            actions,
            text="Limpar histórico",
            command=self._clear_history,
            variant="danger",
            font=self.fonts["small"],
            padx=10,
            pady=6,
        ).pack(side="right")

        return page

    # ------------------------------------------------------------------
    # Página 3: Hosts
    # ------------------------------------------------------------------
    def _build_hosts_page(self, parent: tk.Misc) -> tk.Frame:
        page = tk.Frame(parent, bg=self.p["bg"], padx=16, pady=12)
        scroll = ScrollableFrame(page, bg=self.p["bg"])
        scroll.pack(fill="both", expand=True)
        body = scroll.inner

        tk.Label(
            body,
            text="Hosts do Multi-Links",
            bg=self.p["bg"],
            fg=self.p["text"],
            font=("TkDefaultFont", 14, "bold"),
        ).pack(anchor="w")
        active_names = ", ".join(r.meta.name for r in self.registry.active_resolvers())
        tk.Label(
            body,
            text=(
                "Arquitetura modular baseada em plugins: cada host fica em seu próprio arquivo dentro "
                f"de multi_links/hosts/. Ativos no momento: {active_names}."
            ),
            bg=self.p["bg"],
            fg=self.p["text_muted"],
            font=self.fonts["small"],
            wraplength=920,
            justify="left",
        ).pack(anchor="w", pady=(2, 12))

        grid = tk.Frame(body, bg=self.p["bg"])
        grid.pack(fill="x")
        grid.columnconfigure(0, weight=1, uniform="hostcol")
        grid.columnconfigure(1, weight=1, uniform="hostcol")

        for idx, meta in enumerate(self.registry.all_host_meta()):
            row, col = divmod(idx, 2)
            card = self._make_card(grid, pad=14)
            card.grid(row=row, column=col, sticky="nsew", padx=(0, 8) if col == 0 else (8, 0), pady=(0, 10))

            head = tk.Frame(card, bg=self.p["surface"])
            head.pack(fill="x")
            tk.Label(
                head,
                text=meta.name,
                bg=self.p["surface"],
                fg=self.p["text"],
                font=self.fonts["heading"],
            ).pack(side="left")

            if meta.implemented:
                tk.Label(
                    head,
                    text="ATIVO",
                    bg=self.p["success_bg"],
                    fg=self.p["success"],
                    font=self.fonts["badge"],
                    padx=8,
                    pady=2,
                ).pack(side="right")
            else:
                tk.Label(
                    head,
                    text="EM BREVE",
                    bg=self.p["surface_alt"],
                    fg=self.p["text_muted"],
                    font=self.fonts["badge"],
                    padx=8,
                    pady=2,
                ).pack(side="right")

            tk.Label(
                card,
                text="Domínios: " + ", ".join(meta.domains),
                bg=self.p["surface"],
                fg=self.p["link"],
                font=self.fonts["mono_small"],
                wraplength=450,
                justify="left",
            ).pack(anchor="w", pady=(6, 4))

            tk.Label(
                card,
                text=meta.description,
                bg=self.p["surface"],
                fg=self.p["text_muted"],
                font=self.fonts["small"],
                wraplength=460,
                justify="left",
            ).pack(anchor="w")

            if meta.examples:
                ex_box = tk.Frame(
                    card,
                    bg=self.p["input_bg"],
                    highlightthickness=1,
                    highlightbackground=self.p["border"],
                    padx=8,
                    pady=6,
                )
                ex_box.pack(fill="x", pady=(8, 0))
                tk.Label(
                    ex_box,
                    text="\n".join(meta.examples),
                    bg=self.p["input_bg"],
                    fg=self.p["text_muted"],
                    font=self.fonts["mono_small"],
                    justify="left",
                    anchor="w",
                ).pack(anchor="w")

            if meta.notes:
                tk.Label(
                    card,
                    text=meta.notes,
                    bg=self.p["surface"],
                    fg=self.p["warn"],
                    font=self.fonts["small"],
                    wraplength=460,
                    justify="left",
                ).pack(anchor="w", pady=(8, 0))

            if meta.implemented:
                if meta.host_id == "mediafire":
                    cap_rows = (
                        ("#download_link / #downloadButton", "data-scrambled-url"),
                        ("download_link.php", "Pastas públicas", "API metadados"),
                    )
                elif meta.host_id == "fuckingfast":
                    cap_rows = (
                        ("fuckingfast.net / .co", "HTMX /download?t=…", "HX-Redirect"),
                        ("ts.fuckingfast.* / dl.*", "Ignora /preview", "Turnstile / 429"),
                    )
                elif meta.host_id == "rootz":
                    cap_rows = (
                        ("rootz.so /d/<id>", "X-Page-Token API", "HEAD 0 bytes"),
                        ("R2 assinado (24h)", "Metadados JSON", "Cooldown 120s"),
                    )
                elif meta.host_id == "gofile":
                    cap_rows = (
                        ("gofile.io /d/<id>", "Guest API + X-WT", "Pastas recursivas"),
                        ("Exportar .ef2 (IDM)", "curl / aria2c", "Tutorial IDM"),
                    )
                elif meta.host_id == "transferit":
                    cap_rows = (
                        ("transfer.it /t/<id>", "Arquivos individuais", "Sem ZIP único"),
                        ("bt7 MEGA API", "AES-128-CBC nomes", "curl+openssl CTR"),
                    )
                elif meta.host_id == "datanodes":
                    cap_rows = (
                        ("datanodes.to /<id>", "API Key Premium", "Sem captcha (API)"),
                        ("Nome/tamanho exato", "Turnstile gratuito", "Sessão isolada"),
                    )
                else:
                    cap_rows = ()
                for r_idx, caps in enumerate(cap_rows):
                    cap_row = tk.Frame(card, bg=self.p["surface"])
                    cap_row.pack(anchor="w", pady=(8 if r_idx == 0 else 4, 0))
                    for cap in caps:
                        tk.Label(
                            cap_row,
                            text=cap,
                            bg=self.p["info_bg"],
                            fg=self.p["link"],
                            font=self.fonts["badge"],
                            padx=6,
                            pady=2,
                        ).pack(side="left", padx=(0, 5))

                use_row = tk.Frame(card, bg=self.p["surface"])
                use_row.pack(anchor="w", pady=(10, 0))
                FlatButton(
                    use_row,
                    text=f"Usar {meta.name} no Conversor",
                    command=lambda hid=meta.host_id: self._go_to_converter_with_host(hid),
                    variant="primary",
                    font=self.fonts["small_bold"],
                    padx=12,
                    pady=5,
                ).pack(side="left")

        return page

    # ------------------------------------------------------------------
    # Página 4: Configurações
    # ------------------------------------------------------------------
    def _build_settings_page(self, parent: tk.Misc) -> tk.Frame:
        page = tk.Frame(parent, bg=self.p["bg"], padx=16, pady=12)
        scroll = ScrollableFrame(page, bg=self.p["bg"])
        scroll.pack(fill="both", expand=True)
        body = scroll.inner

        tk.Label(
            body,
            text="Configurações",
            bg=self.p["bg"],
            fg=self.p["text"],
            font=("TkDefaultFont", 14, "bold"),
        ).pack(anchor="w")
        tk.Label(
            body,
            text=f"As preferências e o histórico ficam salvos localmente em: {self.store.data_dir}",
            bg=self.p["bg"],
            fg=self.p["text_muted"],
            font=self.fonts["small"],
        ).pack(anchor="w", pady=(2, 12))

        self._cfg_vars: dict[str, tk.Variable] = {}

        # Card Rede
        net = self._make_card(body, pad=14)
        net.pack(fill="x", pady=(0, 10))
        tk.Label(net, text="Rede e Concorrência", bg=self.p["surface"], fg=self.p["text"], font=self.fonts["heading"]).pack(anchor="w", pady=(0, 8))

        grid1 = tk.Frame(net, bg=self.p["surface"])
        grid1.pack(fill="x")

        self._add_spin_row(grid1, 0, "Timeout por requisição (segundos):", "timeout_seconds", 5, 180)
        self._add_spin_row(grid1, 1, "Requisições simultâneas (threads):", "max_workers", 1, 8)
        self._add_spin_row(grid1, 2, "Tentativas extras em erro de rede:", "retries", 0, 5)
        self._add_spin_row(grid1, 3, "Intervalo entre links (ms):", "delay_ms", 0, 10000, inc=100)

        self._add_entry_row(net, "Proxy HTTP/HTTPS (opcional, ex.: http://127.0.0.1:8080):", "proxy_url")
        ua_row = self._add_entry_row(net, "User-Agent:", "user_agent")
        FlatButton(
            ua_row,
            text="Padrão",
            command=lambda: self._cfg_vars["user_agent"].set(DEFAULT_USER_AGENT),
            variant="secondary",
            font=self.fonts["small"],
            padx=8,
            pady=3,
        ).pack(side="right", padx=(6, 0))

        # Card MediaFire
        mf = self._make_card(body, pad=14)
        mf.pack(fill="x", pady=(0, 10))
        tk.Label(mf, text="MediaFire", bg=self.p["surface"], fg=self.p["text"], font=self.fonts["heading"]).pack(anchor="w", pady=(0, 8))

        self._add_check_row(mf, "Consultar metadados via API pública (nome, tamanho, SHA-256, senha)", "fetch_metadata")
        self._add_check_row(mf, "Expandir automaticamente links de pastas públicas (/folder/)", "expand_folders")
        self._add_check_row(mf, "Incluir subpastas recursivamente ao expandir pastas", "recursive_folders")
        grid2 = tk.Frame(mf, bg=self.p["surface"])
        grid2.pack(fill="x", pady=(6, 0))
        self._add_spin_row(grid2, 0, "Limite máximo de arquivos por pasta:", "max_folder_files", 1, 5000, inc=10)

        # Card Gofile (opcional)
        gf = self._make_card(body, pad=14)
        gf.pack(fill="x", pady=(0, 10))
        tk.Label(gf, text="Gofile (opcional)", bg=self.p["surface"], fg=self.p["text"], font=self.fonts["heading"]).pack(anchor="w", pady=(0, 4))
        tk.Label(
            gf,
            text=(
                "Deixe em branco para gerar conta guest automática (use 'Copiar curl' / 'aria2c' / 'Cookie'). "
                "Se quiser colar links Gofile direto no navegador sem erro 302, informe o cookie 'accountToken' "
                "da sessão do seu próprio navegador."
            ),
            bg=self.p["surface"],
            fg=self.p["text_muted"],
            font=self.fonts["small"],
            wraplength=760,
            justify="left",
        ).pack(anchor="w", pady=(0, 4))
        gf_row = tk.Frame(gf, bg=self.p["surface"])
        gf_row.pack(fill="x", pady=(4, 0))
        tk.Label(
            gf_row,
            text="accountToken:",
            bg=self.p["surface"],
            fg=self.p["text_muted"],
            font=self.fonts["small"],
        ).pack(side="left", padx=(0, 8))
        self._cfg_vars["gofile_account_token"] = tk.StringVar()
        self._gofile_token_entry = tk.Entry(
            gf_row,
            textvariable=self._cfg_vars["gofile_account_token"],
            show="•",
            bg=self.p["input_bg"],
            fg=self.p["text"],
            insertbackground=self.p["blue"],
            relief="flat",
            highlightthickness=1,
            highlightbackground=self.p["border"],
            highlightcolor=self.p["blue"],
            font=self.fonts["mono_small"],
        )
        self._gofile_token_entry.pack(side="left", fill="x", expand=True, ipady=5)
        self._show_gofile_token_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            gf_row,
            text="Mostrar",
            variable=self._show_gofile_token_var,
            command=lambda: self._gofile_token_entry.configure(
                show="" if self._show_gofile_token_var.get() else "•"
            ),
            style="Dark.TCheckbutton",
        ).pack(side="right", padx=(8, 0))
        self._add_check_row(gf, "Mostrar janela de tutorial do IDM (.ef2) após converter Gofile", "show_gofile_tutorial")

        # Card DataNodes.to (opcional)
        dn = self._make_card(body, pad=14)
        dn.pack(fill="x", pady=(0, 10))
        tk.Label(dn, text="DataNodes.to (opcional)", bg=self.p["surface"], fg=self.p["text"], font=self.fonts["heading"]).pack(anchor="w", pady=(0, 4))
        tk.Label(
            dn,
            text=(
                "Links gratuitos do DataNodes exigem Cloudflare Turnstile (CAPTCHA) — sem API Key, "
                "o app extrai nome e tamanho reais e orienta abrir no navegador. Se você tiver uma "
                "API Key Premium (datanodes.to/account), cole abaixo para usar /api/file/direct_link "
                "sem navegador e sem captcha."
            ),
            bg=self.p["surface"],
            fg=self.p["text_muted"],
            font=self.fonts["small"],
            wraplength=760,
            justify="left",
        ).pack(anchor="w", pady=(0, 4))
        dn_row = tk.Frame(dn, bg=self.p["surface"])
        dn_row.pack(fill="x", pady=(4, 0))
        tk.Label(
            dn_row,
            text="API Key:",
            bg=self.p["surface"],
            fg=self.p["text_muted"],
            font=self.fonts["small"],
        ).pack(side="left", padx=(0, 8))
        self._cfg_vars["datanodes_api_key"] = tk.StringVar()
        self._datanodes_key_entry = tk.Entry(
            dn_row,
            textvariable=self._cfg_vars["datanodes_api_key"],
            show="•",
            bg=self.p["input_bg"],
            fg=self.p["text"],
            insertbackground=self.p["blue"],
            relief="flat",
            highlightthickness=1,
            highlightbackground=self.p["border"],
            highlightcolor=self.p["blue"],
            font=self.fonts["mono_small"],
        )
        self._datanodes_key_entry.pack(side="left", fill="x", expand=True, ipady=5)
        self._show_datanodes_key_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            dn_row,
            text="Mostrar",
            variable=self._show_datanodes_key_var,
            command=lambda: self._datanodes_key_entry.configure(
                show="" if self._show_datanodes_key_var.get() else "•"
            ),
            style="Dark.TCheckbutton",
        ).pack(side="right", padx=(8, 0))

        # Card Saída e Histórico
        out_cfg = self._make_card(body, pad=14)
        out_cfg.pack(fill="x", pady=(0, 10))
        tk.Label(out_cfg, text="Saída e Histórico", bg=self.p["surface"], fg=self.p["text"], font=self.fonts["heading"]).pack(anchor="w", pady=(0, 8))

        fmt_row = tk.Frame(out_cfg, bg=self.p["surface"])
        fmt_row.pack(fill="x", pady=4)
        tk.Label(
            fmt_row,
            text="Formato padrão do texto de saída:",
            bg=self.p["surface"],
            fg=self.p["text_muted"],
            font=self.fonts["small"],
        ).pack(side="left")
        self._cfg_vars["output_format"] = tk.StringVar()
        ttk.Combobox(
            fmt_row,
            textvariable=self._cfg_vars["output_format"],
            values=list(FORMAT_LABELS.values()),
            state="readonly",
            width=24,
            style="Dark.TCombobox",
            font=self.fonts["small"],
        ).pack(side="right")

        self._add_check_row(out_cfg, "Incluir linhas de erro/bloqueio na saída de texto por padrão", "include_errors_in_text")
        self._add_check_row(out_cfg, "Salvar histórico local de conversões", "save_history")
        grid3 = tk.Frame(out_cfg, bg=self.p["surface"])
        grid3.pack(fill="x", pady=(6, 0))
        self._add_spin_row(grid3, 0, "Máximo de itens no histórico:", "max_history_items", 50, 10000, inc=50)

        btns = tk.Frame(body, bg=self.p["bg"])
        btns.pack(fill="x", pady=(4, 16))
        FlatButton(
            btns,
            text="Salvar Configurações",
            command=self._save_settings_from_form,
            variant="primary",
            font=self.fonts["ui_bold"],
            padx=16,
            pady=7,
        ).pack(side="left")
        FlatButton(
            btns,
            text="Restaurar Padrões",
            command=self._reset_settings_defaults,
            variant="secondary",
            font=self.fonts["ui"],
            padx=12,
            pady=7,
        ).pack(side="left", padx=(8, 0))

        self._load_settings_into_form()
        return page

    def _add_spin_row(
        self, parent: tk.Misc, row: int, label: str, key: str, lo: int, hi: int, inc: int = 1
    ) -> None:
        tk.Label(
            parent,
            text=label,
            bg=self.p["surface"],
            fg=self.p["text_muted"],
            font=self.fonts["small"],
            anchor="w",
        ).grid(row=row, column=0, sticky="w", pady=4)
        var = tk.IntVar(value=0)
        self._cfg_vars[key] = var
        sp = ttk.Spinbox(
            parent,
            from_=lo,
            to=hi,
            increment=inc,
            textvariable=var,
            width=10,
            style="Dark.TSpinbox",
            font=self.fonts["small"],
        )
        sp.grid(row=row, column=1, sticky="e", padx=(16, 0), pady=4)
        parent.columnconfigure(0, weight=1)

    def _add_entry_row(self, parent: tk.Misc, label: str, key: str) -> tk.Frame:
        tk.Label(
            parent,
            text=label,
            bg=self.p["surface"],
            fg=self.p["text_muted"],
            font=self.fonts["small"],
        ).pack(anchor="w", pady=(8, 2))
        row = tk.Frame(parent, bg=self.p["surface"])
        row.pack(fill="x")
        var = tk.StringVar()
        self._cfg_vars[key] = var
        ent = tk.Entry(
            row,
            textvariable=var,
            bg=self.p["input_bg"],
            fg=self.p["text"],
            insertbackground=self.p["blue"],
            relief="flat",
            highlightthickness=1,
            highlightbackground=self.p["border"],
            highlightcolor=self.p["blue"],
            font=self.fonts["mono_small"],
        )
        ent.pack(side="left", fill="x", expand=True, ipady=5)
        return row

    def _add_check_row(self, parent: tk.Misc, label: str, key: str) -> None:
        var = tk.BooleanVar()
        self._cfg_vars[key] = var
        ttk.Checkbutton(
            parent, text=label, variable=var, style="Dark.TCheckbutton"
        ).pack(anchor="w", pady=3)

    def _load_settings_into_form(self) -> None:
        s = self.settings
        self._cfg_vars["timeout_seconds"].set(s.timeout_seconds)
        self._cfg_vars["max_workers"].set(s.max_workers)
        self._cfg_vars["retries"].set(s.retries)
        self._cfg_vars["delay_ms"].set(s.delay_ms)
        self._cfg_vars["proxy_url"].set(s.proxy_url)
        self._cfg_vars["user_agent"].set(s.user_agent)
        self._cfg_vars["fetch_metadata"].set(s.fetch_metadata)
        self._cfg_vars["expand_folders"].set(s.expand_folders)
        self._cfg_vars["recursive_folders"].set(s.recursive_folders)
        self._cfg_vars["max_folder_files"].set(s.max_folder_files)
        self._cfg_vars["output_format"].set(FORMAT_LABELS.get(s.output_format, FORMAT_LABELS["direct_only"]))
        self._cfg_vars["include_errors_in_text"].set(s.include_errors_in_text)
        self._cfg_vars["save_history"].set(s.save_history)
        self._cfg_vars["max_history_items"].set(s.max_history_items)
        self._cfg_vars["gofile_account_token"].set(s.gofile_account_token)
        self._cfg_vars["show_gofile_tutorial"].set(s.show_gofile_tutorial)
        self._cfg_vars["datanodes_api_key"].set(s.datanodes_api_key)

    def _save_settings_from_form(self) -> None:
        try:
            updated = AppSettings(
                timeout_seconds=int(self._cfg_vars["timeout_seconds"].get()),
                max_workers=int(self._cfg_vars["max_workers"].get()),
                retries=int(self._cfg_vars["retries"].get()),
                delay_ms=int(self._cfg_vars["delay_ms"].get()),
                proxy_url=str(self._cfg_vars["proxy_url"].get()).strip(),
                user_agent=str(self._cfg_vars["user_agent"].get()).strip() or DEFAULT_USER_AGENT,
                fetch_metadata=bool(self._cfg_vars["fetch_metadata"].get()),
                expand_folders=bool(self._cfg_vars["expand_folders"].get()),
                recursive_folders=bool(self._cfg_vars["recursive_folders"].get()),
                max_folder_files=int(self._cfg_vars["max_folder_files"].get()),
                output_format=LABEL_TO_FORMAT.get(
                    str(self._cfg_vars["output_format"].get()), "direct_only"
                ),
                include_errors_in_text=bool(self._cfg_vars["include_errors_in_text"].get()),
                save_history=bool(self._cfg_vars["save_history"].get()),
                max_history_items=int(self._cfg_vars["max_history_items"].get()),
                last_host=self._selected_host_id(),
                gofile_account_token=str(self._cfg_vars["gofile_account_token"].get()).strip(),
                show_gofile_tutorial=bool(self._cfg_vars["show_gofile_tutorial"].get()),
                datanodes_api_key=str(self._cfg_vars["datanodes_api_key"].get()).strip(),
            ).normalized()
        except (ValueError, tk.TclError):
            messagebox.showerror("Valores inválidos", "Verifique os campos numéricos.", parent=self.root)
            return

        self.settings = updated
        self.store.save_settings(self.settings)

        # Sincroniza controles rápidos do Conversor
        self.expand_folders_var.set(self.settings.expand_folders)
        self.fetch_meta_var.set(self.settings.fetch_metadata)
        self.include_errors_var.set(self.settings.include_errors_in_text)
        self.output_format_var.set(FORMAT_LABELS[self.settings.output_format])
        self._render_text_output()
        self._set_status("✓ Configurações salvas com sucesso.", 3500)

    def _reset_settings_defaults(self) -> None:
        if not messagebox.askyesno(
            "Restaurar padrões", "Deseja restaurar todas as configurações para o padrão?", parent=self.root
        ):
            return
        self.settings = AppSettings()
        self.store.save_settings(self.settings)
        self._load_settings_into_form()
        self.expand_folders_var.set(self.settings.expand_folders)
        self.fetch_meta_var.set(self.settings.fetch_metadata)
        self.include_errors_var.set(self.settings.include_errors_in_text)
        self.output_format_var.set(FORMAT_LABELS[self.settings.output_format])
        self._set_status("Configurações restauradas para o padrão.", 3500)

    # ------------------------------------------------------------------
    # Página 5: Termos e Sobre
    # ------------------------------------------------------------------
    def _build_terms_page(self, parent: tk.Misc) -> tk.Frame:
        page = tk.Frame(parent, bg=self.p["bg"], padx=16, pady=12)
        scroll = ScrollableFrame(page, bg=self.p["bg"])
        scroll.pack(fill="both", expand=True)
        body = scroll.inner

        card = self._make_card(body, pad=20)
        card.pack(fill="x", pady=(0, 14))

        tk.Label(
            card,
            text=f"Sobre e Termos de Uso — {APP_NAME}",
            bg=self.p["surface"],
            fg=self.p["text"],
            font=("TkDefaultFont", 14, "bold"),
        ).pack(anchor="w")

        sections = [
            (
                "1. Natureza da Ferramenta (Somente Texto)",
                "O aplicativo atua exclusivamente como utilitário técnico local para resolver links públicos fornecidos "
                "pelo usuário em URLs diretas exibidas em texto. Não hospedamos, armazenamos, indexamos ou distribuímos "
                "arquivos, e nenhum download é iniciado automaticamente.",
            ),
            (
                "2. Responsabilidade do Usuário",
                "Você é inteiramente responsável pelos links que consulta e pelo cumprimento das leis aplicáveis, "
                "incluindo direitos autorais e propriedade intelectual, bem como pelos termos de serviço de cada plataforma.",
            ),
            (
                "3. Expiração e Limitações de Hosts",
                "Links diretos gerados (como download*.mediafire.com, ts/dl.fuckingfast.*, R2 do rootz.so, "
                "file-*.gofile.io, gfs*.userstorage.mega.co.nz do transfer.it e tunnel*.dlproxy.uk / s*.datanodes.to) "
                "costumam ser temporários, exigir cookie de sessão (Gofile), decifragem AES-128-CTR (Transfer.it) "
                "ou verificação Turnstile / API Key Premium (DataNodes). Os hosts podem alterar seus layouts "
                "ou ativar verificações/limites sem aviso prévio.",
            ),
            (
                "4. Sem Garantia / Licença MIT",
                'O software é fornecido "tal como está", sob licença MIT. Use por sua conta e risco.',
            ),
        ]

        for heading, text in sections:
            tk.Label(
                card,
                text=heading,
                bg=self.p["surface"],
                fg=self.p["blue"],
                font=self.fonts["heading"],
            ).pack(anchor="w", pady=(14, 3))
            tk.Label(
                card,
                text=text,
                bg=self.p["surface"],
                fg=self.p["text_muted"],
                font=self.fonts["ui"],
                wraplength=920,
                justify="left",
            ).pack(anchor="w")

        btn_row = tk.Frame(card, bg=self.p["surface"])
        btn_row.pack(anchor="w", pady=(16, 0))
        FlatButton(
            btn_row,
            text="Ir para o Conversor",
            command=lambda: self._show_page("converter"),
            variant="primary",
            font=self.fonts["ui_bold"],
            padx=18,
            pady=7,
        ).pack(side="left")

        return page

    # ------------------------------------------------------------------
    # Menus de contexto e atalhos
    # ------------------------------------------------------------------
    def _bind_shortcuts(self) -> None:
        def _run_convert(_event: tk.Event | None = None) -> str:
            self._start_conversion()
            return "break"

        self.root.bind("<Control-Return>", _run_convert)
        self.root.bind("<Control-KP_Enter>", _run_convert)
        self.input_text.bind("<Control-Return>", _run_convert)
        self.input_text.bind("<Control-KP_Enter>", _run_convert)
        self.root.bind("<Control-l>", lambda _e: self._clear_input() if self._current_page == "converter" else None)

    def _set_convert_buttons_enabled(self, enabled: bool) -> None:
        self.convert_btn.set_enabled(enabled)
        self.top_convert_btn.set_enabled(enabled)

    def _build_input_context_menu(self) -> None:
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="Colar", command=self._paste_input)
        menu.add_command(label="Copiar", command=lambda: self.input_text.event_generate("<<Copy>>"))
        menu.add_command(label="Recortar", command=lambda: self.input_text.event_generate("<<Cut>>"))
        menu.add_separator()
        menu.add_command(label="Selecionar tudo", command=self._select_all_input)
        menu.add_command(label="Limpar", command=self._clear_input)
        self.input_text.bind("<Button-3>", lambda e: menu.tk_popup(e.x_root, e.y_root))

    def _build_output_context_menu(self) -> None:
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="Copiar seleção", command=lambda: self._copy_selection_from_text(self.output_text))
        menu.add_command(label="Copiar todos os links diretos", command=self._copy_all_direct)
        menu.add_command(label="Copiar todo o texto exibido", command=self._copy_displayed_text)
        menu.add_separator()
        menu.add_command(label="Selecionar tudo", command=self._select_all_output)
        self.output_text.bind("<Button-3>", lambda e: menu.tk_popup(e.x_root, e.y_root))

    def _build_tree_context_menu(self) -> None:
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="Copiar link(s) direto(s)", command=self._copy_selected_tree_links)
        menu.add_command(label="Copiar link(s) original(is)", command=self._copy_selected_tree_originals)
        menu.add_command(label="Copiar nome(s) do(s) arquivo(s)", command=self._copy_selected_tree_names)
        menu.add_command(label="Copiar SHA-256", command=self._copy_selected_tree_sha)
        menu.add_separator()
        menu.add_command(label="Abrir página original no navegador", command=self._open_selected_original_page)
        self.tree.bind("<Button-3>", lambda e: self._popup_tree_menu(e, menu))

    def _popup_tree_menu(self, event: tk.Event, menu: tk.Menu) -> None:
        iid = self.tree.identify_row(event.y)
        if iid and iid not in self.tree.selection():
            self.tree.selection_set(iid)
        menu.tk_popup(event.x_root, event.y_root)

    def _readonly_key_guard(self, event: tk.Event) -> str | None:
        # Permite navegação, seleção, Ctrl+C e Ctrl+A; bloqueia digitação acidental
        nav_keys = {
            "Left", "Right", "Up", "Down", "Home", "End", "Prior", "Next",
            "Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R",
        }
        if event.keysym in nav_keys:
            return None
        ctrl = bool(event.state & 0x4) or bool(event.state & 0x8)
        if ctrl and event.keysym.lower() in ("c", "a"):
            if event.keysym.lower() == "a":
                self._select_all_output()
                return "break"
            return None
        return "break"

    # ------------------------------------------------------------------
    # Helpers de entrada / placeholder
    # ------------------------------------------------------------------
    def _selected_host_id(self) -> str:
        return self._label_to_host_id.get(self.host_var.get(), "auto")

    def _go_to_converter_with_host(self, host_id: str) -> None:
        label = self._host_id_to_label.get(host_id)
        if label:
            self.host_var.set(label)
            self._on_host_change()
        self._show_page("converter")
        self.input_text.focus_set()

    def _on_host_change(self, _event: tk.Event | None = None) -> None:
        hid = self._selected_host_id()
        self._update_datanodes_banner()
        active_names = ", ".join(r.meta.name for r in self.registry.active_resolvers())
        if hid == "auto":
            active_count = len(self.registry.active_resolvers())
            self.host_badge.configure(
                text="● Auto-detecção ativa", bg=self.p["success_bg"], fg=self.p["success"]
            )
            self.host_hint_var.set(f"{active_count} hosts ativos • Veja a aba Hosts")
            return
        resolver = self.registry.get(hid)
        if resolver:
            self.host_badge.configure(
                text=f"● {resolver.meta.name} ativo", bg=self.p["success_bg"], fg=self.p["success"]
            )
            if hid == "mediafire":
                self.host_hint_var.set("Suporta /file/, /download/, /?<key> e /folder/")
            elif hid == "fuckingfast":
                self.host_hint_var.set("Suporta fuckingfast.net e fuckingfast.co (HTMX / HX-Redirect)")
            elif hid == "rootz":
                self.host_hint_var.set("Suporta rootz.so/d/<id> (API + link R2 assinado 24h)")
            elif hid == "gofile":
                self.host_hint_var.set("Suporta gofile.io/d/<id> (arquivos e pastas públicas via API)")
            elif hid == "transferit":
                self.host_hint_var.set("Suporta transfer.it/t/<id> (arquivos individuais — AES-128-CTR)")
            elif hid == "datanodes":
                self.host_hint_var.set("Ferramenta externa: ferramentas\\datanodes\\start.bat")
            elif hid == "pixeldrain":
                self.host_hint_var.set("Suporta arquivos /u e listas /l (expansão automática)")
            elif hid == "megaup":
                self.host_hint_var.set("Suporta megaup.net/<id>/<nome> (nome, tamanho e link de download)")
            else:
                self.host_hint_var.set(resolver.meta.description[:60])
        else:
            self.host_badge.configure(
                text="● Em breve", bg=self.p["warn_bg"], fg=self.p["warn"]
            )
            self.host_hint_var.set(f"Host ainda não implementado — ativos: {active_names}.")

    def _set_placeholder(self) -> None:
        raw = self.input_text.get("1.0", "end-1c")
        if not raw.strip():
            self._placeholder_active = True
            self.input_text.delete("1.0", "end")
            self.input_text.insert("1.0", PLACEHOLDER_TEXT)
            self.input_text.configure(fg=self.p["text_dim"])
            self._update_input_count()

    def _clear_placeholder(self) -> None:
        if self._placeholder_active:
            self._placeholder_active = False
            self.input_text.delete("1.0", "end")
            self.input_text.configure(fg=self.p["text"])

    def _on_input_focus_in(self, _event: tk.Event) -> None:
        self._clear_placeholder()

    def _on_input_focus_out(self, _event: tk.Event) -> None:
        self._set_placeholder()

    def _on_input_pasted(self) -> None:
        if self._placeholder_active:
            content = self.input_text.get("1.0", "end-1c").replace(PLACEHOLDER_TEXT, "").strip()
            self._placeholder_active = False
            self.input_text.delete("1.0", "end")
            self.input_text.configure(fg=self.p["text"])
            if content:
                self.input_text.insert("1.0", content)
        self._update_input_count()

    def _get_raw_input(self) -> str:
        if self._placeholder_active:
            return ""
        return self.input_text.get("1.0", "end-1c")

    def _update_input_count(self) -> None:
        raw = self._get_raw_input()
        urls, dupes = parse_input_lines(raw, deduplicate=True)
        n = len(urls)
        label = f"{n} link" if n == 1 else f"{n} links"
        if dupes:
            label += f" ({dupes} dup. ignorado)" if dupes == 1 else f" ({dupes} dup. ignorados)"
        self.input_count_var.set(label)
        self._update_datanodes_banner()

    def _paste_input(self) -> None:
        try:
            clip = self.root.clipboard_get()
        except tk.TclError:
            self._set_status("Área de transferência vazia.", 2500)
            return
        self._clear_placeholder()
        cur = self.input_text.get("1.0", "end-1c")
        prefix = "\n" if cur and not cur.endswith("\n") else ""
        self.input_text.insert("end", prefix + clip.strip() + "\n")
        self._update_input_count()
        self._set_status("Links colados da área de transferência.", 2500)

    def _import_txt(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root,
            title="Importar lista de links (.txt)",
            filetypes=[("Arquivos de texto", "*.txt"), ("Todos os arquivos", "*.*")],
        )
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                content = fh.read()
        except OSError as exc:
            messagebox.showerror("Erro ao abrir arquivo", str(exc), parent=self.root)
            return
        self._clear_placeholder()
        self.input_text.delete("1.0", "end")
        self.input_text.insert("1.0", content)
        self._update_input_count()
        self._set_status(f"Importado: {path}", 3500)

    def _fill_example(self) -> None:
        self._clear_placeholder()
        self.input_text.delete("1.0", "end")
        self.input_text.insert(
            "1.0",
            "https://www.mediafire.com/file/abc123def456/exemplo_parte1.rar/file\n"
            "https://fuckingfast.net/xyz789abc012#exemplo_parte2.rar\n"
            "https://www.rootz.so/d/ab12C\n"
            "https://gofile.io/d/Demo1234\n"
            "https://transfer.it/t/Demo1234AbCd\n"
            "https://datanodes.to/AbCd1234EfGh/exemplo_parte3.rar\n",
        )
        self._update_input_count()
        self._set_status("Exemplos sintéticos inseridos — substitua pelos seus links reais.", 4000)

    def _clear_input(self) -> None:
        self._placeholder_active = False
        self.input_text.delete("1.0", "end")
        self.input_text.configure(fg=self.p["text"])
        self._set_placeholder()
        self._set_status("Entrada limpa.", 2000)

    def _select_all_input(self) -> None:
        self.input_text.tag_add("sel", "1.0", "end-1c")
        self.input_text.focus_set()

    def _select_all_output(self) -> None:
        self.output_text.tag_add("sel", "1.0", "end-1c")
        self.output_text.focus_set()

    # ------------------------------------------------------------------
    # Conversão em background (thread-safe via Queue)
    # ------------------------------------------------------------------
    def _start_conversion(self) -> None:
        if self._is_running:
            return
        raw = self._get_raw_input()
        urls, dupes = parse_input_lines(raw, deduplicate=True)
        if not urls:
            messagebox.showwarning(
                "Nenhum link informado",
                "Cole pelo menos 1 link do MediaFire, FuckingFast, Rootz, Gofile, Transfer.it ou DataNodes (1 por linha) antes de converter.",
                parent=self.root,
            )
            return

        host_mode = self._selected_host_id()

        # DataNodes é delegado à ferramenta externa em
        # ferramentas/datanodes/start.bat; nunca é processado por este app.
        datanodes_urls = [u for u in urls if "datanodes.to" in u.lower()]
        if host_mode == "datanodes":
            self._update_datanodes_banner()
            self._set_status(
                "DataNodes é externo. Use o botão ABRIR DATANODES.", 5000
            )
            return
        if datanodes_urls:
            urls = [u for u in urls if "datanodes.to" not in u.lower()]
            self._update_datanodes_banner()
            if not urls:
                self._set_status(
                    "Links DataNodes são processados pela ferramenta externa. "
                    "Use o botão ABRIR DATANODES.",
                    5000,
                )
                return

        # Aplica toggles rápidos da tela principal numa cópia das configurações
        run_settings = AppSettings.from_dict(self.settings.to_dict())
        run_settings.expand_folders = bool(self.expand_folders_var.get())
        run_settings.fetch_metadata = bool(self.fetch_meta_var.get())
        run_settings.normalized()

        self.results = []
        self._result_by_iid.clear()
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self._update_cooldown_banner(running=True)
        self._update_gofile_banner()
        self._update_transferit_banner()
        self._update_datanodes_banner()
        self.detail_bar_var.set("Convertendo... os resultados aparecerão aqui conforme concluírem.")

        self._is_running = True
        self._cancel_event.clear()
        self._set_convert_buttons_enabled(False)
        self.cancel_btn.set_enabled(True)
        self.progress_var.set(0.0)
        dup_txt = f" ({dupes} duplicado(s) removido(s))" if dupes else ""
        self.summary_var.set(f"0 / {len(urls)} processados")
        self._set_status(f"Convertendo {len(urls)} link(s){dup_txt}... (modo somente texto)")
        self._render_text_output(running=True)

        def _bg() -> None:
            def on_result(item: ConversionResult, done: int, total: int) -> None:
                self._event_queue.put(("result", item, done, total))

            try:
                ordered = self.engine.convert_batch(
                    urls=urls,
                    host_mode=host_mode,
                    settings=run_settings,
                    cancel_event=self._cancel_event,
                    on_result=on_result,
                )
                self._event_queue.put(("done", ordered, self._cancel_event.is_set()))
            except Exception as exc:
                self._event_queue.put(("fatal", str(exc)))

        self._worker_thread = threading.Thread(target=_bg, daemon=True)
        self._worker_thread.start()

    def _cancel_conversion(self) -> None:
        if self._is_running:
            self._cancel_event.set()
            self.cancel_btn.set_enabled(False)
            self._set_status("Cancelando requisições em andamento...")

    def _drain_queue(self) -> None:
        try:
            while True:
                msg = self._event_queue.get_nowait()
                kind = msg[0]
                if kind == "result":
                    _, item, done, total = msg
                    self.results.append(item)
                    self._append_tree_row(item)
                    self._render_text_output(running=True)
                    pct = (done / total * 100.0) if total else 100.0
                    self.progress_var.set(pct)
                    self._update_summary(done, total)
                elif kind == "done":
                    _, ordered, was_cancelled = msg
                    self._finish_conversion(ordered, was_cancelled)
                elif kind == "cooldown_tick":
                    _, remaining, pending_n = msg
                    lbl = "link" if pending_n == 1 else "links"
                    txt = (
                        f"⏳ Cooldown do host: aguardando {remaining}s para tentar "
                        f"{pending_n} {lbl} pendente(s)..."
                    )
                    self.cooldown_msg_var.set(txt)
                    self._set_status(txt)
                elif kind == "cooldown_merged":
                    _, partial_merged = msg
                    self.results = partial_merged
                    self._rebuild_tree()
                    self._render_text_output(running=True)
                    self._update_summary(
                        sum(1 for r in partial_merged if r.status != ConversionStatus.RATE_LIMITED),
                        len(partial_merged),
                    )
                elif kind == "cooldown_done":
                    _, merged, was_cancelled = msg
                    self._finish_conversion(merged, was_cancelled)
                elif kind == "fatal":
                    _, err = msg
                    self._is_running = False
                    self._set_convert_buttons_enabled(True)
                    self.cancel_btn.set_enabled(False)
                    self._update_cooldown_banner(running=False)
                    self._set_status(f"Erro fatal: {err}")
                    messagebox.showerror("Erro", err, parent=self.root)
        except queue.Empty:
            pass
        finally:
            self.root.after(60, self._drain_queue)

    def _finish_conversion(self, ordered: list[ConversionResult], was_cancelled: bool) -> None:
        self._is_running = False
        self._set_convert_buttons_enabled(True)
        self.cancel_btn.set_enabled(False)
        self.progress_var.set(100.0 if not was_cancelled else self.progress_var.get())

        # Reordena tabela/saída para bater exatamente com a ordem das linhas de entrada
        self.results = ordered
        self._rebuild_tree()
        self._render_text_output(running=False)
        self._update_cooldown_banner(running=False)
        self._update_gofile_banner()
        self._update_transferit_banner()
        self._update_datanodes_banner()

        ok_n = sum(1 for r in ordered if r.is_ok)
        rate_n = sum(1 for r in ordered if r.status == ConversionStatus.RATE_LIMITED)
        cf_n = sum(1 for r in ordered if r.status == ConversionStatus.BLOCKED)
        blocked_n = rate_n + cf_n
        err_n = len(ordered) - ok_n - blocked_n
        err_lbl = "erro" if err_n == 1 else "erros"
        self.summary_var.set(f"{ok_n} ok  •  {blocked_n} CF/429  •  {err_n} {err_lbl}")

        if self.settings.save_history and ordered:
            to_save = [r for r in ordered if r.status != ConversionStatus.CANCELLED]
            if to_save:
                self.history.extend(to_save)
                self.history = self.history[-self.settings.max_history_items :]
                try:
                    self.store.save_history(self.history, self.settings.max_history_items)
                except Exception:
                    pass

        if was_cancelled:
            self._set_status(f"Conversão cancelada. {ok_n} link(s) direto(s) obtido(s).")
        elif ok_n > 0 and blocked_n == 0 and err_n == 0:
            self._set_status(f"✓ Concluído! {ok_n} link(s) direto(s) pronto(s) em texto.")
        elif rate_n > 0:
            self._set_status(
                f"{ok_n} ok, {rate_n} em cooldown (429). Use 'Aguardar e tentar 429'."
            )
        elif cf_n > 0:
            self._set_status(
                f"Concluído com aviso: {ok_n} ok, {cf_n} bloqueado(s) pelo Cloudflare, {err_n} erro(s)."
            )
        else:
            self._set_status(f"Concluído: {ok_n} ok, {err_n} erro(s). Veja a aba Detalhes.")

        if (
            not was_cancelled
            and self.settings.show_gofile_tutorial
            and any(r.is_ok and r.host_id == "gofile" and r.cookie_header for r in ordered)
        ):
            self.root.after(150, self._show_gofile_tutorial_dialog)

    def _update_cooldown_banner(self, running: bool = False) -> None:
        pending = [r for r in self.results if r.status == ConversionStatus.RATE_LIMITED]
        if not pending:
            if self.cooldown_banner.winfo_manager():
                self.cooldown_banner.pack_forget()
            return
        if not self.cooldown_banner.winfo_manager():
            self.cooldown_banner.pack(side="bottom", fill="x", pady=(8, 0), before=self.out_body)
        if running:
            self.cooldown_retry_btn.set_enabled(False)
            return
        self.cooldown_retry_btn.set_enabled(True)
        min_wait = min((r.retry_after or 120) for r in pending)
        lbl = "link" if len(pending) == 1 else "links"
        self.cooldown_msg_var.set(
            f"⏳ {len(pending)} {lbl} em cooldown (Limite 429 — ~{min_wait}s). "
            'Itens com erro ficam ocultos em "Somente links diretos".'
        )

    def _gofile_cookie_results(self) -> list[ConversionResult]:
        return [r for r in self.results if r.is_ok and r.cookie_header]

    def _update_gofile_banner(self) -> None:
        gf_items = self._gofile_cookie_results()
        if not gf_items:
            if self.gofile_banner.winfo_manager():
                self.gofile_banner.pack_forget()
            return
        if not self.gofile_banner.winfo_manager():
            self.gofile_banner.pack(side="bottom", fill="x", pady=(6, 0), before=self.out_body)
        if self.settings.gofile_account_token:
            self.gofile_msg_var.set(
                f"🔑 Gofile ({len(gf_items)} link(s)) com seu accountToken ativo:"
            )
        else:
            self.gofile_msg_var.set(
                f"🔑 Gofile ({len(gf_items)} link(s)): exige Cookie accountToken (sem cookie dá 302):"
            )

    def _export_gofile_ef2(self) -> None:
        items = self._gofile_cookie_results()
        if not items:
            self._set_status("Nenhum link do Gofile com cookie para exportar.", 2500)
            return
        path = filedialog.asksaveasfilename(
            parent=self.root,
            title="Exportar arquivo .ef2 para o IDM",
            defaultextension=".ef2",
            initialfile="gofile_idm.ef2",
            filetypes=[("IDM Export File", "*.ef2"), ("Todos os arquivos", "*.*")],
        )
        if not path:
            return
        try:
            export_ef2(path, items)
        except OSError as exc:
            messagebox.showerror("Erro ao salvar .ef2", str(exc), parent=self.root)
            return
        self._set_status(
            f"✓ Salvo .ef2 ({len(items)} link(s), CRLF UTF-8 sem BOM). No IDM: Tarefas → Importar → De arquivo de exportação do IDM.",
            6000,
        )
        messagebox.showinfo(
            "Arquivo .ef2 salvo",
            f"{len(items)} link(s) salvo(s) em:\n{path}\n\n"
            "Formato: UTF-8 sem BOM, quebras de linha CRLF (\\r\\n) exatas.\n\n"
            "No IDM:\nTarefas → Importar → De arquivo de exportação do IDM",
            parent=self.root,
        )

    def _copy_gofile_curl(self) -> None:
        items = self._gofile_cookie_results()
        if not items:
            return
        self._write_clipboard(
            "\n".join(format_curl_command(r) for r in items),
            f"✓ {len(items)} comando(s) curl do Gofile copiado(s) (com Cookie).",
        )

    def _copy_gofile_aria2c(self) -> None:
        items = self._gofile_cookie_results()
        if not items:
            return
        self._write_clipboard(
            "\n".join(format_aria2c_command(r) for r in items),
            f"✓ {len(items)} comando(s) aria2c do Gofile copiado(s) (com Cookie).",
        )

    def _copy_gofile_cookie(self) -> None:
        items = self._gofile_cookie_results()
        if not items:
            return
        unique_cookies = list(dict.fromkeys(r.cookie_header for r in items if r.cookie_header))
        self._write_clipboard(
            "\n".join(unique_cookies),
            f"✓ Cookie do Gofile copiado ({unique_cookies[0][:26]}...).",
        )

    def _center_popup(self, win: tk.Toplevel, width: int, height: int) -> None:
        self.root.update_idletasks()
        rx = self.root.winfo_rootx()
        ry = self.root.winfo_rooty()
        rw = self.root.winfo_width() or 1140
        rh = self.root.winfo_height() or 770
        x = rx + max(0, (rw - width) // 2)
        y = ry + max(0, (rh - height) // 2)
        win.geometry(f"{width}x{height}+{x}+{y}")

    def _show_gofile_tutorial_dialog(self, force: bool = False) -> None:
        if not force and not self.settings.show_gofile_tutorial:
            return
        existing = getattr(self, "_gofile_tut_win", None)
        if existing is not None and existing.winfo_exists():
            existing.lift()
            existing.focus_set()
            return

        win = tk.Toplevel(self.root)
        self._gofile_tut_win = win
        win.title("Tutorial rápido — Gofile no IDM")
        win.configure(bg=self.p["surface"])
        win.resizable(False, False)
        win.transient(self.root)
        self._center_popup(win, 490, 275)

        dont_show_var = tk.BooleanVar(value=not self.settings.show_gofile_tutorial)

        def _persist_and_close() -> None:
            if not force or dont_show_var.get() != (not self.settings.show_gofile_tutorial):
                self.settings.show_gofile_tutorial = not bool(dont_show_var.get())
                try:
                    self.store.save_settings(self.settings)
                except Exception:
                    pass
                if "show_gofile_tutorial" in self._cfg_vars:
                    self._cfg_vars["show_gofile_tutorial"].set(self.settings.show_gofile_tutorial)
            if win.winfo_exists():
                win.destroy()

        win.protocol("WM_DELETE_WINDOW", _persist_and_close)
        win.bind("<Escape>", lambda _e: _persist_and_close())

        body = tk.Frame(win, bg=self.p["surface"], padx=18, pady=14)
        body.pack(fill="both", expand=True)

        tk.Label(
            body,
            text="Como baixar links do Gofile no IDM",
            bg=self.p["surface"],
            fg=self.p["text"],
            font=self.fonts["heading"],
            anchor="w",
        ).pack(fill="x", pady=(0, 8))

        card = tk.Frame(
            body,
            bg=self.p["info_bg"],
            highlightthickness=1,
            highlightbackground=self.p["blue"],
            padx=12,
            pady=10,
        )
        card.pack(fill="x", pady=(0, 10))
        steps = (
            "1. No banner azul abaixo da saída, clique em \"Exportar .ef2 (IDM)\"\n"
            "    e salve o arquivo (ex.: gofile_idm.ef2).\n\n"
            "2. No IDM, acesse:\n"
            "    Tarefas → Importar → De arquivo de exportação do IDM\n\n"
            "3. Selecione o gofile_idm.ef2 e inicie o download\n"
            "    (os links já entram com o Cookie necessário)."
        )
        tk.Label(
            card,
            text=steps,
            bg=self.p["info_bg"],
            fg=self.p["link"],
            font=self.fonts["small"],
            justify="left",
            anchor="w",
        ).pack(fill="x")

        ttk.Checkbutton(
            body,
            text="Não mostrar novamente (reative em Configurações ou no botão '?')",
            variable=dont_show_var,
            style="Dark.TCheckbutton",
        ).pack(anchor="w", pady=(0, 10))

        foot = tk.Frame(body, bg=self.p["surface"])
        foot.pack(fill="x")
        FlatButton(
            foot,
            text="Fechar",
            command=_persist_and_close,
            variant="secondary",
            font=self.fonts["small"],
            padx=12,
            pady=5,
        ).pack(side="right")
        FlatButton(
            foot,
            text="Exportar .ef2 agora",
            command=lambda: (_persist_and_close(), self._export_gofile_ef2()),
            variant="primary",
            font=self.fonts["small_bold"],
            padx=12,
            pady=5,
        ).pack(side="right", padx=(0, 8))

    def _transferit_crypto_results(self) -> list[ConversionResult]:
        return [r for r in self.results if r.is_ok and r.crypto_info]

    def _update_transferit_banner(self) -> None:
        items = self._transferit_crypto_results()
        if not items:
            if self.transferit_banner.winfo_manager():
                self.transferit_banner.pack_forget()
            return
        if not self.transferit_banner.winfo_manager():
            self.transferit_banner.pack(side="bottom", fill="x", pady=(6, 0), before=self.out_body)
        self.transferit_msg_var.set(
            f"🔒 Transfer.it ({len(items)} arq. individuais): CDN usa AES-128-CTR "
            "(IDM direto baixa ilegível):"
        )

    def _copy_transferit_decrypt(self) -> None:
        items = self._transferit_crypto_results()
        if not items:
            return
        self._write_clipboard(
            "\n".join(format_decrypt_command(r) for r in items),
            f"✓ {len(items)} comando(s) curl+openssl copiado(s)!",
        )

    def _copy_transferit_keys(self) -> None:
        items = self._transferit_crypto_results()
        if not items:
            return
        payload = [
            {
                "filename": r.filename,
                "size_bytes": r.size_bytes,
                "node": r.file_info.quickkey if r.file_info else "",
                "url": r.direct_url,
                **(r.crypto_info or {}),
            }
            for r in items
        ]
        self._write_clipboard(
            json.dumps(payload, indent=2, ensure_ascii=False),
            f"✓ Chaves AES-128-CTR de {len(items)} arquivo(s) copiadas em JSON!",
        )

    def _show_transferit_tutorial_dialog(self) -> None:
        win = tk.Toplevel(self.root)
        win.title("Como baixar arquivos do Transfer.it")
        win.configure(bg=self.p["surface"])
        win.resizable(False, False)
        win.transient(self.root)
        self._center_popup(win, 500, 260)
        win.bind("<Escape>", lambda _e: win.destroy())

        body = tk.Frame(win, bg=self.p["surface"], padx=18, pady=14)
        body.pack(fill="both", expand=True)

        tk.Label(
            body,
            text="Por que o Transfer.it precisa de curl+openssl ou navegador?",
            bg=self.p["surface"],
            fg=self.p["text"],
            font=self.fonts["heading"],
            anchor="w",
        ).pack(fill="x", pady=(0, 8))

        card = tk.Frame(
            body,
            bg=self.p["warn_bg"],
            highlightthickness=1,
            highlightbackground=self.p["warn"],
            padx=12,
            pady=10,
        )
        card.pack(fill="x", pady=(0, 12))
        tk.Label(
            card,
            text=(
                "O Transfer.it usa a infraestrutura criptografada do MEGA: os links\n"
                "individuais entregam bytes cifrados em AES-128-CTR. Se colados\n"
                "direto no IDM ou navegador, o arquivo .rar baixa ilegível.\n\n"
                "• Opção A (rápida): clique em \"Copiar curl+openssl\" e cole no\n"
                "  terminal (Git Bash / Linux / macOS) — baixa e decifra em streaming.\n"
                "• Opção B: use \"Abrir página original\" para baixar arquivo por arquivo\n"
                "  no navegador (onde o site decifra automaticamente)."
            ),
            bg=self.p["warn_bg"],
            fg=self.p["warn"],
            font=self.fonts["small"],
            justify="left",
            anchor="w",
        ).pack(fill="x")

        FlatButton(
            body,
            text="Fechar",
            command=win.destroy,
            variant="primary",
            font=self.fonts["small_bold"],
            padx=14,
            pady=5,
        ).pack(side="right")

    def _blocked_datanodes_results(self) -> list[ConversionResult]:
        return [
            r
            for r in self.results
            if r.host_id == "datanodes" and r.status == ConversionStatus.BLOCKED
        ]

    def _update_datanodes_banner(self) -> None:
        if not hasattr(self, "dn_input_overlay") or not hasattr(self, "dn_external_btn"):
            return
        raw = self._get_raw_input().lower() if hasattr(self, "input_text") else ""
        show = self._selected_host_id() == "datanodes" or "datanodes.to" in raw
        if show:
            # place cobre completamente a caixa de entrada de links.
            self.dn_input_overlay.place(relx=0, rely=0, relwidth=1, relheight=1)
            self.dn_input_overlay.lift()
            self.dn_external_btn.set_enabled(True)
        else:
            self.dn_input_overlay.place_forget()
        # O banner antigo de resultado não é usado no modo externo.
        if hasattr(self, "datanodes_banner") and self.datanodes_banner.winfo_manager():
            self.datanodes_banner.pack_forget()

    def _external_datanodes_bat(self) -> Path:
        app_root = Path(__file__).resolve().parents[2]
        return app_root / "ferramentas" / "datanodes" / "start.bat"

    def _launch_external_datanodes(self) -> None:
        bat = self._external_datanodes_bat()
        if not bat.is_file():
            messagebox.showwarning(
                "DataNodes externo",
                "Arquivo não encontrado:\n"
                f"{bat}\n\nColoque a pasta da ferramenta nesse caminho, mantendo start.bat dentro dela.",
                parent=self.root,
            )
            return
        try:
            if os.name == "nt":
                subprocess.Popen(
                    ["cmd.exe", "/c", "start", "", str(bat)],
                    cwd=str(bat.parent),
                    creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
                )
            else:
                subprocess.Popen([str(bat)], cwd=str(bat.parent))
        except OSError as exc:
            messagebox.showerror(
                "DataNodes externo",
                f"Não foi possível executar:\n{bat}\n\n{exc}",
                parent=self.root,
            )
            return
        self._set_status("Ferramenta externa do DataNodes iniciada.", 3500)

    def _open_blocked_datanodes(self) -> None:
        items = self._blocked_datanodes_results()
        if not items:
            return
        opened = 0
        for r in items[:3]:
            if r.input_url.startswith(("http://", "https://")):
                webbrowser.open(r.input_url)
                opened += 1
        if len(items) > 3:
            self._set_status(
                f"Abertos os 3 primeiros de {len(items)} links no navegador (use 'Abrir página original' na tabela para os demais).",
                5000,
            )
        elif opened:
            self._set_status(f"{opened} página(s) do DataNodes aberta(s) no navegador.", 3500)

    def _open_datanodes_settings(self) -> None:
        self._show_page("settings")
        self.root.after(80, lambda: self._datanodes_key_entry.focus_set())

    def _start_cooldown_retry(self) -> None:
        if self._is_running:
            return
        pending_idx = [
            i for i, r in enumerate(self.results) if r.status == ConversionStatus.RATE_LIMITED
        ]
        if not pending_idx:
            self._update_cooldown_banner(running=False)
            return

        merged = list(self.results)
        host_mode = self._selected_host_id()
        run_settings = AppSettings.from_dict(self.settings.to_dict())
        run_settings.expand_folders = bool(self.expand_folders_var.get())
        run_settings.fetch_metadata = bool(self.fetch_meta_var.get())
        run_settings.normalized()

        self._is_running = True
        self._cancel_event.clear()
        self._set_convert_buttons_enabled(False)
        self.cancel_btn.set_enabled(True)
        self.cooldown_retry_btn.set_enabled(False)

        def _bg_retry() -> None:
            try:
                attempts: dict[int, int] = {}
                cur_pending = [
                    i for i, r in enumerate(merged) if r.status == ConversionStatus.RATE_LIMITED
                ]
                while cur_pending and not self._cancel_event.is_set():
                    target_idx = cur_pending[0]
                    if attempts.get(target_idx, 0) >= 3:
                        break
                    wait_s = min((merged[i].retry_after or 120) for i in cur_pending) + 2
                    for rem in range(wait_s, 0, -1):
                        if self._cancel_event.is_set():
                            break
                        self._event_queue.put(("cooldown_tick", rem, len(cur_pending)))
                        if self._cancel_event.wait(1.0):
                            break
                    if self._cancel_event.is_set():
                        break

                    # Tenta 1 por vez para respeitar o cooldown sequencial (ex.: Rootz.so)
                    attempts[target_idx] = attempts.get(target_idx, 0) + 1
                    target_url = merged[target_idx].input_url
                    retried = self.engine.convert_batch(
                        urls=[target_url],
                        host_mode=host_mode,
                        settings=run_settings,
                        cancel_event=self._cancel_event,
                    )
                    if retried:
                        merged[target_idx] = retried[0]
                        self._event_queue.put(("cooldown_merged", list(merged)))
                    cur_pending = [
                        i for i, r in enumerate(merged) if r.status == ConversionStatus.RATE_LIMITED
                    ]
                self._event_queue.put(("cooldown_done", merged, self._cancel_event.is_set()))
            except Exception as exc:
                self._event_queue.put(("fatal", str(exc)))

        self._worker_thread = threading.Thread(target=_bg_retry, daemon=True)
        self._worker_thread.start()

    def _update_summary(self, done: int, total: int) -> None:
        ok_n = sum(1 for r in self.results if r.is_ok)
        blocked_n = sum(
            1 for r in self.results if r.status in (ConversionStatus.BLOCKED, ConversionStatus.RATE_LIMITED)
        )
        err_n = len(self.results) - ok_n - blocked_n
        self.summary_var.set(f"{done}/{total} • {ok_n} ok • {blocked_n} CF/429 • {err_n} erro")

    # ------------------------------------------------------------------
    # Renderização de saída (Texto e Tabela)
    # ------------------------------------------------------------------
    def _switch_output_tab(self, tab_key: str) -> None:
        self._output_tab = tab_key
        self._refresh_output_tab()

    def _refresh_output_tab(self) -> None:
        for k, btn in self._out_tab_btns.items():
            if k == self._output_tab:
                btn.configure(bg=self.p["surface_hover"], fg=self.p["text"])
            else:
                btn.configure(bg=self.p["surface_alt"], fg=self.p["text_muted"])
        if self._output_tab == "text":
            self.table_out_frame.pack_forget()
            self.text_out_frame.pack(fill="both", expand=True)
        else:
            self.text_out_frame.pack_forget()
            self.table_out_frame.pack(fill="both", expand=True)

    def _current_output_format(self) -> str:
        return LABEL_TO_FORMAT.get(self.output_format_var.get(), "direct_only")

    def _render_text_output(self, running: bool = False) -> None:
        fmt = self._current_output_format()
        include_err = bool(self.include_errors_var.get())

        self.output_text.delete("1.0", "end")
        if not self.results:
            msg = (
                "Convertendo links..."
                if running
                else "Os links diretos convertidos aparecerão aqui (1 por linha, prontos para copiar)."
            )
            self.output_text.insert("1.0", msg, "empty")
            return

        txt = format_results_text(self.results, output_format=fmt, include_errors=include_err)
        if not txt:
            if running:
                self.output_text.insert("1.0", "Aguardando resposta dos links...", "empty")
            else:
                self.output_text.insert(
                    "1.0",
                    "Nenhum link direto obtido. Ative 'Incluir erros no texto' ou abra a aba 'Detalhes (Tabela)' para ver o diagnóstico.",
                    "blocked",
                )
            return

        for idx, line in enumerate(txt.split("\n")):
            if idx > 0:
                self.output_text.insert("end", "\n")
            if line.startswith(("[CLOUDFLARE]", "[LIMITE 429]")):
                self.output_text.insert("end", line, "blocked")
            elif line.startswith("["):
                self.output_text.insert("end", line, "error")
            elif fmt == "direct_only":
                self.output_text.insert("end", line, "url")
            else:
                self.output_text.insert("end", line, "meta")

    def _status_tag(self, status: ConversionStatus) -> str:
        if status == ConversionStatus.SUCCESS:
            return "ok"
        if status == ConversionStatus.ALREADY_DIRECT:
            return "already"
        if status in (ConversionStatus.BLOCKED, ConversionStatus.RATE_LIMITED):
            return "blocked"
        return "error"

    def _append_tree_row(self, r: ConversionResult) -> None:
        info_txt = r.method if r.is_ok and r.method else r.message
        iid = self.tree.insert(
            "",
            "end",
            values=(
                r.status.label_pt,
                r.filename or "—",
                human_size(r.size_bytes),
                r.host_name or "—",
                r.direct_url or "—",
                info_txt,
            ),
            tags=(self._status_tag(r.status),),
        )
        self._result_by_iid[iid] = r

    def _rebuild_tree(self) -> None:
        self._result_by_iid.clear()
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        for r in self.results:
            self._append_tree_row(r)

    def _update_detail_bar(self) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        r = self._result_by_iid.get(sel[0])
        if not r:
            return
        parts = [f"Status: {r.status.label_pt}"]
        if r.filename:
            parts.append(f"Arquivo: {r.filename}")
        if r.size_bytes is not None:
            parts.append(f"Tamanho: {human_size(r.size_bytes)} ({r.size_bytes:,} B)")
        if r.file_info:
            if r.file_info.mimetype:
                parts.append(f"MIME: {r.file_info.mimetype}")
            if r.file_info.created:
                parts.append(f"Upload: {r.file_info.created}")
            if r.file_info.sha256:
                parts.append(f"SHA-256: {r.file_info.sha256}")
        if r.source_folder:
            parts.append(f"Pasta: {r.source_folder}")
        if r.message:
            parts.append(f"Info: {r.message}")
        self.detail_bar_var.set("  |  ".join(parts))

    # ------------------------------------------------------------------
    # Cópia / Exportação da saída
    # ------------------------------------------------------------------
    def _write_clipboard(self, text: str, feedback: str) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update()
        self._set_status(feedback, 3000)

    def _copy_selection_from_text(self, widget: tk.Text) -> None:
        try:
            text = widget.get("sel.first", "sel.last")
        except tk.TclError:
            self._set_status("Nada selecionado.", 2000)
            return
        self._write_clipboard(text, "✓ Seleção copiada!")

    def _copy_all_direct(self) -> None:
        links = [r.direct_url for r in self.results if r.is_ok]
        if not links:
            self._set_status("Nenhum link direto disponível para copiar.", 2500)
            return
        self._write_clipboard("\n".join(links), f"✓ {len(links)} link(s) direto(s) copiado(s)!")
        orig = self.copy_all_btn.cget("text")
        self.copy_all_btn.configure(text=f"✓ Copiado ({len(links)})!")
        self.root.after(1500, lambda: self.copy_all_btn.configure(text=orig))

    def _copy_displayed_text(self) -> None:
        if not self.results:
            self._set_status("Saída vazia.", 2000)
            return
        txt = format_results_text(
            self.results,
            output_format=self._current_output_format(),
            include_errors=bool(self.include_errors_var.get()),
        )
        if not txt:
            self._set_status("Sem texto para copiar.", 2000)
            return
        self._write_clipboard(txt, "✓ Texto exibido copiado!")

    def _selected_results(self) -> list[ConversionResult]:
        return [self._result_by_iid[i] for i in self.tree.selection() if i in self._result_by_iid]

    def _copy_selected_tree_links(self) -> None:
        items = [r.direct_url for r in self._selected_results() if r.direct_url]
        if not items:
            self._set_status("A linha selecionada não possui link direto.", 2500)
            return
        self._write_clipboard("\n".join(items), f"✓ {len(items)} link(s) direto(s) copiado(s)!")

    def _copy_selected_tree_originals(self) -> None:
        items = [r.input_url for r in self._selected_results() if r.input_url]
        if items:
            self._write_clipboard("\n".join(items), f"✓ {len(items)} link(s) original(is) copiado(s)!")

    def _copy_selected_tree_names(self) -> None:
        items = [r.filename for r in self._selected_results() if r.filename]
        if items:
            self._write_clipboard("\n".join(items), f"✓ {len(items)} nome(s) copiado(s)!")

    def _copy_selected_tree_sha(self) -> None:
        items = [r.file_info.sha256 for r in self._selected_results() if r.file_info and r.file_info.sha256]
        if not items:
            self._set_status("SHA-256 indisponível para a seleção.", 2500)
            return
        self._write_clipboard("\n".join(items), f"✓ {len(items)} SHA-256 copiado(s)!")

    def _open_selected_original_page(self) -> None:
        selected = self._selected_results()
        if not selected:
            if self.results:
                selected = [self.results[0]]
            else:
                self._set_status("Selecione um item na aba Detalhes primeiro.", 2500)
                return
        for r in selected[:3]:
            if r.input_url.startswith(("http://", "https://")):
                webbrowser.open(r.input_url)
        self._set_status("Página original aberta no navegador padrão.", 3000)

    def _save_txt(self) -> None:
        if not self.results:
            self._set_status("Nada para salvar.", 2500)
            return
        content = format_results_text(
            self.results,
            output_format=self._current_output_format(),
            include_errors=bool(self.include_errors_var.get()),
        )
        if not content:
            messagebox.showinfo("Nada para salvar", "Não há links diretos para exportar em .txt.", parent=self.root)
            return
        self._save_with_dialog(
            title="Salvar links diretos (.txt)",
            default_ext=".txt",
            filetypes=[("Texto", "*.txt")],
            writer=lambda p: export_text(p, content),
        )

    def _save_json(self) -> None:
        if not self.results:
            self._set_status("Nada para exportar.", 2500)
            return
        self._save_with_dialog(
            title="Exportar resultados (.json)",
            default_ext=".json",
            filetypes=[("JSON", "*.json")],
            writer=lambda p: export_json(p, self.results),
        )

    def _save_csv(self) -> None:
        if not self.results:
            self._set_status("Nada para exportar.", 2500)
            return
        self._save_with_dialog(
            title="Exportar resultados (.csv)",
            default_ext=".csv",
            filetypes=[("CSV", "*.csv")],
            writer=lambda p: export_csv(p, self.results),
        )

    def _save_with_dialog(
        self, title: str, default_ext: str, filetypes: list[tuple[str, str]], writer: Callable[[str], None]
    ) -> None:
        path = filedialog.asksaveasfilename(
            parent=self.root,
            title=title,
            defaultextension=default_ext,
            filetypes=filetypes + [("Todos os arquivos", "*.*")],
        )
        if not path:
            return
        try:
            writer(path)
            self._set_status(f"✓ Arquivo salvo: {path}", 4000)
        except OSError as exc:
            messagebox.showerror("Erro ao salvar", str(exc), parent=self.root)

    def _clear_output(self) -> None:
        self.results = []
        self._rebuild_tree()
        self.progress_var.set(0.0)
        self._update_cooldown_banner(running=False)
        self._update_gofile_banner()
        self._update_transferit_banner()
        self._update_datanodes_banner()
        self.summary_var.set("Aguardando links")
        self.detail_bar_var.set(
            "Selecione uma linha para ver metadados (SHA-256, data de upload, MIME e diagnóstico)."
        )
        self._render_text_output()
        self._set_status("Saída limpa.", 2000)

    # ------------------------------------------------------------------
    # Operações do Histórico
    # ------------------------------------------------------------------
    def _refresh_history_view(self) -> None:
        query = self.hist_search_var.get().strip().lower()
        status_filter = self.hist_filter_var.get()

        self._history_by_iid.clear()
        for iid in self.hist_tree.get_children():
            self.hist_tree.delete(iid)

        filtered: list[ConversionResult] = []
        for item in reversed(self.history):
            if status_filter == "OK" and item.status != ConversionStatus.SUCCESS:
                continue
            if status_filter == "Já direto" and item.status != ConversionStatus.ALREADY_DIRECT:
                continue
            if status_filter == "Cloudflare" and item.status != ConversionStatus.BLOCKED:
                continue
            if status_filter == "Limite 429" and item.status != ConversionStatus.RATE_LIMITED:
                continue
            if status_filter == "Erro" and item.status in (
                ConversionStatus.SUCCESS,
                ConversionStatus.ALREADY_DIRECT,
                ConversionStatus.BLOCKED,
                ConversionStatus.RATE_LIMITED,
            ):
                continue
            if query:
                haystack = f"{item.filename} {item.input_url} {item.direct_url} {item.host_name} {item.message}".lower()
                if query not in haystack:
                    continue
            filtered.append(item)

        self._filtered_history = filtered
        for item in filtered:
            iid = self.hist_tree.insert(
                "",
                "end",
                values=(
                    item.timestamp,
                    item.host_name or "—",
                    item.status.label_pt,
                    item.filename or "—",
                    human_size(item.size_bytes),
                    item.direct_url or item.message or "—",
                ),
                tags=(self._status_tag(item.status),),
            )
            self._history_by_iid[iid] = item

        n = len(filtered)
        self.hist_count_var.set(f"{n} registro" if n == 1 else f"{n} registros")

    def _copy_history_selected(self) -> None:
        sel = [self._history_by_iid[i] for i in self.hist_tree.selection() if i in self._history_by_iid]
        links = [r.direct_url for r in sel if r.direct_url]
        if not links:
            self._set_status("O registro selecionado não possui link direto.", 2500)
            return
        self._write_clipboard("\n".join(links), f"✓ {len(links)} link(s) copiado(s) do histórico!")

    def _copy_history_filtered(self) -> None:
        links = [r.direct_url for r in self._filtered_history if r.is_ok]
        if not links:
            self._set_status("Nenhum link direto nos registros filtrados.", 2500)
            return
        self._write_clipboard("\n".join(links), f"✓ {len(links)} link(s) do histórico copiado(s)!")

    def _send_history_to_converter(self) -> None:
        sel = [self._history_by_iid[i] for i in self.hist_tree.selection() if i in self._history_by_iid]
        if not sel:
            self._set_status("Selecione um ou mais registros no histórico.", 2500)
            return
        urls = [r.input_url for r in sel if r.input_url]
        self._show_page("converter")
        self._clear_placeholder()
        self.input_text.delete("1.0", "end")
        self.input_text.insert("1.0", "\n".join(urls))
        self._update_input_count()
        self._set_status(f"{len(urls)} link(s) enviado(s) para o Conversor.", 3000)

    def _export_history_csv(self) -> None:
        if not self._filtered_history:
            self._set_status("Histórico vazio.", 2500)
            return
        self._save_with_dialog(
            title="Exportar histórico (.csv)",
            default_ext=".csv",
            filetypes=[("CSV", "*.csv")],
            writer=lambda p: export_csv(p, self._filtered_history),
        )

    def _clear_history(self) -> None:
        if not self.history:
            return
        if not messagebox.askyesno(
            "Limpar histórico",
            "Tem certeza de que deseja apagar todo o histórico local?",
            parent=self.root,
        ):
            return
        self.history = []
        self.store.clear_history()
        self._refresh_history_view()
        self._set_status("Histórico apagado.", 2500)


def launch_gui() -> int:
    """Inicializa DPI (no Windows) e abre a janela principal."""
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # type: ignore[attr-defined]
    except Exception:
        pass

    root = tk.Tk()
    MultiLinksApp(root)
    root.mainloop()
    return 0
