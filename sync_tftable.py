"""
阶段一：TFTable 真实抓包接口同步与本地建库模块 (sync_tftable.py)

功能：
1. 动态发现 TFTable (https://tftable.cc) 的 Next.js buildId 及带哈希的静态 JSON 路径：
   - 阵容榜单与统计 : /_next/data/{buildId}/meta.json
     读取 pageProps.compositionCards 与 pageProps.metaStats (winShare / top4Share)
   - 成装合成配方   : /data/__shared/item-recipes.<hash>.json (itemRecipes)
   - 海克斯库       : /en/__shared/set19/entity-augments.<hash>.json (含 icon 路径与 tier)
   - 实体关联索引   : /en/__search/index.<hash>.json (searchTokens: entityId, type, slugs)
   - 辅助实体对照   : 可选拉取 entity-units / entity-items / entity-traits 提升跨源对齐率
2. 请求 CommunityDragon (默认 --cdragon-patch pbe) 的 zh_cn.json 与 en_us.json，
   以 en_us 名称与 apiName 为桥梁，精准补全海克斯、装备及英雄的简体中文名称。
3. 并发下载全部基础散件图标至 icons/items/*.png，并并发下载本赛季全部海克斯图标
   (WebP 转无损 RGBA PNG) 至 icons/augments/*.png，供纯 OpenCV 模板匹配使用。
4. 清洗并输出统一的本地内存级静态数据库：data/meta_stats.json。

合规说明：纯公开静态资源同步，不读取游戏内存、不注入 DLL、不调用未授权本地进程接口。
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from io import BytesIO
import json
from pathlib import Path
import re
import sys
from typing import Any, Callable
from urllib.parse import urljoin

from PIL import Image, ImageStat
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

BASE_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
DATA_DIR = BASE_DIR / "data"
ICONS_ITEMS_DIR = BASE_DIR / "icons" / "items"
ICONS_COMPLETED_ITEMS_DIR = BASE_DIR / "icons" / "completed_items"
ICONS_AUGMENTS_DIR = BASE_DIR / "icons" / "augments"
ICONS_UNITS_DIR = BASE_DIR / "icons" / "units"
ICONS_TRAITS_DIR = BASE_DIR / "icons" / "traits"
META_STATS_PATH = DATA_DIR / "meta_stats.json"

TFTABLE_BASE = "https://tftable.cc"
CDRAGON_BASE = "https://raw.communitydragon.org"

DEFAULT_BUILD_ID = "M1kFcmOUys-UQ2S86O66v"
FALLBACK_HASHED_PATHS = {
    "item-recipes": "/data/__shared/item-recipes.4dabfc0b.json",
    "entity-augments": "/en/__shared/set19/entity-augments.06347ece.json",
    "search-index": "/en/__search/index.292c9c74.json",
    "entity-units": "/en/__shared/set19/entity-units.89a8ae5d.json",
    "entity-items": "/en/__shared/set19/entity-items.ea2be87b.json",
    "entity-traits": "/en/__shared/set19/entity-traits.ef76faa2.json",
}

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
HTML_TAG_RE = re.compile(r"<[^>]+>")
STANDARD_MUTATOR_RE = re.compile(r"^TFTSet(\d+)$")

TIER_LABELS = {1: "白银", 2: "黄金", 3: "棱彩"}
TIER_STR_MAP = {"silver": 1, "1": 1, "gold": 2, "2": 2, "prismatic": 3, "3": 3}


def create_http_session() -> requests.Session:
    """创建带重试机制的 HTTP 会话。"""
    session = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=0.8,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=20, pool_maxsize=20)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/html, image/webp, image/png, */*",
        }
    )
    return session


def clean_text(text: Any) -> str:
    """清洗文本中的 HTML 标签与多余空白。"""
    if text is None:
        return ""
    cleaned = HTML_TAG_RE.sub("", str(text))
    return " ".join(cleaned.split()).strip()


def normalize_token(raw_id: str) -> str:
    """将 DA_InfinityEdge / TFT_Item_InfinityEdge / DA_Sona19 / 英文名归一化以便跨源对齐。"""
    s = raw_id.strip()
    for prefix in ("DA_", "TFT_Item_", "TFT_Augment_"):
        if s.startswith(prefix):
            s = s[len(prefix) :]
            break
    s = re.sub(r"^(?:TFT)?\d+_(?:Item_|Augment_)?", "", s)
    s = re.sub(r"\d+$", "", s)
    return re.sub(r"[^a-z0-9]", "", s.lower())


def resolve_cdragon_icon_url(icon_path: str | None, patch: str = "pbe") -> str:
    """将 CommunityDragon 的 .tex/.dds 路径转换为可访问的 .png URL。"""
    if not icon_path:
        return ""
    rel = icon_path.strip().lstrip("/").lower()
    for ext in (".tex", ".dds"):
        if rel.endswith(ext):
            rel = rel[: -len(ext)] + ".png"
            break
    if not rel.endswith(".png"):
        rel += ".png"
    return f"{CDRAGON_BASE}/{patch}/game/{rel}"


def resolve_cdragon_icon_urls(champion: dict[str, Any], patch: str = "pbe") -> list[str]:
    """按 squareIcon / tileIcon / icon 顺序生成全部可用头像 URL。"""
    urls: list[str] = []
    for field_name in ("squareIcon", "tileIcon", "icon"):
        url = resolve_cdragon_icon_url(champion.get(field_name), patch)
        if url and url not in urls:
            urls.append(url)
    return urls


# ---------------------------------------------------------------------------
# 1. TFTable 动态路径发现与静态 JSON 拉取
# ---------------------------------------------------------------------------

def _extract_build_id_from_html(html: str) -> str | None:
    patterns = [
        r"/_next/data/([^/\"']+)/(?:meta|comps)\.json",
        r'"buildId"\s*:\s*"([^"]+)"',
        r"/_next/static/([A-Za-z0-9_-]{8,})/_buildManifest\.js",
    ]
    for pat in patterns:
        m = re.search(pat, html)
        if m:
            return m.group(1)
    return None


def _extract_hashed_paths_from_text(text: str, set_key: str) -> dict[str, str]:
    found: dict[str, str] = {}
    patterns = {
        "item-recipes": r"""["']((?:https?://[^"']+)?/?data/__shared/item-recipes\.[a-f0-9]+\.json)["']""",
        "entity-augments": rf"""["']((?:https?://[^"']+)?/?(?:en|zh)/__shared/{re.escape(set_key)}/entity-augments\.[a-f0-9]+\.json)["']""",
        "search-index": r"""["']((?:https?://[^"']+)?/?(?:en|zh)/__search/index\.[a-f0-9]+\.json)["']""",
        "entity-units": rf"""["']((?:https?://[^"']+)?/?(?:en|zh)/__shared/{re.escape(set_key)}/entity-units\.[a-f0-9]+\.json)["']""",
        "entity-items": rf"""["']((?:https?://[^"']+)?/?(?:en|zh)/__shared/{re.escape(set_key)}/entity-items\.[a-f0-9]+\.json)["']""",
        "entity-traits": rf"""["']((?:https?://[^"']+)?/?(?:en|zh)/__shared/{re.escape(set_key)}/entity-traits\.[a-f0-9]+\.json)["']""",
    }
    for key, pat in patterns.items():
        m = re.search(pat, text)
        if m:
            path = m.group(1)
            if not path.startswith(("http://", "https://", "/")):
                path = "/" + path
            found[key] = path
    return found


def discover_tftable_endpoints(
    session: requests.Session,
    set_key: str = "set19",
    scan_js_chunks: bool = True,
) -> tuple[str, dict[str, str]]:
    """请求 https://tftable.cc 动态提取 buildId 和带哈希的静态 JSON 路径。"""
    build_id: str | None = None
    discovered: dict[str, str] = {}
    html_pages: list[str] = []

    for page_path in ("/", "/meta", "/en/meta"):
        url = urljoin(TFTABLE_BASE, page_path)
        try:
            resp = session.get(url, timeout=20)
            if resp.status_code == 200 and resp.text:
                html_pages.append(resp.text)
                if not build_id:
                    build_id = _extract_build_id_from_html(resp.text)
                for k, v in _extract_hashed_paths_from_text(resp.text, set_key).items():
                    discovered.setdefault(k, v)
                if build_id and len(discovered) >= 3:
                    break
        except Exception as exc:
            print(f"[WARN] 请求页面 {url} 失败: {exc}")

    core_keys = ("item-recipes", "entity-augments", "search-index")
    if scan_js_chunks and html_pages and not all(k in discovered for k in core_keys):
        script_srcs: list[str] = []
        seen_src: set[str] = set()
        for html in html_pages:
            for src in re.findall(r"""src=["'](/_next/static/chunks/[^"']+\.js)["']""", html):
                if src not in seen_src:
                    seen_src.add(src)
                    script_srcs.append(src)

        for src in script_srcs[:12]:
            if all(k in discovered for k in core_keys):
                break
            try:
                js_resp = session.get(urljoin(TFTABLE_BASE, src), timeout=15)
                if js_resp.status_code == 200:
                    for k, v in _extract_hashed_paths_from_text(js_resp.text, set_key).items():
                        discovered.setdefault(k, v)
            except Exception:
                continue

    if not build_id:
        print(f"[WARN] 未从 HTML 提取到 buildId，回退使用基线值: {DEFAULT_BUILD_ID}")
        build_id = DEFAULT_BUILD_ID
    else:
        print(f"[OK] 动态获取 Next.js buildId: {build_id}")

    resolved_paths = dict(FALLBACK_HASHED_PATHS)
    for k, v in discovered.items():
        resolved_paths[k] = v
        print(f"[OK] 动态发现接口路径 [{k}]: {v}")

    return build_id, resolved_paths


def fetch_json_url(session: requests.Session, path_or_url: str) -> Any:
    url = path_or_url if path_or_url.startswith(("http://", "https://")) else urljoin(TFTABLE_BASE, path_or_url)
    print(f"[INFO] 拉取 TFTable JSON: {url}")
    resp = session.get(url, timeout=25)
    resp.raise_for_status()
    return resp.json()


def _extract_next_data_from_html(html: str) -> dict[str, Any] | None:
    m = re.search(
        r"""<script[^>]+id=["']__NEXT_DATA__["'][^>]*>(.*?)</script>""",
        html,
        re.DOTALL | re.IGNORECASE,
    )
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
        if isinstance(data, dict) and "props" in data and isinstance(data["props"], dict):
            return data["props"]
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def fetch_comp_detail_json(
    session: requests.Session,
    build_id: str,
    slug: str,
) -> tuple[str, dict[str, Any] | None]:
    """拉取单套阵容详细页 JSON（/_next/data/{buildId}/comps/{slug}.json 及回退）。"""
    candidate_urls = [
        f"{TFTABLE_BASE}/_next/data/{build_id}/comps/{slug}.json",
        f"{TFTABLE_BASE}/_next/data/{build_id}/en/comps/{slug}.json",
    ]
    for url in candidate_urls:
        try:
            resp = session.get(url, timeout=20)
            if resp.status_code == 200:
                payload = resp.json()
                if isinstance(payload, dict) and payload.get("pageProps"):
                    return slug, payload
        except Exception:
            continue

    # 回退解析 HTML 内嵌 __NEXT_DATA__
    for page_url in (f"{TFTABLE_BASE}/comps/{slug}", f"{TFTABLE_BASE}/en/comps/{slug}"):
        try:
            resp = session.get(page_url, timeout=20)
            if resp.status_code == 200 and resp.text:
                parsed = _extract_next_data_from_html(resp.text)
                if parsed and parsed.get("pageProps"):
                    return slug, parsed
        except Exception:
            continue

    return slug, None


def fetch_all_comp_details(
    session: requests.Session,
    build_id: str,
    slugs: list[str],
    max_workers: int = 8,
) -> dict[str, dict[str, Any]]:
    """并发拉取全部阵容详情页 JSON，提取每套阵容真实的核心出装与棋盘站位。"""
    unique_slugs = [s for s in dict.fromkeys(slugs) if s]
    details: dict[str, dict[str, Any]] = {}
    if not unique_slugs:
        return details

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(fetch_comp_detail_json, session, build_id, slug) for slug in unique_slugs]
        for fut in as_completed(futures):
            try:
                slug, payload = fut.result()
                if payload is not None:
                    details[slug] = payload
            except Exception:
                continue

    print(f"[OK] 并发拉取阵容详情完成: {len(details)}/{len(unique_slugs)} 套成功")
    return details


# ---------------------------------------------------------------------------
# 2. CommunityDragon 中文映射构建
# ---------------------------------------------------------------------------

def fetch_cdragon_json(session: requests.Session, locale: str, patch: str) -> dict[str, Any]:
    url = f"{CDRAGON_BASE}/{patch}/cdragon/tft/{locale}.json"
    print(f"[INFO] 正在拉取 CDragon ({patch}/{locale}): {url}")
    resp = session.get(url, timeout=35)
    resp.raise_for_status()
    return resp.json()


def _extract_cdragon_sets(raw_data: dict[str, Any]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    set_data = raw_data.get("setData")
    if isinstance(set_data, list):
        entries.extend(item for item in set_data if isinstance(item, dict))
    elif isinstance(set_data, dict):
        for key, val in set_data.items():
            if isinstance(val, dict):
                entry = dict(val)
                entry.setdefault("mutator", key)
                entries.append(entry)

    if not entries and isinstance(raw_data.get("sets"), dict):
        for key, val in raw_data["sets"].items():
            if isinstance(val, dict):
                entry = dict(val)
                if key.isdigit():
                    entry.setdefault("number", int(key))
                    entry.setdefault("mutator", f"TFTSet{key}")
                entries.append(entry)
    return entries


def detect_cdragon_set(raw_data: dict[str, Any], target_set_num: int | None = None) -> dict[str, Any]:
    entries = [e for e in _extract_cdragon_sets(raw_data) if e.get("champions")]
    if not entries:
        return {}

    def get_num(entry: dict[str, Any]) -> int:
        num = entry.get("number")
        if isinstance(num, int):
            return num
        m = STANDARD_MUTATOR_RE.match(str(entry.get("mutator", "")))
        return int(m.group(1)) if m else -1

    if target_set_num is not None:
        for e in entries:
            if get_num(e) == target_set_num and STANDARD_MUTATOR_RE.match(str(e.get("mutator", ""))):
                return e
        for e in entries:
            if get_num(e) == target_set_num:
                return e

    standard = [e for e in entries if STANDARD_MUTATOR_RE.match(str(e.get("mutator", "")))]
    pool = standard if standard else entries
    return max(pool, key=get_num)


def build_cdragon_lookups(
    zh_data: dict[str, Any],
    en_data: dict[str, Any] | None,
    set_num_hint: int | None,
    patch: str,
) -> dict[str, Any]:
    en_item_names: dict[str, str] = {}
    en_champ_names: dict[str, str] = {}
    if en_data:
        for it in en_data.get("items", []):
            if it.get("apiName") and it.get("name"):
                en_item_names[str(it["apiName"])] = clean_text(it["name"])
        en_set = detect_cdragon_set(en_data, set_num_hint)
        for ch in en_set.get("champions", []):
            if ch.get("apiName") and ch.get("name"):
                en_champ_names[str(ch["apiName"])] = clean_text(ch["name"])

    items_by_api: dict[str, dict[str, Any]] = {}
    items_by_norm: dict[str, dict[str, Any]] = {}
    augments_by_api: dict[str, dict[str, Any]] = {}
    augments_by_norm: dict[str, dict[str, Any]] = {}

    # 1) 优先索引 CDragon 顶层 augments 列表/字典（若存在），直接读取每条自带的 name 与 icon
    raw_cd_augments = zh_data.get("augments")
    en_aug_names: dict[str, str] = {}
    if en_data and isinstance(en_data.get("augments"), (list, dict)):
        en_aug_iter = (
            en_data["augments"].values()
            if isinstance(en_data["augments"], dict)
            else en_data["augments"]
        )
        for aug in en_aug_iter:
            if isinstance(aug, dict) and aug.get("apiName") and aug.get("name"):
                en_aug_names[str(aug["apiName"])] = clean_text(aug["name"])

    def _index_cd_augment(obj: dict[str, Any]) -> None:
        api = str(obj.get("apiName") or obj.get("id") or "").strip()
        if not api:
            return
        name_zh = clean_text(obj.get("name"))
        name_en = en_aug_names.get(api) or en_item_names.get(api, "")
        icon_url = resolve_cdragon_icon_url(obj.get("icon"), patch)
        rec = {
            "apiName": api,
            "name_cn": name_zh,
            "name_en": name_en or api,
            "desc_cn": clean_text(obj.get("desc")),
            "icon_url": icon_url,
        }
        augments_by_api[api] = rec
        if name_zh:
            augments_by_norm[normalize_token(api)] = rec
            if name_en:
                augments_by_norm[normalize_token(name_en)] = rec

    if isinstance(raw_cd_augments, list):
        for aug in raw_cd_augments:
            if isinstance(aug, dict):
                _index_cd_augment(aug)
    elif isinstance(raw_cd_augments, dict):
        for aug in raw_cd_augments.values():
            if isinstance(aug, dict):
                _index_cd_augment(aug)

    for it in zh_data.get("items", []):
        api = str(it.get("apiName", "")).strip()
        if not api:
            continue
        name_zh = clean_text(it.get("name"))
        name_en = en_item_names.get(api, "")
        icon_url = resolve_cdragon_icon_url(it.get("icon"), patch)
        record = {
            "apiName": api,
            "name_cn": name_zh,
            "name_en": name_en or api,
            "desc_cn": clean_text(it.get("desc")),
            "composition": it.get("composition") or [],
            "icon_url": icon_url,
        }
        icon_lower = str(it.get("icon", "")).lower()
        is_aug = "Augment" in api or "/augments/" in icon_lower or "augment" in icon_lower

        if is_aug:
            if api not in augments_by_api:
                augments_by_api[api] = record
            if name_zh:
                augments_by_norm.setdefault(normalize_token(api), record)
                if name_en:
                    augments_by_norm.setdefault(normalize_token(name_en), record)
        else:
            items_by_api[api] = record
            items_by_norm.setdefault(normalize_token(api), record)
            if name_en:
                items_by_norm.setdefault(normalize_token(name_en), record)

    # 补充索引当前赛季 setData.augments 内自带 dict 条目
    zh_set_early = detect_cdragon_set(zh_data, set_num_hint)
    for aug in zh_set_early.get("augments", []):
        if isinstance(aug, dict):
            _index_cd_augment(aug)

    zh_set = detect_cdragon_set(zh_data, set_num_hint)
    champions_by_api: dict[str, dict[str, Any]] = {}
    champ_name_to_api: dict[str, str] = {}
    champ_by_norm: dict[str, dict[str, Any]] = {}

    # 先按历史赛季由旧到新录入兜底中文名，再由当前目标赛季覆盖，提升跨赛季返场英雄中文命中率
    all_zh_sets = sorted(
        (s for s in _extract_cdragon_sets(zh_data) if s.get("champions")),
        key=lambda s: int(s["number"]) if isinstance(s.get("number"), int) else 0,
    )
    en_champ_by_api_all: dict[str, str] = {}
    if en_data:
        for es in _extract_cdragon_sets(en_data):
            for ch in es.get("champions", []):
                if ch.get("apiName") and ch.get("name"):
                    en_champ_by_api_all[str(ch["apiName"])] = clean_text(ch["name"])

    for s_obj in all_zh_sets:
        if s_obj is zh_set:
            continue
        for ch in s_obj.get("champions", []):
            api = str(ch.get("apiName", "")).strip()
            name_zh = clean_text(ch.get("name"))
            if not api or not name_zh or not ch.get("traits"):
                continue
            name_en = en_champ_by_api_all.get(api, api)
            rec = {
                "apiName": api,
                "name_cn": name_zh,
                "name_en": name_en,
                "cost": ch.get("cost"),
                "traits_cn": [],
                "icon_url": resolve_cdragon_icon_url(ch.get("tileIcon") or ch.get("icon"), patch),
                "fallback_urls": resolve_cdragon_icon_urls(ch, patch),
            }
            champ_by_norm[normalize_token(api)] = rec
            champ_by_norm[normalize_token(name_en)] = rec

    trait_zh_map: dict[str, str] = {}
    for tr in zh_set.get("traits", []):
        if tr.get("apiName") and tr.get("name"):
            trait_zh_map[str(tr["apiName"])] = clean_text(tr["name"])
        if tr.get("name"):
            trait_zh_map[clean_text(tr["name"])] = clean_text(tr["name"])

    for ch in zh_set.get("champions", []):
        api = str(ch.get("apiName", "")).strip()
        name_zh = clean_text(ch.get("name"))
        raw_traits = ch.get("traits") or []
        cost = ch.get("cost")
        if not api or not name_zh or not raw_traits:
            continue
        if not isinstance(cost, int) or cost < 1 or cost > 7:
            continue
        name_en = en_champ_names.get(api, api)
        record = {
            "apiName": api,
            "name_cn": name_zh,
            "name_en": name_en,
            "cost": cost,
            "traits_cn": [trait_zh_map.get(str(t), clean_text(t)) for t in raw_traits],
            "icon_url": (
                resolve_cdragon_icon_url(ch.get("tileIcon") or ch.get("icon"), patch)
            ),
            "fallback_urls": resolve_cdragon_icon_urls(ch, patch),
        }
        champions_by_api[api] = record
        champ_name_to_api[name_zh] = api
        champ_by_norm[normalize_token(api)] = record
        champ_by_norm[normalize_token(name_en)] = record

    return {
        "set_number": zh_set.get("number"),
        "mutator": zh_set.get("mutator", ""),
        "items_by_api": items_by_api,
        "items_by_norm": items_by_norm,
        "augments_by_api": augments_by_api,
        "augments_by_norm": augments_by_norm,
        "champions_by_api": champions_by_api,
        "champ_name_to_api": champ_name_to_api,
        "champ_by_norm": champ_by_norm,
    }


# ---------------------------------------------------------------------------
# 3. 解析 TFTable 真实接口并建库
# ---------------------------------------------------------------------------

def _to_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return round(float(val), 3)
    except (TypeError, ValueError):
        return None


def _parse_share_section(share_obj: Any) -> tuple[dict[str, float], dict[str, int]]:
    """
    解析 metaStats.winShare / top4Share 结构：
    真实结构为 {"sample_size": 246627, "compositions": [{"slug": "...", "wins": 4253}, ...]}。
    同时兼容 dict 格式。返回 (slug -> share_pct, slug -> raw_count)。
    """
    if not isinstance(share_obj, dict):
        return {}, {}

    comps = share_obj.get("compositions")
    sample_size = share_obj.get("sample_size")
    pct_map: dict[str, float] = {}
    count_map: dict[str, int] = {}

    if isinstance(comps, list):
        total_wins = sum(int(item.get("wins", 0)) for item in comps if isinstance(item, dict))
        denom = float(sample_size) if isinstance(sample_size, (int, float)) and sample_size > 0 else float(total_wins or 1)
        for item in comps:
            if not isinstance(item, dict) or not item.get("slug"):
                continue
            slug = str(item["slug"]).strip()
            wins = int(item.get("wins") or 0)
            count_map[slug] = wins
            pct_map[slug] = round(wins / denom * 100.0, 2)
    elif isinstance(comps, dict):
        for slug, val in comps.items():
            try:
                num = float(val)
            except (TypeError, ValueError):
                continue
            pct_map[str(slug)] = round(num * 100.0, 2) if 0.0 <= num <= 1.0 else round(num, 2)

    return pct_map, count_map


def parse_meta_compositions(meta_json: dict[str, Any]) -> list[dict[str, Any]]:
    """解析 /_next/data/{buildId}/meta.json 中的榜单与胜率统计。"""
    page_props = meta_json.get("pageProps", {})
    cards = page_props.get("compositionCards", [])
    meta_stats = page_props.get("metaStats", {})

    win_pct_map, win_cnt_map = _parse_share_section(meta_stats.get("winShare"))
    top4_pct_map, top4_cnt_map = _parse_share_section(meta_stats.get("top4Share"))

    cleaned_comps: list[dict[str, Any]] = []
    for card in cards:
        if not isinstance(card, dict):
            continue
        slug = str(card.get("slug") or card.get("id") or "").strip()
        if not slug:
            continue

        name_cn = clean_text(card.get("display_name_cn") or card.get("display_name_en") or slug)
        name_en = clean_text(card.get("display_name_en") or card.get("display_name") or slug)
        avp = _to_float(card.get("averagePlacementValue"))

        cleaned_comps.append(
            {
                "slug": slug,
                "name_cn": name_cn,
                "name_en": name_en,
                "comp_cost": card.get("compCost"),
                "avp": avp,
                "win_share_pct": win_pct_map.get(slug),
                "top4_share_pct": top4_pct_map.get(slug),
                "win_count": win_cnt_map.get(slug, 0),
                "top4_count": top4_cnt_map.get(slug, 0),
                "units": list(card.get("units") or card.get("champions") or []),
                "recommended_items": list(card.get("items") or card.get("recommendedItems") or []),
                "augments": list(card.get("augments") or []),
                "traits": list(card.get("traits") or []),
            }
        )

    cleaned_comps.sort(key=lambda c: (c["avp"] is None, c["avp"] if c["avp"] is not None else 99.0))
    return cleaned_comps


def parse_items_and_recipes(
    raw_recipes: dict[str, Any],
    raw_entity_items: dict[str, Any] | None,
    cdragon: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """解析 itemRecipes 字典并与 CDragon/entity-items 对齐中文名，归纳全部基础散件。"""
    recipes_dict = raw_recipes.get("itemRecipes", raw_recipes) if isinstance(raw_recipes, dict) else {}
    tf_items = raw_entity_items if isinstance(raw_entity_items, dict) else {}

    items_by_api = cdragon["items_by_api"]
    items_by_norm = cdragon["items_by_norm"]

    def match_cdragon_item(item_id: str, extra_name_en: str = "") -> dict[str, Any] | None:
        if item_id in items_by_api:
            return items_by_api[item_id]
        hit = items_by_norm.get(normalize_token(item_id))
        if not hit and extra_name_en:
            hit = items_by_norm.get(normalize_token(extra_name_en))
        return hit

    component_ids: set[str] = set()
    item_recipes_clean: dict[str, list[str]] = {}
    completed_items: dict[str, dict[str, Any]] = {}
    recipe_lookup: dict[str, list[str]] = {}

    for result_id, comp_list in recipes_dict.items():
        if not isinstance(comp_list, list) or len(comp_list) != 2:
            continue

        norm_comps: list[str] = []
        for comp_raw in comp_list:
            comp_str = str(comp_raw)
            tf_comp_meta = tf_items.get(comp_str, {}) if isinstance(tf_items.get(comp_str), dict) else {}
            matched_comp = match_cdragon_item(comp_str, clean_text(tf_comp_meta.get("name")))
            comp_api = matched_comp["apiName"] if matched_comp else comp_str
            norm_comps.append(comp_api)
            component_ids.add(comp_api)

        item_recipes_clean[str(result_id)] = norm_comps

        tf_res_meta = tf_items.get(str(result_id), {}) if isinstance(tf_items.get(str(result_id)), dict) else {}
        tf_res_en = clean_text(tf_res_meta.get("name"))
        matched_res = match_cdragon_item(str(result_id), tf_res_en)

        raw_tf_item_icon = str(tf_res_meta.get("icon") or "").strip()
        tf_item_icon_url = (
            raw_tf_item_icon
            if raw_tf_item_icon.startswith(("http://", "https://"))
            else (urljoin(TFTABLE_BASE, raw_tf_item_icon) if raw_tf_item_icon else "")
        )
        cd_item_icon_url = matched_res.get("icon_url", "") if matched_res else ""

        comp_cn = [
            (items_by_api[c]["name_cn"] if c in items_by_api and items_by_api[c]["name_cn"] else c)
            for c in norm_comps
        ]
        completed_items[str(result_id)] = {
            "id": str(result_id),
            "apiName": matched_res["apiName"] if matched_res else str(result_id),
            "name_cn": (
                matched_res["name_cn"]
                if matched_res and matched_res.get("name_cn")
                else (tf_res_en or str(result_id))
            ),
            "name_en": tf_res_en or (matched_res["name_en"] if matched_res else str(result_id)),
            "composition": norm_comps,
            "composition_cn": comp_cn,
            "icon_url": cd_item_icon_url or tf_item_icon_url,
            "fallback_icon_url": tf_item_icon_url if cd_item_icon_url and cd_item_icon_url != tf_item_icon_url else "",
            "local_icon": f"icons/completed_items/{result_id}.png",
        }

        combo_key = "+".join(sorted(norm_comps))
        recipe_lookup.setdefault(combo_key, []).append(str(result_id))

    # 补充收录 entity-items 中的神器 / 纹章 / 光明装等（使主C特殊装备也能显示中文名与高清图标）
    for tf_id, tf_meta in tf_items.items():
        sid = str(tf_id)
        if sid in completed_items or not isinstance(tf_meta, dict):
            continue
        tf_en = clean_text(tf_meta.get("name"))
        matched_tf = match_cdragon_item(sid, tf_en)
        if matched_tf and str(matched_tf.get("apiName", "")) in component_ids:
            continue
        raw_tf_icon = str(tf_meta.get("icon") or "").strip()
        tf_icon_url = (
            raw_tf_icon
            if raw_tf_icon.startswith(("http://", "https://"))
            else (urljoin(TFTABLE_BASE, raw_tf_icon) if raw_tf_icon else "")
        )
        cd_icon = matched_tf.get("icon_url", "") if matched_tf else ""
        completed_items[sid] = {
            "id": sid,
            "apiName": matched_tf["apiName"] if matched_tf else sid,
            "name_cn": (matched_tf["name_cn"] if matched_tf and matched_tf.get("name_cn") else (tf_en or sid)),
            "name_en": tf_en or (matched_tf["name_en"] if matched_tf else sid),
            "composition": [],
            "composition_cn": [],
            "icon_url": cd_icon or tf_icon_url,
            "fallback_icon_url": tf_icon_url if cd_icon and cd_icon != tf_icon_url else "",
            "local_icon": f"icons/completed_items/{sid}.png",
        }

    for info in items_by_api.values():
        comp = info.get("composition") or []
        if isinstance(comp, list) and len(comp) == 2:
            for c in comp:
                if str(c).startswith("TFT_Item_"):
                    component_ids.add(str(c))

    components: dict[str, dict[str, Any]] = {}
    for comp_api in sorted(component_ids):
        info = match_cdragon_item(comp_api) or {}
        components[comp_api] = {
            "apiName": comp_api,
            "name_cn": info.get("name_cn") or comp_api,
            "name_en": info.get("name_en") or comp_api,
            "icon_url": info.get("icon_url") or "",
            "local_icon": f"icons/items/{comp_api}.png",
        }

    return (
        {
            "components": components,
            "completed": completed_items,
            "item_recipes": item_recipes_clean,
            "recipe_lookup": recipe_lookup,
        },
        components,
    )


def _parse_tier(raw_tier: Any) -> int | None:
    if isinstance(raw_tier, int):
        return raw_tier if raw_tier in (1, 2, 3) else None
    if isinstance(raw_tier, str):
        return TIER_STR_MAP.get(raw_tier.strip().lower())
    return None


TRAIT_CN_FALLBACK: dict[str, str] = {
    "freestyle": "自由韵律",
    "country": "乡村音乐",
    "emo": "情绪摇滚",
    "onemonsterband": "独奏巨兽",
    "bodyguard": "保镖",
    "choreographer": "编舞大师",
    "collab": "跨界联名",
    "rock": "硬核摇滚",
    "demonvision": "硬核摇滚",
    "recordmogul": "唱片大亨",
    "edm": "电子舞曲",
    "encore": "返场安可",
    "frontman": "主唱",
    "synthwave": "合成波",
    "hyperpop": "高能流行",
    "glitterbomb": "高能流行",
    "melodicheart": "旋律之心",
    "heartsteel": "心之钢",
    "gufeng": "古风",
    "heavenscale": "古风",
    "hitmaker": "金曲制作人",
    "illbeats": "音浪节拍",
    "ionicspark": "电音火花",
    "windblessed": "御风者",
    "jazz": "爵士乐",
    "kda": "K/DA",
    "composer": "作曲家",
    "manager": "经纪人",
    "8bit": "8比特",
    "mysticalinstrument": "秘术乐器",
    "mysticinstrument": "秘术乐器",
    "mariachi": "流浪乐队",
    "disco": "迪斯科",
    "beachpop": "海滩流行",
    "oceansong": "海滩流行",
    "boyband": "男团",
    "beatmaster": "节拍大师",
    "renegade": "叛逆者",
    "rb": "R&B灵魂乐",
    "rnb": "R&B灵魂乐",
    "indie": "独立音乐人",
    "risingstar": "明日之星",
    "producer": "制作人",
    "swiftstriker": "迅捷射手",
    "hypeman": "气氛担当",
    "trickshot": "戏法射手",
    "truedamage": "真实伤害",
    "tango": "探戈",
    "classical": "古典乐派",
    "virtuosos": "古典乐派",
    "goth": "哥特",
    "pentakill": "五杀摇滚",
    "arcanist": "法师",
    "2xko": "2XKO",
}

AUGMENT_CN_FALLBACK: dict[str, str] = {
    "aimhigh": "瞄准高处",
    "100chanceofslay": "百分百必杀",
    "hundredpercentchanceofslay": "百分百必杀",
    "rarecollection": "珍稀收藏",
    "bigsolo": "独唱大秀",
    "smallsquad": "精锐小队",
    "managementtrack": "经纪人路线",
    "managementtrackplus": "经纪人路线+",
    "stakeholdermanagement": "股东大会",
    "stakeholdermanagementplus": "股东大会+",
    "battleofthebands": "乐队大战",
    "beltsmith": "腰带工匠",
    "beltsmithii": "腰带工匠 II",
    "blindbox": "盲盒惊喜",
    "blindboxii": "盲盒惊喜 II",
    "boosterbox": "补充包",
    "bundleoshrooms": "蘑菇礼盒",
    "bundleoshroomsii": "蘑菇礼盒 II",
    "casterapprentice": "法师学徒",
    "chaliceofpower": "能量圣杯",
    "championairdrop": "英雄空投",
    "cheatcode": "作弊码",
    "cheatcodeii": "作弊码 II",
    "cheatcodeiii": "作弊码 III",
    "danceparty": "舞会狂欢",
    "immortalizedintheater": "剧院传奇",
    "cloning": "克隆复制",
    "critrune": "暴击符文",
    "critruneplus": "暴击符文+",
    "deathbringer": "死亡使者",
    "rockallnite": "摇滚整夜",
    "duplicatordeal": "复制器交易",
    "bitemarks": "噬咬印记",
    "fighterapprentice": "战士学徒",
    "fighterflight": "斗士之翼",
    "fighterflightii": "斗士之翼 II",
    "44time": "4/4拍",
    "gain28gold": "收获28金币",
    "rerollexe": "刷新程序.exe",
    "goodfourtune": "四季好运",
    "theimmortaljourney": "不朽之旅",
    "foreverburningbrighter": "永恒闪耀",
    "lightupthesky": "点亮夜空",
    "ourheartsaligned": "心意相通",
    "digonthis": "沉浸节奏",
    "runningwild": "狂野奔袭",
    "keepingtempo": "保持节奏",
    "heselectric": "电流涌动",
    "dancinnprancin": "翩翩起舞",
    "madscience": "疯狂科学",
    "marksmanapprentice": "射手学徒",
    "unearthedtreasure": "发掘宝藏",
    "axecrescendo": "战斧狂响",
    "sacrificialdummy": "献祭假人",
    "gatheringstorm": "风暴聚集",
    "pinata": "皮纳塔派对",
    "piñata": "皮纳塔派对",
    "randuinsomen": "兰顿之兆",
    "highrolling": "高倍刷新",
    "lifeguardonduty": "救生员值班",
    "reunionshow": "经典重聚",
    "reunionshowii": "经典重聚 II",
    "royalties": "版税分红",
    "punchline": "笑点担当",
    "staroftheshow": "全场焦点",
    "statsonstats": "属性叠加",
    "statsonstatsii": "属性叠加 II",
    "strangeduet": "奇异二重奏",
    "strangeduetii": "奇异二重奏 II",
    "strangeduetiii": "奇异二重奏 III",
    "submittothepit": "投入狂欢",
    "deathbyathousandcuts": "千刀万剐",
    "tankapprentice": "坦克学徒",
    "espresso": "浓缩咖啡",
    "thedrop": "节奏跌落",
    "thedropii": "节奏跌落 II",
    "34time": "3/4拍",
    "threestepsahead": "先行三步",
    "painintopassion": "化痛为燃",
    "worldtour": "世界巡演",
    "zzrotportal": "兹若特传送门",
    "zekesherald": "基克的先驱",
    "tibbersicantseethestage": "提伯斯！挡住舞台了",
    "armedandgenerous": "全副武装",
    "armorstand": "护甲架",
    "pyramidscheme": "金字塔计划",
}


def _has_cjk(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text or ""))


def translate_trait_cn(raw_id: str, raw_en: str = "") -> str:
    """将英文羁绊名或 ID 翻译为简体中文（含 Set 19 新羁绊兜底）。"""
    for cand in (raw_en, raw_id):
        if not cand:
            continue
        if _has_cjk(cand):
            return cand
        nk = normalize_token(cand)
        if nk in TRAIT_CN_FALLBACK:
            return TRAIT_CN_FALLBACK[nk]
        nk_clean = re.sub(r"uniquetrait|indietrait|risingstartrait|trait", "", nk)
        if nk_clean in TRAIT_CN_FALLBACK:
            return TRAIT_CN_FALLBACK[nk_clean]
    return raw_en or raw_id


def translate_augment_cn(raw_id: str, raw_en: str = "") -> str:
    """将尚未被 CDragon 汉化的英文海克斯名按词根规则与字典补全为简体中文。"""
    for cand in (raw_en, raw_id):
        if cand and _has_cjk(cand):
            return cand

    en_str = (raw_en or raw_id or "").strip()
    if not en_str:
        return raw_id

    # 1) 精确词典匹配
    for cand in (en_str, raw_id):
        nk = re.sub(r"[^a-z0-9]", "", cand.lower())
        if nk in AUGMENT_CN_FALLBACK:
            return AUGMENT_CN_FALLBACK[nk]
        nk2 = normalize_token(cand)
        if nk2 in AUGMENT_CN_FALLBACK:
            return AUGMENT_CN_FALLBACK[nk2]

    # 2) Pyramid Scheme, Level X
    m_pyr = re.match(r"^Pyramid\s+Scheme,?\s*Level\s*(\d+)$", en_str, re.IGNORECASE)
    if m_pyr:
        return f"金字塔计划 · {m_pyr.group(1)}阶段"

    # 3) 常见后缀词根规则：Circlet -> 之环, Crown -> 之冕, Crest -> 之徽, Prismatic Tour -> 棱彩巡演
    for suffix, cn_suffix in (
        ("Prismatic Tour+", "棱彩巡演+"),
        ("Prismatic Tour", "棱彩巡演"),
        ("Circlet", "之环"),
        ("Crown", "之冕"),
        ("Crest", "之徽"),
    ):
        if en_str.lower().endswith(suffix.lower()):
            prefix = en_str[: -len(suffix)].strip()
            trait_cn = translate_trait_cn(raw_id, prefix)
            if _has_cjk(trait_cn) or trait_cn == "K/DA":
                return f"{trait_cn}{cn_suffix}"

    return en_str


def parse_augments(
    raw_augments: dict[str, Any],
    cdragon: dict[str, Any],
) -> dict[str, Any]:
    """
    以 CommunityDragon zh_cn.json 为权威映射源，直接读取同一记录自带的 name（官方简体中文名）
    与 icon 字段（.tex/.dds -> .png），确保海克斯中文名与高清图标 100% 一一对应。
    """
    augs_by_api = cdragon["augments_by_api"]
    augs_by_norm = cdragon["augments_by_norm"]

    by_id: dict[str, dict[str, Any]] = {}
    name_to_id: dict[str, str] = {}

    items_iter = raw_augments.items() if isinstance(raw_augments, dict) else []

    for key, entry in items_iter:
        if not isinstance(entry, dict):
            continue
        aug_id = str(entry.get("id") or key).strip()
        if not aug_id:
            continue

        name_en = clean_text(entry.get("name"))
        desc_en = clean_text(entry.get("description") or entry.get("desc"))
        tier = _parse_tier(entry.get("tier"))

        raw_tf_icon = str(entry.get("icon") or "").strip()
        tf_icon_url = (
            raw_tf_icon
            if raw_tf_icon.startswith(("http://", "https://"))
            else (urljoin(TFTABLE_BASE, raw_tf_icon) if raw_tf_icon else "")
        )

        # 精确匹配 CDragon 记录：同时取该条目的 name_cn 与 icon_url，杜绝名字和图标错位
        cd_match = augs_by_api.get(aug_id) or augs_by_norm.get(normalize_token(aug_id))
        if not cd_match and name_en:
            cd_match = augs_by_norm.get(normalize_token(name_en))

        if cd_match and cd_match.get("name_cn"):
            name_cn = cd_match["name_cn"]
            desc_cn = cd_match.get("desc_cn") or desc_en
            primary_icon_url = cd_match.get("icon_url") or tf_icon_url
            fallback_icon_url = tf_icon_url if primary_icon_url != tf_icon_url else ""
        else:
            name_cn = translate_augment_cn(aug_id, name_en)
            desc_cn = desc_en
            primary_icon_url = tf_icon_url
            fallback_icon_url = ""

        by_id[aug_id] = {
            "id": aug_id,
            "apiName": cd_match["apiName"] if cd_match else aug_id,
            "name_cn": name_cn,
            "name_en": name_en or (cd_match["name_en"] if cd_match else aug_id),
            "tier": tier,
            "tier_label": TIER_LABELS.get(tier, "未知") if tier is not None else "未知",
            "desc_cn": desc_cn,
            "desc_en": desc_en,
            "icon_url": primary_icon_url,
            "fallback_icon_url": fallback_icon_url,
            "local_icon": f"icons/augments/{aug_id}.png",
            "related_slugs": [],
        }
        if name_cn:
            name_to_id.setdefault(name_cn, aug_id)

    return {
        "name_to_id": name_to_id,
        "by_id": by_id,
    }


def parse_search_index(
    raw_index: Any,
    compositions: list[dict[str, Any]],
    augments_data: dict[str, Any],
) -> dict[str, Any]:
    """解析 searchTokens，回填英雄/装备/海克斯与阵容 slug 映射。"""
    if isinstance(raw_index, dict):
        tokens_raw = raw_index.get("searchTokens") or []
    elif isinstance(raw_index, list):
        tokens_raw = raw_index
    else:
        tokens_raw = []

    comp_by_slug = {c["slug"]: c for c in compositions if c.get("slug")}
    entity_to_slugs: dict[str, list[str]] = {}
    cleaned_tokens: list[dict[str, Any]] = []

    aug_by_norm = {normalize_token(k): v for k, v in augments_data["by_id"].items()}

    for entry in tokens_raw:
        if not isinstance(entry, dict):
            continue
        entity_id = str(entry.get("entityId") or entry.get("id") or "").strip()
        entity_type = str(entry.get("type") or "").strip().lower()
        slugs = [str(s) for s in (entry.get("slugs") or []) if s]
        label = clean_text(entry.get("label") or entry.get("name") or entry.get("token") or entity_id)

        if not entity_id:
            continue

        if slugs:
            cleaned_tokens.append(
                {
                    "entityId": entity_id,
                    "label": label,
                    "type": entity_type,
                    "slugs": slugs,
                }
            )
            existing = entity_to_slugs.setdefault(entity_id, [])
            for s in slugs:
                if s not in existing:
                    existing.append(s)

        for slug in slugs:
            comp = comp_by_slug.get(slug)
            if not comp:
                continue
            if any(k in entity_type for k in ("unit", "champ")):
                if entity_id not in comp["units"]:
                    comp["units"].append(entity_id)
            elif "item" in entity_type:
                if entity_id not in comp["recommended_items"]:
                    comp["recommended_items"].append(entity_id)
            elif "aug" in entity_type:
                if entity_id not in comp["augments"]:
                    comp["augments"].append(entity_id)
            elif "trait" in entity_type:
                if entity_id not in comp["traits"]:
                    comp["traits"].append(entity_id)

        if "aug" in entity_type or entity_id in augments_data["by_id"] or normalize_token(entity_id) in aug_by_norm:
            aug_rec = augments_data["by_id"].get(entity_id) or aug_by_norm.get(normalize_token(entity_id))
            if aug_rec:
                for s in slugs:
                    if s not in aug_rec["related_slugs"]:
                        aug_rec["related_slugs"].append(s)

    return {
        "tokens": cleaned_tokens,
        "entity_to_slugs": entity_to_slugs,
    }


def enrich_champions_with_tf_units(
    cdragon: dict[str, Any],
    raw_entity_units: dict[str, Any] | None,
    set_key: str = "set19",
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """
    将 TFTable 的 DA_ 英雄 ID 与 CDragon 中文英雄库关联，并生成本赛季可上场弈子清单 (active_units)
    及 icons/units/<unit_id>.png 头像下载列表。
    """
    by_api = dict(cdragon["champions_by_api"])
    name_to_api = dict(cdragon["champ_name_to_api"])
    tf_to_api: dict[str, str] = {}
    active_units: dict[str, dict[str, Any]] = {}

    if isinstance(raw_entity_units, dict):
        champ_by_norm = cdragon["champ_by_norm"]
        for unit_id, uinfo in raw_entity_units.items():
            if not isinstance(uinfo, dict):
                continue
            uid = str(unit_id).strip()
            uname_en = clean_text(uinfo.get("name"))
            cost = uinfo.get("cost")
            raw_traits = list(uinfo.get("traits") or [])

            cd_hit = champ_by_norm.get(normalize_token(uid))
            if not cd_hit and uname_en:
                cd_hit = champ_by_norm.get(normalize_token(uname_en))

            if cd_hit:
                api = cd_hit["apiName"]
                tf_to_api[uid] = api
                if api not in by_api:
                    merged = dict(cd_hit)
                    if cost is not None:
                        merged["cost"] = cost
                    by_api[api] = merged
                name_cn = cd_hit.get("name_cn") or uname_en or uid
            else:
                tf_to_api[uid] = uid
                name_cn = uname_en or uid
                if uid not in by_api and uname_en:
                    by_api[uid] = {
                        "apiName": uid,
                        "name_cn": name_cn,
                        "name_en": uname_en,
                        "cost": cost,
                        "traits_cn": raw_traits,
                        "icon_url": "",
                    }

            # 解析头像 URL（TFTable icon 字段 -> 默认 avatar-webp -> CDragon 兜底）
            raw_icon = str(uinfo.get("icon") or "").strip()
            if raw_icon.startswith(("http://", "https://")):
                icon_url = raw_icon
            elif raw_icon:
                icon_url = urljoin(TFTABLE_BASE, raw_icon)
            else:
                icon_url = f"{TFTABLE_BASE}/{set_key}/avatar-webp/{uid}.webp"

            if isinstance(cost, int) and 1 <= cost <= 7 and (raw_traits or cost <= 5):
                cd_fallback_urls = list(cd_hit.get("fallback_urls") or []) if cd_hit else []
                active_units[uid] = {
                    "id": uid,
                    "apiName": tf_to_api[uid],
                    "name_cn": name_cn,
                    "name_en": uname_en or uid,
                    "cost": cost,
                    "traits": raw_traits,
                    "icon_url": icon_url,
                    "fallback_urls": cd_fallback_urls,
                    "local_icon": f"icons/units/{uid}.png",
                }

    return (
        {
            "name_to_api": name_to_api,
            "tf_id_to_api": tf_to_api,
            "by_api": by_api,
            "active_units": active_units,
            "champ_by_norm": cdragon["champ_by_norm"],
        },
        active_units,
    )


def ensure_active_units_from_compositions(
    champions_section: dict[str, Any],
    compositions: list[dict[str, Any]],
) -> None:
    """补齐阵容引用英雄，确保每个活跃 TFTable ID 都有头像下载条目。"""
    active_units = champions_section.get("active_units", {})
    by_api = champions_section.get("by_api", {})
    tf_id_to_api = champions_section.get("tf_id_to_api", {})
    champ_by_norm = champions_section.get("champ_by_norm", {})
    norm_api_map = {
        normalize_token(api): info
        for api, info in by_api.items()
        if isinstance(info, dict)
    }
    for comp in compositions:
        for uid in comp.get("units") or []:
            uid = str(uid)
            if uid in active_units:
                continue
            api = tf_id_to_api.get(uid)
            info = by_api.get(api or "", {})
            if not info:
                info = norm_api_map.get(normalize_token(uid), {})
            if not info:
                info = champ_by_norm.get(normalize_token(uid), {})
            if info:
                api = api or str(info.get("apiName") or uid)
                by_api.setdefault(api, info)
            api = api or str(info.get("apiName") or uid)
            active_units[uid] = {
                "id": uid,
                "apiName": api,
                "name_cn": info.get("name_cn") or uid,
                "name_en": info.get("name_en") or uid,
                "cost": info.get("cost") or 1,
                "traits": info.get("traits_cn") or [],
                "icon_url": info.get("icon_url") or "",
                "fallback_urls": list(info.get("fallback_urls") or []),
                "local_icon": f"icons/units/{uid}.png",
            }
            tf_id_to_api.setdefault(uid, api)


def _extract_item_ids_from_value(raw_val: Any) -> list[str]:
    """从字符串列表、统计字典列表或 trio 对象中提取按优先级排序的装备 ID（最多 3 件）。"""
    if isinstance(raw_val, dict):
        for sub_k in ("trios", "trio", "bestBuild", "bis", "coreItems", "recommendedItems", "items", "builds"):
            if sub_k in raw_val and raw_val[sub_k]:
                if sub_k in ("trios", "builds") and isinstance(raw_val[sub_k], list) and raw_val[sub_k]:
                    best = sorted(
                        (x for x in raw_val[sub_k] if isinstance(x, dict)),
                        key=lambda x: float(x.get("playRate") or x.get("frequency") or x.get("count") or 0.0),
                        reverse=True,
                    )
                    if best:
                        return _extract_item_ids_from_value(best[0].get("items") or best[0].get("itemIds") or best[0])
                return _extract_item_ids_from_value(raw_val[sub_k])
        return []

    if not isinstance(raw_val, list) or not raw_val:
        return []

    # 若是带频率/pickRate 的装备统计列表，按频率降序取前 3 件
    if all(isinstance(x, dict) for x in raw_val):
        def _stat_score(d: dict[str, Any]) -> float:
            for sk in ("frequency", "playRate", "pickRate", "count", "games", "score", "rate"):
                if isinstance(d.get(sk), (int, float)):
                    return float(d[sk])
            return 0.0

        ordered = sorted(raw_val, key=_stat_score, reverse=True) if any(
            isinstance(d.get(sk), (int, float))
            for d in raw_val
            for sk in ("frequency", "playRate", "pickRate", "count", "games", "score", "rate")
        ) else raw_val
        out: list[str] = []
        for x in ordered:
            it_id = str(x.get("itemId") or x.get("id") or x.get("apiName") or x.get("name") or "").strip()
            if it_id and it_id not in out:
                out.append(it_id)
            if len(out) >= 3:
                break
        return out

    out_str: list[str] = []
    for x in raw_val:
        if isinstance(x, str) and x.strip():
            sid = x.strip()
            if sid not in out_str:
                out_str.append(sid)
        elif isinstance(x, dict):
            sid = str(x.get("itemId") or x.get("id") or x.get("apiName") or "").strip()
            if sid and sid not in out_str:
                out_str.append(sid)
        if len(out_str) >= 3:
            break
    return out_str


def _resolve_uid_from_dict(item: dict[str, Any]) -> str:
    for k in ("unitId", "unit_id", "championId", "champion_id", "character_id", "entityId", "apiName", "id"):
        val = item.get(k)
        if isinstance(val, str) and val.strip():
            return val.strip()
    unit_obj = item.get("unit") or item.get("champion")
    if isinstance(unit_obj, dict):
        for k in ("unitId", "id", "apiName", "entityId"):
            val = unit_obj.get(k)
            if isinstance(val, str) and val.strip():
                return val.strip()
    elif isinstance(unit_obj, str) and unit_obj.strip():
        return unit_obj.strip()
    return ""


def _parse_row_col_from_unit(item: dict[str, Any]) -> tuple[int | None, int | None, str]:
    pos_obj = item.get("position") if isinstance(item.get("position"), dict) else (
        item.get("coords") if isinstance(item.get("coords"), dict) else item
    )
    row = pos_obj.get("row") if pos_obj.get("row") is not None else pos_obj.get("y")
    col = pos_obj.get("col") if pos_obj.get("col") is not None else pos_obj.get("x")

    pos_arr = item.get("pos") or item.get("position")
    if row is None and isinstance(pos_arr, (list, tuple)) and len(pos_arr) >= 2:
        row, col = pos_arr[0], pos_arr[1]

    cell_idx = (
        item.get("cell")
        if item.get("cell") is not None
        else (
            item.get("index")
            if item.get("index") is not None
            else (item.get("hex") if item.get("hex") is not None else item.get("slot"))
        )
    )
    if row is None and isinstance(cell_idx, int) and 0 <= cell_idx <= 27:
        row = cell_idx // 7
        col = cell_idx % 7

    pos_label = str(item.get("zone") or item.get("line") or item.get("rowType") or "").lower()
    r_int = int(row) if isinstance(row, (int, float)) else None
    c_int = int(col) if isinstance(col, (int, float)) else None
    return r_int, c_int, pos_label


def _classify_zone(row_idx: int) -> str:
    if row_idx <= 0:
        return "front"
    if row_idx <= 2:
        return "mid"
    return "back"


def _collect_comp_containers(root: Any) -> list[dict[str, Any]]:
    """展开 comps/{slug}.json 的 pageProps 常见嵌套节点，便于统一提取站位与分英雄装备。"""
    containers: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    queue: list[Any] = [root]

    while queue:
        cur = queue.pop(0)
        if isinstance(cur, dict) and id(cur) not in seen_ids:
            seen_ids.add(id(cur))
            containers.append(cur)
            for sub_k in (
                "pageProps",
                "comp",
                "composition",
                "compData",
                "detail",
                "compDetail",
                "data",
                "guide",
                "team",
                "positioning",
                "boardData",
                "finalBoard",
                "lateGame",
                "boards",
                "levelBoards",
                "variants",
                "phases",
            ):
                sub_v = cur.get(sub_k)
                if isinstance(sub_v, dict):
                    queue.append(sub_v)
                elif isinstance(sub_v, list):
                    for elem in sub_v:
                        if isinstance(elem, dict):
                            queue.append(elem)
    return containers


def _extract_board_and_carries(card: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """
    从 TFTable comps.json 或 comps/{slug}.json 的 pageProps 中深度提取：
    - 每位核心英雄的真实推荐三件套 (carries_items)
    - 真实棋盘前排/中排/后排站位坐标 (board_positions)
    """
    carries_by_uid: dict[str, dict[str, Any]] = {}
    raw_positions: list[dict[str, Any]] = []
    seen_pos_units: set[str] = set()
    notes: list[str] = []

    containers = _collect_comp_containers(card)

    for box in containers:
        for note_k in ("description", "guide", "notes", "playstyle", "tips", "summary"):
            val = box.get(note_k)
            if isinstance(val, str) and clean_text(val):
                txt = clean_text(val)
                if txt not in notes:
                    notes.append(txt)
            elif isinstance(val, list):
                for x in val:
                    if isinstance(x, str) and clean_text(x):
                        txt = clean_text(x)
                        if txt not in notes:
                            notes.append(txt)

        # 1) 提取 board / units / finalBoard / teamPlanner / hexes 中的英雄装备与坐标
        for k in (
            "board",
            "boardUnits",
            "finalBoard",
            "units",
            "champions",
            "team",
            "teamPlanner",
            "carries",
            "hexes",
            "slots",
            "mainBoard",
        ):
            v = box.get(k)
            if isinstance(v, list) and v:
                for item in v:
                    if not isinstance(item, dict):
                        continue
                    uid = _resolve_uid_from_dict(item)
                    if not uid:
                        continue

                    raw_it = (
                        item.get("items")
                        or item.get("coreItems")
                        or item.get("recommendedItems")
                        or item.get("bis")
                        or item.get("bestItems")
                        or item.get("itemIds")
                        or item.get("build")
                    )
                    clean_its = _extract_item_ids_from_value(raw_it)
                    role_str = str(item.get("role") or "").lower()
                    is_carry = bool(
                        item.get("isCarry")
                        or item.get("carry")
                        or item.get("isMainCarry")
                        or "carry" in role_str
                        or item.get("stars") == 3
                        or len(clean_its) >= 3
                    )
                    if clean_its and (uid not in carries_by_uid or len(clean_its) > len(carries_by_uid[uid]["items"])):
                        carries_by_uid[uid] = {
                            "unit_id": uid,
                            "items": clean_its[:3],
                            "is_carry": is_carry,
                            "role": "carry" if is_carry else ("tank" if "tank" in role_str or "front" in role_str else "core"),
                        }

                    r_int, c_int, pos_label = _parse_row_col_from_unit(item)
                    if r_int is not None and uid not in seen_pos_units:
                        seen_pos_units.add(uid)
                        raw_positions.append(
                            {
                                "unit_id": uid,
                                "row": r_int,
                                "col": c_int if c_int is not None else 0,
                                "pos_label": pos_label,
                            }
                        )
                    elif ("front" in pos_label or "mid" in pos_label or "back" in pos_label) and uid not in seen_pos_units:
                        seen_pos_units.add(uid)
                        fallback_r = 0 if "front" in pos_label else (1 if "mid" in pos_label else 3)
                        raw_positions.append(
                            {"unit_id": uid, "row": fallback_r, "col": c_int or 0, "pos_label": pos_label}
                        )

            elif isinstance(v, dict) and v:
                # 兼容以棋盘格编号 "0".."27" 或 "row,col" 为键的字典
                for cell_key, cell_val in v.items():
                    r_k: int | None = None
                    c_k: int | None = None
                    sk = str(cell_key).strip()
                    if sk.isdigit() and 0 <= int(sk) <= 27:
                        idx = int(sk)
                        r_k, c_k = idx // 7, idx % 7
                    elif re.match(r"^\d+[,_x-]\d+$", sk):
                        parts = re.split(r"[,_x-]", sk)
                        r_k, c_k = int(parts[0]), int(parts[1])

                    if r_k is None:
                        continue

                    if isinstance(cell_val, str) and cell_val.strip():
                        uid = cell_val.strip()
                        if uid not in seen_pos_units:
                            seen_pos_units.add(uid)
                            raw_positions.append({"unit_id": uid, "row": r_k, "col": c_k or 0, "pos_label": ""})
                    elif isinstance(cell_val, dict):
                        uid = _resolve_uid_from_dict(cell_val)
                        if not uid:
                            continue
                        clean_its = _extract_item_ids_from_value(
                            cell_val.get("items") or cell_val.get("coreItems") or cell_val.get("recommendedItems")
                        )
                        if clean_its and uid not in carries_by_uid:
                            carries_by_uid[uid] = {
                                "unit_id": uid,
                                "items": clean_its[:3],
                                "is_carry": len(clean_its) >= 2,
                                "role": "carry" if len(clean_its) >= 3 else "core",
                            }
                        if uid not in seen_pos_units:
                            seen_pos_units.add(uid)
                            raw_positions.append({"unit_id": uid, "row": r_k, "col": c_k or 0, "pos_label": ""})

        # 2) 兼容分区站位字段 (frontline / midline / backline)
        for zone_key, default_row in (("frontline", 0), ("front", 0), ("midline", 1), ("backline", 3), ("back", 3)):
            z_units = box.get(zone_key)
            if isinstance(z_units, list):
                for u_item in z_units:
                    uid = (
                        u_item.strip()
                        if isinstance(u_item, str)
                        else (_resolve_uid_from_dict(u_item) if isinstance(u_item, dict) else "")
                    )
                    if uid and uid not in seen_pos_units:
                        seen_pos_units.add(uid)
                        raw_positions.append({"unit_id": uid, "row": default_row, "col": 0, "pos_label": zone_key})

        # 3) 提取独立分英雄推荐装备字典/列表 (unitItems / carryItems / championItems / unitBuilds / itemStats 等)
        for map_k in (
            "unitItems",
            "carryItems",
            "itemsByUnit",
            "championItems",
            "unitBuilds",
            "itemBuilds",
            "unitItemStats",
            "bisItems",
            "recommendedUnitItems",
            "carriesItems",
            "itemStats",
        ):
            umap = box.get(map_k)
            if isinstance(umap, dict):
                for uid, u_items in umap.items():
                    clean_its = _extract_item_ids_from_value(u_items)
                    uid_s = str(uid).strip()
                    if uid_s and clean_its and (
                        uid_s not in carries_by_uid or len(clean_its) > len(carries_by_uid[uid_s]["items"])
                    ):
                        is_carry = map_k in ("carryItems", "carriesItems", "bisItems") or len(clean_its) >= 3
                        carries_by_uid[uid_s] = {
                            "unit_id": uid_s,
                            "items": clean_its[:3],
                            "is_carry": is_carry,
                            "role": "carry" if is_carry else "core",
                        }
            elif isinstance(umap, list):
                for entry in umap:
                    if not isinstance(entry, dict):
                        continue
                    uid_s = _resolve_uid_from_dict(entry)
                    clean_its = _extract_item_ids_from_value(entry)
                    if uid_s and clean_its and (
                        uid_s not in carries_by_uid or len(clean_its) > len(carries_by_uid[uid_s]["items"])
                    ):
                        is_carry = bool(entry.get("isCarry") or entry.get("carry") or len(clean_its) >= 3)
                        carries_by_uid[uid_s] = {
                            "unit_id": uid_s,
                            "items": clean_its[:3],
                            "is_carry": is_carry,
                            "role": "carry" if is_carry else "core",
                        }

    # 若行号采用 1-based (1..4)，统一归一化为 0-based (0..3)
    rows_only = [p["row"] for p in raw_positions if isinstance(p.get("row"), int)]
    shift = -1 if (rows_only and min(rows_only) >= 1 and max(rows_only) <= 4) else 0

    board_positions: list[dict[str, Any]] = []
    for p in raw_positions:
        norm_row = max(0, min(3, int(p["row"]) + shift))
        norm_col = max(0, min(6, int(p.get("col", 0))))
        lbl = str(p.get("pos_label", ""))
        if "front" in lbl:
            zone = "front"
        elif "mid" in lbl:
            zone = "mid"
        elif "back" in lbl:
            zone = "back"
        else:
            zone = _classify_zone(norm_row)
        board_positions.append(
            {
                "unit_id": p["unit_id"],
                "row": norm_row,
                "col": norm_col,
                "zone": zone,
            }
        )
    board_positions.sort(key=lambda x: (x["row"], x["col"]))

    # 将核心装备按“主C优先、满3件套优先”排序输出
    carries_items = sorted(
        carries_by_uid.values(),
        key=lambda x: (bool(x.get("is_carry")), len(x.get("items") or [])),
        reverse=True,
    )
    return carries_items, board_positions, notes


def _merge_card_into_comp(target: dict[str, Any], card: dict[str, Any]) -> None:
    """将阵容卡片或 comps/{slug}.json 详情对象合并进 target 阵容字典。"""
    for box in _collect_comp_containers(card):
        for src_k, dst_k in (
            ("units", "units"),
            ("champions", "units"),
            ("augments", "augments"),
            ("traits", "traits"),
        ):
            vals = box.get(src_k)
            if isinstance(vals, list):
                for v in vals:
                    if isinstance(v, str) and v and v not in target[dst_k]:
                        target[dst_k].append(v)
                    elif isinstance(v, dict):
                        vid = _resolve_uid_from_dict(v)
                        if vid and vid not in target[dst_k]:
                            target[dst_k].append(vid)

    carries_items, board_positions, notes = _extract_board_and_carries(card)
    if carries_items and (
        not target.get("carries_items")
        or len(carries_items) >= len(target.get("carries_items", []))
    ):
        target["carries_items"] = carries_items
    if board_positions and (
        not target.get("board_positions")
        or len(board_positions) >= len(target.get("board_positions", []))
    ):
        target["board_positions"] = board_positions
    if notes:
        existing = list(target.get("notes") or [])
        for n in notes:
            if n not in existing:
                existing.append(n)
        target["notes"] = existing


def merge_comps_page_data(
    compositions: list[dict[str, Any]],
    raw_comps_json: dict[str, Any] | None,
    comp_details_by_slug: dict[str, dict[str, Any]] | None = None,
) -> None:
    """合并 comps.json 与并发拉取的 comps/{slug}.json 详情，提取每套阵容真实的核心英雄三件套与棋盘站位。"""
    by_slug = {c["slug"]: c for c in compositions if c.get("slug")}

    if isinstance(raw_comps_json, dict):
        pp = raw_comps_json.get("pageProps", {})
        candidate_lists: list[dict[str, Any]] = []
        for k in ("compositionCards", "compositions", "comps", "initialComps"):
            val = pp.get(k)
            if isinstance(val, list):
                candidate_lists.extend(x for x in val if isinstance(x, dict))
            elif isinstance(val, dict):
                for sk, sv in val.items():
                    if isinstance(sv, dict):
                        item = dict(sv)
                        item.setdefault("slug", sk)
                        candidate_lists.append(item)

        for card in candidate_lists:
            slug = str(card.get("slug") or card.get("id") or "").strip()
            target = by_slug.get(slug)
            if target:
                _merge_card_into_comp(target, card)

    if isinstance(comp_details_by_slug, dict):
        for slug, detail_json in comp_details_by_slug.items():
            target = by_slug.get(slug)
            if target and isinstance(detail_json, dict):
                _merge_card_into_comp(target, detail_json)


def build_traits_map(
    raw_entity_traits: dict[str, Any] | None,
    zh_data: dict[str, Any],
    en_data: dict[str, Any] | None,
    set_num_hint: int | None,
) -> dict[str, dict[str, str]]:
    """构建羁绊 ID -> 中文名/英文名映射。"""
    zh_by_norm: dict[str, str] = {}
    en_by_api: dict[str, str] = {}
    if en_data:
        for s_obj in _extract_cdragon_sets(en_data):
            for tr in s_obj.get("traits", []):
                if tr.get("apiName") and tr.get("name"):
                    en_by_api[str(tr["apiName"])] = clean_text(tr["name"])

    all_zh = sorted(
        (s for s in _extract_cdragon_sets(zh_data) if s.get("traits")),
        key=lambda s: int(s["number"]) if isinstance(s.get("number"), int) else 0,
    )
    for s_obj in all_zh:
        for tr in s_obj.get("traits", []):
            api = str(tr.get("apiName", ""))
            name_zh = clean_text(tr.get("name"))
            if not name_zh:
                continue
            if api:
                zh_by_norm[normalize_token(api)] = name_zh
            en_name = en_by_api.get(api, "")
            if en_name:
                zh_by_norm[normalize_token(en_name)] = name_zh

    traits_map: dict[str, dict[str, str]] = {}
    if isinstance(raw_entity_traits, dict):
        for tid, tinfo in raw_entity_traits.items():
            if not isinstance(tinfo, dict):
                continue
            name_en = clean_text(tinfo.get("name") or tid)
            name_cn = (
                zh_by_norm.get(normalize_token(tid))
                or zh_by_norm.get(normalize_token(name_en))
                or translate_trait_cn(str(tid), name_en)
            )
            icon_url = ""
            if isinstance(zh_data, dict):
                for s_obj in _extract_cdragon_sets(zh_data):
                    for tr in s_obj.get("traits", []):
                        if str(tr.get("apiName") or "") == str(tid) or normalize_token(
                            str(tr.get("apiName") or "")
                        ) == normalize_token(tid):
                            icon_url = resolve_cdragon_icon_url(
                                tr.get("icon") or tr.get("tileIcon"),
                                "pbe",
                            )
                            break
                    if icon_url:
                        break
            traits_map[str(tid)] = {
                "id": str(tid),
                "name_cn": name_cn,
                "name_en": name_en,
                "icon_url": icon_url,
                "local_icon": f"icons/traits/{tid}.png",
            }
    return traits_map


# ---------------------------------------------------------------------------
# 4. 并发下载散件图标 (PNG) 与海克斯图标 (WebP -> RGBA PNG)
# ---------------------------------------------------------------------------

def _download_image_as_png(
    session: requests.Session,
    key: str,
    url: str,
    dest_path: Path,
    force: bool,
    fallback_url: str = "",
    fallback_urls: list[str] | None = None,
) -> tuple[str, bool, str]:
    """下载图片资源并统一保存为无损 RGBA PNG（支持主备 URL 自动回退）。"""
    if dest_path.exists() and not force:
        if dest_path.read_bytes()[:8] == PNG_MAGIC:
            return key, True, "已存在，跳过"

    urls_to_try = [u for u in (url, fallback_url, *(fallback_urls or [])) if u]
    urls_to_try = list(dict.fromkeys(urls_to_try))
    if not urls_to_try:
        return key, False, "缺少 icon_url"

    last_err = ""
    for candidate_url in urls_to_try:
        try:
            resp = session.get(candidate_url, timeout=20)
            resp.raise_for_status()
            content = resp.content
            if content.startswith(PNG_MAGIC):
                dest_path.write_bytes(content)
                return key, True, "下载成功"

            with Image.open(BytesIO(content)) as im:
                rgba = im.convert("RGBA")
                rgba.save(dest_path, format="PNG")
            return key, True, "转码 PNG 成功"
        except Exception as exc:
            last_err = str(exc)
            continue

    return key, False, f"失败: {last_err}"


def download_icons_batch(
    session: requests.Session,
    entries: dict[str, dict[str, Any]],
    dest_dir: Path,
    force: bool = False,
    max_workers: int = 12,
    verbose_ok: bool = True,
    prev_icon_urls: dict[str, str] | None = None,
) -> tuple[int, int]:
    """并发下载一批图标至目标目录；若源 URL 变更则自动刷新覆盖本地图标。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    ok_count = 0
    fail_count = 0
    prev_urls = prev_icon_urls or {}

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [
            pool.submit(
                _download_image_as_png,
                session,
                key,
                info.get("icon_url", ""),
                dest_dir / f"{key}.png",
                force or (bool(prev_urls) and prev_urls.get(key) != info.get("icon_url", "")),
                info.get("fallback_icon_url", ""),
                info.get("fallback_urls") or [],
            )
            for key, info in entries.items()
        ]
        for fut in as_completed(futures):
            key, ok, msg = fut.result()
            if ok:
                ok_count += 1
                if verbose_ok:
                    print(f"  [OK] {key}.png -> {msg}")
            else:
                fail_count += 1
                print(f"  [WARN] {key}.png -> {msg}")

    return ok_count, fail_count


def repair_unhealthy_unit_icons(
    session: requests.Session,
    active_units: dict[str, dict[str, Any]],
    champions_section: dict[str, Any],
    dest_dir: Path,
) -> tuple[int, int]:
    """覆盖缺失、过小或纯色占位英雄头像。"""
    by_api = champions_section.get("by_api", {})
    repair_entries: dict[str, dict[str, Any]] = {}
    unit_entries: dict[str, dict[str, Any]] = dict(by_api)
    unit_entries.update(active_units)
    for uid, info in unit_entries.items():
        path = dest_dir / f"{uid}.png"
        unhealthy = not path.exists() or path.stat().st_size < 1024
        if not unhealthy:
            try:
                with Image.open(path) as im:
                    stddev = ImageStat.Stat(im.convert("RGB")).stddev
                    unhealthy = max(stddev) < 5.0
            except Exception:
                unhealthy = True
        if not unhealthy:
            continue
        api = str(info.get("apiName") or uid)
        cd_info = by_api.get(api) or info
        icon_url = str(cd_info.get("icon_url") or info.get("icon_url") or "")
        if icon_url:
            repair_entries[uid] = {
                "icon_url": icon_url,
                "fallback_icon_url": str(info.get("icon_url") or ""),
                "fallback_urls": list(cd_info.get("fallback_urls") or []),
            }
    if not repair_entries:
        return 0, 0
    return download_icons_batch(
        session,
        repair_entries,
        dest_dir,
        force=True,
        max_workers=8,
        verbose_ok=False,
    )


def save_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# 5. 主同步流程
# ---------------------------------------------------------------------------

def sync_all(
    set_key: str = "set19",
    cdragon_patch: str = "pbe",
    force_icons: bool = False,
    save_raw: bool = False,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """执行完整的数据抓取、清洗合并、本地入库及散件/海克斯图标下载。"""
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
    ICONS_TRAITS_DIR.mkdir(parents=True, exist_ok=True)

    session = create_http_session()

    notify("正在解析 TFTable 最新版本清单...")
    build_id, paths = discover_tftable_endpoints(session, set_key=set_key)
    meta_url = f"{TFTABLE_BASE}/_next/data/{build_id}/meta.json"
    comps_url = f"{TFTABLE_BASE}/_next/data/{build_id}/comps.json"

    notify("正在拉取 TFTable 阵容/配方/海克斯...")
    raw_meta = fetch_json_url(session, meta_url)
    raw_recipes = fetch_json_url(session, paths["item-recipes"])
    raw_augments = fetch_json_url(session, paths["entity-augments"])
    raw_index = fetch_json_url(session, paths["search-index"])

    raw_comps: dict[str, Any] | None = None
    raw_entity_items: dict[str, Any] | None = None
    raw_entity_units: dict[str, Any] | None = None
    raw_entity_traits: dict[str, Any] | None = None
    for key_label, url_or_path, setter in (
        ("comps.json", comps_url, "comps"),
        ("entity-items", paths["entity-items"], "items"),
        ("entity-units", paths["entity-units"], "units"),
        ("entity-traits", paths["entity-traits"], "traits"),
    ):
        try:
            res = fetch_json_url(session, url_or_path)
            if setter == "comps":
                raw_comps = res
            elif setter == "items":
                raw_entity_items = res
            elif setter == "units":
                raw_entity_units = res
            elif setter == "traits":
                raw_entity_traits = res
        except Exception as exc:
            print(f"[WARN] 可选接口 {key_label} 拉取失败: {exc}")

    if save_raw:
        save_json(DATA_DIR / "raw_tftable_meta.json", raw_meta)
        if raw_comps is not None:
            save_json(DATA_DIR / "raw_tftable_comps.json", raw_comps)
        save_json(DATA_DIR / "raw_item_recipes.json", raw_recipes)
        save_json(DATA_DIR / "raw_entity_augments.json", raw_augments)
        save_json(DATA_DIR / "raw_search_index.json", raw_index)

    # 读取旧版海克斯 icon_url 映射，确保从旧源切换到 CDragon 官方图源时自动覆盖错图
    prev_aug_urls: dict[str, str] = {}
    if META_STATS_PATH.exists():
        try:
            old_meta = json.loads(META_STATS_PATH.read_text(encoding="utf-8"))
            prev_aug_urls = {
                k: str(v.get("icon_url", ""))
                for k, v in old_meta.get("augments", {}).get("by_id", {}).items()
                if isinstance(v, dict)
            }
        except Exception:
            pass

    set_num_match = re.search(r"(\d+)", set_key)
    set_num_hint = int(set_num_match.group(1)) if set_num_match else None

    notify("正在拉取 CDragon 简体中文翻译...")
    zh_data = fetch_cdragon_json(session, "zh_cn", cdragon_patch)
    en_data: dict[str, Any] | None = None
    try:
        en_data = fetch_cdragon_json(session, "en_us", cdragon_patch)
    except Exception as exc:
        print(f"[WARN] 拉取 CDragon en_us.json 失败，将继续仅使用 zh_cn.json: {exc}")

    cdragon = build_cdragon_lookups(zh_data, en_data, set_num_hint, cdragon_patch)

    compositions = parse_meta_compositions(raw_meta)
    slugs = [str(c.get("slug", "")) for c in compositions if c.get("slug")]
    notify(f"正在并发拉取各阵容详情与站位 ({len(slugs)}套)...")
    comp_details_by_slug = fetch_all_comp_details(session, build_id, slugs, max_workers=8)
    if save_raw and comp_details_by_slug:
        sample_slug = "bodyguard_renata" if "bodyguard_renata" in comp_details_by_slug else next(iter(comp_details_by_slug))
        save_json(DATA_DIR / "raw_comp_detail_sample.json", comp_details_by_slug[sample_slug])
        if raw_entity_units is not None:
            save_json(DATA_DIR / "raw_entity_units.json", raw_entity_units)
        if raw_entity_items is not None:
            save_json(DATA_DIR / "raw_entity_items.json", raw_entity_items)

    merge_comps_page_data(compositions, raw_comps, comp_details_by_slug)
    items_section, components = parse_items_and_recipes(raw_recipes, raw_entity_items, cdragon)
    augments_section = parse_augments(raw_augments, cdragon)
    search_section = parse_search_index(raw_index, compositions, augments_section)
    champions_section, active_units = enrich_champions_with_tf_units(cdragon, raw_entity_units, set_key=set_key)
    ensure_active_units_from_compositions(champions_section, compositions)
    traits_section = build_traits_map(raw_entity_traits, zh_data, en_data, set_num_hint)

    meta_stats: dict[str, Any] = {
        "meta": {
            "source": "tftable.cc + raw.communitydragon.org",
            "synced_at": datetime.now(timezone.utc).isoformat(),
            "build_id": build_id,
            "set_key": set_key,
            "cdragon_patch": cdragon_patch,
            "cdragon_set": cdragon.get("set_number"),
            "cdragon_mutator": cdragon.get("mutator"),
            "endpoints": {"meta": meta_url, "comps": comps_url, **paths},
            "counts": {
                "compositions": len(compositions),
                "augments": len(augments_section["by_id"]),
                "components": len(components),
                "item_recipes": len(items_section["item_recipes"]),
                "champions": len(active_units) or len(champions_section["by_api"]),
                "search_tokens": len(search_section["tokens"]),
            },
        },
        "compositions": compositions,
        "augments": augments_section,
        "items": items_section,
        "champions": champions_section,
        "traits": traits_section,
        "search_index": search_section,
    }

    save_json(META_STATS_PATH, meta_stats)
    print(
        f"[OK] 本地数据库已生成 -> {META_STATS_PATH}\n"
        f"     阵容: {len(compositions)} | 海克斯: {len(augments_section['by_id'])} | "
        f"散件: {len(components)} | 配方: {len(items_section['item_recipes'])} | "
        f"本赛季英雄: {len(active_units)} | 索引词条: {len(search_section['tokens'])}"
    )

    notify(f"正在同步散件图标 ({len(components)}张)...")
    item_ok, item_fail = download_icons_batch(
        session, components, ICONS_ITEMS_DIR, force=force_icons, max_workers=6, verbose_ok=True
    )
    print(f"[DONE] 散件图标同步完成: 成功 {item_ok} 个, 失败 {item_fail} 个。")

    completed_entries = {
        k: v for k, v in items_section.get("completed", {}).items() if isinstance(v, dict) and v.get("icon_url")
    }
    if completed_entries:
        notify(f"正在同步成装图标 ({len(completed_entries)}张)...")
        comp_ok, comp_fail = download_icons_batch(
            session,
            completed_entries,
            ICONS_COMPLETED_ITEMS_DIR,
            force=force_icons,
            max_workers=12,
            verbose_ok=False,
        )
        print(f"[DONE] 成装图标同步完成: 成功 {comp_ok} 个, 失败 {comp_fail} 个。")

    aug_entries = augments_section["by_id"]
    notify(f"正在同步海克斯图标 ({len(aug_entries)}张)...")
    aug_ok, aug_fail = download_icons_batch(
        session,
        aug_entries,
        ICONS_AUGMENTS_DIR,
        force=force_icons,
        max_workers=12,
        verbose_ok=False,
        prev_icon_urls=prev_aug_urls,
    )
    print(f"[DONE] 海克斯图标同步完成: 成功 {aug_ok} 个, 失败 {aug_fail} 个。")

    if active_units:
        notify(f"正在同步英雄头像 ({len(active_units)}张)...")
        unit_entries = dict(champions_section.get("by_api", {}))
        unit_entries.update(active_units)
        unit_ok, unit_fail = download_icons_batch(
            session, unit_entries, ICONS_UNITS_DIR, force=force_icons, max_workers=12, verbose_ok=False
        )
        print(f"[DONE] 英雄头像同步完成: 成功 {unit_ok} 个, 失败 {unit_fail} 个。")
        repair_ok, repair_fail = repair_unhealthy_unit_icons(
            session,
            active_units,
            champions_section,
            ICONS_UNITS_DIR,
        )
        if repair_ok or repair_fail:
            print(f"[DONE] 英雄头像健康修复完成: 成功 {repair_ok} 个, 失败 {repair_fail} 个。")

    trait_entries = {
        k: v for k, v in traits_section.items() if isinstance(v, dict) and v.get("icon_url")
    }
    if trait_entries:
        notify(f"正在同步羁绊图标 ({len(trait_entries)}张)...")
        trait_ok, trait_fail = download_icons_batch(
            session,
            trait_entries,
            ICONS_TRAITS_DIR,
            force=force_icons,
            max_workers=12,
            verbose_ok=False,
        )
        print(f"[DONE] 羁绊图标同步完成: 成功 {trait_ok} 个, 失败 {trait_fail} 个。")

    notify(f"更新完成: {len(compositions)}阵容 / {len(active_units)}英雄")

    return meta_stats


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="TFT 辅助悬浮窗 - 阶段一真实接口同步脚本")
    parser.add_argument("--set-key", default="set19", help="TFTable 赛季目录名 (默认: set19)")
    parser.add_argument("--cdragon-patch", default="pbe", help="CommunityDragon 版本 (默认: pbe，可选 latest)")
    parser.add_argument("--force-icons", action="store_true", help="强制重新下载所有散件与海克斯图标")
    parser.add_argument("--save-raw", action="store_true", help="将原始抓包 JSON 缓存到 data/raw_*.json")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    try:
        sync_all(
            set_key=args.set_key,
            cdragon_patch=args.cdragon_patch,
            force_icons=args.force_icons,
            save_raw=args.save_raw,
        )
    except Exception as err:
        print(f"[ERROR] 同步失败: {err}", file=sys.stderr)
        sys.exit(1)
