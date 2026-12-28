#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""取景框 · 截图去黑边工具（图形界面版）

只从四周裁掉均匀纯黑的边条（行/列均值 ≤ 1.5、最亮 ≤ 32、厚度 ≥ 3px），
不缩放、不拉伸、不改画面比例；可原地替换，也可另存副本。
依赖：Python 3 + Pillow（tkinter 为 Python 自带）。
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import struct
import subprocess
import threading
import traceback
from pathlib import Path

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from PIL import Image, ImageDraw, ImageTk, JpegImagePlugin, PngImagePlugin

try:  # 拖拽支持（pip install tkinterdnd2）；没装也能用，只是不能拖
    from tkinterdnd2 import DND_FILES, TkinterDnD
    _DND = True
except Exception:  # pragma: no cover
    DND_FILES = None
    TkinterDnD = None
    _DND = False

try:  # 高分屏不糊
    import ctypes
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    pass

EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
BAR_MEAN = 1.5   # 边条平均亮度上限（0-255）
BAR_MAX = 32     # 边条内单个像素亮度上限
MIN_THICK = 3    # 小于 3px 的细线不算黑边
PREVIEW_W, PREVIEW_H = 400, 270
_CFG_PATH = Path(os.environ.get("APPDATA") or Path.home()) / "QuJingKuang" / "settings.json"


def load_cfg() -> dict:
    try:
        return json.loads(_CFG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_cfg(d: dict) -> None:
    try:
        _CFG_PATH.parent.mkdir(parents=True, exist_ok=True)
        _CFG_PATH.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def _make_icon():
    """程序图标：深色底 + 青色取景框四角 + 中间一块小画面。"""
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([2, 2, 61, 61], radius=13, fill=(24, 36, 48, 255))
    c = (96, 224, 255, 255)
    for (cx, cy, sx, sy) in ((11, 11, 1, 1), (52, 11, -1, 1), (11, 52, 1, -1), (52, 52, -1, -1)):
        d.line([(cx + sx * 12, cy), (cx, cy), (cx, cy + sy * 12)], fill=c, width=4, joint="curve")
    d.rectangle([22, 24, 42, 40], fill=(255, 212, 102, 255))
    return img


# --------------------------------------------------------------------------
# 核心：识别黑边 / 裁剪 / 保存
# --------------------------------------------------------------------------
def _boundary_max(data: bytes, w: int, h: int, side: str, bar: int) -> int:
    """黑边内侧前 3 行/列（内容边界带）的最亮像素值。"""
    mx = 0
    for k in range(3):
        if side == "T":
            y = bar + k
            if y >= h:
                break
            v = max(data[y * w:(y + 1) * w])
        elif side == "B":
            y = h - 1 - bar - k
            if y < 0:
                break
            v = max(data[y * w:(y + 1) * w])
        elif side == "L":
            x = bar + k
            if x >= w:
                break
            v = max(data[x::w])
        else:
            x = w - 1 - bar - k
            if x < 0:
                break
            v = max(data[x::w])
        if v > mx:
            mx = v
    return mx


def detect_bars(im: Image.Image, bar_mean: float = BAR_MEAN, bar_max: int = BAR_MAX,
                min_thick: int = MIN_THICK) -> tuple[int, int, int, int]:
    """从四条边向内逐行/逐列扫描，返回 (左, 上, 右, 下) 的黑边像素厚度。

    判定：边缘每一行/列 平均亮度 ≤ bar_mean 且 最亮像素 ≤ bar_max 才算黑边；
    另加一道“对称性保护”：上下（或左右）黑边厚度差很多，且厚的一侧边界处
    没有亮像素（说明只是暗画面、不是真黑边）时，按薄的一侧回退，避免切到暗场景。
    """
    g = im.convert("L")
    w, h = g.size
    data = g.tobytes()

    def row_stat(y: int):
        row = data[y * w:(y + 1) * w]
        return sum(row) / w, max(row)

    def col_stat(x: int):
        col = data[x::w]
        return sum(col) / h, max(col)

    def is_bar(mean: float, mx: int) -> bool:
        return mean <= bar_mean and mx <= bar_max

    top = 0
    while top < h:
        m, mx = row_stat(top)
        if is_bar(m, mx):
            top += 1
        else:
            break
    bottom = 0
    while bottom < h - top:
        m, mx = row_stat(h - 1 - bottom)
        if is_bar(m, mx):
            bottom += 1
        else:
            break
    left = 0
    while left < w:
        m, mx = col_stat(left)
        if is_bar(m, mx):
            left += 1
        else:
            break
    right = 0
    while right < w - left:
        m, mx = col_stat(w - 1 - right)
        if is_bar(m, mx):
            right += 1
        else:
            break

    # —— 对称性保护（借鉴 autocrop 的“边界支撑”思路）——
    # 正常情况下上下/左右黑边厚度接近；若差很多，而厚的那侧边界处根本没有亮像素，
    # 多半是把暗画面当成黑边了，回退到薄的一侧。
    if top >= min_thick and bottom >= min_thick and abs(top - bottom) > 8:
        big_side = "T" if top > bottom else "B"
        if _boundary_max(data, w, h, big_side, max(top, bottom)) < 40:
            if top > bottom:
                top = bottom
            else:
                bottom = top
    if left >= min_thick and right >= min_thick and abs(left - right) > 8:
        big_side = "L" if left > right else "R"
        if _boundary_max(data, w, h, big_side, max(left, right)) < 40:
            if left > right:
                left = right
            else:
                right = left

    # —— 单侧弱边界保护：只有一侧像黑边、对侧没有，且边界处根本没有亮像素
    #（说明只是风景很暗的画面，不是黑边）→ 不裁 ——
    if top > 0 and bottom == 0 and _boundary_max(data, w, h, "T", top) < 40:
        top = 0
    if bottom > 0 and top == 0 and _boundary_max(data, w, h, "B", bottom) < 40:
        bottom = 0
    if left > 0 and right == 0 and _boundary_max(data, w, h, "L", left) < 40:
        left = 0
    if right > 0 and left == 0 and _boundary_max(data, w, h, "R", right) < 40:
        right = 0

    if left < min_thick:
        left = 0
    if top < min_thick:
        top = 0
    if right < min_thick:
        right = 0
    if bottom < min_thick:
        bottom = 0
    # 安全阀：不允许裁掉 80% 以上
    if (left + right) >= w * 0.8 or (top + bottom) >= h * 0.8:
        return 0, 0, 0, 0
    return left, top, right, bottom


def save_cropped(im: Image.Image, cropped: Image.Image, src: Path, dst: Path) -> None:
    """按原格式保存，尽量沿用原图的压缩参数与元数据。"""
    fmt = im.format or ("JPEG" if src.suffix.lower() in (".jpg", ".jpeg") else "PNG")
    if fmt == "PNG":
        pnginfo = PngImagePlugin.PngInfo()
        if "srgb" in im.info:
            pnginfo.add(b"sRGB", bytes([int(im.info["srgb"]) & 0xFF]))
        if "gamma" in im.info:
            pnginfo.add(b"gAMA", struct.pack(">I", int(round(float(im.info["gamma"]) * 100000))))
        kw = {"pnginfo": pnginfo}
        if "icc_profile" in im.info:
            kw["icc_profile"] = im.info["icc_profile"]
        if "dpi" in im.info:
            kw["dpi"] = im.info["dpi"]
        cropped.save(dst, "PNG", **kw)
    elif fmt == "JPEG":
        kw = dict(qtables=im.quantization, subsampling=JpegImagePlugin.get_sampling(im))
        if "dpi" in im.info:
            kw["dpi"] = im.info["dpi"]
        if im.info.get("exif"):
            kw["exif"] = im.info["exif"]
        cropped.save(dst, "JPEG", **kw)
    else:
        kw = {}
        if "dpi" in im.info:
            kw["dpi"] = im.info["dpi"]
        if "icc_profile" in im.info:
            kw["icc_profile"] = im.info["icc_profile"]
        cropped.save(dst, format=fmt, **kw)


def _set_creation_time(path: Path, ns: int) -> None:
    """Windows：把文件的“创建时间”设为指定时间（ns 为 Unix 纪元纳秒）。"""
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return
    k32 = ctypes.windll.kernel32
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                wintypes.HANDLE]
    k32.SetFileTime.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k32.CreateFileW(str(path), 0x0100, 0x7, None, 3, 0, None)  # FILE_WRITE_ATTRIBUTES
    if h in (None, wintypes.HANDLE(-1).value):
        return
    ft = wintypes.FILETIME()
    v = ns // 100 + 116444736000000000
    ft.dwLowDateTime = v & 0xFFFFFFFF
    ft.dwHighDateTime = (v >> 32) & 0xFFFFFFFF
    k32.SetFileTime(h, ctypes.byref(ft), None, None)
    k32.CloseHandle(h)


def _keep_times(src_stat, dst: Path) -> None:
    """把原文件的访问/修改/创建时间复制到新文件，避免相册按日期分组时乱掉。"""
    try:
        os.utime(dst, ns=(src_stat.st_atime_ns, src_stat.st_mtime_ns))
    except Exception:
        pass
    if os.name == "nt":
        _set_creation_time(dst, src_stat.st_ctime_ns)


def process_one(src: Path, dst: Path, mode: str,
                bar_mean: float = BAR_MEAN, bar_max: int = BAR_MAX,
                min_thick: int = MIN_THICK, override=None) -> dict:
    """处理一张图。返回 dict(status, before, after, bars)。override 为手动微调的裁剪值。"""
    orig_st = src.stat()
    with Image.open(src) as im:
        im.load()
        w, h = im.size
        bars = override if override is not None else detect_bars(im, bar_mean, bar_max, min_thick)
        if not any(bars):
            if mode == "copy":
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                _keep_times(orig_st, dst)
            return dict(status="nobar", before=(w, h), after=(w, h), bars=(0, 0, 0, 0))
        l, t, r, b = bars
        cropped = im.crop((l, t, w - r, h - b))
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".tmp")
        try:
            save_cropped(im, cropped, src, tmp)
            with Image.open(tmp) as chk:
                chk.load()
                if chk.size != cropped.size:
                    raise RuntimeError(f"保存后尺寸不符: {chk.size} != {cropped.size}")
                if im.format == "PNG" and chk.tobytes() != cropped.tobytes():
                    raise RuntimeError("PNG 像素校验不一致")
            _keep_times(orig_st, tmp)
            os.replace(tmp, dst)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        return dict(status="cropped", before=(w, h), after=cropped.size, bars=bars)


def collect_images(path: Path, recursive: bool) -> list[Path]:
    if path.is_file():
        return [path] if path.suffix.lower() in EXTS else []
    it = path.rglob("*") if recursive else path.iterdir()
    res = []
    for p in sorted(it):
        if not p.is_file() or p.suffix.lower() not in EXTS:
            continue
        # 跳过本工具之前的输出文件夹
        if any(part.endswith("_去黑边") or part == "去黑边" for part in p.parts):
            continue
        res.append(p)
    return res


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------
_Base = TkinterDnD.Tk if _DND else tk.Tk


class App(_Base):
    def __init__(self):
        super().__init__()
        self.title("取景框 · 截图去黑边工具")
        # 窗口大小按屏幕自适应：默认 1380 宽，保证预览区 + 微调行都放得下
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w = min(1380, sw - 80)
        h = min(820, sh - 120)
        self.geometry(f"{w}x{h}+{max(10, (sw - w) // 2)}+{max(10, (sh - h) // 2 - 20)}")
        self.minsize(min(1120, sw - 40), min(700, sh - 80))
        self.option_add("*Font", ("Microsoft YaHei UI", 10))
        try:
            ttk.Style(self).theme_use("vista")
        except Exception:
            pass

        self.files: list[Path] = []
        self.base_dir: Path | None = None
        self.mode = tk.StringVar(value="inplace")
        self.recursive = tk.BooleanVar(value=True)
        # 高级设置（与命令行 --limit 类似，默认 1.5 / 32 / 3）
        self.cfg_mean = tk.DoubleVar(value=BAR_MEAN)
        self.cfg_max = tk.IntVar(value=BAR_MAX)
        self.cfg_min = tk.IntVar(value=MIN_THICK)
        self._preview_imgs = []  # 防止被垃圾回收
        self._busy = False
        self._q: queue.Queue = queue.Queue()
        self._last_dst: dict[Path, Path] = {}   # 处理时 src → 输出文件，双击时优先打开输出
        self.manual: dict[Path, tuple[int, int, int, int]] = {}   # 手动微调的裁剪值（覆盖自动判定）
        self._all_files: list[Path] = []        # 筛选前的完整列表
        self.filter_var = tk.StringVar()
        self._cur_file: Path | None = None
        self._tune_syncing = False
        self._saved_dir = ""
        self._pv_cache = None      # (path, rgb原图, w, h, 原图缩略图)
        self._pv_geo = None        # (缩略宽, 缩略高, sx, sy, 原图宽, 原图高)  用于拖红线换算
        self._drag_edge = None     # 正在拖的边：l / r / t / b

        # 读取上次的文件夹和设置
        cfg = load_cfg()
        if cfg.get("mode") in ("inplace", "copy"):
            self.mode.set(cfg["mode"])
        if "recursive" in cfg:
            self.recursive.set(bool(cfg["recursive"]))
        for var, key, cast in ((self.cfg_mean, "cfg_mean", float),
                               (self.cfg_max, "cfg_max", int),
                               (self.cfg_min, "cfg_min", int)):
            try:
                var.set(cast(cfg.get(key, var.get())))
            except Exception:
                pass
        self._saved_dir = str(cfg.get("last_dir") or "")

        self._build()
        self._set_icon()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        if _DND:
            self._enable_dnd()
        # 快捷键：Ctrl+Enter 开始处理，Ctrl+F 聚焦筛选框
        self.bind_all("<Control-Return>", self._on_ctrl_enter)
        self.bind_all("<Control-f>", self._focus_filter)
        # 启动时自动回到上次的文件夹
        if self._saved_dir and Path(self._saved_dir).is_dir():
            try:
                self.base_dir = Path(self._saved_dir)
                self._reload_from_base()
            except Exception:
                self.base_dir = None

    def _set_icon(self):
        try:
            img = _make_icon()
            self._icon_img = ImageTk.PhotoImage(img)
            self.iconphoto(True, self._icon_img)
            ico = Path(__file__).with_name("取景框.ico")
            if not ico.exists():
                img.save(ico, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64)])
        except Exception:
            pass

    def _save_cfg(self):
        last = (str(self.base_dir) if self.base_dir is not None
                else (str(self.files[0].parent) if self.files else self._saved_dir))
        save_cfg({"last_dir": last, "mode": self.mode.get(),
                  "recursive": bool(self.recursive.get()),
                  "cfg_mean": float(self.cfg_mean.get()),
                  "cfg_max": int(self.cfg_max.get()),
                  "cfg_min": int(self.cfg_min.get())})

    def _on_ctrl_enter(self, _evt=None):
        self.start()
        return "break"

    def _focus_filter(self, _evt=None):
        self.ent_filter.focus_set()
        self.ent_filter.select_range(0, "end")
        return "break"

    # ---------- 界面 ----------
    def _build(self):
        pad = dict(padx=12, pady=6)

        # ① 选择
        f1 = ttk.LabelFrame(self, text=" ① 选择要处理的图片或文件夹 ")
        f1.pack(fill="x", **pad)
        row = ttk.Frame(f1)
        row.pack(fill="x", padx=10, pady=8)
        ttk.Button(row, text="选择图片…", command=self.pick_files).pack(side="left")
        ttk.Button(row, text="选择文件夹…", command=self.pick_folder).pack(side="left", padx=(8, 0))
        ttk.Button(row, text="清空列表", command=self.clear_list).pack(side="left", padx=(8, 0))
        ttk.Checkbutton(row, text="包含子文件夹", variable=self.recursive,
                        command=self._reload_from_base).pack(side="left", padx=(14, 0))
        self.lbl_sel = ttk.Label(row, text="尚未选择（图片 / 文件夹可直接拖进窗口）", foreground="#555")
        self.lbl_sel.pack(side="left", padx=(14, 0))

        # 主体：列表 + 预览
        mid = ttk.Frame(self)
        mid.pack(fill="both", expand=True, padx=12, pady=(0, 6))
        left = ttk.Frame(mid)
        left.pack(side="left", fill="both", expand=False)
        fbox = ttk.Frame(left)
        fbox.pack(side="top", fill="x", pady=(0, 4))
        ttk.Label(fbox, text="筛选:").pack(side="left")
        self.ent_filter = ttk.Entry(fbox, textvariable=self.filter_var)
        self.ent_filter.pack(side="left", fill="x", expand=True, padx=(4, 0))
        self.filter_var.trace_add("write", self._apply_filter)
        self.lst = tk.Listbox(left, width=34, height=15, activestyle="none",
                              exportselection=False, selectmode="browse")
        sb = ttk.Scrollbar(left, orient="vertical", command=self.lst.yview)
        self.lst.configure(yscrollcommand=sb.set)
        self.lst.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        self.lst.bind("<<ListboxSelect>>", self._on_select)
        self.lst.bind("<Double-Button-1>", self._on_dblclick)

        right = ttk.LabelFrame(mid, text=" 预览（红框 = 将裁掉的黑边；可直接拖红线，或在下方改数字） ")
        right.pack(side="left", fill="both", expand=True, padx=(10, 0))
        bottom = ttk.Frame(right)
        bottom.pack(side="bottom", fill="x")
        self.lbl_info = ttk.Label(bottom, text="", foreground="#0a6")
        self.lbl_info.pack(side="top")
        tune = ttk.Frame(bottom)
        tune.pack(side="top", fill="x", padx=6, pady=(2, 6))
        ttk.Label(tune, text="手动微调(px):").pack(side="left")
        self.var_t = tk.StringVar()
        self.var_b = tk.StringVar()
        self.var_l = tk.StringVar()
        self.var_r = tk.StringVar()
        for short, v in (("上", self.var_t), ("下", self.var_b), ("左", self.var_l), ("右", self.var_r)):
            ttk.Label(tune, text=short).pack(side="left", padx=(8, 0))
            ttk.Spinbox(tune, from_=0, to=5000, width=4, textvariable=v,
                        command=self._on_manual_change).pack(side="left", padx=(2, 0))
            v.trace_add("write", self._on_manual_change)
        ttk.Button(tune, text="恢复自动", command=self._reset_manual).pack(side="left", padx=(12, 0))
        ttk.Button(tune, text="放大微调…", command=self.open_fine_tune).pack(side="left", padx=(8, 0))
        self.lbl_before = ttk.Label(right, text="选择图片后在这里预览", anchor="center")
        self.lbl_before.pack(side="left", expand=True, padx=8, pady=8)
        self.lbl_after = ttk.Label(right, text="", anchor="center")
        self.lbl_after.pack(side="left", expand=True, padx=8, pady=8)
        self.lbl_before.bind("<Double-Button-1>", self._on_dblclick)
        self.lbl_after.bind("<Double-Button-1>", self._on_dblclick)
        # 在左边原图上按住红线拖动 → 微调
        self.lbl_before.bind("<Motion>", self._on_pv_motion)
        self.lbl_before.bind("<ButtonPress-1>", self._on_pv_press)
        self.lbl_before.bind("<B1-Motion>", self._on_pv_drag)
        self.lbl_before.bind("<ButtonRelease-1>", self._on_pv_release)
        self.lbl_before.bind("<Leave>", self._on_pv_leave)

        # ② 处理方式
        f2 = ttk.LabelFrame(self, text=" ② 处理方式 ")
        f2.pack(fill="x", padx=12, pady=6)
        r = ttk.Frame(f2)
        r.pack(fill="x", padx=10, pady=6)
        ttk.Radiobutton(r, text="原地替换原图（不保留副本）", variable=self.mode,
                        value="inplace").pack(side="left")
        ttk.Radiobutton(r, text="另存副本到旁边的「_去黑边」文件夹（原图不动）",
                        variable=self.mode, value="copy").pack(side="left", padx=(18, 0))
        self.btn_start = ttk.Button(r, text="开始处理（Ctrl+Enter）", command=self.start)
        self.btn_start.pack(side="right")
        ttk.Button(r, text="高级设置…", command=self.open_advanced).pack(side="right", padx=(0, 8))

        # 进度
        p = ttk.Frame(self)
        p.pack(fill="x", padx=12, pady=(0, 4))
        self.pb = ttk.Progressbar(p, mode="determinate")
        self.pb.pack(side="left", fill="x", expand=True)
        self.lbl_status = ttk.Label(p, text="就绪", width=30, anchor="e")
        self.lbl_status.pack(side="left", padx=(10, 0))
        self.btn_open = ttk.Button(p, text="打开输出位置", command=self.open_output, state="disabled")
        self.btn_open.pack(side="left", padx=(8, 0))
        self.last_out_dir = None

        # 日志
        f3 = ttk.LabelFrame(self, text=" 日志 ")
        f3.pack(fill="both", expand=False, padx=12, pady=(0, 10))
        self.txt = tk.Text(f3, height=8, state="disabled", wrap="none")
        ttk.Scrollbar(f3, orient="vertical", command=self.txt.yview).pack(side="right", fill="y")
        self.txt.pack(side="left", fill="both", expand=True, padx=6, pady=6)
        self.txt.tag_configure("ok", foreground="#0a6")
        self.txt.tag_configure("warn", foreground="#c60")
        self.txt.tag_configure("err", foreground="#c00")

    # ---------- 拖拽 ----------
    def _enable_dnd(self):
        """把整个窗口（含列表、预览区）注册为拖放目标。"""
        stack = [self]
        while stack:
            w = stack.pop()
            try:
                stack.extend(w.winfo_children())
            except Exception:
                pass
            try:
                w.drop_target_register(DND_FILES)
                w.dnd_bind("<<Drop>>", self.on_drop)
            except Exception:
                pass

    def on_drop(self, event):
        """把拖进来的图片 / 文件夹直接加载。"""
        if self._busy:
            return
        try:
            raw = self.tk.splitlist(event.data)
        except Exception:
            raw = [getattr(event, "data", "")]
        paths = [Path(x) for x in raw if x]
        paths = [p for p in paths if p.exists()]
        if not paths:
            return
        # 拖进来单个文件夹 → 等同于「选择文件夹」
        if len(paths) == 1 and paths[0].is_dir():
            self.base_dir = paths[0]
            self._reload_from_base()
            return
        # 其它情况（多张图片 / 多个文件夹 / 混合）：汇总成文件列表
        files: list[Path] = []
        for p in paths:
            if p.is_dir():
                files.extend(collect_images(p, self.recursive.get()))
            elif p.suffix.lower() in EXTS:
                files.append(p)
        uniq, seen = [], set()
        for f in files:
            if f not in seen:
                seen.add(f)
                uniq.append(f)
        if not uniq:
            messagebox.showinfo("提示", "拖进来的内容里没有支持的图片（png / jpg / webp / bmp / tif）")
            return
        self.base_dir = None
        self._set_files(uniq)

    # ---------- 选择文件 ----------
    def clear_list(self):
        """清空已选列表 / 预览 / 日志，回到初始状态。"""
        if self._busy:
            return
        self.files = []
        self._all_files = []
        self.manual.clear()
        self._cur_file = None
        self._pv_geo = None
        self._pv_cache = None
        self.base_dir = None
        if self.filter_var.get():
            self.filter_var.set("")          # 触发 _apply_filter 清空列表
        self.lst.delete(0, "end")
        self._preview_imgs = []
        self.lbl_sel.configure(text="尚未选择（图片 / 文件夹可直接拖进窗口）")
        self.lbl_before.configure(image="", text="选择图片后在这里预览")
        self.lbl_after.configure(image="", text="")
        self.lbl_info.configure(text="")
        self._sync_tune_vars((0, 0, 0, 0))
        self.pb.configure(value=0)
        self.lbl_status.configure(text="就绪")
        self.last_out_dir = None
        self._last_dst = {}
        self.btn_open.configure(state="disabled")
        self.txt.configure(state="normal")
        self.txt.delete("1.0", "end")
        self.txt.configure(state="disabled")

    def pick_files(self):
        paths = filedialog.askopenfilenames(
            title="选择图片",
            initialdir=self._saved_dir or None,
            filetypes=[("图片", "*.png *.jpg *.jpeg *.webp *.bmp *.tif *.tiff"), ("所有文件", "*.*")])
        if not paths:
            return
        self.base_dir = None
        self._saved_dir = str(Path(paths[0]).parent)
        self._set_files([Path(p) for p in paths])

    def pick_folder(self):
        d = filedialog.askdirectory(title="选择图片文件夹", initialdir=self._saved_dir or None)
        if not d:
            return
        self.base_dir = Path(d)
        self._saved_dir = d
        self._reload_from_base()

    def _reload_from_base(self):
        if self.base_dir is None:
            return
        self._saved_dir = str(self.base_dir)
        self._set_files(collect_images(self.base_dir, self.recursive.get()))

    def _set_files(self, files: list[Path]):
        self._all_files = list(files)
        self.manual.clear()
        self._cur_file = None
        if self.filter_var.get():
            self.filter_var.set("")          # 会触发 _apply_filter
        else:
            self._apply_filter()

    def _apply_filter(self, *_a):
        """按文件名关键字筛选列表。"""
        kw = self.filter_var.get().strip().lower()
        src = self._all_files
        files = [p for p in src if kw in p.name.lower()] if kw else list(src)
        self.files = files
        self.lst.delete(0, "end")
        for p in files:
            try:
                name = str(p.relative_to(self.base_dir)) if self.base_dir else p.name
            except ValueError:
                name = p.name
            self.lst.insert("end", name)
        if files:
            if kw:
                self.lbl_sel.configure(text=f"筛选出 {len(files)}/{len(src)} 张（双击列表可打开图片）")
            else:
                self.lbl_sel.configure(text=f"已选 {len(files)} 张（双击列表可打开图片）")
            self.lst.selection_clear(0, "end")
            self.lst.selection_set(0)
            self._show_preview(files[0])
        else:
            self.lbl_sel.configure(text="没有符合条件的图片" if kw else "该位置没有图片")
            self._cur_file = None
            self._pv_geo = None
            self.lbl_before.configure(image="", text="选择图片后在这里预览")
            self.lbl_after.configure(image="", text="")
            self.lbl_info.configure(text="")

    def _on_select(self, _evt=None):
        sel = self.lst.curselection()
        if sel and sel[0] < len(self.files):
            self._show_preview(self.files[sel[0]])

    def _on_dblclick(self, _evt=None):
        """双击列表项或预览图 → 用系统默认看图器打开这张图片。"""
        sel = self.lst.curselection()
        idx = sel[0] if sel else 0
        if 0 <= idx < len(self.files):
            self._open_image(self.files[idx])

    def _open_image(self, p: Path):
        target = self._last_dst.get(p, p) if self._last_dst else p
        if not target.exists():
            target = p
        try:
            os.startfile(str(target))     # 用系统关联的看图软件打开
        except Exception as e:
            messagebox.showwarning("打开失败", str(e))

    def _sync_tune_vars(self, bars):
        """把裁剪值同步到预览下方的 4 个微调框（不触发回调）。"""
        self._tune_syncing = True
        try:
            l, t, r, b = bars
            self.var_t.set(str(t))
            self.var_b.set(str(b))
            self.var_l.set(str(l))
            self.var_r.set(str(r))
        finally:
            self._tune_syncing = False

    def _on_manual_change(self, *_a):
        """手动微调 上/下/左/右 像素值 → 仅对这一张生效，覆盖自动判定。"""
        if self._tune_syncing:
            return
        p = self._cur_file
        if p is None or p not in self.files:
            return
        try:
            t = int(float(self.var_t.get().strip()))
            b = int(float(self.var_b.get().strip()))
            l = int(float(self.var_l.get().strip()))
            r = int(float(self.var_r.get().strip()))
        except ValueError:
            return
        if min(t, b, l, r) < 0:
            return
        self.manual[p] = (l, t, r, b)
        self._show_preview(p)

    def _reset_manual(self):
        """当前图恢复成自动判定的裁剪值。"""
        p = self._cur_file
        if p is None:
            return
        self.manual.pop(p, None)
        self._show_preview(p)

    @staticmethod
    def _clamp_bars(w, h, l, t, r, b):
        l = max(0, min(int(l), w - 1))
        r = max(0, min(int(r), w - 1 - l))
        t = max(0, min(int(t), h - 1))
        b = max(0, min(int(b), h - 1 - t))
        return l, t, r, b

    def _bars_from_vars(self):
        """读当前 4 个微调框里的值（不合法返回 None）。"""
        try:
            l = int(float(self.var_l.get().strip()))
            t = int(float(self.var_t.get().strip()))
            r = int(float(self.var_r.get().strip()))
            b = int(float(self.var_b.get().strip()))
        except ValueError:
            return None
        if min(l, t, r, b) < 0:
            return None
        return l, t, r, b

    def _load_src(self, p: Path):
        """读原图并缓存（RGB 原图 + 缩略图），拖红线时不用反复读盘。"""
        c = self._pv_cache
        if c is not None and c[0] == p:
            return c[1], c[2], c[3], c[4]
        with Image.open(p) as im:
            im.load()
            rgb = im.convert("RGB")
        thumb = rgb.copy()
        thumb.thumbnail((PREVIEW_W, PREVIEW_H), Image.LANCZOS)
        self._pv_cache = (p, rgb, rgb.width, rgb.height, thumb)
        return rgb, rgb.width, rgb.height, thumb

    def _show_preview(self, p: Path):
        self._cur_file = p
        try:
            rgb, w, h, thumb = self._load_src(p)
            auto = detect_bars(rgb, self.cfg_mean.get(), self.cfg_max.get(), self.cfg_min.get())
            stored = self.manual.get(p)
            bars = self._clamp_bars(w, h, *(stored if stored is not None else auto))
            l, t, r, b = bars
            self._sync_tune_vars(bars)
            before = thumb.copy()
            bw, bh = before.size
            sx, sy = bw / w, bh / h
            self._pv_geo = (bw, bh, sx, sy, w, h)
            if any(bars):
                d = ImageDraw.Draw(before)
                if l:
                    d.rectangle([0, 0, max(1, int(l * sx) - 1), bh - 1], outline=(255, 60, 60), width=2)
                if t:
                    d.rectangle([0, 0, bw - 1, max(1, int(t * sy) - 1)], outline=(255, 60, 60), width=2)
                if r:
                    d.rectangle([min(bw - 2, bw - int(r * sx)), 0, bw - 1, bh - 1], outline=(255, 60, 60), width=2)
                if b:
                    d.rectangle([0, min(bh - 2, bh - int(b * sy)), bw - 1, bh - 1], outline=(255, 60, 60), width=2)
                after = rgb.crop((l, t, w - r, h - b))
                after.thumbnail((PREVIEW_W, PREVIEW_H), Image.LANCZOS)
                info = f"原图 {w}×{h} → 处理后 {w - l - r}×{h - t - b}（左{l} 上{t} 右{r} 下{b}）"
                if stored is not None:
                    info += " · 手动"
            else:
                after = thumb.copy()
                info = f"{w}×{h} · 未检测到黑边，不会改动" + ("（手动清零）" if stored is not None else "")
            self._preview_imgs = [ImageTk.PhotoImage(before), ImageTk.PhotoImage(after)]
            self.lbl_before.configure(image=self._preview_imgs[0], text="")
            self.lbl_after.configure(image=self._preview_imgs[1], text="")
            self.lbl_info.configure(text=info)
        except Exception as e:
            self._pv_geo = None
            self.lbl_before.configure(image="", text=f"预览失败: {e}")
            self.lbl_after.configure(image="", text="")
            self.lbl_info.configure(text="")

    # ---------- 在左边原图上拖红线微调 ----------
    def _edge_at(self, x, y):
        """鼠标落在哪条红边附近（7 像素内）→ 'l' / 'r' / 't' / 'b'，否则 None。"""
        g = self._pv_geo
        bars = self._bars_from_vars()
        if not g or bars is None:
            return None
        bw, bh, sx, sy, w, h = g
        l, t, r, b = bars
        dist = {
            "l": abs(x - l * sx),
            "r": abs(x - (bw - r * sx)),
            "t": abs(y - t * sy),
            "b": abs(y - (bh - b * sy)),
        }
        edge = min(dist, key=dist.get)
        return edge if dist[edge] <= 7 else None

    def _on_pv_motion(self, evt):
        if self._drag_edge:
            return
        edge = self._edge_at(evt.x, evt.y)
        cur = {"l": "sb_h_double_arrow", "r": "sb_h_double_arrow",
               "t": "sb_v_double_arrow", "b": "sb_v_double_arrow"}.get(edge, "")
        self.lbl_before.configure(cursor=cur)

    def _on_pv_press(self, evt):
        edge = self._edge_at(evt.x, evt.y)
        if edge:
            self._drag_edge = edge
            self._on_pv_drag(evt)

    def _on_pv_drag(self, evt):
        if not self._drag_edge or self._pv_geo is None or self._cur_file is None:
            return
        bw, bh, sx, sy, w, h = self._pv_geo
        bars = self._bars_from_vars()
        if bars is None:
            bars = (0, 0, 0, 0)
        l, t, r, b = bars
        x = max(0, min(evt.x, bw))
        y = max(0, min(evt.y, bh))
        edge = self._drag_edge
        if edge == "l":
            l = int(round(x / sx))
        elif edge == "r":
            r = int(round((bw - x) / sx))
        elif edge == "t":
            t = int(round(y / sy))
        elif edge == "b":
            b = int(round((bh - y) / sy))
        l, t, r, b = self._clamp_bars(w, h, l, t, r, b)
        self.manual[self._cur_file] = (l, t, r, b)
        self._show_preview(self._cur_file)

    def _on_pv_release(self, evt):
        self._drag_edge = None
        self._on_pv_motion(evt)

    def _on_pv_leave(self, _evt):
        if not self._drag_edge:
            self.lbl_before.configure(cursor="")

    # ---------- 放大微调窗口 ----------
    def open_fine_tune(self):
        """放大微调：大图 + 滚轮放大；框内 = 保留的画面，框外变暗 = 裁掉；拖红边精确对齐。"""
        p = self._cur_file
        if p is None:
            return
        try:
            rgb, w, h, _ = self._load_src(p)
            auto = detect_bars(rgb, self.cfg_mean.get(), self.cfg_max.get(), self.cfg_min.get())
        except Exception as e:
            messagebox.showwarning("打开失败", str(e))
            return
        cur = self._clamp_bars(w, h, *(self.manual.get(p, auto)))
        sw_, sh_ = self.winfo_screenwidth(), self.winfo_screenheight()
        win = tk.Toplevel(self)
        win.title(f"放大微调 — {p.name}")
        ww, wh = min(1280, sw_ - 60), min(860, sh_ - 90)
        win.geometry(f"{ww}x{wh}+{max(10, (sw_ - ww) // 2)}+{max(10, (sh_ - wh) // 2)}")
        win.transient(self)

        st = {"bars": list(cur), "s": 1.0, "cx": w / 2, "cy": h / 2, "fit": True,
              "fit_s": 1.0, "photo": None, "img": None, "drag": None, "off": 0.0,
              "syncing": False, "px": 0, "py": 0, "pcx": 0.0, "pcy": 0.0}
        self._ft = st

        bar = ttk.Frame(win)
        bar.pack(side="bottom", fill="x", padx=10, pady=8)
        ttk.Label(win, text="滚轮 = 以鼠标位置放大 · 放大后按住画面可上下左右拖动 · 拖红边 = 调整裁剪 · Esc 取消",
                  foreground="#666").pack(side="top", anchor="w", padx=10, pady=(6, 2))
        cv = tk.Canvas(win, bg="#2b2b2b", highlightthickness=0)
        cv.pack(side="top", fill="both", expand=True)

        ttk.Label(bar, text="裁掉(px):").pack(side="left")
        fvars = {}
        for key, short in (("t", "上"), ("b", "下"), ("l", "左"), ("r", "右")):
            ttk.Label(bar, text=short).pack(side="left", padx=(8, 0))
            v = tk.StringVar()
            fvars[key] = v
            ttk.Spinbox(bar, from_=0, to=5000, width=4, textvariable=v).pack(side="left", padx=(2, 0))
        zoom_lbl = ttk.Label(bar, text="", foreground="#666")
        ttk.Button(bar, text="确定", command=lambda: ok()).pack(side="right")
        ttk.Button(bar, text="取消", command=win.destroy).pack(side="right", padx=(0, 8))
        ttk.Button(bar, text="＋", width=2, command=lambda: zoom_at_center(1.25)).pack(side="left", padx=(12, 0))
        ttk.Button(bar, text="－", width=2, command=lambda: zoom_at_center(0.8)).pack(side="left", padx=(2, 0))
        zoom_lbl.pack(side="left", padx=(8, 0))
        ttk.Button(bar, text="适应窗口", command=lambda: (st.__setitem__("fit", True), draw())).pack(side="left", padx=(10, 0))
        ttk.Button(bar, text="自动判定", command=lambda: auto_reset()).pack(side="left", padx=(8, 0))

        def to_orig(x, y):
            cw, ch = cv.winfo_width(), cv.winfo_height()
            return st["cx"] + (x - cw / 2) / st["s"], st["cy"] + (y - ch / 2) / st["s"]

        def screen_edges():
            cw, ch = cv.winfo_width(), cv.winfo_height()
            s, cx, cy = st["s"], st["cx"], st["cy"]
            l, t, r, b = st["bars"]
            return (cw / 2 + (l - cx) * s, ch / 2 + (t - cy) * s,
                    cw / 2 + (w - r - cx) * s, ch / 2 + (h - b - cy) * s)

        def sync_vars():
            st["syncing"] = True
            try:
                l, t, r, b = st["bars"]
                fvars["l"].set(str(l))
                fvars["t"].set(str(t))
                fvars["r"].set(str(r))
                fvars["b"].set(str(b))
            finally:
                st["syncing"] = False

        def on_var(*_a):
            if st["syncing"]:
                return
            try:
                l = int(float(fvars["l"].get().strip()))
                t = int(float(fvars["t"].get().strip()))
                r = int(float(fvars["r"].get().strip()))
                b = int(float(fvars["b"].get().strip()))
            except ValueError:
                return
            if min(l, t, r, b) < 0:
                return
            st["bars"] = list(self._clamp_bars(w, h, l, t, r, b))
            draw()

        for v in fvars.values():
            v.trace_add("write", on_var)

        def draw():
            cw, ch = cv.winfo_width(), cv.winfo_height()
            if cw < 20 or ch < 20:
                return
            fit_s = min(cw / w, ch / h) * 0.98
            st["fit_s"] = fit_s
            if st["fit"]:
                st["s"], st["cx"], st["cy"] = fit_s, w / 2, h / 2
            s, cx, cy = st["s"], st["cx"], st["cy"]
            x0 = cx - (cw / 2) / s
            y0 = cy - (ch / 2) / s
            x1 = cx + (cw / 2) / s
            y1 = cy + (ch / 2) / s
            vx0, vy0 = max(0, int(x0)), max(0, int(y0))
            vx1, vy1 = min(w, int(x1) + 2), min(h, int(y1) + 2)
            frame = Image.new("RGBA", (cw, ch), (43, 43, 43, 255))
            if vx1 > vx0 and vy1 > vy0:
                tw = max(1, int(round((vx1 - vx0) * s)))
                th = max(1, int(round((vy1 - vy0) * s)))
                view = rgb.crop((vx0, vy0, vx1, vy1)).resize((tw, th), Image.BILINEAR)
                ox = int(round(cw / 2 + (vx0 - cx) * s))
                oy = int(round(ch / 2 + (vy0 - cy) * s))
                frame.paste(view.convert("RGBA"), (ox, oy))
            kx0, ky0, kx1, ky1 = screen_edges()
            ov = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
            dd = ImageDraw.Draw(ov)

            def shade(x0, y0, x1, y1):
                a, b = sorted((max(0, min(cw, int(round(x0)))), max(0, min(cw, int(round(x1))))))
                c, d = sorted((max(0, min(ch, int(round(y0)))), max(0, min(ch, int(round(y1))))))
                if b > a and d > c:
                    dd.rectangle([a, c, b, d], fill=(0, 0, 0, 130))

            shade(0, 0, cw, ky0)          # 上
            shade(0, ky1, cw, ch)         # 下
            shade(0, ky0, kx0, ky1)       # 左
            shade(kx1, ky0, cw, ky1)      # 右
            frame = Image.alpha_composite(frame, ov)
            dr = ImageDraw.Draw(frame)
            red = (255, 70, 70, 255)
            dr.rectangle([kx0, ky0, kx1, ky1], outline=red, width=2)
            for hx, hy in ((kx0, ky0), (kx1, ky0), (kx0, ky1), (kx1, ky1)):
                dr.rectangle([hx - 6, hy - 6, hx + 6, hy + 6], fill=red)
            st["photo"] = ImageTk.PhotoImage(frame.convert("RGB"))
            if st["img"] is None:
                st["img"] = cv.create_image(0, 0, anchor="nw", image=st["photo"])
            else:
                cv.itemconfigure(st["img"], image=st["photo"])
            zoom_lbl.configure(text=f"缩放 {s / fit_s:.1f}×")

        def zoom_at(mx, my, factor):
            cw, ch = cv.winfo_width(), cv.winfo_height()
            ix, iy = to_orig(mx, my)
            s2 = max(st["fit_s"] * 0.6, min(st["s"] * factor, st["fit_s"] * 30))
            st["fit"] = False
            st["s"] = s2
            st["cx"] = min(max(ix - (mx - cw / 2) / s2, 0), w)
            st["cy"] = min(max(iy - (my - ch / 2) / s2, 0), h)
            draw()

        def zoom_at_center(factor):
            zoom_at(cv.winfo_width() / 2, cv.winfo_height() / 2, factor)

        def on_wheel(e):
            zoom_at(e.x, e.y, 1.25 if e.delta > 0 else 0.8)

        def edge_at(x, y):
            kx0, ky0, kx1, ky1 = screen_edges()
            d = {"l": abs(x - kx0), "r": abs(x - kx1), "t": abs(y - ky0), "b": abs(y - ky1)}
            e = min(d, key=d.get)
            return e if d[e] <= 10 else None

        cur_map = {"l": "sb_h_double_arrow", "r": "sb_h_double_arrow",
                   "t": "sb_v_double_arrow", "b": "sb_v_double_arrow"}

        def zoomed():
            return st["s"] > st["fit_s"] * 1.02

        def on_motion(e):
            if st["drag"]:
                return
            edge = edge_at(e.x, e.y)
            if edge:
                cv.configure(cursor=cur_map[edge])
            elif zoomed():
                cv.configure(cursor="fleur")     # 放大后：按住可直接拖画面
            else:
                cv.configure(cursor="")

        def on_press(e):
            edge = edge_at(e.x, e.y)
            if not edge:
                if zoomed():                     # 放大状态：按住图拖动画布
                    st["drag"] = "pan"
                    st["px"], st["py"] = e.x, e.y
                    st["pcx"], st["pcy"] = st["cx"], st["cy"]
                    cv.configure(cursor="fleur")
                return
            l, t, r, b = st["bars"]
            ix, iy = to_orig(e.x, e.y)
            st["drag"] = edge
            if edge == "l":
                st["off"] = l - ix
            elif edge == "r":
                st["off"] = (w - r) - ix
            elif edge == "t":
                st["off"] = t - iy
            else:
                st["off"] = (h - b) - iy
            cv.configure(cursor=cur_map[edge])

        def on_drag(e):
            edge = st["drag"]
            if not edge:
                return
            if edge == "pan":
                st["fit"] = False
                st["cx"] = min(max(st["pcx"] - (e.x - st["px"]) / st["s"], 0), w)
                st["cy"] = min(max(st["pcy"] - (e.y - st["py"]) / st["s"], 0), h)
                draw()
                return
            l, t, r, b = st["bars"]
            ix, iy = to_orig(e.x, e.y)
            if edge == "l":
                l = int(round(ix + st["off"]))
            elif edge == "r":
                r = int(round(w - (ix + st["off"])))
            elif edge == "t":
                t = int(round(iy + st["off"]))
            else:
                b = int(round(h - (iy + st["off"])))
            l, t, r, b = self._clamp_bars(w, h, l, t, r, b)
            if st["bars"] != [l, t, r, b]:
                st["bars"] = [l, t, r, b]
                sync_vars()
                draw()

        def on_release(e):
            st["drag"] = None
            on_motion(e)

        def auto_reset():
            st["bars"] = list(self._clamp_bars(w, h, *auto))
            sync_vars()
            draw()

        def ok():
            self.manual[p] = tuple(st["bars"])
            win.destroy()
            self._show_preview(p)

        cv.bind("<Configure>", lambda e: draw())
        cv.bind("<MouseWheel>", on_wheel)
        cv.bind("<Motion>", on_motion)
        cv.bind("<ButtonPress-1>", on_press)
        cv.bind("<B1-Motion>", on_drag)
        cv.bind("<ButtonRelease-1>", on_release)
        win.bind("<Escape>", lambda e: win.destroy())

        sync_vars()
        win.update_idletasks()
        draw()
        win.grab_set()

    # ---------- 处理 ----------
    def _log(self, text: str, tag: str | None = None):
        self.txt.configure(state="normal")
        self.txt.insert("end", text + "\n", tag)
        self.txt.see("end")
        self.txt.configure(state="disabled")

    def open_advanced(self):
        """高级设置：黑边判定阈值（一般不用动）。"""
        win = tk.Toplevel(self)
        win.title("高级设置")
        win.transient(self)
        win.grab_set()
        win.resizable(False, False)
        frm = ttk.Frame(win, padding=14)
        frm.pack(fill="both", expand=True)
        v1 = tk.StringVar(value=f"{self.cfg_mean.get():g}")
        v2 = tk.StringVar(value=str(self.cfg_max.get()))
        v3 = tk.StringVar(value=str(self.cfg_min.get()))
        rows = [
            ("黑边行的平均亮度 ≤", v1, "0–255，默认 1.5。越小判得越严"),
            ("黑边内最亮像素 ≤", v2, "0–255，默认 32。黑边里最亮的像素也不能超过它"),
            ("最小黑边厚度（px）", v3, "默认 3。小于这个厚度的细线不裁"),
        ]
        for i, (lab, var, tip) in enumerate(rows):
            ttk.Label(frm, text=lab).grid(row=i * 2, column=0, sticky="w", pady=(8 if i else 0, 0))
            ttk.Entry(frm, textvariable=var, width=8).grid(row=i * 2, column=1, sticky="w", padx=6)
            ttk.Label(frm, text=tip, foreground="#666").grid(row=i * 2 + 1, column=0, columnspan=2, sticky="w")
        note = ("提示：一般的播放器截图黑边是纯黑，保持默认即可。\n"
                "若黑边不是纯黑而是深灰（例如亮度 16 的“有限范围黑”），\n"
                "可把前两项调大到 20 / 40 再预览看看效果。")
        ttk.Label(frm, text=note, foreground="#06a").grid(row=6, column=0, columnspan=2, sticky="w", pady=(10, 4))

        def ok():
            try:
                a, b, c = float(v1.get()), int(v2.get()), int(v3.get())
                if not (0 <= a <= 60 and 0 <= b <= 255 and 1 <= c <= 50):
                    raise ValueError
            except ValueError:
                messagebox.showwarning("输入有误", "请填合法数字：亮度 0–60，像素上限 0–255，厚度 1–50", parent=win)
                return
            self.cfg_mean.set(a)
            self.cfg_max.set(b)
            self.cfg_min.set(c)
            win.destroy()
            sel = self.lst.curselection()
            if sel and sel[0] < len(self.files):
                self._show_preview(self.files[sel[0]])

        def reset():
            v1.set(f"{BAR_MEAN:g}")
            v2.set(str(BAR_MAX))
            v3.set(str(MIN_THICK))

        btns = ttk.Frame(frm)
        btns.grid(row=7, column=0, columnspan=2, sticky="e", pady=(8, 0))
        ttk.Button(btns, text="恢复默认", command=reset).pack(side="left", padx=(0, 8))
        ttk.Button(btns, text="取消", command=win.destroy).pack(side="left", padx=(0, 8))
        ttk.Button(btns, text="确定", command=ok).pack(side="left")

    def start(self):
        if self._busy:
            return
        if not self.files:
            messagebox.showinfo("提示", "请先选择图片或文件夹")
            return
        mode = self.mode.get()
        if mode == "inplace":
            if not messagebox.askyesno(
                    "确认",
                    f"将直接裁剪并覆盖选中的 {len(self.files)} 张图片（只裁黑边，不缩放不改比例）。\n\n继续吗？"):
                return
        # 生成任务清单（在 UI 线程里确定输出路径）
        if self.base_dir is not None:
            if mode == "copy":
                root = self.base_dir.with_name(self.base_dir.name + "_去黑边")
            else:
                root = None
        else:
            root = self.files[0].parent / "去黑边" if mode == "copy" else None
        jobs = []
        for p in self.files:
            if mode == "inplace":
                dst = p
            elif self.base_dir is not None:
                dst = root / p.relative_to(self.base_dir)
            else:
                dst = root / p.name
            jobs.append((p, dst, self.manual.get(p)))

        self._last_dst = {s: d for s, d, _ in jobs}
        self._busy = True
        self.btn_start.configure(state="disabled")
        self.last_out_dir = (self.base_dir if self.base_dir is not None else self.files[0].parent) if mode == "inplace" else root
        self.btn_open.configure(state="disabled")
        self.txt.configure(state="normal")
        self.txt.delete("1.0", "end")
        self.txt.configure(state="disabled")
        self.pb.configure(maximum=len(jobs), value=0)
        self.lbl_status.configure(text=f"处理中 0/{len(jobs)}")
        self._q = queue.Queue()
        cfg = (self.cfg_mean.get(), self.cfg_max.get(), self.cfg_min.get())
        threading.Thread(target=self._worker, args=(jobs, mode, cfg), daemon=True).start()
        self.after(80, self._poll)

    def _worker(self, jobs, mode, cfg):
        for i, (src, dst, ov) in enumerate(jobs, 1):
            try:
                res = process_one(src, dst, mode, *cfg, override=ov)
                self._q.put(("item", i, src, res, None))
            except Exception as e:
                self._q.put(("item", i, src, None, f"{e}"))
        self._q.put(("done", len(jobs), None, None, None))

    def _poll(self):
        done = False
        try:
            while True:
                kind, i, src, res, err = self._q.get_nowait()
                if kind == "item":
                    self.pb.configure(value=i)
                    self.lbl_status.configure(text=f"处理中 {i}/{int(self.pb['maximum'])}")
                    if err:
                        self._log(f"[失败] {src.name}: {err}", "err")
                    elif res["status"] == "cropped":
                        l, t, r, b = res["bars"]
                        bw, bh = res["before"]
                        aw, ah = res["after"]
                        self._log(f"[已裁剪] {src.name}: {bw}×{bh} → {aw}×{ah}  (左{l} 上{t} 右{r} 下{b})", "ok")
                    else:
                        extra = "，已原样复制" if self.mode.get() == "copy" else ""
                        self._log(f"[无黑边] {src.name}{extra}", "warn")
                elif kind == "done":
                    done = True
        except queue.Empty:
            pass
        if done:
            self._on_done()
        else:
            self.after(80, self._poll)

    def _on_done(self):
        self._busy = False
        self.btn_start.configure(state="normal")
        self.lbl_status.configure(text="完成")
        # 重新统计日志
        text = self.txt.get("1.0", "end")
        n_crop = text.count("[已裁剪]")
        n_no = text.count("[无黑边]")
        n_err = text.count("[失败]")
        self._log(f"—— 完成：裁剪 {n_crop}，无黑边 {n_no}，失败 {n_err} ——")
        if self.last_out_dir:
            self.btn_open.configure(state="normal")
        if messagebox.askyesno(
                "完成",
                f"处理完成：\n裁剪 {n_crop} 张\n无黑边 {n_no} 张\n失败 {n_err} 张\n\n要打开输出位置吗？"):
            self.open_output()
        # 刷新当前预览（原地替换后图片已变，缓存和手动值都作废）
        self._pv_cache = None
        self.manual.clear()
        sel = self.lst.curselection()
        if sel and sel[0] < len(self.files):
            self._show_preview(self.files[sel[0]])

    def open_output(self):
        """在资源管理器里打开输出位置（单张原地处理时会选中那张图）。"""
        d = getattr(self, "last_out_dir", None)
        if not d:
            return
        try:
            if (self.mode.get() == "inplace" and self.base_dir is None
                    and len(self.files) == 1 and self.files[0].exists()):
                subprocess.Popen(["explorer", "/select,", str(self.files[0])])
            else:
                os.startfile(str(d))
        except Exception as e:
            messagebox.showwarning("打开失败", str(e))

    def _on_close(self):
        if self._busy:
            if not messagebox.askyesno("退出", "还在处理中，确定要退出吗？"):
                return
        self._save_cfg()
        self.destroy()


def main():
    App().mainloop()


if __name__ == "__main__":
    main()