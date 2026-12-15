"""
拳头官方 Riot TFT API 高分段真实对局同步脚本 (sync_riot_api.py)

功能：
1. 严格遵守 Riot Developer API 速率限制（内置双窗口令牌/滑动窗口限流器 + 429 Retry-After 退避）：
   - 短期限制：<= 20 req / 1s（安全阈值 18 req / 1.05s）
   - 长期限制：<= 100 req / 120s（安全阈值 95 req / 121s，超限时自动休眠倒计时）
2. 从美服 NA1 官方榜单抓取最强王者 (Challenger) 与傲世宗师 (Grandmaster) 前 30 名高分玩家 PUUID。
3. 从 AMERICAS 区域接口并发/限流拉取每人最近 5 场对局 ID，去重后拉取约 60~80 场最新高分局详情。
4. 解析全部对局真实战绩：
   - 基于前四名 (placement <= 4) 聚类当前版本强势阵容，结合全员 8 家对局统计真实 AVP、前四率、吃鸡率与出场数；
   - 按每位核心弈子统计 `itemNames` 出场频率，提取真实主C/核心三件套（优先真实最高频 Trio 三件套组合）；
   - 基于全体对局真实选用的 `augments`，计算每个海克斯的真实平均排名 (AVP)、前四率与吃鸡率。
5. 结合 CommunityDragon 简体中文库与本地 `data/meta_stats.json` 映射，补充/对齐英雄、装备、海克斯中文名与图标后写回 `data/meta_stats.json`，与 `recommender.py` / `main_overlay.py` 无缝对接。

用法示例：
  python sync_riot_api.py --api-key RGAPI-xxxx-xxxx --max-matches 65
  set RIOT_API_KEY=RGAPI-xxxx-xxxx && python sync_riot_api.py
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.parse import urljoin

import requests

import sync_tftable

BASE_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
DATA_DIR = BASE_DIR / "data"
META_STATS_PATH = DATA_DIR / "meta_stats.json"
RIOT_KEY_CONFIG_PATH = DATA_DIR / "riot_config.json"
RAW_RIOT_MATCHES_PATH = DATA_DIR / "raw_riot_matches.json"

ICONS_ITEMS_DIR = BASE_DIR / "icons" / "items"
ICONS_COMPLETED_ITEMS_DIR = BASE_DIR / "icons" / "completed_items"
ICONS_AUGMENTS_DIR = BASE_DIR / "icons" / "augments"
ICONS_UNITS_DIR = BASE_DIR / "icons" / "units"

PLATFORM_BASE_DEFAULT = "https://na1.api.riotgames.com"
REGIONAL_BASE_DEFAULT = "https://americas.api.riotgames.com"

IGNORED_ITEM_PREFIXES = (
    "TFT_Item_EmptyBag",
    "TFT_Consumable_",
    "TFT_Assist_",
    "TFT_Item_Debug",
    "TFT_Item_BlankSlot",
)


# ---------------------------------------------------------------------------
# 1. 双窗口速率限制器 (20 req/1s & 100 req/120s) + Riot HTTP 客户端
# ---------------------------------------------------------------------------

class RiotRateLimiter:
    """严格控制 Riot Development Key 双窗口速率上限（<20/1s 与 <100/120s）。"""

    def __init__(
        self,
        per_sec_limit: int = 18,
        sec_window: float = 1.05,
        per_2min_limit: int = 95,
        two_min_window: float = 121.0,
        min_spacing: float = 0.06,
    ) -> None:
        self.per_sec_limit = per_sec_limit
        self.sec_window = sec_window
        self.per_2min_limit = per_2min_limit
        self.two_min_window = two_min_window
        self.min_spacing = min_spacing
        self._sec_ts: deque[float] = deque()
        self._2m_ts: deque[float] = deque()
        self._last_req_ts: float = 0.0
        self.total_requests: int = 0

    def acquire(self) -> None:
        while True:
            now = time.monotonic()
            while self._sec_ts and now - self._sec_ts[0] >= self.sec_window:
                self._sec_ts.popleft()
            while self._2m_ts and now - self._2m_ts[0] >= self.two_min_window:
                self._2m_ts.popleft()

            wait_sec = 0.0
            if self._last_req_ts > 0.0:
                delta_last = now - self._last_req_ts
                if delta_last < self.min_spacing:
                    wait_sec = max(wait_sec, self.min_spacing - delta_last)

            if len(self._sec_ts) >= self.per_sec_limit:
                wait_sec = max(wait_sec, self.sec_window - (now - self._sec_ts[0]) + 0.02)

            if len(self._2m_ts) >= self.per_2min_limit:
                long_wait = self.two_min_window - (now - self._2m_ts[0]) + 0.2
                if long_wait > 2.0:
                    print(
                        f"[限流保护] 已请求 {self.total_requests} 次，接近 2 分钟 100 次开发密钥上限，"
                        f"自动休眠 {long_wait:.1f}s..."
                    )
                wait_sec = max(wait_sec, long_wait)

            if wait_sec > 0.0:
                time.sleep(wait_sec)
                continue

            now = time.monotonic()
            self._sec_ts.append(now)
            self._2m_ts.append(now)
            self._last_req_ts = now
            self.total_requests += 1
            return


class RiotAPIClient:
    """封装 Riot API 请求、X-Riot-Token 鉴权、限流与 429 自动退避。"""

    def __init__(self, api_key: str, rate_limiter: RiotRateLimiter | None = None) -> None:
        self.api_key = api_key.strip()
        if not self.api_key:
            raise ValueError("缺少 Riot API Key，请传入 --api-key 或设置环境变量 RIOT_API_KEY。")
        self.limiter = rate_limiter or RiotRateLimiter()
        self.session = requests.Session()
        self.session.headers.update(
            {
                "X-Riot-Token": self.api_key,
                "Accept": "application/json",
                "User-Agent": "TFT-HUD-Helper/1.0",
            }
        )

    def get_json(self, url: str, params: dict[str, Any] | None = None, max_retries: int = 4) -> Any:
        for attempt in range(max_retries):
            self.limiter.acquire()
            resp = self.session.get(url, params=params, timeout=20)
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code == 429:
                retry_after = resp.headers.get("Retry-After")
                sleep_s = float(retry_after) + 0.5 if retry_after and retry_after.isdigit() else (5.0 * (attempt + 1))
                print(f"[WARN] 触发 Riot 429 限流，等待 {sleep_s:.1f}s 后重试...")
                time.sleep(sleep_s)
                continue
            if resp.status_code in (401, 403):
                raise PermissionError(
                    f"Riot API Key 鉴权失败 (HTTP {resp.status_code})。请检查 Key 是否过期（开发密钥有效期 24 小时）。"
                )
            if resp.status_code == 404:
                return None
            if resp.status_code >= 500 and attempt < max_retries - 1:
                time.sleep(1.5 * (attempt + 1))
                continue
            resp.raise_for_status()
        raise RuntimeError(f"请求多次重试后仍失败: {url}")


# ---------------------------------------------------------------------------
# 2. 高分段榜单与最新对局拉取
# ---------------------------------------------------------------------------

def resolve_api_key(cli_key: str | None = None, save_key: bool = False) -> str:
    """按 CLI 参数 -> 环境变量 RIOT_API_KEY -> 本地 data/riot_config.json 顺序读取密钥。"""
    key = (cli_key or os.environ.get("RIOT_API_KEY") or "").strip()
    if not key and RIOT_KEY_CONFIG_PATH.exists():
        try:
            cfg = json.loads(RIOT_KEY_CONFIG_PATH.read_text(encoding="utf-8"))
            key = str(cfg.get("api_key", "")).strip()
        except Exception:
            pass
    if key and save_key:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        RIOT_KEY_CONFIG_PATH.write_text(
            json.dumps({"api_key": key}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return key


def fetch_top_puuids(
    client: RiotAPIClient,
    platform_base: str = PLATFORM_BASE_DEFAULT,
    top_players: int = 30,
) -> list[dict[str, Any]]:
    """拉取 NA1 最强王者 (Challenger) 与傲世宗师 (Grandmaster) 榜单，按 LP 降序返回前 N 名 PUUID。"""
    players: list[dict[str, Any]] = []
    seen_puuids: set[str] = set()

    for tier_name, endpoint in (
        ("CHALLENGER", f"{platform_base}/tft/league/v1/challenger"),
        ("GRANDMASTER", f"{platform_base}/tft/league/v1/grandmaster"),
    ):
        data = client.get_json(endpoint)
        if not isinstance(data, dict):
            continue
        entries = list(data.get("entries") or [])
        entries.sort(key=lambda e: int(e.get("leaguePoints") or 0), reverse=True)
        print(f"[INFO] {tier_name} 榜单人数: {len(entries)}")

        for entry in entries:
            puuid = str(entry.get("puuid") or "").strip()
            if not puuid or puuid in seen_puuids:
                continue
            seen_puuids.add(puuid)
            players.append(
                {
                    "puuid": puuid,
                    "tier": tier_name,
                    "lp": int(entry.get("leaguePoints") or 0),
                    "wins": int(entry.get("wins") or 0),
                    "losses": int(entry.get("losses") or 0),
                }
            )

    players.sort(key=lambda p: (0 if p["tier"] == "CHALLENGER" else 1, -p["lp"]))
    selected = players[:top_players]
    if not selected:
        raise RuntimeError("未从 Challenger/Grandmaster 榜单获取到任何 PUUID，请检查区服接口与密钥。")
    top_lp = selected[0]["lp"]
    print(f"[OK] 已选取前 {len(selected)} 名高分玩家 (最高 {top_lp} LP)")
    return selected


def fetch_recent_matches(
    client: RiotAPIClient,
    players: list[dict[str, Any]],
    regional_base: str = REGIONAL_BASE_DEFAULT,
    matches_per_player: int = 5,
    max_matches: int = 65,
) -> list[dict[str, Any]]:
    """获取前 N 名高分玩家最近对局 ID，去重后抓取 60~80 场标准排位对局详情。"""
    match_ids: list[str] = []
    seen_ids: set[str] = set()

    for idx, player in enumerate(players, start=1):
        puuid = player["puuid"]
        url = f"{regional_base}/tft/match/v1/matches/by-puuid/{puuid}/ids"
        ids = client.get_json(url, params={"count": matches_per_player})
        if isinstance(ids, list):
            for mid in ids:
                smid = str(mid).strip()
                if smid and smid not in seen_ids:
                    seen_ids.add(smid)
                    match_ids.append(smid)
        if idx % 10 == 0 or idx == len(players):
            print(f"[INFO] 已收集对局 ID 进度: {idx}/{len(players)} 玩家 -> 去重 {len(match_ids)} 场")

    target_ids = match_ids[:max_matches]
    print(f"[INFO] 准备拉取 {len(target_ids)} 场最新高分局详情 (已启动速率保护)...")

    matches: list[dict[str, Any]] = []
    for idx, mid in enumerate(target_ids, start=1):
        detail = client.get_json(f"{regional_base}/tft/match/v1/matches/{mid}")
        if not isinstance(detail, dict):
            continue
        info = detail.get("info")
        if not isinstance(info, dict):
            continue
        game_type = str(info.get("tft_game_type") or "standard").lower()
        if game_type not in ("standard", ""):
            continue
        matches.append(detail)
        if idx % 15 == 0 or idx == len(target_ids):
            print(f"[INFO] 对局详情抓取进度: {idx}/{len(target_ids)} (有效标准场 {len(matches)} 场)")

    return matches


# ---------------------------------------------------------------------------
# 3. 跨源实体映射与对局聚合统计 (阵容 + 弈子三件套 + 海克斯胜率)
# ---------------------------------------------------------------------------

def _norm(raw: str) -> str:
    return sync_tftable.normalize_token(raw)


def _strip_set_prefix(raw_id: str) -> str:
    s = raw_id.strip()
    s = re.sub(r"^(?:DA_|TFT\d+_(?:Item_|Augment_)?|TFT_Item_|TFT_Augment_)", "", s)
    s = re.sub(r"\d+$", "", s)
    return s


def _is_valid_item_name(item_id: str) -> bool:
    if not item_id:
        return False
    return not any(item_id.startswith(pref) for pref in IGNORED_ITEM_PREFIXES)


def _load_or_build_reference_data(
    detected_set_num: int | None,
    cdragon_patch: str,
    offline_cdragon: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """
    加载本地 meta_stats.json 作为基础映射池；若联网可用则拉取 CommunityDragon zh_cn.json / en_us.json
    对齐真实赛季的英雄/装备/海克斯中文名与高清图标 URL。
    """
    existing_meta: dict[str, Any] = {}
    if META_STATS_PATH.exists():
        try:
            existing_meta = json.loads(META_STATS_PATH.read_text(encoding="utf-8"))
        except Exception:
            existing_meta = {}

    cdragon: dict[str, Any] | None = None
    if not offline_cdragon:
        session = sync_tftable.create_http_session()
        patches_to_try = [cdragon_patch] + (["pbe"] if cdragon_patch != "pbe" else ["latest"])
        for patch in patches_to_try:
            try:
                zh_data = sync_tftable.fetch_cdragon_json(session, "zh_cn", patch)
                en_data = None
                try:
                    en_data = sync_tftable.fetch_cdragon_json(session, "en_us", patch)
                except Exception:
                    pass
                cand = sync_tftable.build_cdragon_lookups(zh_data, en_data, detected_set_num, patch)
                if detected_set_num is None or cand.get("set_number") == detected_set_num or patch == patches_to_try[-1]:
                    cdragon = cand
                    cdragon["_zh_data"] = zh_data
                    cdragon["_en_data"] = en_data
                    cdragon["_patch"] = patch
                    print(
                        f"[OK] CDragon 映射就绪: patch={patch}, set={cand.get('set_number')}, "
                        f"英雄={len(cand.get('champions_by_api', {}))}, 海克斯={len(cand.get('augments_by_api', {}))}"
                    )
                    break
            except Exception as exc:
                print(f"[WARN] 拉取 CDragon ({patch}) 失败: {exc}")

    return existing_meta, cdragon


class EntityResolver:
    """将 Riot Match-v1 官方 ID (TFT19_Jax, TFT_Item_*, TFT19_Augment_*) 解析至 meta_stats.json 键与中文。"""

    def __init__(self, existing_meta: dict[str, Any], cdragon: dict[str, Any] | None) -> None:
        self.existing_meta = existing_meta
        self.cdragon = cdragon

        self.aug_by_id: dict[str, dict[str, Any]] = {
            k: dict(v)
            for k, v in (existing_meta.get("augments", {}).get("by_id") or {}).items()
            if isinstance(v, dict)
        }
        self.aug_key_lookup: dict[str, str] = {}
        for k, v in self.aug_by_id.items():
            self.aug_key_lookup[k] = k
            if v.get("apiName"):
                self.aug_key_lookup[str(v["apiName"])] = k
            self.aug_key_lookup.setdefault(_norm(k), k)
            if v.get("name_en"):
                self.aug_key_lookup.setdefault(_norm(str(v["name_en"])), k)

        self.items_section: dict[str, Any] = dict(existing_meta.get("items") or {})
        self.completed_items: dict[str, dict[str, Any]] = {
            k: dict(v)
            for k, v in (self.items_section.get("completed") or {}).items()
            if isinstance(v, dict)
        }
        self.item_recipes: dict[str, list[str]] = dict(self.items_section.get("item_recipes") or {})
        self.components: dict[str, dict[str, Any]] = dict(self.items_section.get("components") or {})
        self.item_key_lookup: dict[str, str] = {}
        for k, v in self.completed_items.items():
            self.item_key_lookup[k] = k
            if v.get("apiName"):
                self.item_key_lookup[str(v["apiName"])] = k
            self.item_key_lookup.setdefault(_norm(k), k)
            if v.get("name_en"):
                self.item_key_lookup.setdefault(_norm(str(v["name_en"])), k)

        champ_sec = existing_meta.get("champions") or {}
        self.champions_by_api: dict[str, dict[str, Any]] = {
            k: dict(v) for k, v in (champ_sec.get("by_api") or {}).items() if isinstance(v, dict)
        }
        self.active_units: dict[str, dict[str, Any]] = {
            k: dict(v) for k, v in (champ_sec.get("active_units") or {}).items() if isinstance(v, dict)
        }
        self.tf_id_to_api: dict[str, str] = dict(champ_sec.get("tf_id_to_api") or {})
        self.champ_name_to_api: dict[str, str] = dict(champ_sec.get("name_to_api") or {})

        # 优先复用已有 icons/units/*.png 对应的 active_units key，确保悬浮窗头像直接命中
        self.unit_key_lookup: dict[str, str] = {}
        for uid, uinfo in self.active_units.items():
            self.unit_key_lookup[uid] = uid
            if uinfo.get("apiName"):
                self.unit_key_lookup[str(uinfo["apiName"])] = uid
            self.unit_key_lookup.setdefault(_norm(uid), uid)
            if uinfo.get("name_en"):
                self.unit_key_lookup.setdefault(_norm(str(uinfo["name_en"])), uid)

        self.traits_map: dict[str, dict[str, Any]] = {
            k: dict(v) for k, v in (existing_meta.get("traits") or {}).items() if isinstance(v, dict)
        }
        self.trait_lookup: dict[str, dict[str, Any]] = {}
        for tid, tinfo in self.traits_map.items():
            self.trait_lookup[tid] = tinfo
            self.trait_lookup.setdefault(_norm(tid), tinfo)
            if tinfo.get("name_en"):
                self.trait_lookup.setdefault(_norm(str(tinfo["name_en"])), tinfo)

        if cdragon:
            for tr in cdragon.get("_zh_data", {}).get("sets", {}).get(str(cdragon.get("set_number")), {}).get("traits", []):
                if isinstance(tr, dict) and tr.get("apiName") and tr.get("name"):
                    api = str(tr["apiName"])
                    rec = {"id": api, "name_cn": sync_tftable.clean_text(tr["name"]), "name_en": api}
                    self.traits_map.setdefault(api, rec)
                    self.trait_lookup[api] = rec
                    self.trait_lookup.setdefault(_norm(api), rec)
            for s_obj in sync_tftable._extract_cdragon_sets(cdragon.get("_zh_data") or {}):
                for tr in s_obj.get("traits", []):
                    if isinstance(tr, dict) and tr.get("apiName") and tr.get("name"):
                        api = str(tr["apiName"])
                        rec = {"id": api, "name_cn": sync_tftable.clean_text(tr["name"]), "name_en": api}
                        self.traits_map.setdefault(api, rec)
                        self.trait_lookup.setdefault(api, rec)
                        self.trait_lookup.setdefault(_norm(api), rec)

    def resolve_unit(self, riot_char_id: str, rarity: int | None = None) -> tuple[str, dict[str, Any]]:
        """返回 (canonical_uid, {"name_cn", "name_en", "cost", "icon_url"})。"""
        raw = riot_char_id.strip()
        if raw in self.unit_key_lookup:
            uid = self.unit_key_lookup[raw]
            u = self.active_units[uid]
            return uid, u

        norm_key = _norm(raw)
        if norm_key in self.unit_key_lookup:
            uid = self.unit_key_lookup[norm_key]
            self.unit_key_lookup[raw] = uid
            self.tf_id_to_api.setdefault(uid, raw)
            return uid, self.active_units[uid]

        # 从 CDragon 补录未在本地出现的新英雄
        cd_hit = None
        if self.cdragon:
            cd_hit = (
                self.cdragon.get("champions_by_api", {}).get(raw)
                or self.cdragon.get("champ_by_norm", {}).get(norm_key)
            )
        if cd_hit:
            info = {
                "id": raw,
                "apiName": cd_hit.get("apiName", raw),
                "name_cn": cd_hit.get("name_cn") or _strip_set_prefix(raw),
                "name_en": cd_hit.get("name_en") or _strip_set_prefix(raw),
                "cost": cd_hit.get("cost") or (rarity + 1 if isinstance(rarity, int) else 1),
                "traits": cd_hit.get("traits_cn") or [],
                "icon_url": cd_hit.get("icon_url") or "",
                "local_icon": f"icons/units/{raw}.png",
                "team_planner_code": cd_hit.get("team_planner_code", "000"),
            }
        else:
            existing_c = self.champions_by_api.get(raw) or {}
            inferred_cost = existing_c.get("cost") or (
                min(5, rarity + 1) if isinstance(rarity, int) and rarity >= 0 else 1
            )
            info = {
                "id": raw,
                "apiName": raw,
                "name_cn": existing_c.get("name_cn") or _strip_set_prefix(raw),
                "name_en": existing_c.get("name_en") or _strip_set_prefix(raw),
                "cost": inferred_cost,
                "traits": existing_c.get("traits_cn") or [],
                "icon_url": existing_c.get("icon_url") or "",
                "local_icon": f"icons/units/{raw}.png",
                "team_planner_code": existing_c.get("team_planner_code", "000"),
            }

        self.champions_by_api[raw] = {
            "apiName": info["apiName"],
            "name_cn": info["name_cn"],
            "name_en": info["name_en"],
            "cost": info["cost"],
            "traits_cn": info["traits"],
            "icon_url": info["icon_url"],
            "team_planner_code": info["team_planner_code"],
        }
        self.active_units[raw] = info
        self.unit_key_lookup[raw] = raw
        if info["name_cn"]:
            self.champ_name_to_api.setdefault(info["name_cn"], raw)
        return raw, info

    def resolve_item(self, riot_item_id: str) -> str:
        """将 Riot itemName 对齐到 meta_stats.items.completed 键，缺失时从 CDragon 补录。"""
        raw = riot_item_id.strip()
        if raw in self.item_key_lookup:
            return self.item_key_lookup[raw]

        norm_key = _norm(raw)
        if norm_key in self.item_key_lookup:
            canon = self.item_key_lookup[norm_key]
            self.item_key_lookup[raw] = canon
            return canon

        # 若既在 components 里也是散件，直接保留原 ID
        if raw in self.components:
            return raw

        cd_hit = None
        if self.cdragon:
            cd_hit = (
                self.cdragon.get("items_by_api", {}).get(raw)
                or self.cdragon.get("items_by_norm", {}).get(norm_key)
            )
        if cd_hit:
            comp_list = [str(c) for c in (cd_hit.get("composition") or []) if c]
            comp_cn = [
                self.components[c]["name_cn"] if c in self.components else c
                for c in comp_list
            ]
            self.completed_items[raw] = {
                "id": raw,
                "apiName": cd_hit.get("apiName", raw),
                "name_cn": cd_hit.get("name_cn") or _strip_set_prefix(raw),
                "name_en": cd_hit.get("name_en") or _strip_set_prefix(raw),
                "composition": comp_list,
                "composition_cn": comp_cn,
                "icon_url": cd_hit.get("icon_url") or "",
                "local_icon": f"icons/completed_items/{raw}.png",
            }
            if len(comp_list) == 2 and raw not in self.item_recipes:
                self.item_recipes[raw] = comp_list
                combo = "+".join(sorted(comp_list))
                self.items_section.setdefault("recipe_lookup", {}).setdefault(combo, []).append(raw)
        else:
            self.completed_items[raw] = {
                "id": raw,
                "apiName": raw,
                "name_cn": _strip_set_prefix(raw),
                "name_en": _strip_set_prefix(raw),
                "composition": [],
                "composition_cn": [],
                "icon_url": "",
                "local_icon": f"icons/completed_items/{raw}.png",
            }
        self.item_key_lookup[raw] = raw
        return raw

    def resolve_augment(self, riot_aug_id: str) -> str:
        """将 Riot augment apiName 对齐到 meta_stats.augments.by_id 键，缺失时从 CDragon 补录。"""
        raw = riot_aug_id.strip()
        if raw in self.aug_key_lookup:
            return self.aug_key_lookup[raw]

        norm_key = _norm(raw)
        if norm_key in self.aug_key_lookup:
            canon = self.aug_key_lookup[norm_key]
            self.aug_key_lookup[raw] = canon
            return canon

        cd_hit = None
        if self.cdragon:
            cd_hit = (
                self.cdragon.get("augments_by_api", {}).get(raw)
                or self.cdragon.get("augments_by_norm", {}).get(norm_key)
            )
        tier = None
        if "tier1" in raw.lower() or "silver" in raw.lower():
            tier = 1
        elif "tier3" in raw.lower() or "prismatic" in raw.lower():
            tier = 3

        if cd_hit:
            self.aug_by_id[raw] = {
                "id": raw,
                "apiName": cd_hit.get("apiName", raw),
                "name_cn": cd_hit.get("name_cn") or _strip_set_prefix(raw),
                "name_en": cd_hit.get("name_en") or _strip_set_prefix(raw),
                "tier": tier,
                "tier_label": sync_tftable.TIER_LABELS.get(tier, "未知") if tier else "未知",
                "desc_cn": cd_hit.get("desc_cn") or "",
                "desc_en": "",
                "icon_url": cd_hit.get("icon_url") or "",
                "fallback_icon_url": "",
                "local_icon": f"icons/augments/{raw}.png",
                "related_slugs": [],
            }
        else:
            self.aug_by_id[raw] = {
                "id": raw,
                "apiName": raw,
                "name_cn": _strip_set_prefix(raw),
                "name_en": _strip_set_prefix(raw),
                "tier": tier,
                "tier_label": "未知",
                "desc_cn": "",
                "desc_en": "",
                "icon_url": "",
                "fallback_icon_url": "",
                "local_icon": f"icons/augments/{raw}.png",
                "related_slugs": [],
            }
        self.aug_key_lookup[raw] = raw
        return raw

    def get_trait_cn(self, riot_trait_id: str) -> str:
        tinfo = self.trait_lookup.get(riot_trait_id) or self.trait_lookup.get(_norm(riot_trait_id))
        if tinfo and tinfo.get("name_cn"):
            cn = str(tinfo["name_cn"])
            if sync_tftable._has_cjk(cn):
                return cn
            return sync_tftable.translate_trait_cn(riot_trait_id, cn)
        return sync_tftable.translate_trait_cn(riot_trait_id, _strip_set_prefix(riot_trait_id))


def _extract_participant_snapshot(p: dict[str, Any], resolver: EntityResolver) -> dict[str, Any] | None:
    placement = p.get("placement")
    if not isinstance(placement, int) or placement <= 0:
        return None

    # 解析激活羁绊
    active_traits: list[tuple[int, int, str]] = []
    for tr in p.get("traits") or []:
        if not isinstance(tr, dict):
            continue
        tname = str(tr.get("name") or "").strip()
        style = int(tr.get("style") or 0)
        tier_cur = int(tr.get("tier_current") or 0)
        num_units = int(tr.get("num_units") or 0)
        if not tname or (style <= 0 and tier_cur <= 0):
            continue
        active_traits.append((style, num_units, tname))
    active_traits.sort(key=lambda x: (x[0], x[1]), reverse=True)
    trait_ids = [t[2] for t in active_traits]

    # 解析上场弈子与真实 `itemNames`
    parsed_units: list[dict[str, Any]] = []
    for u in p.get("units") or []:
        if not isinstance(u, dict):
            continue
        char_id = str(u.get("character_id") or "").strip()
        if not char_id:
            continue
        rarity = u.get("rarity") if isinstance(u.get("rarity"), int) else None
        uid, uinfo = resolver.resolve_unit(char_id, rarity=rarity)
        raw_items = [str(it).strip() for it in (u.get("itemNames") or []) if _is_valid_item_name(str(it).strip())]
        canon_items = [resolver.resolve_item(it) for it in raw_items][:3]
        star_tier = int(u.get("tier") or 1)
        unit_cost = int(uinfo.get("cost") or 1)
        parsed_units.append(
            {
                "uid": uid,
                "cost": unit_cost,
                "stars": star_tier,
                "items": canon_items,
            }
        )

    if not parsed_units:
        return None

    # 识别主C（装备件数 -> 3星权重 -> 费用）
    carries_sorted = sorted(
        parsed_units,
        key=lambda u: (len(u["items"]), 1 if u["stars"] >= 3 else 0, u["cost"]),
        reverse=True,
    )
    primary_carry = carries_sorted[0]

    # 解析真实选用的海克斯（注：Riot Set 19 Unreal Match-v1 暂未下发 augments 字段时自然为空）
    raw_augs = p.get("augments") or p.get("augmentNames") or p.get("hextech_augments") or []
    aug_ids = [resolver.resolve_augment(str(a)) for a in raw_augs if str(a).strip()]

    return {
        "placement": placement,
        "traits": trait_ids,
        "active_trait_tuples": active_traits,
        "units": parsed_units,
        "unit_set": {u["uid"] for u in parsed_units},
        "primary_carry": primary_carry["uid"],
        "augments": aug_ids,
    }


def aggregate_riot_matches(
    matches: list[dict[str, Any]],
    resolver: EntityResolver,
    existing_comps: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """
    聚合高分局全部对局数据：
    1) 对 `placement <= 4` 的前四阵容聚类，提取最常上场阵容、核心英雄真实三件套与高频海克斯；
    2) 用全部 8 名玩家统计每个阵容聚类与每个海克斯的真实 AVP / 前四率 / 吃鸡率。
    """
    all_snapshots: list[dict[str, Any]] = []
    aug_placements: dict[str, list[int]] = defaultdict(list)

    for m in matches:
        info = m.get("info") or {}
        for p in info.get("participants") or []:
            if not isinstance(p, dict):
                continue
            snap = _extract_participant_snapshot(p, resolver)
            if not snap:
                continue
            all_snapshots.append(snap)
            for aug_id in snap["augments"]:
                aug_placements[aug_id].append(snap["placement"])

    top4_snaps = [s for s in all_snapshots if s["placement"] <= 4]
    if not top4_snaps:
        return [], {}

    # 1) 构建前四名阵容原型聚类（按 主C + 主羁绊 聚类，再合并同主C且 >=5 核心棋子重合的簇）
    raw_clusters: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for snap in top4_snaps:
        # 优先选择人数 >= 2 的高阶羁绊作为主羁绊标签
        multi_traits = [t for t in snap["active_trait_tuples"] if t[1] >= 2]
        main_trait = multi_traits[0][2] if multi_traits else (snap["traits"][0] if snap["traits"] else "")
        key = (snap["primary_carry"], main_trait)
        raw_clusters[key].append(snap)

    # 过滤单场偶然残阵后保留常见聚类（若样本偏少则保留 >=1 场的主流簇）
    cluster_items = sorted(raw_clusters.items(), key=lambda kv: len(kv[1]), reverse=True)
    merged_clusters: list[dict[str, Any]] = []
    for (carry_uid, main_trait), members in cluster_items:
        unit_counts = Counter(u["uid"] for s in members for u in s["units"])
        core_set = {uid for uid, _ in unit_counts.most_common(7)}

        merged_into = None
        for existing in merged_clusters:
            if existing["primary_carry"] == carry_uid and len(existing["core_set"] & core_set) >= 5:
                merged_into = existing
                break
        if merged_into is not None:
            merged_into["top4_members"].extend(members)
            if main_trait and main_trait not in merged_into["traits_seen"]:
                merged_into["traits_seen"][main_trait] += len(members)
            uc2 = Counter(u["uid"] for s in merged_into["top4_members"] for u in s["units"])
            merged_into["core_set"] = {uid for uid, _ in uc2.most_common(7)}
        else:
            merged_clusters.append(
                {
                    "primary_carry": carry_uid,
                    "main_trait": main_trait,
                    "traits_seen": Counter({main_trait: len(members)}) if main_trait else Counter(),
                    "top4_members": list(members),
                    "core_set": core_set,
                }
            )

    # 2) 用全 8 名对局样本回填每套阵容的真实 AVP / 前四率 / 吃鸡率
    comp_all_placements: list[list[int]] = [[] for _ in merged_clusters]
    for snap in all_snapshots:
        best_idx = -1
        best_score = 0
        for idx, cl in enumerate(merged_clusters):
            overlap = len(snap["unit_set"] & cl["core_set"])
            if snap["primary_carry"] in snap["unit_set"] and cl["primary_carry"] == snap["primary_carry"]:
                score = overlap * 2 + (2 if cl["main_trait"] in snap["traits"] else 0)
                if overlap >= 4 and score > best_score:
                    best_score = score
                    best_idx = idx
            elif overlap >= 6 and overlap * 2 > best_score:
                best_score = overlap * 2
                best_idx = idx
        if best_idx >= 0:
            comp_all_placements[best_idx].append(snap["placement"])

    # 继承 TFTable 已有阵容的官方站位坐标（仅在核心一致时透传，绝不编造）
    tftable_by_carry: list[dict[str, Any]] = []
    for c in existing_comps or []:
        if c.get("board_positions"):
            tftable_by_carry.append(c)

    # 3) 生成兼容 recommender.py / main_overlay.py 的标准 compositions 列表
    used_slugs: set[str] = set()
    used_names_cn: Counter[str] = Counter()
    compositions: list[dict[str, Any]] = []

    for idx, cl in enumerate(merged_clusters):
        top4_list = cl["top4_members"]
        if len(all_snapshots) >= 80 and len(top4_list) < 2 and len(compositions) >= 12:
            continue

        placements = comp_all_placements[idx] or [s["placement"] for s in top4_list]
        games = len(placements)
        avp = round(sum(placements) / games, 3)
        win_pct = round(sum(1 for pl in placements if pl == 1) / games * 100.0, 2)
        top4_pct = round(sum(1 for pl in placements if pl <= 4) / games * 100.0, 2)

        unit_freq = Counter(u["uid"] for s in top4_list for u in s["units"])
        top_units = [uid for uid, _ in unit_freq.most_common(8)]

        trait_freq = Counter(t for s in top4_list for t in s["traits"])
        top_traits = [t for t, _ in trait_freq.most_common(4)]

        # 统计每个核心英雄的真实出场装备 (`itemNames`) 与 3 件套组合 (Trio)
        unit_item_counts: dict[str, Counter[str]] = defaultdict(Counter)
        unit_trio_counts: dict[str, Counter[tuple[str, ...]]] = defaultdict(Counter)
        unit_equipped_games: Counter[str] = Counter()
        unit_star3_games: Counter[str] = Counter()

        for s in top4_list:
            for u in s["units"]:
                if not u["items"]:
                    continue
                uid = u["uid"]
                unit_equipped_games[uid] += 1
                if u["stars"] >= 3:
                    unit_star3_games[uid] += 1
                for it in u["items"]:
                    unit_item_counts[uid][it] += 1
                if len(u["items"]) == 3:
                    unit_trio_counts[uid][tuple(sorted(u["items"]))] += 1

        # 挑选装备出场最多的前 4 名核心英雄，主C排第一
        ranked_heroes = sorted(
            unit_equipped_games.keys(),
            key=lambda uid: (
                1 if uid == cl["primary_carry"] else 0,
                unit_star3_games[uid],
                sum(unit_item_counts[uid].values()),
            ),
            reverse=True,
        )[:4]

        carries_items: list[dict[str, Any]] = []
        rec_items_counter: Counter[str] = Counter()
        for h_idx, uid in enumerate(ranked_heroes):
            trios = unit_trio_counts[uid]
            if trios and trios.most_common(1)[0][1] >= 2:
                best_items = list(trios.most_common(1)[0][0])
            else:
                best_items = [it for it, _ in unit_item_counts[uid].most_common(3)]
            if not best_items:
                continue
            for it, cnt in unit_item_counts[uid].items():
                rec_items_counter[it] += cnt
            is_carry = uid == cl["primary_carry"] or h_idx == 0 or len(best_items) >= 3
            carries_items.append(
                {
                    "unit_id": uid,
                    "items": best_items[:3],
                    "is_carry": is_carry,
                    "role": "carry" if is_carry else "core",
                }
            )

        recommended_items = [it for it, _ in rec_items_counter.most_common(12)]
        aug_freq = Counter(a for s in top4_list for a in s["augments"])
        top_augs = [a for a, cnt in aug_freq.most_common(6) if cnt >= 1]

        carry_info = resolver.active_units.get(cl["primary_carry"], {})
        carry_cn = carry_info.get("name_cn") or _strip_set_prefix(cl["primary_carry"])
        carry_en = carry_info.get("name_en") or _strip_set_prefix(cl["primary_carry"])
        trait_cn = resolver.get_trait_cn(cl["main_trait"]) if cl["main_trait"] else ""

        base_name_cn = f"{trait_cn}{carry_cn}" if trait_cn and used_names_cn[carry_cn] > 0 else carry_cn
        if used_names_cn[base_name_cn] > 0 and trait_cn:
            base_name_cn = f"{trait_cn}·{carry_cn}"
        used_names_cn[carry_cn] += 1
        used_names_cn[base_name_cn] += 1

        raw_slug = re.sub(r"[^a-z0-9_]+", "_", f"{_norm(cl['main_trait'])}_{_norm(cl['primary_carry'])}".strip("_"))
        slug = raw_slug or f"riot_comp_{idx + 1}"
        if slug in used_slugs:
            slug = f"{slug}_{idx + 1}"
        used_slugs.add(slug)

        # 若原 TFTable 库中同阵容有真实站位坐标则继承，否则留空不编造
        inherited_positions: list[dict[str, Any]] = []
        comp_unit_set = set(top_units)
        for old_c in tftable_by_carry:
            old_units = set(old_c.get("units") or [])
            if cl["primary_carry"] in old_units and len(comp_unit_set & old_units) >= 5:
                inherited_positions = list(old_c.get("board_positions") or [])
                break

        note_line = (
            f"基于 NA 王者/宗师 {games} 场真实对局统计：前四率 {top4_pct:.1f}% · 吃鸡率 {win_pct:.1f}%"
        )

        comp_entry = {
            "slug": slug,
            "name_cn": base_name_cn,
            "name_en": f"{_strip_set_prefix(cl['main_trait'])} {carry_en}".strip(),
            "comp_cost": carry_info.get("cost"),
            "avp": avp,
            "win_share_pct": win_pct,
            "top4_share_pct": top4_pct,
            "games": games,
            "top4_count": sum(1 for pl in placements if pl <= 4),
            "win_count": sum(1 for pl in placements if pl == 1),
            "units": top_units,
            "recommended_items": recommended_items,
            "carries_items": carries_items,
            "board_positions": inherited_positions,
            "augments": top_augs,
            "traits": top_traits,
            "notes": [note_line],
        }
        compositions.append(comp_entry)

        # 回填海克斯与阵容关联 slug
        for aug_id in top_augs:
            aug_rec = resolver.aug_by_id.get(aug_id)
            if aug_rec:
                rel = aug_rec.setdefault("related_slugs", [])
                if slug not in rel:
                    rel.append(slug)

    compositions.sort(key=lambda c: (c["avp"] if c.get("avp") is not None else 99.0, -(c.get("games") or 0)))

    # 4) 统计真实海克斯 AVP / 前四率 / 吃鸡率 并写回 augments.by_id
    aug_stats: dict[str, dict[str, Any]] = {}
    for aug_id, pls in aug_placements.items():
        cnt = len(pls)
        aug_avp = round(sum(pls) / cnt, 2)
        aug_top4 = round(sum(1 for x in pls if x <= 4) / cnt * 100.0, 1)
        aug_win = round(sum(1 for x in pls if x == 1) / cnt * 100.0, 1)
        aug_stats[aug_id] = {
            "games": cnt,
            "avp": aug_avp,
            "top4_rate": aug_top4,
            "win_rate": aug_win,
        }
        if aug_id in resolver.aug_by_id:
            resolver.aug_by_id[aug_id].update(aug_stats[aug_id])

    return compositions[:36], aug_stats


# ---------------------------------------------------------------------------
# 4. 主同步流程：写入 data/meta_stats.json 并补全缺失图标
# ---------------------------------------------------------------------------

def sync_from_riot(
    api_key: str,
    top_players: int = 30,
    matches_per_player: int = 5,
    max_matches: int = 65,
    cdragon_patch: str = "latest",
    save_raw: bool = False,
    from_raw: bool = False,
    offline_cdragon: bool = False,
    merge_mode: str = "replace",
    progress_cb: Any = None,
) -> dict[str, Any]:
    def notify(msg: str) -> None:
        print(msg)
        if progress_cb is not None:
            try:
                progress_cb(msg)
            except Exception:
                pass

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    ICONS_ITEMS_DIR.mkdir(parents=True, exist_ok=True)
    ICONS_COMPLETED_ITEMS_DIR.mkdir(parents=True, exist_ok=True)
    ICONS_AUGMENTS_DIR.mkdir(parents=True, exist_ok=True)
    ICONS_UNITS_DIR.mkdir(parents=True, exist_ok=True)

    if from_raw:
        if not RAW_RIOT_MATCHES_PATH.exists():
            raise FileNotFoundError(f"未找到离线原始对局缓存: {RAW_RIOT_MATCHES_PATH}")
        matches = json.loads(RAW_RIOT_MATCHES_PATH.read_text(encoding="utf-8"))
        notify(f"从本地缓存加载 {len(matches)} 场 Riot 对局...")
    else:
        client = RiotAPIClient(api_key=api_key)
        notify("正在拉取 NA1 王者/宗师榜单...")
        players = fetch_top_puuids(client, top_players=top_players)
        notify(f"正在拉取 {len(players)} 名高分玩家近期对局...")
        matches = fetch_recent_matches(
            client,
            players,
            matches_per_player=matches_per_player,
            max_matches=max_matches,
        )
        if save_raw:
            RAW_RIOT_MATCHES_PATH.write_text(json.dumps(matches, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"[OK] 已缓存原始对局数据 -> {RAW_RIOT_MATCHES_PATH}")

    if not matches:
        raise RuntimeError("未抓取到任何有效的标准排位对局。")

    set_nums = [
        int(m["info"]["tft_set_number"])
        for m in matches
        if isinstance(m.get("info", {}).get("tft_set_number"), int)
    ]
    detected_set = Counter(set_nums).most_common(1)[0][0] if set_nums else None
    print(f"[INFO] 检测到美服高分局当前赛季编号: Set {detected_set} (样本 {len(matches)} 场)")

    existing_meta, cdragon = _load_or_build_reference_data(
        detected_set_num=detected_set,
        cdragon_patch=cdragon_patch,
        offline_cdragon=offline_cdragon,
    )
    resolver = EntityResolver(existing_meta, cdragon)

    riot_comps, aug_stats = aggregate_riot_matches(
        matches,
        resolver,
        existing_comps=existing_meta.get("compositions"),
    )

    if merge_mode == "merge" and existing_meta.get("compositions"):
        seen_slugs = {c["slug"] for c in riot_comps}
        final_comps = list(riot_comps)
        for old_c in existing_meta["compositions"]:
            if old_c.get("slug") not in seen_slugs:
                final_comps.append(old_c)
    else:
        final_comps = riot_comps

    # 100% 补全海克斯与羁绊简体中文名称（消除遗留生硬英文名）
    for aid, ainfo in resolver.aug_by_id.items():
        if not sync_tftable._has_cjk(str(ainfo.get("name_cn", ""))):
            ainfo["name_cn"] = sync_tftable.translate_augment_cn(
                aid, str(ainfo.get("name_en") or ainfo.get("name_cn") or aid)
            )
    for tid, tinfo in resolver.traits_map.items():
        if not sync_tftable._has_cjk(str(tinfo.get("name_cn", ""))):
            tinfo["name_cn"] = sync_tftable.translate_trait_cn(
                tid, str(tinfo.get("name_en") or tinfo.get("name_cn") or tid)
            )

    # 更新 augments name_to_id
    aug_name_to_id = dict(existing_meta.get("augments", {}).get("name_to_id") or {})
    for aid, ainfo in resolver.aug_by_id.items():
        if ainfo.get("name_cn"):
            aug_name_to_id.setdefault(str(ainfo["name_cn"]), aid)

    meta_stats: dict[str, Any] = {
        "meta": {
            "source": "Riot Official API (NA1 Challenger/GM + AMERICAS Match-v1) + CommunityDragon",
            "synced_at": datetime.now(timezone.utc).isoformat(),
            "set_key": f"set{detected_set}" if detected_set else existing_meta.get("meta", {}).get("set_key", "set19"),
            "cdragon_patch": cdragon.get("_patch") if cdragon else existing_meta.get("meta", {}).get("cdragon_patch", "pbe"),
            "cdragon_set": cdragon.get("set_number") if cdragon else detected_set,
            "riot_match_count": len(matches),
            "riot_augment_stats_count": len(aug_stats),
            "counts": {
                "compositions": len(final_comps),
                "augments": len(resolver.aug_by_id),
                "components": len(resolver.components),
                "item_recipes": len(resolver.item_recipes),
                "champions": len(resolver.active_units) or len(resolver.champions_by_api),
                "search_tokens": len(existing_meta.get("search_index", {}).get("tokens", [])),
            },
        },
        "compositions": final_comps,
        "augments": {
            "name_to_id": aug_name_to_id,
            "by_id": resolver.aug_by_id,
        },
        "items": {
            "components": resolver.components,
            "completed": resolver.completed_items,
            "item_recipes": resolver.item_recipes,
            "recipe_lookup": resolver.items_section.get("recipe_lookup") or {},
        },
        "champions": {
            "name_to_api": resolver.champ_name_to_api,
            "tf_id_to_api": resolver.tf_id_to_api,
            "by_api": resolver.champions_by_api,
            "active_units": resolver.active_units,
        },
        "traits": resolver.traits_map,
        "search_index": existing_meta.get("search_index") or {"tokens": [], "entity_to_slugs": {}},
    }

    sync_tftable.save_json(META_STATS_PATH, meta_stats)
    print(
        f"[OK] Riot 高分局统计数据库已生成 -> {META_STATS_PATH}\n"
        f"     对局样本: {len(matches)} 场 | 阵容: {len(final_comps)} 套 | "
        f"含胜率海克斯: {len(aug_stats)} 个 | 英雄库: {len(resolver.active_units)} 位"
    )

    # 若联网且存在缺漏图标，并发补齐散件/成装/英雄/海克斯 PNG
    if not offline_cdragon and cdragon:
        dl_session = sync_tftable.create_http_session()
        missing_comp_items = {
            k: v
            for k, v in resolver.completed_items.items()
            if v.get("icon_url") and not (ICONS_COMPLETED_ITEMS_DIR / f"{k}.png").exists()
        }
        if missing_comp_items:
            print(f"[INFO] 正在补充下载缺失成装图标 ({len(missing_comp_items)}张)...")
            sync_tftable.download_icons_batch(
                dl_session, missing_comp_items, ICONS_COMPLETED_ITEMS_DIR, force=False, verbose_ok=False
            )
        missing_units = {
            k: v
            for k, v in resolver.active_units.items()
            if v.get("icon_url") and not (ICONS_UNITS_DIR / f"{k}.png").exists()
        }
        if missing_units:
            print(f"[INFO] 正在补充下载缺失英雄头像 ({len(missing_units)}张)...")
            sync_tftable.download_icons_batch(
                dl_session, missing_units, ICONS_UNITS_DIR, force=False, verbose_ok=False
            )
        missing_augs = {
            k: v
            for k, v in resolver.aug_by_id.items()
            if v.get("icon_url") and not (ICONS_AUGMENTS_DIR / f"{k}.png").exists()
        }
        if missing_augs:
            print(f"[INFO] 正在补充下载缺失海克斯图标 ({len(missing_augs)}张)...")
            sync_tftable.download_icons_batch(
                dl_session, missing_augs, ICONS_AUGMENTS_DIR, force=False, verbose_ok=False
            )

    if final_comps:
        print("\n=== 美服王者/宗师 Top 5 热门强势阵容 ===")
        for i, c in enumerate(final_comps[:5], start=1):
            carries_str = ", ".join(
                f"{resolver.active_units.get(ci['unit_id'], {}).get('name_cn', ci['unit_id'])}"
                f"({'/'.join(resolver.completed_items.get(it, {}).get('name_cn', it) for it in ci['items'])})"
                for ci in c.get("carries_items", [])[:2]
            )
            print(
                f"  #{i} {c['name_cn']} | AVP {c['avp']:.2f} | 前四 {c['top4_share_pct']}% | "
                f"吃鸡 {c['win_share_pct']}% ({c['games']}场) | 核心装: {carries_str}"
            )

    if aug_stats:
        top_augs = sorted(
            ((aid, st) for aid, st in aug_stats.items() if st["games"] >= 2),
            key=lambda x: (x[1]["avp"], -x[1]["games"]),
        )[:5]
        if top_augs:
            print("\n=== 美服王者/宗师 Top 5 真实高胜率海克斯 (样本>=2) ===")
            for aid, st in top_augs:
                nm = resolver.aug_by_id.get(aid, {}).get("name_cn", aid)
                print(
                    f"  ★ {nm} ({aid}) | AVP {st['avp']:.2f} | 前四率 {st['top4_rate']}% | 样本 {st['games']} 次"
                )

    return meta_stats


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Riot 官方接口同步 NA 王者/宗师真实对局统计")
    parser.add_argument("--api-key", default=None, help="Riot Development/Production API Key (或设 RIOT_API_KEY)")
    parser.add_argument("--save-key", action="store_true", help="将 API Key 保存至本地 data/riot_config.json")
    parser.add_argument("--top-players", type=int, default=30, help="抽取王者/宗师前 N 名高分玩家 (默认 30)")
    parser.add_argument("--matches-per-player", type=int, default=5, help="每名玩家拉取最近几场对局 ID (默认 5)")
    parser.add_argument("--max-matches", type=int, default=65, help="最多抓取几场去重后的完整对局 (默认 65，约 97 次请求)")
    parser.add_argument("--cdragon-patch", default="latest", help="CommunityDragon 翻译版本号 (默认 latest，自动回退 pbe)")
    parser.add_argument("--merge-mode", choices=("replace", "merge"), default="replace", help="replace 用 Riot 数据替换榜单，merge 保留未出现旧阵容")
    parser.add_argument("--save-raw", action="store_true", help="缓存原始对局 JSON 至 data/raw_riot_matches.json")
    parser.add_argument("--from-raw", action="store_true", help="跳过网络请求，直接基于 data/raw_riot_matches.json 离线重算")
    parser.add_argument("--offline-cdragon", action="store_true", help="跳过联网拉取 CDragon，仅用本地 meta_stats.json")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    try:
        key = "" if args.from_raw else resolve_api_key(args.api_key, save_key=args.save_key)
        sync_from_riot(
            api_key=key,
            top_players=args.top_players,
            matches_per_player=args.matches_per_player,
            max_matches=args.max_matches,
            cdragon_patch=args.cdragon_patch,
            save_raw=args.save_raw,
            from_raw=args.from_raw,
            offline_cdragon=args.offline_cdragon,
            merge_mode=args.merge_mode,
        )
    except Exception as err:
        print(f"[ERROR] Riot 同步失败: {err}", file=sys.stderr)
        sys.exit(1)
