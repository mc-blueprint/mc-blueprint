"""v2 Scene IR データモデル・スキーマ検証・構造化診断。"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from mcblueprint import blockdata
from mcblueprint.errors import BlueprintError
from mcblueprint.model.block import BlockState
from mcblueprint.model.vec import AXES, Vec3
from mcblueprint.v2.roof import RoofFootprint, RoofProfileKind, RoofStyle
from mcblueprint.v2.surface_layer import SurfacePlacementMode
from mcblueprint.v2.terrain_decl import TERRAIN_KINDS, default_noise_from_mapping

SUPPORTED_FORMAT_VERSION = 2
DEFAULT_MINECRAFT_VERSION = "26.4.1"
DEFAULT_MAX_SCENE_SIZE = Vec3(256, 128, 256)
MAX_EXPANDED_OPS = 200_000
MAX_NESTING_DEPTH = 16

ReservedKind = Literal["structure", "circulation"]
ConflictMode = Literal["error", "skip"]
RemainderPolicy = Literal["reject", "pad_corners", "distribute_end_bays"]
EvenCenterPolicy = Literal["reject", "pair_center", "bias_low"]
FacingMode = Literal["outward", "inward", "none"]
SynthesisStageName = Literal[
    "terrain_base",
    "grading_water",
    "structure",
    "detail_opening",
    "surface_layer",
]

STAGE_NAME_TO_NUMBER: dict[str, int] = {
    "terrain_base": 1,
    "grading_water": 2,
    "structure": 3,
    "detail_opening": 4,
    "surface_layer": 5,
}
STAGE_NUMBER_TO_NAME: dict[int, SynthesisStageName] = {
    1: "terrain_base",
    2: "grading_water",
    3: "structure",
    4: "detail_opening",
    5: "surface_layer",
}

_RESERVED_VALUES = frozenset({"structure", "circulation"})
_CONFLICT_VALUES = frozenset({"error", "skip"})
_REMAINDER_POLICIES = frozenset({"reject", "pad_corners", "distribute_end_bays"})
_EVEN_CENTER_POLICIES = frozenset({"reject", "pair_center", "bias_low"})
_FACING_MODES = frozenset({"outward", "inward", "none"})
_ROOF_FOOTPRINTS = frozenset({"rect", "circle"})
_ROOF_STYLES = frozenset({"cone", "pyramid", "gable", "hip"})
_ROOF_PROFILE_KINDS = frozenset({"full", "stairs", "slab"})
_SURFACE_PLACEMENTS = frozenset({"above", "replace"})
_COMMON_NODE_KEYS = frozenset(
    {
        "type",
        "nodeId",
        "id",
        "label",
        "reserved",
        "role",
        "onConflict",
        "stage",
        "owner",
        "lockState",
        "lock_state",
    }
)


@dataclass(frozen=True, slots=True)
class Diagnostic:
    """Scene IR 検証・コンパイル時の構造化診断。"""

    code: str
    severity: Literal["error", "warning"]
    path: str
    message: str
    node_id: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "severity": self.severity,
            "path": self.path,
            "message": self.message,
        }
        if self.node_id is not None:
            payload["nodeId"] = self.node_id
        if self.details:
            payload["details"] = dict(self.details)
        return payload


class SceneValidationError(BlueprintError):
    """Scene IR のスキーマ・制約・事前 bounds 検証に失敗した際の例外。"""

    def __init__(self, diagnostics: Sequence[Diagnostic]) -> None:
        self.diagnostics = tuple(diagnostics)
        summary = "; ".join(f"[{d.code}] {d.path}: {d.message}" for d in self.diagnostics[:3])
        if len(self.diagnostics) > 3:
            summary += f" (+{len(self.diagnostics) - 3} more)"
        super().__init__(summary or "Scene IR validation failed.")


@dataclass(frozen=True, slots=True)
class BlockRef:
    """固定ブロックまたは上位パレットキーへの参照。

    パレット参照時は ``state_overrides`` でプロパティのみ上書きでき、
    ブロック種別（ID）自体は上位パレットの束縛に固定される。
    """

    block: BlockState | None = None
    palette_key: str | None = None
    state_overrides: tuple[tuple[str, str], ...] = ()

    def resolve(self, palettes: Mapping[str, BlockState], path: str) -> BlockState:
        if self.block is not None:
            return self.block
        assert self.palette_key is not None
        base = palettes.get(self.palette_key)
        if base is None:
            raise SceneValidationError(
                [
                    Diagnostic(
                        code="UNKNOWN_PALETTE",
                        severity="error",
                        path=path,
                        message=f"未定義のパレットキーです: {self.palette_key!r}",
                        details={"paletteKey": self.palette_key},
                    )
                ]
            )
        if not self.state_overrides:
            return base
        props = dict(base.properties)
        props.update(self.state_overrides)
        return BlockState(base.id, tuple(sorted(props.items())))


@dataclass(frozen=True, slots=True)
class NodeMeta:
    """全 Scene IR ノードに共通する識別・属性メタデータ。"""

    node_id: str
    path: str
    label: str | None = None
    reserved: ReservedKind | None = None
    role: str | None = None
    on_conflict: ConflictMode | None = None
    stage: int | None = None
    owner: str | None = None
    lock_state: bool | None = None


@dataclass(frozen=True, slots=True)
class SetNode:
    meta: NodeMeta
    position: Vec3
    block_ref: BlockRef


@dataclass(frozen=True, slots=True)
class FillNode:
    meta: NodeMeta
    start: Vec3
    end: Vec3
    block_ref: BlockRef


@dataclass(frozen=True, slots=True)
class ReplaceNode:
    meta: NodeMeta
    start: Vec3
    end: Vec3
    match: tuple[BlockRef, ...]
    block_ref: BlockRef


@dataclass(frozen=True, slots=True)
class CarveNode:
    meta: NodeMeta
    start: Vec3
    end: Vec3
    match: tuple[BlockRef, ...] | None = None


@dataclass(frozen=True, slots=True)
class GroupNode:
    meta: NodeMeta
    origin: Vec3 = field(default_factory=lambda: Vec3(0, 0, 0))
    rotation: int = 0
    mirror: str | None = None
    mirror_at: float = 0.0
    pivot: Vec3 = field(default_factory=lambda: Vec3(0, 0, 0))
    palette: dict[str, BlockState] = field(default_factory=dict)
    children: tuple[SceneNode, ...] = ()


@dataclass(frozen=True, slots=True)
class RadialPlaceNode:
    meta: NodeMeta
    center: Vec3
    radius: float
    count: int
    children: tuple[SceneNode, ...]
    start_angle_deg: float = 0.0
    facing_mode: FacingMode = "outward"
    deduplicate: bool = True


@dataclass(frozen=True, slots=True)
class SpanLayoutNode:
    meta: NodeMeta
    total_length: int
    bay_width: int
    bay: tuple[SceneNode, ...]
    origin: Vec3 = field(default_factory=lambda: Vec3(0, 0, 0))
    axis: str = "x"
    rotation: int = 0
    mirror: str | None = None
    mirror_at: float = 0.0
    corner_start_width: int = 0
    corner_end_width: int = 0
    corner_start: tuple[SceneNode, ...] = ()
    corner_end: tuple[SceneNode, ...] = ()
    separator_width: int = 0
    separator_post: tuple[SceneNode, ...] = ()
    remainder_policy: RemainderPolicy = "reject"
    even_center_policy: EvenCenterPolicy = "reject"
    slot_overrides: dict[str, tuple[SceneNode, ...]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class TaperedRoofMaterials:
    """tapered_roof の材質参照（パレット束縛・直接指定の両対応）。"""

    full: BlockRef
    stairs: BlockRef | None = None
    slab: BlockRef | None = None
    ridge: BlockRef | None = None
    gable_wall: BlockRef | None = None


@dataclass(frozen=True, slots=True)
class TaperedRoofNode:
    meta: NodeMeta
    footprint: RoofFootprint
    style: RoofStyle
    materials: TaperedRoofMaterials
    origin: Vec3 = field(default_factory=lambda: Vec3(0, 0, 0))
    width: int | None = None
    depth: int | None = None
    radius: float | None = None
    overhang: int = 0
    slope: float = 1.0
    height: int | None = None
    curve: float = 0.0
    ridge_axis: Literal["x", "z"] = "x"
    profile: tuple[RoofProfileKind, ...] = ()
    rotation: int = 0
    mirror: str | None = None
    mirror_at: float = 0.0
    pivot: Vec3 = field(default_factory=lambda: Vec3(0, 0, 0))


@dataclass(frozen=True, slots=True)
class TerrainDeclNode:
    meta: NodeMeta
    start: Vec3
    end: Vec3
    kind: str = "mountain"
    seed: int | None = None
    amplitude: float = 0.5
    roughness: float = 0.5
    erosion: float = 0.3
    caves: float = 0.0
    water_level: int | None = None
    vegetation: float = 0.5
    noise_scale: float | None = None
    noise_octaves: int = 5
    noise_persistence: float = 0.5
    overhangs: bool = True
    arches: bool = False
    main_cave: bool = False
    entrances: int = 1
    clearance: int = 0


@dataclass(frozen=True, slots=True)
class SurfaceLayerNode:
    meta: NodeMeta
    start: Vec3
    end: Vec3
    block_ref: BlockRef
    placement: SurfacePlacementMode = "above"
    min_y: int | None = None
    max_y: int | None = None
    min_slope: int | None = None
    max_slope: int | None = None
    require_sky_visible: bool = True
    on_blocks: tuple[BlockRef, ...] | None = None
    exclude_blocks: tuple[BlockRef, ...] = ()
    density: float = 1.0
    seed: int | None = None
    skip_reserved: bool = True


SceneNode = (
    SetNode
    | FillNode
    | ReplaceNode
    | CarveNode
    | GroupNode
    | RadialPlaceNode
    | SpanLayoutNode
    | TaperedRoofNode
    | TerrainDeclNode
    | SurfaceLayerNode
)


@dataclass(frozen=True, slots=True)
class SceneIR:
    """パース・スキーマ検証済みの v2 Scene IR ルート。"""

    format_version: int
    minecraft_version: str
    palette: dict[str, BlockState]
    nodes: tuple[SceneNode, ...]
    size: Vec3 | None = None
    seed: int = 0


class _Parser:
    """Scene IR dict を厳格に検証しつつデータモデルへ変換する。"""

    def __init__(self, *, max_scene_size: Vec3 = DEFAULT_MAX_SCENE_SIZE) -> None:
        self.max_scene_size = max_scene_size
        self.errors: list[Diagnostic] = []
        self._seen_node_ids: set[str] = set()

    def add_error(
        self,
        code: str,
        path: str,
        message: str,
        *,
        node_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.errors.append(
            Diagnostic(
                code=code,
                severity="error",
                path=path,
                message=message,
                node_id=node_id,
                details=details or {},
            )
        )

    def _check_unknown_keys(
        self,
        data: Mapping[str, Any],
        allowed: frozenset[str],
        path: str,
        *,
        node_id: str | None = None,
    ) -> None:
        unknown = sorted(set(data.keys()) - allowed)
        if unknown:
            self.add_error(
                "UNKNOWN_FIELD",
                path,
                f"未知のフィールドが含まれています: {', '.join(unknown)}",
                node_id=node_id,
                details={"unknownFields": unknown},
            )

    def _is_int(self, value: Any) -> bool:
        return isinstance(value, int) and not isinstance(value, bool)

    def _is_finite_number(self, value: Any) -> bool:
        if isinstance(value, bool):
            return False
        if isinstance(value, int):
            return True
        return isinstance(value, float) and math.isfinite(value)

    def _parse_vec3(
        self,
        raw: Any,
        path: str,
        *,
        positive: bool = False,
        node_id: str | None = None,
    ) -> Vec3 | None:
        if not isinstance(raw, list) or len(raw) != 3 or not all(self._is_int(v) for v in raw):
            self.add_error(
                "INVALID_VALUE", path, "整数 3 要素の配列 [x, y, z] が必要です。", node_id=node_id
            )
            return None
        if positive and any(v <= 0 for v in raw):
            self.add_error(
                "INVALID_VALUE", path, "各成分は 1 以上の整数が必要です。", node_id=node_id
            )
            return None
        return Vec3(raw[0], raw[1], raw[2])

    def _parse_block_state_str(
        self, raw: Any, path: str, *, node_id: str | None = None
    ) -> BlockState | None:
        if not isinstance(raw, str) or not raw:
            self.add_error("INVALID_VALUE", path, "ブロック状態文字列が必要です。", node_id=node_id)
            return None
        try:
            return BlockState.parse(raw)
        except BlueprintError as exc:
            self.add_error("INVALID_BLOCK_STATE", path, str(exc), node_id=node_id)
            return None

    def _parse_palette_map(
        self,
        data: Mapping[str, Any],
        path: str,
        *,
        node_id: str | None = None,
    ) -> dict[str, BlockState]:
        has_single = "palette" in data
        has_plural = "palettes" in data
        if has_single and has_plural:
            self.add_error(
                "INVALID_VALUE",
                path,
                "'palette' と 'palettes' は同時に指定できません。",
                node_id=node_id,
            )
            return {}
        key = "palette" if has_single else ("palettes" if has_plural else None)
        if key is None:
            return {}
        raw = data[key]
        sub_path = f"{path}.{key}" if path else key
        if not isinstance(raw, Mapping):
            self.add_error(
                "INVALID_VALUE",
                sub_path,
                "パレット定義は {key: blockStateString} のオブジェクトである必要があります。",
                node_id=node_id,
            )
            return {}
        result: dict[str, BlockState] = {}
        for pkey, pval in raw.items():
            if not isinstance(pkey, str) or not pkey:
                self.add_error(
                    "INVALID_VALUE",
                    sub_path,
                    "パレットキーは空でない文字列が必要です。",
                    node_id=node_id,
                )
                continue
            if not isinstance(pval, str):
                self.add_error(
                    "PALETTE_NON_DETERMINISTIC",
                    f"{sub_path}.{pkey}",
                    "v2 パレット束縛は単一の確定ブロック状態文字列のみ許可されます。",
                    node_id=node_id,
                )
                continue
            parsed = self._parse_block_state_str(pval, f"{sub_path}.{pkey}", node_id=node_id)
            if parsed is not None:
                result[pkey] = parsed
        return result

    def _parse_state_overrides(
        self, raw: Any, path: str, *, node_id: str | None = None
    ) -> tuple[tuple[str, str], ...]:
        if raw is None:
            return ()
        if not isinstance(raw, Mapping):
            self.add_error(
                "INVALID_VALUE", path, "state は文字列マップである必要があります。", node_id=node_id
            )
            return ()
        pairs: list[tuple[str, str]] = []
        for k, v in raw.items():
            if not isinstance(k, str) or not isinstance(v, str) or not k or not v:
                self.add_error(
                    "INVALID_VALUE",
                    path,
                    "state のキーと値は空でない文字列が必要です。",
                    node_id=node_id,
                )
                continue
            pairs.append((k, v))
        return tuple(sorted(pairs))

    def _parse_block_ref(
        self,
        data: Mapping[str, Any],
        path: str,
        *,
        node_id: str | None = None,
    ) -> BlockRef | None:
        has_block = "block" in data
        has_palette = "palette" in data
        if has_block == has_palette:
            self.add_error(
                "INVALID_VALUE",
                path,
                "'block' または 'palette' のどちらか一方を必ず指定してください。",
                node_id=node_id,
            )
            return None
        if has_block:
            if "state" in data:
                self.add_error(
                    "INVALID_VALUE",
                    f"{path}.state",
                    "'state' 上書きは 'palette' 参照時のみ使用できます。",
                    node_id=node_id,
                )
                return None
            state = self._parse_block_state_str(data["block"], f"{path}.block", node_id=node_id)
            return None if state is None else BlockRef(block=state)
        pkey = data["palette"]
        if not isinstance(pkey, str) or not pkey:
            self.add_error(
                "INVALID_VALUE",
                f"{path}.palette",
                "パレットキーは空でない文字列が必要です。",
                node_id=node_id,
            )
            return None
        overrides = self._parse_state_overrides(data.get("state"), f"{path}.state", node_id=node_id)
        return BlockRef(palette_key=pkey, state_overrides=overrides)

    def _parse_match_list(
        self, raw: Any, path: str, *, node_id: str | None = None
    ) -> tuple[BlockRef, ...] | None:
        items = [raw] if isinstance(raw, (str, Mapping)) else raw
        if not isinstance(items, list) or not items:
            self.add_error(
                "INVALID_VALUE",
                path,
                "match はブロック文字列、参照オブジェクト、またはそれらの非空配列が必要です。",
                node_id=node_id,
            )
            return None
        refs: list[BlockRef] = []
        for idx, item in enumerate(items):
            item_path = f"{path}[{idx}]"
            if isinstance(item, str):
                parsed = self._parse_block_state_str(item, item_path, node_id=node_id)
                if parsed is not None:
                    refs.append(BlockRef(block=parsed))
            elif isinstance(item, Mapping):
                self._check_unknown_keys(
                    item, frozenset({"block", "palette", "state"}), item_path, node_id=node_id
                )
                ref = self._parse_block_ref(item, item_path, node_id=node_id)
                if ref is not None:
                    refs.append(ref)
            else:
                self.add_error(
                    "INVALID_VALUE", item_path, "不正な match 要素です。", node_id=node_id
                )
        return tuple(refs)

    def _parse_rotation(
        self, data: Mapping[str, Any], path: str, *, node_id: str | None = None
    ) -> int:
        raw = data.get("rotation", 0)
        if not self._is_int(raw) or raw not in (0, 90, 180, 270):
            self.add_error(
                "INVALID_VALUE",
                f"{path}.rotation",
                "rotation は 0, 90, 180, 270 のいずれかである必要があります。",
                node_id=node_id,
            )
            return 0
        return raw

    def _parse_mirror(
        self, data: Mapping[str, Any], path: str, *, node_id: str | None = None
    ) -> tuple[str | None, float]:
        mirror = data.get("mirror")
        if mirror is not None and mirror not in AXES:
            self.add_error(
                "INVALID_VALUE",
                f"{path}.mirror",
                "mirror は 'x', 'y', 'z' のいずれかである必要があります。",
                node_id=node_id,
            )
            mirror = None
        raw_at = data.get("mirrorAt", 0.0)
        if not self._is_finite_number(raw_at):
            self.add_error(
                "INVALID_VALUE",
                f"{path}.mirrorAt",
                "mirrorAt は有限数値（0.5 刻み）である必要があります。",
                node_id=node_id,
            )
            return mirror, 0.0
        at = float(raw_at)
        if at * 2 != int(at * 2):
            self.add_error(
                "INVALID_VALUE",
                f"{path}.mirrorAt",
                "mirrorAt は 0.5 の倍数である必要があります。",
                node_id=node_id,
            )
            return mirror, 0.0
        return mirror, at

    def _parse_meta(self, data: Mapping[str, Any], path: str) -> NodeMeta:
        has_node_id = "nodeId" in data
        has_id = "id" in data
        if has_node_id and has_id:
            self.add_error("INVALID_VALUE", path, "'nodeId' と 'id' は同時に指定できません。")
        raw_id = data.get("nodeId") if has_node_id else data.get("id")
        if raw_id is not None:
            if not isinstance(raw_id, str) or not raw_id:
                self.add_error(
                    "INVALID_VALUE", f"{path}.nodeId", "nodeId は空でない文字列が必要です。"
                )
                node_id = path
            else:
                node_id = raw_id
                if node_id in self._seen_node_ids:
                    self.add_error(
                        "DUPLICATE_NODE_ID",
                        f"{path}.nodeId",
                        f"nodeId が重複しています: {node_id!r}",
                        node_id=node_id,
                    )
                self._seen_node_ids.add(node_id)
        else:
            node_id = path

        label = data.get("label")
        if label is not None and not isinstance(label, str):
            self.add_error(
                "INVALID_VALUE", f"{path}.label", "label は文字列が必要です。", node_id=node_id
            )
            label = None

        reserved = data.get("reserved")
        if reserved is not None and reserved not in _RESERVED_VALUES:
            self.add_error(
                "INVALID_VALUE",
                f"{path}.reserved",
                "reserved は 'structure' または 'circulation' である必要があります。",
                node_id=node_id,
            )
            reserved = None

        role = data.get("role")
        if role is not None and not isinstance(role, str):
            self.add_error(
                "INVALID_VALUE", f"{path}.role", "role は文字列が必要です。", node_id=node_id
            )
            role = None

        on_conflict = data.get("onConflict")
        if on_conflict is not None and on_conflict not in _CONFLICT_VALUES:
            self.add_error(
                "INVALID_VALUE",
                f"{path}.onConflict",
                "onConflict は 'error' または 'skip' である必要があります。",
                node_id=node_id,
            )
            on_conflict = None

        raw_stage = data.get("stage")
        stage: int | None = None
        if raw_stage is not None:
            if self._is_int(raw_stage) and 1 <= raw_stage <= 5:
                stage = raw_stage
            elif isinstance(raw_stage, str) and raw_stage in STAGE_NAME_TO_NUMBER:
                stage = STAGE_NAME_TO_NUMBER[raw_stage]
            else:
                self.add_error(
                    "INVALID_VALUE",
                    f"{path}.stage",
                    (
                        "stage は 1..5 または 'terrain_base' / 'grading_water' / "
                        "'structure' / 'detail_opening' / 'surface_layer' が必要です。"
                    ),
                    node_id=node_id,
                )

        owner = data.get("owner")
        if owner is not None and (not isinstance(owner, str) or not owner):
            self.add_error(
                "INVALID_VALUE",
                f"{path}.owner",
                "owner は空でない文字列が必要です。",
                node_id=node_id,
            )
            owner = None

        has_lock_camel = "lockState" in data
        has_lock_snake = "lock_state" in data
        lock_state: bool | None = None
        if has_lock_camel and has_lock_snake:
            self.add_error(
                "INVALID_VALUE",
                path,
                "'lockState' と 'lock_state' は同時に指定できません。",
                node_id=node_id,
            )
        elif has_lock_camel or has_lock_snake:
            lock_key = "lockState" if has_lock_camel else "lock_state"
            raw_lock = data[lock_key]
            if not isinstance(raw_lock, bool):
                self.add_error(
                    "INVALID_VALUE",
                    f"{path}.{lock_key}",
                    f"{lock_key} は真偽値が必要です。",
                    node_id=node_id,
                )
            else:
                lock_state = raw_lock

        return NodeMeta(
            node_id=node_id,
            path=path,
            label=label,
            reserved=reserved,
            role=role,
            on_conflict=on_conflict,
            stage=stage,
            owner=owner,
            lock_state=lock_state,
        )

    def _parse_node_list(
        self,
        raw: Any,
        path: str,
        *,
        depth: int,
        in_repetition: bool,
        allow_empty: bool = False,
        node_id: str | None = None,
    ) -> tuple[SceneNode, ...]:
        if not isinstance(raw, list):
            self.add_error("INVALID_VALUE", path, "ノード配列が必要です。", node_id=node_id)
            return ()
        if not allow_empty and not raw:
            self.add_error("INVALID_VALUE", path, "空でないノード配列が必要です。", node_id=node_id)
            return ()
        nodes: list[SceneNode] = []
        for idx, item in enumerate(raw):
            node = self._parse_node(
                item, f"{path}[{idx}]", depth=depth, in_repetition=in_repetition
            )
            if node is not None:
                nodes.append(node)
        return tuple(nodes)

    def _parse_node(
        self, raw: Any, path: str, *, depth: int, in_repetition: bool
    ) -> SceneNode | None:
        if depth > MAX_NESTING_DEPTH:
            self.add_error(
                "MAX_DEPTH_EXCEEDED",
                path,
                f"ノードの入れ子深さが上限 ({MAX_NESTING_DEPTH}) を超えました。",
            )
            return None
        if not isinstance(raw, Mapping):
            self.add_error("INVALID_VALUE", path, "ノードはオブジェクトである必要があります。")
            return None
        node_type = raw.get("type")
        if not isinstance(node_type, str):
            self.add_error("INVALID_VALUE", f"{path}.type", "ノードの 'type' 文字列が必要です。")
            return None

        meta = self._parse_meta(raw, path)
        nid = meta.node_id

        if node_type == "set":
            self._check_unknown_keys(
                raw,
                _COMMON_NODE_KEYS | {"position", "block", "palette", "state"},
                path,
                node_id=nid,
            )
            pos = self._parse_vec3(raw.get("position"), f"{path}.position", node_id=nid)
            ref = self._parse_block_ref(raw, path, node_id=nid)
            if pos is None or ref is None:
                return None
            return SetNode(meta=meta, position=pos, block_ref=ref)

        if node_type == "fill":
            self._check_unknown_keys(
                raw,
                _COMMON_NODE_KEYS | {"from", "to", "block", "palette", "state"},
                path,
                node_id=nid,
            )
            start = self._parse_vec3(raw.get("from"), f"{path}.from", node_id=nid)
            end = self._parse_vec3(raw.get("to"), f"{path}.to", node_id=nid)
            ref = self._parse_block_ref(raw, path, node_id=nid)
            if start is None or end is None or ref is None:
                return None
            return FillNode(meta=meta, start=start, end=end, block_ref=ref)

        if node_type == "replace":
            self._check_unknown_keys(
                raw,
                _COMMON_NODE_KEYS | {"from", "to", "match", "block", "palette", "state"},
                path,
                node_id=nid,
            )
            start = self._parse_vec3(raw.get("from"), f"{path}.from", node_id=nid)
            end = self._parse_vec3(raw.get("to"), f"{path}.to", node_id=nid)
            match = self._parse_match_list(raw.get("match"), f"{path}.match", node_id=nid)
            ref = self._parse_block_ref(raw, path, node_id=nid)
            if start is None or end is None or match is None or ref is None:
                return None
            return ReplaceNode(meta=meta, start=start, end=end, match=match, block_ref=ref)

        if node_type == "carve":
            self._check_unknown_keys(
                raw, _COMMON_NODE_KEYS | {"from", "to", "match"}, path, node_id=nid
            )
            start = self._parse_vec3(raw.get("from"), f"{path}.from", node_id=nid)
            end = self._parse_vec3(raw.get("to"), f"{path}.to", node_id=nid)
            match = (
                self._parse_match_list(raw["match"], f"{path}.match", node_id=nid)
                if "match" in raw
                else None
            )
            if start is None or end is None:
                return None
            return CarveNode(meta=meta, start=start, end=end, match=match)

        if node_type == "group":
            self._check_unknown_keys(
                raw,
                _COMMON_NODE_KEYS
                | {
                    "origin",
                    "rotation",
                    "mirror",
                    "mirrorAt",
                    "pivot",
                    "palette",
                    "palettes",
                    "children",
                    "operations",
                },
                path,
                node_id=nid,
            )
            origin = (
                self._parse_vec3(raw["origin"], f"{path}.origin", node_id=nid)
                if "origin" in raw
                else Vec3(0, 0, 0)
            )
            pivot = (
                self._parse_vec3(raw["pivot"], f"{path}.pivot", node_id=nid)
                if "pivot" in raw
                else Vec3(0, 0, 0)
            )
            rotation = self._parse_rotation(raw, path, node_id=nid)
            mirror, mirror_at = self._parse_mirror(raw, path, node_id=nid)
            local_palette = self._parse_palette_map(raw, path, node_id=nid)
            if in_repetition and local_palette:
                self.add_error(
                    "REPETITION_PALETTE_REBIND_FORBIDDEN",
                    path,
                    (
                        "反復テンプレート（span_layout / radial_place）配下では"
                        "パレットを再束縛できません。"
                    ),
                    node_id=nid,
                )
            has_children = "children" in raw
            has_ops = "operations" in raw
            if has_children and has_ops:
                self.add_error(
                    "INVALID_VALUE",
                    path,
                    "'children' と 'operations' は同時に指定できません。",
                    node_id=nid,
                )
                return None
            child_key = "children" if has_children else "operations"
            children = self._parse_node_list(
                raw.get(child_key, []),
                f"{path}.{child_key}",
                depth=depth + 1,
                in_repetition=in_repetition,
                allow_empty=True,
                node_id=nid,
            )
            if origin is None or pivot is None:
                return None
            return GroupNode(
                meta=meta,
                origin=origin,
                rotation=rotation,
                mirror=mirror,
                mirror_at=mirror_at,
                pivot=pivot,
                palette=local_palette,
                children=children,
            )

        if node_type == "radial_place":
            self._check_unknown_keys(
                raw,
                _COMMON_NODE_KEYS
                | {
                    "center",
                    "radius",
                    "count",
                    "startAngleDeg",
                    "facingMode",
                    "deduplicate",
                    "children",
                    "operations",
                },
                path,
                node_id=nid,
            )
            center = self._parse_vec3(raw.get("center"), f"{path}.center", node_id=nid)
            raw_radius = raw.get("radius")
            if not self._is_finite_number(raw_radius) or float(raw_radius) < 0:
                self.add_error(
                    "INVALID_VALUE",
                    f"{path}.radius",
                    "radius は 0 以上の有限数値が必要です。",
                    node_id=nid,
                )
                radius = 0.0
            else:
                radius = float(raw_radius)
            raw_count = raw.get("count")
            if not self._is_int(raw_count) or raw_count < 1:
                self.add_error(
                    "INVALID_VALUE",
                    f"{path}.count",
                    "count は 1 以上の整数が必要です。",
                    node_id=nid,
                )
                count = 1
            else:
                count = raw_count
            raw_angle = raw.get("startAngleDeg", 0.0)
            if not self._is_finite_number(raw_angle):
                self.add_error(
                    "INVALID_VALUE",
                    f"{path}.startAngleDeg",
                    "startAngleDeg は有限数値が必要です。",
                    node_id=nid,
                )
                start_angle = 0.0
            else:
                start_angle = float(raw_angle)
            facing_mode = raw.get("facingMode", "outward")
            if facing_mode not in _FACING_MODES:
                self.add_error(
                    "INVALID_VALUE",
                    f"{path}.facingMode",
                    "facingMode は 'outward', 'inward', 'none' のいずれかが必要です。",
                    node_id=nid,
                )
                facing_mode = "outward"
            dedup = raw.get("deduplicate", True)
            if not isinstance(dedup, bool):
                self.add_error(
                    "INVALID_VALUE",
                    f"{path}.deduplicate",
                    "deduplicate は真偽値が必要です。",
                    node_id=nid,
                )
                dedup = True
            has_children = "children" in raw
            has_ops = "operations" in raw
            if has_children and has_ops:
                self.add_error(
                    "INVALID_VALUE",
                    path,
                    "'children' と 'operations' は同時に指定できません。",
                    node_id=nid,
                )
                return None
            child_key = "children" if has_children else "operations"
            children = self._parse_node_list(
                raw.get(child_key),
                f"{path}.{child_key}",
                depth=depth + 1,
                in_repetition=True,
                allow_empty=False,
                node_id=nid,
            )
            if center is None:
                return None
            return RadialPlaceNode(
                meta=meta,
                center=center,
                radius=radius,
                count=count,
                children=children,
                start_angle_deg=start_angle,
                facing_mode=facing_mode,
                deduplicate=dedup,
            )

        if node_type == "span_layout":
            return self._parse_span_layout(raw, meta, path, depth=depth)

        if node_type == "tapered_roof":
            return self._parse_tapered_roof(raw, meta, path)

        if node_type == "terrain_decl":
            return self._parse_terrain_decl(raw, meta, path)

        if node_type == "surface_layer":
            return self._parse_surface_layer(raw, meta, path)

        self.add_error(
            "UNKNOWN_NODE_TYPE", f"{path}.type", f"未知のノード種別です: {node_type!r}", node_id=nid
        )
        return None

    def _parse_span_layout(
        self, raw: Mapping[str, Any], meta: NodeMeta, path: str, *, depth: int
    ) -> SpanLayoutNode | None:
        nid = meta.node_id
        self._check_unknown_keys(
            raw,
            _COMMON_NODE_KEYS
            | {
                "origin",
                "axis",
                "totalLength",
                "rotation",
                "mirror",
                "mirrorAt",
                "cornerStartWidth",
                "cornerEndWidth",
                "cornerStart",
                "cornerEnd",
                "bayWidth",
                "separatorWidth",
                "separatorPost",
                "bay",
                "remainderPolicy",
                "evenCenterPolicy",
                "slotOverrides",
            },
            path,
            node_id=nid,
        )
        origin = (
            self._parse_vec3(raw["origin"], f"{path}.origin", node_id=nid)
            if "origin" in raw
            else Vec3(0, 0, 0)
        )
        axis = raw.get("axis", "x")
        if axis not in AXES:
            self.add_error(
                "INVALID_VALUE",
                f"{path}.axis",
                "axis は 'x', 'y', 'z' のいずれかが必要です。",
                node_id=nid,
            )
            axis = "x"
        total_length = raw.get("totalLength")
        if not self._is_int(total_length) or total_length < 1:
            self.add_error(
                "INVALID_VALUE",
                f"{path}.totalLength",
                "totalLength は 1 以上の整数が必要です。",
                node_id=nid,
            )
            total_length = 1
        bay_width = raw.get("bayWidth")
        if not self._is_int(bay_width) or bay_width < 1:
            self.add_error(
                "INVALID_VALUE",
                f"{path}.bayWidth",
                "bayWidth は 1 以上の整数が必要です。",
                node_id=nid,
            )
            bay_width = 1
        rotation = self._parse_rotation(raw, path, node_id=nid)
        mirror, mirror_at = self._parse_mirror(raw, path, node_id=nid)

        corner_start = (
            self._parse_node_list(
                raw["cornerStart"],
                f"{path}.cornerStart",
                depth=depth + 1,
                in_repetition=True,
                allow_empty=True,
                node_id=nid,
            )
            if "cornerStart" in raw
            else ()
        )
        corner_end = (
            self._parse_node_list(
                raw["cornerEnd"],
                f"{path}.cornerEnd",
                depth=depth + 1,
                in_repetition=True,
                allow_empty=True,
                node_id=nid,
            )
            if "cornerEnd" in raw
            else ()
        )
        separator_post = (
            self._parse_node_list(
                raw["separatorPost"],
                f"{path}.separatorPost",
                depth=depth + 1,
                in_repetition=True,
                allow_empty=True,
                node_id=nid,
            )
            if "separatorPost" in raw
            else ()
        )

        cs_width = raw.get("cornerStartWidth", 1 if corner_start else 0)
        if not self._is_int(cs_width) or cs_width < 0:
            self.add_error(
                "INVALID_VALUE",
                f"{path}.cornerStartWidth",
                "cornerStartWidth は 0 以上の整数が必要です。",
                node_id=nid,
            )
            cs_width = 0
        ce_width = raw.get("cornerEndWidth", 1 if corner_end else 0)
        if not self._is_int(ce_width) or ce_width < 0:
            self.add_error(
                "INVALID_VALUE",
                f"{path}.cornerEndWidth",
                "cornerEndWidth は 0 以上の整数が必要です。",
                node_id=nid,
            )
            ce_width = 0
        sep_width = raw.get("separatorWidth", 1 if separator_post else 0)
        if not self._is_int(sep_width) or sep_width < 0:
            self.add_error(
                "INVALID_VALUE",
                f"{path}.separatorWidth",
                "separatorWidth は 0 以上の整数が必要です。",
                node_id=nid,
            )
            sep_width = 0

        bay = self._parse_node_list(
            raw.get("bay", []),
            f"{path}.bay",
            depth=depth + 1,
            in_repetition=True,
            allow_empty=True,
            node_id=nid,
        )

        remainder_policy = raw.get("remainderPolicy", "reject")
        if remainder_policy not in _REMAINDER_POLICIES:
            self.add_error(
                "INVALID_VALUE",
                f"{path}.remainderPolicy",
                (
                    "remainderPolicy は 'reject', 'pad_corners', "
                    "'distribute_end_bays' のいずれかが必要です。"
                ),
                node_id=nid,
            )
            remainder_policy = "reject"

        even_center_policy = raw.get("evenCenterPolicy", "reject")
        if even_center_policy not in _EVEN_CENTER_POLICIES:
            self.add_error(
                "INVALID_VALUE",
                f"{path}.evenCenterPolicy",
                "evenCenterPolicy は 'reject', 'pair_center', 'bias_low' のいずれかが必要です。",
                node_id=nid,
            )
            even_center_policy = "reject"

        slot_overrides: dict[str, tuple[SceneNode, ...]] = {}
        if "slotOverrides" in raw:
            raw_overrides = raw["slotOverrides"]
            if not isinstance(raw_overrides, Mapping):
                self.add_error(
                    "INVALID_VALUE",
                    f"{path}.slotOverrides",
                    "slotOverrides は {slotKey: Node[]} のオブジェクトが必要です。",
                    node_id=nid,
                )
            else:
                for skey, sval in raw_overrides.items():
                    if not isinstance(skey, str) or (
                        skey not in ("first", "last", "center") and not skey.isdigit()
                    ):
                        self.add_error(
                            "INVALID_VALUE",
                            f"{path}.slotOverrides.{skey}",
                            (
                                "スロットキーは非負整数文字列または "
                                "'first' / 'last' / 'center' が必要です。"
                            ),
                            node_id=nid,
                        )
                        continue
                    slot_overrides[skey] = self._parse_node_list(
                        sval,
                        f"{path}.slotOverrides.{skey}",
                        depth=depth + 1,
                        in_repetition=True,
                        allow_empty=True,
                        node_id=nid,
                    )

        if origin is None:
            return None
        return SpanLayoutNode(
            meta=meta,
            total_length=total_length,
            bay_width=bay_width,
            bay=bay,
            origin=origin,
            axis=axis,
            rotation=rotation,
            mirror=mirror,
            mirror_at=mirror_at,
            corner_start_width=cs_width,
            corner_end_width=ce_width,
            corner_start=corner_start,
            corner_end=corner_end,
            separator_width=sep_width,
            separator_post=separator_post,
            remainder_policy=remainder_policy,
            even_center_policy=even_center_policy,
            slot_overrides=slot_overrides,
        )

    def _parse_material_ref(
        self, raw: Any, path: str, *, node_id: str | None = None
    ) -> BlockRef | None:
        if isinstance(raw, str):
            parsed = self._parse_block_state_str(raw, path, node_id=node_id)
            return None if parsed is None else BlockRef(block=parsed)
        if isinstance(raw, Mapping):
            self._check_unknown_keys(
                raw, frozenset({"block", "palette", "state"}), path, node_id=node_id
            )
            return self._parse_block_ref(raw, path, node_id=node_id)
        self.add_error(
            "INVALID_VALUE",
            path,
            "ブロック状態文字列または {block|palette, state} オブジェクトが必要です。",
            node_id=node_id,
        )
        return None

    def _parse_tapered_roof(
        self, raw: Mapping[str, Any], meta: NodeMeta, path: str
    ) -> TaperedRoofNode | None:
        nid = meta.node_id
        self._check_unknown_keys(
            raw,
            _COMMON_NODE_KEYS
            | {
                "footprint",
                "style",
                "origin",
                "width",
                "depth",
                "radius",
                "overhang",
                "slope",
                "height",
                "curve",
                "ridgeAxis",
                "profile",
                "materials",
                "rotation",
                "mirror",
                "mirrorAt",
                "pivot",
            },
            path,
            node_id=nid,
        )
        footprint = raw.get("footprint")
        if footprint not in _ROOF_FOOTPRINTS:
            self.add_error(
                "INVALID_VALUE",
                f"{path}.footprint",
                "footprint は 'rect' または 'circle' が必要です。",
                node_id=nid,
            )
            return None

        default_style = "cone" if footprint == "circle" else "hip"
        style = raw.get("style", default_style)
        if style not in _ROOF_STYLES:
            self.add_error(
                "INVALID_VALUE",
                f"{path}.style",
                "style は 'cone', 'pyramid', 'gable', 'hip' のいずれかが必要です。",
                node_id=nid,
            )
            return None
        if footprint == "circle" and style != "cone":
            self.add_error(
                "INVALID_VALUE",
                f"{path}.style",
                "footprint='circle' では style='cone' のみ指定できます。",
                node_id=nid,
            )
            return None
        if footprint == "rect" and style == "cone":
            self.add_error(
                "INVALID_VALUE",
                f"{path}.style",
                "footprint='rect' では style='cone' は指定できません。",
                node_id=nid,
            )
            return None

        origin = (
            self._parse_vec3(raw["origin"], f"{path}.origin", node_id=nid)
            if "origin" in raw
            else Vec3(0, 0, 0)
        )
        pivot = (
            self._parse_vec3(raw["pivot"], f"{path}.pivot", node_id=nid)
            if "pivot" in raw
            else Vec3(0, 0, 0)
        )
        rotation = self._parse_rotation(raw, path, node_id=nid)
        mirror, mirror_at = self._parse_mirror(raw, path, node_id=nid)

        width: int | None = None
        depth: int | None = None
        radius: float | None = None
        if footprint == "circle":
            if "width" in raw or "depth" in raw:
                self.add_error(
                    "INVALID_VALUE",
                    path,
                    "footprint='circle' では width / depth ではなく radius を指定してください。",
                    node_id=nid,
                )
            raw_r = raw.get("radius")
            if not self._is_finite_number(raw_r) or float(raw_r) <= 0:
                self.add_error(
                    "INVALID_VALUE",
                    f"{path}.radius",
                    "radius は 0 より大きい有限数値が必要です。",
                    node_id=nid,
                )
            else:
                radius = float(raw_r)
        else:
            if "radius" in raw:
                self.add_error(
                    "INVALID_VALUE",
                    path,
                    "footprint='rect' では radius ではなく width / depth を指定してください。",
                    node_id=nid,
                )
            raw_w = raw.get("width")
            raw_d = raw.get("depth")
            if not self._is_int(raw_w) or raw_w < 1:
                self.add_error(
                    "INVALID_VALUE",
                    f"{path}.width",
                    "width は 1 以上の整数が必要です。",
                    node_id=nid,
                )
            else:
                width = raw_w
            if not self._is_int(raw_d) or raw_d < 1:
                self.add_error(
                    "INVALID_VALUE",
                    f"{path}.depth",
                    "depth は 1 以上の整数が必要です。",
                    node_id=nid,
                )
            else:
                depth = raw_d

        overhang = raw.get("overhang", 0)
        if not self._is_int(overhang) or overhang < 0:
            self.add_error(
                "INVALID_VALUE",
                f"{path}.overhang",
                "overhang は 0 以上の整数が必要です。",
                node_id=nid,
            )
            overhang = 0

        raw_slope = raw.get("slope", 1.0)
        if not self._is_finite_number(raw_slope) or float(raw_slope) <= 0:
            self.add_error(
                "INVALID_VALUE",
                f"{path}.slope",
                "slope は 0 より大きい有限数値が必要です。",
                node_id=nid,
            )
            slope = 1.0
        else:
            slope = float(raw_slope)

        height: int | None = None
        if "height" in raw and raw["height"] is not None:
            raw_h = raw["height"]
            if not self._is_int(raw_h) or raw_h < 1:
                self.add_error(
                    "INVALID_VALUE",
                    f"{path}.height",
                    "height は 1 以上の整数が必要です。",
                    node_id=nid,
                )
            else:
                height = raw_h

        raw_curve = raw.get("curve", 0.0)
        if not self._is_finite_number(raw_curve) or not (-1.0 <= float(raw_curve) <= 1.0):
            self.add_error(
                "INVALID_VALUE",
                f"{path}.curve",
                "curve は -1.0 〜 1.0 の有限数値が必要です。",
                node_id=nid,
            )
            curve = 0.0
        else:
            curve = float(raw_curve)

        ridge_axis = raw.get("ridgeAxis", "x")
        if ridge_axis not in ("x", "z"):
            self.add_error(
                "INVALID_VALUE",
                f"{path}.ridgeAxis",
                "ridgeAxis は 'x' または 'z' が必要です。",
                node_id=nid,
            )
            ridge_axis = "x"

        profile_list: list[RoofProfileKind] = []
        if "profile" in raw and raw["profile"] is not None:
            raw_prof = raw["profile"]
            if not isinstance(raw_prof, list) or not raw_prof:
                self.add_error(
                    "INVALID_VALUE",
                    f"{path}.profile",
                    "profile は 'full' / 'stairs' / 'slab' の非空配列が必要です。",
                    node_id=nid,
                )
            else:
                for idx, item in enumerate(raw_prof):
                    if item not in _ROOF_PROFILE_KINDS:
                        self.add_error(
                            "INVALID_VALUE",
                            f"{path}.profile[{idx}]",
                            "profile 要素は 'full', 'stairs', 'slab' のいずれかが必要です。",
                            node_id=nid,
                        )
                    else:
                        profile_list.append(item)

        raw_mats = raw.get("materials")
        if not isinstance(raw_mats, Mapping):
            self.add_error(
                "INVALID_VALUE",
                f"{path}.materials",
                "materials オブジェクト（full 必須、stairs/slab/ridge/gableWall 任意）が必要です。",
                node_id=nid,
            )
            return None
        self._check_unknown_keys(
            raw_mats,
            frozenset({"full", "stairs", "slab", "ridge", "gableWall"}),
            f"{path}.materials",
            node_id=nid,
        )
        full_ref = self._parse_material_ref(
            raw_mats.get("full"), f"{path}.materials.full", node_id=nid
        )
        stairs_ref = (
            self._parse_material_ref(raw_mats["stairs"], f"{path}.materials.stairs", node_id=nid)
            if "stairs" in raw_mats and raw_mats["stairs"] is not None
            else None
        )
        slab_ref = (
            self._parse_material_ref(raw_mats["slab"], f"{path}.materials.slab", node_id=nid)
            if "slab" in raw_mats and raw_mats["slab"] is not None
            else None
        )
        ridge_ref = (
            self._parse_material_ref(raw_mats["ridge"], f"{path}.materials.ridge", node_id=nid)
            if "ridge" in raw_mats and raw_mats["ridge"] is not None
            else None
        )
        gable_ref = (
            self._parse_material_ref(
                raw_mats["gableWall"], f"{path}.materials.gableWall", node_id=nid
            )
            if "gableWall" in raw_mats and raw_mats["gableWall"] is not None
            else None
        )
        if origin is None or pivot is None or full_ref is None:
            return None
        if footprint == "circle" and radius is None:
            return None
        if footprint == "rect" and (width is None or depth is None):
            return None

        return TaperedRoofNode(
            meta=meta,
            footprint=footprint,
            style=style,
            materials=TaperedRoofMaterials(
                full=full_ref,
                stairs=stairs_ref,
                slab=slab_ref,
                ridge=ridge_ref,
                gable_wall=gable_ref,
            ),
            origin=origin,
            width=width,
            depth=depth,
            radius=radius,
            overhang=overhang,
            slope=slope,
            height=height,
            curve=curve,
            ridge_axis=ridge_axis,
            profile=tuple(profile_list),
            rotation=rotation,
            mirror=mirror,
            mirror_at=mirror_at,
            pivot=pivot,
        )

    def _parse_unit_float(
        self, raw: Mapping[str, Any], key: str, default: float, path: str, *, node_id: str
    ) -> float:
        val = raw.get(key, default)
        if not self._is_finite_number(val) or not (0.0 <= float(val) <= 1.0):
            self.add_error(
                "INVALID_VALUE",
                f"{path}.{key}",
                f"{key} は 0.0 〜 1.0 の有限数値が必要です。",
                node_id=node_id,
            )
            return default
        return float(val)

    def _parse_terrain_decl(
        self, raw: Mapping[str, Any], meta: NodeMeta, path: str
    ) -> TerrainDeclNode | None:
        nid = meta.node_id
        self._check_unknown_keys(
            raw,
            _COMMON_NODE_KEYS
            | {
                "from",
                "to",
                "kind",
                "seed",
                "amplitude",
                "roughness",
                "erosion",
                "caves",
                "waterLevel",
                "vegetation",
                "noise",
                "overhangs",
                "arches",
                "mainCave",
                "entrances",
                "clearance",
            },
            path,
            node_id=nid,
        )
        start = self._parse_vec3(raw.get("from"), f"{path}.from", node_id=nid)
        end = self._parse_vec3(raw.get("to"), f"{path}.to", node_id=nid)
        kind = raw.get("kind", "mountain")
        if not isinstance(kind, str) or kind not in TERRAIN_KINDS:
            self.add_error(
                "INVALID_VALUE",
                f"{path}.kind",
                f"kind は {sorted(TERRAIN_KINDS)} のいずれかが必要です。",
                node_id=nid,
            )
            kind = "mountain"

        seed: int | None = None
        if "seed" in raw and raw["seed"] is not None:
            if not self._is_int(raw["seed"]):
                self.add_error(
                    "INVALID_VALUE", f"{path}.seed", "seed は整数が必要です。", node_id=nid
                )
            else:
                seed = raw["seed"]

        amplitude = self._parse_unit_float(raw, "amplitude", 0.5, path, node_id=nid)
        roughness = self._parse_unit_float(raw, "roughness", 0.5, path, node_id=nid)
        erosion = self._parse_unit_float(raw, "erosion", 0.3, path, node_id=nid)
        caves = self._parse_unit_float(raw, "caves", 0.0, path, node_id=nid)
        vegetation = self._parse_unit_float(raw, "vegetation", 0.5, path, node_id=nid)

        water_level: int | None = None
        if "waterLevel" in raw and raw["waterLevel"] is not None:
            if not self._is_int(raw["waterLevel"]):
                self.add_error(
                    "INVALID_VALUE",
                    f"{path}.waterLevel",
                    "waterLevel は整数または null が必要です。",
                    node_id=nid,
                )
            else:
                water_level = raw["waterLevel"]

        noise_raw = raw.get("noise")
        noise_scale: float | None
        if noise_raw is not None:
            if not isinstance(noise_raw, Mapping):
                self.add_error(
                    "INVALID_VALUE",
                    f"{path}.noise",
                    "noise は {scale, octaves, persistence} オブジェクトが必要です。",
                    node_id=nid,
                )
                noise_scale, noise_octaves, noise_persistence = (None, 5, 0.5)
            else:
                self._check_unknown_keys(
                    noise_raw,
                    frozenset({"scale", "octaves", "persistence"}),
                    f"{path}.noise",
                    node_id=nid,
                )
                s_val = noise_raw.get("scale")
                o_val = noise_raw.get("octaves", 5)
                p_val = noise_raw.get("persistence", 0.5)
                if s_val is not None and (not self._is_finite_number(s_val) or float(s_val) <= 0):
                    self.add_error(
                        "INVALID_VALUE",
                        f"{path}.noise.scale",
                        "noise.scale は 0 より大きい数値が必要です。",
                        node_id=nid,
                    )
                    s_val = None
                if not self._is_int(o_val) or not (1 <= o_val <= 8):
                    self.add_error(
                        "INVALID_VALUE",
                        f"{path}.noise.octaves",
                        "noise.octaves は 1..8 の整数が必要です。",
                        node_id=nid,
                    )
                    o_val = 5
                if not self._is_finite_number(p_val) or not (0.0 <= float(p_val) <= 1.0):
                    self.add_error(
                        "INVALID_VALUE",
                        f"{path}.noise.persistence",
                        "noise.persistence は 0.0 〜 1.0 の数値が必要です。",
                        node_id=nid,
                    )
                    p_val = 0.5
                noise_scale = float(s_val) if s_val is not None else None
                noise_octaves, noise_persistence = o_val, float(p_val)
        else:
            _, noise_octaves, noise_persistence = default_noise_from_mapping(None)
            noise_scale = None

        overhangs = raw.get("overhangs", True)
        if not isinstance(overhangs, bool):
            self.add_error(
                "INVALID_VALUE", f"{path}.overhangs", "overhangs は真偽値が必要です。", node_id=nid
            )
            overhangs = True
        arches = raw.get("arches", False)
        if not isinstance(arches, bool):
            self.add_error(
                "INVALID_VALUE", f"{path}.arches", "arches は真偽値が必要です。", node_id=nid
            )
            arches = False
        main_cave = raw.get("mainCave", False)
        if not isinstance(main_cave, bool):
            self.add_error(
                "INVALID_VALUE", f"{path}.mainCave", "mainCave は真偽値が必要です。", node_id=nid
            )
            main_cave = False
        entrances = raw.get("entrances", 1)
        if not self._is_int(entrances) or not (1 <= entrances <= 4):
            self.add_error(
                "INVALID_VALUE",
                f"{path}.entrances",
                "entrances は 1..4 の整数が必要です。",
                node_id=nid,
            )
            entrances = 1
        clearance = raw.get("clearance", 0)
        if not self._is_int(clearance) or clearance < 0:
            self.add_error(
                "INVALID_VALUE",
                f"{path}.clearance",
                "clearance は 0 以上の整数が必要です。",
                node_id=nid,
            )
            clearance = 0

        if start is None or end is None:
            return None
        return TerrainDeclNode(
            meta=meta,
            start=start,
            end=end,
            kind=kind,
            seed=seed,
            amplitude=amplitude,
            roughness=roughness,
            erosion=erosion,
            caves=caves,
            water_level=water_level,
            vegetation=vegetation,
            noise_scale=noise_scale,
            noise_octaves=noise_octaves,
            noise_persistence=noise_persistence,
            overhangs=overhangs,
            arches=arches,
            main_cave=main_cave,
            entrances=entrances,
            clearance=clearance,
        )

    def _parse_surface_layer(
        self, raw: Mapping[str, Any], meta: NodeMeta, path: str
    ) -> SurfaceLayerNode | None:
        nid = meta.node_id
        self._check_unknown_keys(
            raw,
            _COMMON_NODE_KEYS
            | {
                "from",
                "to",
                "block",
                "palette",
                "state",
                "placement",
                "minY",
                "maxY",
                "minSlope",
                "maxSlope",
                "requireSkyVisible",
                "onBlocks",
                "excludeBlocks",
                "density",
                "seed",
                "skipReserved",
            },
            path,
            node_id=nid,
        )
        start = self._parse_vec3(raw.get("from"), f"{path}.from", node_id=nid)
        end = self._parse_vec3(raw.get("to"), f"{path}.to", node_id=nid)
        block_ref = self._parse_block_ref(raw, path, node_id=nid)

        placement = raw.get("placement", "above")
        if placement not in _SURFACE_PLACEMENTS:
            self.add_error(
                "INVALID_VALUE",
                f"{path}.placement",
                "placement は 'above' または 'replace' が必要です。",
                node_id=nid,
            )
            placement = "above"

        min_y: int | None = None
        if "minY" in raw and raw["minY"] is not None:
            if not self._is_int(raw["minY"]):
                self.add_error(
                    "INVALID_VALUE", f"{path}.minY", "minY は整数が必要です。", node_id=nid
                )
            else:
                min_y = raw["minY"]

        max_y: int | None = None
        if "maxY" in raw and raw["maxY"] is not None:
            if not self._is_int(raw["maxY"]):
                self.add_error(
                    "INVALID_VALUE", f"{path}.maxY", "maxY は整数が必要です。", node_id=nid
                )
            else:
                max_y = raw["maxY"]

        if min_y is not None and max_y is not None and min_y > max_y:
            self.add_error(
                "INVALID_VALUE",
                path,
                "minY は maxY 以下である必要があります。",
                node_id=nid,
            )

        min_slope: int | None = None
        if "minSlope" in raw and raw["minSlope"] is not None:
            if not self._is_int(raw["minSlope"]) or raw["minSlope"] < 0:
                self.add_error(
                    "INVALID_VALUE",
                    f"{path}.minSlope",
                    "minSlope は 0 以上の整数が必要です。",
                    node_id=nid,
                )
            else:
                min_slope = raw["minSlope"]

        max_slope: int | None = None
        if "maxSlope" in raw and raw["maxSlope"] is not None:
            if not self._is_int(raw["maxSlope"]) or raw["maxSlope"] < 0:
                self.add_error(
                    "INVALID_VALUE",
                    f"{path}.maxSlope",
                    "maxSlope は 0 以上の整数が必要です。",
                    node_id=nid,
                )
            else:
                max_slope = raw["maxSlope"]

        if min_slope is not None and max_slope is not None and min_slope > max_slope:
            self.add_error(
                "INVALID_VALUE",
                path,
                "minSlope は maxSlope 以下である必要があります。",
                node_id=nid,
            )

        require_sky = raw.get("requireSkyVisible", True)
        if not isinstance(require_sky, bool):
            self.add_error(
                "INVALID_VALUE",
                f"{path}.requireSkyVisible",
                "requireSkyVisible は真偽値が必要です。",
                node_id=nid,
            )
            require_sky = True

        on_blocks = (
            self._parse_match_list(raw["onBlocks"], f"{path}.onBlocks", node_id=nid)
            if "onBlocks" in raw and raw["onBlocks"] is not None
            else None
        )
        exclude_blocks = (
            self._parse_match_list(raw["excludeBlocks"], f"{path}.excludeBlocks", node_id=nid) or ()
            if "excludeBlocks" in raw and raw["excludeBlocks"] is not None
            else ()
        )

        raw_density = raw.get("density", 1.0)
        if not self._is_finite_number(raw_density) or not (0.0 < float(raw_density) <= 1.0):
            self.add_error(
                "INVALID_VALUE",
                f"{path}.density",
                "density は 0.0 より大きく 1.0 以下の数値が必要です。",
                node_id=nid,
            )
            density = 1.0
        else:
            density = float(raw_density)

        seed: int | None = None
        if "seed" in raw and raw["seed"] is not None:
            if not self._is_int(raw["seed"]):
                self.add_error(
                    "INVALID_VALUE", f"{path}.seed", "seed は整数が必要です。", node_id=nid
                )
            else:
                seed = raw["seed"]

        skip_reserved = raw.get("skipReserved", True)
        if not isinstance(skip_reserved, bool):
            self.add_error(
                "INVALID_VALUE",
                f"{path}.skipReserved",
                "skipReserved は真偽値が必要です。",
                node_id=nid,
            )
            skip_reserved = True

        if start is None or end is None or block_ref is None:
            return None
        return SurfaceLayerNode(
            meta=meta,
            start=start,
            end=end,
            block_ref=block_ref,
            placement=placement,
            min_y=min_y,
            max_y=max_y,
            min_slope=min_slope,
            max_slope=max_slope,
            require_sky_visible=require_sky,
            on_blocks=on_blocks,
            exclude_blocks=exclude_blocks,
            density=density,
            seed=seed,
            skip_reserved=skip_reserved,
        )

    def parse(self, data: Mapping[str, Any]) -> SceneIR:
        if not isinstance(data, Mapping):
            self.add_error(
                "INVALID_VALUE", "", "Scene IR のルートはオブジェクトである必要があります。"
            )
            raise SceneValidationError(self.errors)

        self._check_unknown_keys(
            data,
            frozenset(
                {
                    "formatVersion",
                    "minecraftVersion",
                    "size",
                    "seed",
                    "palette",
                    "palettes",
                    "nodes",
                }
            ),
            "",
        )

        fmt = data.get("formatVersion", SUPPORTED_FORMAT_VERSION)
        if not self._is_int(fmt) or fmt != SUPPORTED_FORMAT_VERSION:
            self.add_error(
                "UNSUPPORTED_FORMAT_VERSION",
                "formatVersion",
                (
                    f"formatVersion は {SUPPORTED_FORMAT_VERSION} のみ"
                    f"対応しています（指定値: {fmt!r}）。"
                ),
            )

        mc_ver = data.get("minecraftVersion", DEFAULT_MINECRAFT_VERSION)
        if not isinstance(mc_ver, str) or not blockdata.is_supported(mc_ver):
            self.add_error(
                "UNSUPPORTED_MINECRAFT_VERSION",
                "minecraftVersion",
                f"未対応の minecraftVersion です: {mc_ver!r}",
                details={"supportedVersions": blockdata.supported_versions()},
            )
            mc_ver = DEFAULT_MINECRAFT_VERSION

        size: Vec3 | None = None
        if "size" in data and data["size"] is not None:
            size = self._parse_vec3(data["size"], "size", positive=True)
            if size is not None and (
                size.x > self.max_scene_size.x
                or size.y > self.max_scene_size.y
                or size.z > self.max_scene_size.z
            ):
                self.add_error(
                    "SIZE_LIMIT_EXCEEDED",
                    "size",
                    (
                        f"宣言サイズ {size.to_list()} が上限 "
                        f"{self.max_scene_size.to_list()} を超えています。"
                    ),
                    details={
                        "declaredSize": size.to_list(),
                        "maxSceneSize": self.max_scene_size.to_list(),
                    },
                )

        seed = data.get("seed", 0)
        if not self._is_int(seed):
            self.add_error("INVALID_VALUE", "seed", "seed は整数である必要があります。")
            seed = 0

        palette = self._parse_palette_map(data, "")
        nodes = self._parse_node_list(
            data.get("nodes", []),
            "nodes",
            depth=1,
            in_repetition=False,
            allow_empty=True,
        )

        if self.errors:
            raise SceneValidationError(self.errors)

        return SceneIR(
            format_version=SUPPORTED_FORMAT_VERSION,
            minecraft_version=mc_ver,
            palette=palette,
            nodes=nodes,
            size=size,
            seed=seed,
        )


def parse_scene(
    data: Mapping[str, Any], *, max_scene_size: Vec3 = DEFAULT_MAX_SCENE_SIZE
) -> SceneIR:
    """生の辞書から v2 SceneIR を厳格にパース・検証する。"""
    return _Parser(max_scene_size=max_scene_size).parse(data)
