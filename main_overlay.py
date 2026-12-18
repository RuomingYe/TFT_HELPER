"""
阶段四：基于 PyQt6 的游戏内透明置顶悬浮窗主程序 (main_overlay.py) —— 零闪烁半透明 + 阵容图鉴版

核心特性：
1. 固定尺寸零闪烁 + 35% 通透半透明暗色毛玻璃：
   - 外层窗口随分辨率/缩放保持固定尺寸 (如 2K 下主面板 371×740)，定时扫描仅更新内部滚动区内容，
     严禁在 1.5s 后台刷新时重复调用 setGeometry/adjustSize 导致画面闪烁。
   - 主容器采用 rgba(12, 16, 24, 95)、子卡片采用 rgba(18, 24, 34, 115)，搭配全组件黑色阴影描边，
     既清晰透视背后棋盘，又保持白色与彩色文字锐利可读。
   - 仅当真正识别到 3 张海克斯弹窗时才展开“海克斯推荐”区域，平时自动隐藏。
2. 三级宽容窗口定位 & DPI/管理员适配：
   - UAC 自动提权 (--uac-admin) + EnumWindows 多维度匹配对局窗口 + data/window_debug.log 诊断。
   - 默认向左偏移 260px 避开右侧玩家血量栏，支持拖动持久化 (data/ui_config.json) 与 F10/归位重置。
3. 【阵容图鉴与棋子筛选】侧边交互抽屉：
   - 支持按 1~5 费筛选并点选场上 1~3 个已有棋子（复用 icons/units/ 头像），实时按 AVP 排序过滤推荐阵容。
   - 点击任意阵容即可展开详情页，查阅【运营思路】、【推荐成装与合成配方】及【契合海克斯 S/A 级推荐】。
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import gc
import json
import os
from collections import OrderedDict
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any

from PyQt6.QtCore import QAbstractNativeEventFilter, QPoint, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QColor, QFont, QIcon, QPainter, QPainterPath, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsDropShadowEffect,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLayout,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from recommender import RecommenderEngine
import sync_riot_api
import sync_tftable
from vision_engine import GameViewport, VisionEngine, log_visible_windows

BASE_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
ITEMS_ICONS_DIR = BASE_DIR / "icons" / "items"
COMPLETED_ITEMS_ICONS_DIR = BASE_DIR / "icons" / "completed_items"
AUGMENTS_ICONS_DIR = BASE_DIR / "icons" / "augments"
UNITS_ICONS_DIR = BASE_DIR / "icons" / "units"
UI_CONFIG_PATH = BASE_DIR / "data" / "ui_config.json"
APP_ICON_PATH = BASE_DIR / "icons" / "app_icon.png"


@dataclass(frozen=True)
class Theme:
    """统一的界面颜色与字号配置。"""

    gold: str = "#FFD700"
    green: str = "#22C55E"
    blue: str = "#2563EB"
    danger: str = "#EF4444"
    text: str = "#FFFFFF"
    muted: str = "#C9DAEE"
    panel: str = "#0A0E16"


I18N = {
    "zh": {
        "sync": "更新",
        "compendium": "阵容图鉴",
        "top3": "Top 3 契合阵容",
        "target": "目标阵容",
        "set_target": "🎯 设为目标阵容",
        "current_target": "✓ 当前目标",
        "clear": "清除",
        "language": "EN",
        "board": "4×7站位 ▸",
        "guide": "攻略 ▸",
        "back": "◂ 返回列表",
        "no_game_preview": "● 未检测到游戏 · 预览",
        "grades": {"S": "★ S级 · 必拿", "A": "A级 · 推荐", "B": "B级 · 常规", "C": "C级 · 慎选", "D": "D级 · 避坑"},
    },
    "en": {
        "sync": "Update",
        "compendium": "Comps",
        "top3": "Top 3 Comps",
        "target": "Target",
        "set_target": "🎯 Set Target",
        "current_target": "✓ Current Target",
        "clear": "Clear",
        "language": "中",
        "board": "4×7 Board ▸",
        "guide": "Guide ▸",
        "back": "◂ Back",
        "no_game_preview": "● Game not detected · Preview",
        "grades": {"S": "★ S · Must", "A": "A · Recommended", "B": "B · Standard", "C": "C · Risky", "D": "D · Avoid"},
    },
}

THEME = Theme()


def _advance_augment_confirmation(
    streak: int,
    last_frame_id: int | None,
    is_active: bool,
    frame_id: int | None,
) -> tuple[int, int | None]:
    """只按连续且不同的实际扫描帧推进海克斯防抖。"""
    if not is_active or not isinstance(frame_id, int):
        return 0, None
    if frame_id == last_frame_id:
        return streak, last_frame_id
    if last_frame_id is not None and frame_id != last_frame_id + 1:
        return 1, frame_id
    return streak + 1, frame_id


def _shop_slot_highlight_colors(
    slots: list[dict[str, Any]],
    target_unit_ids: set[str],
    core_carry_ids: set[str],
) -> dict[int, str]:
    colors: dict[int, str] = {}
    for slot in slots:
        index = slot.get("slot_index")
        unit_id = str(slot.get("unit_id") or "")
        if (
            isinstance(index, int)
            and 0 <= index < 5
            and unit_id in target_unit_ids
        ):
            colors[index] = THEME.gold if unit_id in core_carry_ids else THEME.green
    return colors


WM_HOTKEY = 0x0312
HOTKEY_ID_TOGGLE_VISIBLE = 1001
HOTKEY_ID_TOGGLE_LOCK = 1002
HOTKEY_ID_RESET_POS = 1003
HOTKEY_ID_TOGGLE_COMPENDIUM = 1004
VK_F8 = 0x77
VK_F9 = 0x78
VK_F10 = 0x79
VK_G = 0x47
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020

COST_COLORS = {
    1: "#8A96A8",
    2: "#22C55E",
    3: "#3B82F6",
    4: "#A855F7",
    5: "#F59E0B",
    6: "#EC4899",
    7: "#EF4444",
}


def trim_working_set() -> None:
    """主动归还 Windows 进程闲置物理内存。"""
    if sys.platform != "win32":
        gc.collect()
        return
    try:
        ctypes.windll.kernel32.SetProcessWorkingSetSize(-1, -1, -1)
    finally:
        gc.collect()


# ---------------------------------------------------------------------------
# Win32 全局热键过滤器
# ---------------------------------------------------------------------------

class Win32HotkeyFilter(QAbstractNativeEventFilter):
    """捕获 Windows 原生 WM_HOTKEY 消息。"""

    def __init__(self, on_f8, on_f9, on_f10, on_compendium) -> None:
        super().__init__()
        self._on_f8 = on_f8
        self._on_f9 = on_f9
        self._on_f10 = on_f10
        self._on_compendium = on_compendium

    def nativeEventFilter(self, eventType, message):  # type: ignore[override]
        if sys.platform == "win32" and eventType in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == WM_HOTKEY:
                if msg.wParam == HOTKEY_ID_TOGGLE_VISIBLE:
                    self._on_f8()
                    return True, 0
                if msg.wParam == HOTKEY_ID_TOGGLE_LOCK:
                    self._on_f9()
                    return True, 0
                if msg.wParam == HOTKEY_ID_RESET_POS:
                    self._on_f10()
                    return True, 0
                if msg.wParam == HOTKEY_ID_TOGGLE_COMPENDIUM:
                    self._on_compendium()
                    return True, 0
        return False, 0


# ---------------------------------------------------------------------------
# 图标缓存与圆形/圆角裁剪助手
# ---------------------------------------------------------------------------

class IconCache:
    """最多缓存 120 张 48×48 QPixmap，按需加载并淘汰旧项。"""

    def __init__(self, tf_id_to_api: dict[str, str] | None = None) -> None:
        self._cache: OrderedDict[tuple[str, str], QPixmap] = OrderedDict()
        self._limit = 120
        self._tf_id_to_api = tf_id_to_api or {}
        self._api_to_tf_id = {api: tf for tf, api in self._tf_id_to_api.items()}
        self._unit_aliases: dict[str, Path] = {}
        self._rebuild_unit_aliases()

    def _rebuild_unit_aliases(self) -> None:
        for path in UNITS_ICONS_DIR.glob("*.png"):
            self._unit_aliases.setdefault(self._normalize_unit_key(path.stem), path)

    @staticmethod
    def _normalize_unit_key(raw_id: str) -> str:
        value = str(raw_id or "").strip()
        value = re.sub(r"^(?:DA_|TFT\d+_)", "", value, flags=re.IGNORECASE)
        value = re.sub(r"\d+$", "", value)
        return re.sub(r"[^a-z0-9]", "", value.lower())

    def _resolve_unit_path(self, unit_id: str) -> Path:
        direct = UNITS_ICONS_DIR / f"{unit_id}.png"
        if direct.exists():
            return direct

        candidates = [unit_id]
        api_id = self._tf_id_to_api.get(unit_id)
        if api_id:
            candidates.append(api_id)
        tf_id = self._api_to_tf_id.get(unit_id)
        if tf_id:
            candidates.append(tf_id)
        for candidate in candidates:
            alias = self._normalize_unit_key(candidate)
            if alias in self._unit_aliases:
                return self._unit_aliases[alias]
        return direct

    def clear(self) -> None:
        self._cache.clear()
        self._unit_aliases.clear()
        self._rebuild_unit_aliases()

    def _get(self, key: tuple[str, str], path: Path, shape: str, fallback_color: QColor | None = None) -> QPixmap:
        if key in self._cache:
            pixmap = self._cache.pop(key)
            self._cache[key] = pixmap
            return pixmap
        pixmap = self._load_scaled(path, 48, shape, fallback_color)
        self._cache[key] = pixmap
        if len(self._cache) > self._limit:
            self._cache.popitem(last=False)
        return pixmap

    def get_item_pixmap(self, api_name: str, size: int) -> QPixmap:
        key = (f"item:{api_name}", "square")
        return self._get(key, ITEMS_ICONS_DIR / f"{api_name}.png", "square").scaled(
            size, size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
        )

    def get_completed_item_pixmap(self, item_id: str, size: int) -> QPixmap:
        key = (f"citem:{item_id}", "rounded")
        comp_path = COMPLETED_ITEMS_ICONS_DIR / f"{item_id}.png"
        target_path = comp_path if comp_path.exists() else (ITEMS_ICONS_DIR / f"{item_id}.png")
        return self._get(key, target_path, "rounded").scaled(
            size, size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
        )

    def get_augment_pixmap(self, aug_id: str, size: int) -> QPixmap:
        key = (f"aug:{aug_id}", "circle")
        return self._get(key, AUGMENTS_ICONS_DIR / f"{aug_id}.png", "circle").scaled(
            size, size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
        )

    def get_unit_pixmap(self, unit_id: str, size: int, cost: int = 1) -> QPixmap:
        key = (f"unit:{unit_id}:{cost}", "rounded")
        return self._get(
            key,
            self._resolve_unit_path(unit_id),
            "rounded",
            fallback_color=QColor(COST_COLORS.get(cost, "#4A5568")),
        ).scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)

    @staticmethod
    def _load_scaled(
        path: Path,
        size: int,
        shape: str,
        fallback_color: QColor | None = None,
    ) -> QPixmap:
        if not path.exists():
            pm = QPixmap(size, size)
            pm.fill(fallback_color or QColor(45, 52, 68, 220))
            return pm

        src = QPixmap(str(path))
        if src.isNull():
            pm = QPixmap(size, size)
            pm.fill(fallback_color or QColor(45, 52, 68, 220))
            return pm

        scaled = src.scaled(
            size,
            size,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        if shape == "square":
            return scaled

        out = QPixmap(size, size)
        out.fill(Qt.GlobalColor.transparent)
        painter = QPainter(out)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        clip = QPainterPath()
        if shape == "circle":
            clip.addEllipse(0, 0, size, size)
        else:
            clip.addRoundedRect(0, 0, size, size, 5, 5)
        painter.setClipPath(clip)
        painter.drawPixmap(0, 0, scaled)
        painter.end()
        return out


# ---------------------------------------------------------------------------
# 后台数据同步与视觉识别线程
# ---------------------------------------------------------------------------

class SyncWorker(QThread):
    """
    智能双源后台同步线程：
    1. 优先尝试使用 Riot Official API 拉取 NA1 王者/宗师最新真实对局；
    2. 若未配置 Key、或 Key 超 24 小时失效 (401/403)、或 Riot 拉取异常，自动无感回退至 TFTable 实时库。
    """

    progress_updated = pyqtSignal(str)
    sync_finished = pyqtSignal(bool, str, str, bool)  # ok, msg, source_mode ("riot"|"tftable"), key_expired

    def __init__(self, set_key: str = "set19", cdragon_patch: str = "pbe") -> None:
        super().__init__()
        self.set_key = set_key
        self.cdragon_patch = cdragon_patch

    def run(self) -> None:
        key_expired = False
        api_key = sync_riot_api.resolve_api_key()

        if api_key:
            try:
                self.progress_updated.emit("正在连接 Riot 王者局接口...")
                meta_stats = sync_riot_api.sync_from_riot(
                    api_key=api_key,
                    top_players=30,
                    matches_per_player=5,
                    max_matches=65,
                    cdragon_patch="latest",
                    save_raw=True,
                    progress_cb=lambda msg: self.progress_updated.emit(msg),
                )
                counts = meta_stats.get("meta", {}).get("counts", {})
                summary = (
                    f"王者局已同步: {counts.get('compositions', 0)}阵容/"
                    f"{meta_stats.get('meta', {}).get('riot_match_count', 0)}场"
                )
                self.sync_finished.emit(True, summary, "riot", False)
                return
            except PermissionError:
                key_expired = True
                self.progress_updated.emit("Riot Key已过期，自动切至TFTable实时库...")
            except Exception as exc:
                self.progress_updated.emit(f"Riot同步回退TFTable ({str(exc)[:18]})...")

        try:
            meta_stats = sync_tftable.sync_all(
                set_key=self.set_key,
                cdragon_patch=self.cdragon_patch,
                force_icons=False,
                save_raw=False,
                progress_cb=lambda msg: self.progress_updated.emit(msg),
            )
            counts = meta_stats.get("meta", {}).get("counts", {})
            summary = (
                f"更新完成: {counts.get('compositions', 0)}阵容/"
                f"{counts.get('champions', 0)}英雄"
            )
            self.sync_finished.emit(True, summary, "tftable", key_expired)
        except Exception as exc:
            self.sync_finished.emit(False, f"更新失败: {exc}", "error", key_expired)


class VisionWorker(QThread):
    """低频扫描海克斯；仅设定目标阵容时额外扫描商店小区域。"""

    viewport_updated = pyqtSignal(object)          # GameViewport
    recommendation_updated = pyqtSignal(dict)
    status_message = pyqtSignal(str)
    manual_scan_status = pyqtSignal(str, str)

    def __init__(
        self,
        vision: VisionEngine,
        recommender: RecommenderEngine,
        interval_sec: float = 0.8,
        preview_on_no_game: bool = True,
    ) -> None:
        super().__init__()
        self.vision = vision
        self.recommender = recommender
        self.interval_sec = interval_sec
        self.preview_on_no_game = preview_on_no_game

        self._running = True
        self._paused = False
        self._force_scan = False
        self._force_preview = False
        self.target_comp_slug: str | None = None
        self.core_carry_ids: set[str] = set()
        self._preview_emitted = False
        self._scan_frame_id = 0

    def set_target_comp_slug(self, slug: str | None) -> None:
        self.target_comp_slug = slug
        self.core_carry_ids.clear()
        if slug:
            comp = next(
                (c for c in self.recommender.compositions if c.get("slug") == slug),
                None,
            )
            unit_ids = list((comp or {}).get("units") or [])[:9]
            self.core_carry_ids.update(self.recommender.get_core_unit_ids(slug))
            self.vision.load_target_unit_templates(unit_ids)
        else:
            self.vision.clear_target_unit_templates()

    def set_paused(self, paused: bool) -> None:
        self._paused = paused

    def request_immediate_scan(self) -> None:
        self._force_scan = True

    def request_preview(self) -> None:
        self._force_preview = True

    def stop(self) -> None:
        self._running = False
        self.wait(1500)

    def build_preview_payload(self, include_augments: bool = False) -> dict[str, Any]:
        """构建无游戏窗口时的预览数据；默认不展示海克斯区，仅在手动预览或检测到弹窗时展示。"""
        demo_items = ["TFT_Item_BFSword", "TFT_Item_TearOfTheGoddess", "TFT_Item_SparringGloves"]
        demo_augs: list[str] = []
        if include_augments:
            candidates = [
                k for k in self.recommender.augments_by_id
                if any(tag in k for tag in ("Arcanist", "Crown", "FOUR", "Rich", "Aim"))
            ]
            demo_augs = candidates[:3] if len(candidates) >= 3 else list(self.recommender.augments_by_id.keys())[:3]

        rec = self.recommender.recommend(
            owned_components=demo_items,
            offered_augments=demo_augs,
            top_k=3,
        )
        rec["is_preview"] = True
        rec["is_augment_screen"] = bool(include_augments and demo_augs)
        rec["owned_components"] = demo_items
        rec["scan_ms"] = 0.0
        return rec

    def _run_live_cycle(self) -> tuple[list[str], bool, float]:
        # 常态只检测海克斯；仅设定目标阵容时额外捕获商店 ROI。
        vp = self.vision.get_game_viewport()
        if not VisionEngine._is_valid_game_viewport(vp):
            rec = self.recommender.recommend(
                owned_components=[],
                offered_augments=[],
                target_comp_slug=self.target_comp_slug,
                top_k=3,
            )
            rec["is_preview"] = False
            rec["is_augment_screen"] = False
            rec["owned_components"] = []
            rec["scan_ms"] = 0.0
            self.recommendation_updated.emit(rec)
            return [], False, 0.0
        scan = self.vision.scan_augments_only()
        self._scan_frame_id += 1
        shop_scan = {"slots": []}
        scan_vp = scan.get("viewport", vp)
        if self.target_comp_slug and VisionEngine._is_valid_game_viewport(scan_vp):
            try:
                client_bgr, shop_vp, roi_origin = self.vision.grab_shop_frame()
                if VisionEngine._is_valid_game_viewport(shop_vp):
                    shop_scan = self.vision.detect_shop_units_from_image(
                        client_bgr,
                        viewport=shop_vp,
                        roi_origin=roi_origin,
                    )
            except Exception as exc:
                self.status_message.emit(f"商店识别异常: {exc}")
                shop_scan = {"slots": []}

        aug_res = scan.get("augments_result") or {}
        aug_res["shop_slots"] = list(shop_scan.get("slots") or [])
        owned_items: list[str] = []
        is_aug_screen = bool(aug_res.get("is_augment_screen", False))
        offered_augs: list[str] = (
            [
                augment.matched_id
                for augment in aug_res.get("augments", [])
                if augment.matched_id
            ]
            if is_aug_screen
            else []
        )
        scan_ms = float(scan.get("elapsed_ms", 0.0) or 0.0)

        rec = self.recommender.recommend(
            owned_components=owned_items,
            offered_augments=offered_augs,
            target_comp_slug=self.target_comp_slug,
            top_k=3,
        )
        card_bboxes = list(aug_res.get("card_bboxes") or [])
        aug_matches = list(aug_res.get("augments") or [])
        for aug_rec in rec.get("augment_recommendations") or []:
            slot = aug_rec.get("slot_index")
            if isinstance(slot, int) and 0 <= slot < len(card_bboxes):
                aug_rec["card_bbox"] = card_bboxes[slot]
            elif isinstance(slot, int) and slot < len(aug_matches):
                match = aug_matches[slot]
                aug_rec["card_bbox"] = getattr(match, "card_bbox_pixels", None)
        rec["is_preview"] = False
        rec["is_augment_screen"] = is_aug_screen
        rec["owned_components"] = owned_items
        rec["shop_slots"] = list(aug_res.get("shop_slots") or [])
        rec["scan_ms"] = scan_ms
        rec["scan_frame_id"] = self._scan_frame_id
        self.recommendation_updated.emit(rec)
        return owned_items, is_aug_screen, scan_ms

    def run(self) -> None:
        while self._running:
            poll_interval = 2.5
            try:
                vp = self.vision.get_game_viewport()
                self.viewport_updated.emit(vp)
                poll_interval = (
                    self.interval_sec
                    if VisionEngine._is_valid_game_viewport(vp)
                    else 2.5
                )

                if not self._paused:
                    force_now = self._force_scan
                    self._force_scan = False

                    if self._force_preview:
                        self._force_preview = False
                        self.recommendation_updated.emit(self.build_preview_payload(include_augments=True))
                    elif vp.is_game_window:
                        self._preview_emitted = False
                        owned_items, is_aug, scan_ms = self._run_live_cycle()
                        if force_now:
                            if vp.match_tier == 3:
                                log_visible_windows()
                            win_tag = (vp.matched_title or vp.matched_exe or "游戏窗口")[:20]
                            prefix = "兜底抓取" if vp.match_tier == 3 else "已吸附"
                            if not owned_items and not is_aug:
                                self.manual_scan_status.emit(
                                    f"{prefix} [{win_tag}] {vp.client_w}×{vp.client_h} · 暂无海克斯/散件",
                                    "#FFD859",
                                )
                            else:
                                self.manual_scan_status.emit(
                                    f"{prefix} [{win_tag}] {vp.client_w}×{vp.client_h} · 完成({int(scan_ms)}ms)",
                                    "#6EF29A",
                                )
                    else:
                        if force_now:
                            wins = log_visible_windows()
                            top_title = next((w["title"] for w in wins if w.get("title")), "无")
                            self.manual_scan_status.emit(
                                f"未找到对局 · 抓到: {top_title[:14]} (见window_debug.log)",
                                "#FF8585",
                            )
                        elif self.preview_on_no_game and not self._preview_emitted:
                            self._preview_emitted = True
                            self.recommendation_updated.emit(self.build_preview_payload(include_augments=False))
            except Exception as exc:
                self.status_message.emit(f"扫描异常: {exc}")
                # 视觉识别异常不能清空右侧 Top 3；立即回退到本地推荐。
                try:
                    self.recommendation_updated.emit(
                        self.build_preview_payload(include_augments=False)
                    )
                except Exception:
                    pass

            steps = max(1, int(round(poll_interval / 0.05)))
            for _ in range(steps):
                if not self._running or self._force_scan or self._force_preview:
                    break
                self.msleep(50)


# ---------------------------------------------------------------------------
# 海克斯卡片正上方贴脸悬浮角标（3 个独立穿透小窗：左/中/右各 1 个）
# ---------------------------------------------------------------------------

class AugmentBadgeOverlay(QWidget):
    """海克斯三选一弹窗时直接显示在左/中/右卡片正上方顶边的独立透明穿透评级角标。"""

    def __init__(self) -> None:
        super().__init__()
        flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.pill = QFrame(self)
        self.pill.setObjectName("AugFloatPill")
        lay = QVBoxLayout(self.pill)
        lay.setContentsMargins(9, 6, 9, 6)
        lay.setSpacing(3)

        self.grade_lbl = QLabel("★ S级 · 必拿")
        self.grade_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.grade_lbl)

        self.name_lbl = QLabel("")
        self.name_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.name_lbl.setStyleSheet("color: #FFFFFF; font-weight: bold;")
        self.name_lbl.setWordWrap(True)
        lay.addWidget(self.name_lbl)

        self.comps_lbl = QLabel("")
        self.comps_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.comps_lbl.setStyleSheet("color: #DCE9FF;")
        self.comps_lbl.setWordWrap(True)
        lay.addWidget(self.comps_lbl)

        root.addWidget(self.pill)
        self._apply_win32_transparent()

    def _apply_win32_transparent(self) -> None:
        if sys.platform != "win32":
            return
        hwnd = int(self.winId())
        if not hwnd:
            return
        user32 = ctypes.windll.user32
        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        ex_style |= WS_EX_LAYERED | WS_EX_TRANSPARENT
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex_style)
        user32.SetWindowPos(
            hwnd,
            0,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        self._apply_win32_transparent()

    def update_data(self, aug: dict[str, Any], ui_scale: float, language: str = "zh") -> int:
        base_fs = max(11, min(16, int(round(8.0 + 4.5 * ui_scale))))
        grade_fs = max(11, min(17, base_fs + 1))
        small_fs = max(9, base_fs - 1)
        badge_w = max(172, min(268, int(round(200.0 * ui_scale))))

        fit_grade = str(aug.get("fit_grade") or "B")
        grade_color = str(aug.get("fit_badge_color") or "#2563EB")
        is_best = bool(aug.get("is_recommended"))
        border_col = "#FFD859" if is_best else grade_color

        grade_titles = I18N[language]["grades"]
        badge_title = grade_titles.get(fit_grade, str(aug.get("fit_badge_text") or "B级 · 常规"))
        avp_val = aug.get("avp")
        if isinstance(avp_val, (int, float)):
            badge_title = f"{badge_title} (AVP {float(avp_val):.2f})"

        self.pill.setStyleSheet(
            f"""
            QFrame#AugFloatPill {{
                background-color: rgba(10, 14, 22, 185);
                border: 2px solid {border_col};
                border-radius: 9px;
            }}
            """
        )

        self.grade_lbl.setText(badge_title)
        self.grade_lbl.setStyleSheet(
            f"background-color: {grade_color}; color: #FFFFFF; border-radius: 5px; "
            f"padding: 2px 7px; font-size: {grade_fs}px; font-weight: bold;"
        )

        self.name_lbl.setText(f"[{aug.get('tier_label', '')}] {aug.get('name_cn', '')}")
        self.name_lbl.setStyleSheet(
            f"color: {'#FFE47A' if is_best else '#FFFFFF'}; font-size: {small_fs}px; font-weight: bold;"
        )

        matched = [str(c) for c in (aug.get("matched_comps") or []) if c]
        comps_text = f"契合阵容: {matched[0]}" if matched else str(aug.get("reason") or "通用适配")
        self.comps_lbl.setText(comps_text)
        self.comps_lbl.setStyleSheet(f"color: #D8E6FA; font-size: {small_fs}px; font-weight: bold;")

        for lbl in (self.grade_lbl, self.name_lbl, self.comps_lbl):
            if lbl.graphicsEffect() is None:
                eff = QGraphicsDropShadowEffect(lbl)
                eff.setBlurRadius(5.0)
                eff.setOffset(1.0, 1.5)
                eff.setColor(QColor(0, 0, 0, 245))
                lbl.setGraphicsEffect(eff)

        self.pill.setFixedWidth(badge_w)
        self.setFixedWidth(badge_w)
        self.adjustSize()
        return badge_w


AugmentFloatingBadge = AugmentBadgeOverlay


class AugmentHighlightOverlay(QWidget):
    """最优海克斯卡片外围的透明穿透金色高亮框。"""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.frame = QFrame(self)
        self.frame.setStyleSheet(
            f"background-color: rgba(0,0,0,0); border: 3px solid {THEME.gold}; "
            "border-radius: 14px;"
        )
        glow = QGraphicsDropShadowEffect(self.frame)
        glow.setBlurRadius(24.0)
        glow.setOffset(0.0, 0.0)
        glow.setColor(QColor(255, 215, 0, 230))
        self.frame.setGraphicsEffect(glow)
        lay.addWidget(self.frame)
        self._apply_win32_transparent()

    def _apply_win32_transparent(self) -> None:
        if sys.platform != "win32":
            return
        hwnd = int(self.winId())
        if not hwnd:
            return
        user32 = ctypes.windll.user32
        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        ex_style |= WS_EX_LAYERED | WS_EX_TRANSPARENT
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex_style)
        user32.SetWindowPos(
            hwnd,
            0,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        self._apply_win32_transparent()

    def move_to_bbox(
        self,
        card_bbox: tuple[int, int, int, int],
        viewport: GameViewport,
        dpr: float,
        screen_left: int,
        screen_top: int,
        screen_width: int,
        screen_height: int,
    ) -> None:
        card_x, card_y, card_width, card_height = card_bbox
        self.setFixedSize(card_width, card_height)
        self.frame.setFixedSize(card_width, card_height)
        bx = int(round((viewport.client_x + card_x) / dpr))
        by = int(round((viewport.client_y + card_y) / dpr))
        bx = max(screen_left + 2, min(bx, screen_left + screen_width - card_width - 2))
        by = max(screen_top + 2, min(by, screen_top + screen_height - card_height - 2))
        self.move(bx, by)


class ShopTargetOverlay(AugmentHighlightOverlay):
    """商店目标英雄卡槽的轻巧穿透金绿高亮框。"""

    def __init__(self) -> None:
        super().__init__()
        self._border_color = ""
        self._shop_glow = QGraphicsDropShadowEffect(self.frame)
        self._shop_glow.setBlurRadius(20.0)
        self._shop_glow.setOffset(0.0, 0.0)
        self.frame.setGraphicsEffect(self._shop_glow)

    def show_at_slot(
        self,
        slot_index: int,
        viewport: GameViewport | None,
        dpr: float = 1.0,
        border_color: str = THEME.green,
    ) -> None:
        if viewport is None:
            self.hide()
            return
        card_x_ratios = (0.298, 0.404, 0.510, 0.616, 0.722)
        dpr = max(1.0, dpr)
        physical_width = max(90, int(round(viewport.viewport_w * 0.106)))
        physical_height = max(110, int(round(viewport.client_h * 0.135)))
        width = max(1, int(round(physical_width / dpr)))
        height = max(1, int(round(physical_height / dpr)))
        card_cx = viewport.left_anchor + viewport.viewport_w * card_x_ratios[slot_index]
        card_y = viewport.client_y + viewport.client_h * 0.825
        bx = int(round(card_cx / dpr - width / 2.0))
        by = int(round(card_y / dpr))
        self.setFixedSize(width, height)
        self.frame.setFixedSize(width, height)
        self._set_border_color(border_color)
        self.move(bx, by)
        self.show()
        self.raise_()

    def _set_border_color(self, color: str) -> None:
        if color == self._border_color:
            return
        self._border_color = color
        self.frame.setStyleSheet(
            f"background-color: rgba(0,0,0,0); border: 2px solid {color}; "
            "border-radius: 10px;"
        )
        glow_color = QColor(color)
        glow_color.setAlpha(230)
        self._shop_glow.setColor(glow_color)


# ---------------------------------------------------------------------------
# 主悬浮窗界面 (固定尺寸防闪烁 + 35% 半透明 + 阵容图鉴侧边抽屉)
# ---------------------------------------------------------------------------

class TFTOverlayWindow(QWidget):
    """《云顶之弈》实时游戏内半透明置顶推荐悬浮窗（含阵容图鉴交互抽屉）。"""

    def __init__(
        self,
        vision: VisionEngine,
        recommender: RecommenderEngine,
        preview_on_no_game: bool = True,
        scan_interval: float = 0.8,
        auto_sync: bool = True,
    ) -> None:
        super().__init__()
        self.vision = vision
        self.recommender = recommender
        self.icon_cache = IconCache(self.recommender.tf_unit_to_api)

        self._click_through = False
        self._dragging = False
        self._drag_offset = QPoint()
        self.user_dragged = False
        self.drawer_open = False

        self._selected_cost_filter: int | None = None
        self._selected_unit_ids: list[str] = []
        self.target_comp_slug: str | None = None
        self._detail_target_btn: QPushButton | None = None
        self._detail_back_btn: QPushButton | None = None
        self._detail_slug: str | None = None
        self._unit_buttons: dict[str, QPushButton] = {}
        self._cost_buttons: dict[int | None, QPushButton] = {}

        self._status_hold_until = 0.0
        self._last_viewport: GameViewport | None = None
        self._ui_scale = 1.0
        self._last_payload: dict[str, Any] | None = None
        self._last_geom: tuple[int, int, int, int] | None = None
        self._sync_worker: SyncWorker | None = None
        self._is_syncing = False
        self._sync_silent = False
        self._riot_key_expired = False
        self._was_in_game = False
        self._in_game_entered_at = 0.0
        self._last_auto_sync_at = 0.0
        self.language = "zh"

        self._completed_by_cn: dict[str, dict[str, Any]] = {}
        self._rebuild_completed_lookup()

        self._aug_floating_badges: list[AugmentBadgeOverlay] = [
            AugmentBadgeOverlay() for _ in range(3)
        ]
        self._augment_highlight = AugmentHighlightOverlay()
        self._shop_target_overlays: list[ShopTargetOverlay] = [
            ShopTargetOverlay() for _ in range(5)
        ]
        self._augment_active_streak = 0
        self._last_augment_frame_id: int | None = None

        self._setup_window_flags()
        self._build_ui()
        self._apply_theme(scale=1.0)
        self._load_ui_config()
        self.recommender.set_language(self.language)
        self._apply_language()

        self.worker = VisionWorker(
            vision=self.vision,
            recommender=self.recommender,
            interval_sec=scan_interval,
            preview_on_no_game=preview_on_no_game,
        )
        self.worker.viewport_updated.connect(self._on_viewport_updated)
        self.worker.recommendation_updated.connect(self._on_recommendation_updated)
        self.worker.status_message.connect(self._on_status_message)
        self.worker.manual_scan_status.connect(self._on_manual_scan_status)
        self.worker.start()

        self._refresh_target_comp_bar()
        if self._detail_target_btn is not None:
            key = "current_target" if self._detail_target_btn.text().startswith(("✓", "✓")) else "set_target"
            self._detail_target_btn.setText(I18N[self.language][key])

        vp = self.vision.get_game_viewport()
        self._on_viewport_updated(vp)
        # 无论是否启用无游戏预览，启动后先渲染一次本地 Top 3，避免视觉线程启动前空白。
        self._on_recommendation_updated(self.worker.build_preview_payload(include_augments=False))

        # 全自动后台无感同步：启动后静默更新 1 次 + 每 30 分钟定时静默轮询
        self._auto_sync_timer = QTimer(self)
        self._auto_sync_timer.setInterval(30 * 60 * 1000)
        self._auto_sync_timer.timeout.connect(lambda: self.trigger_data_sync(silent=True))
        if auto_sync and os.environ.get("QT_QPA_PLATFORM") != "offscreen":
            self._auto_sync_timer.start()
            QTimer.singleShot(1500, lambda: self.trigger_data_sync(silent=True))

    def _rebuild_completed_lookup(self) -> None:
        self._completed_by_cn = {
            info.get("name_cn", ""): info
            for info in self.recommender.completed_items.values()
            if info.get("name_cn")
        }

    def _setup_window_flags(self) -> None:
        flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setMinimumSize(180, 200)
        self.setMaximumSize(16777215, 16777215)
        if APP_ICON_PATH.exists():
            self.setWindowIcon(QIcon(str(APP_ICON_PATH)))

    def _apply_win32_click_through(self, enabled: bool) -> None:
        if sys.platform != "win32":
            return
        hwnd = int(self.winId())
        if not hwnd:
            return
        user32 = ctypes.windll.user32
        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        ex_style |= WS_EX_LAYERED
        if enabled:
            ex_style |= WS_EX_TRANSPARENT
        else:
            ex_style &= ~WS_EX_TRANSPARENT
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex_style)
        user32.SetWindowPos(
            hwnd,
            0,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        self._apply_win32_click_through(self._click_through)

    def _load_ui_config(self) -> None:
        if not UI_CONFIG_PATH.exists():
            return
        try:
            cfg = json.loads(UI_CONFIG_PATH.read_text(encoding="utf-8"))
            if cfg.get("language") in ("zh", "en"):
                self.language = cfg["language"]
            if cfg.get("user_dragged") and isinstance(cfg.get("x"), int) and isinstance(cfg.get("y"), int):
                self.user_dragged = True
                self.move(cfg["x"], cfg["y"])
        except Exception:
            pass

    def _save_ui_config(self) -> None:
        try:
            UI_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "user_dragged": self.user_dragged,
                "x": self.x(),
                "y": self.y(),
                "language": self.language,
            }
            UI_CONFIG_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _toggle_language(self) -> None:
        self.language = "en" if self.language == "zh" else "zh"
        self.recommender.set_language(self.language)
        self._apply_language()
        self._save_ui_config()

    def _apply_language(self) -> None:
        labels = I18N[self.language]
        self.btn_language.setText(labels["language"])
        self.btn_sync.setText(labels["sync"])
        self.btn_compendium.setText(labels["compendium"])
        self.comps_header.setText(labels["top3"])
        self.target_comp_clear_btn.setText(labels["clear"])
        if self._detail_back_btn is not None:
            self._detail_back_btn.setText(labels["back"])
        if self._detail_target_btn is not None:
            self._detail_target_btn.setText(
                labels["current_target"]
                if self._detail_slug == self.target_comp_slug
                else labels["set_target"]
            )
        if (
            self._last_viewport is None
            or not self._last_viewport.is_game_window
        ):
            self.status_badge.setText(labels["no_game_preview"])
        self._refresh_target_comp_bar()
        if self._last_payload:
            self._render_payload(self._last_payload)
        self._refresh_drawer_units()
        self._refresh_drawer_comps()

    # -----------------------------------------------------------------------
    # UI 构建：左侧主 HUD 面板 + 右侧可扩展【阵容图鉴】抽屉
    # -----------------------------------------------------------------------

    def _build_ui(self) -> None:
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(6)
        outer.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)

        # === 1. 主 HUD 面板 ===
        self.container = QFrame(self)
        self.container.setObjectName("MainContainer")
        outer.addWidget(self.container)

        self.main_layout = QVBoxLayout(self.container)
        self.main_layout.setContentsMargins(10, 8, 10, 10)
        self.main_layout.setSpacing(6)

        # 第 1 行：窗口吸附状态
        status_row = QHBoxLayout()
        status_row.setSpacing(6)

        self.status_badge = QLabel(I18N[self.language]["no_game_preview"])
        self.status_badge.setObjectName("StatusBadge")
        self.status_badge.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        status_row.addWidget(self.status_badge, 1)

        self.main_layout.addLayout(status_row)

        self.target_comp_bar = QFrame(self.container)
        self.target_comp_bar.setObjectName("SubPanel")
        target_bar_lay = QHBoxLayout(self.target_comp_bar)
        target_bar_lay.setContentsMargins(7, 4, 7, 4)
        target_bar_lay.setSpacing(5)
        self.target_comp_lbl = QLabel("")
        self.target_comp_lbl.setObjectName("SubText")
        target_bar_lay.addWidget(self.target_comp_lbl, 1)
        self.target_comp_clear_btn = QPushButton("清除")
        self.target_comp_clear_btn.setObjectName("MiniBtn")
        self.target_comp_clear_btn.clicked.connect(self._clear_target_comp)
        target_bar_lay.addWidget(self.target_comp_clear_btn)
        self.target_comp_bar.setVisible(False)
        self.main_layout.addWidget(self.target_comp_bar)

        # 第 2 行：操作按钮行（含【阵容图鉴】按钮）
        action_row = QHBoxLayout()
        action_row.setSpacing(4)

        self.btn_sync = QPushButton("更新")
        self.btn_sync.setObjectName("SyncBtn")
        self.btn_sync.setToolTip("后台同步 TFTable / CDragon 最新数据、海克斯与英雄头像")
        self.btn_sync.clicked.connect(self.trigger_data_sync)
        action_row.addWidget(self.btn_sync)

        self.btn_compendium = QPushButton("阵容图鉴")
        self.btn_compendium.setObjectName("DrawerBtn")
        self.btn_compendium.setToolTip(
            "展开/收起【阵容图鉴与棋子筛选】面板 (Ctrl+Shift+G)"
        )
        self.btn_compendium.clicked.connect(self.toggle_compendium_drawer)
        action_row.addWidget(self.btn_compendium)

        self.btn_language = QPushButton(I18N[self.language]["language"])
        self.btn_language.setObjectName("MiniBtn")
        self.btn_language.clicked.connect(self._toggle_language)
        action_row.addWidget(self.btn_language)

        action_row.addStretch(1)
        self.main_layout.addLayout(action_row)

        # 最契合阵容推荐
        self.hud_scroll = QScrollArea(self.container)
        self.hud_scroll.setObjectName("TransparentScroll")
        self.hud_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.hud_scroll.setWidgetResizable(True)
        self.hud_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.hud_scroll.viewport().setAutoFillBackground(False)

        self.hud_scroll_content = QWidget()
        self.hud_scroll_content.setObjectName("ScrollContent")
        self.hud_scroll_layout = QVBoxLayout(self.hud_scroll_content)
        self.hud_scroll_layout.setContentsMargins(0, 0, 2, 0)
        self.hud_scroll_layout.setSpacing(5)

        self.comps_header = QLabel("Top 3 契合阵容")
        self.comps_header.setObjectName("SectionTitle")
        self.hud_scroll_layout.addWidget(self.comps_header)

        self.comps_container = QVBoxLayout()
        self.comps_container.setSpacing(5)
        self.hud_scroll_layout.addLayout(self.comps_container)
        self.hud_scroll_layout.addStretch(1)

        self.hud_scroll.setWidget(self.hud_scroll_content)
        self.main_layout.addWidget(self.hud_scroll, 1)

        # === 2. 右侧扩展抽屉：【阵容图鉴与棋子筛选】 ===
        self.drawer_panel = QFrame(self)
        self.drawer_panel.setObjectName("DrawerPanel")
        self.drawer_panel.setVisible(False)
        outer.addWidget(self.drawer_panel)

        self.drawer_layout = QVBoxLayout(self.drawer_panel)
        self.drawer_layout.setContentsMargins(10, 8, 10, 10)
        self.drawer_layout.setSpacing(6)
        self._build_drawer_ui()

        self._refresh_text_shadows()

    def _build_drawer_ui(self) -> None:
        # 抽屉顶栏
        hdr = QHBoxLayout()
        hdr.setSpacing(6)
        self.drawer_title = QLabel("📖 阵容图鉴 · 按棋子筛选")
        self.drawer_title.setObjectName("SectionTitle")
        hdr.addWidget(self.drawer_title, 1)

        self.selected_units_lbl = QLabel("已选 0/3")
        self.selected_units_lbl.setObjectName("HintLabel")
        hdr.addWidget(self.selected_units_lbl)

        self.btn_clear_units = QPushButton("清空")
        self.btn_clear_units.setObjectName("MiniBtn")
        self.btn_clear_units.clicked.connect(self._clear_selected_units)
        hdr.addWidget(self.btn_clear_units)

        self.btn_close_drawer = QPushButton("✕")
        self.btn_close_drawer.setObjectName("MiniBtn")
        self.btn_close_drawer.clicked.connect(self.toggle_compendium_drawer)
        hdr.addWidget(self.btn_close_drawer)
        self.drawer_layout.addLayout(hdr)

        # 1~5 费筛选按钮行
        cost_row = QHBoxLayout()
        cost_row.setSpacing(4)
        for cost_val, label in ((None, "全部"), (1, "1费"), (2, "2费"), (3, "3费"), (4, "4费"), (5, "5费")):
            btn = QPushButton(label)
            btn.setObjectName("MiniBtn")
            btn.setCheckable(True)
            btn.setChecked(cost_val is None)
            btn.clicked.connect(lambda _chk, c=cost_val: self._on_cost_filter_clicked(c))
            self._cost_buttons[cost_val] = btn
            cost_row.addWidget(btn)
        cost_row.addStretch(1)
        self.drawer_layout.addLayout(cost_row)

        # 英雄头像选择网格（固定高度滚动区）
        self.units_scroll = QScrollArea(self.drawer_panel)
        self.units_scroll.setObjectName("TransparentScroll")
        self.units_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.units_scroll.setWidgetResizable(True)
        self.units_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.units_scroll.viewport().setAutoFillBackground(False)
        self.units_scroll.setFixedHeight(165)

        self.units_grid_widget = QWidget()
        self.units_grid_widget.setObjectName("ScrollContent")
        self.units_grid = QGridLayout(self.units_grid_widget)
        self.units_grid.setContentsMargins(2, 2, 2, 2)
        self.units_grid.setSpacing(4)
        self.units_scroll.setWidget(self.units_grid_widget)
        self.drawer_layout.addWidget(self.units_scroll)

        # 下方堆栈视图：Page 0 = 匹配阵容列表，Page 1 = 阵容攻略详情页
        self.drawer_stack = QStackedWidget(self.drawer_panel)
        self.drawer_layout.addWidget(self.drawer_stack, 1)

        # Page 0: 阵容列表
        self.comp_list_scroll = QScrollArea()
        self.comp_list_scroll.setObjectName("TransparentScroll")
        self.comp_list_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.comp_list_scroll.setWidgetResizable(True)
        self.comp_list_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.comp_list_scroll.viewport().setAutoFillBackground(False)

        self.comp_list_widget = QWidget()
        self.comp_list_widget.setObjectName("ScrollContent")
        self.comp_list_layout = QVBoxLayout(self.comp_list_widget)
        self.comp_list_layout.setContentsMargins(0, 0, 2, 0)
        self.comp_list_layout.setSpacing(5)
        self.comp_list_scroll.setWidget(self.comp_list_widget)
        self.drawer_stack.addWidget(self.comp_list_scroll)

        # Page 1: 阵容详情页
        self.comp_detail_scroll = QScrollArea()
        self.comp_detail_scroll.setObjectName("TransparentScroll")
        self.comp_detail_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.comp_detail_scroll.setWidgetResizable(True)
        self.comp_detail_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.comp_detail_scroll.viewport().setAutoFillBackground(False)

        self.comp_detail_widget = QWidget()
        self.comp_detail_widget.setObjectName("ScrollContent")
        self.comp_detail_layout = QVBoxLayout(self.comp_detail_widget)
        self.comp_detail_layout.setContentsMargins(0, 0, 2, 0)
        self.comp_detail_layout.setSpacing(6)
        self.comp_detail_scroll.setWidget(self.comp_detail_widget)
        self.drawer_stack.addWidget(self.comp_detail_scroll)

    @staticmethod
    def _attach_text_shadow(widget: QWidget, blur: float = 4.5) -> None:
        if widget.graphicsEffect() is None:
            effect = QGraphicsDropShadowEffect(widget)
            effect.setBlurRadius(blur)
            effect.setOffset(1.0, 1.0)
            effect.setColor(QColor(0, 0, 0, 245))
            widget.setGraphicsEffect(effect)

    def _refresh_text_shadows(self) -> None:
        for container in (self.container, self.drawer_panel):
            for w in container.findChildren((QLabel, QPushButton)):
                self._attach_text_shadow(w)

    def _apply_theme(self, scale: float) -> None:
        """35% 清晰半透明暗色毛玻璃样式 + 白色高对比度文字。"""
        base_fs = max(10, min(16, int(round(7.0 + 4.5 * scale))))
        small_fs = max(9, base_fs - 1)
        title_fs = base_fs + 1
        pad = max(6, int(round(9 * scale)))
        gap = max(3, int(round(5 * scale)))

        self.main_layout.setContentsMargins(pad, max(5, pad - 2), pad, pad)
        self.main_layout.setSpacing(gap)
        self.comps_container.setSpacing(max(3, gap - 1))

        app_font = QFont("Microsoft YaHei UI")
        app_font.setPixelSize(base_fs)
        self.setFont(app_font)

        border_col = "rgba(110, 175, 255, 115)" if self._click_through else "rgba(255, 195, 70, 200)"
        self.setStyleSheet(
            f"""
            QFrame#MainContainer, QFrame#DrawerPanel {{
                background-color: rgba(12, 16, 24, 95);
                border: 1px solid {border_col};
                border-radius: 10px;
            }}
            QFrame#SubPanel, QFrame#CompCard, QFrame#CompDetailCard {{
                background-color: rgba(18, 24, 34, 115);
                border: 1px solid rgba(110, 145, 200, 95);
                border-radius: 7px;
            }}
            QFrame#AugmentPanel {{
                background-color: rgba(18, 24, 34, 115);
                border: 1px solid rgba(245, 190, 65, 185);
                border-radius: 8px;
            }}
            QScrollArea#TransparentScroll, QWidget#ScrollContent {{
                background: transparent;
                border: none;
            }}
            QScrollBar:vertical {{
                background: rgba(0, 0, 0, 35);
                width: 5px;
                border-radius: 2px;
            }}
            QScrollBar::handle:vertical {{
                background: rgba(140, 175, 230, 120);
                border-radius: 2px;
            }}
            QLabel {{
                color: #F4F8FF;
                font-size: {base_fs}px;
                background: transparent;
            }}
            QLabel#SectionTitle {{
                color: #93CAFF;
                font-size: {title_fs}px;
                font-weight: bold;
            }}
            QLabel#StatusBadge {{
                color: #7CF29C;
                font-size: {small_fs}px;
                font-weight: bold;
            }}
            QLabel#LockBadge {{
                color: #E2ECFF;
                font-size: {small_fs}px;
            }}
            QLabel#HintLabel {{
                color: #C4D4EA;
                font-size: {small_fs}px;
            }}
            QLabel#SubText {{
                color: #E3ECF8;
                font-size: {small_fs}px;
            }}
            QPushButton#MiniBtn {{
                background-color: rgba(24, 34, 52, 130);
                color: #F2F7FF;
                border: 1px solid rgba(145, 180, 230, 120);
                border-radius: 4px;
                padding: 2px 6px;
                font-size: {small_fs}px;
            }}
            QPushButton#MiniBtn:hover, QPushButton#MiniBtn:checked {{
                background-color: rgba(65, 110, 180, 180);
                border-color: #8FC4FF;
            }}
            QPushButton#SyncBtn {{
                background-color: rgba(22, 68, 56, 145);
                color: #B9FFD9;
                border: 1px solid rgba(95, 215, 155, 140);
                border-radius: 4px;
                padding: 2px 6px;
                font-size: {small_fs}px;
                font-weight: bold;
            }}
            QPushButton#SyncBtn:hover {{
                background-color: rgba(38, 105, 86, 190);
            }}
            QPushButton#SyncBtn:disabled {{
                background-color: rgba(35, 42, 55, 110);
                color: #8FA0B5;
            }}
            QPushButton#DrawerBtn {{
                background-color: rgba(85, 62, 18, 165);
                color: #FFE494;
                border: 1px solid rgba(245, 195, 70, 175);
                border-radius: 4px;
                padding: 2px 7px;
                font-size: {small_fs}px;
                font-weight: bold;
            }}
            QPushButton#DrawerBtn:hover {{
                background-color: rgba(125, 92, 26, 210);
            }}
            """
        )

    # -----------------------------------------------------------------------
    # 固定尺寸定位（仅在缩放/抽屉开关/归位时调整几何，后台扫描不改动尺寸以杜绝闪烁）
    # -----------------------------------------------------------------------

    @staticmethod
    def _find_screen_for_physical_point(px: int, py: int):
        screens = QApplication.screens()
        if not screens:
            return None
        for scr in screens:
            dpr = scr.devicePixelRatio() or 1.0
            g = scr.geometry()
            sx1, sy1 = g.x() * dpr, g.y() * dpr
            sx2, sy2 = sx1 + g.width() * dpr, sy1 + g.height() * dpr
            if sx1 <= px <= sx2 and sy1 <= py <= sy2:
                return scr
        return QApplication.primaryScreen()

    def _reposition_to_viewport(self, vp: GameViewport, force_apply: bool = False) -> None:
        cx = vp.client_x + vp.client_w // 2
        cy = vp.client_y + vp.client_h // 2
        screen = self._find_screen_for_physical_point(cx, cy)
        dpr = (screen.devicePixelRatio() if screen else 1.0) or 1.0
        scr_geo = screen.geometry() if screen else None
        scr_left = scr_geo.x() if scr_geo else 0
        scr_top = scr_geo.y() if scr_geo else 0
        scr_w = scr_geo.width() if scr_geo else max(1, int(round(vp.client_w / dpr)))
        scr_h = scr_geo.height() if scr_geo else max(1, int(round(vp.client_h / dpr)))

        # 固定主面板和抽屉尺寸：2K (scale=1.333) 下约 370x740
        ui_scale = max(0.65, min(1.60, vp.scale))
        if abs(ui_scale - self._ui_scale) >= 0.06:
            self._ui_scale = ui_scale
            self._apply_theme(ui_scale)
            if self._last_payload:
                self._render_payload(self._last_payload)
            if self.drawer_open:
                self._refresh_drawer_units()
                self._refresh_drawer_comps()

        main_w = max(230, min(scr_w - 24, int(round(278.0 * self._ui_scale))))
        fixed_h = max(360, min(scr_h - 32, int(round(555.0 * self._ui_scale))))
        drawer_w = max(250, min(scr_w - main_w - 24, int(round(276.0 * self._ui_scale)))) if self.drawer_open else 0
        total_w = main_w + (drawer_w + 6 if self.drawer_open else 0)

        self.container.setFixedSize(main_w, fixed_h)
        if self.drawer_open:
            self.drawer_panel.setFixedSize(drawer_w, fixed_h)
            self.units_scroll.setFixedHeight(max(115, int(round(135 * self._ui_scale))))

        if self.user_dragged and not force_apply:
            # 仅保持最新缩放宽高，不改动用户手动拖放的坐标
            logical_x = self.x()
            logical_y = self.y()
        elif self.user_dragged and force_apply:
            logical_x = self.x()
            logical_y = self.y()
        else:
            mon_left = int(round(scr_left * dpr))
            mon_w = int(round(scr_w * dpr))
            space_right = (mon_left + mon_w) - (vp.client_x + vp.client_w)
            desired_outside_w = int(round(total_w * dpr))

            if vp.is_game_window and space_right >= desired_outside_w + 16 and not self.drawer_open:
                target_phys_x = vp.client_x + vp.client_w + 6
                target_phys_y = vp.client_y + 8
            else:
                # 默认位置向左偏移 260px 避开右侧玩家血量栏
                logical_client_w = vp.client_w / dpr
                right_offset = 260.0 if logical_client_w >= 1100.0 else min(260.0, logical_client_w * 0.20)
                target_phys_x = vp.client_x + vp.client_w - int(round((total_w + right_offset) * dpr))
                target_phys_y = vp.client_y + int(round(12 * dpr))

            logical_x = int(round(target_phys_x / dpr))
            logical_y = int(round(target_phys_y / dpr))

        min_x = scr_left + 8
        max_x = max(min_x, scr_left + scr_w - total_w - 16)
        logical_x = max(min_x, min(logical_x, max_x))

        min_y = scr_top + 8
        max_y = max(min_y, scr_top + scr_h - fixed_h - 16)
        logical_y = max(min_y, min(logical_y, max_y))

        new_geom = (logical_x, logical_y, total_w, fixed_h)
        if new_geom != self._last_geom:
            self._last_geom = new_geom
            self.setGeometry(logical_x, logical_y, total_w, fixed_h)

        if self._last_payload and self._last_payload.get("is_augment_screen"):
            self._update_floating_augment_badges(self._last_payload)

    # -----------------------------------------------------------------------
    # 主面板渲染（仅替换内部内容，不触发顶层窗口尺寸变化）
    # -----------------------------------------------------------------------

    @staticmethod
    def _clear_layout(layout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
            elif item.layout() is not None:
                TFTOverlayWindow._clear_layout(item.layout())

    def _set_status_color(self, color: str) -> None:
        small_fs = max(9, max(10, min(16, int(round(7.0 + 4.5 * self._ui_scale)))) - 1)
        self.status_badge.setStyleSheet(f"color: {color}; font-size: {small_fs}px; font-weight: bold;")

    def _on_viewport_updated(self, vp: GameViewport) -> None:
        self._last_viewport = vp
        now = time.monotonic()

        # 检测对局结束（从“已吸附对局”持续 >=20s 后退回大厅），自动静默触发一次更新
        if vp.is_game_window:
            if not self._was_in_game:
                self._was_in_game = True
                self._in_game_entered_at = now
        elif self._was_in_game:
            played_sec = now - self._in_game_entered_at
            self._was_in_game = False
            if played_sec >= 20.0 and (now - self._last_auto_sync_at) >= 60.0:
                if os.environ.get("QT_QPA_PLATFORM") != "offscreen":
                    self.trigger_data_sync(silent=True)

        if not (self._is_syncing and not self._sync_silent) and now >= self._status_hold_until:
            if self._riot_key_expired:
                if vp.is_game_window:
                    self.status_badge.setText(f"● 已吸附 {vp.client_w}×{vp.client_h} · Key过期(已切TFTable)")
                else:
                    self.status_badge.setText("Riot Key已过期(已自动切至TFTable实时库)")
                self._set_status_color("#FFD859")
            elif vp.is_game_window:
                win_tag = (vp.matched_title or vp.matched_exe or "").strip()[:22]
                prefix = "● 兜底" if vp.match_tier == 3 else "● 已吸附"
                suffix = f" | {win_tag}" if win_tag else ""
                self.status_badge.setText(f"{prefix} {vp.client_w}×{vp.client_h}{suffix}")
                self._set_status_color("#FFD859" if vp.match_tier == 3 else "#6EF29A")
            else:
                self.status_badge.setText(I18N[self.language]["no_game_preview"])
                self._set_status_color("#FFC46B")
        self._reposition_to_viewport(vp)

    def _on_manual_scan_status(self, msg: str, color: str) -> None:
        self._status_hold_until = time.monotonic() + 4.0
        self.status_badge.setText(msg)
        self._set_status_color(color)

    def _on_status_message(self, msg: str) -> None:
        self._status_hold_until = time.monotonic() + 3.0
        self.status_badge.setText(f"! {msg[:26]}")
        self._set_status_color("#FF8585")

    def _on_recommendation_updated(self, payload: dict[str, Any]) -> None:
        if not payload.get("top_compositions"):
            payload = self.worker.build_preview_payload(include_augments=False)
        self._last_payload = payload
        # 严格不在后台推荐刷新时调整外层窗口 setGeometry，杜绝闪烁
        self._render_payload(payload)

    def _render_payload(self, payload: dict[str, Any]) -> None:
        s = self._ui_scale
        base_fs = max(10, min(16, int(round(7.0 + 4.5 * s))))
        small_fs = max(9, base_fs - 1)
        mini_icon_sz = max(13, int(round(16 * s)))

        # --- 2) Top 3 推荐阵容卡片 ---
        self._clear_layout(self.comps_container)
        top_comps: list[dict[str, Any]] = list(payload.get("top_compositions") or [])
        for idx, comp in enumerate(top_comps[:3], start=1):
            card = QFrame(self.hud_scroll_content)
            card.setObjectName("CompCard")
            card_lay = QVBoxLayout(card)
            card_lay.setContentsMargins(7, 5, 7, 5)
            card_lay.setSpacing(3)

            head_row = QHBoxLayout()
            head_row.setSpacing(5)
            name_lbl = QLabel(f"<b>#{idx} {comp.get('name_cn', '')}</b>")
            name_lbl.setTextFormat(Qt.TextFormat.RichText)
            head_row.addWidget(name_lbl, 1)

            avp = comp.get("avp")
            avp_str = f"AVP {avp:.2f}" if isinstance(avp, (int, float)) else "AVP -"
            avp_bg = "#1F6E43" if (avp is not None and avp <= 3.85) else ("#2A528A" if (avp is not None and avp <= 4.30) else "#4B5266")
            avp_badge = QLabel(avp_str)
            avp_badge.setStyleSheet(
                f"background-color: {avp_bg}; color: #FFFFFF; border-radius: 4px; "
                f"padding: 1px 5px; font-size: {small_fs}px; font-weight: bold;"
            )
            head_row.addWidget(avp_badge)
            card_lay.addLayout(head_row)

            units = comp.get("core_units_cn") or []
            units_lbl = QLabel(f"弈子: {' / '.join(units[:5])}")
            units_lbl.setObjectName("SubText")
            units_lbl.setWordWrap(True)
            card_lay.addWidget(units_lbl)

            unit_ids = list(comp.get("core_units_ids") or [])
            if unit_ids:
                avatar_row = QHBoxLayout()
                avatar_row.setSpacing(3)
                for uid in unit_ids[:5]:
                    uinfo = self.recommender.get_unit_info(uid)
                    avatar = QLabel()
                    avatar.setPixmap(
                        self.icon_cache.get_unit_pixmap(
                            uid,
                            mini_icon_sz,
                            cost=int(uinfo.get("cost") or 1),
                        )
                    )
                    avatar.setToolTip(uinfo.get("name_cn", uid))
                    avatar_row.addWidget(avatar)
                avatar_row.addStretch(1)
                card_lay.addLayout(avatar_row)

            carries_prev = list(comp.get("carries_preview") or [])
            for carry_idx, carry in enumerate(carries_prev[:2]):
                carry_row = QHBoxLayout()
                carry_row.setSpacing(3)
                role_name = str(carry.get("role_label") or ("主C" if carry_idx == 0 else "主坦"))
                c_lbl = QLabel(f"{role_name} {carry['unit_name_cn']}:")
                c_lbl.setStyleSheet(f"color: #FFD859; font-size: {max(8, small_fs - 1)}px; font-weight: bold;")
                carry_row.addWidget(c_lbl)
                for it_p in (carry.get("items") or [])[:3]:
                    ic = QLabel()
                    ic.setPixmap(self.icon_cache.get_completed_item_pixmap(it_p["id"], mini_icon_sz))
                    ic.setToolTip(it_p["name_cn"])
                    carry_row.addWidget(ic)
                carry_row.addStretch(1)
                card_lay.addLayout(carry_row)

            pos_btn = QPushButton(I18N[self.language]["board"])
            pos_btn.setObjectName("MiniBtn")
            pos_btn.clicked.connect(lambda _chk, sl=comp["slug"]: self._open_comp_from_hud(sl))
            card_lay.addWidget(pos_btn)

            self.comps_container.addWidget(card)

        self._refresh_text_shadows()
        self._update_floating_augment_badges(payload)
        self._show_shop_target_highlights(payload)

    def _hide_floating_augment_badges(self) -> None:
        for badge in self._aug_floating_badges:
            if badge.isVisible():
                badge.hide()
        if self._augment_highlight.isVisible():
            self._augment_highlight.hide()

    def _update_floating_augment_badges(
        self,
        payload: dict[str, Any],
    ) -> None:
        vp = self._last_viewport or self.vision.get_game_viewport()
        if not VisionEngine._is_valid_game_viewport(vp):
            self._augment_active_streak = 0
            self._last_augment_frame_id = None
            self._hide_floating_augment_badges()
            self._hide_shop_target_highlights()
            return
        is_aug_screen = bool(payload.get("is_augment_screen", False))
        aug_recs: list[dict[str, Any]] = list(payload.get("augment_recommendations") or [])
        frame_id = payload.get("scan_frame_id")
        self._augment_active_streak, self._last_augment_frame_id = (
            _advance_augment_confirmation(
                self._augment_active_streak,
                self._last_augment_frame_id,
                is_aug_screen,
                frame_id if isinstance(frame_id, int) else None,
            )
        )
        if (
            not self.isVisible()
            or self._augment_active_streak < 3
            or not aug_recs
        ):
            self._hide_floating_augment_badges()
            return

        cx = vp.client_x + vp.client_w // 2
        cy = vp.client_y + vp.client_h // 2
        screen = self._find_screen_for_physical_point(cx, cy)
        dpr = (screen.devicePixelRatio() if screen else 1.0) or 1.0
        scr_geo = screen.geometry() if screen else None
        scr_left = scr_geo.x() if scr_geo else 0
        scr_top = scr_geo.y() if scr_geo else 0
        scr_w = scr_geo.width() if scr_geo else max(1, int(round(vp.client_w / dpr)))
        scr_h = scr_geo.height() if scr_geo else max(1, int(round(vp.client_h / dpr)))

        slot_map: dict[int, dict[str, Any]] = {}
        best_rec: dict[str, Any] | None = None
        for idx, rec in enumerate(aug_recs):
            slot_val = rec.get("slot_index", idx)
            if isinstance(slot_val, int) and 0 <= slot_val < 3 and slot_val not in slot_map:
                slot_map[slot_val] = rec
            if bool(rec.get("is_recommended")) and best_rec is None:
                best_rec = rec

        for slot_idx, badge in enumerate(self._aug_floating_badges):
            rec = slot_map.get(slot_idx)
            if rec is None:
                badge.hide()
                continue

            badge_w = badge.update_data(rec, self._ui_scale, self.language)
            badge_h = max(44, badge.height())
            card_bbox = rec.get("card_bbox")
            if not (
                isinstance(card_bbox, (tuple, list))
                and len(card_bbox) == 4
                and all(isinstance(v, (int, float)) for v in card_bbox)
            ):
                badge.hide()
                continue
            card_x, card_y, card_w, card_h = (int(v) for v in card_bbox)
            phys_cx = vp.client_x + card_x + card_w / 2.0
            phys_top = vp.client_y + card_y
            bx = int(round(phys_cx / dpr)) - badge_w // 2
            by = int(round(phys_top / dpr)) - badge_h - 4

            bx = max(scr_left + 4, min(bx, scr_left + scr_w - badge_w - 4))
            by = max(scr_top + 4, min(by, scr_top + scr_h - badge_h - 4))

            if badge.x() != bx or badge.y() != by:
                badge.move(bx, by)
            if not badge.isVisible():
                badge.show()
            badge.raise_()

        if best_rec is None:
            self._augment_highlight.hide()
            return
        best_slot = best_rec.get("slot_index")
        if not isinstance(best_slot, int) or not 0 <= best_slot < 3:
            self._augment_highlight.hide()
            return
        card_bbox = best_rec.get("card_bbox")
        if not (
            isinstance(card_bbox, (tuple, list))
            and len(card_bbox) == 4
            and all(isinstance(v, (int, float)) for v in card_bbox)
        ):
            self._augment_highlight.hide()
            return
        self._augment_highlight.move_to_bbox(
            tuple(int(v) for v in card_bbox),
            vp,
            dpr,
            scr_left,
            scr_top,
            scr_w,
            scr_h,
        )
        if not self._augment_highlight.isVisible():
            self._augment_highlight.show()
        self._augment_highlight.raise_()

    def _recompute_target_comp(self) -> None:
        prev = self._last_payload or {}
        owned_items = list(prev.get("owned_components") or [])
        rec = self.recommender.recommend(
            owned_components=owned_items,
            target_comp_slug=self.target_comp_slug,
            top_k=3,
        )
        rec["is_preview"] = bool(prev.get("is_preview", False))
        rec["is_augment_screen"] = bool(prev.get("is_augment_screen", False))
        rec["scan_frame_id"] = prev.get("scan_frame_id")
        rec["owned_components"] = owned_items
        self._on_recommendation_updated(rec)

    def _open_comp_from_hud(self, slug: str) -> None:
        if not self.drawer_open:
            self.toggle_compendium_drawer()
        self._open_comp_detail(slug)

    # -----------------------------------------------------------------------
    # 【阵容图鉴与棋子筛选】侧边抽屉逻辑
    # -----------------------------------------------------------------------

    def toggle_compendium_drawer(self) -> None:
        self.drawer_open = not self.drawer_open
        self.drawer_panel.setVisible(self.drawer_open)
        if self.drawer_open:
            self._refresh_drawer_units()
            self._refresh_drawer_comps()
            self.drawer_stack.setCurrentIndex(0)
        else:
            self._clear_layout(self.units_grid)
            self._clear_layout(self.comp_list_layout)
            self._clear_layout(self.comp_detail_layout)
            self._detail_back_btn = None
            self._detail_target_btn = None
            self._detail_slug = None
            trim_working_set()
        if self._last_viewport:
            self._reposition_to_viewport(self._last_viewport, force_apply=True)

    def _on_cost_filter_clicked(self, cost_val: int | None) -> None:
        self._selected_cost_filter = cost_val
        for c, btn in self._cost_buttons.items():
            btn.setChecked(c == cost_val)
        self._refresh_drawer_units()

    def _clear_selected_units(self) -> None:
        self._selected_unit_ids.clear()
        self.selected_units_lbl.setText("已选 0/3")
        self._refresh_drawer_units()
        self._refresh_drawer_comps()
        self.drawer_stack.setCurrentIndex(0)

    def _set_target_comp(self, slug: str) -> None:
        self.target_comp_slug = slug
        self.worker.set_target_comp_slug(slug)
        self._refresh_target_comp_bar()
        self._refresh_drawer_comps()
        if self._detail_target_btn is not None:
            self._detail_target_btn.setText(
                I18N[self.language]["current_target"]
                if self._detail_slug == self.target_comp_slug
                else I18N[self.language]["set_target"]
            )
        self._recompute_target_comp()

    def _show_shop_target_highlights(self, payload: dict[str, Any]) -> None:
        """商店目标英雄按需高亮；当前未配置则全部隐藏。"""
        if (
            not self.target_comp_slug
            or not self._last_viewport
            or not VisionEngine._is_valid_game_viewport(self._last_viewport)
        ):
            self._hide_shop_target_highlights()
            return
        slots = list(payload.get("shop_slots") or [])
        target_ids = {
            str(uid)
            for uid in (
                next(
                    (
                        c
                        for c in self.recommender.compositions
                        if c.get("slug") == self.target_comp_slug
                    ),
                    {},
                ).get("units")
                or []
            )
        }
        slot_colors = _shop_slot_highlight_colors(
            slots,
            target_ids,
            self.worker.core_carry_ids,
        )
        viewport = self._last_viewport
        cx = viewport.client_x + viewport.client_w // 2
        cy = viewport.client_y + viewport.client_h // 2
        screen = self._find_screen_for_physical_point(cx, cy)
        dpr = (screen.devicePixelRatio() if screen else 1.0) or 1.0
        for idx, overlay in enumerate(self._shop_target_overlays):
            color = slot_colors.get(idx)
            if color:
                overlay.show_at_slot(idx, viewport, dpr, color)
            else:
                overlay.hide()

    def _hide_shop_target_highlights(self) -> None:
        for overlay in self._shop_target_overlays:
            overlay.hide()

    def _clear_target_comp(self) -> None:
        self.target_comp_slug = None
        self.worker.set_target_comp_slug(None)
        self._refresh_target_comp_bar()
        self._refresh_drawer_comps()
        if self._detail_target_btn is not None:
            self._detail_target_btn.setText(I18N[self.language]["set_target"])
        self._recompute_target_comp()
        self._hide_shop_target_highlights()

    def _refresh_target_comp_bar(self) -> None:
        if not self.target_comp_slug:
            self.target_comp_bar.setVisible(False)
            return
        comp = next(
            (c for c in self.recommender.compositions if c.get("slug") == self.target_comp_slug),
            None,
        )
        name = self.recommender.get_comp_name(comp) if comp else self.target_comp_slug
        self.target_comp_lbl.setText(
            f"🎯 {I18N[self.language]['target']}：{name}"
        )
        self.target_comp_bar.setVisible(True)

    def _on_unit_clicked(self, unit_id: str) -> None:
        if unit_id in self._selected_unit_ids:
            self._selected_unit_ids.remove(unit_id)
        else:
            if len(self._selected_unit_ids) >= 3:
                self._selected_unit_ids.pop(0)
            self._selected_unit_ids.append(unit_id)
        self.selected_units_lbl.setText(f"已选 {len(self._selected_unit_ids)}/3")
        self._update_unit_button_styles()
        self._refresh_drawer_comps()
        self.drawer_stack.setCurrentIndex(0)

    def _update_unit_button_styles(self) -> None:
        for uid, btn in self._unit_buttons.items():
            cost = int(btn.property("unit_cost") or 1)
            cost_col = COST_COLORS.get(cost, "#7B8898")
            if uid in self._selected_unit_ids:
                btn.setStyleSheet(
                    "background-color: rgba(255, 200, 60, 120); border: 2px solid #FFD859; border-radius: 6px; padding: 1px;"
                )
            else:
                btn.setStyleSheet(
                    f"background-color: rgba(18, 24, 34, 140); border: 1px solid {cost_col}; border-radius: 6px; padding: 1px;"
                )

    def _refresh_drawer_units(self) -> None:
        self._clear_layout(self.units_grid)
        self._unit_buttons.clear()

        units = self.recommender.get_active_units(cost_filter=self._selected_cost_filter)
        avatar_sz = max(26, int(round(32 * self._ui_scale)))
        cols = 6

        for idx, u in enumerate(units):
            uid = str(u["id"])
            cost = int(u.get("cost") or 1)
            btn = QPushButton()
            btn.setProperty("unit_cost", cost)
            btn.setFixedSize(avatar_sz + 6, avatar_sz + 6)
            btn.setIcon(QIcon(self.icon_cache.get_unit_pixmap(uid, avatar_sz, cost=cost)))
            btn.setIconSize(self.icon_cache.get_unit_pixmap(uid, avatar_sz, cost=cost).size())
            btn.setToolTip(f"{u.get('name_cn', uid)} ({cost}费)")
            btn.clicked.connect(lambda _chk, u_id=uid: self._on_unit_clicked(u_id))
            self._unit_buttons[uid] = btn
            self.units_grid.addWidget(btn, idx // cols, idx % cols)

        self._update_unit_button_styles()

    def _refresh_drawer_comps(self) -> None:
        self._clear_layout(self.comp_list_layout)
        s = self._ui_scale
        small_fs = max(9, max(10, min(16, int(round(7.0 + 4.5 * s)))) - 1)
        mini_unit_sz = max(18, int(round(22 * s)))

        rows = self.recommender.filter_compositions_by_units(self._selected_unit_ids)
        if not rows:
            empty = QLabel("未找到同时包含所选棋子的阵容")
            empty.setObjectName("HintLabel")
            self.comp_list_layout.addWidget(empty)
            self.comp_list_layout.addStretch(1)
            self._refresh_text_shadows()
            return

        for comp in rows:
            card = QFrame(self.comp_list_widget)
            card.setObjectName("CompCard")
            lay = QVBoxLayout(card)
            lay.setContentsMargins(7, 5, 7, 5)
            lay.setSpacing(3)

            top = QHBoxLayout()
            top.setSpacing(4)
            title_btn = QPushButton(comp["name_cn"])
            title_btn.setStyleSheet(
                f"text-align: left; background: transparent; border: none; color: #FFFFFF; "
                f"font-size: {small_fs + 1}px; font-weight: bold; padding: 0px;"
            )
            title_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            title_btn.clicked.connect(lambda _chk, sl=comp["slug"]: self._open_comp_detail(sl))
            top.addWidget(title_btn, 1)

            if self._selected_unit_ids:
                hit_lbl = QLabel(f"命中{comp['matched_count']}/{len(self._selected_unit_ids)}")
                hit_lbl.setStyleSheet(
                    f"background-color: {'#16A34A' if comp['is_exact_match'] else '#2563EB'}; "
                    f"color: #FFFFFF; border-radius: 4px; padding: 1px 4px; font-size: {max(8, small_fs - 1)}px;"
                )
                top.addWidget(hit_lbl)

            avp = comp.get("avp")
            avp_str = f"AVP {avp:.2f}" if isinstance(avp, (int, float)) else "AVP -"
            avp_lbl = QLabel(avp_str)
            avp_lbl.setStyleSheet(
                f"background-color: #1F6E43; color: #FFFFFF; border-radius: 4px; "
                f"padding: 1px 5px; font-size: {max(8, small_fs - 1)}px; font-weight: bold;"
            )
            top.addWidget(avp_lbl)
            lay.addLayout(top)

            target_btn = QPushButton(
                I18N[self.language]["current_target"]
                if comp["slug"] == self.target_comp_slug
                else I18N[self.language]["set_target"]
            )
            target_btn.setObjectName("MiniBtn")
            target_btn.clicked.connect(
                lambda _chk, sl=comp["slug"]: self._set_target_comp(sl)
            )
            lay.addWidget(target_btn)


            # 核心棋子头像条 + 查看攻略按钮
            units_row = QHBoxLayout()
            units_row.setSpacing(3)
            for u in comp["units_detail"][:6]:
                ic = QLabel()
                ic.setPixmap(self.icon_cache.get_unit_pixmap(u["id"], mini_unit_sz, cost=int(u.get("cost") or 1)))
                ic.setToolTip(f"{u['name_cn']} ({u.get('cost', 1)}费)")
                units_row.addWidget(ic)
            units_row.addStretch(1)

            detail_btn = QPushButton(I18N[self.language]["guide"])
            detail_btn.setObjectName("MiniBtn")
            detail_btn.clicked.connect(lambda _chk, sl=comp["slug"]: self._open_comp_detail(sl))
            units_row.addWidget(detail_btn)
            lay.addLayout(units_row)

            self.comp_list_layout.addWidget(card)

        self.comp_list_layout.addStretch(1)
        self._refresh_text_shadows()

    def _open_comp_detail(self, slug: str) -> None:
        guide = self.recommender.get_comp_guide(slug)
        if not guide:
            return

        self._detail_back_btn = None
        self._detail_target_btn = None
        self._clear_layout(self.comp_detail_layout)
        self._detail_slug = slug
        s = self._ui_scale
        base_fs = max(10, min(16, int(round(7.0 + 4.5 * s))))
        small_fs = max(9, base_fs - 1)
        unit_sz = max(22, int(round(26 * s)))
        item_sz = max(16, int(round(20 * s)))
        aug_sz = max(20, int(round(24 * s)))

        # 返回按钮 + 标题
        nav = QHBoxLayout()
        back_btn = QPushButton(I18N[self.language]["back"])
        back_btn.setObjectName("MiniBtn")
        back_btn.clicked.connect(lambda: self.drawer_stack.setCurrentIndex(0))
        self._detail_back_btn = back_btn
        nav.addWidget(back_btn)

        avp = guide.get("avp")
        avp_str = f"AVP {avp:.2f}" if isinstance(avp, (int, float)) else ""
        title_lbl = QLabel(f"<b>{guide['name_cn']}</b> <span style='color:#7FE3A8;'>{avp_str}</span>")
        title_lbl.setTextFormat(Qt.TextFormat.RichText)
        nav.addWidget(title_lbl, 1)
        target_btn = QPushButton(
            I18N[self.language]["current_target"]
            if slug == self.target_comp_slug
            else I18N[self.language]["set_target"]
        )
        target_btn.setObjectName("MiniBtn")
        target_btn.clicked.connect(lambda _chk, sl=slug: self._set_target_comp(sl))
        self._detail_target_btn = target_btn
        nav.addWidget(target_btn)
        self.comp_detail_layout.addLayout(nav)

        # 1) 核心弈子头像栏
        units_card = QFrame(self.comp_detail_widget)
        units_card.setObjectName("CompDetailCard")
        u_lay = QVBoxLayout(units_card)
        u_lay.setContentsMargins(6, 5, 6, 5)
        u_lay.setSpacing(4)
        u_title = QLabel("核心弈子阵容")
        u_title.setObjectName("SectionTitle")
        u_lay.addWidget(u_title)

        grid = QGridLayout()
        grid.setSpacing(4)
        for idx, u in enumerate(guide["units_detail"][:8]):
            cell = QVBoxLayout()
            cell.setSpacing(1)
            ic = QLabel()
            ic.setPixmap(self.icon_cache.get_unit_pixmap(u["id"], unit_sz, cost=int(u.get("cost") or 1)))
            ic.setAlignment(Qt.AlignmentFlag.AlignCenter)
            cell.addWidget(ic)
            nm = QLabel(f"{u['name_cn']}")
            nm.setStyleSheet(f"font-size: {max(8, small_fs - 1)}px; color: {COST_COLORS.get(int(u.get('cost') or 1), '#FFF')};")
            nm.setAlignment(Qt.AlignmentFlag.AlignCenter)
            cell.addWidget(nm)
            grid.addLayout(cell, idx // 4, idx % 4)
        u_lay.addLayout(grid)
        self.comp_detail_layout.addWidget(units_card)

        # 2) 【核心英雄分排核心装 & 前/中/后排真实站位】卡片（仅基于 TFTable 真实数据）
        detail_card = QFrame(self.comp_detail_widget)
        detail_card.setObjectName("CompDetailCard")
        st_lay = QVBoxLayout(detail_card)
        st_lay.setContentsMargins(7, 6, 7, 6)
        st_lay.setSpacing(5)

        carries = list(guide.get("carries_core_items") or [])
        c_title = QLabel("🎯 核心英雄分排三件套")
        c_title.setObjectName("SectionTitle")
        st_lay.addWidget(c_title)

        if carries:
            for carry in carries[:5]:
                unit_cost = int(carry.get("unit_cost") or 1)
                cost_col = COST_COLORS.get(unit_cost, "#FFFFFF")
                is_carry = bool(carry.get("is_carry"))
                role_txt = str(carry.get("role_label") or ("主C" if is_carry else "核心"))
                role_col = str(carry.get("role_color") or ("#D97706" if is_carry else "#2A528A"))

                hero_block = QVBoxLayout()
                hero_block.setSpacing(2)

                c_row = QHBoxLayout()
                c_row.setSpacing(4)
                u_ic = QLabel()
                u_ic.setPixmap(
                    self.icon_cache.get_unit_pixmap(
                        carry["unit_id"],
                        max(20, int(round(22 * s))),
                        cost=unit_cost,
                    )
                )
                c_row.addWidget(u_ic)

                u_nm = QLabel(f"<b style='color:{cost_col};'>{carry['unit_name_cn']}</b>")
                u_nm.setTextFormat(Qt.TextFormat.RichText)
                c_row.addWidget(u_nm)

                role_badge = QLabel(role_txt)
                role_badge.setStyleSheet(
                    f"background-color: {role_col}; "
                    f"color: #FFFFFF; border-radius: 3px; padding: 0px 4px; "
                    f"font-size: {max(8, small_fs - 1)}px; font-weight: bold;"
                )
                c_row.addWidget(role_badge)

                formula_parts: list[str] = []
                for it in (carry.get("items") or [])[:3]:
                    it_ic = QLabel()
                    it_ic.setPixmap(self.icon_cache.get_completed_item_pixmap(it["id"], item_sz))
                    comps_cn = [c for c in (it.get("components_cn") or []) if c]
                    formula = " + ".join(comps_cn)
                    it_ic.setToolTip(f"{it['name_cn']} ({formula})" if formula else it["name_cn"])
                    c_row.addWidget(it_ic)
                    formula_parts.append(
                        f"{it['name_cn']}({'+'.join(comps_cn)})" if comps_cn else it["name_cn"]
                    )

                c_row.addStretch(1)
                hero_block.addLayout(c_row)

                if formula_parts:
                    f_sub = QLabel(" · ".join(formula_parts))
                    f_sub.setStyleSheet(f"color: #C9DAEE; font-size: {max(8, small_fs - 1)}px;")
                    f_sub.setWordWrap(True)
                    hero_block.addWidget(f_sub)

                if carry.get("role_label") in ("主C", "主坦") and carry.get("alternatives"):
                    alt_row = QHBoxLayout()
                    alt_row.setSpacing(3)
                    alt_lbl = QLabel("可替换平替:")
                    alt_lbl.setStyleSheet(f"color:#A9BED6; font-size:{max(8, small_fs - 1)}px;")
                    alt_row.addWidget(alt_lbl)
                    for alt in carry["alternatives"][:3]:
                        alt_ic = QLabel()
                        alt_ic.setPixmap(self.icon_cache.get_completed_item_pixmap(alt["id"], item_sz))
                        alt_ic.setToolTip(alt["name_cn"])
                        alt_row.addWidget(alt_ic)
                    alt_row.addStretch(1)
                    hero_block.addLayout(alt_row)

                st_lay.addLayout(hero_block)
        else:
            no_carry = QLabel("暂无核心英雄装备记录（点击“更新”拉取详情）")
            no_carry.setObjectName("HintLabel")
            no_carry.setWordWrap(True)
            st_lay.addWidget(no_carry)

        emblem_recs = list(guide.get("emblem_recommendations") or [])
        if emblem_recs:
            emblem_title = QLabel("🛡 推荐转职纹章")
            emblem_title.setObjectName("SectionTitle")
            st_lay.addWidget(emblem_title)
            for emblem in emblem_recs:
                emblem_row = QHBoxLayout()
                emblem_row.setSpacing(4)
                emblem_ic = QLabel()
                emblem_ic.setPixmap(self.icon_cache.get_completed_item_pixmap(emblem["id"], item_sz))
                emblem_row.addWidget(emblem_ic)
                emblem_lbl = QLabel(
                    f"<b>{emblem['name_cn']}</b> · 合成：{emblem['formula_cn']}<br>"
                    f"<span style='color:#7FE3A8;'>纹章给谁戴：</span>"
                    f"{emblem['wearer_name']}（{emblem['wearer_reason']}）"
                )
                emblem_lbl.setTextFormat(Qt.TextFormat.RichText)
                emblem_lbl.setWordWrap(True)
                emblem_row.addWidget(emblem_lbl, 1)
                st_lay.addLayout(emblem_row)

        guide_ops = guide.get("guide_ops") or {}
        if guide_ops:
            ops_title = QLabel("📌 运营节奏与前期过渡")
            ops_title.setObjectName("SectionTitle")
            st_lay.addWidget(ops_title)
            for ops_k in ("transition", "tempo"):
                ops_line = str(guide_ops.get(ops_k) or "").strip()
                if ops_line:
                    ops_lbl = QLabel(ops_line)
                    ops_lbl.setObjectName("SubText")
                    ops_lbl.setWordWrap(True)
                    st_lay.addWidget(ops_lbl)

        pos_data = guide.get("positioning") or {}
        is_ref_board = bool(pos_data.get("is_reference", False))
        p_title_txt = "♟ 参考站位 (前排承伤 · 后排输出)" if is_ref_board else "♟ 官方棋盘站位 (4×7)"
        p_title = QLabel(p_title_txt)
        p_title.setObjectName("SectionTitle")
        st_lay.addWidget(p_title)

        board_cells = list(pos_data.get("board_cells") or [])
        if board_cells:
            cell_map: dict[tuple[int, int], dict[str, Any]] = {
                (int(c["row"]), int(c["col"])): c for c in board_cells
            }
            cell_sz = max(28, min(42, int(round(31 * s))))
            board_grid = QGridLayout()
            board_grid.setContentsMargins(2, 2, 2, 2)
            board_grid.setHorizontalSpacing(2)
            board_grid.setVerticalSpacing(3)

            for r in range(4):
                # 奇偶行交错半格 (15列网格，每格跨2列)，还原云顶六边形交错棋盘
                col_offset = 1 if (r % 2 == 1) else 0
                for c in range(7):
                    cell_frame = QFrame(detail_card)
                    cell_frame.setFixedSize(cell_sz, cell_sz)
                    occ = cell_map.get((r, c))
                    radius = max(5, cell_sz // 4)
                    if occ:
                        cost_u = int(occ.get("cost") or 1)
                        is_carry_u = bool(occ.get("is_carry"))
                        b_col = "#FFD859" if is_carry_u else COST_COLORS.get(cost_u, "#7B8898")
                        b_width = 2 if is_carry_u else 1
                        cell_frame.setStyleSheet(
                            f"background-color: rgba(14, 22, 36, 215); "
                            f"border: {b_width}px solid {b_col}; border-radius: {radius}px;"
                        )
                        c_lay = QVBoxLayout(cell_frame)
                        c_lay.setContentsMargins(2, 2, 2, 2)
                        c_lay.setSpacing(0)
                        ic_lbl = QLabel()
                        ic_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                        ic_lbl.setPixmap(
                            self.icon_cache.get_unit_pixmap(occ["unit_id"], cell_sz - 6, cost=cost_u)
                        )
                        carry_tag = " [主C]" if is_carry_u else ""
                        cell_frame.setToolTip(
                            f"{occ['name_cn']} ({cost_u}费){carry_tag} · 第{r + 1}排第{c + 1}列"
                        )
                        c_lay.addWidget(ic_lbl)
                    else:
                        row_hint_border = (
                            "rgba(255, 216, 89, 55)"
                            if r == 0
                            else ("rgba(108, 200, 255, 55)" if r == 3 else "rgba(110, 145, 200, 45)")
                        )
                        cell_frame.setStyleSheet(
                            f"background-color: rgba(20, 28, 42, 130); "
                            f"border: 1px solid {row_hint_border}; border-radius: {radius}px;"
                        )
                    board_grid.addWidget(cell_frame, r, c * 2 + col_offset, 1, 2)

            st_lay.addLayout(board_grid)
            role_summary_parts = [
                f"{c['role_label']} {c['unit_name_cn']}"
                for c in carries[:4]
                if c.get("role_label")
            ]
            role_summary = (
                f"角色简标（主C → 主坦 → 副C → 副坦）: {' · '.join(role_summary_parts)}"
                if role_summary_parts
                else "角色简标（主C → 主坦 → 副C → 副坦）"
            )
            legend = QLabel(role_summary)
            legend.setObjectName("HintLabel")
            legend.setWordWrap(True)
            st_lay.addWidget(legend)
        else:
            no_pos = QLabel("暂无棋子站位数据")
            no_pos.setObjectName("HintLabel")
            st_lay.addWidget(no_pos)

        for note in (guide.get("notes") or [])[:2]:
            n_lbl = QLabel(f"· {note}")
            n_lbl.setObjectName("HintLabel")
            n_lbl.setWordWrap(True)
            st_lay.addWidget(n_lbl)

        self.comp_detail_layout.addWidget(detail_card)

        # 3) 【契合海克斯推荐】卡片
        aug_card = QFrame(self.comp_detail_widget)
        aug_card.setObjectName("CompDetailCard")
        ag_lay = QVBoxLayout(aug_card)
        ag_lay.setContentsMargins(7, 5, 7, 5)
        ag_lay.setSpacing(4)
        ag_title = QLabel("海克斯可用清单")
        ag_title.setObjectName("SectionTitle")
        ag_lay.addWidget(ag_title)

        quality_groups = guide.get("quality_groups") or {}
        if quality_groups:
            for quality_name in ("白色海克斯可用", "金色海克斯可用", "彩色海克斯可用"):
                quality_rows = quality_groups.get(quality_name) or []
                if not quality_rows:
                    continue
                label = QLabel(f"{quality_name}：")
                label.setObjectName("SubText")
                ag_lay.addWidget(label)

                grid = QGridLayout()
                grid.setHorizontalSpacing(8)
                grid.setVerticalSpacing(4)
                grid.setContentsMargins(2, 0, 2, 2)
                for idx, aug in enumerate(quality_rows[:4]):
                    cell = QHBoxLayout()
                    cell.setSpacing(5)
                    ic = QLabel()
                    ic.setPixmap(self.icon_cache.get_augment_pixmap(aug["aug_id"], aug_sz))
                    cell.addWidget(ic)
                    nm = QLabel(aug["name_cn"])
                    nm.setWordWrap(False)
                    nm.setMinimumWidth(max(70, int(round(92 * s))))
                    cell.addWidget(nm, 1)
                    grid.addLayout(cell, idx // 2, idx % 2)
                ag_lay.addLayout(grid)
        elif guide["recommended_augments"]:
            for aug in guide["recommended_augments"]:
                row = QHBoxLayout()
                row.setSpacing(5)
                ic = QLabel()
                ic.setPixmap(self.icon_cache.get_augment_pixmap(aug["aug_id"], aug_sz))
                row.addWidget(ic)

                nm = QLabel(aug["name_cn"])
                nm.setWordWrap(True)
                row.addWidget(nm, 1)
                ag_lay.addLayout(row)
        else:
            no_aug = QLabel("通用经济/战力海克斯均可适配")
            no_aug.setObjectName("HintLabel")
            ag_lay.addWidget(no_aug)

        self.comp_detail_layout.addWidget(aug_card)
        self.comp_detail_layout.addStretch(1)
        self.drawer_stack.setCurrentIndex(1)
        self._refresh_text_shadows()

    # -----------------------------------------------------------------------
    # 快捷键动作、热更新 & 拖动交互
    # -----------------------------------------------------------------------

    def toggle_visibility(self) -> None:
        if self.isVisible():
            self.hide()
            self._hide_floating_augment_badges()
            self._hide_shop_target_highlights()
        else:
            self.show()
            self._apply_win32_click_through(self._click_through)
            if self._last_payload:
                self._update_floating_augment_badges(self._last_payload)
                self._show_shop_target_highlights(self._last_payload)

    def toggle_click_through(self) -> None:
        self._click_through = not self._click_through
        self._apply_win32_click_through(self._click_through)
        self._apply_theme(self._ui_scale)

    def reset_position(self) -> None:
        self.user_dragged = False
        self._last_geom = None
        vp = self._last_viewport or self.vision.get_game_viewport()
        self._reposition_to_viewport(vp, force_apply=True)
        self._save_ui_config()
        self._status_hold_until = time.monotonic() + 2.5
        self.status_badge.setText("✓ 悬浮窗已归位")
        self._set_status_color("#7CF29C")

    def trigger_manual_scan(self) -> None:
        self._status_hold_until = time.monotonic() + 3.5
        self.status_badge.setText("🔍 正在扫描画面...")
        self._set_status_color("#6CC8FF")
        self.worker.request_immediate_scan()

    def trigger_preview(self) -> None:
        self.worker.request_preview()

    def open_riot_key_dialog(self) -> None:
        """弹出输入框粘贴新的 Riot Developer API Key，保存后立刻触发更新。"""
        current_key = sync_riot_api.resolve_api_key()
        new_key, ok = QInputDialog.getText(
            self,
            "填入新 Riot API Key",
            "请粘贴 Riot Developer Portal 申请的最新密钥 (RGAPI-...):",
            QLineEdit.EchoMode.Normal,
            current_key,
        )
        if not ok:
            return
        cleaned = new_key.strip()
        if not cleaned:
            return
        sync_riot_api.resolve_api_key(cleaned, save_key=True)
        self._riot_key_expired = False
        self._status_hold_until = time.monotonic() + 2.5
        self.status_badge.setText("✓ 已保存新Key，正在同步...")
        self._set_status_color("#7CF29C")
        self.trigger_data_sync(silent=False)

    def trigger_data_sync(self, silent: bool = False) -> None:
        if self._is_syncing:
            return
        self._is_syncing = True
        self._sync_silent = silent
        self._last_auto_sync_at = time.monotonic()
        self.btn_sync.setEnabled(False)
        self.btn_sync.setText("同步中" if not silent else "更新")
        if not silent:
            self.worker.set_paused(True)
            self.status_badge.setText("↻ 正在同步最新数据...")
            self._set_status_color("#6CC8FF")

        self._sync_worker = SyncWorker(set_key="set19", cdragon_patch="pbe")
        self._sync_worker.progress_updated.connect(self._on_sync_progress)
        self._sync_worker.sync_finished.connect(self._on_sync_finished)
        self._sync_worker.start()

    def _on_sync_progress(self, msg: str) -> None:
        if self._sync_silent:
            return
        self.status_badge.setText(f"↻ {msg}")
        self._set_status_color("#6CC8FF")

    def _on_sync_finished(self, ok: bool, msg: str, source_mode: str, key_expired: bool) -> None:
        was_silent = self._sync_silent
        self._is_syncing = False
        self._sync_silent = False
        self._riot_key_expired = key_expired
        self.btn_sync.setEnabled(True)
        self.btn_sync.setText("更新")

        if ok:
            try:
                self.recommender.reload()
                self._rebuild_completed_lookup()
                self.vision.reload_assets()
                self.icon_cache.clear()

                if self.drawer_open:
                    self._refresh_drawer_units()
                    self._refresh_drawer_comps()

                self._status_hold_until = time.monotonic() + (4.5 if key_expired else 3.0)
                if key_expired:
                    self.status_badge.setText("Riot Key已过期(已自动切至TFTable实时库)")
                    self._set_status_color("#FFD859")
                elif not was_silent:
                    self.status_badge.setText(f"✓ {msg}")
                    self._set_status_color("#7CF29C")
                else:
                    self.status_badge.setText(f"✓ 自动同步: {msg}")
                    self._set_status_color("#7CF29C")

                vp = self._last_viewport or self.vision.get_game_viewport()
                if vp.is_game_window:
                    self.worker.request_immediate_scan()
                elif not was_silent or not self._last_payload:
                    self.worker.request_preview()
            except Exception as exc:
                self.status_badge.setText(f"! 重载失败: {exc}")
                self._set_status_color("#FF8585")
        elif not was_silent:
            self.status_badge.setText(f"! {msg}")
            self._set_status_color("#FF8585")

        self.worker.set_paused(False)
        trim_working_set()

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        if not self._click_through and event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event) -> None:  # type: ignore[override]
        if self._dragging and not self._click_through:
            self.user_dragged = True
            new_pos = event.globalPosition().toPoint() - self._drag_offset
            self.move(new_pos)
            self._last_geom = (new_pos.x(), new_pos.y(), self.width(), self.height())
            event.accept()

    def mouseReleaseEvent(self, event) -> None:  # type: ignore[override]
        was_dragging = self._dragging
        self._dragging = False
        if was_dragging and self.user_dragged:
            self._save_ui_config()
        super().mouseReleaseEvent(event)

    def closeEvent(self, event) -> None:  # type: ignore[override]
        self._hide_floating_augment_badges()
        for badge in self._aug_floating_badges:
            badge.close()
        self._augment_highlight.close()
        for overlay in self._shop_target_overlays:
            overlay.close()
        if self._auto_sync_timer.isActive():
            self._auto_sync_timer.stop()
        self.worker.stop()
        if self._sync_worker and self._sync_worker.isRunning():
            self._sync_worker.wait(3000)
        self.icon_cache.clear()
        trim_working_set()
        super().closeEvent(event)


# ---------------------------------------------------------------------------
# 全局热键注册、UAC 自动提权与托盘入口
# ---------------------------------------------------------------------------

def register_global_hotkeys() -> tuple[bool, bool, bool, bool]:
    if sys.platform != "win32":
        return False, False, False, False
    user32 = ctypes.windll.user32
    ok_f8 = bool(user32.RegisterHotKey(None, HOTKEY_ID_TOGGLE_VISIBLE, 0, VK_F8))
    ok_f9 = bool(user32.RegisterHotKey(None, HOTKEY_ID_TOGGLE_LOCK, 0, VK_F9))
    ok_f10 = bool(user32.RegisterHotKey(None, HOTKEY_ID_RESET_POS, 0, VK_F10))
    ok_compendium = bool(
        user32.RegisterHotKey(
            None,
            HOTKEY_ID_TOGGLE_COMPENDIUM,
            MOD_CONTROL | MOD_SHIFT,
            VK_G,
        )
    )
    return ok_f8, ok_f9, ok_f10, ok_compendium


def unregister_global_hotkeys() -> None:
    if sys.platform != "win32":
        return
    user32 = ctypes.windll.user32
    user32.UnregisterHotKey(None, HOTKEY_ID_TOGGLE_VISIBLE)
    user32.UnregisterHotKey(None, HOTKEY_ID_TOGGLE_LOCK)
    user32.UnregisterHotKey(None, HOTKEY_ID_RESET_POS)
    user32.UnregisterHotKey(None, HOTKEY_ID_TOGGLE_COMPENDIUM)


def setup_tray_icon(app: QApplication, overlay: TFTOverlayWindow) -> QSystemTrayIcon:
    tray = QSystemTrayIcon(app)
    tray.setIcon(QIcon(str(APP_ICON_PATH)))
    tray.setToolTip(
        "云顶之弈 HUD (F8显隐 / F9穿透 / F10归位 / Ctrl+Shift+G图鉴)"
    )

    menu = QMenu()
    act_toggle_vis = QAction("显示 / 隐藏 (F8)", menu)
    act_toggle_vis.triggered.connect(overlay.toggle_visibility)
    menu.addAction(act_toggle_vis)

    act_toggle_lock = QAction("切换穿透 / 拖动 (F9)", menu)
    act_toggle_lock.triggered.connect(overlay.toggle_click_through)
    menu.addAction(act_toggle_lock)

    act_drawer = QAction("展开 / 收起阵容图鉴 (Ctrl+Shift+G)", menu)
    act_drawer.triggered.connect(overlay.toggle_compendium_drawer)
    menu.addAction(act_drawer)

    act_scan = QAction("立即扫描", menu)
    act_scan.triggered.connect(overlay.trigger_manual_scan)
    menu.addAction(act_scan)

    act_reset = QAction("窗口归位 (F10)", menu)
    act_reset.triggered.connect(overlay.reset_position)
    menu.addAction(act_reset)

    act_preview = QAction("加载预览模式", menu)
    act_preview.triggered.connect(overlay.trigger_preview)
    menu.addAction(act_preview)

    act_sync = QAction("立即更新数据与图标", menu)
    act_sync.triggered.connect(lambda: overlay.trigger_data_sync(silent=False))
    menu.addAction(act_sync)

    act_key = QAction("填入新 Riot API Key", menu)
    act_key.triggered.connect(overlay.open_riot_key_dialog)
    menu.addAction(act_key)

    menu.addSeparator()
    act_quit = QAction("退出悬浮窗", menu)
    act_quit.triggered.connect(app.quit)
    menu.addAction(act_quit)

    tray.setContextMenu(menu)
    tray.show()
    return tray


def ensure_admin_privileges(skip: bool = False) -> None:
    if sys.platform != "win32" or skip:
        return
    if os.environ.get("QT_QPA_PLATFORM") == "offscreen" or os.environ.get("TFT_SKIP_UAC") == "1":
        return

    try:
        is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        is_admin = False

    if is_admin:
        return

    if getattr(sys, "frozen", False):
        params = subprocess.list2cmdline(sys.argv[1:])
    else:
        params = subprocess.list2cmdline([str(Path(__file__).resolve()), *sys.argv[1:]])

    rc = ctypes.windll.shell32.ShellExecuteW(
        None,
        "runas",
        sys.executable,
        params,
        str(BASE_DIR),
        1,
    )
    if rc > 32:
        sys.exit(0)
    print("[WARN] 用户取消或未授予管理员权限，热键与管理员游戏窗口交互可能受限。")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="TFT 辅助悬浮窗 - PyQt6 透明置顶 HUD")
    parser.add_argument("--interval", type=float, default=0.8, help="后台海克斯识别间隔秒数 (默认 0.8s)")
    parser.add_argument("--no-preview", action="store_true", help="未检测到游戏时不自动显示预览数据")
    parser.add_argument("--no-elevate", action="store_true", help="跳过自动 UAC 管理员提权")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    ensure_admin_privileges(skip=args.no_elevate)
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(True)

    vision = VisionEngine()
    recommender = RecommenderEngine()

    overlay = TFTOverlayWindow(
        vision=vision,
        recommender=recommender,
        preview_on_no_game=not args.no_preview,
        scan_interval=args.interval,
    )

    ok_f8, ok_f9, ok_f10, ok_compendium = register_global_hotkeys()
    if not ok_f8 or not ok_f9 or not ok_f10 or not ok_compendium:
        print(
            "[WARN] 部分全局热键注册失败 "
            f"(F8={ok_f8}, F9={ok_f9}, F10={ok_f10}, "
            f"Ctrl+Shift+G={ok_compendium})，可使用托盘菜单操作。"
        )

    hotkey_filter = Win32HotkeyFilter(
        on_f8=overlay.toggle_visibility,
        on_f9=overlay.toggle_click_through,
        on_f10=overlay.reset_position,
        on_compendium=overlay.toggle_compendium_drawer,
    )
    app.installNativeEventFilter(hotkey_filter)

    tray = setup_tray_icon(app, overlay)
    overlay.show()

    try:
        exit_code = app.exec()
    finally:
        tray.hide()
        overlay.close()
        unregister_global_hotkeys()
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
