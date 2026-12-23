"""blockdata v1 + v2 サイドカー統合と NumPy 厳密ブロック検索エンジン。"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from importlib import resources
from types import MappingProxyType
from typing import Any

import numpy as np

from mcblueprint.blockdata import BlockData, BlockInfo, load_block_data, load_v2_sidecar
from mcblueprint.colorpack import ColorPack, load_colorpack
from mcblueprint.colors import face_linear, linear_to_oklab
from mcblueprint.errors import BlueprintError

VALID_FACES = frozenset({"side", "top", "bottom"})
VALID_SUPPORT_FACES = frozenset({"up", "down", "side"})
VALID_SUPPORT_SURFACES = frozenset({"full", "center", "rigid", "carpetSupport"})
SIDE_DIRECTIONS = ("north", "south", "east", "west")
FANTASY_TAGS = frozenset({"NETHER", "END_FANTASY"})
MAX_LIMIT = 50
DEFAULT_MINECRAFT_VERSION = "26.4.1"


@dataclass(frozen=True)
class SupportFlags:
    """単一面の独立支持フラグ。"""

    full: bool
    center: bool
    rigid: bool
    carpet_support: bool = False

    def matches(self, surface: str) -> bool:
        if surface == "full":
            return self.full
        if surface == "center":
            return self.center
        if surface == "rigid":
            return self.rigid
        if surface == "carpetSupport":
            return self.carpet_support
        raise BlueprintError(f"未対応の支持面条件です: {surface!r}")


EMPTY_SUPPORT = SupportFlags(full=False, center=False, rigid=False, carpet_support=False)


@dataclass(frozen=True)
class SupportProfile:
    """状態条件ごとの 6 面支持プロファイル。"""

    when: Mapping[str, str]
    faces: Mapping[str, SupportFlags]


@dataclass(frozen=True)
class PhysicsFlags:
    """ブロックの物理・自動接続メタデータ。"""

    gravity: bool
    waterloggable: bool
    replaceable: bool
    needs_persistent: bool
    multiblock: bool
    auto_connect: bool
    auto_state_kind: str
    dynamic_unverified: str
    flags: tuple[str, ...]


@dataclass(frozen=True)
class SurvivalRule:
    """ブロックの生存・支持要件。"""

    kind: str
    face: str | None = None
    required_support: str | None = None
    verification_status: str | None = None
    when_rules: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True)
class MultiCellSpec:
    """ドア・ベッド・背の高い植物などの複数セル構造定義。"""

    kind: str
    part_property: str
    base_value: str
    partner_value: str
    offset: tuple[int, int, int] | None
    offset_from_facing: bool


@dataclass(frozen=True)
class BlockRecord:
    """blockdata v1 と v2 サイドカーを統合した 1 ブロック分の不変レコード。"""

    block_id: str
    family: str | None
    shape: str
    material: str
    render: str
    tint: str
    default_properties: Mapping[str, str]
    context_tags: tuple[str, ...]
    physics: PhysicsFlags
    support_profiles: tuple[SupportProfile, ...]
    survival_rule: SurvivalRule
    multi_cell: MultiCellSpec | None
    default_up_support: SupportFlags
    default_down_support: SupportFlags
    default_side_support: SupportFlags
    is_self_supporting: bool
    median_oklab: Mapping[str, tuple[float, float, float] | None]
    family_variants: Mapping[str, str]

    def support_for_state(
        self, properties: Mapping[str, str] | None = None, face: str = "up"
    ) -> SupportFlags:
        """指定ブロック状態・面の支持フラグを返す。"""
        props = self.default_properties if properties is None else properties
        profile = _match_support_profile(self.support_profiles, props)
        if profile is None:
            return EMPTY_SUPPORT
        if face == "side":
            return _aggregate_side_support(profile.faces)
        return profile.faces.get(face, EMPTY_SUPPORT)


@dataclass(frozen=True)
class SearchQuery:
    """BlockIndex 検索クエリ。"""

    target_oklab: tuple[float, float, float] | None = None
    target_hex: str | None = None
    face: str = "side"
    shapes: tuple[str, ...] | None = None
    materials: tuple[str, ...] | None = None
    require_self_supporting: bool = False
    require_support_surface: str | None = None
    support_face: str = "up"
    include_tags: tuple[str, ...] | None = None
    exclude_tags: tuple[str, ...] | None = None
    allow_fantasy: bool = False
    text: str | None = None
    style_hint: str | None = None
    role_hint: str | None = None
    limit: int = 12


@dataclass(frozen=True)
class SearchCandidate:
    """検索結果の 1 候補。MCP search_blocks の出力契約に対応する。"""

    block_id: str
    family: str | None
    shape: str
    material: str
    median_oklab: tuple[float, float, float] | None
    color_distance: float | None
    harmony_score: float | None
    support_summary: Mapping[str, bool]
    context_tags: tuple[str, ...]
    family_variants: Mapping[str, str]

    def to_dict(self) -> dict[str, Any]:
        """MCP structuredContent 向けの camelCase 辞書へ変換する。"""
        return {
            "blockId": self.block_id,
            "family": self.family,
            "shape": self.shape,
            "material": self.material,
            "medianOklab": list(self.median_oklab) if self.median_oklab is not None else None,
            "colorDistance": self.color_distance,
            "harmonyScore": self.harmony_score,
            "supportSummary": dict(self.support_summary),
            "contextTags": list(self.context_tags),
            "familyVariants": dict(self.family_variants),
        }


def hex_to_oklab(hex_color: str) -> tuple[float, float, float]:
    """``#RRGGBB`` 形式の sRGB 16 進色コードを線形 sRGB 経由で OKLab へ変換する。"""
    text = hex_color.strip().lstrip("#")
    if len(text) != 6:
        raise BlueprintError(f"不正な 16 進色コードです: {hex_color!r}")
    try:
        channels = (
            int(text[0:2], 16) / 255.0,
            int(text[2:4], 16) / 255.0,
            int(text[4:6], 16) / 255.0,
        )
    except ValueError as exc:
        raise BlueprintError(f"不正な 16 進色コードです: {hex_color!r}") from exc
    linear = tuple(
        c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
        for c in channels
    )
    return linear_to_oklab(linear)


def _freeze_mapping(raw: Mapping[str, Any]) -> Mapping[str, Any]:
    return MappingProxyType(dict(raw))


def _parse_support_flags(raw: Mapping[str, Any]) -> SupportFlags:
    return SupportFlags(
        full=bool(raw.get("full", False)),
        center=bool(raw.get("center", False)),
        rigid=bool(raw.get("rigid", False)),
        carpet_support=bool(raw.get("carpetSupport", False)),
    )


def _aggregate_side_support(faces: Mapping[str, SupportFlags]) -> SupportFlags:
    sides = [faces.get(direction, EMPTY_SUPPORT) for direction in SIDE_DIRECTIONS]
    return SupportFlags(
        full=all(flag.full for flag in sides),
        center=all(flag.center for flag in sides),
        rigid=all(flag.rigid for flag in sides),
        carpet_support=all(flag.carpet_support for flag in sides),
    )


def _match_support_profile(
    profiles: Sequence[SupportProfile], properties: Mapping[str, str]
) -> SupportProfile | None:
    matches = [
        profile
        for profile in profiles
        if all(properties.get(key) == value for key, value in profile.when.items())
    ]
    if not matches:
        return None
    return max(matches, key=lambda profile: len(profile.when))


def _extract_face_oklab(
    info: BlockInfo, data: BlockData
) -> dict[str, tuple[float, float, float] | None]:
    result: dict[str, tuple[float, float, float] | None] = {}
    for face_name in ("side", "top", "bottom"):
        face_entry = info.faces.get(face_name)
        if face_entry is None:
            result[face_name] = None
            continue
        if info.tint == "none" or "tintedOklab" not in face_entry:
            oklab = face_entry["oklab"]
            result[face_name] = (
                float(oklab["L"][2]),
                float(oklab["a"][2]),
                float(oklab["b"][2]),
            )
        else:
            result[face_name] = linear_to_oklab(face_linear(info, face_entry, data))
    return result


@cache
def _load_style_map() -> Mapping[str, str]:
    vocab = json.loads(
        resources.files("mcblueprint.data")
        .joinpath("colorpack-vocabulary.json")
        .read_text(encoding="utf-8")
    )
    return MappingProxyType(dict(vocab.get("styleMap", {})))


def _lookup_prior(
    rows: Sequence[Mapping[str, Any]],
    when_chain: Sequence[Mapping[str, str]],
    role: str,
) -> Mapping[str, Any] | None:
    for when in when_chain:
        for row in rows:
            if row["when"] == when and role in row["roles"]:
                return row["roles"][role]
    return None


def _color_harmony_score(
    oklab: tuple[float, float, float], distribution: Mapping[str, Any]
) -> float:
    squared = 0.0
    for axis, value in zip(("L", "a", "b"), oklab, strict=True):
        quantiles = distribution["oklab"][axis]
        median = float(quantiles[2])
        iqr_half = (float(quantiles[3]) - float(quantiles[1])) / 2.0
        span_quarter = (float(quantiles[4]) - float(quantiles[0])) / 4.0
        scale = max(iqr_half, span_quarter, 0.02)
        diff = (value - median) / scale
        squared += diff * diff
    return math.exp(-0.5 * squared / 3.0)


class BlockIndex:
    """NumPy ベクトル化による決定論的ブロック検索インデックス。"""

    def __init__(
        self,
        version: str,
        records: Sequence[BlockRecord],
        colorpack: ColorPack | None = None,
    ) -> None:
        self.version = version
        self._colorpack = colorpack
        # block_id 昇順で固定し、すべてのタイブレークを決定論的にする。
        ordered = tuple(sorted(records, key=lambda rec: rec.block_id))
        self._records = ordered
        self._ids = tuple(rec.block_id for rec in ordered)
        self._by_id: dict[str, BlockRecord] = {rec.block_id: rec for rec in ordered}
        self._search_keys = tuple(
            f"{rec.block_id} {rec.family or ''}".lower() for rec in ordered
        )

        count = len(ordered)
        self._oklab: dict[str, np.ndarray] = {}
        self._has_color: dict[str, np.ndarray] = {}
        for face_name in ("side", "top", "bottom"):
            arr = np.full((count, 3), np.nan, dtype=np.float32)
            has = np.zeros(count, dtype=bool)
            for idx, rec in enumerate(ordered):
                color = rec.median_oklab[face_name]
                if color is not None:
                    arr[idx] = color
                    has[idx] = True
            self._oklab[face_name] = arr
            self._has_color[face_name] = has

        self._shape_masks = self._build_str_masks(rec.shape for rec in ordered)
        self._material_masks = self._build_str_masks(rec.material for rec in ordered)

        tag_lists: dict[str, list[int]] = {}
        for idx, rec in enumerate(ordered):
            for tag in rec.context_tags:
                tag_lists.setdefault(tag, []).append(idx)
        self._tag_masks: dict[str, np.ndarray] = {}
        for tag, positions in tag_lists.items():
            mask = np.zeros(count, dtype=bool)
            mask[positions] = True
            self._tag_masks[tag] = mask

        fantasy = np.zeros(count, dtype=bool)
        for tag in FANTASY_TAGS:
            tag_mask = self._tag_masks.get(tag)
            if tag_mask is not None:
                fantasy |= tag_mask
        self._fantasy_mask = fantasy
        self._non_fantasy_mask = ~fantasy

        self._self_supporting_mask = np.fromiter(
            (rec.is_self_supporting for rec in ordered), dtype=bool, count=count
        )

        self._support_masks: dict[tuple[str, str], np.ndarray] = {}
        for support_face, attr in (
            ("up", "default_up_support"),
            ("down", "default_down_support"),
            ("side", "default_side_support"),
        ):
            for surface in VALID_SUPPORT_SURFACES:
                self._support_masks[(support_face, surface)] = np.fromiter(
                    (getattr(rec, attr).matches(surface) for rec in ordered),
                    dtype=bool,
                    count=count,
                )

    @staticmethod
    def _build_str_masks(values: Any) -> dict[str, np.ndarray]:
        items = list(values)
        count = len(items)
        buckets: dict[str, list[int]] = {}
        for idx, value in enumerate(items):
            buckets.setdefault(value, []).append(idx)
        masks: dict[str, np.ndarray] = {}
        for key, positions in buckets.items():
            mask = np.zeros(count, dtype=bool)
            mask[positions] = True
            masks[key] = mask
        return masks

    @classmethod
    def from_version(
        cls,
        version: str = DEFAULT_MINECRAFT_VERSION,
        *,
        colorpack: ColorPack | None = None,
        use_bundled_colorpack: bool = True,
    ) -> BlockIndex:
        """指定版の同梱 blockdata v1・v2 サイドカーからインデックスを構築する。"""
        base = load_block_data(version)
        sidecar = load_v2_sidecar(version)
        sidecar_blocks = sidecar["blocks"]

        records: list[BlockRecord] = []
        for info in base.blocks():
            raw_sc = sidecar_blocks.get(info.id)
            if not isinstance(raw_sc, dict):
                raise BlueprintError(
                    f"blockdata v2 サイドカー({version})にブロック {info.id!r} がありません"
                )
            pf_raw = raw_sc["physicsFlags"]
            physics = PhysicsFlags(
                gravity=bool(pf_raw.get("gravity", False)),
                waterloggable=bool(pf_raw.get("waterloggable", False)),
                replaceable=bool(pf_raw.get("replaceable", False)),
                needs_persistent=bool(pf_raw.get("needsPersistent", False)),
                multiblock=bool(pf_raw.get("multiblock", False)),
                auto_connect=bool(pf_raw.get("autoConnect", False)),
                auto_state_kind=str(pf_raw.get("autoStateKind", "none")),
                dynamic_unverified=str(pf_raw.get("dynamicUnverified", "none")),
                flags=tuple(str(flag) for flag in pf_raw.get("flags", ())),
            )
            profiles = tuple(
                SupportProfile(
                    when=_freeze_mapping(profile.get("when", {})),
                    faces=MappingProxyType(
                        {
                            face_name: _parse_support_flags(face_flags)
                            for face_name, face_flags in profile.get("faces", {}).items()
                        }
                    ),
                )
                for profile in raw_sc.get("supportProfiles", ())
            )
            sr_raw = raw_sc.get("survivalRule", {})
            survival_rule = SurvivalRule(
                kind=str(sr_raw.get("kind", "none")),
                face=sr_raw.get("face"),
                required_support=sr_raw.get("requiredSupport"),
                verification_status=sr_raw.get("verificationStatus"),
                when_rules=tuple(
                    _freeze_mapping(rule) for rule in sr_raw.get("whenRules", ())
                ),
            )
            mc_raw = raw_sc.get("multiCell")
            raw_offset = mc_raw.get("offset") if isinstance(mc_raw, dict) else None
            multi_cell = (
                MultiCellSpec(
                    kind=str(mc_raw["kind"]),
                    part_property=str(mc_raw["partProperty"]),
                    base_value=str(mc_raw["baseValue"]),
                    partner_value=str(mc_raw["partnerValue"]),
                    offset=(
                        (int(raw_offset[0]), int(raw_offset[1]), int(raw_offset[2]))
                        if raw_offset is not None
                        else None
                    ),
                    offset_from_facing=bool(mc_raw.get("offsetFromFacing", False)),
                )
                if isinstance(mc_raw, dict)
                else None
            )

            default_profile = _match_support_profile(profiles, info.default)
            if default_profile is None:
                up_sup = down_sup = side_sup = EMPTY_SUPPORT
            else:
                up_sup = default_profile.faces.get("up", EMPTY_SUPPORT)
                down_sup = default_profile.faces.get("down", EMPTY_SUPPORT)
                side_sup = _aggregate_side_support(default_profile.faces)

            is_self_supporting = (
                survival_rule.kind == "none"
                and not physics.gravity
                and not physics.replaceable
                and info.render != "invisible"
            )
            variants = base.families.get(info.family, {}) if info.family else {}
            records.append(
                BlockRecord(
                    block_id=info.id,
                    family=info.family,
                    shape=info.shape,
                    material=info.material,
                    render=info.render,
                    tint=info.tint,
                    default_properties=_freeze_mapping(info.default),
                    context_tags=tuple(str(tag) for tag in raw_sc.get("contextTags", ())),
                    physics=physics,
                    support_profiles=profiles,
                    survival_rule=survival_rule,
                    multi_cell=multi_cell,
                    default_up_support=up_sup,
                    default_down_support=down_sup,
                    default_side_support=side_sup,
                    is_self_supporting=is_self_supporting,
                    median_oklab=MappingProxyType(_extract_face_oklab(info, base)),
                    family_variants=_freeze_mapping(variants),
                )
            )

        pack = colorpack
        if pack is None and use_bundled_colorpack:
            loaded = load_colorpack()
            pack = loaded.pack if loaded is not None else None
        return cls(version=version, records=records, colorpack=pack)

    def __len__(self) -> int:
        return len(self._records)

    def __contains__(self, block_id: str) -> bool:
        return block_id in self._by_id

    def get(self, block_id: str) -> BlockRecord | None:
        return self._by_id.get(block_id)

    def records(self) -> tuple[BlockRecord, ...]:
        return self._records

    def search(self, query: SearchQuery | None = None) -> tuple[SearchCandidate, ...]:
        """条件に一致するブロック候補を NumPy 厳密探索で返す。"""
        q = SearchQuery() if query is None else query
        if q.face not in VALID_FACES:
            raise BlueprintError(f"未対応の面指定です: {q.face!r}")
        if q.support_face not in VALID_SUPPORT_FACES:
            raise BlueprintError(f"未対応の支持面方向です: {q.support_face!r}")
        if (
            q.require_support_surface is not None
            and q.require_support_surface not in VALID_SUPPORT_SURFACES
        ):
            raise BlueprintError(f"未対応の支持面条件です: {q.require_support_surface!r}")
        if not 1 <= q.limit <= MAX_LIMIT:
            raise BlueprintError(f"limit は 1〜{MAX_LIMIT} の範囲で指定してください: {q.limit}")
        if q.target_oklab is not None and q.target_hex is not None:
            raise BlueprintError("target_oklab と target_hex は同時に指定できません")

        target_vec: np.ndarray | None = None
        if q.target_oklab is not None:
            if len(q.target_oklab) != 3 or not all(
                math.isfinite(float(v)) for v in q.target_oklab
            ):
                raise BlueprintError("target_oklab は長さ 3 の有限数値で指定してください")
            target_vec = np.asarray(q.target_oklab, dtype=np.float32)
        elif q.target_hex is not None:
            target_vec = np.asarray(hex_to_oklab(q.target_hex), dtype=np.float32)

        count = len(self._records)
        if q.allow_fantasy:
            mask = np.ones(count, dtype=bool)
        else:
            mask = self._non_fantasy_mask.copy()

        if target_vec is not None:
            mask &= self._has_color[q.face]

        if q.shapes is not None:
            shape_union = np.zeros(count, dtype=bool)
            for shape in q.shapes:
                m = self._shape_masks.get(shape)
                if m is not None:
                    shape_union |= m
            mask &= shape_union

        if q.materials is not None:
            mat_union = np.zeros(count, dtype=bool)
            for material in q.materials:
                m = self._material_masks.get(material)
                if m is not None:
                    mat_union |= m
            mask &= mat_union

        if q.require_self_supporting:
            mask &= self._self_supporting_mask

        if q.require_support_surface is not None:
            mask &= self._support_masks[(q.support_face, q.require_support_surface)]

        if q.include_tags is not None:
            tag_union = np.zeros(count, dtype=bool)
            for tag in q.include_tags:
                m = self._tag_masks.get(tag)
                if m is not None:
                    tag_union |= m
            mask &= tag_union

        if q.exclude_tags is not None:
            for tag in q.exclude_tags:
                m = self._tag_masks.get(tag)
                if m is not None:
                    mask &= ~m

        indices = np.flatnonzero(mask)
        if q.text is not None:
            needle = q.text.strip().lower()
            if needle:
                indices = np.fromiter(
                    (idx for idx in indices if needle in self._search_keys[idx]),
                    dtype=np.intp,
                )

        if indices.size == 0:
            return ()

        palette_dist, material_weights = self._resolve_harmony_priors(
            q.style_hint, q.role_hint
        )

        distances: np.ndarray | None = None
        if target_vec is not None:
            diff = self._oklab[q.face][indices] - target_vec
            distances = np.sqrt(np.einsum("ij,ij->i", diff, diff))
            # indices は block_id 昇順のため、stable ソートで同距離タイブレークが決定的になる。
            order = np.argsort(distances, kind="stable")[: q.limit]
            top_indices = indices[order]
            top_distances = distances[order]
            return tuple(
                self._build_candidate(
                    idx=int(idx),
                    face=q.face,
                    distance=round(float(dist), 6),
                    palette_dist=palette_dist,
                    material_weights=material_weights,
                )
                for idx, dist in zip(top_indices, top_distances, strict=True)
            )

        if palette_dist is not None or material_weights is not None:
            scored: list[tuple[float, int]] = []
            for idx in indices:
                score = self._compute_harmony(
                    self._records[int(idx)], q.face, palette_dist, material_weights
                )
                scored.append((-(score if score is not None else -1.0), int(idx)))
            scored.sort()
            return tuple(
                self._build_candidate(
                    idx=idx,
                    face=q.face,
                    distance=None,
                    palette_dist=palette_dist,
                    material_weights=material_weights,
                )
                for _, idx in scored[: q.limit]
            )

        return tuple(
            self._build_candidate(
                idx=int(idx),
                face=q.face,
                distance=None,
                palette_dist=None,
                material_weights=None,
            )
            for idx in indices[: q.limit]
        )

    def _resolve_harmony_priors(
        self, style_hint: str | None, role_hint: str | None
    ) -> tuple[Mapping[str, Any] | None, Mapping[str, float] | None]:
        if self._colorpack is None or role_hint is None:
            return None, None
        when_chain: list[dict[str, str]] = []
        if style_hint is not None:
            mapped_style = _load_style_map().get(style_hint)
            if mapped_style is None:
                return None, None
            when_chain.append({"style": mapped_style})
        when_chain.append({})
        palette_dist = _lookup_prior(self._colorpack.palette_prior, when_chain, role_hint)
        material_weights = _lookup_prior(self._colorpack.material_prior, when_chain, role_hint)
        return palette_dist, material_weights

    def _compute_harmony(
        self,
        record: BlockRecord,
        face: str,
        palette_dist: Mapping[str, Any] | None,
        material_weights: Mapping[str, float] | None,
    ) -> float | None:
        color_score: float | None = None
        if palette_dist is not None:
            oklab = record.median_oklab[face]
            if oklab is not None:
                color_score = _color_harmony_score(oklab, palette_dist)
        mat_score: float | None = None
        if material_weights is not None:
            mat_score = float(material_weights.get(record.material, 0.0))

        if color_score is not None and mat_score is not None:
            return round(0.7 * color_score + 0.3 * mat_score, 6)
        if color_score is not None:
            return round(color_score, 6)
        if mat_score is not None:
            return round(mat_score, 6)
        return None

    def _build_candidate(
        self,
        *,
        idx: int,
        face: str,
        distance: float | None,
        palette_dist: Mapping[str, Any] | None,
        material_weights: Mapping[str, float] | None,
    ) -> SearchCandidate:
        record = self._records[idx]
        harmony = self._compute_harmony(record, face, palette_dist, material_weights)
        up = record.default_up_support
        return SearchCandidate(
            block_id=record.block_id,
            family=record.family,
            shape=record.shape,
            material=record.material,
            median_oklab=record.median_oklab[face],
            color_distance=distance,
            harmony_score=harmony,
            support_summary=MappingProxyType(
                {
                    "selfSupporting": record.is_self_supporting,
                    "upFull": up.full,
                    "upCenter": up.center,
                    "upRigid": up.rigid,
                    "carpetSupport": up.carpet_support,
                }
            ),
            context_tags=record.context_tags,
            family_variants=record.family_variants,
        )


@cache
def _load_block_index_cached(version: str) -> BlockIndex:
    return BlockIndex.from_version(version)


def load_block_index(version: str = DEFAULT_MINECRAFT_VERSION) -> BlockIndex:
    """指定版の BlockIndex をキャッシュ付きで構築・取得する。"""
    return _load_block_index_cached(version)


def search_blocks(
    version: str = DEFAULT_MINECRAFT_VERSION,
    query: SearchQuery | None = None,
    **kwargs: Any,
) -> tuple[SearchCandidate, ...]:
    """指定版に対するブロック検索の簡易エントリポイント。"""
    if query is not None and kwargs:
        raise BlueprintError("query とキーワード引数は同時に指定できません")
    effective_query = SearchQuery(**kwargs) if query is None else query
    return load_block_index(version).search(effective_query)
