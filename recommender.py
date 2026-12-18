"""
阶段三：核心推荐大脑引擎 (recommender.py)

功能：
读取阶段一生成的本地内存数据库 data/meta_stats.json，结合阶段二视觉引擎实时识别的：
1. 3 个海克斯选项 (offered_augments / picked_augments)
2. 当前备战席基础散件库存 (owned_components)

实时输出四大核心决策建议：
- 海克斯推荐排序：基于品质等级、羁绊/阵容适配度、经济/装备/战力词条及当前散件协同给出推荐优先级与理由。
- Top 3 最契合阵容：综合版本强度 (AVP / 吃鸡份额 / 前四份额)、散件可合成契合度与海克斯联动，推荐最适配阵容。
- 当前可合成成装：检索散件库存与 item_recipes 配方表，列出立即可合成的成装及适配度排序。
- 下一轮选秀散件优先级：根据 Top 3 推荐阵容的核心成装需求与当前缺件情况，给出下一轮选秀优先抢夺的散件。
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict, dataclass, field
import json
import math
from pathlib import Path
import re
import sys
from typing import Any

BASE_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
DEFAULT_META_PATH = BASE_DIR / "data" / "meta_stats.json"

# 常见海克斯词条特征关键词
_ECON_KEYWORDS = ("gold", "interest", "reroll", "refresh", "xp", "level", "shop", "金币", "利息", "经验", "刷新", "升级")
_ITEM_KEYWORDS = ("component", "item", "anvil", "artifact", "radiant", "emblem", "spatula", "pan", "装备", "散件", "锻造", "纹章", "神器", "光明")
_COMBAT_KEYWORDS = ("health", "attack", "ability power", "damage", "armor", "magic resist", "shield", "omnivamp", "attack speed", "生命值", "攻击", "法强", "伤害", "护甲", "魔抗", "护盾", "攻速")
_CREST_KEYWORDS = ("crest", "crown", "circlet", "emblem", "之徽", "之冕", "之环", "纹章")


def normalize_token(raw_id: str) -> str:
    """跨源归一化英雄键名（TFT19_Jax / DA_Jax19 -> jax）。"""
    value = str(raw_id or "").strip()
    for prefix in ("DA_", "TFT19_", "TFT18_", "TFT_"):
        if value.startswith(prefix):
            value = value[len(prefix):]
            break
    value = re.sub(r"^\d+_", "", value)
    value = re.sub(r"\d+$", "", value)
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _extract_trait_tokens(raw_text: str) -> set[str]:
    """从海克斯/羁绊 ID 或英文名提取核心羁绊词根（如 DA_Arcanist19 -> {'arcanist'}）。"""
    s = raw_text
    for prefix in ("DA_", "TFT19_", "TFT18_", "TFT_"):
        if s.startswith(prefix):
            s = s[len(prefix) :]
    s = re.sub(r"^\d+_", "", s)
    s = re.sub(r"19$", "", s)
    parts = re.findall(r"[A-Za-z]+", s)
    tokens: set[str] = set()
    stop_words = {"emblem", "crest", "crown", "circlet", "augment", "the", "of", "and", "in", "to"}
    for p in parts:
        low = p.lower()
        # 拆分 CamelCase 复合词（如 ArcanistCrown -> arcanist, crown）
        sub_parts = re.findall(r"[A-Z]?[a-z]+", p) or [p]
        for sp in sub_parts:
            sp_low = sp.lower()
            if len(sp_low) >= 3 and sp_low not in stop_words:
                tokens.add(sp_low)
        if len(low) >= 3 and low not in stop_words:
            tokens.add(low)
    return tokens


@dataclass
class CraftableItemSuggestion:
    item_id: str
    name_cn: str
    name_en: str
    components: list[str]
    components_cn: list[str]
    is_emblem: bool
    fit_comp_count: int
    top_comp_names: list[str]
    priority_score: float


@dataclass
class AugmentSuggestion:
    aug_id: str
    name_cn: str
    name_en: str
    tier: int | None
    tier_label: str
    score: float
    is_recommended: bool
    fit_grade: str
    fit_badge_text: str
    fit_badge_color: str
    matched_comps: list[str]
    reason: str
    slot_index: int = 0
    avp: float | None = None
    top4_rate: float | None = None


@dataclass
class CompRecommendation:
    slug: str
    name_cn: str
    name_en: str
    avp: float | None
    win_share_pct: float | None
    top4_share_pct: float | None
    fit_score: float
    core_units_ids: list[str]
    core_units_cn: list[str]
    craftable_for_comp: list[str]
    missing_for_comp: list[str]
    reason: str
    matched_units_cn: list[str] = field(default_factory=list)
    carries_preview: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class CarouselPriority:
    component_api: str
    name_cn: str
    priority_score: float
    completable_targets: list[str]
    reason: str


class RecommenderEngine:
    """TFT 核心推荐算法引擎。"""

    def __init__(self, meta_path: Path = DEFAULT_META_PATH) -> None:
        self.meta_path = Path(meta_path)
        self.language = "zh"
        self.reload()

    def set_language(self, language: str) -> None:
        self.language = "en" if language == "en" else "zh"

    def _localized(self, info: dict[str, Any], fallback: str = "") -> str:
        if self.language == "en":
            return str(info.get("name_en") or info.get("name_cn") or fallback)
        return str(info.get("name_cn") or info.get("name_en") or fallback)

    def reload(self) -> None:
        """从磁盘重新加载 data/meta_stats.json 并预建内存索引。"""
        if not self.meta_path.exists():
            raise FileNotFoundError(f"未找到本地数据库 {self.meta_path}，请先运行阶段一 sync_tftable.py。")

        data = json.loads(self.meta_path.read_text(encoding="utf-8"))
        aug_section = data.get("augments", {})
        for aug_info in (aug_section.get("by_id") or {}).values():
            if isinstance(aug_info, dict):
                aug_info.pop("desc_en", None)
        self.meta_info: dict[str, Any] = data.get("meta", {})
        self.compositions: list[dict[str, Any]] = data.get("compositions", [])

        self.augments_by_id: dict[str, dict[str, Any]] = aug_section.get("by_id", {})

        items_section = data.get("items", {})
        self.components_meta: dict[str, dict[str, Any]] = items_section.get("components", {})
        self.completed_items: dict[str, dict[str, Any]] = items_section.get("completed", {})
        self.item_recipes: dict[str, list[str]] = items_section.get("item_recipes", {})
        self.recipe_lookup: dict[str, list[str]] = items_section.get("recipe_lookup", {})

        champ_section = data.get("champions", {})
        self.champions_by_api: dict[str, dict[str, Any]] = champ_section.get("by_api", {})
        self.tf_unit_to_api: dict[str, str] = champ_section.get("tf_id_to_api", {})
        self.active_units_map: dict[str, dict[str, Any]] = champ_section.get("active_units", {})
        self.traits_map: dict[str, dict[str, Any]] = data.get("traits", {})
        self._unit_lookup_by_norm: dict[str, dict[str, Any]] = {}
        self._unit_appearance_counts: Counter[str] = Counter()
        self._unit_comp_slugs: dict[str, set[str]] = {}

        # 预计算全阵容成装 IDF 权重（区分通用装备与阵容专属核心装）
        self._item_idf: dict[str, float] = {}
        self._comp_trait_tokens: dict[str, set[str]] = {}
        self._comp_standard_items: dict[str, list[str]] = {}
        self._comp_emblem_items: dict[str, list[str]] = {}
        self._unit_search_hints: dict[str, set[str]] = {}
        for tok in (data.get("search_index") or {}).get("tokens", []):
            if isinstance(tok, dict) and tok.get("type") == "unit" and tok.get("entityId"):
                keys = {str(k).lower() for k in (tok.get("searchKeys") or [])}
                tags = {str(t).lower() for t in (tok.get("meta", {}).get("tags") or [])}
                self._unit_search_hints[str(tok["entityId"])] = keys | tags
                for slug in tok.get("slugs") or []:
                    self._unit_comp_slugs.setdefault(str(slug), set()).add(str(tok["entityId"]))
        self._build_precomputed_indexes()
        self._unit_lookup_by_norm = {}
        for uid, info in self.active_units_map.items():
            if isinstance(info, dict):
                self._unit_lookup_by_norm.setdefault(normalize_token(uid), info)
        for api, info in self.champions_by_api.items():
            if isinstance(info, dict):
                norm = normalize_token(api)
                current = self._unit_lookup_by_norm.get(norm)
                if current is None:
                    self._unit_lookup_by_norm[norm] = info

    def _build_precomputed_indexes(self) -> None:
        n_comps = max(1, len(self.compositions))
        item_df: Counter[str] = Counter()

        for comp in self.compositions:
            slug = comp.get("slug", "")
            comp_games = max(1, int(comp.get("games") or 1))
            rec_items = [str(it) for it in comp.get("recommended_items", [])]
            std_items: list[str] = []
            emb_items: list[str] = []
            seen_in_comp: set[str] = set()

            for it in rec_items:
                if it not in self.item_recipes:
                    continue
                if "Emblem" in it:
                    emb_items.append(it)
                else:
                    std_items.append(it)
                if it not in seen_in_comp:
                    item_df[it] += 1
                    seen_in_comp.add(it)

            self._comp_standard_items[slug] = std_items
            self._comp_emblem_items[slug] = emb_items

            for uid in comp.get("units") or []:
                self._unit_appearance_counts[str(uid)] += comp_games

            t_tokens: set[str] = set()
            for tr in comp.get("traits", []):
                t_tokens.update(_extract_trait_tokens(str(tr)))
            t_tokens.update(_extract_trait_tokens(str(comp.get("name_en", ""))))
            self._comp_trait_tokens[slug] = t_tokens

        for it, df in item_df.items():
            # IDF 平滑加权，专属核心装权重高于全员通用装
            self._item_idf[it] = 1.0 + math.log((n_comps + 1.0) / (df + 1.0))

    # -----------------------------------------------------------------------
    # 辅助名称解析
    # -----------------------------------------------------------------------

    def get_component_cn(self, comp_api: str) -> str:
        info = self.components_meta.get(comp_api, {})
        return self._localized(info, comp_api.replace("TFT_Item_", ""))

    def get_item_cn(self, item_id: str) -> str:
        return self._localized(self.completed_items.get(item_id, {}), item_id)

    def get_unit_cn(self, unit_id: str) -> str:
        api = self.tf_unit_to_api.get(unit_id, unit_id)
        info = self.champions_by_api.get(api) or self.champions_by_api.get(unit_id) or {}
        return self._localized(info, unit_id.replace("DA_", "").replace("19", ""))

    def _get_comp_core_units_cn(self, comp: dict[str, Any], limit: int = 5) -> list[str]:
        units = comp.get("units", [])
        enriched: list[tuple[int, str]] = []
        for uid in units:
            api = self.tf_unit_to_api.get(uid, uid)
            info = self.champions_by_api.get(api) or self.champions_by_api.get(uid) or {}
            cost = info.get("cost")
            cost_val = int(cost) if isinstance(cost, int) else 0
            enriched.append((cost_val, self.get_unit_cn(uid)))
        # 优先展示高费主 C / 主坦
        enriched.sort(key=lambda x: x[0], reverse=True)
        return [name for _, name in enriched[:limit]]

    # -----------------------------------------------------------------------
    # 1. 当前可合成成装分析
    # -----------------------------------------------------------------------

    def get_craftable_items(
        self,
        owned_components: list[str],
        reference_comps: list[dict[str, Any]] | None = None,
    ) -> list[CraftableItemSuggestion]:
        """根据当前备战席散件库存，计算所有立即可合成的成装及适配阵容排序。"""
        counts = Counter(owned_components)
        if sum(counts.values()) < 2:
            return []

        ref_pool = reference_comps if reference_comps is not None else self.compositions[:10]
        seen_ids: set[str] = set()
        results: list[CraftableItemSuggestion] = []

        for combo_key, item_ids in self.recipe_lookup.items():
            parts = combo_key.split("+")
            if len(parts) != 2:
                continue
            c1, c2 = parts
            can_craft = (counts[c1] >= 2) if c1 == c2 else (counts[c1] >= 1 and counts[c2] >= 1)
            if not can_craft:
                continue

            for item_id in item_ids:
                if item_id in seen_ids:
                    continue
                seen_ids.add(item_id)
                info = self.completed_items.get(item_id, {})
                is_emblem = "Emblem" in item_id

                matched_names: list[str] = []
                for comp in ref_pool:
                    if item_id in comp.get("recommended_items", []):
                        matched_names.append(self._localized(comp, comp.get("slug", "")))

                # 基础通用/热门成装排序权重：适配高强度阵容数量 + IDF 含金量（纹章排在常规成装后除非专精）
                avp_bonus = sum(max(0.0, 5.2 - float(c.get("avp") or 4.5)) for c in ref_pool if item_id in c.get("recommended_items", []))
                score = avp_bonus * (0.65 if is_emblem else 1.0) + len(matched_names) * 0.5

                results.append(
                    CraftableItemSuggestion(
                        item_id=item_id,
                        name_cn=self._localized(info, item_id),
                        name_en=info.get("name_en", item_id),
                        components=info.get("composition", parts),
                        components_cn=info.get("composition_cn", [self.get_component_cn(c1), self.get_component_cn(c2)]),
                        is_emblem=is_emblem,
                        fit_comp_count=len(matched_names),
                        top_comp_names=matched_names[:3],
                        priority_score=round(score, 2),
                    )
                )

        results.sort(key=lambda x: (x.is_emblem, -x.priority_score, x.name_cn))
        return results

    # -----------------------------------------------------------------------
    # 2. 海克斯评估与推荐排序
    # -----------------------------------------------------------------------

    def _augment_comp_synergy(self, aug_id: str, aug_info: dict[str, Any]) -> list[tuple[dict[str, Any], float]]:
        """计算单个海克斯与各强势阵容的联动度。"""
        related_slugs = set(aug_info.get("related_slugs") or [])
        aug_tokens = _extract_trait_tokens(aug_id)
        aug_tokens.update(_extract_trait_tokens(str(aug_info.get("name_en", ""))))
        desc_en = str(aug_info.get("desc_cn", "")).lower()

        synergies: list[tuple[dict[str, Any], float]] = []
        for comp in self.compositions:
            slug = comp.get("slug", "")
            sim_score = 0.0
            if slug in related_slugs:
                sim_score += 2.0

            comp_traits = self._comp_trait_tokens.get(slug, set())
            overlap = aug_tokens & comp_traits
            if overlap:
                sim_score += 1.5 * len(overlap)

            # 描述文本命中阵容核心羁绊
            for tr in comp_traits:
                if len(tr) >= 4 and tr in desc_en:
                    sim_score += 1.0

            if sim_score > 0:
                avp = float(comp.get("avp") or 4.5)
                meta_factor = max(0.3, 5.2 - avp)
                synergies.append((comp, sim_score * meta_factor))

        synergies.sort(key=lambda x: x[1], reverse=True)
        return synergies

    def evaluate_augments(
        self,
        augment_ids: list[str | None],
        owned_components: list[str] | None = None,
        target_comp: dict[str, Any] | None = None,
    ) -> list[AugmentSuggestion]:
        """对识别出的海克斯选项（最多 3 个，保留原始 Left/Center/Right slot_index）进行评估与排序。"""
        owned = owned_components or []
        valid_pairs = [
            (idx, aid)
            for idx, aid in enumerate(augment_ids)
            if aid and aid in self.augments_by_id
        ]
        if not valid_pairs:
            return []

        scored: list[AugmentSuggestion] = []
        target_traits = (
            {
                token
                for trait in (target_comp.get("traits") or [])
                for token in _extract_trait_tokens(str(trait))
            }
            if target_comp
            else set()
        )
        target_damage = ""
        if target_comp:
            target_carries = target_comp.get("carries_items") or []
            target_main_c = next(
                (
                    entry
                    for entry in target_carries
                    if str(entry.get("role") or "").lower() == "carry"
                ),
                target_carries[0] if target_carries else {},
            )
            target_item_ids = " ".join(str(x).lower() for x in (target_main_c.get("items") or []))
            magic_kws = ("rabadon", "archangel", "bluebuff", "jeweled", "voidstaff", "morello", "nashor")
            physical_kws = ("infinity", "lastwhisper", "rageblade", "bloodthirster", "giantslayer", "handofjustice")
            if any(k in target_item_ids for k in magic_kws):
                target_damage = "magic"
            elif any(k in target_item_ids for k in physical_kws):
                target_damage = "physical"

        for slot_idx, aug_id in valid_pairs:
            info = self.augments_by_id[aug_id]
            tier = info.get("tier")
            tier_label = info.get("tier_label", "未知")
            desc_all = f"{info.get('name_en', '')} {info.get('desc_cn', '')}".lower()

            score = 50.0
            reasons: list[str] = []

            # 0) 若已同步 Riot 官方高分局真实海克斯统计 (AVP / 前四率)，直接纳入核心加权
            real_avp = info.get("avp")
            real_top4 = info.get("top4_rate")
            real_games = int(info.get("games") or 0)
            if isinstance(real_avp, (int, float)) and real_games >= 1:
                sample_weight = 1.0 if real_games >= 3 else 0.5
                score += max(-15.0, min(22.0, (4.50 - float(real_avp)) * 18.0 * sample_weight))
                top4_txt = f" · 前四{float(real_top4):.0f}%" if isinstance(real_top4, (int, float)) else ""
                reasons.append(f"真实AVP {float(real_avp):.2f}{top4_txt}")

            # 1) 品质基线加权
            if tier == 3:
                score += 12.0
            elif tier == 2:
                score += 8.0
            elif tier == 1:
                score += 5.0

            # 2) 与版本高胜率/低 AVP 阵容的联动
            synergies = self._augment_comp_synergy(aug_id, info)
            matched_comp_labels: list[str] = []
            if synergies:
                top_syn_score = sum(val for _, val in synergies[:2])
                score += min(25.0, top_syn_score * 5.0)
                for c, _ in synergies[:2]:
                    avp_str = f"{c['avp']:.2f}" if c.get("avp") is not None else "-"
                    matched_comp_labels.append(f"{c['name_cn']}(AVP {avp_str})")
                reasons.append(f"契合版本强阵: {' / '.join(matched_comp_labels)}")

            # 3) 词条定位识别（经济 / 装备 / 纹章 / 战力）
            is_crest = any(k in desc_all for k in _CREST_KEYWORDS)
            is_econ = any(k in desc_all for k in _ECON_KEYWORDS)
            is_item = any(k in desc_all for k in _ITEM_KEYWORDS)
            is_combat = any(k in desc_all for k in _COMBAT_KEYWORDS)

            if is_crest and synergies:
                score += 6.0
                reasons.append("高羁绊纹章加成")
            if is_item:
                # 备战席散件偏少时，装备类海克斯价值更高
                bonus = 9.0 if len(owned) <= 2 else 6.0
                score += bonus
                reasons.append("补充装备资源")
            if is_econ:
                score += 7.5
                reasons.append("运营节奏/经济提速")
            if is_combat:
                score += 6.5
                reasons.append("直接战力提升")

            if target_comp:
                target_match = False
                aug_tokens = _extract_trait_tokens(info.get("name_en", ""))
                aug_tokens.update(_extract_trait_tokens(aug_id))
                trait_overlap = aug_tokens & target_traits
                is_dedicated = is_crest and bool(trait_overlap)
                is_core_trait_s = bool(trait_overlap) and is_combat
                is_unrelated_crest = is_crest and not trait_overlap
                damage_match = (
                    (target_damage == "magic" and any(k in desc_all for k in ("ability power", "法强", "法术", "魔法")))
                    or (target_damage == "physical" and any(k in desc_all for k in ("attack damage", "攻击力", "物理")))
                )
                if is_dedicated or is_core_trait_s:
                    target_match = True
                    score += 25.0
                    reasons.append("专属转职海克斯，按 S 级优先")
                elif trait_overlap:
                    target_match = True
                    score += 18.0
                    reasons.append("契合目标阵容羁绊")
                elif damage_match:
                    target_match = True
                    score += 18.0
                    reasons.append("契合主C物理/法系属性")
                else:
                    score -= 10.0
                    reasons.append("不搭目标阵容，降低优先级")
                if not target_match:
                    score = min(score, 57.0)

            if not reasons:
                reasons.append(f"{tier_label}阶通用强化")

            final_score = round(score, 1)
            target_match = bool(target_comp)
            if target_comp:
                aug_tokens = _extract_trait_tokens(info.get("name_en", ""))
                aug_tokens.update(_extract_trait_tokens(aug_id))
                trait_overlap = aug_tokens & target_traits
                is_dedicated = is_crest and bool(trait_overlap)
                damage_match = (
                    (target_damage == "magic" and any(k in desc_all for k in ("ability power", "法强", "法术", "魔法")))
                    or (target_damage == "physical" and any(k in desc_all for k in ("attack damage", "攻击力", "物理")))
                )
                if is_dedicated or is_core_trait_s:
                    fit_grade, fit_badge_text, fit_badge_color = "S", "S级 · 专属神选", "#D97706"
                elif is_unrelated_crest:
                    fit_grade, fit_badge_text, fit_badge_color = "D", "D级 · 完全不搭", "#7F1D1D"
                elif trait_overlap or damage_match or is_item:
                    fit_grade, fit_badge_text, fit_badge_color = "A", "A级 · 高度适配", "#16A34A"
                elif is_econ or is_combat:
                    fit_grade, fit_badge_text, fit_badge_color = "B", "B级 · 常规可用", "#2563EB"
                elif target_match:
                    fit_grade, fit_badge_text, fit_badge_color = "C", "C级 · 勉强过渡", "#64748B"
                else:
                    fit_grade, fit_badge_text, fit_badge_color = "D", "D级 · 完全不搭", "#7F1D1D"
            elif final_score >= 82.0:
                fit_grade, fit_badge_text, fit_badge_color = "S", "S级 · 专属神选", "#D97706"
            elif final_score >= 68.0:
                fit_grade, fit_badge_text, fit_badge_color = "A", "A级 · 高度适配", "#16A34A"
            elif final_score >= 58.0:
                fit_grade, fit_badge_text, fit_badge_color = "B", "B级 · 常规可用", "#2563EB"
            else:
                fit_grade, fit_badge_text, fit_badge_color = "C", "C级 · 勉强过渡", "#64748B"

            scored.append(
                AugmentSuggestion(
                    aug_id=aug_id,
                    name_cn=self._localized(info, aug_id),
                    name_en=info.get("name_en", aug_id),
                    tier=tier,
                    tier_label=tier_label,
                    score=final_score,
                    is_recommended=False,
                    fit_grade=fit_grade,
                    fit_badge_text=fit_badge_text,
                    fit_badge_color=fit_badge_color,
                    matched_comps=matched_comp_labels,
                    reason="；".join(reasons[:2]),
                    slot_index=slot_idx,
                    avp=float(real_avp) if isinstance(real_avp, (int, float)) else None,
                    top4_rate=float(real_top4) if isinstance(real_top4, (int, float)) else None,
                )
            )

        scored.sort(key=lambda x: x.score, reverse=True)
        if scored:
            scored[0].is_recommended = True
        return scored

    # -----------------------------------------------------------------------
    # 3. Top 3 最契合阵容推荐
    # -----------------------------------------------------------------------

    def recommend_compositions(
        self,
        owned_components: list[str],
        active_augments: list[str] | None = None,
        top_k: int = 3,
    ) -> list[CompRecommendation]:
        """综合 AVP 版本强度、当前已有/锁定棋子、散件可合成成装、海克斯契合度，推荐 Top 3 阵容。"""
        owned_counter = Counter(owned_components)
        craftable_all = self.get_craftable_items(owned_components, reference_comps=self.compositions)
        craftable_ids = {c.item_id: c for c in craftable_all}

        # 预处理当前激活海克斯的联动阵容映射
        aug_comp_bonus: dict[str, float] = {}
        aug_comp_reasons: dict[str, list[str]] = {}
        for aid in (active_augments or []):
            if aid not in self.augments_by_id:
                continue
            info = self.augments_by_id[aid]
            for comp, syn_val in self._augment_comp_synergy(aid, info):
                slug = comp.get("slug", "")
                aug_comp_bonus[slug] = aug_comp_bonus.get(slug, 0.0) + min(22.0, syn_val * 5.0)
                aug_comp_reasons.setdefault(slug, []).append(info.get("name_cn", aid))

        has_special_emblem_base = owned_counter["TFT_Item_Spatula"] > 0 or owned_counter["TFT_Item_FryingPan"] > 0

        recommendations: list[CompRecommendation] = []
        for comp in self.compositions:
            slug = comp.get("slug", "")
            avp = comp.get("avp")
            avp_val = float(avp) if avp is not None else 4.6

            # 1) 版本强度分 (0 ~ 55)：AVP 3.2 -> ~55 分，4.5 -> ~35 分
            meta_score = max(15.0, min(58.0, 58.0 - max(0.0, avp_val - 3.0) * 15.0))
            if comp.get("win_share_pct"):
                meta_score += min(4.0, float(comp["win_share_pct"]) * 0.6)

            # 2) 装备散件契合分 (0 ~ 30)
            std_items = self._comp_standard_items.get(slug, [])
            emb_items = self._comp_emblem_items.get(slug, [])
            item_score = 0.0
            craftable_for_comp: list[str] = []
            missing_for_comp: list[str] = []

            # 按 IDF 权重排序该阵容的核心装备，聚焦前 12 件代表性装备
            weighted_std = sorted(std_items, key=lambda it: self._item_idf.get(it, 1.0), reverse=True)[:12]
            for it in weighted_std:
                idf = self._item_idf.get(it, 1.0)
                recipe = self.item_recipes.get(it, [])
                if it in craftable_ids:
                    item_score += 4.5 * idf
                    craftable_for_comp.append(self.get_item_cn(it))
                elif len(recipe) == 2:
                    c1, c2 = recipe
                    if owned_counter[c1] > 0 or owned_counter[c2] > 0:
                        item_score += 1.6 * idf
                        miss = c2 if owned_counter[c1] > 0 else c1
                        missing_for_comp.append(f"{self.get_item_cn(it)}(缺{self.get_component_cn(miss)})")

            # 若手中有金铲铲/金锅锅，且可合出该阵容专属转职纹章，大幅加分
            if has_special_emblem_base:
                for emb_id in emb_items:
                    if emb_id in craftable_ids:
                        item_score += 14.0
                        craftable_for_comp.insert(0, self.get_item_cn(emb_id))

            item_score = min(32.0, item_score)

            # 3) 海克斯联动分 (0 ~ 22)
            aug_score = min(22.0, aug_comp_bonus.get(slug, 0.0))

            # 主面板只按版本强度与吃分率排序，不随场上棋子或海克斯变化。
            total_fit = round(min(150.0, meta_score + item_score + aug_score), 1)

            reason_parts: list[str] = []
            if avp is not None and avp <= 4.1:
                reason_parts.append(f"版本高强(AVP {avp:.2f})")
            if slug in aug_comp_reasons:
                reason_parts.append(f"适配海克斯[{'/'.join(aug_comp_reasons[slug][:2])}]")
            if craftable_for_comp:
                reason_parts.append(f"可直接合成[{'、'.join(craftable_for_comp[:2])}]")
            elif missing_for_comp:
                reason_parts.append(f"散件半成型[{missing_for_comp[0]}]")
            if not reason_parts:
                reason_parts.append("高胜率常规运营选择")

            carries_preview: list[dict[str, Any]] = []
            for ci in (comp.get("carries_items") or [])[:2]:
                uid_c = str(ci.get("unit_id", ""))
                if not uid_c:
                    continue
                its = [
                    {"id": it_id, "name_cn": self.get_item_cn(it_id)}
                    for it_id in (ci.get("items") or [])[:3]
                ]
                if its:
                    carries_preview.append(
                        {
                            "unit_id": uid_c,
                            "unit_name_cn": self.get_unit_cn(uid_c),
                            "role_label": "主C" if ci.get("is_carry") else "主坦",
                            "items": its,
                        }
                    )

            recommendations.append(
                CompRecommendation(
                    slug=slug,
                    name_cn=self._localized(comp, slug),
                    name_en=comp.get("name_en", slug),
                    avp=avp,
                    win_share_pct=comp.get("win_share_pct"),
                    top4_share_pct=comp.get("top4_share_pct"),
                    fit_score=total_fit,
                    core_units_cn=self._get_comp_core_units_cn(comp, limit=5),
                    core_units_ids=[
                        str(uid)
                        for uid in sorted(
                            (comp.get("units") or []),
                            key=lambda u: int(self.get_unit_info(str(u)).get("cost") or 1),
                            reverse=True,
                        )[:5]
                    ],
                    craftable_for_comp=craftable_for_comp[:4],
                    missing_for_comp=missing_for_comp[:3],
                    reason="；".join(reason_parts),
                    matched_units_cn=[],
                    carries_preview=carries_preview,
                )
            )

        recommendations.sort(
            key=lambda r: (r.fit_score, -(r.avp if r.avp is not None else 9.0)),
            reverse=True,
        )
        return recommendations[:top_k]

    # -----------------------------------------------------------------------
    # 4. 下一轮选秀优先散件推荐
    # -----------------------------------------------------------------------

    def recommend_carousel_components(
        self,
        owned_components: list[str],
        top_comps: list[CompRecommendation],
        top_n: int = 4,
    ) -> list[CarouselPriority]:
        """根据 Top 3 推荐阵容所需成装及当前缺件，计算下一轮选秀散件抓取优先级。"""
        owned_counter = Counter(owned_components)
        comp_scores: dict[str, float] = {}
        comp_targets: dict[str, list[str]] = {}

        # 标准选秀散件池（排除特殊模式道具）
        excluded = {"TFT_Item_CursedBlade", "TFT_Item_HextechChestguard"}

        for rank_idx, rec in enumerate(top_comps):
            rank_weight = 1.4 - rank_idx * 0.25  # Top 1 权重最高
            slug = rec.slug
            std_items = self._comp_standard_items.get(slug, [])
            top_sig_items = sorted(std_items, key=lambda it: self._item_idf.get(it, 1.0), reverse=True)[:10]

            for item_id in top_sig_items:
                recipe = self.item_recipes.get(item_id, [])
                if len(recipe) != 2:
                    continue
                c1, c2 = recipe
                if c1 in excluded or c2 in excluded:
                    continue

                idf = self._item_idf.get(item_id, 1.0)
                item_cn = self.get_item_cn(item_id)

                # 若已拥有其中一件，急需另一件完成直接合成 -> 给予高额补全加权
                if c1 == c2:
                    if owned_counter[c1] == 1:
                        comp_scores[c1] = comp_scores.get(c1, 0.0) + 4.0 * idf * rank_weight
                        comp_targets.setdefault(c1, []).append(f"{item_cn}(1缺1)")
                    else:
                        comp_scores[c1] = comp_scores.get(c1, 0.0) + 0.9 * idf * rank_weight
                else:
                    has_c1 = owned_counter[c1] > 0
                    has_c2 = owned_counter[c2] > 0
                    if has_c1 and not has_c2:
                        comp_scores[c2] = comp_scores.get(c2, 0.0) + 4.0 * idf * rank_weight
                        comp_targets.setdefault(c2, []).append(f"{item_cn}(配{self.get_component_cn(c1)})")
                    elif has_c2 and not has_c1:
                        comp_scores[c1] = comp_scores.get(c1, 0.0) + 4.0 * idf * rank_weight
                        comp_targets.setdefault(c1, []).append(f"{item_cn}(配{self.get_component_cn(c2)})")
                    elif not has_c1 and not has_c2:
                        comp_scores[c1] = comp_scores.get(c1, 0.0) + 0.8 * idf * rank_weight
                        comp_scores[c2] = comp_scores.get(c2, 0.0) + 0.8 * idf * rank_weight

        # 若暂无明确缺件信号（如开局全空），按通用高出场散件统计
        if not comp_scores:
            for c_api in self.components_meta:
                if c_api not in excluded:
                    comp_scores[c_api] = 1.0

        priorities: list[CarouselPriority] = []
        for comp_api, score in comp_scores.items():
            targets = list(dict.fromkeys(comp_targets.get(comp_api, [])))[:3]
            reason = (
                f"可立刻合成 {' / '.join(targets)}"
                if targets
                else "契合推荐阵容核心装备需求"
            )
            priorities.append(
                CarouselPriority(
                    component_api=comp_api,
                    name_cn=self.get_component_cn(comp_api),
                    priority_score=round(score, 2),
                    completable_targets=targets,
                    reason=reason,
                )
            )

        priorities.sort(key=lambda p: p.priority_score, reverse=True)
        return priorities[:top_n]

    # -----------------------------------------------------------------------
    # 统一推荐入口
    # -----------------------------------------------------------------------

    def recommend(
        self,
        owned_components: list[str],
        offered_augments: list[str] | None = None,
        picked_augments: list[str] | None = None,
        target_comp_slug: str | None = None,
        top_k: int = 3,
    ) -> dict[str, Any]:
        """
        统一计算当前局面的全套推荐结果（供 CLI 测试与阶段四 PyQt6 悬浮窗直接消费）。
        """
        offered = offered_augments or []
        picked = picked_augments or []
        active_augs = list(dict.fromkeys([*picked, *offered]))

        top_comps = self.recommend_compositions(
            owned_components=[],
            active_augments=[],
            top_k=top_k,
        )
        ref_comp_dicts = [
            next((c for c in self.compositions if c.get("slug") == r.slug), {})
            for r in top_comps
        ]
        craftable_items = self.get_craftable_items(
            owned_components=owned_components,
            reference_comps=[c for c in ref_comp_dicts if c] or self.compositions[:10],
        )
        target_comp = (
            next(
                (c for c in self.compositions if c.get("slug") == target_comp_slug),
                None,
            )
            if target_comp_slug
            else None
        )
        augment_eval = self.evaluate_augments(
            augment_ids=offered,
            owned_components=owned_components,
            target_comp=target_comp or (ref_comp_dicts[0] if ref_comp_dicts else None),
        )
        carousel = self.recommend_carousel_components(
            owned_components=owned_components,
            top_comps=top_comps,
            top_n=4,
        )

        return {
            "owned_components_cn": [self.get_component_cn(c) for c in owned_components],
            "augment_recommendations": [asdict(a) for a in augment_eval],
            "top_compositions": [asdict(c) for c in top_comps],
            "craftable_items": [asdict(it) for it in craftable_items],
            "carousel_priority": [asdict(p) for p in carousel],
        }

    # -----------------------------------------------------------------------
    # 5. 阵容图鉴与棋子筛选、运营思路生成
    # -----------------------------------------------------------------------

    def get_unit_info(self, unit_id: str) -> dict[str, Any]:
        """获取单个弈子的标准信息 (id, name_cn, cost)。"""
        if unit_id in self.active_units_map:
            u = self.active_units_map[unit_id]
            return {
                "id": unit_id,
                "name_cn": self._localized(u, self.get_unit_cn(unit_id)),
                "name_en": u.get("name_en") or unit_id,
                "cost": int(u["cost"]) if isinstance(u.get("cost"), int) else 1,
            }
        norm = normalize_token(unit_id)
        norm_info = self._unit_lookup_by_norm.get(norm)
        if norm_info:
            return {
                "id": unit_id,
                "name_cn": self._localized(norm_info, self.get_unit_cn(unit_id)),
                "name_en": norm_info.get("name_en") or unit_id,
                "cost": int(norm_info["cost"]) if isinstance(norm_info.get("cost"), int) else 1,
            }
        api = self.tf_unit_to_api.get(unit_id, unit_id)
        info = self.champions_by_api.get(api) or self.champions_by_api.get(unit_id) or {}
        cost = info.get("cost")
        return {
            "id": unit_id,
            "name_cn": self._localized(info, self.get_unit_cn(unit_id)),
            "name_en": info.get("name_en") or unit_id,
            "cost": int(cost) if isinstance(cost, int) else 1,
        }

    def get_core_unit_ids(self, slug: str) -> list[str]:
        """Return configured item carriers, or the two highest-cost units as fallback."""
        comp = next((entry for entry in self.compositions if entry.get("slug") == slug), None)
        if not comp:
            return []

        configured_ids = list(dict.fromkeys(
            str(entry.get("unit_id"))
            for entry in (comp.get("carries_items") or [])
            if isinstance(entry, dict) and entry.get("unit_id")
        ))
        if configured_ids:
            return configured_ids

        units = list(dict.fromkeys(str(unit_id) for unit_id in (comp.get("units") or []) if unit_id))
        units.sort(
            key=lambda unit_id: int(self.get_unit_info(unit_id).get("cost") or 1),
            reverse=True,
        )
        return units[:2]

    def get_active_units(self, cost_filter: int | None = None) -> list[dict[str, Any]]:
        """获取本赛季可上场弈子清单（支持按 1~5 费筛选，用于阵容图鉴筛选器）。"""
        if self.active_units_map:
            units = [
                {
                    **u,
                    "name_cn": self._localized(u, str(u.get("id") or "")),
                }
                for u in self.active_units_map.values()
            ]
        else:
            seen_ids: set[str] = set()
            units = []
            for comp in self.compositions:
                for uid in comp.get("units", []):
                    if uid not in seen_ids:
                        seen_ids.add(uid)
                        units.append(self.get_unit_info(uid))

        if cost_filter is not None:
            if cost_filter >= 5:
                units = [u for u in units if (u.get("cost") or 1) >= 5]
            else:
                units = [u for u in units if u.get("cost") == cost_filter]

        units.sort(key=lambda u: (int(u.get("cost") or 1), u.get("name_cn", "")))
        return units

    def get_trait_cn(self, trait_id: str) -> str:
        if trait_id in self.traits_map:
            return self._localized(self.traits_map[trait_id], trait_id)
        s = re.sub(r"^DA_", "", trait_id)
        s = re.sub(r"\d+$", "", s)
        return s

    def get_comp_name(self, comp: dict[str, Any]) -> str:
        return self._localized(comp, str(comp.get("slug") or ""))

    def filter_compositions_by_units(self, selected_unit_ids: list[str]) -> list[dict[str, Any]]:
        """根据用户选中的 1~3 个场上棋子过滤推荐阵容，优先展示全部包含者并按 AVP 排序。"""
        selected = [u for u in selected_unit_ids if u]
        rows: list[dict[str, Any]] = []

        for comp in self.compositions:
            comp_units = set(comp.get("units") or [])
            matched = [u for u in selected if u in comp_units]
            if selected and not matched:
                continue

            slug = comp.get("slug", "")
            units_detail = [self.get_unit_info(u) for u in (comp.get("units") or [])]
            units_detail.sort(key=lambda x: int(x.get("cost") or 1), reverse=True)

            rows.append(
                {
                    "slug": slug,
                    "name_cn": self._localized(comp, slug),
                    "name_en": comp.get("name_en", slug),
                    "avp": comp.get("avp"),
                    "win_share_pct": comp.get("win_share_pct"),
                    "top4_share_pct": comp.get("top4_share_pct"),
                    "matched_count": len(matched),
                    "is_exact_match": len(matched) == len(selected) if selected else True,
                    "units_detail": units_detail,
                }
            )

        rows.sort(
            key=lambda r: (
                -r["matched_count"],
                r["avp"] is None,
                r["avp"] if r["avp"] is not None else 99.0,
            )
        )
        return rows

    def get_comp_guide(self, slug: str) -> dict[str, Any] | None:
        """
        提取指定阵容的真实官方攻略详情（严禁伪造运营话术）：
        - 核心弈子与费用
        - TFTable comps.json 中的真实主C核心3件套（若无逐卡配置则回退真实阵容高权重成装）
        - TFTable comps.json 中的真实前排/后排站位分布
        - 关联海克斯 S/A 评级列表
        """
        comp = next((c for c in self.compositions if c.get("slug") == slug), None)
        if not comp:
            return None

        units_detail = [self.get_unit_info(u) for u in (comp.get("units") or [])]
        units_detail.sort(key=lambda x: int(x.get("cost") or 1), reverse=True)
        traits_cn = [self.get_trait_cn(str(t)) for t in (comp.get("traits") or [])][:5]

        def _item_detail(it_id: str) -> dict[str, Any]:
            info = self.completed_items.get(it_id, {})
            recipe = self.item_recipes.get(it_id, []) or info.get("composition", [])
            return {
                "id": it_id,
                "name_cn": self._localized(info, self.get_item_cn(it_id)),
                "components": recipe,
                "components_cn": info.get("composition_cn") or [self.get_component_cn(c) for c in recipe],
            }

        # 1) 每位核心英雄的真实推荐三件套，按输出装/防装属性区分【主C / 主坦 / 副C / 副坦】
        tank_kw = (
            "warmog", "gargoyle", "bramble", "dragon", "sunfire",
            "protectors", "steadfast", "crownguard", "evenshroud",
            "ionic", "redemption", "spiritvisage", "adaptive",
        )
        raw_equipped: list[dict[str, Any]] = []
        for idx, c_entry in enumerate((comp.get("carries_items") or [])[:6]):
            uid = str(c_entry.get("unit_id", ""))
            u_info = self.get_unit_info(uid)
            its_detail: list[dict[str, Any]] = []
            for it_id in (c_entry.get("items") or [])[:3]:
                its_detail.append(_item_detail(it_id))
            if not its_detail:
                continue
            tank_hits = sum(1 for it in its_detail if any(tk in it["id"].lower() for tk in tank_kw))
            offense_hits = len(its_detail) - tank_hits
            role_raw = str(c_entry.get("role") or "").lower()
            is_tank_role = (tank_hits > offense_hits) or (tank_hits == offense_hits and role_raw == "tank")
            raw_equipped.append(
                {
                    "unit_id": uid,
                    "unit_name_cn": u_info["name_cn"],
                    "unit_cost": u_info["cost"],
                    "is_carry": not is_tank_role,
                    "is_tank": is_tank_role,
                    "appearance_count": int(self._unit_appearance_counts.get(uid, 0)),
                    "orig_idx": idx,
                    "items": its_detail,
                }
            )

        offense_list = [e for e in raw_equipped if not e["is_tank"]]
        tank_list = [e for e in raw_equipped if e["is_tank"]]
        role_sort_key = lambda e: (
            int(e["appearance_count"]),
            int(e["unit_cost"] or 1),
            -int(e["orig_idx"]),
        )
        offense_list.sort(key=role_sort_key, reverse=True)
        tank_list.sort(key=role_sort_key, reverse=True)

        for i, e in enumerate(offense_list):
            if i == 0:
                e["role_label"], e["role_color"], e["role_order"] = "主C", "#FFD700", 0
            else:
                e["role_label"], e["role_color"], e["role_order"] = "副C", "#9333EA", 2

        for i, e in enumerate(tank_list):
            if i == 0:
                e["role_label"], e["role_color"], e["role_order"] = "主坦", "#2563EB", 1
            else:
                e["role_label"], e["role_color"], e["role_order"] = "副坦", "#0891B2", 3

        carries_core_items = sorted(offense_list + tank_list, key=lambda e: e["role_order"])
        role_by_uid = {e["unit_id"]: (e["role_label"], e["role_color"]) for e in carries_core_items}

        # 从王者局推荐成装第 4~6 位提取同定位平替；无命中时保留通用同定位装。
        recommended_item_ids = [str(x) for x in (comp.get("recommended_items") or [])]
        for carry in carries_core_items:
            current_ids = {it["id"] for it in carry["items"]}
            tank_items = any(
                any(tk in it["id"].lower() for tk in tank_kw)
                for it in carry["items"]
            )
            candidate_ids = [
                it_id
                for it_id in recommended_item_ids[3:6]
                if it_id not in current_ids
                and (
                    any(tk in it_id.lower() for tk in tank_kw) == tank_items
                    or it_id in self._comp_standard_items.get(slug, [])
                )
            ]
            carry["alternatives"] = [_item_detail(it_id) for it_id in candidate_ids[:3]]

        # 2) 真实棋盘前排 / 中排 / 后排站位分布（按 row/col 排序，并生成 4x7 可视化网格数据）
        carry_unit_ids = {c["unit_id"] for c in carries_core_items if c.get("is_carry")}
        if not carry_unit_ids and carries_core_items:
            carry_unit_ids.add(carries_core_items[0]["unit_id"])

        frontline_units: list[dict[str, Any]] = []
        midline_units: list[dict[str, Any]] = []
        backline_units: list[dict[str, Any]] = []
        by_row: dict[int, list[dict[str, Any]]] = {0: [], 1: [], 2: [], 3: []}
        board_cells: list[dict[str, Any]] = []

        sorted_pos = sorted(
            comp.get("board_positions") or [],
            key=lambda p: (int(p.get("row") or 0), int(p.get("col") or 0)),
        )
        occupied_cells: set[tuple[int, int]] = set()
        for p in sorted_pos:
            uid = str(p.get("unit_id", ""))
            if not uid:
                continue
            u_info = self.get_unit_info(uid)
            row_val = max(0, min(3, int(p.get("row") or 0)))
            col_val = max(0, min(6, int(p.get("col") or 0)))
            while (row_val, col_val) in occupied_cells and col_val < 6:
                col_val += 1
            occupied_cells.add((row_val, col_val))

            zone_val = str(p.get("zone") or "")
            is_c = uid in carry_unit_ids
            pos_rec = {
                "unit_id": uid,
                "name_cn": u_info["name_cn"],
                "cost": u_info["cost"],
                "row": row_val,
                "col": col_val,
                "is_carry": is_c,
                "zone": zone_val or ("front" if row_val <= 0 else ("mid" if row_val <= 2 else "back")),
            }
            board_cells.append(pos_rec)
            by_row.setdefault(row_val, []).append(pos_rec)
            if pos_rec["zone"] == "front":
                frontline_units.append(pos_rec)
            elif pos_rec["zone"] == "mid":
                midline_units.append(pos_rec)
            else:
                backline_units.append(pos_rec)

        is_reference_board = not bool(board_cells)
        if is_reference_board and units_detail:
            # 无官方棋盘坐标时：按近战坦克放第1排、输出/远程放第4排生成“参考站位”
            item_map_by_uid = {
                c["unit_id"]: [it["id"].lower() for it in (c.get("items") or [])]
                for c in carries_core_items
            }
            tank_hints = ("tank", "melee", "近战", "bodyguard", "juggernaut", "bruiser", "frontman")
            tank_items = ("warmog", "gargoyle", "bramble", "dragon", "sunfire", "protectors", "steadfast")
            back_hints = ("ranged", "远程", "adcaster", "apcaster", "swiftstriker", "arcanist", "trickshot")
            back_items = ("bluebuff", "shojin", "jeweled", "guinsoo", "infinity", "rabadon", "lastwhisper", "voidstaff")

            front_pool: list[dict[str, Any]] = []
            mid_pool: list[dict[str, Any]] = []
            back_pool: list[dict[str, Any]] = []

            for u in units_detail[:8]:
                uid = str(u["id"])
                hints = self._unit_search_hints.get(uid, set())
                its = item_map_by_uid.get(uid, [])
                u_traits = " ".join(str(x).lower() for x in (self.active_units_map.get(uid, {}).get("traits") or []))

                has_tank_item = any(any(tk in it for tk in tank_items) for it in its)
                has_back_item = any(any(bk in it for bk in back_items) for it in its)
                is_ranged = any(h in hints or h in u_traits for h in back_hints)
                is_melee = any(h in hints or h in u_traits for h in tank_hints)

                if has_back_item or (is_ranged and not has_tank_item):
                    back_pool.append(u)
                elif has_tank_item or is_melee:
                    front_pool.append(u)
                else:
                    mid_pool.append(u)

            # 确保主C若为近战也能合理分排，远程空缺时把高费无标签后移
            if not back_pool and mid_pool:
                back_pool.append(mid_pool.pop())
            if not front_pool and mid_pool:
                front_pool.append(mid_pool.pop(0))

            # 把前排放在第1排 (row 0, 溢出至 row 1)、中排在第2排 (row 1)、后排放在第4排 (row 3)
            front_cols = [3, 2, 4, 1, 5, 0, 6]
            mid_cols = [2, 4, 1, 5, 3, 0, 6]
            back_cols = [6, 0, 5, 1, 4, 2, 3]
            back_pool.sort(key=lambda u: u["id"] in carry_unit_ids, reverse=True)

            def _place_group(group: list[dict[str, Any]], pref_row: int, cols_order: list[int], overflow_row: int) -> None:
                for u in group:
                    uid = str(u["id"])
                    placed = False
                    for r_try in (pref_row, overflow_row):
                        for c_try in cols_order:
                            if (r_try, c_try) not in occupied_cells:
                                occupied_cells.add((r_try, c_try))
                                zone_val = "front" if r_try <= 0 else ("mid" if r_try <= 2 else "back")
                                rec = {
                                    "unit_id": uid,
                                    "name_cn": u["name_cn"],
                                    "cost": u["cost"],
                                    "row": r_try,
                                    "col": c_try,
                                    "is_carry": uid in carry_unit_ids,
                                    "zone": zone_val,
                                }
                                board_cells.append(rec)
                                by_row.setdefault(r_try, []).append(rec)
                                if zone_val == "front":
                                    frontline_units.append(rec)
                                elif zone_val == "mid":
                                    midline_units.append(rec)
                                else:
                                    backline_units.append(rec)
                                placed = True
                                break
                        if placed:
                            break

            _place_group(front_pool, 0, front_cols, 1)
            _place_group(mid_pool, 1, mid_cols, 2)
            _place_group(back_pool, 3, back_cols, 2)
            board_cells.sort(key=lambda x: (x["row"], x["col"]))

        real_notes = [str(n) for n in (comp.get("notes") or []) if n]

        # 3) 推荐成装及合成公式（筛选 4~5 件高 IDF 代表性成装）
        std_items = self._comp_standard_items.get(slug, [])
        top_item_ids = sorted(
            list(dict.fromkeys(std_items)),
            key=lambda it: self._item_idf.get(it, 1.0),
            reverse=True,
        )[:5]
        recommended_items: list[dict[str, Any]] = []
        for it_id in top_item_ids:
            info = self.completed_items.get(it_id, {})
            recipe = self.item_recipes.get(it_id, [])
            recommended_items.append(
                {
                    "id": it_id,
                    "name_cn": self._localized(info, it_id),
                    "components": recipe,
                    "components_cn": info.get("composition_cn", [self.get_component_cn(c) for c in recipe]),
                }
            )

        # 4) 推荐转职纹章：从装备库提取全部纹章，按核心羁绊契合度排序。
        emblem_candidates: list[tuple[float, str, dict[str, Any]]] = []
        comp_traits = self._comp_trait_tokens.get(slug, set())
        comp_emblem_ids = set(self._comp_emblem_items.get(slug, []))
        for item_id, info in self.completed_items.items():
            item_name = str(info.get("name_cn") or "")
            item_id_low = item_id.lower()
            if "emblem" not in item_id_low and "纹章" not in item_name:
                continue
            item_tokens = _extract_trait_tokens(item_id)
            item_tokens.update(_extract_trait_tokens(str(info.get("name_en") or "")))
            overlap = item_tokens & comp_traits
            score = 100.0 + 20.0 * len(overlap)
            if item_id in comp_emblem_ids:
                score += 50.0
            emblem_candidates.append((score, item_id, info))
        emblem_candidates.sort(key=lambda x: x[0], reverse=True)

        secondary_c = next(
            (e for e in carries_core_items if e.get("role_label") == "副C"),
            None,
        )
        wearer = secondary_c or (carries_core_items[-1] if carries_core_items else None)
        wearer_name = wearer["unit_name_cn"] if wearer else (
            units_detail[-1]["name_cn"] if units_detail else "核心挂件"
        )
        emblem_recommendations: list[dict[str, Any]] = []
        for _, item_id, _ in emblem_candidates[:3]:
            detail = _item_detail(item_id)
            components_cn = detail.get("components_cn") or []
            formula_cn = " + ".join(components_cn) if components_cn else "不可合成特殊纹章"
            emblem_recommendations.append(
                {
                    **detail,
                    "formula_cn": formula_cn,
                    "wearer_name": wearer_name,
                    "wearer_reason": "推荐给核心副C/挂件以开出高羁绊",
                }
            )

        # 5) 契合海克斯：按白银/黄金/棱彩各取 3~4 个，输出纯名称清单。
        aug_candidates: list[tuple[float, str, dict[str, Any]]] = []
        direct_augs = set(comp.get("augments") or [])

        for aug_id, ainfo in self.augments_by_id.items():
            rel_slugs = set(ainfo.get("related_slugs") or [])
            aug_tokens = _extract_trait_tokens(aug_id)
            aug_tokens.update(_extract_trait_tokens(str(ainfo.get("name_en", ""))))
            desc_low = f"{ainfo.get('name_en', '')} {ainfo.get('desc_cn', '')}".lower()

            syn = 0.0
            if aug_id in direct_augs or slug in rel_slugs:
                syn += 3.0
            overlap = aug_tokens & comp_traits
            if overlap:
                syn += 2.4 * len(overlap)
            for tr in comp_traits:
                if len(tr) >= 4 and tr in desc_low:
                    syn += 1.0
            tier_val = int(ainfo.get("tier") or 2)
            is_crest = any(k in desc_low for k in _CREST_KEYWORDS)
            is_dedicated = is_crest and (bool(overlap) or aug_id in direct_augs or slug in rel_slugs)

            gen_score = 0.0
            if any(k in desc_low for k in _COMBAT_KEYWORDS):
                gen_score += 2.2
            if any(k in desc_low for k in _ITEM_KEYWORDS):
                gen_score += 2.0
            if any(k in desc_low for k in _ECON_KEYWORDS):
                gen_score += 1.8

            if is_dedicated:
                aug_candidates.append((1000.0 + syn * 10.0 + tier_val, "dedicated", ainfo))
            elif syn > 0:
                aug_candidates.append((500.0 + syn * 10.0 + tier_val, "synergy", ainfo))
            elif gen_score > 0:
                aug_candidates.append((100.0 + gen_score * 5.0 + tier_val, "general", ainfo))
            else:
                aug_candidates.append((float(tier_val), "fallback", ainfo))

        aug_candidates.sort(key=lambda x: x[0], reverse=True)
        candidate_ids: list[str] = []
        for quality_tier in (1, 2, 3):
            tier_candidates = [
                ainfo["id"]
                for _, _, ainfo in aug_candidates
                if int(ainfo.get("tier") or 2) == quality_tier
            ]
            candidate_ids.extend(tier_candidates[:4])

        evaluated_augments = self.evaluate_augments(
            augment_ids=candidate_ids,
            target_comp=comp,
        )
        recommended_augments: list[dict[str, Any]] = []
        quality_groups: dict[str, list[dict[str, Any]]] = {
            "白色海克斯可用": [],
            "金色海克斯可用": [],
            "彩色海克斯可用": [],
        }
        quality_names = {1: "白色海克斯可用", 2: "金色海克斯可用", 3: "彩色海克斯可用"}
        for suggestion in evaluated_augments:
            quality_name = quality_names.get(int(suggestion.tier or 2), "金色海克斯可用")
            rec = {
                "aug_id": suggestion.aug_id,
                "name_cn": suggestion.name_cn,
                "quality_group": quality_name,
            }
            recommended_augments.append(rec)
            quality_groups[quality_name].append(rec)

        # 5) 运营节奏与前期过渡（基于真实羁绊低费牌与主C费用，不编造假站位/假话术）
        comp_trait_tokens = self._comp_trait_tokens.get(slug, set())
        # 汇总与阵容核心羁绊重合的 1~2 费低费体系打工牌
        early_candidates: list[dict[str, Any]] = []
        seen_early: set[str] = set()
        for u in units_detail:
            if int(u.get("cost") or 1) <= 2 and u["id"] not in seen_early:
                seen_early.add(u["id"])
                early_candidates.append(u)
        if len(early_candidates) < 3 and self.active_units_map:
            for uid_a, ua in self.active_units_map.items():
                if uid_a in seen_early:
                    continue
                c_val = int(ua.get("cost") or 9)
                if c_val not in (1, 2):
                    continue
                u_tr_tokens = set()
                for tr in ua.get("traits") or []:
                    u_tr_tokens.update(_extract_trait_tokens(str(tr)))
                is_comp_slug_unit = uid_a in self._unit_comp_slugs.get(slug, set())
                if (u_tr_tokens & comp_traits) or is_comp_slug_unit:
                    seen_early.add(uid_a)
                    early_candidates.append(
                        {"id": uid_a, "name_cn": ua.get("name_cn", uid_a), "cost": c_val}
                    )
                if len(early_candidates) >= 4:
                    break

        main_carry = next((e for e in carries_core_items if e.get("role_label") == "主C"), None)
        main_tank = next((e for e in carries_core_items if e.get("role_label") == "主坦"), None)
        main_carry_name = main_carry["unit_name_cn"] if main_carry else (
            units_detail[0]["name_cn"] if units_detail else "主C"
        )
        main_tank_name = main_tank["unit_name_cn"] if main_tank else "主坦"
        carry_cost = int(
            (main_carry["unit_cost"] if main_carry else None)
            or comp.get("comp_cost")
            or (units_detail[0]["cost"] if units_detail else 4)
        )

        if early_candidates:
            early_names = "、".join(f"{u['name_cn']}({u['cost']}费)" for u in early_candidates[:4])
            holder = early_candidates[0]["name_cn"]
            if self.language == "en":
                transition_txt = (
                    f"Early transition: use {early_names} to build traits; "
                    f"{holder} temporarily holds {main_carry_name}/{main_tank_name} items."
                )
            else:
                transition_txt = (
                    f"前期过渡：优先用 {early_names} 打工凑羁绊，"
                    f"由 {holder} 暂带 {main_carry_name} 或 {main_tank_name} 的装备过渡。"
                )
        else:
            transition_txt = (
                f"Early transition: keep low-cost synergies and build {main_carry_name} items."
                if self.language == "en"
                else f"前期过渡：优先留体系低费牌并合出 {main_carry_name} 核心装连胜过渡。"
            )

        if self.language == "en":
            if carry_cost <= 2:
                tempo_txt = "Tempo: stay at 2 stages for interest; at 3-1/3-2, reroll at level 5-6 for 3-star core."
            elif carry_cost == 3:
                tempo_txt = "Tempo: level 4 at 2-1, 5 at 2-5, 6 at 3-2, then slow-roll at 7 on 4-1."
            else:
                tempo_txt = "Tempo: level 4 at 2-1, 5 at 2-5, 6 at 3-2, push 8 at 4-1/4-2 and search 2-star core."
        elif carry_cost <= 2:
            tempo_txt = "升级节奏：【赌狗节奏】2阶段不升级吃利息，3-1 / 3-2 在 5~6 级卡利息慢 D 三星核心。"
        elif carry_cost == 3:
            tempo_txt = "升级节奏：【三费运营】2-1 升4，2-5 升5，3-2 升6，4-1 拉 7 级慢 D 三星主C与前排。"
        else:
            tempo_txt = "升级节奏：【速8运营】2-1 升4，2-5 升5，3-2 升6，4-1 / 4-2 拉 8 级大 D 搜出两星四费主C与前排体系牌后存钱上 9。"

        return {
            "slug": slug,
            "name_cn": self._localized(comp, slug),
            "name_en": comp.get("name_en", slug),
            "avp": comp.get("avp"),
            "win_share_pct": comp.get("win_share_pct"),
            "top4_share_pct": comp.get("top4_share_pct"),
            "units_detail": units_detail,
            "traits_cn": traits_cn,
            "carries_core_items": carries_core_items,
            "guide_ops": {
                "transition": transition_txt,
                "tempo": tempo_txt,
            },
            "positioning": {
                "frontline": frontline_units,
                "midline": midline_units,
                "backline": backline_units,
                "by_row": by_row,
                "board_cells": board_cells,
                "is_reference": is_reference_board,
                "has_board_data": bool(board_cells),
            },
            "notes": real_notes,
            "recommended_items": recommended_items,
            "recommended_augments": recommended_augments,
            "quality_groups": quality_groups,
            "emblem_recommendations": emblem_recommendations,
        }


# ---------------------------------------------------------------------------
# CLI 离线验证入口
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="TFT 辅助悬浮窗 - 阶段三推荐引擎离线测试")
    parser.add_argument(
        "--items",
        nargs="*",
        default=["TFT_Item_BFSword", "TFT_Item_TearOfTheGoddess", "TFT_Item_SparringGloves"],
        help="模拟备战席持有的散件 apiName 列表",
    )
    parser.add_argument(
        "--augments",
        nargs="*",
        default=None,
        help="模拟当前识别到的 3 个海克斯 ID (默认自动从库内抽取 3 个示例)",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    engine = RecommenderEngine()

    aug_ids = args.augments
    if not aug_ids:
        # 自动从 Set 19 库中挑选 3 个典型示例海克斯测试
        candidates = [k for k in engine.augments_by_id if "Crown" in k or "Arcanist" in k or "FOUR" in k or "Gold" in k]
        aug_ids = candidates[:3] if len(candidates) >= 3 else list(engine.augments_by_id.keys())[:3]

    report = engine.recommend(owned_components=args.items, offered_augments=aug_ids, top_k=3)

    print(f"\n[当前散件]: {', '.join(report['owned_components_cn']) or '无'}")

    print("\n=== 1. 海克斯推荐排序 ===")
    for idx, aug in enumerate(report["augment_recommendations"], start=1):
        star = "★最优推荐" if aug["is_recommended"] else f"顺位#{idx}"
        print(f"  [{star}] [{aug['tier_label']}] {aug['name_cn']} (评分 {aug['score']}) -> {aug['reason']}")

    print("\n=== 2. Top 3 最契合阵容 ===")
    for idx, comp in enumerate(report["top_compositions"], start=1):
        avp_txt = f"{comp['avp']:.2f}" if comp["avp"] is not None else "-"
        print(
            f"  #{idx} {comp['name_cn']} ({comp['name_en']}) | 契合分 {comp['fit_score']} | AVP {avp_txt}\n"
            f"      核心弈子: {', '.join(comp['core_units_cn'])}\n"
            f"      直接可合: {', '.join(comp['craftable_for_comp']) or '暂无'} | 理由: {comp['reason']}"
        )

    print("\n=== 3. 当前可直接合成成装 ===")
    if report["craftable_items"]:
        for it in report["craftable_items"][:6]:
            comps_str = " / ".join(it["top_comp_names"]) if it["top_comp_names"] else "通用"
            print(f"  - {it['name_cn']} ({' + '.join(it['components_cn'])}) | 适配强阵: {comps_str}")
    else:
        print("  - 散件不足两件，暂无可合成成装")

    print("\n=== 4. 下一轮选秀优先散件 ===")
    for idx, p in enumerate(report["carousel_priority"], start=1):
        print(f"  #{idx} {p['name_cn']} (权重 {p['priority_score']}) -> {p['reason']}")


if __name__ == "__main__":
    try:
        main()
    except Exception as err:
        print(f"[ERROR] 推荐引擎执行失败: {err}", file=sys.stderr)
        sys.exit(1)
