"""
阶段二：纯 OpenCV 本地视觉感知引擎 (vision_engine.py) —— Python 3.13 原生零 OCR 依赖版

功能：
1. Windows 高 DPI 感知与国服/外服全模式客户区精准吸附：
   - 入口处启用 Per-Monitor DPI Aware (SetProcessDpiAwareness(2))，确保 125%/150% 缩放下坐标 1:1 对齐。
   - 仅吸附 League of Legends.exe 或 RiotWindowClass 对局窗口，排除 LeagueClient 大厅，
     通过 GetClientRect + ClientToScreen 提取纯画面区域，
     彻底剔除标题栏与边框，完美兼容全屏、无边框及任意尺寸小窗口（1280x720、800x450 等）。
2. 每帧动态分辨率与 16:9 中心锚点计算：
   - 每次截屏实时读取 (client_w, client_h)，计算 scale = client_h / 1080.0，
     center_x = client_x + client_w / 2，16:9 有效视口左边界 left_anchor = center_x - (1920 * scale) / 2。
3. 双模式纯 OpenCV 视觉识别（mss 截屏 -> OpenCV 多尺度模板匹配，免 OCR 依赖）：
   - 海克斯选秀识别：对屏幕中央 3 个海克斯卡片圆形图标区，结合圆形中心掩码与“粗筛+精配”两阶段
     多尺度模板匹配比对 icons/augments/*.png，毫秒级识别海克斯 ID、品质与名称。
   - 备战席散件识别：截取左侧装备栏区域，按 scale 使用 cv2.INTER_AREA 抗锯齿缩放散件模板，
     结合多尺度彩色模板匹配与跨类别全局 NMS 去重，小窗口下依然不漏检。
4. 离线测试模式：支持 `python vision_engine.py --test-image test.png`，输出识别结果与可视化调试图。
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
import json
import inspect
import os
import re
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

import cv2
import numpy as np
from rapidfuzz import fuzz, process

BASE_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
DEFAULT_META_PATH = BASE_DIR / "data" / "meta_stats.json"
DEFAULT_ITEM_ICONS_DIR = BASE_DIR / "icons" / "items"
DEFAULT_AUGMENT_ICONS_DIR = BASE_DIR / "icons" / "augments"
DEFAULT_TRAIT_ICONS_DIR = BASE_DIR / "icons" / "traits"

# 多维度窗口匹配关键词与最小客户区限制
MIN_GAME_CLIENT_W = 800
MIN_GAME_CLIENT_H = 450
TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "DV2ControlHost"}
DEFAULT_WINDOW_DEBUG_LOG = BASE_DIR / "data" / "window_debug.log"


# ---------------------------------------------------------------------------
# Windows 高 DPI 感知与纯客户区坐标获取 (仅调用桌面窗口 API，绝不触碰游戏进程)
# ---------------------------------------------------------------------------

def enable_dpi_awareness() -> None:
    """启用 Per-Monitor DPI Aware (2)，防止 2K/4K 系统缩放导致截屏坐标错位。"""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


enable_dpi_awareness()


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _POINT(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_long),
        ("y", ctypes.c_long),
    ]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

if sys.platform == "win32":
    _user32 = ctypes.windll.user32
    _kernel32 = ctypes.windll.kernel32
    _user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.IsWindow.argtypes = [wintypes.HWND]
    _user32.IsWindow.restype = wintypes.BOOL
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _user32.GetSystemMetrics.restype = ctypes.c_int
    _user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
    _user32.GetClientRect.restype = wintypes.BOOL
    _user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(_POINT)]
    _user32.ClientToScreen.restype = wintypes.BOOL

    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32FirstW.restype = wintypes.BOOL
    _kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32NextW.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL


@dataclass(frozen=True)
class GameViewport:
    """游戏纯画面客户区与 16:9 基准视口信息。"""

    client_x: int
    client_y: int
    client_w: int
    client_h: int
    scale: float
    center_x: float
    left_anchor: float
    viewport_w: float
    is_game_window: bool
    matched_title: str = ""
    matched_class: str = ""
    matched_exe: str = ""
    match_tier: int = 0

    @classmethod
    def from_client_rect(
        cls,
        client_x: int,
        client_y: int,
        client_w: int,
        client_h: int,
        is_game_window: bool = True,
        matched_title: str = "",
        matched_class: str = "",
        matched_exe: str = "",
        match_tier: int = 0,
    ) -> GameViewport:
        safe_w = max(1, client_w)
        safe_h = max(1, client_h)
        scale = safe_h / 1080.0
        center_x = client_x + safe_w / 2.0
        viewport_w = 1920.0 * scale
        left_anchor = center_x - viewport_w / 2.0
        return cls(
            client_x=client_x,
            client_y=client_y,
            client_w=safe_w,
            client_h=safe_h,
            scale=scale,
            center_x=center_x,
            left_anchor=left_anchor,
            viewport_w=viewport_w,
            is_game_window=is_game_window,
            matched_title=matched_title,
            matched_class=matched_class,
            matched_exe=matched_exe,
            match_tier=match_tier,
        )

    @property
    def local_left_anchor(self) -> float:
        """相对于客户区左上角 (0, 0) 的 16:9 有效视口左边界 X 偏移。"""
        return self.left_anchor - self.client_x


def _snapshot_process_names() -> dict[int, str]:
    """通过 Windows 进程快照获取 pid -> exe_name 映射，无需 OpenProcess 打开游戏句柄。"""
    if sys.platform != "win32":
        return {}
    pid_map: dict[int, str] = {}
    snap = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == wintypes.HANDLE(-1).value:
        return pid_map
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if _kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                pid_map[int(entry.th32ProcessID)] = str(entry.szExeFile).lower()
                if not _kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
    finally:
        _kernel32.CloseHandle(snap)
    return pid_map


def _get_process_name_by_pid(pid: int, snapshot_map: dict[int, str]) -> str:
    """
    获取进程可执行文件名/路径（小写的 basename 或完整路径）：
    1. 优先尝试 OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION) + QueryFullProcessImageNameW
    2. 失败时回退 CreateToolhelp32Snapshot 进程快照
    3. 再尝试 psutil 与 tasklist 兜底
    """
    if pid <= 0 or sys.platform != "win32":
        return ""

    h_proc = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if h_proc:
        try:
            buf_len = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(1024)
            if _kernel32.QueryFullProcessImageNameW(h_proc, 0, buf, ctypes.byref(buf_len)):
                if buf.value:
                    return buf.value.lower()
        finally:
            _kernel32.CloseHandle(h_proc)

    if pid in snapshot_map:
        return snapshot_map[pid]

    try:
        import psutil  # type: ignore

        return str(psutil.Process(pid).exe() or psutil.Process(pid).name()).lower()
    except Exception:
        pass

    try:
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        out = subprocess.check_output(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            text=True,
            timeout=1.5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            startupinfo=startupinfo,
        )
        line = out.strip().splitlines()[0] if out.strip() else ""
        if line.startswith('"') and "INFO:" not in line:
            return line.split('","')[0].lstrip('"').lower()
    except Exception:
        pass

    return ""


def _read_window_info(
    hwnd: int,
    snapshot_map: dict[int, str],
    class_buf: ctypes.Array,
    title_buf: ctypes.Array,
) -> dict[str, Any] | None:
    if not _user32.IsWindow(hwnd) or not _user32.IsWindowVisible(hwnd) or _user32.IsIconic(hwnd):
        return None
    rect = _RECT()
    if not _user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return None
    cw = int(rect.right - rect.left)
    ch = int(rect.bottom - rect.top)
    if cw <= 0 or ch <= 0:
        return None

    pt = _POINT(0, 0)
    if not _user32.ClientToScreen(hwnd, ctypes.byref(pt)):
        return None

    pid = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    _user32.GetClassNameW(hwnd, class_buf, 256)
    _user32.GetWindowTextW(hwnd, title_buf, 512)
    pid_val = int(pid.value)

    return {
        "hwnd": int(hwnd),
        "pid": pid_val,
        "exe": _get_process_name_by_pid(pid_val, snapshot_map) if cw >= 640 and ch >= 480 else snapshot_map.get(pid_val, ""),
        "class": class_buf.value,
        "title": title_buf.value,
        "rect": (int(pt.x), int(pt.y), cw, ch),
        "w": cw,
        "h": ch,
    }


def _process_executable_name(executable: str) -> str:
    return str(executable or "").replace("\\", "/").rsplit("/", 1)[-1].lower()


def _is_lobby_client_process(executable: str) -> bool:
    return _process_executable_name(executable).startswith("leagueclient")


def _is_match_game_process(executable: str) -> bool:
    return _process_executable_name(executable) == "league of legends.exe"


def find_game_window() -> dict[str, Any] | None:
    """
    精确匹配对局进程或 RiotWindowClass；tier 3 仅作为非游戏桌面预览定位。
    """
    if sys.platform != "win32":
        return None

    self_pid = os.getpid()
    snapshot_map = _snapshot_process_names()
    class_buf = ctypes.create_unicode_buffer(256)
    title_buf = ctypes.create_unicode_buffer(512)

    tier1_cands: list[tuple[int, dict[str, Any]]] = []
    tier2_cands: list[tuple[int, dict[str, Any]]] = []
    all_visible: list[dict[str, Any]] = []

    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        info = _read_window_info(hwnd, snapshot_map, class_buf, title_buf)
        if not info or info["pid"] == self_pid:
            return True
        all_visible.append(info)

        cw, ch = info["w"], info["h"]
        if cw < MIN_GAME_CLIENT_W or ch < MIN_GAME_CLIENT_H:
            return True

        exe_low = info["exe"]
        exe_name = _process_executable_name(exe_low)
        cls_low = info["class"].lower()
        title_low = info["title"].lower()

        if "tft_helper" in exe_low or "tft_helper" in title_low:
            return True
        if _is_lobby_client_process(exe_name):
            return True

        if _is_match_game_process(exe_name):
            tier1_cands.append((300, info))
            return True

        if cls_low == "riotwindowclass":
            tier2_cands.append((120, info))

        return True

    _user32.EnumWindows(_WNDENUMPROC(_enum_cb), 0)

    if tier1_cands:
        tier1_cands.sort(key=lambda x: (x[0], x[1]["w"] * x[1]["h"]), reverse=True)
        best = dict(tier1_cands[0][1])
        best["tier"] = 1
        return best

    if tier2_cands:
        tier2_cands.sort(key=lambda x: (x[0], x[1]["w"] * x[1]["h"]), reverse=True)
        best = dict(tier2_cands[0][1])
        best["tier"] = 2
        return best

    # 优先级 3：终极兜底 —— 检测当前前台活动窗口（或全屏顶层非桌面窗口）
    mon_w = max(1, int(_user32.GetSystemMetrics(0)))
    mon_h = max(1, int(_user32.GetSystemMetrics(1)))

    def _is_valid_fg(info: dict[str, Any]) -> bool:
        if info["pid"] == self_pid:
            return False
        if info["class"] in _SHELL_CLASSES:
            return False
        exe_low = info["exe"]
        title_low = info["title"].lower()
        if "tft_helper" in exe_low or "tft_helper" in title_low:
            return False
        if _is_lobby_client_process(exe_low):
            return False
        near_full = info["w"] >= int(mon_w * 0.90) and info["h"] >= int(mon_h * 0.90)
        large_enough = info["w"] >= 1024 and info["h"] >= 576
        return near_full or large_enough

    fg_hwnd = _user32.GetForegroundWindow()
    if fg_hwnd:
        fg_info = _read_window_info(int(fg_hwnd), snapshot_map, class_buf, title_buf)
        if fg_info and _is_valid_fg(fg_info):
            fg_info["tier"] = 3
            return fg_info

    # 若当前前台恰好是自身（如点击按钮瞬间），检查 Z 序最靠前的全屏窗口
    for info in all_visible:
        if info["class"] in _SHELL_CLASSES or info["pid"] == self_pid:
            continue
        if _is_lobby_client_process(info["exe"]):
            continue
        if "tft_helper" in info["exe"] or "tft_helper" in info["title"].lower():
            continue
        if info["w"] >= int(mon_w * 0.90) and info["h"] >= int(mon_h * 0.90):
            res = dict(info)
            res["tier"] = 3
            return res

    return None


def get_game_client_rect() -> tuple[int, int, int, int] | None:
    """获取游戏纯客户区坐标 (client_x, client_y, client_w, client_h)。"""
    win = find_game_window()
    return win["rect"] if win else None


def list_visible_windows(min_w: int = 640, min_h: int = 480) -> list[dict[str, Any]]:
    """枚举当前所有宽高 >= 640x480 的可见顶层窗口。"""
    if sys.platform != "win32":
        return []

    snapshot_map = _snapshot_process_names()
    results: list[dict[str, Any]] = []
    class_buf = ctypes.create_unicode_buffer(256)
    title_buf = ctypes.create_unicode_buffer(512)

    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        info = _read_window_info(hwnd, snapshot_map, class_buf, title_buf)
        if not info:
            return True
        if info["w"] < min_w or info["h"] < min_h:
            return True
        results.append(
            {
                "hwnd": info["hwnd"],
                "pid": info["pid"],
                "exe": Path(info["exe"]).name if info["exe"] else "unknown",
                "exe_full": info["exe"] or "unknown",
                "class": info["class"],
                "title": info["title"],
                "size": f"{info['w']}x{info['h']}",
            }
        )
        return True

    _user32.EnumWindows(_WNDENUMPROC(_enum_cb), 0)
    return results


def log_visible_windows(log_path: Path | None = None) -> list[dict[str, Any]]:
    """将当前所有宽高 >= 640x480 的可见窗口信息写入 data/window_debug.log。"""
    wins = list_visible_windows(min_w=640, min_h=480)
    lines = [
        f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] 可见窗口诊断 (共 {len(wins)} 个 >= 640x480, is_admin={_is_admin_safe()}):"
    ]
    for w in wins:
        lines.append(
            f"[{w['title'] or '<无标题>'} | {w['class']} | {w['exe']} | {w['size']}]"
        )
    text = "\n".join(lines)
    print(text)
    target = log_path or DEFAULT_WINDOW_DEBUG_LOG
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text + "\n", encoding="utf-8")
    except Exception:
        pass
    return wins


def _is_admin_safe() -> bool:
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 百分比相对坐标配置 (0.0 ~ 1.0，基于 16:9 有效视口锚定)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RelativeROI:
    """相对 16:9 有效视口宽高的矩形区域 (0.0 ~ 1.0)。"""

    x1: float
    y1: float
    x2: float
    y2: float
    label: str = ""

    def to_local_pixels(self, viewport: GameViewport) -> tuple[int, int, int, int]:
        vx = viewport.local_left_anchor
        vw = viewport.viewport_w
        vh = float(viewport.client_h)

        px1 = max(0, min(viewport.client_w - 1, int(round(vx + self.x1 * vw))))
        py1 = max(0, min(viewport.client_h - 1, int(round(self.y1 * vh))))
        px2 = max(px1 + 1, min(viewport.client_w, int(round(vx + self.x2 * vw))))
        py2 = max(py1 + 1, min(viewport.client_h, int(round(self.y2 * vh))))
        return px1, py1, px2, py2


@dataclass
class RegionConfig:
    """
    TFT 16:9 基准视口相对坐标配置（兼容全屏、无边框及任意拖拽小窗口）。
    """

    # 屏幕中央三张海克斯卡片核心圆形图标区（中心 X: 0.292/0.500/0.708, Y: 0.362, 向圆心内缩 18% 避开发光外框）
    augment_icon_rois: tuple[RelativeROI, RelativeROI, RelativeROI] = field(
        default_factory=lambda: (
            RelativeROI(0.258, 0.304, 0.326, 0.420, "Augment_Icon_Left"),
            RelativeROI(0.466, 0.304, 0.534, 0.420, "Augment_Icon_Center"),
            RelativeROI(0.674, 0.304, 0.742, 0.420, "Augment_Icon_Right"),
        )
    )
    # 左侧备战席散件栏
    item_bench_roi: RelativeROI = field(
        default_factory=lambda: RelativeROI(0.004, 0.330, 0.044, 0.780, "Item_Bench")
    )
    # 底部商店 5 张英雄卡牌头像区
    shop_roi: RelativeROI = field(
        default_factory=lambda: RelativeROI(0.245, 0.825, 0.772, 0.968, "Shop_Units")
    )


# ---------------------------------------------------------------------------
# Unicode 路径安全读写与图像处理辅助
# ---------------------------------------------------------------------------

def imread_unicode(path: Path, flags: int = cv2.IMREAD_COLOR) -> np.ndarray | None:
    if not path.exists():
        return None
    data = np.fromfile(str(path), dtype=np.uint8)
    if data.size == 0:
        return None
    return cv2.imdecode(data, flags)


def imwrite_unicode(path: Path, image: np.ndarray) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    ext = path.suffix or ".png"
    ok, buf = cv2.imencode(ext, image)
    if not ok:
        return False
    buf.tofile(str(path))
    return True


def _build_augment_core_template(img: np.ndarray) -> np.ndarray:
    """
    构造海克斯图标核心模板（向圆心内缩 18%，仅匹配最核心的 64% 区域）：
    1. 若存在透明通道，先紧凑定位非透明有效图案外接正方形，再向内缩 18% (0.18 ~ 0.82)，
       同时兼容 CDragon 官方高清图与 TFTable 图标。
    2. 彻底避开外圈银/金/彩动态发光边框干扰。
    """
    if img.ndim == 3 and img.shape[2] == 4:
        alpha = img[:, :, 3]
        ys, xs = np.where(alpha > 32)
        if ys.size > 0 and xs.size > 0:
            side = max(int(ys.max() - ys.min() + 1), int(xs.max() - xs.min() + 1))
            cy_o = int((ys.min() + ys.max()) // 2)
            cx_o = int((xs.min() + xs.max()) // 2)
            hs = side // 2
            y1_b = max(0, cy_o - hs)
            y2_b = min(img.shape[0], y1_b + side)
            x1_b = max(0, cx_o - hs)
            x2_b = min(img.shape[1], x1_b + side)
            img = img[y1_b:y2_b, x1_b:x2_b]
            alpha = img[:, :, 3]

        alpha_f = alpha.astype(np.float32) / 255.0
        bg = np.array([28.0, 28.0, 38.0], dtype=np.float32)
        bgr = (img[:, :, :3].astype(np.float32) * alpha_f[:, :, None] + bg * (1.0 - alpha_f[:, :, None])).astype(np.uint8)
    elif img.ndim == 2:
        bgr = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    else:
        bgr = img[:, :, :3]

    h, w = bgr.shape[:2]
    y1, y2 = int(round(h * 0.18)), int(round(h * 0.82))
    x1, x2 = int(round(w * 0.18)), int(round(w * 0.82))
    core = bgr[y1:y2, x1:x2]
    if core.size == 0:
        core = bgr
    gray = cv2.cvtColor(core, cv2.COLOR_BGR2GRAY)
    return cv2.resize(gray, (32, 32), interpolation=cv2.INTER_AREA)


# ---------------------------------------------------------------------------
# 识别结果数据结构
# ---------------------------------------------------------------------------

@dataclass
class AugmentMatch:
    slot_index: int
    roi_pixels: tuple[int, int, int, int]
    matched_id: str | None
    name_cn: str
    name_en: str
    tier: int | None
    tier_label: str
    confidence: float
    bbox_pixels: tuple[int, int, int, int] | None
    card_bbox_pixels: tuple[int, int, int, int] | None = None


@dataclass
class ItemDetection:
    api_name: str
    name_cn: str
    confidence: float
    bbox_pixels: tuple[int, int, int, int]
    scale: float


# ---------------------------------------------------------------------------
# 核心视觉感知引擎 (纯 OpenCV 多尺度模板匹配)
# ---------------------------------------------------------------------------

class VisionEngine:
    """TFT 纯本地视觉引擎（Win32 客户区吸附 + mss 截屏 + 双模式 OpenCV 多尺度模板匹配）。"""

    COARSE_AUG_ICON_PX = 32
    COARSE_UNIT_ICON_PX = 20

    def __init__(
        self,
        meta_path: Path = DEFAULT_META_PATH,
        item_icons_dir: Path = DEFAULT_ITEM_ICONS_DIR,
        augment_icons_dir: Path = DEFAULT_AUGMENT_ICONS_DIR,
        unit_icons_dir: Path = BASE_DIR / "icons" / "units",
        trait_icons_dir: Path = DEFAULT_TRAIT_ICONS_DIR,
        regions: RegionConfig | None = None,
        monitor_index: int = 1,
    ) -> None:
        self.meta_path = Path(meta_path)
        self.item_icons_dir = Path(item_icons_dir)
        self.augment_icons_dir = Path(augment_icons_dir)
        self.unit_icons_dir = Path(unit_icons_dir)
        self.trait_icons_dir = Path(trait_icons_dir)
        self.regions = regions or RegionConfig()
        self.monitor_index = monitor_index

        # 散件模板: {api_name: inner_bgr}
        self._item_templates: dict[str, np.ndarray] = {}
        # 海克斯中心核心模板: {aug_id: (core_bgr, coarse_core_bgr)}
        self._augment_templates: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        # 商店英雄头像模板: {unit_id: (core_bgr, coarse_core_bgr)}
        self._unit_templates: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        self._unit_template_lock = threading.RLock()
        self._trait_templates: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        self.reload_assets()

    def reload_assets(self) -> None:
        """重新从磁盘加载 meta_stats.json 与散件/海克斯/英雄模板图标（用于热更新后刷新）。"""
        self.meta_data = self._load_meta_stats(self.meta_path)
        self.augments_by_id = self.meta_data.get("augments", {}).get("by_id", {})
        self.components_meta = self.meta_data.get("items", {}).get("components", {})
        champions = self.meta_data.get("champions", {})
        self.active_units_meta = champions.get("active_units", {})
        self.tf_id_to_api = champions.get("tf_id_to_api", {})
        self.api_to_tf_id = {api_id: tf_id for tf_id, api_id in self.tf_id_to_api.items()}
        self.traits_meta = self.meta_data.get("traits", {})

        self._augment_templates.clear()
        self._load_augment_templates()

    @staticmethod
    def _load_meta_stats(path: Path) -> dict[str, Any]:
        if not path.exists():
            raise FileNotFoundError(f"未找到本地数据库: {path}，请先运行阶段一 sync_tftable.py。")
        return json.loads(path.read_text(encoding="utf-8"))

    def _load_item_templates(self) -> None:
        if not self.item_icons_dir.exists():
            raise FileNotFoundError(f"未找到散件图标目录: {self.item_icons_dir}")

        for png_path in sorted(self.item_icons_dir.glob("*.png")):
            api_name = png_path.stem
            img = imread_unicode(png_path, cv2.IMREAD_UNCHANGED)
            if img is None:
                continue

            if img.ndim == 3 and img.shape[2] == 4:
                alpha_f = img[:, :, 3:4].astype(np.float32) / 255.0
                bgr = (img[:, :, :3].astype(np.float32) * alpha_f).astype(np.uint8)
            elif img.ndim == 2:
                bgr = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
            else:
                bgr = img[:, :, :3]

            h, w = bgr.shape[:2]
            my, mx = max(2, int(h * 0.10)), max(2, int(w * 0.10))
            cropped = bgr[my : h - my, mx : w - mx]
            if cropped.size > 0:
                self._item_templates[api_name] = cropped

    def _load_unit_templates(self) -> None:
        if not self.unit_icons_dir.exists():
            return
        for png_path in sorted(self.unit_icons_dir.glob("*.png")):
            uid = png_path.stem
            img = imread_unicode(png_path, cv2.IMREAD_UNCHANGED)
            if img is None:
                continue
            if img.ndim == 3 and img.shape[2] == 4:
                alpha_f = img[:, :, 3:4].astype(np.float32) / 255.0
                bgr = (img[:, :, :3].astype(np.float32) * alpha_f).astype(np.uint8)
            elif img.ndim == 2:
                bgr = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
            else:
                bgr = img[:, :, :3]
            h, w = bgr.shape[:2]
            my, mx = max(2, int(h * 0.14)), max(2, int(w * 0.14))
            core = bgr[my : h - my, mx : w - mx]
            if core.size == 0:
                continue
            coarse = cv2.resize(
                core,
                (self.COARSE_UNIT_ICON_PX, self.COARSE_UNIT_ICON_PX),
                interpolation=cv2.INTER_AREA,
            )
            self._unit_templates[uid] = (core, coarse)

        if not self._unit_templates:
            return

    def load_target_unit_templates(self, unit_ids: list[str]) -> None:
        """仅按需加载目标阵容英雄的 32×32 单通道灰度头像模板。"""
        templates: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        icon_paths = {
            self._normalize_unit_icon_key(path.stem): path
            for path in self.unit_icons_dir.glob("*.png")
        }
        seen: set[str] = set()
        for uid in unit_ids:
            uid = str(uid)
            if uid in seen:
                continue
            seen.add(uid)
            path = self.unit_icons_dir / f"{uid}.png"
            if not path.exists():
                candidates = [uid]
                api_id = self.tf_id_to_api.get(uid)
                tf_id = self.api_to_tf_id.get(uid)
                if api_id:
                    candidates.append(str(api_id))
                if tf_id:
                    candidates.append(str(tf_id))
                path = next(
                    (
                        icon_paths[key]
                        for key in map(self._normalize_unit_icon_key, candidates)
                        if key in icon_paths
                    ),
                    path,
                )
            if not path.exists():
                continue
            img = imread_unicode(path, cv2.IMREAD_UNCHANGED)
            if img is None:
                continue
            if img.ndim == 3 and img.shape[2] == 4:
                alpha = img[:, :, 3:4].astype(np.float32) / 255.0
                bgr = (img[:, :, :3].astype(np.float32) * alpha).astype(np.uint8)
            else:
                bgr = img[:, :, :3] if img.ndim == 3 else cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
            gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
            core = cv2.resize(gray, (32, 32), interpolation=cv2.INTER_AREA)
            coarse = cv2.resize(core, (20, 20), interpolation=cv2.INTER_AREA)
            templates[uid] = (core, coarse)
        with self._unit_template_lock:
            self._unit_templates = templates

    def clear_target_unit_templates(self) -> None:
        with self._unit_template_lock:
            self._unit_templates.clear()

    @staticmethod
    def _normalize_unit_icon_key(unit_id: str) -> str:
        value = re.sub(r"^(?:DA_|TFT\d+_)", "", str(unit_id), flags=re.IGNORECASE)
        value = re.sub(r"\d+$", "", value)
        return re.sub(r"[^a-z0-9]", "", value.lower())

    def _load_trait_templates(self) -> None:
        if not self.trait_icons_dir.exists():
            return
        for png_path in sorted(self.trait_icons_dir.glob("*.png")):
            tid = png_path.stem
            img = imread_unicode(png_path, cv2.IMREAD_UNCHANGED)
            if img is None:
                continue
            if img.ndim == 3 and img.shape[2] == 4:
                alpha = img[:, :, 3:4].astype(np.float32) / 255.0
                bgr = (img[:, :, :3].astype(np.float32) * alpha).astype(np.uint8)
            elif img.ndim == 2:
                bgr = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
            else:
                bgr = img[:, :, :3]
            h, w = bgr.shape[:2]
            inset_y = max(2, int(h * 0.10))
            inset_x = max(2, int(w * 0.10))
            core = bgr[inset_y:h - inset_y, inset_x:w - inset_x]
            if core.size == 0:
                continue
            coarse = cv2.resize(core, (24, 24), interpolation=cv2.INTER_AREA)
            self._trait_templates[tid] = (core, coarse)

    def _load_augment_templates(self) -> None:
        if not self.augment_icons_dir.exists():
            print(f"[WARN] 未找到海克斯图标目录 {self.augment_icons_dir}，海克斯识别将返回空结果，请重新运行 sync_tftable.py。")
            return

        c_sz = self.COARSE_AUG_ICON_PX
        for png_path in sorted(self.augment_icons_dir.glob("*.png")):
            aug_id = png_path.stem
            img = imread_unicode(png_path, cv2.IMREAD_UNCHANGED)
            if img is None:
                continue
            core_bgr = _build_augment_core_template(img)
            coarse_bgr = cv2.resize(core_bgr, (c_sz, c_sz), interpolation=cv2.INTER_AREA)
            self._augment_templates[aug_id] = (core_bgr, coarse_bgr)

        if not self._augment_templates:
            print(f"[WARN] {self.augment_icons_dir} 中暂无海克斯 PNG 模板，请先运行 sync_tftable.py 下载。")

    # -----------------------------------------------------------------------
    # 实时窗口客户区定位与屏幕捕获 (mss 纯像素读取)
    # -----------------------------------------------------------------------

    def get_game_viewport(self) -> GameViewport:
        """每帧实时定位游戏纯客户区，计算 scale = client_h / 1080.0 与 16:9 中心锚点。"""
        win = find_game_window()
        if win is not None:
            cx, cy, cw, ch = win["rect"]
            exe_name = Path(win["exe"]).name if win.get("exe") else ""
            match_tier = int(win.get("tier", 0))
            return GameViewport.from_client_rect(
                cx,
                cy,
                cw,
                ch,
                is_game_window=match_tier in (1, 2),
                matched_title=win.get("title", ""),
                matched_class=win.get("class", ""),
                matched_exe=exe_name,
                match_tier=match_tier,
            )

        try:
            import mss
        except ImportError as exc:
            raise ImportError("未安装 mss，请先执行 `pip install -r requirements.txt`。") from exc

        with mss.mss() as sct:
            monitors = sct.monitors
            idx = self.monitor_index if self.monitor_index < len(monitors) else 1
            mon = monitors[idx]
            return GameViewport.from_client_rect(
                int(mon["left"]),
                int(mon["top"]),
                int(mon["width"]),
                int(mon["height"]),
                is_game_window=False,
            )

    def grab_client_frame(self) -> tuple[np.ndarray, GameViewport]:
        """实时定位纯客户区并使用 mss 捕获画面（不含标题栏与边框）。"""
        try:
            import mss
        except ImportError as exc:
            raise ImportError("未安装 mss，请先执行 `pip install -r requirements.txt`。") from exc

        viewport = self.get_game_viewport()
        region = {
            "left": viewport.client_x,
            "top": viewport.client_y,
            "width": viewport.client_w,
            "height": viewport.client_h,
        }
        with mss.mss() as sct:
            raw = sct.grab(region)
            bgr = cv2.cvtColor(np.array(raw), cv2.COLOR_BGRA2BGR)
        return bgr, viewport

    def grab_shop_frame(
        self,
    ) -> tuple[np.ndarray, GameViewport, tuple[int, int]]:
        """只捕获商店区域，返回图像、视口与图像在客户区中的原点。"""
        try:
            import mss
        except ImportError as exc:
            raise ImportError("未安装 mss，请先执行 `pip install -r requirements.txt`。") from exc

        viewport = self.get_game_viewport()
        rx1, ry1, rx2, ry2 = self.regions.shop_roi.to_local_pixels(viewport)
        region = {
            "left": viewport.client_x + rx1,
            "top": viewport.client_y + ry1,
            "width": max(1, rx2 - rx1),
            "height": max(1, ry2 - ry1),
        }
        with mss.mss() as sct:
            raw = sct.grab(region)
            bgr = cv2.cvtColor(np.array(raw), cv2.COLOR_BGRA2BGR)
        return bgr, viewport, (rx1, ry1)

    # -----------------------------------------------------------------------
    # 模式一：海克斯选秀图标识别 (纯 OpenCV 两阶段圆形模板匹配)
    # -----------------------------------------------------------------------

    @staticmethod
    def _match_template(
        crop_bgr: np.ndarray,
        tmpl_bgr: np.ndarray,
    ) -> tuple[float, tuple[int, int]]:
        """执行高速 TM_CCOEFF_NORMED 匹配。"""
        if crop_bgr.ndim == 3:
            crop_bgr = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2GRAY)
        if tmpl_bgr.ndim == 3:
            tmpl_bgr = cv2.cvtColor(tmpl_bgr, cv2.COLOR_BGR2GRAY)
        res = cv2.matchTemplate(crop_bgr, tmpl_bgr, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(res)
        return float(max_val), (int(max_loc[0]), int(max_loc[1]))

    def _match_single_augment_card(
        self,
        crop_bgr: np.ndarray,
        roi_origin: tuple[int, int],
        vp_scale: float,
        min_confidence: float,
        core_crop_factor: float = 1.0,
    ) -> tuple[str | None, float, tuple[int, int, int, int] | None]:
        """
        对单张海克斯卡片图标区域执行“中心 64% 核心图案 粗筛 + 精配”两阶段多尺度匹配：
        - 基准圆形直径 = 0.135 * client_h (= 145.8 * scale)
        - 中心 54% 核心区域基准尺寸 = 0.54 * 145.8 * scale ≈ 78.7 * scale
        """
        if not self._augment_templates:
            return None, 0.0, None

        ch, cw = crop_bgr.shape[:2]
        # 基准圆形直径 = 0.135 * client_h (= 145.8 * scale)；向圆心内缩 18% 的核心 64% ≈ 93.3 * scale
        expected_core_px = max(16.0, 93.3 * vp_scale * core_crop_factor)

        # --- 阶段 A：粗筛 ---
        coarse_ratio = self.COARSE_AUG_ICON_PX / expected_core_px
        coarse_crops: list[np.ndarray] = []
        for factor in (0.86, 1.04):
            r = coarse_ratio / factor
            cw_c = max(self.COARSE_AUG_ICON_PX + 2, int(round(cw * r)))
            ch_c = max(self.COARSE_AUG_ICON_PX + 2, int(round(ch * r)))
            coarse_crops.append(
                cv2.resize(
                    crop_bgr,
                    (cw_c, ch_c),
                    interpolation=cv2.INTER_AREA if r <= 1.0 else cv2.INTER_LINEAR,
                )
            )

        coarse_scores: list[tuple[float, str]] = []
        for aug_id, (_, c_bgr) in self._augment_templates.items():
            best_c = max(self._match_template(cc, c_bgr)[0] for cc in coarse_crops)
            coarse_scores.append((best_c, aug_id))

        coarse_scores.sort(key=lambda x: x[0], reverse=True)
        top_candidates = [aug_id for _, aug_id in coarse_scores[:10]]

        # --- 阶段 B：精配 ---
        best_aug_id: str | None = None
        best_score = 0.0
        best_bbox: tuple[int, int, int, int] | None = None
        ox, oy = roi_origin

        for aug_id in top_candidates:
            core_bgr, _ = self._augment_templates[aug_id]
            th_orig, tw_orig = core_bgr.shape[:2]

            for mult in (0.74, 0.84, 0.94, 1.02, 1.10):
                target_px = max(14, int(round(expected_core_px * mult)))
                if target_px >= ch or target_px >= cw:
                    continue

                interp = cv2.INTER_AREA if target_px <= min(th_orig, tw_orig) else cv2.INTER_LINEAR
                tmpl_resized = cv2.resize(core_bgr, (target_px, target_px), interpolation=interp)

                score, (mx, my) = self._match_template(crop_bgr, tmpl_resized)
                if score > best_score:
                    best_score = score
                    best_aug_id = aug_id
                    best_bbox = (ox + mx, oy + my, ox + mx + target_px, oy + my + target_px)

        effective_thresh = min_confidence if vp_scale >= 0.75 else max(0.46, min_confidence - 0.04)
        if best_score < effective_thresh:
            return None, round(best_score, 3), best_bbox
        return best_aug_id, round(best_score, 3), best_bbox

    def detect_augments_from_image(
        self,
        client_bgr: np.ndarray,
        viewport: GameViewport | None = None,
        min_confidence: float = 0.46,
    ) -> dict[str, Any]:
        """从游戏画面识别 3 张海克斯卡片图标，任意命中 >= 1 张即判定为海克斯选秀激活。"""
        h, w = client_bgr.shape[:2]
        vp = viewport or GameViewport.from_client_rect(0, 0, w, h, is_game_window=False)

        matches: list[AugmentMatch] = []
        valid_count = 0

        for idx, roi in enumerate(self.regions.augment_icon_rois):
            px1, py1, px2, py2 = roi.to_local_pixels(vp)
            crop = client_bgr[py1:py2, px1:px2]
            aug_id, conf, bbox = self._match_single_augment_card(
                crop, (px1, py1), vp.scale, min_confidence=min_confidence
            )

            if aug_id and aug_id in self.augments_by_id:
                valid_count += 1
                info = self.augments_by_id[aug_id]
                matches.append(
                    AugmentMatch(
                        slot_index=idx,
                        roi_pixels=(px1, py1, px2, py2),
                        matched_id=aug_id,
                        name_cn=info.get("name_cn", aug_id),
                        name_en=info.get("name_en", aug_id),
                        tier=info.get("tier"),
                        tier_label=info.get("tier_label", "未知"),
                        confidence=conf,
                        bbox_pixels=bbox,
                    )
                )
            else:
                matches.append(
                    AugmentMatch(
                        slot_index=idx,
                        roi_pixels=(px1, py1, px2, py2),
                        matched_id=None,
                        name_cn="未匹配",
                        name_en="",
                        tier=None,
                        tier_label="未知",
                        confidence=conf,
                        bbox_pixels=bbox,
                    )
                )

        green_button_count = self._detect_refresh_button_fingerprints(
            client_bgr,
            0,
            0,
            vp,
        )
        return {
            "is_augment_screen": valid_count >= 2 and green_button_count >= 2,
            "valid_count": valid_count,
            "green_button_count": green_button_count,
            "augments": matches,
        }

    # -----------------------------------------------------------------------
    # 模式二：左侧备战席散件 OpenCV 多尺度模板匹配 (cv2.INTER_AREA 抗锯齿)
    # -----------------------------------------------------------------------

    @staticmethod
    def _compute_iou(box_a: tuple[int, int, int, int], box_b: tuple[int, int, int, int]) -> float:
        ax1, ay1, ax2, ay2 = box_a
        bx1, by1, bx2, by2 = box_b
        ix1, iy1 = max(ax1, bx1), max(ay1, by1)
        ix2, iy2 = min(ax2, bx2), min(ay2, by2)
        iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
        inter = iw * ih
        if inter == 0:
            return 0.0
        area_a = (ax2 - ax1) * (ay2 - ay1)
        area_b = (bx2 - bx1) * (by2 - by1)
        return inter / float(area_a + area_b - inter)

    def _nms_global(
        self,
        detections: list[ItemDetection],
        iou_threshold: float = 0.35,
    ) -> list[ItemDetection]:
        ordered = sorted(detections, key=lambda d: d.confidence, reverse=True)
        kept: list[ItemDetection] = []
        for cand in ordered:
            if all(self._compute_iou(cand.bbox_pixels, k.bbox_pixels) < iou_threshold for k in kept):
                kept.append(cand)
        kept.sort(key=lambda d: (d.bbox_pixels[1] // 16, d.bbox_pixels[0]))
        return kept

    def detect_items_from_image(
        self,
        client_bgr: np.ndarray,
        viewport: GameViewport | None = None,
        match_threshold: float = 0.58,
    ) -> dict[str, Any]:
        """截取左侧装备栏执行多尺度抗锯齿模板匹配。"""
        h, w = client_bgr.shape[:2]
        vp = viewport or GameViewport.from_client_rect(0, 0, w, h, is_game_window=False)

        rx1, ry1, rx2, ry2 = self.regions.item_bench_roi.to_local_pixels(vp)
        raw_bench = client_bgr[ry1:ry2, rx1:rx2]
        bh_raw, bw_raw = raw_bench.shape[:2]
        inset_x = int(round(bw_raw * 0.12))
        inset_y = int(round(bh_raw * 0.12))
        bench_crop = raw_bench[inset_y:max(inset_y + 1, bh_raw - inset_y), inset_x:max(inset_x + 1, bw_raw - inset_x)]
        rx1 += inset_x
        ry1 += inset_y
        rx2 -= inset_x
        ry2 -= inset_y
        bh, bw = bench_crop.shape[:2]

        base_inner_px = max(10.0, 28.5 * vp.scale)
        scale_multipliers = (0.78, 0.88, 0.96, 1.04, 1.14, 1.26)
        effective_thresh = max(0.58, match_threshold)

        raw_detections: list[ItemDetection] = []

        for api_name, tmpl_bgr in self._item_templates.items():
            th_orig, tw_orig = tmpl_bgr.shape[:2]
            comp_info = self.components_meta.get(api_name, {})
            name_cn = comp_info.get("name_cn", api_name)

            for mult in scale_multipliers:
                target_size = max(10, int(round(base_inner_px * mult)))
                if target_size >= bh or target_size >= bw:
                    continue

                interp = cv2.INTER_AREA if target_size <= min(th_orig, tw_orig) else cv2.INTER_LINEAR
                resized_tmpl = cv2.resize(tmpl_bgr, (target_size, target_size), interpolation=interp)

                color_res = cv2.matchTemplate(bench_crop, resized_tmpl, cv2.TM_CCOEFF_NORMED)
                gray_bench = cv2.cvtColor(bench_crop, cv2.COLOR_BGR2GRAY)
                gray_tmpl = cv2.cvtColor(resized_tmpl, cv2.COLOR_BGR2GRAY)
                gray_res = cv2.matchTemplate(gray_bench, gray_tmpl, cv2.TM_CCOEFF_NORMED)
                res = np.maximum(color_res, gray_res)
                ys, xs = np.where(res >= effective_thresh)
                for y, x in zip(ys.tolist(), xs.tolist()):
                    score = float(res[y, x])
                    gx1 = rx1 + x
                    gy1 = ry1 + y
                    raw_detections.append(
                        ItemDetection(
                            api_name=api_name,
                            name_cn=name_cn,
                            confidence=round(score, 3),
                            bbox_pixels=(gx1, gy1, gx1 + target_size, gy1 + target_size),
                            scale=round(vp.scale * mult, 3),
                        )
                    )

        final_items = self._nms_global(raw_detections, iou_threshold=0.35)
        counts: dict[str, int] = {}
        for item in final_items:
            counts[item.api_name] = counts.get(item.api_name, 0) + 1

        return {
            "roi_pixels": (rx1, ry1, rx2, ry2),
            "effective_threshold": round(effective_thresh, 3),
            "items": final_items,
            "item_list": [it.api_name for it in final_items],
            "item_counts": counts,
        }

    # -----------------------------------------------------------------------
    # 模式三：底部商店 5 张英雄卡牌头像识别 (两阶段模板匹配)
    # -----------------------------------------------------------------------

    def detect_shop_units_from_image(
        self,
        client_bgr: np.ndarray,
        viewport: GameViewport | None = None,
        min_confidence: float = 0.52,
        roi_origin: tuple[int, int] = (0, 0),
    ) -> dict[str, Any]:
        """识别商店五个头像；支持接收仅包含商店区域的图像以降低截图开销。"""
        h, w = client_bgr.shape[:2]
        vp = viewport or GameViewport.from_client_rect(0, 0, w, h, is_game_window=False)
        rx1, ry1, rx2, ry2 = self.regions.shop_roi.to_local_pixels(vp)

        with self._unit_template_lock:
            unit_templates = dict(self._unit_templates)
        if not unit_templates or rx2 <= rx1 + 10 or ry2 <= ry1 + 10:
            return {"roi_pixels": (rx1, ry1, rx2, ry2), "slots": [], "unit_list": []}

        origin_x, origin_y = roi_origin
        crop_x1 = max(0, rx1 - origin_x)
        crop_y1 = max(0, ry1 - origin_y)
        crop_x2 = min(w, rx2 - origin_x)
        crop_y2 = min(h, ry2 - origin_y)
        shop_crop = client_bgr[crop_y1:crop_y2, crop_x1:crop_x2]
        shop_origin_x = origin_x + crop_x1
        sh, sw = shop_crop.shape[:2]
        slot_w = vp.viewport_w * 0.106
        expected_core_px = max(14.0, 74.0 * vp.scale)
        effective_thresh = max(0.52, min_confidence)

        slots_out: list[dict[str, Any]] = []
        unit_list: list[str] = []

        card_x_ratios = (0.298, 0.404, 0.510, 0.616, 0.722)
        for idx, ratio in enumerate(card_x_ratios):
            card_cx = vp.local_left_anchor + ratio * vp.viewport_w
            sx1 = max(0, int(round(card_cx - slot_w / 2 - shop_origin_x)))
            sx2 = min(sw, int(round(card_cx + slot_w / 2 - shop_origin_x)))
            slot_bgr = shop_crop[:, sx1:sx2]
            ch, cw = slot_bgr.shape[:2]
            if ch < 16 or cw < 16:
                continue

            # 仅裁剪卡牌上半部分纯头像区：x 12%~88%，y 8%~68%
            avatar_y1 = int(round(ch * 0.08))
            avatar_y2 = int(round(ch * 0.68))
            avatar_x1 = int(round(cw * 0.12))
            avatar_x2 = int(round(cw * 0.88))
            slot_bgr = slot_bgr[avatar_y1:avatar_y2, avatar_x1:avatar_x2]
            ch, cw = slot_bgr.shape[:2]

            coarse_r = self.COARSE_UNIT_ICON_PX / expected_core_px
            cc_w = max(self.COARSE_UNIT_ICON_PX + 2, int(round(cw * coarse_r)))
            cc_h = max(self.COARSE_UNIT_ICON_PX + 2, int(round(ch * coarse_r)))
            coarse_slot = cv2.resize(
                slot_bgr,
                (cc_w, cc_h),
                interpolation=cv2.INTER_AREA if coarse_r <= 1.0 else cv2.INTER_LINEAR,
            )

            coarse_scores: list[tuple[float, str]] = []
            for uid, (_, c_bgr) in unit_templates.items():
                sc, _ = self._match_template(coarse_slot, c_bgr)
                coarse_scores.append((sc, uid))
            coarse_scores.sort(key=lambda x: x[0], reverse=True)

            best_uid: str | None = None
            best_score = 0.0
            for _, uid in coarse_scores[:8]:
                core_bgr, _ = unit_templates[uid]
                th_o, tw_o = core_bgr.shape[:2]
                for mult in (0.80, 0.95, 1.10):
                    t_px = max(12, int(round(expected_core_px * mult)))
                    if t_px >= ch or t_px >= cw:
                        continue
                    interp = cv2.INTER_AREA if t_px <= min(th_o, tw_o) else cv2.INTER_LINEAR
                    tmpl_r = cv2.resize(core_bgr, (t_px, t_px), interpolation=interp)
                    sc, _ = self._match_template(slot_bgr, tmpl_r)
                    if sc > best_score:
                        best_score = sc
                        best_uid = uid

            matched_uid = best_uid if (best_uid and best_score >= effective_thresh) else None
            uinfo = self.active_units_meta.get(matched_uid, {}) if matched_uid else {}
            slots_out.append(
                {
                    "slot_index": idx,
                    "unit_id": matched_uid,
                    "name_cn": uinfo.get("name_cn", matched_uid or ""),
                    "cost": uinfo.get("cost"),
                    "confidence": round(best_score, 3),
                }
            )
            if matched_uid and matched_uid not in unit_list:
                unit_list.append(matched_uid)

        return {
            "roi_pixels": (rx1, ry1, rx2, ry2),
            "slots": slots_out,
            "unit_list": unit_list,
        }

    def detect_active_traits(
        self,
        client_bgr: np.ndarray,
        viewport: GameViewport | None = None,
        match_threshold: float = 0.46,
    ) -> dict[str, Any]:
        """扫描左侧羁绊栏，返回当前激活羁绊的中文名与模板 ID。"""
        h, w = client_bgr.shape[:2]
        vp = viewport or GameViewport.from_client_rect(0, 0, w, h, is_game_window=False)
        rx1 = max(0, int(round(vp.local_left_anchor + vp.viewport_w * 0.004)))
        rx2 = min(vp.client_w, int(round(vp.local_left_anchor + vp.viewport_w * 0.055)))
        ry1 = int(round(vp.client_h * 0.240))
        ry2 = int(round(vp.client_h * 0.760))
        panel = client_bgr[ry1:ry2, rx1:rx2]

        detected: list[dict[str, Any]] = []
        if panel.size == 0 or not self._trait_templates:
            return {"roi_pixels": (rx1, ry1, rx2, ry2), "traits": [], "trait_names": []}

        ph, pw = panel.shape[:2]
        panel_gray = cv2.cvtColor(panel, cv2.COLOR_BGR2GRAY)
        panel_gray = cv2.normalize(panel_gray, None, 0, 255, cv2.NORM_MINMAX)
        panel_edge = cv2.Canny(panel_gray, 40, 120)
        coarse_candidates: list[tuple[float, str, np.ndarray]] = []
        for tid, (core, coarse) in self._trait_templates.items():
            core_gray = cv2.cvtColor(core, cv2.COLOR_BGR2GRAY)
            core_gray = cv2.normalize(core_gray, None, 0, 255, cv2.NORM_MINMAX)
            core_edge = cv2.Canny(core_gray, 40, 120)
            coarse_edge = cv2.resize(core_edge, (24, 24), interpolation=cv2.INTER_AREA)
            coarse_res = cv2.matchTemplate(panel_edge, coarse_edge, cv2.TM_CCOEFF_NORMED)
            _, coarse_score, _, _ = cv2.minMaxLoc(coarse_res)
            if float(coarse_score) >= 0.40:
                coarse_candidates.append((float(coarse_score), tid, core))

        coarse_candidates.sort(key=lambda x: x[0], reverse=True)
        for _, tid, core in coarse_candidates[:80]:
            for scale in (0.72, 0.84, 0.96, 1.08, 1.20):
                target = max(10, int(round(min(ph, pw) * 0.18 * scale)))
                if target >= ph or target >= pw:
                    continue
                interp = cv2.INTER_AREA if target <= min(core.shape[:2]) else cv2.INTER_LINEAR
                tmpl = cv2.resize(core, (target, target), interpolation=interp)
                tmpl_gray = cv2.cvtColor(tmpl, cv2.COLOR_BGR2GRAY)
                tmpl_gray = cv2.normalize(tmpl_gray, None, 0, 255, cv2.NORM_MINMAX)
                tmpl_edge = cv2.Canny(tmpl_gray, 40, 120)
                res = cv2.matchTemplate(panel_edge, tmpl_edge, cv2.TM_CCOEFF_NORMED)
                _, score, _, loc = cv2.minMaxLoc(res)
                if float(score) >= match_threshold:
                    info = self.traits_meta.get(tid, {})
                    detected.append(
                        {
                            "id": tid,
                            "name_cn": info.get("name_cn") or tid,
                            "confidence": round(float(score), 3),
                            "bbox_pixels": (
                                rx1 + loc[0],
                                ry1 + loc[1],
                                rx1 + loc[0] + target,
                                ry1 + loc[1] + target,
                            ),
                        }
                    )
                    break

        detected.sort(key=lambda x: x["confidence"], reverse=True)
        unique: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in detected:
            if item["id"] not in seen:
                seen.add(item["id"])
                unique.append(item)
        return {
            "roi_pixels": (rx1, ry1, rx2, ry2),
            "traits": unique,
            "trait_names": [x["name_cn"] for x in unique],
        }

    # -----------------------------------------------------------------------
    # 实时扫描与离线测试统一入口
    # -----------------------------------------------------------------------

    @staticmethod
    def _is_valid_game_viewport(vp: GameViewport) -> bool:
        """严格验证真实 League/TFT 对局窗口，拒绝桌面、浏览器与文件资源管理器。"""
        if not vp.is_game_window or vp.match_tier not in (1, 2):
            return False
        if _is_lobby_client_process(vp.matched_exe):
            return False
        return (
            _is_match_game_process(vp.matched_exe)
            or (vp.matched_class or "").strip().lower() == "riotwindowclass"
        )

    def scan_augments_only(
        self,
        aug_threshold: float = 0.58,
    ) -> dict[str, Any]:
        """动态轮廓捕捉中央三张海克斯卡片，按真实卡片区域识别图标与标题。"""
        try:
            import mss
        except ImportError as exc:
            raise ImportError("未安装 mss，请先执行 `pip install -r requirements.txt`。") from exc

        t0 = time.perf_counter()
        vp = self.get_game_viewport()
        if not self._is_valid_game_viewport(vp):
            return {
                "viewport": vp,
                "resolution": (vp.client_w, vp.client_h),
                "scale": round(vp.scale, 4),
                "is_game_window": vp.is_game_window,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "augments_result": {
                    "is_augment_screen": False,
                    "valid_count": 0,
                    "title_match_count": 0,
                    "card_bboxes": [],
                    "augments": [],
                },
                "items_result": None,
            }

        # 选海克斯弹窗必须同时压暗视口两角，单独抓取小 ROI 避免整屏复制。
        corner_y1 = int(round(vp.client_h * 0.05))
        corner_y2 = int(round(vp.client_h * 0.12))
        left_x1 = int(round(vp.client_w * 0.05))
        left_x2 = int(round(vp.client_w * 0.12))
        right_x1 = int(round(vp.client_w * 0.88))
        right_x2 = int(round(vp.client_w * 0.95))
        corner_regions = (
            {
                "left": vp.client_x + left_x1,
                "top": vp.client_y + corner_y1,
                "width": max(1, left_x2 - left_x1),
                "height": max(1, corner_y2 - corner_y1),
            },
            {
                "left": vp.client_x + right_x1,
                "top": vp.client_y + corner_y1,
                "width": max(1, right_x2 - right_x1),
                "height": max(1, corner_y2 - corner_y1),
            },
        )

        # 截取中央大区域，由轮廓动态定位三张卡片，不再依赖固定比例坐标。
        bx1 = max(0, int(round(vp.client_w * 0.15)))
        bx2 = min(vp.client_w, int(round(vp.client_w * 0.85)))
        by1 = max(0, int(round(vp.client_h * 0.18)))
        by2 = min(vp.client_h, int(round(vp.client_h * 0.82)))

        region = {
            "left": vp.client_x + bx1,
            "top": vp.client_y + by1,
            "width": max(1, bx2 - bx1),
            "height": max(1, by2 - by1),
        }
        with mss.mss() as sct:
            corner_means = []
            for corner_region in corner_regions:
                corner = cv2.cvtColor(
                    np.array(sct.grab(corner_region)),
                    cv2.COLOR_BGRA2GRAY,
                )
                corner_means.append(float(np.mean(corner)))
            if max(corner_means) >= 65.0:
                return self._inactive_augment_scan(vp, t0)
            raw = sct.grab(region)
            strip_bgr = cv2.cvtColor(np.array(raw), cv2.COLOR_BGRA2BGR)

        card_bboxes = self._detect_augment_card_bboxes(strip_bgr, bx1, by1, vp)
        if len(card_bboxes) != 3:
            card_bboxes = self._fallback_augment_card_bboxes(vp)
        title_boxes: list[tuple[int, int, int, int]] = []
        icon_boxes: list[tuple[int, int, int, int]] = []
        crops: list[np.ndarray] = []
        icon_crops: list[np.ndarray] = []
        for card_x, card_y, card_w, card_h in card_bboxes:
            icon_y1 = card_y + int(round(card_h * 0.12))
            icon_y2 = card_y + int(round(card_h * 0.45))
            title_y1 = card_y + int(round(card_h * 0.50))
            title_y2 = card_y + int(round(card_h * 0.62))
            icon_box = (card_x, icon_y1, card_x + card_w, icon_y2)
            title_box = (card_x, title_y1, card_x + card_w, title_y2)
            icon_boxes.append(icon_box)
            title_boxes.append(title_box)

            sx1 = max(0, icon_box[0] - bx1)
            sy1 = max(0, icon_box[1] - by1)
            sx2 = min(strip_bgr.shape[1], icon_box[2] - bx1)
            sy2 = min(strip_bgr.shape[0], icon_box[3] - by1)
            icon_crops.append(strip_bgr[sy1:sy2, sx1:sx2])

            sx1 = max(0, title_box[0] - bx1)
            sy1 = max(0, title_box[1] - by1)
            sx2 = min(strip_bgr.shape[1], title_box[2] - bx1)
            sy2 = min(strip_bgr.shape[0], title_box[3] - by1)
            crops.append(strip_bgr[sy1:sy2, sx1:sx2])

        ocr_lines = self._ocr_augment_titles(crops)
        name_to_id = {
            str(info.get("name_cn") or "").strip(): aug_id
            for aug_id, info in self.augments_by_id.items()
            if str(info.get("name_cn") or "").strip()
        }
        names = list(name_to_id)

        matches: list[AugmentMatch] = []
        ocr_valid_count = 0
        ocr_has_text = any(str(text).strip() for lines in ocr_lines for text in lines)
        for idx, lines in enumerate(ocr_lines):
            aug_id: str | None = None
            conf = 0.0
            for text in lines:
                hit = process.extractOne(text, names, scorer=fuzz.WRatio, score_cutoff=76)
                if hit:
                    name, score, _ = hit
                    if score / 100.0 > conf:
                        aug_id = name_to_id.get(str(name))
                        conf = score / 100.0
            if aug_id:
                ocr_valid_count += 1
                info = self.augments_by_id[aug_id]
                matches.append(
                    AugmentMatch(
                        slot_index=idx,
                        roi_pixels=title_boxes[idx],
                        matched_id=aug_id,
                        name_cn=info.get("name_cn", aug_id),
                        name_en=info.get("name_en", aug_id),
                        tier=info.get("tier"),
                        tier_label=info.get("tier_label", "未知"),
                        confidence=round(conf, 3),
                        bbox_pixels=None,
                        card_bbox_pixels=card_bboxes[idx],
                    )
                )
            else:
                matches.append(
                    AugmentMatch(
                        slot_index=idx,
                        roi_pixels=title_boxes[idx],
                        matched_id=None,
                        name_cn="未匹配",
                        name_en="",
                        tier=None,
                        tier_label="未知",
                        confidence=0.0,
                        bbox_pixels=None,
                        card_bbox_pixels=card_bboxes[idx],
                    )
                )

        # 图标核心匹配是硬门槛；OCR 仅补充标签，不能单独触发弹窗。
        icon_matches = self._fallback_icon_matches_for_bboxes(
            icon_crops,
            icon_boxes,
            card_bboxes,
            vp.scale,
            min_confidence=max(0.58, aug_threshold),
        )
        icon_valid_count = sum(1 for match in icon_matches if match.matched_id)
        title_check_passed = not ocr_has_text or ocr_valid_count >= 2
        for idx, icon_match in enumerate(icon_matches):
            if icon_match.matched_id:
                matches[idx] = icon_match
            elif matches[idx].matched_id:
                icon_matches[idx] = matches[idx]

        aug_res = {
            "is_augment_screen": icon_valid_count >= 2 and title_check_passed,
            "valid_count": icon_valid_count,
            "title_match_count": ocr_valid_count,
            "card_bboxes": card_bboxes,
            "augments": icon_matches,
        }
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "viewport": vp,
            "resolution": (vp.client_w, vp.client_h),
            "scale": round(vp.scale, 4),
            "is_game_window": vp.is_game_window,
            "elapsed_ms": elapsed_ms,
            "augments_result": aug_res,
            "items_result": None,
        }

    @staticmethod
    def _inactive_augment_scan(vp: GameViewport, started_at: float) -> dict[str, Any]:
        return {
            "viewport": vp,
            "resolution": (vp.client_w, vp.client_h),
            "scale": round(vp.scale, 4),
            "is_game_window": vp.is_game_window,
            "elapsed_ms": round((time.perf_counter() - started_at) * 1000.0, 1),
            "augments_result": {
                "is_augment_screen": False,
                "valid_count": 0,
                "title_match_count": 0,
                "card_bboxes": [],
                "augments": [],
            },
            "items_result": None,
        }

    def _detect_augment_card_bboxes(
        self,
        frame_bgr: np.ndarray,
        origin_x: int,
        origin_y: int,
        vp: GameViewport,
    ) -> list[tuple[int, int, int, int]]:
        """Canny + findContours 自动捕捉并排三张竖向海克斯卡片。"""
        h, w = frame_bgr.shape[:2]
        if h < 20 or w < 20:
            return []

        gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
        gray = cv2.GaussianBlur(gray, (5, 5), 0)
        edges = cv2.Canny(gray, 60, 180)
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
        edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, kernel, iterations=1)
        contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        candidates: list[tuple[int, int, int, int]] = []
        min_h = int(round(vp.client_h * 0.45))
        max_h = int(round(vp.client_h * 0.62))
        for contour in contours:
            x, y, cw, ch = cv2.boundingRect(contour)
            if ch < min_h or ch > max_h:
                continue
            ratio = cw / max(1, ch)
            if not 0.50 <= ratio <= 0.80:
                continue
            cx = origin_x + x + cw // 2
            cy = origin_y + y + ch // 2
            if cx < vp.client_w * 0.15 or cx > vp.client_w * 0.85:
                continue
            candidates.append((origin_x + x, origin_y + y, cw, ch))

        # 去除高度/位置高度重叠的重复轮廓。
        candidates.sort(key=lambda r: (r[0], r[1]))
        deduped: list[tuple[int, int, int, int]] = []
        for cand in candidates:
            if any(
                abs(cand[0] - old[0]) < max(12, cand[2] * 0.20)
                and abs(cand[1] - old[1]) < max(12, cand[3] * 0.20)
                for old in deduped
            ):
                continue
            deduped.append(cand)

        best: tuple[tuple[int, int, int, int], ...] | None = None
        best_score = float("inf")
        for i in range(len(deduped) - 2):
            for j in range(i + 1, len(deduped) - 1):
                for k in range(j + 1, len(deduped)):
                    group = (deduped[i], deduped[j], deduped[k])
                    xs = [r[0] + r[2] / 2.0 for r in group]
                    ys = [r[1] + r[3] / 2.0 for r in group]
                    hs = [r[3] for r in group]
                    spacing1 = xs[1] - xs[0]
                    spacing2 = xs[2] - xs[1]
                    median_spacing = (spacing1 + spacing2) / 2.0
                    if median_spacing <= 0:
                        continue
                    uniformity = abs(spacing1 - spacing2) / median_spacing
                    y_variance = max(ys) - min(ys)
                    h_variance = max(hs) - min(hs)
                    score = uniformity + y_variance / max(1.0, vp.client_h) + h_variance / max(1.0, vp.client_h)
                    if uniformity <= 0.22 and y_variance <= vp.client_h * 0.09 and h_variance <= vp.client_h * 0.12:
                        if score < best_score:
                            best_score = score
                            best = group

        # 若轮廓因发光边框合并，只捕捉到相邻两张，按真实相邻间距动态外推第三张。
        if best is None and len(deduped) >= 2:
            pair_candidates: list[tuple[float, tuple[int, int, int, int], tuple[int, int, int, int]]] = []
            for i in range(len(deduped) - 1):
                for j in range(i + 1, len(deduped)):
                    left, right = deduped[i], deduped[j]
                    left_cx = left[0] + left[2] / 2.0
                    right_cx = right[0] + right[2] / 2.0
                    spacing = right_cx - left_cx
                    if spacing <= 0:
                        continue
                    left_cy = left[1] + left[3] / 2.0
                    right_cy = right[1] + right[3] / 2.0
                    pair_score = (
                        abs(left_cy - right_cy) / max(1.0, vp.client_h)
                        + abs(left[3] - right[3]) / max(1.0, vp.client_h)
                        + abs(left[2] - right[2]) / max(1.0, vp.client_w)
                    )
                    pair_candidates.append((pair_score, left, right))

            pair_candidates.sort(key=lambda x: x[0])
            for _, left, right in pair_candidates[:4]:
                left_cx = left[0] + left[2] / 2.0
                right_cx = right[0] + right[2] / 2.0
                spacing = right_cx - left_cx
                avg_w = int(round((left[2] + right[2]) / 2.0))
                avg_h = int(round((left[3] + right[3]) / 2.0))
                avg_y = int(round((left[1] + right[1]) / 2.0))
                derived_right = (
                    int(round(right_cx + spacing - avg_w / 2.0)),
                    avg_y,
                    avg_w,
                    avg_h,
                )
                derived_left = (
                    int(round(left_cx - spacing - avg_w / 2.0)),
                    avg_y,
                    avg_w,
                    avg_h,
                )
                for derived in (derived_right, derived_left):
                    if derived[0] < vp.client_w * 0.15 or derived[0] + derived[2] > vp.client_w * 0.85:
                        continue
                    group = (left, right, derived)
                    xs = [r[0] + r[2] / 2.0 for r in group]
                    ys = [r[1] + r[3] / 2.0 for r in group]
                    hs = [r[3] for r in group]
                    spacing1 = xs[1] - xs[0]
                    spacing2 = xs[2] - xs[1]
                    median_spacing = (spacing1 + spacing2) / 2.0
                    if median_spacing <= 0:
                        continue
                    uniformity = abs(spacing1 - spacing2) / median_spacing
                    y_variance = max(ys) - min(ys)
                    h_variance = max(hs) - min(hs)
                    if uniformity <= 0.22 and y_variance <= vp.client_h * 0.09 and h_variance <= vp.client_h * 0.12:
                        best = tuple(sorted(group, key=lambda r: r[0]))
                        break
                if best is not None:
                    break

        if best is None:
            return []
        return list(best)

    def _fallback_augment_card_bboxes(
        self,
        vp: GameViewport,
    ) -> list[tuple[int, int, int, int]]:
        """轮廓未闭合时回退到 16:9 精准三张卡片中心坐标。"""
        card_width = max(180, int(round(vp.viewport_w * 0.225)))
        card_height = max(260, int(round(vp.client_h * 0.56)))
        card_y = max(0, int(round(vp.client_h * 0.21)))
        bboxes: list[tuple[int, int, int, int]] = []
        for ratio in (0.285, 0.500, 0.715):
            card_cx = vp.local_left_anchor + vp.viewport_w * ratio
            card_x = int(round(card_cx - card_width / 2.0))
            bboxes.append((card_x, card_y, card_width, card_height))
        return bboxes

    def _detect_refresh_button_fingerprints(
        self,
        frame_bgr: np.ndarray,
        origin_x: int,
        origin_y: int,
        vp: GameViewport,
    ) -> int:
        """检测三张卡片正下方的绿色刷新按钮指纹，至少命中 2 处才通过。"""
        hit_count = 0
        card_x_ratios = (0.215, 0.500, 0.785)
        button_w = max(16, int(round(vp.viewport_w * 0.13)))
        y1 = int(round(vp.client_h * 0.785))
        y2 = int(round(vp.client_h * 0.825))
        for ratio in card_x_ratios:
            cx = int(round(vp.left_anchor + ratio * vp.viewport_w))
            x1 = max(0, cx - button_w // 2)
            x2 = min(vp.client_w, cx + button_w // 2)
            sx1 = max(0, x1 - origin_x)
            sx2 = min(frame_bgr.shape[1], x2 - origin_x)
            sy1 = max(0, y1 - origin_y)
            sy2 = min(frame_bgr.shape[0], y2 - origin_y)
            crop = frame_bgr[sy1:sy2, sx1:sx2]
            if crop.size == 0:
                continue

            hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
            h, s, v = cv2.split(hsv)
            green = ((h >= 35) & (h <= 90) & (s >= 70) & (v >= 60))
            green_ratio = float(np.mean(green))

            gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
            edges = cv2.Canny(gray, 60, 140)
            edge_ratio = float(np.mean(edges > 0))
            contrast = float(np.std(gray))
            if green_ratio > 0.05 and (edge_ratio > 0.035 or contrast > 18.0):
                hit_count += 1
        return hit_count

    def _ocr_augment_titles(self, crops: list[np.ndarray]) -> list[list[str]]:
        """纯 Python 内存调用 winocr；无可用 OCR 时返回空列表并由图标匹配兜底。"""
        if sys.platform != "win32" or not crops:
            return [[] for _ in crops]
        try:
            import winocr  # type: ignore
            from PIL import Image

            async def _read_one(crop: np.ndarray) -> list[str]:
                pil_image = Image.fromarray(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB))
                result = winocr.read(pil_image)
                if inspect.isawaitable(result):
                    result = await result
                if isinstance(result, dict):
                    result = result.get("lines") or result.get("text") or []
                if isinstance(result, str):
                    return [result]
                lines: list[str] = []
                for item in result or []:
                    text = item.get("text") if isinstance(item, dict) else getattr(item, "text", item)
                    if text:
                        lines.append(str(text))
                return lines

            async def _read_all() -> list[list[str]]:
                return [await _read_one(crop) for crop in crops]

            return asyncio.run(_read_all())
        except Exception:
            try:
                from winsdk.windows.media.ocr import OcrEngine  # type: ignore

                _ = OcrEngine
            except Exception:
                pass
            return [[] for _ in crops]

    def _fallback_icon_matches(
        self,
        strip_bgr: np.ndarray,
        bx1: int,
        by1: int,
        icon_boxes: list[tuple[int, int, int, int]],
        vp_scale: float,
    ) -> list[AugmentMatch]:
        """纯 OpenCV 圆形核心图标兜底，OCR 不可用时不中断主流程。"""
        matches: list[AugmentMatch] = []
        for idx, (px1, py1, px2, py2) in enumerate(icon_boxes):
            crop = strip_bgr[
                max(0, py1 - by1):max(0, py2 - by1),
                max(0, px1 - bx1):max(0, px2 - bx1),
            ]
            aug_id, conf, bbox = self._match_single_augment_card(
                crop,
                (px1, py1),
                vp_scale,
                min_confidence=0.46,
            )
            info = self.augments_by_id.get(aug_id or "", {})
            matches.append(
                AugmentMatch(
                    slot_index=idx,
                    roi_pixels=(px1, py1, px2, py2),
                    matched_id=aug_id if aug_id in self.augments_by_id else None,
                    name_cn=info.get("name_cn", "未匹配"),
                    name_en=info.get("name_en", ""),
                    tier=info.get("tier"),
                    tier_label=info.get("tier_label", "未知"),
                    confidence=conf,
                    bbox_pixels=bbox,
                )
            )
        return matches

    def _fallback_icon_matches_for_bboxes(
        self,
        icon_crops: list[np.ndarray],
        icon_boxes: list[tuple[int, int, int, int]],
        card_bboxes: list[tuple[int, int, int, int]],
        vp_scale: float,
        min_confidence: float = 0.58,
    ) -> list[AugmentMatch]:
        """使用动态卡片上半部分图标进行 OpenCV 核心模板兜底。"""
        matches: list[AugmentMatch] = []
        for idx, crop in enumerate(icon_crops):
            px1, py1, px2, py2 = icon_boxes[idx]
            aug_id, conf, bbox = self._match_single_augment_card(
                crop,
                (px1, py1),
                vp_scale,
                min_confidence=min_confidence,
            )
            info = self.augments_by_id.get(aug_id or "", {})
            matches.append(
                AugmentMatch(
                    slot_index=idx,
                    roi_pixels=(px1, py1, px2, py2),
                    matched_id=aug_id if aug_id in self.augments_by_id else None,
                    name_cn=info.get("name_cn", "未匹配"),
                    name_en=info.get("name_en", ""),
                    tier=info.get("tier"),
                    tier_label=info.get("tier_label", "未知"),
                    confidence=conf,
                    bbox_pixels=bbox,
                    card_bbox_pixels=card_bboxes[idx],
                )
            )
        return matches

    def scan_live(
        self,
        detect_augments: bool = True,
        detect_items: bool = True,
        detect_shop: bool = False,
        aug_threshold: float = 0.46,
        item_threshold: float = 0.62,
        shop_threshold: float = 0.52,
    ) -> dict[str, Any]:
        """每帧实时定位游戏纯客户区并执行多模式识别。"""
        if detect_augments and not detect_items and not detect_shop:
            return self.scan_augments_only(aug_threshold=aug_threshold)

        t0 = time.perf_counter()
        client_bgr, vp = self.grab_client_frame()

        aug_res = (
            self.detect_augments_from_image(client_bgr, viewport=vp, min_confidence=aug_threshold)
            if detect_augments
            else None
        )
        item_res = (
            self.detect_items_from_image(client_bgr, viewport=vp, match_threshold=item_threshold)
            if detect_items
            else None
        )
        shop_res = (
            self.detect_shop_units_from_image(client_bgr, viewport=vp, min_confidence=shop_threshold)
            if detect_shop
            else None
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)

        return {
            "viewport": vp,
            "resolution": (vp.client_w, vp.client_h),
            "scale": round(vp.scale, 4),
            "is_game_window": vp.is_game_window,
            "elapsed_ms": elapsed_ms,
            "augments_result": aug_res,
            "items_result": item_res,
            "shop_result": shop_res,
        }

    def scan_image(
        self,
        image_path: Path,
        detect_augments: bool = True,
        detect_items: bool = True,
        aug_threshold: float = 0.46,
        item_threshold: float = 0.72,
    ) -> tuple[np.ndarray, dict[str, Any]]:
        full_bgr = imread_unicode(image_path, cv2.IMREAD_COLOR)
        if full_bgr is None:
            raise FileNotFoundError(f"无法读取测试图片: {image_path}")

        t0 = time.perf_counter()
        h, w = full_bgr.shape[:2]
        vp = GameViewport.from_client_rect(0, 0, w, h, is_game_window=False)

        aug_res = (
            self.detect_augments_from_image(full_bgr, viewport=vp, min_confidence=aug_threshold)
            if detect_augments
            else None
        )
        item_res = (
            self.detect_items_from_image(full_bgr, viewport=vp, match_threshold=item_threshold)
            if detect_items
            else None
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)

        return full_bgr, {
            "viewport": vp,
            "resolution": (w, h),
            "scale": round(vp.scale, 4),
            "is_game_window": False,
            "elapsed_ms": elapsed_ms,
            "augments_result": aug_res,
            "items_result": item_res,
        }


# ---------------------------------------------------------------------------
# 可视化调试图绘制
# ---------------------------------------------------------------------------

def draw_debug_overlay(full_bgr: np.ndarray, scan_result: dict[str, Any]) -> np.ndarray:
    canvas = full_bgr.copy()
    vp: GameViewport | None = scan_result.get("viewport")

    if vp is not None:
        lx = max(0, int(round(vp.local_left_anchor)))
        rx = min(vp.client_w - 1, int(round(vp.local_left_anchor + vp.viewport_w)))
        cv2.line(canvas, (lx, 0), (lx, vp.client_h), (120, 120, 255), 1)
        cv2.line(canvas, (rx, 0), (rx, vp.client_h), (120, 120, 255), 1)

    aug_res = scan_result.get("augments_result")
    item_res = scan_result.get("items_result")

    if aug_res:
        for aug in aug_res["augments"]:
            x1, y1, x2, y2 = aug.roi_pixels
            color = (0, 220, 100) if aug.matched_id else (0, 140, 255)
            cv2.rectangle(canvas, (x1, y1), (x2, y2), color, 2)
            if aug.bbox_pixels:
                bx1, by1, bx2, by2 = aug.bbox_pixels
                cv2.rectangle(canvas, (bx1, by1), (bx2, by2), (255, 100, 255), 2)

    if item_res:
        rx1, ry1, rx2, ry2 = item_res["roi_pixels"]
        cv2.rectangle(canvas, (rx1, ry1), (rx2, ry2), (255, 200, 0), 2)
        for it in item_res["items"]:
            ix1, iy1, ix2, iy2 = it.bbox_pixels
            cv2.rectangle(canvas, (ix1, iy1), (ix2, iy2), (0, 255, 255), 2)

    try:
        from PIL import Image, ImageDraw, ImageFont

        pil_img = Image.fromarray(cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB))
        draw = ImageDraw.Draw(pil_img)

        font_path = None
        for candidate in (
            Path("C:/Windows/Fonts/msyh.ttc"),
            Path("C:/Windows/Fonts/simhei.ttf"),
            Path("C:/Windows/Fonts/simsun.ttc"),
        ):
            if candidate.exists():
                font_path = str(candidate)
                break
        font_size = max(12, int(round(18 * (vp.scale if vp else 1.0))))
        font = ImageFont.truetype(font_path, font_size) if font_path else ImageFont.load_default()

        if aug_res:
            for aug in aug_res["augments"]:
                x1, y1, _, _ = aug.roi_pixels
                label = (
                    f"[{aug.tier_label}] {aug.name_cn} ({aug.confidence:.2f})"
                    if aug.matched_id
                    else f"未匹配 (max={aug.confidence:.2f})"
                )
                box_h = font_size + 8
                draw.rectangle([x1, max(0, y1 - box_h), x1 + len(label) * int(font_size * 0.85), y1], fill=(15, 15, 25))
                draw.text(
                    (x1 + 4, max(0, y1 - box_h + 2)),
                    label,
                    font=font,
                    fill=(100, 255, 140) if aug.matched_id else (255, 180, 60),
                )

        if item_res:
            rx1, ry1, _, _ = item_res["roi_pixels"]
            draw.text((rx1, max(0, ry1 - font_size - 6)), f"装备栏 ({len(item_res['items'])}件)", font=font, fill=(0, 220, 255))
            for it in item_res["items"]:
                _, iy1, ix2, _ = it.bbox_pixels
                tag = f"{it.name_cn} {it.confidence:.2f}"
                box_h = font_size + 6
                draw.rectangle([ix2 + 4, iy1, ix2 + 8 + len(tag) * int(font_size * 0.85), iy1 + box_h], fill=(15, 15, 25))
                draw.text((ix2 + 6, iy1 + 2), tag, font=font, fill=(255, 255, 0))

        canvas = cv2.cvtColor(np.array(pil_img), cv2.COLOR_RGB2BGR)
    except Exception:
        pass

    return canvas


# ---------------------------------------------------------------------------
# CLI 测试入口
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="TFT 辅助悬浮窗 - 阶段二纯 OpenCV 视觉识别引擎")
    parser.add_argument("--test-image", type=Path, default=None, help="传入本地游戏截图路径进行离线测试")
    parser.add_argument("--mode", choices=("both", "augments", "items"), default="both", help="识别模式")
    parser.add_argument("--output", type=Path, default=None, help="调试可视化输出图路径")
    parser.add_argument("--aug-thresh", type=float, default=0.55, help="海克斯图标匹配最低置信度 (默认 0.55)")
    parser.add_argument("--item-thresh", type=float, default=0.72, help="散件图标匹配最低置信度 (默认 0.72)")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    do_aug = args.mode in ("both", "augments")
    do_items = args.mode in ("both", "items")

    engine = VisionEngine()

    if args.test_image:
        full_bgr, result = engine.scan_image(
            args.test_image,
            detect_augments=do_aug,
            detect_items=do_items,
            aug_threshold=args.aug_thresh,
            item_threshold=args.item_thresh,
        )
        out_path = args.output or args.test_image.with_name(f"{args.test_image.stem}_debug.png")
    else:
        full_bgr, vp = engine.grab_client_frame()
        result = engine.scan_live(
            detect_augments=do_aug,
            detect_items=do_items,
            aug_threshold=args.aug_thresh,
            item_threshold=args.item_thresh,
        )
        out_path = args.output or (BASE_DIR / "debug_live.png")
        print(
            f"[INFO] 实时捕获{'游戏客户区' if vp.is_game_window else '主显示器(未检测到游戏窗口)'}: "
            f"origin=({vp.client_x}, {vp.client_y}), size={vp.client_w}x{vp.client_h}, scale={vp.scale:.4f}"
        )

    w, h = result["resolution"]
    print(f"\n[INFO] 客户区尺寸: {w}x{h} | scale={result['scale']} | 总耗时: {result['elapsed_ms']} ms")

    aug_res = result.get("augments_result")
    if aug_res:
        print(f"\n--- 海克斯图标识别结果 (弹窗激活={aug_res['is_augment_screen']}, 命中={aug_res['valid_count']}/3) ---")
        for aug in aug_res["augments"]:
            print(
                f"  槽位 {aug.slot_index + 1}: {aug.name_cn} ({aug.matched_id}) | "
                f"等级={aug.tier_label} | 置信度={aug.confidence}"
            )

    item_res = result.get("items_result")
    if item_res:
        print(
            f"\n--- 装备栏散件识别结果 (阈值={item_res['effective_threshold']}, 共 {len(item_res['items'])} 件) ---"
        )
        for it in item_res["items"]:
            print(
                f"  {it.name_cn} ({it.api_name}) | 置信度={it.confidence} | "
                f"缩放={it.scale}x | 坐标={it.bbox_pixels}"
            )

    debug_img = draw_debug_overlay(full_bgr, result)
    if imwrite_unicode(out_path, debug_img):
        print(f"\n[OK] 可视化调试图已保存至: {out_path}")
    else:
        print(f"\n[WARN] 保存调试图失败: {out_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
