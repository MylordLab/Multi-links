"""Tema escuro inspirado no Multi-links (GitHub Dark), fontes e ícones em stdlib."""

from __future__ import annotations

import base64
import struct
import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk
import zlib


PALETTE = {
    "bg": "#0d1117",
    "surface": "#161b22",
    "surface_alt": "#1c2128",
    "surface_hover": "#21262d",
    "input_bg": "#090d13",
    "border": "#30363d",
    "border_strong": "#484f58",
    "text": "#e6edf3",
    "text_muted": "#8b949e",
    "text_dim": "#6e7681",
    "accent": "#238636",
    "accent_hover": "#2ea043",
    "accent_active": "#196c2e",
    "blue": "#58a6ff",
    "link": "#79c0ff",
    "success": "#3fb950",
    "success_bg": "#112b1c",
    "warn": "#d29922",
    "warn_bg": "#2e2209",
    "error": "#f85149",
    "error_bg": "#331417",
    "info_bg": "#12233b",
    "select_bg": "#1f4f82",
}


def pick_fonts(root: tk.Misc) -> dict[str, tuple]:
    """Escolhe fontes legíveis disponíveis no sistema operacional atual."""
    available = set(tkfont.families(root))

    def choose(candidates: list[str], fallback: str) -> str:
        for name in candidates:
            if name in available:
                return name
        return fallback

    ui = choose(["Segoe UI", "SF Pro Text", "Helvetica Neue", "Liberation Sans", "DejaVu Sans"], "TkDefaultFont")
    mono = choose(["Cascadia Mono", "Consolas", "SF Mono", "Menlo", "Liberation Mono", "DejaVu Sans Mono"], "TkFixedFont")

    return {
        "title": (ui, 14, "bold"),
        "heading": (ui, 11, "bold"),
        "ui": (ui, 10),
        "ui_bold": (ui, 10, "bold"),
        "small": (ui, 9),
        "small_bold": (ui, 9, "bold"),
        "badge": (ui, 8, "bold"),
        "mono": (mono, 10),
        "mono_small": (mono, 9),
    }


def apply_theme(root: tk.Tk) -> dict[str, tuple]:
    """Aplica tema escuro consistente em todos os widgets ttk e tk."""
    p = PALETTE
    fonts = pick_fonts(root)

    root.configure(bg=p["bg"])

    # Popups nativos (Combobox dropdown, Menus)
    root.option_add("*TCombobox*Listbox.background", p["surface_alt"])
    root.option_add("*TCombobox*Listbox.foreground", p["text"])
    root.option_add("*TCombobox*Listbox.selectBackground", p["select_bg"])
    root.option_add("*TCombobox*Listbox.selectForeground", p["text"])
    root.option_add("*TCombobox*Listbox.font", fonts["ui"])
    root.option_add("*Menu.background", p["surface_alt"])
    root.option_add("*Menu.foreground", p["text"])
    root.option_add("*Menu.activeBackground", p["select_bg"])
    root.option_add("*Menu.activeForeground", p["text"])
    root.option_add("*Menu.borderWidth", 1)

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass

    style.configure(".", background=p["bg"], foreground=p["text"], font=fonts["ui"])

    # Scrollbars discretas
    style.configure(
        "Dark.Vertical.TScrollbar",
        background=p["surface_hover"],
        troughcolor=p["bg"],
        bordercolor=p["bg"],
        lightcolor=p["surface_hover"],
        darkcolor=p["surface_hover"],
        arrowcolor=p["text_muted"],
        gripcount=0,
        width=10,
    )
    style.map("Dark.Vertical.TScrollbar", background=[("active", p["border_strong"])])

    style.configure(
        "Dark.Horizontal.TScrollbar",
        background=p["surface_hover"],
        troughcolor=p["bg"],
        bordercolor=p["bg"],
        lightcolor=p["surface_hover"],
        darkcolor=p["surface_hover"],
        arrowcolor=p["text_muted"],
        gripcount=0,
        width=10,
    )
    style.map("Dark.Horizontal.TScrollbar", background=[("active", p["border_strong"])])

    # Combobox
    style.configure(
        "Dark.TCombobox",
        fieldbackground=p["input_bg"],
        background=p["surface_alt"],
        foreground=p["text"],
        arrowcolor=p["text_muted"],
        bordercolor=p["border"],
        lightcolor=p["border"],
        darkcolor=p["border"],
        padding=(8, 6),
        insertcolor=p["text"],
    )
    style.map(
        "Dark.TCombobox",
        fieldbackground=[("readonly", p["input_bg"]), ("disabled", p["surface"])],
        foreground=[("readonly", p["text"]), ("disabled", p["text_dim"])],
        bordercolor=[("focus", p["blue"]), ("hover", p["border_strong"])],
        selectbackground=[("readonly", p["input_bg"])],
        selectforeground=[("readonly", p["text"])],
    )

    # Spinbox
    style.configure(
        "Dark.TSpinbox",
        fieldbackground=p["input_bg"],
        background=p["surface_alt"],
        foreground=p["text"],
        arrowcolor=p["text_muted"],
        bordercolor=p["border"],
        padding=(6, 5),
        insertcolor=p["text"],
    )
    style.map(
        "Dark.TSpinbox",
        bordercolor=[("focus", p["blue"])],
    )

    # Checkbutton
    style.configure(
        "Dark.TCheckbutton",
        background=p["surface"],
        foreground=p["text"],
        focuscolor=p["surface"],
        indicatorbackground=p["input_bg"],
        indicatorforeground=p["blue"],
        font=fonts["small"],
    )
    style.map(
        "Dark.TCheckbutton",
        background=[("active", p["surface"])],
        foreground=[("disabled", p["text_dim"])],
        indicatorbackground=[("selected", p["accent"]), ("active", p["surface_hover"])],
        indicatorforeground=[("selected", "#ffffff")],
    )

    # Progressbar
    style.configure(
        "Emerald.Horizontal.TProgressbar",
        troughcolor=p["input_bg"],
        background=p["accent_hover"],
        bordercolor=p["border"],
        lightcolor=p["accent_hover"],
        darkcolor=p["accent"],
        thickness=8,
    )

    # Treeview
    style.configure(
        "Dark.Treeview",
        background=p["input_bg"],
        fieldbackground=p["input_bg"],
        foreground=p["text"],
        bordercolor=p["border"],
        lightcolor=p["border"],
        darkcolor=p["border"],
        rowheight=28,
        font=fonts["small"],
        relief="flat",
    )
    style.configure(
        "Dark.Treeview.Heading",
        background=p["surface_alt"],
        foreground=p["text_muted"],
        bordercolor=p["border"],
        relief="flat",
        font=fonts["small_bold"],
        padding=(8, 6),
    )
    style.map(
        "Dark.Treeview",
        background=[("selected", p["select_bg"])],
        foreground=[("selected", "#ffffff")],
    )
    style.map(
        "Dark.Treeview.Heading",
        background=[("active", p["surface_hover"])],
        foreground=[("active", p["text"])],
    )

    return fonts


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def create_app_icon_png(size: int = 32) -> bytes:
    """Gera um ícone PNG 32x32 em stdlib pura (sem depender de Pillow ou .ico)."""
    rows = bytearray()
    cx = (size - 1) / 2.0
    cy = (size - 1) / 2.0
    radius = size * 0.44

    for y in range(size):
        rows.append(0)  # filter byte
        for x in range(size):
            # Fundo arredondado #161b22 com borda #30363d e 2 elos (azul e esmeralda)
            dx = max(abs(x - cx) - (size * 0.25), 0.0)
            dy = max(abs(y - cy) - (size * 0.25), 0.0)
            dist = (dx * dx + dy * dy) ** 0.5
            corner_r = size * 0.22

            if dist > corner_r:
                rows.extend((0, 0, 0, 0))
                continue

            if dist > corner_r - 1.3:
                r, g, b, a = 48, 54, 61, 255
            else:
                r, g, b, a = 22, 27, 34, 255

            # Dois anéis entrelaçados formando ícone de "links"
            d1 = abs(((x - size * 0.39) ** 2 + (y - size * 0.55) ** 2) ** 0.5 - radius * 0.45)
            d2 = abs(((x - size * 0.61) ** 2 + (y - size * 0.45) ** 2) ** 0.5 - radius * 0.45)

            if d1 < 2.2:
                r, g, b, a = 63, 185, 80, 255  # #3fb950
            elif d2 < 2.2:
                r, g, b, a = 88, 166, 255, 255  # #58a6ff

            rows.extend((r, g, b, a))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(rows), 9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def create_app_photoimage(master: tk.Misc) -> tk.PhotoImage:
    encoded = base64.b64encode(create_app_icon_png(32)).decode("ascii")
    return tk.PhotoImage(master=master, data=encoded)
