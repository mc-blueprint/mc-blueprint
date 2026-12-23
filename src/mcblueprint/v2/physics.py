"""v2 決定論的物理検証・ViolationGroup 集約・5 戦略修復候補生成器。

Layer 1（buildspec / planning / detail / materialize / pipeline 等）へ依存せず、
Layer 0（volume / model / operations.transform）および v2 基盤へ直接接続する。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from mcblueprint.errors import BlueprintError
from mcblueprint.model.block import BlockState
from mcblueprint.model.vec import Vec3
from mcblueprint.operations.transform import DIRECTIONS
from mcblueprint.v2.auto_state import AutoStateLinker
from mcblueprint.v2.block_index import (
    DEFAULT_MINECRAFT_VERSION,
    FANTASY_TAGS,
    BlockIndex,
    BlockRecord,
    MultiCellSpec,
    SearchQuery,
    load_block_index,
)
from mcblueprint.v2.ir import (
    CarveNode,
    Diagnostic,
    FillNode,
    GroupNode,
    RadialPlaceNode,
    ReplaceNode,
    SceneNode,
    SetNode,
    SpanLayoutNode,
)
from mcblueprint.volume import BlockVolume, CellAttributes, RegionVolume

if TYPE_CHECKING:
    from mcblueprint.v2.compiler import CompiledScene

PhysicsPolicy = Literal["vanilla_paste", "survival_strict", "creative_display"]
RepairCode = Literal["a", "b", "c", "d", "e"]
RepairStrategy = Literal[
    "omit",
    "support_with_tripwire",
    "support_with_auxiliary",
    "support_with_barrier",
    "substitute_self_supporting",
    "extend_understructure",
]

DEFAULT_PHYSICS_POLICY: PhysicsPolicy = "vanilla_paste"
VALID_PHYSICS_POLICIES = frozenset({"vanilla_paste", "survival_strict", "creative_display"})
UNVERIFIED_DYNAMIC_CATEGORIES: tuple[str, ...] = ("ice_melt", "fire_spread", "fluid_flow")

_AIR_IDS = frozenset({"minecraft:air", "minecraft:cave_air", "minecraft:void_air"})
_TRIPWIRE_ID = "minecraft:tripwire"
_BARRIER_ID = "minecraft:barrier"
_CHAIN_CANDIDATE_IDS = ("minecraft:iron_chain", "minecraft:chain")
_DEFAULT_UNDERSTRUCTURE_ID = "minecraft:stone_bricks"

_OPPOSITE: dict[str, str] = {
    "north": "south",
    "south": "north",
    "east": "west",
    "west": "east",
    "up": "down",
    "down": "up",
}
_UP_VEC = Vec3(0, 1, 0)
_DOWN_VEC = Vec3(0, -1, 0)
_FACE_OFFSETS: dict[str, Vec3] = {
    "up": _UP_VEC,
    "down": _DOWN_VEC,
    **DIRECTIONS,
}

# 通路（circulation）上に配置されていても歩行を阻害しない非遮蔽ブロック形状
_PASSABLE_SHAPES = frozenset({"carpet", "door", "fence_gate", "torch", "button", "pressure_plate"})
_PASSABLE_IDS = frozenset({_TRIPWIRE_ID, "minecraft:snow", "minecraft:rail"})

_UNVERIFIED_CATEGORY_LABELS: dict[str, str] = {
    "ice_melt": "氷雪の融解",
    "fire_spread": "延焼・火災伝播",
    "fluid_flow": "流体ティック拡散",
    "crop_growth": "作物の成長・環境依存",
    "redstone_power": "レッドストーン動力伝播",
    "sculk_or_mob": "スカルク・エンティティ連動",
    "partial_survival": "環境・下地タグ依存の生存条件",
}


def _is_air(state: BlockState | None) -> bool:
    return state is None or state.id in _AIR_IDS


def _effective_props(state: BlockState, rec: BlockRecord) -> dict[str, str]:
    if not state.properties:
        return dict(rec.default_properties)
    props = dict(rec.default_properties)
    props.update(state.properties)
    return props


def _with_properties(state: BlockState, updates: Mapping[str, str]) -> BlockState:
    props = dict(state.properties)
    props.update(updates)
    return BlockState(state.id, tuple(sorted(props.items())))


def _multicell_offset(spec: MultiCellSpec, eff_props: Mapping[str, str]) -> Vec3 | None:
    if spec.offset is not None:
        return Vec3(spec.offset[0], spec.offset[1], spec.offset[2])
    if spec.offset_from_facing:
        facing = eff_props.get("facing", "north")
        return DIRECTIONS.get(facing)
    return None


def _build_partner_state(
    source_state: BlockState,
    source_rec: BlockRecord,
    target_part_value: str,
) -> BlockState:
    spec = source_rec.multi_cell
    assert spec is not None
    eff = _effective_props(source_state, source_rec)
    updates: dict[str, str] = {spec.part_property: target_part_value}
    for key in source_rec.default_properties:
        if key != spec.part_property:
            updates[key] = eff[key]
    return _with_properties(source_state, updates)


def _pos_sort_key(pos: Vec3) -> tuple[int, int, int]:
    return (pos.y, pos.z, pos.x)


@dataclass(frozen=True, slots=True)
class RepairCellOp:
    """永続修復パッチを構成する 1 セル分の原子操作。"""

    op: Literal["set", "remove"]
    position: Vec3
    block_state: str | None = None
    lock_state: bool = False

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "op": self.op,
            "position": self.position.to_list(),
        }
        if self.block_state is not None:
            payload["blockState"] = self.block_state
        if self.lock_state:
            payload["lockState"] = True
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> RepairCellOp:
        if not isinstance(raw, Mapping):
            raise BlueprintError("RepairCellOp はオブジェクトである必要があります")
        op = raw.get("op")
        if op not in ("set", "remove"):
            raise BlueprintError(f"不正な RepairCellOp.op です: {op!r}")
        raw_pos = raw.get("position")
        if (
            not isinstance(raw_pos, list)
            or len(raw_pos) != 3
            or not all(isinstance(v, int) and not isinstance(v, bool) for v in raw_pos)
        ):
            raise BlueprintError(f"不正な RepairCellOp.position です: {raw_pos!r}")
        block_state = raw.get("blockState")
        if op == "set":
            if not isinstance(block_state, str) or not block_state:
                raise BlueprintError("op='set' には blockState 文字列が必要です")
            # 構文検証
            BlockState.parse(block_state)
        elif block_state is not None:
            raise BlueprintError("op='remove' に blockState は指定できません")
        lock_state = bool(raw.get("lockState", False))
        return cls(
            op=op,
            position=Vec3(raw_pos[0], raw_pos[1], raw_pos[2]),
            block_state=block_state,
            lock_state=lock_state,
        )


@dataclass(frozen=True, slots=True)
class RepairOption:
    """物理成立確認済みの修復候補（5 戦略 a〜e のいずれか）。"""

    option_id: str
    code: RepairCode
    strategy: RepairStrategy
    summary: str
    affected_cells: int
    operations: tuple[RepairCellOp, ...]
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "optionId": self.option_id,
            "code": self.code,
            "strategy": self.strategy,
            "summary": self.summary,
            "affectedCells": self.affected_cells,
        }
        if self.details:
            payload["details"] = dict(self.details)
        return payload


@dataclass(frozen=True, slots=True)
class CellViolation:
    """個別セル単位の物理違反レコード。"""

    position: Vec3
    node_id: str
    violation_code: str
    block_id: str
    block_state: str
    reason: str
    support_pos: Vec3 | None = None
    support_face: str | None = None
    required_support: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ViolationGroup:
    """(node_id, violation_code, block_id) 単位で集約された違反グループと修復候補。"""

    violation_group_id: str
    node_id: str
    violation_code: str
    block_id: str
    count: int
    positions: tuple[Vec3, ...]
    sample_positions: tuple[Vec3, ...]
    reason: str
    options: tuple[RepairOption, ...] = ()

    def get_option(self, option_id: str) -> RepairOption | None:
        for opt in self.options:
            if opt.option_id == option_id:
                return opt
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "violationGroupId": self.violation_group_id,
            "nodeId": self.node_id,
            "violationCode": self.violation_code,
            "blockId": self.block_id,
            "count": self.count,
            "samplePositions": [p.to_list() for p in self.sample_positions],
            "reason": self.reason,
            "options": [opt.to_dict() for opt in self.options],
        }


@dataclass(frozen=True, slots=True)
class UnverifiedScopeNotice:
    """初期検証対象外（融解・延焼・流体等）の未検証範囲通知。"""

    category: str
    message: str
    block_ids: tuple[str, ...] = ()
    count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "message": self.message,
            "blockIds": list(self.block_ids),
            "count": self.count,
        }


@dataclass(frozen=True, slots=True)
class PhysicsReport:
    """決定論的物理検証の最終レポート。"""

    policy: PhysicsPolicy
    minecraft_version: str
    checked_cells: int
    violation_count: int
    violation_groups: tuple[ViolationGroup, ...]
    diagnostics: tuple[Diagnostic, ...] = ()
    unverified_scope: tuple[UnverifiedScopeNotice, ...] = ()
    excluded_categories: tuple[str, ...] = UNVERIFIED_DYNAMIC_CATEGORIES

    @property
    def is_valid(self) -> bool:
        """検証対象スコープ内で違反が 0 件かどうか。"""
        return self.violation_count == 0

    @property
    def has_unverified_blocks(self) -> bool:
        """融解・延焼等の未検証対象ブロックがシーン内に存在するか。"""
        return any(notice.count > 0 for notice in self.unverified_scope)

    def get_group(self, violation_group_id: str) -> ViolationGroup | None:
        for group in self.violation_groups:
            if group.violation_group_id == violation_group_id:
                return group
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy": self.policy,
            "minecraftVersion": self.minecraft_version,
            "checkedCells": self.checked_cells,
            "violationCount": self.violation_count,
            "isValid": self.is_valid,
            "hasUnverifiedBlocks": self.has_unverified_blocks,
            "excludedCategories": list(self.excluded_categories),
            "violationGroups": [g.to_dict() for g in self.violation_groups],
            "diagnostics": [d.to_dict() for d in self.diagnostics],
            "unverifiedScope": [n.to_dict() for n in self.unverified_scope],
        }


@dataclass(frozen=True, slots=True)
class _ResolvedSurvival:
    kind: str
    face: str | None
    required_support: str | None
    verification_status: str | None


def _resolve_survival_rule(rec: BlockRecord, eff_props: Mapping[str, str]) -> _ResolvedSurvival:
    sr = rec.survival_rule
    if sr.when_rules:
        matched: list[Mapping[str, Any]] = [
            rule
            for rule in sr.when_rules
            if all(eff_props.get(k) == v for k, v in rule.get("when", {}).items())
        ]
        if matched:
            best = max(matched, key=lambda r: len(r.get("when", {})))
            return _ResolvedSurvival(
                kind=str(best.get("kind", sr.kind)),
                face=best.get("face", sr.face),
                required_support=best.get("requiredSupport", sr.required_support),
                verification_status=best.get("verificationStatus", sr.verification_status),
            )
    return _ResolvedSurvival(
        kind=sr.kind,
        face=sr.face,
        required_support=sr.required_support,
        verification_status=sr.verification_status,
    )


def _resolve_support_target(
    pos: Vec3,
    face_spec: str | None,
    eff_props: Mapping[str, str],
) -> tuple[Vec3, str] | None:
    """支持元セル座標と、支持元セル側で検査すべき面名を返す。"""
    if face_spec is None:
        return None
    if face_spec == "down":
        return pos + _DOWN_VEC, "up"
    if face_spec == "up":
        return pos + _UP_VEC, "down"
    if face_spec == "facing_opposite":
        facing = eff_props.get("facing", "north")
        opp = _OPPOSITE.get(facing)
        if opp is None:
            return None
        return pos + DIRECTIONS[opp], facing
    if face_spec == "attached":
        attach_face = eff_props.get("face", "wall")
        if attach_face == "floor":
            return pos + _DOWN_VEC, "up"
        if attach_face == "ceiling":
            return pos + _UP_VEC, "down"
        return _resolve_support_target(pos, "facing_opposite", eff_props)
    if face_spec in _FACE_OFFSETS:
        return pos + _FACE_OFFSETS[face_spec], _OPPOSITE[face_spec]
    return None


def _is_passable_in_circulation(state: BlockState, rec: BlockRecord | None) -> bool:
    if _is_air(state):
        return True
    if state.id in _PASSABLE_IDS:
        return True
    if rec is None:
        return False
    if rec.shape in _PASSABLE_SHAPES:
        return True
    if rec.physics.replaceable:
        return True
    return False


def _node_local_axis_span(node: SceneNode, axis: str) -> tuple[int, int] | None:
    """SpanLayout ベイ内ノードのローカル軸幅を概算する（過密ベイ診断用）。"""
    if isinstance(node, SetNode):
        v = getattr(node.position, axis)
        return (v, v)
    if isinstance(node, (FillNode, ReplaceNode, CarveNode)):
        v1 = getattr(node.start, axis)
        v2 = getattr(node.end, axis)
        return (min(v1, v2), max(v1, v2))
    if isinstance(node, GroupNode):
        origin_v = getattr(node.origin, axis)
        lo: int | None = None
        hi: int | None = None
        for child in node.children:
            span = _node_local_axis_span(child, axis)
            if span is None:
                continue
            c_lo, c_hi = span[0] + origin_v, span[1] + origin_v
            lo = c_lo if lo is None else min(lo, c_lo)
            hi = c_hi if hi is None else max(hi, c_hi)
        return None if lo is None or hi is None else (lo, hi)
    return None


def _collect_span_layouts(nodes: Sequence[SceneNode]) -> list[SpanLayoutNode]:
    found: list[SpanLayoutNode] = []
    for node in nodes:
        if isinstance(node, SpanLayoutNode):
            found.append(node)
            found.extend(_collect_span_layouts(node.bay))
            for ops in node.slot_overrides.values():
                found.extend(_collect_span_layouts(ops))
        elif isinstance(node, (GroupNode, RadialPlaceNode)):
            found.extend(_collect_span_layouts(node.children))
    return found


class PhysicsVerifier:
    """PhysicsPolicy に基づく決定論的物理検証・ViolationGroup 集約・修復候補生成器。"""

    def __init__(
        self,
        version: str = DEFAULT_MINECRAFT_VERSION,
        *,
        policy: PhysicsPolicy = DEFAULT_PHYSICS_POLICY,
        block_index: BlockIndex | None = None,
        max_extend_depth: int = 12,
    ) -> None:
        if policy not in VALID_PHYSICS_POLICIES:
            raise BlueprintError(
                f"未対応の PhysicsPolicy です: {policy!r} "
                f"(有効値: {', '.join(sorted(VALID_PHYSICS_POLICIES))})"
            )
        if max_extend_depth < 1:
            raise BlueprintError("max_extend_depth は 1 以上である必要があります")
        self.version = version
        self.policy: PhysicsPolicy = policy
        self.block_index = block_index if block_index is not None else load_block_index(version)
        self.max_extend_depth = max_extend_depth
        self._linker = AutoStateLinker(version=version, block_index=self.block_index)
        self._chain_id = next(
            (cid for cid in _CHAIN_CANDIDATE_IDS if cid in self.block_index), None
        )
        self._substitution_cache: dict[tuple[str, bool], tuple[tuple[str, str], ...]] = {}

    def verify(
        self,
        volume: BlockVolume | RegionVolume,
        *,
        compiled: CompiledScene | None = None,
        halo_source: BlockVolume | RegionVolume | None = None,
        locked_positions: Collection[Vec3] | None = None,
        locked_node_ids: Collection[str] | None = None,
        generate_options: bool = True,
    ) -> PhysicsReport:
        """ボリューム全体を検証し、ViolationGroup・修復候補・未検証範囲レポートを返す。"""
        reader = halo_source if halo_source is not None else volume
        get_block: Callable[[Vec3], BlockState | None] = reader.get
        get_attrs: Callable[[Vec3], CellAttributes] = reader.attributes

        locked_pos_set = frozenset(locked_positions) if locked_positions else frozenset()
        merged_locked_nodes: set[str] = set(locked_node_ids or ())
        if compiled is not None:
            merged_locked_nodes.update(compiled.locked_node_ids)

        rec_cache: dict[str, BlockRecord | None] = {}

        def get_rec(block_id: str) -> BlockRecord | None:
            if block_id not in rec_cache:
                rec_cache[block_id] = self.block_index.get(block_id)
            return rec_cache[block_id]

        def is_locked(pos: Vec3, attrs: CellAttributes) -> bool:
            if pos in locked_pos_set:
                return True
            return attrs.element is not None and attrs.element in merged_locked_nodes

        # 対象セル収集と下限 Y 取得
        violations: list[CellViolation] = []
        diagnostics: list[Diagnostic] = []
        unverified_counts: dict[str, int] = defaultdict(int)
        unverified_blocks: dict[str, set[str]] = defaultdict(set)

        checked_cells = 0
        min_y: int | None = None
        if isinstance(volume, RegionVolume):
            min_y = volume.region.min.y
        else:
            b = volume.bounds()
            if b is not None:
                min_y = b.min.y

        for pos, state in volume:
            if _is_air(state):
                continue
            checked_cells += 1
            rec = get_rec(state.id)
            if rec is None:
                continue
            attrs = get_attrs(pos)
            node_id = attrs.element or "<root>"

            # 未検証動的カテゴリ（融解・延焼・流体拡散等）を記録（成立扱いしない）
            dyn = rec.physics.dynamic_unverified
            if dyn not in ("none", "leaf_decay"):
                unverified_counts[dyn] += 1
                unverified_blocks[dyn].add(state.id)
            if rec.survival_rule.verification_status in ("partial", "unknown"):
                unverified_counts["partial_survival"] += 1
                unverified_blocks["partial_survival"].add(state.id)

            # 通路予約（reserved == "circulation"）への遮蔽ブロック配置を検出
            if attrs.reserved == "circulation" and not _is_passable_in_circulation(state, rec):
                violations.append(
                    CellViolation(
                        position=pos,
                        node_id=node_id,
                        violation_code="CIRCULATION_BLOCKED",
                        block_id=state.id,
                        block_state=state.to_string(),
                        reason="通路予約（circulation）セルに通行を阻害するブロックが配置されています。",
                    )
                )

            # 通常フルブロック高速スキップ（物理ルール・重力・葉・二体・自動接続すべて無し）
            sr_kind = rec.survival_rule.kind
            if (
                sr_kind == "none"
                and not rec.physics.gravity
                and not rec.physics.needs_persistent
                and rec.multi_cell is None
                and rec.physics.auto_state_kind == "none"
            ):
                continue

            eff = _effective_props(state, rec)

            # 1. 葉の persistent 検証（地形ノード由来の自然葉は除く）
            if (
                rec.physics.needs_persistent
                and attrs.operation != "terrain_decl"
                and eff.get("persistent", "false") != "true"
            ):
                violations.append(
                    CellViolation(
                        position=pos,
                        node_id=node_id,
                        violation_code="LEAF_NOT_PERSISTENT",
                        block_id=state.id,
                        block_state=state.to_string(),
                        reason=(
                            "建築ノード配置の葉ブロックが persistent=false のままです"
                            "（自然消滅します）。"
                        ),
                    )
                )

            # 2. 複数セル構造（ドア・ベッド・2段植物）の整合検証
            if rec.multi_cell is not None:
                mc_violation = self._check_multicell(pos, state, rec, eff, node_id, get_block)
                if mc_violation is not None:
                    violations.append(mc_violation)
                # ドア下段の前後遮蔽（通路干渉）チェック
                if (
                    rec.multi_cell.kind == "door"
                    and eff.get(rec.multi_cell.part_property, rec.multi_cell.base_value)
                    == rec.multi_cell.base_value
                ):
                    door_block = self._check_door_clearance(
                        pos, state, eff, get_block, get_attrs, get_rec
                    )
                    if door_block is not None:
                        violations.append(door_block)

            # 3. 重力落下検証
            if rec.physics.gravity or sr_kind == "gravity":
                sup_pos = pos + _DOWN_VEC
                if not self._is_gravity_supported(sup_pos, get_block, get_rec):
                    violations.append(
                        CellViolation(
                            position=pos,
                            node_id=node_id,
                            violation_code="GRAVITY_UNSUPPORTED",
                            block_id=state.id,
                            block_state=state.to_string(),
                            reason="重力ブロックの直下に支持ブロックがないため落下します。",
                            support_pos=sup_pos,
                            support_face="up",
                            required_support="non_replaceable",
                        )
                    )
                continue

            # 4. 面支持判定（solid_support / carpet_like / snow_layer / multiblock_partner下段）
            resolved_sr = _resolve_survival_rule(rec, eff)
            if resolved_sr.kind in ("solid_support", "carpet_like", "snow_layer"):
                target = _resolve_support_target(pos, resolved_sr.face, eff)
                if target is not None:
                    sup_pos, sup_face = target
                    if not self._check_face_support(
                        sup_pos, sup_face, resolved_sr.required_support, get_block, get_rec
                    ):
                        violations.append(
                            CellViolation(
                                position=pos,
                                node_id=node_id,
                                violation_code="UNSUPPORTED_BLOCK",
                                block_id=state.id,
                                block_state=state.to_string(),
                                reason=(
                                    f"支持面 ({resolved_sr.face} / 必要条件: "
                                    f"{resolved_sr.required_support}) が満たされていません。"
                                ),
                                support_pos=sup_pos,
                                support_face=sup_face,
                                required_support=resolved_sr.required_support,
                            )
                        )

            # 5. 隣接状態整合検証（lock_state 除外）
            if rec.physics.auto_state_kind in ("stairs", "fence", "pane", "wall") and not is_locked(
                pos, attrs
            ):
                adj_violation = self._check_adjacent_state(pos, state, rec, eff, node_id, get_block)
                if adj_violation is not None:
                    violations.append(adj_violation)

        # 6. 過密ベイ診断（CompiledScene が渡された場合）
        if compiled is not None:
            crowded_diags, crowded_viols = self._check_crowded_bays(
                compiled, volume, get_attrs
            )
            diagnostics.extend(crowded_diags)
            violations.extend(crowded_viols)

        # ViolationGroup 集約
        grouped: dict[tuple[str, str, str], list[CellViolation]] = defaultdict(list)
        for v in violations:
            grouped[(v.node_id, v.violation_code, v.block_id)].append(v)

        violation_groups: list[ViolationGroup] = []
        for key in sorted(grouped.keys()):
            node_id, code, block_id = key
            items = sorted(grouped[key], key=lambda item: _pos_sort_key(item.position))
            positions = tuple(item.position for item in items)
            samples = positions[:5]
            group_id = f"{node_id}::{code}::{block_id}"
            options: tuple[RepairOption, ...] = ()
            if generate_options:
                options = self._generate_options_for_group(
                    items=items,
                    get_block=get_block,
                    get_attrs=get_attrs,
                    get_rec=get_rec,
                    min_y=min_y if min_y is not None else 0,
                )
            violation_groups.append(
                ViolationGroup(
                    violation_group_id=group_id,
                    node_id=node_id,
                    violation_code=code,
                    block_id=block_id,
                    count=len(items),
                    positions=positions,
                    sample_positions=samples,
                    reason=items[0].reason,
                    options=options,
                )
            )

        # 通路干渉の診断通知を追加
        for grp in violation_groups:
            if grp.violation_code == "CIRCULATION_BLOCKED":
                diagnostics.append(
                    Diagnostic(
                        code="CIRCULATION_BLOCKED",
                        severity="warning",
                        path=grp.node_id,
                        node_id=grp.node_id,
                        message=f"通路干渉が {grp.count} セル検出されました ({grp.block_id})。",
                        details={
                            "violationGroupId": grp.violation_group_id,
                            "count": grp.count,
                            "samplePositions": [p.to_list() for p in grp.sample_positions],
                        },
                    )
                )

        # 未検証範囲の通知（融解・延焼・流体等は成立扱いしない）
        notices: list[UnverifiedScopeNotice] = []
        for cat in UNVERIFIED_DYNAMIC_CATEGORIES:
            cnt = unverified_counts.pop(cat, 0)
            b_ids = tuple(sorted(unverified_blocks.get(cat, ())))
            label = _UNVERIFIED_CATEGORY_LABELS[cat]
            if cnt > 0:
                msg = (
                    f"{label}（{cat}）は初期物理検証の対象外です。"
                    f"該当ブロック {cnt} セルは成立保証されません。"
                )
            else:
                msg = f"{label}（{cat}）は初期物理検証の対象外です（未検証範囲）。"
            notices.append(
                UnverifiedScopeNotice(category=cat, message=msg, block_ids=b_ids, count=cnt)
            )
        for cat in sorted(unverified_counts):
            cnt = unverified_counts[cat]
            if cnt <= 0:
                continue
            b_ids = tuple(sorted(unverified_blocks[cat]))
            label = _UNVERIFIED_CATEGORY_LABELS.get(cat, cat)
            notices.append(
                UnverifiedScopeNotice(
                    category=cat,
                    message=(
                        f"{label}（{cat}）は初期物理検証の完全保証対象外です"
                        f"（該当 {cnt} セル）。"
                    ),
                    block_ids=b_ids,
                    count=cnt,
                )
            )

        return PhysicsReport(
            policy=self.policy,
            minecraft_version=self.version,
            checked_cells=checked_cells,
            violation_count=len(violations),
            violation_groups=tuple(violation_groups),
            diagnostics=tuple(diagnostics),
            unverified_scope=tuple(notices),
        )

    # --- 個別検証ロジック -----------------------------------------------------

    def _is_gravity_supported(
        self,
        sup_pos: Vec3,
        get_block: Callable[[Vec3], BlockState | None],
        get_rec: Callable[[str], BlockRecord | None],
    ) -> bool:
        sup = get_block(sup_pos)
        if _is_air(sup):
            return False
        assert sup is not None
        sup_rec = get_rec(sup.id)
        if sup_rec is None:
            return True
        return not sup_rec.physics.replaceable

    def _check_face_support(
        self,
        sup_pos: Vec3,
        sup_face: str,
        required_support: str | None,
        get_block: Callable[[Vec3], BlockState | None],
        get_rec: Callable[[str], BlockRecord | None],
    ) -> bool:
        sup = get_block(sup_pos)
        if _is_air(sup):
            return False
        assert sup is not None
        sup_rec = get_rec(sup.id)
        if sup_rec is None:
            return False
        sup_eff = _effective_props(sup, sup_rec)
        flags = sup_rec.support_for_state(sup_eff, sup_face)

        if required_support == "full":
            return flags.full
        if required_support == "center":
            return flags.center
        if required_support == "rigid":
            return flags.rigid
        if required_support == "non_air_or_carpet_support":
            return flags.carpet_support
        if required_support == "non_replaceable":
            return not sup_rec.physics.replaceable
        return flags.full

    def _check_multicell(
        self,
        pos: Vec3,
        state: BlockState,
        rec: BlockRecord,
        eff: Mapping[str, str],
        node_id: str,
        get_block: Callable[[Vec3], BlockState | None],
    ) -> CellViolation | None:
        spec = rec.multi_cell
        assert spec is not None
        part = eff.get(spec.part_property, spec.base_value)
        offset = _multicell_offset(spec, eff)
        if offset is None:
            return None
        is_base = part == spec.base_value
        expected_part = spec.partner_value if is_base else spec.base_value
        partner_pos = pos + offset if is_base else pos - offset
        partner = get_block(partner_pos)

        if _is_air(partner) or partner is None or partner.id != state.id:
            return CellViolation(
                position=pos,
                node_id=node_id,
                violation_code="MULTICELL_INCOMPLETE",
                block_id=state.id,
                block_state=state.to_string(),
                reason=(
                    f"複数セル構造 ({spec.kind}) の対セル ({expected_part}) が "
                    f"{partner_pos.to_list()} に存在しません。"
                ),
                support_pos=partner_pos,
                required_support="partner_block",
                details={"partnerPos": partner_pos.to_list(), "expectedPart": expected_part},
            )

        partner_eff = _effective_props(partner, rec)
        if partner_eff.get(spec.part_property, spec.base_value) != expected_part:
            return CellViolation(
                position=pos,
                node_id=node_id,
                violation_code="MULTICELL_MISMATCH",
                block_id=state.id,
                block_state=state.to_string(),
                reason=(
                    f"複数セル構造 ({spec.kind}) の対セル {partner_pos.to_list()} の "
                    f"{spec.part_property} が {expected_part!r} ではありません。"
                ),
                support_pos=partner_pos,
                required_support="partner_block",
                details={"partnerPos": partner_pos.to_list(), "expectedPart": expected_part},
            )

        # 共有プロパティ（facing / hinge / open）の整合確認
        for shared_key in ("facing", "hinge", "open"):
            if shared_key in rec.default_properties and eff.get(shared_key) != partner_eff.get(
                shared_key
            ):
                return CellViolation(
                    position=pos,
                    node_id=node_id,
                    violation_code="MULTICELL_MISMATCH",
                    block_id=state.id,
                    block_state=state.to_string(),
                    reason=(
                        f"複数セル構造 ({spec.kind}) の対セルと"
                        f"プロパティ {shared_key!r} が不一致です。"
                    ),
                    support_pos=partner_pos,
                    required_support="partner_block",
                    details={"partnerPos": partner_pos.to_list(), "expectedPart": expected_part},
                )
        return None

    def _check_door_clearance(
        self,
        pos: Vec3,
        door_state: BlockState,
        door_eff: Mapping[str, str],
        get_block: Callable[[Vec3], BlockState | None],
        get_attrs: Callable[[Vec3], CellAttributes],
        get_rec: Callable[[str], BlockRecord | None],
    ) -> CellViolation | None:
        """ドア正面・背面の両側が遮蔽されていないか検査する。"""
        facing = door_eff.get("facing", "north")
        opp = _OPPOSITE.get(facing)
        if facing not in DIRECTIONS or opp is None:
            return None

        blocked_sides: list[tuple[Vec3, BlockState]] = []
        for direction in (facing, opp):
            front_low = pos + DIRECTIONS[direction]
            front_high = front_low + _UP_VEC
            st_low = get_block(front_low)
            st_high = get_block(front_high)
            low_blocked = (
                st_low is not None
                and not _is_passable_in_circulation(st_low, get_rec(st_low.id))
            )
            high_blocked = (
                st_high is not None
                and not _is_passable_in_circulation(st_high, get_rec(st_high.id))
            )
            if low_blocked and st_low is not None:
                blocked_sides.append((front_low, st_low))
            elif high_blocked and st_high is not None:
                blocked_sides.append((front_high, st_high))

        # 両側が塞がれている場合はドアが完全に通行不能
        if len(blocked_sides) == 2:
            blocker_pos, blocker_state = blocked_sides[0]
            blocker_attrs = get_attrs(blocker_pos)
            return CellViolation(
                position=blocker_pos,
                node_id=blocker_attrs.element or "<root>",
                violation_code="CIRCULATION_BLOCKED",
                block_id=blocker_state.id,
                block_state=blocker_state.to_string(),
                reason=(
                    f"ドア {pos.to_list()}（{door_state.id}）の前背面が両方とも遮蔽されており、"
                    "通行できません。"
                ),
                details={"doorPos": pos.to_list()},
            )
        return None

    def _check_adjacent_state(
        self,
        pos: Vec3,
        state: BlockState,
        rec: BlockRecord,
        eff: Mapping[str, str],
        node_id: str,
        get_block: Callable[[Vec3], BlockState | None],
    ) -> CellViolation | None:
        kind = rec.physics.auto_state_kind
        if kind == "stairs":
            expected_shape = self._linker._compute_stair_shape(pos, state, rec, get_block)
            if eff.get("shape", "straight") != expected_shape:
                expected_state = state.with_property("shape", expected_shape)
                return CellViolation(
                    position=pos,
                    node_id=node_id,
                    violation_code="ADJACENT_STATE_MISMATCH",
                    block_id=state.id,
                    block_state=state.to_string(),
                    reason=(
                        f"階段 shape が隣接配置と不整合です（現在: {eff.get('shape')!r}, "
                        f"期待: {expected_shape!r}）。"
                    ),
                    details={"expectedState": expected_state.to_string()},
                )
            return None

        if kind == "fence":
            expected = self._linker._compute_fence_connections(pos, rec, get_block)
        elif kind == "pane":
            expected = self._linker._compute_pane_connections(pos, get_block)
        elif kind == "wall":
            expected = self._linker._compute_wall_state(pos, get_block)
        else:
            return None

        mismatches = {k: v for k, v in expected.items() if eff.get(k) != v}
        if not mismatches:
            return None
        expected_state = _with_properties(state, expected)
        return CellViolation(
            position=pos,
            node_id=node_id,
            violation_code="ADJACENT_STATE_MISMATCH",
            block_id=state.id,
            block_state=state.to_string(),
            reason=f"隣接接続状態（{kind}）が不整合です: {mismatches}",
            details={"expectedState": expected_state.to_string(), "mismatches": mismatches},
        )

    def _check_crowded_bays(
        self,
        compiled: CompiledScene,
        volume: BlockVolume | RegionVolume,
        get_attrs: Callable[[Vec3], CellAttributes],
    ) -> tuple[list[Diagnostic], list[CellViolation]]:
        diagnostics: list[Diagnostic] = []
        violations: list[CellViolation] = []
        layouts = _collect_span_layouts(compiled.scene.nodes)
        for layout in layouts:
            nid = layout.meta.node_id
            # ベイ内要素のローカル軸占有幅が bay_width を超えているか、
            # または bay_width == 1 かつ separator_width == 0 で複数子操作が過密配置されているか検査
            lo: int | None = None
            hi: int | None = None
            for child in layout.bay:
                span = _node_local_axis_span(child, layout.axis)
                if span is None:
                    continue
                lo = span[0] if lo is None else min(lo, span[0])
                hi = span[1] if hi is None else max(hi, span[1])

            actual_span = (hi - lo + 1) if (lo is not None and hi is not None) else 0
            is_overflow = actual_span > layout.bay_width
            is_dense_single = (
                layout.bay_width <= 1
                and layout.separator_width == 0
                and len(layout.bay) >= 2
            )
            if not (is_overflow or is_dense_single):
                continue

            reason = (
                f"SpanLayout {nid!r} のベイ内要素幅 ({actual_span}) が "
                f"bayWidth ({layout.bay_width}) を超過しています。"
                if is_overflow
                else (
                    f"SpanLayout {nid!r} は bayWidth={layout.bay_width}, "
                    f"separatorWidth=0 に対して {len(layout.bay)} 要素が過密配置されています。"
                )
            )
            diagnostics.append(
                Diagnostic(
                    code="CROWDED_BAY",
                    severity="warning",
                    path=layout.meta.path,
                    node_id=nid,
                    message=reason,
                    details={
                        "bayWidth": layout.bay_width,
                        "separatorWidth": layout.separator_width,
                        "actualBaySpan": actual_span,
                        "bayChildCount": len(layout.bay),
                    },
                )
            )
            # 実体セルを代表として ViolationGroup 化（親モデルが縮小/除去を選択可能にする）
            node_box = compiled.node_bounds.get(nid)
            for pos, state in volume:
                if _is_air(state):
                    continue
                if node_box is not None and not node_box.contains(pos):
                    continue
                attrs = get_attrs(pos)
                if attrs.source is not None and (
                    attrs.element == nid or attrs.source.startswith(layout.meta.path)
                ):
                    violations.append(
                        CellViolation(
                            position=pos,
                            node_id=nid,
                            violation_code="CROWDED_BAY",
                            block_id=state.id,
                            block_state=state.to_string(),
                            reason=reason,
                        )
                    )
        return diagnostics, violations

    # --- 5 戦略修復候補 (a)〜(e) の生成と仮想成立検証 -------------------------

    def _generate_options_for_group(
        self,
        *,
        items: Sequence[CellViolation],
        get_block: Callable[[Vec3], BlockState | None],
        get_attrs: Callable[[Vec3], CellAttributes],
        get_rec: Callable[[str], BlockRecord | None],
        min_y: int,
    ) -> tuple[RepairOption, ...]:
        code = items[0].violation_code
        block_id = items[0].block_id
        rec = get_rec(block_id)
        options: list[RepairOption] = []

        # (a) omit: 全違反コード・全ポリシーで常に成立
        omit_ops = tuple(RepairCellOp(op="remove", position=v.position) for v in items)
        options.append(
            RepairOption(
                option_id="a:omit",
                code="a",
                strategy="omit",
                summary=f"該当セル {len(items)} 件（{block_id}）を配置しない（除去）。",
                affected_cells=len(omit_ops),
                operations=omit_ops,
            )
        )

        # 葉の persistent=false
        if code == "LEAF_NOT_PERSISTENT":
            persist_ops = tuple(
                RepairCellOp(
                    op="set",
                    position=v.position,
                    block_state=BlockState.parse(v.block_state)
                    .with_property("persistent", "true")
                    .to_string(),
                )
                for v in items
            )
            options.append(
                RepairOption(
                    option_id="d:substitute_self_supporting:persistent_true",
                    code="d",
                    strategy="substitute_self_supporting",
                    summary=f"{block_id} の {len(items)} セルへ persistent=true を設定する。",
                    affected_cells=len(persist_ops),
                    operations=persist_ops,
                )
            )
            return tuple(options)

        # 隣接状態不整合
        if code == "ADJACENT_STATE_MISMATCH":
            sync_ops: list[RepairCellOp] = []
            for v in items:
                exp = v.details.get("expectedState")
                if isinstance(exp, str):
                    sync_ops.append(
                        RepairCellOp(op="set", position=v.position, block_state=exp)
                    )
            if len(sync_ops) == len(items):
                options.append(
                    RepairOption(
                        option_id="d:substitute_self_supporting:sync_adjacent_state",
                        code="d",
                        strategy="substitute_self_supporting",
                        summary=(
                            f"隣接ブロックに合わせて {len(sync_ops)} セルの"
                            "接続状態を更新する。"
                        ),
                        affected_cells=len(sync_ops),
                        operations=tuple(sync_ops),
                    )
                )
            return tuple(options)

        # 複数セル欠損・不一致
        if code in ("MULTICELL_INCOMPLETE", "MULTICELL_MISMATCH") and rec is not None:
            mc_opt = self._try_option_complete_multicell(items, rec, get_block, get_attrs)
            if mc_opt is not None:
                options.append(mc_opt)
            return tuple(options)

        # 過密ベイ・通路干渉は除去 (a) を基本とする
        if code in ("CIRCULATION_BLOCKED", "CROWDED_BAY"):
            return tuple(options)

        # 支持不足 / 重力落下: (b) 補助支持 / (c) バリア / (d) 自立置換 / (e) 下構造延長
        if code in ("UNSUPPORTED_BLOCK", "GRAVITY_UNSUPPORTED"):
            opt_b = self._try_option_auxiliary(items, code, rec, get_block, get_attrs, get_rec)
            if opt_b is not None:
                options.append(opt_b)

            opt_c = self._try_option_barrier(items, code, get_block, get_attrs, get_rec)
            if opt_c is not None:
                options.append(opt_c)

            options.extend(
                self._try_options_substitute(items, rec, get_block, get_rec)
            )

            opt_e = self._try_option_extend_understructure(
                items, code, get_block, get_attrs, get_rec, min_y=min_y
            )
            if opt_e is not None:
                options.append(opt_e)

        return tuple(options)

    def _verify_virtual_support(
        self,
        items: Sequence[CellViolation],
        code: str,
        virtual_writes: Mapping[Vec3, BlockState],
        get_block: Callable[[Vec3], BlockState | None],
        get_rec: Callable[[str], BlockRecord | None],
    ) -> bool:
        """候補操作を仮想適用した状態で全違反セルが物理成立するか検証する（偽装候補禁止）。"""

        def virtual_get(pos: Vec3) -> BlockState | None:
            if pos in virtual_writes:
                return virtual_writes[pos]
            return get_block(pos)

        for v in items:
            if v.support_pos is None:
                return False
            if code == "GRAVITY_UNSUPPORTED":
                if not self._is_gravity_supported(v.support_pos, virtual_get, get_rec):
                    return False
            else:
                assert v.support_face is not None
                if not self._check_face_support(
                    v.support_pos, v.support_face, v.required_support, virtual_get, get_rec
                ):
                    return False
        # 追加した補助ブロック自身が新たな支持違反・重力違反を起こさないことも確認
        for pos, st in virtual_writes.items():
            w_rec = get_rec(st.id)
            if w_rec is None:
                return False
            if w_rec.physics.gravity:
                if not self._is_gravity_supported(pos + _DOWN_VEC, virtual_get, get_rec):
                    return False
            eff = _effective_props(st, w_rec)
            sr = _resolve_survival_rule(w_rec, eff)
            if sr.kind in ("solid_support", "carpet_like", "snow_layer"):
                target = _resolve_support_target(pos, sr.face, eff)
                if target is not None:
                    s_pos, s_face = target
                    if not self._check_face_support(
                        s_pos, s_face, sr.required_support, virtual_get, get_rec
                    ):
                        return False
        return True

    def _try_option_auxiliary(
        self,
        items: Sequence[CellViolation],
        code: str,
        rec: BlockRecord | None,
        get_block: Callable[[Vec3], BlockState | None],
        get_attrs: Callable[[Vec3], CellAttributes],
        get_rec: Callable[[str], BlockRecord | None],
    ) -> RepairOption | None:
        # 補助ブロック決定
        aux_id: str | None = None
        strategy: RepairStrategy = "support_with_auxiliary"
        if code == "GRAVITY_UNSUPPORTED":
            # survival_strict では重力ブロックへの糸支持はブロック更新耐性のため制限
            if self.policy == "survival_strict":
                return None
            aux_id = _TRIPWIRE_ID
            strategy = "support_with_tripwire"
        elif rec is not None and rec.survival_rule.kind == "carpet_like":
            aux_id = _TRIPWIRE_ID
            strategy = "support_with_tripwire"
        elif items[0].required_support == "center" and self._chain_id is not None:
            aux_id = self._chain_id
            strategy = "support_with_auxiliary"
        else:
            return None

        if aux_id not in self.block_index:
            return None
        aux_state = BlockState(aux_id)
        writes: dict[Vec3, BlockState] = {}
        for v in items:
            if v.support_pos is None:
                return None
            # 通路予約セルへは補助支持を挿入しない（ただし tripwire は歩行可能）
            sup_attrs = get_attrs(v.support_pos)
            if sup_attrs.reserved == "circulation" and aux_id != _TRIPWIRE_ID:
                return None
            cur = get_block(v.support_pos)
            if not _is_air(cur):
                assert cur is not None
                cur_rec = get_rec(cur.id)
                if cur_rec is None or not cur_rec.physics.replaceable:
                    return None
            writes[v.support_pos] = aux_state

        if not self._verify_virtual_support(items, code, writes, get_block, get_rec):
            return None

        ops = tuple(
            RepairCellOp(op="set", position=pos, block_state=aux_state.to_string())
            for pos in sorted(writes, key=_pos_sort_key)
        )
        opt_id = f"b:{strategy}"
        if aux_id == _TRIPWIRE_ID:
            summary = f"直下の空気セル {len(ops)} 箇所へ糸（{_TRIPWIRE_ID}）を挿入して支持する。"
        else:
            summary = f"隣接する空気セル {len(ops)} 箇所へ補助支持（{aux_id}）を挿入する。"
        return RepairOption(
            option_id=opt_id,
            code="b",
            strategy=strategy,
            summary=summary,
            affected_cells=len(ops),
            operations=ops,
            details={"auxiliaryBlock": aux_id},
        )

    def _try_option_barrier(
        self,
        items: Sequence[CellViolation],
        code: str,
        get_block: Callable[[Vec3], BlockState | None],
        get_attrs: Callable[[Vec3], CellAttributes],
        get_rec: Callable[[str], BlockRecord | None],
    ) -> RepairOption | None:
        # creative_display 以外では絶対にバリア候補を提示しない
        if self.policy != "creative_display":
            return None
        if _BARRIER_ID not in self.block_index:
            return None

        barrier_state = BlockState(_BARRIER_ID)
        writes: dict[Vec3, BlockState] = {}
        for v in items:
            if v.support_pos is None:
                return None
            if get_attrs(v.support_pos).reserved == "circulation":
                return None
            cur = get_block(v.support_pos)
            if not _is_air(cur):
                assert cur is not None
                cur_rec = get_rec(cur.id)
                if cur_rec is None or not cur_rec.physics.replaceable:
                    return None
            writes[v.support_pos] = barrier_state

        if not self._verify_virtual_support(items, code, writes, get_block, get_rec):
            return None

        ops = tuple(
            RepairCellOp(op="set", position=pos, block_state=barrier_state.to_string())
            for pos in sorted(writes, key=_pos_sort_key)
        )
        return RepairOption(
            option_id="c:support_with_barrier",
            code="c",
            strategy="support_with_barrier",
            summary=(
                f"隣接する空気セル {len(ops)} 箇所へ {_BARRIER_ID} を配置して支持する"
                "（creative_display 専用）。"
            ),
            affected_cells=len(ops),
            operations=ops,
            details={"auxiliaryBlock": _BARRIER_ID},
        )

    def _find_self_supporting_substitutes(
        self, rec: BlockRecord
    ) -> tuple[tuple[str, str], ...]:
        allow_fantasy = any(tag in FANTASY_TAGS for tag in rec.context_tags)
        cache_key = (rec.block_id, allow_fantasy)
        cached = self._substitution_cache.get(cache_key)
        if cached is not None:
            return cached

        target_color = rec.median_oklab.get("top") or rec.median_oklab.get("side")
        results: list[tuple[str, str]] = []
        seen_ids: set[str] = set()

        # 薄板系（carpet 等）は上付きハーフ・上付きトラップドア・フルブロックの順で近傍探索
        shape_groups: tuple[tuple[str, ...], ...] = (
            (("slab",), ("full",))
            if rec.survival_rule.kind in ("carpet_like", "snow_layer")
            else (("full",), ("slab",))
        )
        for shapes in shape_groups:
            query = SearchQuery(
                target_oklab=target_color,
                face="top" if rec.median_oklab.get("top") is not None else "side",
                shapes=shapes,
                require_self_supporting=True,
                allow_fantasy=allow_fantasy,
                exclude_tags=("TECHNICAL_INVISIBLE", "HAZARD_DYNAMIC"),
                limit=6,
            )
            for cand in self.block_index.search(query):
                if cand.block_id == rec.block_id or cand.block_id in seen_ids:
                    continue
                cand_rec = self.block_index.get(cand.block_id)
                if cand_rec is None or not cand_rec.is_self_supporting:
                    continue
                if cand.shape == "slab" and "type" in cand_rec.default_properties:
                    state_str = BlockState(cand.block_id, (("type", "top"),)).to_string()
                else:
                    state_str = cand.block_id
                seen_ids.add(cand.block_id)
                results.append((cand.block_id, state_str))
                break

        out = tuple(results)
        self._substitution_cache[cache_key] = out
        return out

    def _try_options_substitute(
        self,
        items: Sequence[CellViolation],
        rec: BlockRecord | None,
        get_block: Callable[[Vec3], BlockState | None],
        get_rec: Callable[[str], BlockRecord | None],
    ) -> list[RepairOption]:
        if rec is None:
            return []
        substitutes = self._find_self_supporting_substitutes(rec)
        options: list[RepairOption] = []
        for sub_id, sub_state_str in substitutes:
            sub_rec = get_rec(sub_id)
            if sub_rec is None or not sub_rec.is_self_supporting:
                continue
            ops = tuple(
                RepairCellOp(op="set", position=v.position, block_state=sub_state_str)
                for v in items
            )
            short_name = sub_id.split(":", 1)[-1]
            options.append(
                RepairOption(
                    option_id=f"d:substitute_self_supporting:{short_name}",
                    code="d",
                    strategy="substitute_self_supporting",
                    summary=(
                        f"{rec.block_id} の {len(ops)} セルを同系色の自立ブロック "
                        f"{sub_state_str} へ置換する。"
                    ),
                    affected_cells=len(ops),
                    operations=ops,
                    details={"replacementBlock": sub_state_str},
                )
            )
        return options

    def _try_option_extend_understructure(
        self,
        items: Sequence[CellViolation],
        code: str,
        get_block: Callable[[Vec3], BlockState | None],
        get_attrs: Callable[[Vec3], CellAttributes],
        get_rec: Callable[[str], BlockRecord | None],
        *,
        min_y: int,
    ) -> RepairOption | None:
        writes: dict[Vec3, BlockState] = {}
        fallback_state = BlockState(_DEFAULT_UNDERSTRUCTURE_ID)

        for v in items:
            if v.support_pos is None:
                return None
            # 支持先から下方向へ支持元（自立フルブロックまたは下限 Y）を探索
            column: list[Vec3] = []
            anchor_state: BlockState | None = None
            cur_pos = v.support_pos
            for _ in range(self.max_extend_depth):
                if get_attrs(cur_pos).reserved == "circulation":
                    return None
                existing = get_block(cur_pos)
                if not _is_air(existing):
                    assert existing is not None
                    e_rec = get_rec(existing.id)
                    if (
                        e_rec is not None
                        and e_rec.is_self_supporting
                        and e_rec.support_for_state(_effective_props(existing, e_rec), "up").full
                    ):
                        anchor_state = BlockState(existing.id)
                        break
                    if e_rec is None or not e_rec.physics.replaceable:
                        return None
                column.append(cur_pos)
                if cur_pos.y <= min_y:
                    # 地面下限に到達：既定の構造ブロックで接地させる
                    anchor_state = fallback_state
                    break
                cur_pos = cur_pos + _DOWN_VEC

            if anchor_state is None or not column:
                return None
            # 支持ブロック自体は自己支持・上面 full であることを確認
            a_rec = get_rec(anchor_state.id)
            if a_rec is None or not a_rec.is_self_supporting:
                anchor_state = fallback_state
            for c_pos in column:
                writes.setdefault(c_pos, anchor_state)

        if not writes:
            return None
        if not self._verify_virtual_support(items, code, writes, get_block, get_rec):
            return None

        ops = tuple(
            RepairCellOp(op="set", position=pos, block_state=writes[pos].to_string())
            for pos in sorted(writes, key=_pos_sort_key)
        )
        return RepairOption(
            option_id="e:extend_understructure",
            code="e",
            strategy="extend_understructure",
            summary=f"下構造を支持可能ブロックで {len(ops)} セル延長して支持面を補完する。",
            affected_cells=len(ops),
            operations=ops,
            details={"extendedCells": len(ops)},
        )

    def _try_option_complete_multicell(
        self,
        items: Sequence[CellViolation],
        rec: BlockRecord,
        get_block: Callable[[Vec3], BlockState | None],
        get_attrs: Callable[[Vec3], CellAttributes],
    ) -> RepairOption | None:
        spec = rec.multi_cell
        if spec is None:
            return None
        writes: dict[Vec3, BlockState] = {}
        for v in items:
            cur_state = BlockState.parse(v.block_state)
            eff = _effective_props(cur_state, rec)
            part = eff.get(spec.part_property, spec.base_value)
            offset = _multicell_offset(spec, eff)
            if offset is None:
                return None
            is_base = part == spec.base_value
            target_part = spec.partner_value if is_base else spec.base_value
            partner_pos = v.position + offset if is_base else v.position - offset
            if get_attrs(partner_pos).reserved == "circulation" and spec.kind != "door":
                return None
            existing = get_block(partner_pos)
            if not _is_air(existing):
                assert existing is not None
                if existing.id != cur_state.id:
                    return None
            writes[partner_pos] = _build_partner_state(cur_state, rec, target_part)

        if not writes:
            return None
        ops = tuple(
            RepairCellOp(op="set", position=pos, block_state=writes[pos].to_string())
            for pos in sorted(writes, key=_pos_sort_key)
        )
        return RepairOption(
            option_id="e:extend_understructure",
            code="e",
            strategy="extend_understructure",
            summary=(
                f"複数セル構造（{spec.kind}）の欠損・不整合対セル "
                f"{len(ops)} 箇所を補完・整合する。"
            ),
            affected_cells=len(ops),
            operations=ops,
            details={"multiCellKind": spec.kind},
        )


def verify_physics(
    volume: BlockVolume | RegionVolume,
    *,
    version: str = DEFAULT_MINECRAFT_VERSION,
    policy: PhysicsPolicy = DEFAULT_PHYSICS_POLICY,
    block_index: BlockIndex | None = None,
    compiled: CompiledScene | None = None,
    halo_source: BlockVolume | RegionVolume | None = None,
    locked_positions: Collection[Vec3] | None = None,
    locked_node_ids: Collection[str] | None = None,
    generate_options: bool = True,
    max_extend_depth: int = 12,
) -> PhysicsReport:
    """``PhysicsVerifier`` の簡易エントリポイント。"""
    verifier = PhysicsVerifier(
        version=version,
        policy=policy,
        block_index=block_index,
        max_extend_depth=max_extend_depth,
    )
    return verifier.verify(
        volume,
        compiled=compiled,
        halo_source=halo_source,
        locked_positions=locked_positions,
        locked_node_ids=locked_node_ids,
        generate_options=generate_options,
    )
