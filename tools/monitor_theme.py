"""Палитра и стили настольного монитора."""

from tkinter import ttk


BACKGROUND = "#181a1c"
SURFACE = "#222528"
CONTROL = "#2d3135"
EDGE = "#3d4348"
TEXT = "#f0f2f3"
MUTED = "#b1b8be"
ACCENT = "#84ddba"
WARNING = "#f1c078"
ERROR = "#ff9a91"


def configure_theme(window):
    style = ttk.Style(window)
    style.theme_use("clam")
    window.configure(background=BACKGROUND)
    window.option_add("*TCombobox*Listbox.background", CONTROL)
    window.option_add("*TCombobox*Listbox.foreground", TEXT)
    window.option_add("*TCombobox*Listbox.selectBackground", EDGE)
    window.option_add("*TCombobox*Listbox.selectForeground", TEXT)
    style.configure(".", background=BACKGROUND, foreground=TEXT, font=("Segoe UI", 10),
                    bordercolor=EDGE, lightcolor=EDGE, darkcolor=EDGE, focuscolor=ACCENT,
                    selectbackground=EDGE, selectforeground=TEXT)
    style.configure("Surface.TFrame", background=SURFACE)
    style.configure("Surface.TLabel", background=SURFACE)
    style.configure("Title.TLabel", font=("Segoe UI", 19, "bold"))
    style.configure("Heading.TLabel", font=("Segoe UI", 11, "bold"))
    for name, color in (("Muted", MUTED), ("Good", ACCENT), ("Warning", WARNING), ("Error", ERROR)):
        style.configure(f"{name}.TLabel", foreground=color)
        style.configure(f"{name}.Surface.TLabel", foreground=color, background=SURFACE)

    style.configure("TButton", background=CONTROL, padding=(10, 5), relief="flat")
    style.map("TButton", background=[("disabled", SURFACE), ("selected", EDGE), ("active", EDGE)],
              foreground=[("disabled", MUTED), ("selected", ACCENT)])
    style.configure("Accent.TButton", background=ACCENT, foreground="#14241e")
    style.map("Accent.TButton", background=[("disabled", CONTROL), ("active", "#a2ebce")],
              foreground=[("disabled", MUTED), ("!disabled", "#14241e")])
    style.configure("Surface.TCheckbutton", background=SURFACE, indicatorbackground=CONTROL,
                    indicatorforeground="#14241e", padding=(0, 4))
    style.map("Surface.TCheckbutton", background=[("active", SURFACE)],
              indicatorbackground=[("disabled", CONTROL), ("selected", ACCENT)],
              foreground=[("disabled", MUTED)])
    for name in ("TEntry", "TCombobox"):
        style.configure(name, fieldbackground=CONTROL, insertcolor=TEXT, background=CONTROL,
                        arrowcolor=TEXT, padding=(6, 5))
        style.map(name, fieldbackground=[("disabled", SURFACE), ("readonly", CONTROL)],
                  foreground=[("disabled", MUTED)], bordercolor=[("focus", ACCENT)])
    style.configure("Treeview", background=SURFACE, fieldbackground=SURFACE, rowheight=31)
    style.configure("Treeview.Heading", background=CONTROL, relief="flat", padding=(6, 5))
    style.map("Treeview", background=[("selected", EDGE)], foreground=[("selected", TEXT)])
    style.map("Treeview.Heading", background=[("active", CONTROL)])
    style.configure("Vertical.TScrollbar", background=CONTROL, troughcolor=SURFACE, arrowcolor=MUTED)
