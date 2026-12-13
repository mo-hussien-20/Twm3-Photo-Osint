"""
Twm3 - Photo
Reads and removes hidden metadata (GPS, device, author, dates, and more) from
photos, videos and PDFs. MIT licensed - see LICENSE.
"""
import json
import os
import queue
import sys
import threading
import tkinter as tk
import webbrowser
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk
from PIL import Image, ImageDraw, ImageFont

import photo_engine as pe
import tools_photo as tools

APP_NAME = "Twm3 - Photo"
VERSION = "1.0.0"
FONT = "Segoe UI"

BG = "#08090c"
CARD = "#10121a"
CARD_HI = "#171b27"
BORDER = "#232838"
TEXT = "#e6e8ee"
MUTED = "#7d8599"
ACCENT = "#2f81f7"
GREEN = "#2ecc71"
RED = "#ef4444"
AMBER = "#f59e0b"

RISK_COLOR = {"high": RED, "medium": AMBER, "low": ACCENT, "none": GREEN}
CAT_ORDER = ("gps", "device", "dates", "author", "extras")


def resource_path(name):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def _font(px):
    for f in ("segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(f, px)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=px)
    except TypeError:
        return ImageFont.load_default()


def make_badge(color, glyph, size=72, fg="white"):
    s = size * 4
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, s - 1, s - 1), radius=s // 4, fill=color, outline="#2a2f3d", width=3)
    px = int(s * (0.5 if len(glyph) <= 2 else 0.34))
    try:
        d.text((s / 2, s / 2), glyph, font=_font(px), fill=fg, anchor="mm")
    except Exception:
        pass
    return img.resize((size, size), Image.LANCZOS)


class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        self.title(APP_NAME)
        self.geometry("1040x800")
        self.minsize(960, 640)
        self.configure(fg_color=BG)

        cfg = tools.load_json(tools.CONFIG_FILE, {})
        self.cfg = cfg if isinstance(cfg, dict) else {}
        self.cats_on = {c: bool(self.cfg.get(f"cat_{c}", True)) for c in pe.CATS}
        self.keep_orientation = bool(self.cfg.get("keep_orientation", True))
        self.recursive = bool(self.cfg.get("recursive", True))

        self._set_icon()
        self.q = queue.Queue()
        self.stop_evt = threading.Event()
        self.running = False
        self.results = []           # all scanned results, in order
        self.rows = {}              # path -> row widgets
        self.selected = set()
        self.scan_time = ""
        self._about_win = None

        self.icons = {
            "logo": self._ctk_img(make_badge(ACCENT, "TW")),
            "jpeg": self._ctk_img(make_badge("#3b82f6", "JPG")),
            "png": self._ctk_img(make_badge("#8b5cf6", "PNG")),
            "webp": self._ctk_img(make_badge("#22c55e", "WEBP")),
            "tiff": self._ctk_img(make_badge("#f59e0b", "TIF")),
            "gif": self._ctk_img(make_badge("#ec4899", "GIF")),
            "bmp": self._ctk_img(make_badge("#64748b", "BMP")),
            "heic": self._ctk_img(make_badge("#06b6d4", "HEIC")),
            "mp4": self._ctk_img(make_badge("#ef4444", "▶")),
            "pdf": self._ctk_img(make_badge("#dc2626", "PDF")),
            None: self._ctk_img(make_badge("#1b2030", "?")),
        }

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<Control-e>", lambda e: self.export())
        self.bind("<Control-E>", lambda e: self.export())
        self.bind("<Escape>", lambda e: self.stop() if self.running else None)
        self.after(80, self._poll)

    def _ctk_img(self, pil, size=(36, 36)):
        return ctk.CTkImage(light_image=pil, dark_image=pil, size=size)

    def _set_icon(self):
        for name in ("icon.ico", "icon.icon"):
            path = resource_path(name)
            if os.path.exists(path):
                self._icon_path = path
                self.after(250, lambda p=path: self._apply_icon(self, p))
                return
        self._icon_path = None

    @staticmethod
    def _apply_icon(win, path):
        try:
            win.iconbitmap(path)
        except Exception:
            pass

    def _save_config(self):
        data = {f"cat_{c}": self.cats_on[c] for c in pe.CATS}
        data["keep_orientation"] = self.keep_orientation
        data["recursive"] = self.recursive
        tools.save_json(tools.CONFIG_FILE, data)

    def _on_close(self):
        self._save_config()
        self.destroy()

    @staticmethod
    def _alive(win):
        try:
            return win is not None and bool(win.winfo_exists())
        except Exception:
            return False

    def _top(self, title, w, h):
        win = ctk.CTkToplevel(self)
        win.title(title)
        win.configure(fg_color=BG)
        x = self.winfo_x() + max((self.winfo_width() - w) // 2, 0)
        y = self.winfo_y() + max((self.winfo_height() - h) // 3, 0)
        win.geometry(f"{w}x{h}+{x}+{y}")
        win.resizable(False, False)
        win.transient(self)
        win.bind("<Escape>", lambda e: win.destroy())
        if self._icon_path:
            win.after(250, lambda: self._apply_icon(win, self._icon_path))
        win.after(120, win.lift)
        return win

    def _small_btn(self, parent, text, cmd, width=96, **kw):
        return ctk.CTkButton(parent, text=text, width=width, height=32, fg_color=CARD_HI,
                             hover_color="#202638", border_width=1, border_color=BORDER,
                             text_color=TEXT, command=cmd, **kw)

    # ---------------------------------------------------------------- UI
    def _build_ui(self):
        wrap = ctk.CTkFrame(self, fg_color=BG)
        wrap.pack(fill="both", expand=True, padx=24, pady=(20, 10))

        head = ctk.CTkFrame(wrap, fg_color=BG)
        head.pack(fill="x")
        left = ctk.CTkFrame(head, fg_color=BG)
        left.pack(side="left")
        ctk.CTkLabel(left, text=APP_NAME, font=ctk.CTkFont(FONT, 26, "bold"), text_color=TEXT,
                     fg_color=BG).pack(anchor="w")
        ctk.CTkLabel(left, text="Find and remove hidden metadata from photos, videos & PDFs",
                     font=ctk.CTkFont(FONT, 12), text_color=MUTED, fg_color=BG).pack(anchor="w", pady=(0, 14))
        right = ctk.CTkFrame(head, fg_color=BG)
        right.pack(side="right", anchor="n")
        self._small_btn(right, "About", self.open_about).pack(side="left")

        # drop / pick card
        card = ctk.CTkFrame(wrap, fg_color=CARD, corner_radius=12, border_width=1, border_color=BORDER)
        card.pack(fill="x")
        row = ctk.CTkFrame(card, fg_color=CARD)
        row.pack(fill="x", padx=16, pady=16)
        ctk.CTkButton(row, text="Add files…", height=40, width=130, fg_color=ACCENT, hover_color="#1f6fe0",
                      font=ctk.CTkFont(FONT, 13, "bold"), command=self.pick_files).pack(side="left")
        ctk.CTkButton(row, text="Add folder…", height=40, width=130, fg_color=CARD_HI, hover_color="#202638",
                      border_width=1, border_color=BORDER, font=ctk.CTkFont(FONT, 13), text_color=TEXT,
                      command=self.pick_folder).pack(side="left", padx=(8, 0))
        self.recur_sw = ctk.CTkSwitch(row, text="Include subfolders", text_color=MUTED, progress_color=ACCENT,
                                      font=ctk.CTkFont(FONT, 12), bg_color=CARD)
        self.recur_sw.pack(side="left", padx=(16, 0))
        if self.recursive:
            self.recur_sw.select()
        self.stop_btn = ctk.CTkButton(row, text="Stop", width=80, height=40, fg_color=CARD_HI,
                                      hover_color="#2a1618", text_color=RED, state="disabled",
                                      border_width=1, border_color=BORDER, command=self.stop)
        self.stop_btn.pack(side="right")
        self.clear_btn = self._small_btn(row, "Clear", self.clear_all, width=80)
        self.clear_btn.pack(side="right", padx=(0, 8))

        # remove-categories row
        cats = ctk.CTkFrame(card, fg_color=CARD)
        cats.pack(fill="x", padx=16, pady=(0, 14))
        ctk.CTkLabel(cats, text="When cleaning, remove:", text_color=MUTED, fg_color=CARD,
                     font=ctk.CTkFont(FONT, 12)).pack(side="left", padx=(0, 10))
        self.cat_sw = {}
        for c in CAT_ORDER:
            sw = ctk.CTkSwitch(cats, text=c.upper() if c == "gps" else c.capitalize(), text_color=TEXT,
                               progress_color=ACCENT, font=ctk.CTkFont(FONT, 12), bg_color=CARD)
            if self.cats_on[c]:
                sw.select()
            sw.pack(side="left", padx=(0, 14))
            self.cat_sw[c] = sw
        self.orient_sw = ctk.CTkSwitch(cats, text="Keep photo upright", text_color=MUTED, progress_color=ACCENT,
                                       font=ctk.CTkFont(FONT, 12), bg_color=CARD)
        if self.keep_orientation:
            self.orient_sw.select()
        self.orient_sw.pack(side="left", padx=(6, 0))

        # action row
        act = ctk.CTkFrame(wrap, fg_color=BG)
        act.pack(fill="x", pady=(12, 6))
        self.clean_sel_btn = ctk.CTkButton(act, text="Clean selected", height=36, fg_color=ACCENT,
                                           hover_color="#1f6fe0", font=ctk.CTkFont(FONT, 13, "bold"),
                                           state="disabled", command=lambda: self.start_clean(self._checked()))
        self.clean_sel_btn.pack(side="left")
        self.clean_all_btn = self._small_btn(act, "Clean all", lambda: self.start_clean(list(self.rows)),
                                             width=110)
        self.clean_all_btn.configure(state="disabled")
        self.clean_all_btn.pack(side="left", padx=(8, 0))
        self.select_all_var = tk.BooleanVar(value=False)
        ctk.CTkCheckBox(act, text="Select all", variable=self.select_all_var, command=self._toggle_all,
                        fg_color=ACCENT, hover_color="#1f6fe0", border_color=MUTED, text_color=MUTED,
                        bg_color=BG, font=ctk.CTkFont(FONT, 12)).pack(side="left", padx=(16, 0))
        self.export_btn = self._small_btn(act, "Export report", self.export, width=130)
        self.export_btn.configure(state="disabled")
        self.export_btn.pack(side="right")

        prog = ctk.CTkFrame(wrap, fg_color=BG)
        prog.pack(fill="x", pady=(6, 6))
        self.bar = ctk.CTkProgressBar(prog, height=6, progress_color=ACCENT, fg_color=CARD_HI, bg_color=BG)
        self.bar.set(0)
        self.bar.pack(fill="x")
        self.status_lbl = ctk.CTkLabel(prog, text="Add files or a folder to begin  |  Ctrl+E export  |  Esc stop",
                                       text_color=MUTED, fg_color=BG, font=ctk.CTkFont(FONT, 12))
        self.status_lbl.pack(anchor="w", pady=(6, 0))

        self.scroll = ctk.CTkScrollableFrame(wrap, fg_color=BG, scrollbar_button_color=BORDER,
                                             scrollbar_button_hover_color=MUTED)
        self.scroll.pack(fill="both", expand=True)
        self.empty_lbl = ctk.CTkLabel(self.scroll, text="No files yet — add files or a folder above.",
                                      text_color=MUTED, fg_color=BG, font=ctk.CTkFont(FONT, 13))
        self.empty_lbl.pack(pady=40)

        ctk.CTkLabel(self, text="Reads files locally — nothing is uploaded  |  Twm3", text_color="#4a5163",
                     fg_color=BG, font=ctk.CTkFont(FONT, 11)).pack(pady=(0, 8))

    # ---------------------------------------------------------------- rows
    def _make_row(self, res):
        frame = ctk.CTkFrame(self.scroll, fg_color=CARD, corner_radius=10, border_width=1, border_color=BORDER)
        frame.pack(fill="x", pady=4)
        frame.grid_columnconfigure(2, weight=1)

        var = tk.BooleanVar(value=False)
        cb = ctk.CTkCheckBox(frame, text="", variable=var, width=20, fg_color=ACCENT, hover_color="#1f6fe0",
                             border_color=MUTED, bg_color=CARD, command=self._on_check)
        cb.grid(row=0, column=0, padx=(10, 2), pady=10)

        icon = self.icons.get(res["kind"], self.icons[None])
        ctk.CTkLabel(frame, image=icon, text="", fg_color=CARD).grid(row=0, column=1, padx=(2, 12), pady=10)

        mid = tk.Frame(frame, bg=CARD, bd=0, highlightthickness=0)
        mid.grid(row=0, column=2, sticky="w")
        tk.Label(mid, text=res["name"], fg=TEXT, bg=CARD, font=(FONT, 11, "bold"), anchor="w", bd=0).pack(anchor="w")
        sub = tk.Label(mid, text="Waiting…", fg=MUTED, bg=CARD, font=(FONT, 9), anchor="w", bd=0, justify="left")
        sub.pack(anchor="w")

        risk = tk.Label(frame, text="", bg=CARD, font=(FONT, 9, "bold"), bd=0)
        risk.grid(row=0, column=3, padx=10)

        btns = ctk.CTkFrame(frame, fg_color=CARD)
        btns.grid(row=0, column=4, padx=(0, 10))
        details_btn = self._small_btn(btns, "Details", lambda p=res["path"]: self.show_details(p), width=66)
        details_btn.pack(side="left", padx=(0, 6))
        details_btn.configure(state="disabled")
        clean_btn = self._small_btn(btns, "Clean", lambda p=res["path"]: self.start_clean([p]), width=60)
        clean_btn.pack(side="left")
        clean_btn.configure(state="disabled")
        map_btn = self._small_btn(btns, "Map", lambda p=res["path"]: self._open_map(p), width=50)

        w = dict(frame=frame, var=var, sub=sub, risk=risk, details_btn=details_btn, clean_btn=clean_btn,
                 map_btn=map_btn, btns=btns, res=res)
        self.rows[res["path"]] = w
        self.empty_lbl.pack_forget()
        return w

    def _open_map(self, path):
        res = self.rows[path]["res"]
        if res.get("gps"):
            webbrowser.open(res["gps"]["google"])

    def _set_row_scanning(self, path):
        w = self.rows[path]
        w["sub"].configure(text="Scanning…", fg=MUTED)

    def _set_row_result(self, res):
        w = self.rows[res["path"]]
        w["res"] = res
        if res.get("error"):
            w["sub"].configure(text=res["error"], fg=MUTED)
            w["risk"].configure(text="Error", fg=MUTED)
            return
        risk = tools.risk_of(res)
        w["risk"].configure(text=tools.RISK_LABEL[risk], fg=RISK_COLOR[risk])
        labels = tools.flag_labels(res)
        s = res.get("summary", {})
        bits = [res.get("format", ""), pe.human_size(res.get("size", 0))]
        if s.get("width"):
            bits.append(f"{s['width']}×{s['height']}")
        if s.get("camera", "").strip():
            bits.append(s["camera"])
        line1 = "  ·  ".join(b for b in bits if b)
        line2 = ("Found: " + ", ".join(labels[:4]) + ("…" if len(labels) > 4 else "")) if labels else "No metadata found"
        w["sub"].configure(text=f"{line1}\n{line2}")
        w["details_btn"].configure(state="normal")
        has_removable = bool(set(res.get("flags", {})) & set(pe.CATS)) if risk != "none" else False
        w["clean_btn"].configure(state="normal" if res["kind"] not in ("gif", "bmp") and has_removable else "disabled")
        if res.get("gps"):
            w["map_btn"].grid_forget()
            w["map_btn"].pack(in_=w["btns"], side="left", padx=(6, 0))
        self._update_action_buttons()

    def _on_check(self):
        self._update_action_buttons()

    def _checked(self):
        return [p for p, w in self.rows.items() if w["var"].get()]

    def _toggle_all(self):
        on = self.select_all_var.get()
        for w in self.rows.values():
            w["var"].set(on)
        self._update_action_buttons()

    def _update_action_buttons(self):
        n = len(self._checked())
        self.clean_sel_btn.configure(state="normal" if n else "disabled", text=f"Clean selected ({n})" if n else "Clean selected")
        self.clean_all_btn.configure(state="normal" if self.rows else "disabled")
        self.export_btn.configure(state="normal" if self.results else "disabled")

    def clear_all(self):
        if self.running:
            return
        for w in self.rows.values():
            w["frame"].destroy()
        self.rows.clear()
        self.results.clear()
        self.select_all_var.set(False)
        self.empty_lbl.pack(pady=40)
        self._update_action_buttons()
        self.status_lbl.configure(text="Add files or a folder to begin  |  Ctrl+E export  |  Esc stop")
        self.bar.set(0)

    # ---------------------------------------------------------------- scanning
    def pick_files(self):
        paths = filedialog.askopenfilenames(title="Add files")
        if paths:
            self._ingest(list(paths))

    def pick_folder(self):
        path = filedialog.askdirectory(title="Add folder")
        if path:
            self._ingest([path])

    def _ingest(self, paths):
        self.recursive = bool(self.recur_sw.get())
        files = pe.collect_files(paths, recursive=self.recursive)
        files = [f for f in files if f not in self.rows]
        if not files:
            if not self.rows:
                self.status_lbl.configure(text="No supported files found in what you added.")
            return
        for f in files:
            stub = pe._new_result(f)
            self._make_row(stub)
        self.total = len(self.rows)
        self.scanned = sum(1 for w in self.rows.values() if w["res"].get("kind") is not None or w["res"].get("error"))
        self.running = True
        self.stop_evt.clear()
        self.stop_btn.configure(state="normal")
        self.status_lbl.configure(text=f"Scanning 0 / {len(files)}")
        threading.Thread(target=self._scan_worker, args=(files,), daemon=True).start()

    def _scan_worker(self, files):
        done = 0
        for f in files:
            if self.stop_evt.is_set():
                break
            self.q.put(("scanning", f))
            try:
                res = pe.scan_file(f)
            except Exception as e:
                res = pe._new_result(f)
                res["error"] = f"{type(e).__name__}: {e}"
            done += 1
            self.q.put(("scanned", (res, done, len(files))))
        self.q.put(("scan_done", None))

    def stop(self):
        if self.running:
            self.stop_evt.set()
            self.status_lbl.configure(text="Stopping…")

    def _poll(self):
        try:
            for _ in range(100):
                kind, data = self.q.get_nowait()
                if kind == "scanning":
                    self._set_row_scanning(data)
                elif kind == "scanned":
                    res, done, total = data
                    self.results.append(res)
                    self._set_row_result(res)
                    if done % 3 == 0 or done == total:
                        self.bar.set(done / max(total, 1))
                    self.status_lbl.configure(text=f"Scanning {done} / {total}")
                elif kind == "scan_done":
                    self.running = False
                    self.stop_btn.configure(state="disabled")
                    st = tools.stats(self.results)
                    self.status_lbl.configure(
                        text=f"Done  |  {st['total']} scanned, {st['high']} high risk, "
                             f"{st['with_gps']} with GPS, {st['errors']} errors")
                    self.bar.set(1)
                    self._update_action_buttons()
                elif kind == "clean_progress":
                    path, res = data
                    self._apply_clean_result(path, res)
                elif kind == "clean_done":
                    self._on_clean_done(data)
        except queue.Empty:
            pass
        self.after(80, self._poll)

    # ---------------------------------------------------------------- cleaning
    def _selected_cats(self):
        return {c for c in pe.CATS if self.cat_sw[c].get()}

    def start_clean(self, paths):
        paths = [p for p in paths if p in self.rows and self.rows[p]["clean_btn"].cget("state") == "normal"]
        if not paths:
            messagebox.showinfo(APP_NAME, "Nothing to clean — selected files have no removable metadata.")
            return
        cats = self._selected_cats()
        if not cats:
            messagebox.showwarning(APP_NAME, "Turn on at least one category to remove.")
            return
        keep = bool(self.orient_sw.get())
        self.keep_orientation = keep
        self.cats_on = {c: (c in cats) for c in pe.CATS}
        self._save_config()
        folder = filedialog.askdirectory(title="Save cleaned copies to…")
        if not folder:
            return
        threading.Thread(target=self._clean_worker, args=(paths, cats, keep, folder), daemon=True).start()

    def _clean_worker(self, paths, cats, keep, folder):
        for p in paths:
            try:
                res = pe.clean_file(p, folder, cats, keep)
            except Exception as e:
                res = {"ok": False, "message": f"{type(e).__name__}: {e}", "src": p}
            self.q.put(("clean_progress", (p, res)))
        self.q.put(("clean_done", (len(paths), folder)))

    def _apply_clean_result(self, path, res):
        w = self.rows.get(path)
        if not w:
            return
        if res["ok"]:
            saved = os.path.basename(res["dst"])
            note = f"Cleaned → {saved}" + ("  (some data remained, see Details)" if res["leftover"] else "")
            w["sub"].configure(text=w["sub"].cget("text") + f"\n✓ {note}")
        else:
            w["sub"].configure(text=w["sub"].cget("text") + f"\n✗ {res['message']}")

    def _on_clean_done(self, data):
        n, folder = data
        self.status_lbl.configure(text=f"Cleaned {n} file(s) → {folder}")
        if messagebox.askyesno(APP_NAME, f"Cleaned {n} file(s) into:\n{folder}\n\nOpen that folder now?"):
            try:
                if sys.platform == "win32":
                    os.startfile(folder)
                elif sys.platform == "darwin":
                    os.system(f'open "{folder}"')
                else:
                    os.system(f'xdg-open "{folder}"')
            except Exception:
                pass

    # ---------------------------------------------------------------- details window
    def show_details(self, path):
        res = self.rows[path]["res"]
        win = self._top(f"Details - {os.path.basename(path)}", 640, 620)
        box = ctk.CTkFrame(win, fg_color=BG)
        box.pack(fill="both", expand=True, padx=18, pady=16)
        head = ctk.CTkFrame(box, fg_color=BG)
        head.pack(fill="x")
        ctk.CTkLabel(head, text=res["name"], font=ctk.CTkFont(FONT, 16, "bold"), text_color=TEXT,
                     fg_color=BG, wraplength=460, justify="left").pack(side="left")
        risk = tools.risk_of(res)
        ctk.CTkLabel(head, text=tools.RISK_LABEL[risk], text_color=RISK_COLOR[risk], fg_color=BG,
                     font=ctk.CTkFont(FONT, 12, "bold")).pack(side="right")
        if res.get("gps"):
            g = res["gps"]
            link = tk.Label(box, text=f"📍 {g['lat']:.6f}, {g['lon']:.6f}  —  open in Maps", fg=ACCENT, bg=BG,
                            cursor="hand2", font=(FONT, 11), anchor="w")
            link.pack(anchor="w", pady=(4, 8))
            link.bind("<Button-1>", lambda e: webbrowser.open(g["google"]))
        txt = ctk.CTkTextbox(box, fg_color=CARD, text_color=TEXT, border_width=1, border_color=BORDER,
                             font=("Consolas", 11), wrap="word")
        txt.pack(fill="both", expand=True, pady=(0, 10))
        txt.insert("1.0", tools.pretty_details(res))
        txt.configure(state="disabled")
        btns = ctk.CTkFrame(box, fg_color=BG)
        btns.pack(fill="x")
        self._small_btn(btns, "Copy", lambda: (self.clipboard_clear(), self.clipboard_append(tools.pretty_details(res))),
                        width=80).pack(side="left")
        if res["kind"] not in ("gif", "bmp") and set(res.get("flags", {})) & set(pe.CATS):
            self._small_btn(btns, "Clean this file", lambda: (win.destroy(), self.start_clean([path])),
                            width=130).pack(side="right")

    # ---------------------------------------------------------------- export
    def export(self):
        if not self.results:
            messagebox.showinfo(APP_NAME, "Scan some files first.")
            return
        path = filedialog.asksaveasfilename(defaultextension=".html", initialfile="twm3_photo_report",
                                            filetypes=[("HTML report", "*.html"), ("CSV", "*.csv"), ("JSON", "*.json")])
        if not path:
            return
        when = datetime.now().strftime("%Y-%m-%d %H:%M")
        ext = os.path.splitext(path)[1].lower()
        with open(path, "w", encoding="utf-8", newline="") as f:
            if ext in (".html", ".htm"):
                f.write(tools.build_html(self.results, when, VERSION))
            elif ext == ".json":
                f.write(tools.build_json(self.results, when))
            else:
                f.write(tools.build_csv(self.results))
        self.status_lbl.configure(text=f"Saved: {path}")
        if ext in (".html", ".htm"):
            try:
                webbrowser.open(Path(path).resolve().as_uri())
            except Exception:
                pass

    # ---------------------------------------------------------------- About
    def open_about(self):
        if self._alive(self._about_win):
            self._about_win.lift()
            return
        win = self._top(f"About - {APP_NAME}", 560, 560)
        self._about_win = win
        box = ctk.CTkFrame(win, fg_color=BG)
        box.pack(fill="both", expand=True, padx=24, pady=20)
        ctk.CTkLabel(box, text=APP_NAME, font=ctk.CTkFont(FONT, 24, "bold"), text_color=TEXT,
                     fg_color=BG).pack(anchor="w")
        ctk.CTkLabel(box, text=f"Version {VERSION}", font=ctk.CTkFont(FONT, 12), text_color=MUTED,
                     fg_color=BG).pack(anchor="w")
        ctk.CTkLabel(box, text="Reads and removes GPS, device, author, date and other hidden metadata "
                               "from photos, videos and PDFs — entirely on your own computer.",
                     font=ctk.CTkFont(FONT, 13), text_color=TEXT, fg_color=BG, wraplength=480,
                     justify="left").pack(anchor="w", pady=(12, 20))
        links = [("YouTube", "https://www.youtube.com/@twm3"), ("Telegram", "https://t.me/teamworkm3"),
                 ("TikTok", "https://www.tiktok.com/@twm3_3"), ("Facebook", "https://www.facebook.com/teamworkm3"),
                 ("Website", "https://www.twm3.org")]
        for title, url in links:
            row = ctk.CTkFrame(box, fg_color=CARD, corner_radius=10, border_width=1, border_color=BORDER)
            row.pack(fill="x", pady=4)
            tk.Label(row, text=title, fg=TEXT, bg=CARD, font=(FONT, 11, "bold")).pack(side="left", padx=14, pady=10)
            ctk.CTkButton(row, text="Open", width=64, height=28, fg_color=CARD_HI, hover_color="#202638",
                          command=lambda u=url: webbrowser.open(u)).pack(side="right", padx=12)
        ctk.CTkLabel(box, text="Reads files locally — nothing is uploaded", text_color="#4a5163", fg_color=BG,
                     font=ctk.CTkFont(FONT, 11)).pack(side="bottom", pady=(10, 0))


if __name__ == "__main__":
    App().mainloop()
