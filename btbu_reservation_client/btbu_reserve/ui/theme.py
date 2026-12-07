"""Shared desktop palette and guarded DPI setup; importing creates no windows."""
import ctypes
from tkinter import ttk

COLORS = {"background": "#F5F7FA", "surface": "#FFFFFF", "border": "#E2E8F0",
          "primary": "#1D4ED8", "success": "#059669", "warning": "#D97706",
          "danger": "#DC2626", "muted": "#64748B", "text": "#0F172A"}
BODY_FONT = ("Microsoft YaHei UI", 10)
LOG_FONT = ("Consolas", 10)


def enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass


def apply_theme(root):
    root.configure(background=COLORS["background"])
    root.option_add("*Font", BODY_FONT)
    style = ttk.Style(root)
    if "clam" in style.theme_names():
        style.theme_use("clam")
    style.configure(".", font=BODY_FONT, foreground=COLORS["text"])
    style.configure("TFrame", background=COLORS["background"])
    style.configure("TLabel", background=COLORS["background"])
    style.configure("Card.TLabelframe", background=COLORS["surface"], bordercolor=COLORS["border"])
    style.configure("Card.TLabelframe.Label", background=COLORS["surface"], foreground=COLORS["primary"])
    style.configure("Title.TLabel", font=("Microsoft YaHei UI", 19, "bold"))
    style.configure("Muted.TLabel", foreground=COLORS["muted"])
    style.configure("Badge.TLabel", padding=(8, 4), background=COLORS["border"])
    style.configure("Countdown.TLabel", font=("Consolas", 20, "bold"), foreground=COLORS["primary"])
    style.configure("TButton", padding=(10, 5))
    style.configure("Compact.TButton", padding=(4, 3), font=("Microsoft YaHei UI", 9))
    style.configure("Primary.TButton", background=COLORS["primary"], foreground="white")
    style.map("Primary.TButton", background=[("active", "#1E40AF")])
    for name, background, foreground in (
        ("Free.Toolbutton", "#D1FAE5", "#065F46"),
        ("Busy.Toolbutton", "#E2E8F0", "#334155"),
    ):
        style.configure(name, background=background, foreground=foreground,
                        anchor="center", justify="center", padding=(4, 5))
        style.map(name, background=[("selected", COLORS["primary"]), ("active", "#DBEAFE")],
                  foreground=[("selected", "white")])
    style.configure("TNotebook", background=COLORS["background"], borderwidth=0)
    style.configure("TNotebook.Tab", padding=(16, 10))
    style.configure("Treeview", rowheight=28, background="white", fieldbackground="white")
    style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 10, "bold"))
    return style
