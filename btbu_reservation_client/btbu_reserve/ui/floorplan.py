"""Render official reading-room images and percent-based seat positions."""
from io import BytesIO
import tkinter as tk
from tkinter import ttk

from PIL import Image, ImageTk, UnidentifiedImageError

from .theme import COLORS


def seat_position(value):
    if not isinstance(value, str):
        return None
    try:
        x, y = map(float, value.split(",")[:2])
    except ValueError:
        return None
    if 0 <= x <= 100 and 0 <= y <= 100:
        return x / 100, y / 100
    return None


class FloorplanWindow(tk.Toplevel):
    def __init__(self, app, room_name, image_bytes):
        try:
            with Image.open(BytesIO(image_bytes)) as source:
                if source.width * source.height > 24_000_000:
                    raise ValueError("官网平面图分辨率过大")
                self.image = source.convert("RGB")
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
            raise ValueError("无法打开官网平面图") from exc
        super().__init__(app.root)
        self.app = app
        self.title(f"阅览室平面图 · {room_name}")
        self.geometry("1080x820")
        self.minsize(560, 420)
        self._photo = None
        self._size = None

        panel = ttk.Frame(self, padding=12)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text=room_name, style="Title.TLabel").pack(anchor="w")
        ttk.Label(panel, textvariable=app.seat_message_var).pack(anchor="w")
        toolbar = app._buttons(panel, [
            ("设为主选座位", lambda: app._apply_selected_seat(False)),
            ("加入备选队列", lambda: app._apply_selected_seat(True)),
            ("收藏选中座位", app._favorite_selected_seat),
        ])
        toolbar.pack(anchor="w")
        self.points = {}
        for i, seat in enumerate(app._room_seats):
            position = seat_position(seat.get("coordinate"))
            if position is not None:
                self.points[str(i)] = (position, seat)
        missing = len(app._room_seats) - len(self.points)
        legend = "● 绿色可预约    ● 灰色占用或不可用    ◉ 蓝色为选中"
        if missing:
            legend += f"    {missing} 个座位暂无官网坐标，请用编号列表查看"
        ttk.Label(panel, text=legend, style="Muted.TLabel").pack(anchor="w", pady=(0, 5))
        self.canvas = tk.Canvas(panel, background=COLORS["surface"], highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda _: self.redraw())
        self.canvas.bind("<Button-1>", self._click)

    def redraw(self):
        canvas = self.canvas
        cw, ch = canvas.winfo_width(), canvas.winfo_height()
        if min(cw, ch) < 48:
            return
        scale = min((cw - 24) / self.image.width, (ch - 24) / self.image.height)
        width, height = (max(1, round(d * scale)) for d in self.image.size)
        if self._size != (width, height):
            self._photo = ImageTk.PhotoImage(self.image.resize((width, height), Image.Resampling.LANCZOS), master=self)
            self._size = width, height
        left, top = (cw - width) / 2, (ch - height) / 2
        canvas.delete("all")
        canvas.create_image(left, top, image=self._photo, anchor="nw")
        selected = self.app.seat_choice_var.get()
        for iid, ((x, y), seat) in self.points.items():
            px, py = left + x * width, top + y * height
            color = COLORS["success"] if seat.get("available_for_window") else COLORS["muted"]
            tag = f"seat:{iid}"
            if iid == selected:
                canvas.create_oval(px - 12, py - 12, px + 12, py + 12,
                                   outline=COLORS["primary"], width=3, tags=(tag, "selected"))
                color = COLORS["primary"]
            canvas.create_oval(px - 7, py - 7, px + 7, py + 7, fill=color,
                               outline="white", width=1, tags=(tag, "selected") if iid == selected else (tag,))
        canvas.tag_raise("selected")

    def _click(self, _event):
        for tag in self.canvas.gettags("current"):
            if tag.startswith("seat:"):
                self.app._select_floorplan_seat(tag.split(":", 1)[1])
                break
