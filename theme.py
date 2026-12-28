"""Shared AMOLED/oxocarbon-inspired theme for the Tkinter application."""

import tkinter as tk
from tkinter import TclError, ttk


PALETTE = {
    "base": "#000000",
    "surface": "#0f0f11",
    "surface_alt": "#161616",
    "surface_hover": "#1d2024",
    "border": "#24272b",
    "divider": "#1a1c1f",
    "text": "#f2f4f8",
    "muted": "#9aa1a8",
    "accent": "#82aaff",
    "cyan": "#78dce8",
    "green": "#42be65",
    "amber": "#c4a000",
    "orange": "#c47436",
    "red": "#c94f5c",
}


def apply_oxocarbon_theme(root: tk.Misc) -> dict[str, str]:
    """Apply one consistent dark theme to the root window and ttk widgets."""
    root.configure(bg=PALETTE["base"])
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except TclError:
        pass

    style.configure(
        ".",
        background=PALETTE["base"],
        foreground=PALETTE["text"],
    )
    style.configure("TFrame", background=PALETTE["base"])
    style.configure(
        "TLabelframe",
        background=PALETTE["base"],
        foreground=PALETTE["muted"],
        bordercolor=PALETTE["border"],
        lightcolor=PALETTE["border"],
        darkcolor=PALETTE["border"],
        borderwidth=1,
        relief="flat",
    )
    style.configure(
        "TLabelframe.Label",
        background=PALETTE["base"],
        foreground=PALETTE["cyan"],
    )
    style.configure("TLabel", background=PALETTE["base"], foreground=PALETTE["text"])
    style.configure("TCheckbutton", background=PALETTE["base"], foreground=PALETTE["text"])
    style.map(
        "TCheckbutton",
        background=[("active", PALETTE["surface_alt"])],
        foreground=[("active", PALETTE["accent"])],
    )
    style.configure(
        "TEntry",
        fieldbackground=PALETTE["surface"],
        foreground=PALETTE["text"],
        insertcolor=PALETTE["text"],
        bordercolor=PALETTE["border"],
        lightcolor=PALETTE["border"],
        darkcolor=PALETTE["border"],
        borderwidth=1,
        relief="flat",
        padding=(6, 5),
    )
    style.configure(
        "TButton",
        background=PALETTE["surface_alt"],
        foreground=PALETTE["text"],
        bordercolor=PALETTE["border"],
        lightcolor=PALETTE["border"],
        darkcolor=PALETTE["border"],
        borderwidth=1,
        relief="flat",
        padding=(10, 7),
    )
    style.map(
        "TButton",
        background=[
            ("disabled", PALETTE["surface"]),
            ("pressed", PALETTE["cyan"]),
            ("active", PALETTE["surface_hover"]),
        ],
        foreground=[
            ("disabled", PALETTE["muted"]),
            ("active", PALETTE["text"]),
        ],
    )
    style.configure(
        "TNotebook",
        background=PALETTE["base"],
        bordercolor=PALETTE["base"],
        borderwidth=0,
        relief="flat",
    )
    style.configure(
        "TNotebook.Tab",
        background=PALETTE["surface"],
        foreground=PALETTE["muted"],
        bordercolor=PALETTE["border"],
        borderwidth=0,
        relief="flat",
        padding=(16, 9),
    )
    style.map(
        "TNotebook.Tab",
        background=[
            ("selected", PALETTE["surface_alt"]),
            ("active", PALETTE["border"]),
        ],
        foreground=[
            ("selected", PALETTE["text"]),
            ("active", PALETTE["text"]),
        ],
    )
    style.configure(
        "Treeview",
        background=PALETTE["surface"],
        fieldbackground=PALETTE["surface"],
        foreground=PALETTE["text"],
        bordercolor=PALETTE["divider"],
        borderwidth=0,
        relief="flat",
        rowheight=30,
    )
    style.configure(
        "Treeview.Heading",
        background=PALETTE["surface_alt"],
        foreground=PALETTE["cyan"],
        bordercolor=PALETTE["divider"],
        borderwidth=0,
        relief="flat",
        padding=(8, 7),
    )
    style.map(
        "Treeview",
        background=[("selected", PALETTE["border"])],
        foreground=[("selected", PALETTE["text"])],
    )
    style.map(
        "Treeview.Heading",
        background=[("active", PALETTE["border"])],
        foreground=[("active", PALETTE["text"])],
    )
    style.configure(
        "TSeparator",
        background=PALETTE["divider"],
    )
    style.configure(
        "Vertical.TScrollbar",
        background=PALETTE["surface_alt"],
        troughcolor=PALETTE["base"],
        bordercolor=PALETTE["border"],
        arrowcolor=PALETTE["muted"],
    )
    style.configure(
        "Horizontal.TScrollbar",
        background=PALETTE["surface_alt"],
        troughcolor=PALETTE["base"],
        bordercolor=PALETTE["border"],
        arrowcolor=PALETTE["muted"],
    )
    return PALETTE
