"""halo 参照付き AutoStateLinker（階段・柵/塀/ガラス板・葉・二体ブロック自動結合）。

Layer 1（buildspec / planning / materialize / pipeline 等）へ依存せず、
Layer 0（volume / model / operations.transform）および v2 BlockIndex へ直接接続する。
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from mcblueprint.errors import BlueprintError
from mcblueprint.model.block import BlockState
from mcblueprint.model.vec import AABB, Vec3
from mcblueprint.operations.transform import DIRECTIONS, HORIZONTAL
from mcblueprint.v2.block_index import (
    DEFAULT_MINECRAFT_VERSION,
    BlockIndex,
    BlockRecord,
    MultiCellSpec,
    load_block_index,
)
from mcblueprint.volume import EMPTY_ATTRIBUTES, BlockVolume, CellAttributes, RegionVolume

if TYPE_CHECKING:
    from mcblueprint.v2.compiler import CompiledScene

DEFAULT_HALO_MARGIN = 2

_AIR_IDS = frozenset({"minecraft:air", "minecraft:cave_air", "minecraft:void_air"})
_CONNECTION_EXCEPTION_IDS = frozenset(
    {
        "minecraft:barrier",
        "minecraft:carved_pumpkin",
        "minecraft:jack_o_lantern",
        "minecraft:melon",
        "minecraft:pumpkin",
    }
)
_NETHER_BRICK_FENCE_ID = "minecraft:nether_brick_fence"

_OPPOSITE: dict[str, str] = {
    "north": "south",
    "south": "north",
    "east": "west",
    "west": "east",
    "up": "down",
    "down": "up",
}
_CW: dict[str, str] = {
    "north": "east",
    "east": "south",
    "south": "west",
    "west": "north",
}
_CCW: dict[str, str] = {
    "north": "west",
    "west": "south",
    "south": "east",
    "east": "north",
}
_UP_VEC = Vec3(0, 1, 0)
_DOWN_VEC = Vec3(0, -1, 0)


@dataclass(frozen=True, slots=True)
class AutoStateResult:
    """AutoStateLinker 適用結果のサマリ。"""

    applied_count: int = 0
    modified_cells: int = 0
    completed_partners: int = 0
    skipped_locked: int = 0
    stairs_updated: int = 0
    connections_updated: int = 0
    leaves_updated: int = 0
    multicell_updated: int = 0


def expand_region_with_halo(region: AABB, margin: int = DEFAULT_HALO_MARGIN) -> AABB:
    """指定領域を全 6 方向に ``margin`` セル拡張した halo 領域を返す。"""
    if margin < 1:
        raise BlueprintError(f"halo margin は 1 以上である必要があります: {margin}")
    delta = Vec3(margin, margin, margin)
    return AABB(region.min - delta, region.max + delta)


def _is_air(state: BlockState | None) -> bool:
    return state is None or state.id in _AIR_IDS


def _effective_props(state: BlockState, record: BlockRecord) -> dict[str, str]:
    if not state.properties:
        return dict(record.default_properties)
    props = dict(record.default_properties)
    props.update(state.properties)
    return props


def _with_properties(state: BlockState, updates: Mapping[str, str]) -> BlockState:
    props = dict(state.properties)
    props.update(updates)
    return BlockState(state.id, tuple(sorted(props.items())))


def _is_connection_exception(record: BlockRecord) -> bool:
    if record.physics.needs_persistent:
        return True
    if record.block_id in _CONNECTION_EXCEPTION_IDS:
        return True
    return record.block_id.endswith("shulker_box")


def _is_fence_gate_perpendicular(
    neighbor: BlockState, neighbor_rec: BlockRecord, direction: str
) -> bool:
    if neighbor_rec.shape != "fence_gate":
        return False
    gate_facing = _effective_props(neighbor, neighbor_rec).get("facing", "north")
    if direction in ("north", "south"):
        return gate_facing in ("east", "west")
    return gate_facing in ("north", "south")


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


class AutoStateLinker:
    """隣接セル（halo 込み）から Minecraft Java 標準のブロック状態を決定論的に補完する。"""

    def __init__(
        self,
        version: str = DEFAULT_MINECRAFT_VERSION,
        *,
        block_index: BlockIndex | None = None,
        halo_margin: int = DEFAULT_HALO_MARGIN,
    ) -> None:
        if halo_margin < 1:
            raise BlueprintError(f"halo_margin は 1 以上である必要があります: {halo_margin}")
        self.version = version
        self.block_index = block_index if block_index is not None else load_block_index(version)
        self.halo_margin = halo_margin

    # --- 公開 API -------------------------------------------------------------

    def apply(
        self,
        volume: BlockVolume | RegionVolume,
        *,
        halo_source: BlockVolume | RegionVolume | None = None,
        locked_positions: Collection[Vec3] | None = None,
        locked_node_ids: Collection[str] | None = None,
        target_bounds: AABB | None = None,
    ) -> AutoStateResult:
        """``BlockVolume`` または ``RegionVolume`` へ Auto-State を適用する。"""
        if isinstance(volume, RegionVolume):
            if halo_source is None:
                raise BlueprintError(
                    "RegionVolume への Auto-State 適用には halo_source の指定が必要です"
                )
            return self.link_region_volume(
                volume,
                halo_source=halo_source,
                locked_positions=locked_positions,
                locked_node_ids=locked_node_ids,
            )
        return self.link_block_volume(
            volume,
            locked_positions=locked_positions,
            locked_node_ids=locked_node_ids,
            target_bounds=target_bounds,
        )

    def link_block_volume(
        self,
        volume: BlockVolume,
        *,
        locked_positions: Collection[Vec3] | None = None,
        locked_node_ids: Collection[str] | None = None,
        target_bounds: AABB | None = None,
    ) -> AutoStateResult:
        """非分割の ``BlockVolume`` 全体へ Auto-State を適用する。"""
        snapshot = dict(volume)
        attrs_snapshot = {pos: volume.attributes(pos) for pos in snapshot}
        effective_bounds = target_bounds
        if effective_bounds is None and volume._write_bounds is not None:
            effective_bounds = volume._write_bounds

        return self._run_passes(
            target=volume,
            get0=snapshot.get,
            attrs0=lambda p: attrs_snapshot.get(p, EMPTY_ATTRIBUTES),
            core_box=effective_bounds,
            initial_positions=tuple(snapshot.keys()),
            halo_positions=tuple(snapshot.keys()),
            locked_positions=frozenset(locked_positions) if locked_positions else frozenset(),
            locked_node_ids=frozenset(locked_node_ids) if locked_node_ids else frozenset(),
        )

    def link_region_volume(
        self,
        target: RegionVolume,
        *,
        halo_source: BlockVolume | RegionVolume,
        locked_positions: Collection[Vec3] | None = None,
        locked_node_ids: Collection[str] | None = None,
    ) -> AutoStateResult:
        """``RegionVolume`` に対し ``halo_source`` を参照して境界一致を保ちつつ適用する。"""
        core_box = target.region
        required_halo = expand_region_with_halo(core_box, self.halo_margin)
        if isinstance(halo_source, RegionVolume) and (
            not halo_source.region.contains(required_halo.min)
            or not halo_source.region.contains(required_halo.max)
        ):
            raise BlueprintError(
                f"halo_source の範囲 {halo_source.region} が必要な halo 範囲 "
                f"{required_halo} を満たしていません"
            )

        pass2_box = expand_region_with_halo(core_box, 1)
        halo_positions: list[Vec3] = []
        pass2_positions: list[Vec3] = []
        for pos, _ in halo_source:
            if required_halo.contains(pos):
                halo_positions.append(pos)
                if pass2_box.contains(pos):
                    pass2_positions.append(pos)

        return self._run_passes(
            target=target,
            get0=halo_source.get,
            attrs0=halo_source.attributes,
            core_box=core_box,
            initial_positions=tuple(pass2_positions),
            halo_positions=tuple(halo_positions),
            locked_positions=frozenset(locked_positions) if locked_positions else frozenset(),
            locked_node_ids=frozenset(locked_node_ids) if locked_node_ids else frozenset(),
        )

    def link_compiled_region(
        self,
        compiled: CompiledScene,
        target: RegionVolume,
        *,
        locked_positions: Collection[Vec3] | None = None,
    ) -> AutoStateResult:
        """``CompiledScene`` から halo 付き参照領域を展開して ``target`` へ適用する。"""
        halo_box = expand_region_with_halo(target.region, self.halo_margin)
        halo_vol = RegionVolume(halo_box)
        compiled.execute(halo_vol)
        return self.link_region_volume(
            target,
            halo_source=halo_vol,
            locked_positions=locked_positions,
            locked_node_ids=compiled.locked_node_ids,
        )

    # --- 3 パス決定論的解決 ---------------------------------------------------

    def _run_passes(
        self,
        *,
        target: BlockVolume | RegionVolume,
        get0: Callable[[Vec3], BlockState | None],
        attrs0: Callable[[Vec3], CellAttributes],
        core_box: AABB | None,
        initial_positions: tuple[Vec3, ...],
        halo_positions: tuple[Vec3, ...],
        locked_positions: frozenset[Vec3],
        locked_node_ids: frozenset[str],
    ) -> AutoStateResult:
        def in_core(pos: Vec3) -> bool:
            return core_box is None or core_box.contains(pos)

        def is_locked(pos: Vec3) -> bool:
            if pos in locked_positions:
                return True
            if locked_node_ids:
                elem = attrs0(pos).element
                if elem is not None and elem in locked_node_ids:
                    return True
            return False

        pass1_scope = expand_region_with_halo(core_box, 1) if core_box is not None else None

        # --- Pass 1: 二体ブロック（ドア・ベッド・2段植物）の対セル補完・整合 ---
        stage1: dict[Vec3, BlockState] = {}
        stage1_attr_origin: dict[Vec3, Vec3] = {}
        locked_skipped_cells: set[Vec3] = set()

        candidate_partner_cells: set[Vec3] = set()
        for pos in halo_positions:
            st = get0(pos)
            if _is_air(st):
                continue
            assert st is not None
            rec = self.block_index.get(st.id)
            if rec is None or rec.multi_cell is None:
                continue
            spec = rec.multi_cell
            eff = _effective_props(st, rec)
            part = eff.get(spec.part_property, spec.base_value)
            offset = _multicell_offset(spec, eff)
            if offset is not None:
                partner_pos = pos + offset if part == spec.base_value else pos - offset
                if pass1_scope is None or pass1_scope.contains(partner_pos):
                    candidate_partner_cells.add(partner_pos)

        pass1_positions = set(initial_positions) | candidate_partner_cells
        for pos in pass1_positions:
            cur = get0(pos)
            if is_locked(pos):
                if in_core(pos) and not _is_air(cur):
                    assert cur is not None
                    rec = self.block_index.get(cur.id)
                    if rec is not None and rec.multi_cell is not None:
                        locked_skipped_cells.add(pos)
                continue

            if not _is_air(cur):
                assert cur is not None
                rec = self.block_index.get(cur.id)
                if rec is None or rec.multi_cell is None:
                    continue
                resolved = self._resolve_existing_multicell(pos, cur, rec, get0)
                if resolved != cur:
                    stage1[pos] = resolved
            else:
                completed = self._resolve_missing_multicell_partner(pos, get0)
                if completed is not None:
                    partner_state, origin_pos = completed
                    stage1[pos] = partner_state
                    stage1_attr_origin[pos] = origin_pos

        def get1(pos: Vec3) -> BlockState | None:
            if pos in stage1:
                return stage1[pos]
            return get0(pos)

        # --- Pass 2: 階段 shape および 葉 persistent=true ---
        stage2: dict[Vec3, BlockState] = {}
        pass2_candidates = set(initial_positions) | set(stage1.keys())
        for pos in pass2_candidates:
            cur = get1(pos)
            if _is_air(cur):
                continue
            assert cur is not None
            rec = self.block_index.get(cur.id)
            if rec is None:
                continue

            kind = rec.physics.auto_state_kind
            if kind == "stairs":
                if is_locked(pos):
                    if in_core(pos):
                        locked_skipped_cells.add(pos)
                    continue
                shape = self._compute_stair_shape(pos, cur, rec, get1)
                new_state = cur.with_property("shape", shape)
                if new_state != cur:
                    stage2[pos] = new_state
            elif rec.physics.needs_persistent:
                if is_locked(pos):
                    if in_core(pos):
                        locked_skipped_cells.add(pos)
                    continue
                new_state = cur.with_property("persistent", "true")
                if new_state != cur:
                    stage2[pos] = new_state

        def get2(pos: Vec3) -> BlockState | None:
            if pos in stage2:
                return stage2[pos]
            return get1(pos)

        # --- Pass 3: 柵・塀・ガラス板・鉄格子の 4 方向接続（＋塀の low/tall/up） ---
        stage3: dict[Vec3, BlockState] = {}
        core_candidates = {pos for pos in pass2_candidates if in_core(pos)}
        for pos in core_candidates:
            cur = get2(pos)
            if _is_air(cur):
                continue
            assert cur is not None
            rec = self.block_index.get(cur.id)
            if rec is None:
                continue

            kind = rec.physics.auto_state_kind
            if kind not in ("fence", "pane", "wall"):
                continue
            if is_locked(pos):
                locked_skipped_cells.add(pos)
                continue

            if kind == "fence":
                updates = self._compute_fence_connections(pos, rec, get2)
            elif kind == "pane":
                updates = self._compute_pane_connections(pos, get2)
            else:
                updates = self._compute_wall_state(pos, get2)
            new_state = _with_properties(cur, updates)
            if new_state != cur:
                stage3[pos] = new_state

        # --- 確定結果の書き戻しと統計集計 ---
        written_positions = {
            pos for pos in (set(stage1) | set(stage2) | set(stage3)) if in_core(pos)
        }
        modified_cells = 0
        completed_partners = 0
        stairs_updated = 0
        connections_updated = 0
        leaves_updated = 0
        multicell_updated = 0

        for pos in written_positions:
            orig = get0(pos)
            final = stage3.get(pos, stage2.get(pos, stage1.get(pos)))
            if final is None or final == orig:
                continue

            if _is_air(orig):
                origin_pos = stage1_attr_origin[pos]
                origin_attrs = attrs0(origin_pos)
                existing_attrs = target.attributes(pos)
                if (
                    existing_attrs.reserved is not None
                    and existing_attrs.owner != origin_attrs.owner
                ):
                    continue
                new_attrs = CellAttributes(
                    role=origin_attrs.role,
                    element=origin_attrs.element,
                    face=origin_attrs.face,
                    reserved=existing_attrs.reserved or origin_attrs.reserved,
                    owner=existing_attrs.owner or origin_attrs.owner,
                    source=origin_attrs.source,
                    operation="auto_state",
                )
                target.set(pos, final, new_attrs)
                completed_partners += 1
                multicell_updated += 1
                continue

            assert orig is not None
            rec = self.block_index.get(final.id)
            effective_changed = (
                rec is None
                or _effective_props(orig, rec) != _effective_props(final, rec)
            )
            target.set(pos, final, target.attributes(pos))
            if effective_changed:
                modified_cells += 1
                if rec is not None:
                    kind = rec.physics.auto_state_kind
                    if rec.multi_cell is not None:
                        multicell_updated += 1
                    elif kind == "stairs":
                        stairs_updated += 1
                    elif rec.physics.needs_persistent:
                        leaves_updated += 1
                    elif kind in ("fence", "pane", "wall"):
                        connections_updated += 1

        return AutoStateResult(
            applied_count=modified_cells + completed_partners,
            modified_cells=modified_cells,
            completed_partners=completed_partners,
            skipped_locked=len(locked_skipped_cells),
            stairs_updated=stairs_updated,
            connections_updated=connections_updated,
            leaves_updated=leaves_updated,
            multicell_updated=multicell_updated,
        )

    # --- 個別ブロック規則 -----------------------------------------------------

    def _resolve_existing_multicell(
        self,
        pos: Vec3,
        state: BlockState,
        rec: BlockRecord,
        get_block: Callable[[Vec3], BlockState | None],
    ) -> BlockState:
        spec = rec.multi_cell
        assert spec is not None
        eff = _effective_props(state, rec)
        part = eff.get(spec.part_property, spec.base_value)

        if part == spec.base_value:
            return state.with_property(spec.part_property, spec.base_value)

        # partner 側（upper / head）は対応する base 側（lower / foot）へ属性を揃える
        if spec.offset is not None:
            base_pos = pos - Vec3(spec.offset[0], spec.offset[1], spec.offset[2])
            base_state = get_block(base_pos)
            if base_state is not None and base_state.id == state.id:
                base_eff = _effective_props(base_state, rec)
                if base_eff.get(spec.part_property, spec.base_value) == spec.base_value:
                    return _build_partner_state(base_state, rec, spec.partner_value)
            return state.with_property(spec.part_property, spec.partner_value)

        if spec.offset_from_facing:
            # ベッド head は隣接 4 方向の foot で自分を向いているものを優先参照する
            for direction in HORIZONTAL:
                base_pos = pos - DIRECTIONS[direction]
                base_state = get_block(base_pos)
                if base_state is None or base_state.id != state.id:
                    continue
                base_eff = _effective_props(base_state, rec)
                if (
                    base_eff.get(spec.part_property, spec.base_value) == spec.base_value
                    and base_eff.get("facing", "north") == direction
                ):
                    return _build_partner_state(base_state, rec, spec.partner_value)
            return state.with_property(spec.part_property, spec.partner_value)

        return state

    def _resolve_missing_multicell_partner(
        self,
        pos: Vec3,
        get_block: Callable[[Vec3], BlockState | None],
    ) -> tuple[BlockState, Vec3] | None:
        # 1. 下に lower（door / tall_plant）がある → 自身を upper として補完
        below_pos = pos + _DOWN_VEC
        below = get_block(below_pos)
        if below is not None:
            rec = self.block_index.get(below.id)
            if (
                rec is not None
                and rec.multi_cell is not None
                and rec.multi_cell.offset == (0, 1, 0)
            ):
                spec = rec.multi_cell
                eff = _effective_props(below, rec)
                if eff.get(spec.part_property, spec.base_value) == spec.base_value:
                    return _build_partner_state(below, rec, spec.partner_value), below_pos

        # 2. 上に upper（door / tall_plant）がある → 自身を lower として補完
        above_pos = pos + _UP_VEC
        above = get_block(above_pos)
        if above is not None:
            rec = self.block_index.get(above.id)
            if (
                rec is not None
                and rec.multi_cell is not None
                and rec.multi_cell.offset == (0, 1, 0)
            ):
                spec = rec.multi_cell
                eff = _effective_props(above, rec)
                if eff.get(spec.part_property, spec.base_value) == spec.partner_value:
                    return _build_partner_state(above, rec, spec.base_value), above_pos

        # 3. 水平方向に foot（bed）があり facing が自身を向いている → 自身を head として補完
        for direction in HORIZONTAL:
            neighbor_pos = pos - DIRECTIONS[direction]
            neighbor = get_block(neighbor_pos)
            if neighbor is None:
                continue
            rec = self.block_index.get(neighbor.id)
            if rec is None or rec.multi_cell is None or not rec.multi_cell.offset_from_facing:
                continue
            spec = rec.multi_cell
            eff = _effective_props(neighbor, rec)
            if (
                eff.get(spec.part_property, spec.base_value) == spec.base_value
                and eff.get("facing", "north") == direction
            ):
                return _build_partner_state(neighbor, rec, spec.partner_value), neighbor_pos

        # 4. 水平方向に head（bed）があり逆向きが自身を指している → 自身を foot として補完
        #    ただしその head がすでに別の foot から指されている場合は孤立 head ではないため除外
        for direction in HORIZONTAL:
            neighbor_pos = pos + DIRECTIONS[direction]
            neighbor = get_block(neighbor_pos)
            if neighbor is None:
                continue
            rec = self.block_index.get(neighbor.id)
            if rec is None or rec.multi_cell is None or not rec.multi_cell.offset_from_facing:
                continue
            spec = rec.multi_cell
            eff = _effective_props(neighbor, rec)
            if (
                eff.get(spec.part_property, spec.base_value) == spec.partner_value
                and eff.get("facing", "north") == direction
                and not self._has_adjacent_bed_foot(neighbor_pos, neighbor.id, rec, get_block)
            ):
                return _build_partner_state(neighbor, rec, spec.base_value), neighbor_pos

        return None

    def _has_adjacent_bed_foot(
        self,
        head_pos: Vec3,
        block_id: str,
        rec: BlockRecord,
        get_block: Callable[[Vec3], BlockState | None],
    ) -> bool:
        spec = rec.multi_cell
        if spec is None:
            return False
        for direction in HORIZONTAL:
            foot_pos = head_pos - DIRECTIONS[direction]
            foot = get_block(foot_pos)
            if foot is None or foot.id != block_id:
                continue
            foot_eff = _effective_props(foot, rec)
            if (
                foot_eff.get(spec.part_property, spec.base_value) == spec.base_value
                and foot_eff.get("facing", "north") == direction
            ):
                return True
        return False

    def _is_different_stairs(
        self,
        neighbor: BlockState | None,
        my_facing: str,
        my_half: str,
    ) -> bool:
        if _is_air(neighbor):
            return True
        assert neighbor is not None
        rec = self.block_index.get(neighbor.id)
        if rec is None or rec.physics.auto_state_kind != "stairs":
            return True
        eff = _effective_props(neighbor, rec)
        return eff.get("facing", "north") != my_facing or eff.get("half", "bottom") != my_half

    def _compute_stair_shape(
        self,
        pos: Vec3,
        state: BlockState,
        rec: BlockRecord,
        get_block: Callable[[Vec3], BlockState | None],
    ) -> str:
        eff = _effective_props(state, rec)
        facing = eff.get("facing", "north")
        half = eff.get("half", "bottom")
        if facing not in _CW:
            return "straight"

        # 1. 前方（facing 方向）の階段を確認 → outer_left / outer_right
        front = get_block(pos + DIRECTIONS[facing])
        if front is not None:
            front_rec = self.block_index.get(front.id)
            if front_rec is not None and front_rec.physics.auto_state_kind == "stairs":
                front_eff = _effective_props(front, front_rec)
                front_facing = front_eff.get("facing", "north")
                if (
                    front_eff.get("half", "bottom") == half
                    and front_facing in (_CCW[facing], _CW[facing])
                    and self._is_different_stairs(
                        get_block(pos + DIRECTIONS[_OPPOSITE[front_facing]]), facing, half
                    )
                ):
                    return "outer_left" if front_facing == _CCW[facing] else "outer_right"

        # 2. 後方（opposite(facing) 方向）の階段を確認 → inner_left / inner_right
        back = get_block(pos + DIRECTIONS[_OPPOSITE[facing]])
        if back is not None:
            back_rec = self.block_index.get(back.id)
            if back_rec is not None and back_rec.physics.auto_state_kind == "stairs":
                back_eff = _effective_props(back, back_rec)
                back_facing = back_eff.get("facing", "north")
                if (
                    back_eff.get("half", "bottom") == half
                    and back_facing in (_CCW[facing], _CW[facing])
                    and self._is_different_stairs(
                        get_block(pos + DIRECTIONS[back_facing]), facing, half
                    )
                ):
                    return "inner_left" if back_facing == _CCW[facing] else "inner_right"

        return "straight"

    def _side_is_full_for_connection(
        self, neighbor: BlockState, neighbor_rec: BlockRecord, direction: str
    ) -> bool:
        if _is_connection_exception(neighbor_rec):
            return False
        eff = _effective_props(neighbor, neighbor_rec)
        return neighbor_rec.support_for_state(eff, _OPPOSITE[direction]).full

    def _compute_fence_connections(
        self,
        pos: Vec3,
        rec: BlockRecord,
        get_block: Callable[[Vec3], BlockState | None],
    ) -> dict[str, str]:
        is_nether = rec.block_id == _NETHER_BRICK_FENCE_ID
        result: dict[str, str] = {}
        for direction in HORIZONTAL:
            neighbor = get_block(pos + DIRECTIONS[direction])
            connected = False
            if not _is_air(neighbor):
                assert neighbor is not None
                nrec = self.block_index.get(neighbor.id)
                if nrec is not None:
                    if nrec.physics.auto_state_kind == "fence":
                        connected = (nrec.block_id == _NETHER_BRICK_FENCE_ID) == is_nether
                    elif _is_fence_gate_perpendicular(neighbor, nrec, direction):
                        connected = True
                    elif self._side_is_full_for_connection(neighbor, nrec, direction):
                        connected = True
            result[direction] = "true" if connected else "false"
        return result

    def _compute_pane_connections(
        self,
        pos: Vec3,
        get_block: Callable[[Vec3], BlockState | None],
    ) -> dict[str, str]:
        result: dict[str, str] = {}
        for direction in HORIZONTAL:
            neighbor = get_block(pos + DIRECTIONS[direction])
            connected = False
            if not _is_air(neighbor):
                assert neighbor is not None
                nrec = self.block_index.get(neighbor.id)
                if nrec is not None:
                    if nrec.physics.auto_state_kind in ("pane", "wall"):
                        connected = True
                    elif self._side_is_full_for_connection(neighbor, nrec, direction):
                        connected = True
            result[direction] = "true" if connected else "false"
        return result

    def _wall_horizontal_links(
        self,
        pos: Vec3,
        get_block: Callable[[Vec3], BlockState | None],
    ) -> dict[str, bool]:
        links: dict[str, bool] = {}
        for direction in HORIZONTAL:
            neighbor = get_block(pos + DIRECTIONS[direction])
            connected = False
            if not _is_air(neighbor):
                assert neighbor is not None
                nrec = self.block_index.get(neighbor.id)
                if nrec is not None:
                    if nrec.physics.auto_state_kind in ("wall", "pane"):
                        connected = True
                    elif _is_fence_gate_perpendicular(neighbor, nrec, direction):
                        connected = True
                    elif self._side_is_full_for_connection(neighbor, nrec, direction):
                        connected = True
            links[direction] = connected
        return links

    def _compute_wall_state(
        self,
        pos: Vec3,
        get_block: Callable[[Vec3], BlockState | None],
    ) -> dict[str, str]:
        links = self._wall_horizontal_links(pos, get_block)
        above_pos = pos + _UP_VEC
        above = get_block(above_pos)
        above_rec = None if _is_air(above) else self.block_index.get(above.id)  # type: ignore[union-attr]

        above_is_wall = above_rec is not None and above_rec.physics.auto_state_kind == "wall"
        above_wall_links = (
            self._wall_horizontal_links(above_pos, get_block) if above_is_wall else None
        )
        above_down_support = (
            above_rec.support_for_state(_effective_props(above, above_rec), "down")  # type: ignore[arg-type]
            if above_rec is not None
            else None
        )

        updates: dict[str, str] = {}
        for direction in HORIZONTAL:
            if not links[direction]:
                updates[direction] = "none"
            elif above_wall_links is not None:
                updates[direction] = "tall" if above_wall_links[direction] else "low"
            elif above_down_support is not None and above_down_support.full:
                updates[direction] = "tall"
            else:
                updates[direction] = "low"

        n, e, s, w = links["north"], links["east"], links["south"], links["west"]
        is_straight = (n and s and not e and not w) or (e and w and not n and not s)
        if not is_straight:
            raise_post = True
        elif above_wall_links is not None:
            an, ae, as_, aw = (
                above_wall_links["north"],
                above_wall_links["east"],
                above_wall_links["south"],
                above_wall_links["west"],
            )
            above_straight = (an and as_ and not ae and not aw) or (
                ae and aw and not an and not as_
            )
            raise_post = not above_straight
        elif above_rec is None:
            raise_post = False
        elif above_down_support is not None and above_down_support.full:
            raise_post = False
        else:
            # 中心柱支持を必要とするブロック（柵・鉄格子・松明・ランタン等）が上にあれば柱を立てる
            raise_post = (
                (above_down_support is not None and above_down_support.center)
                or above_rec.physics.auto_state_kind in ("fence", "pane")
                or above_rec.survival_rule.required_support == "center"
            )

        updates["up"] = "true" if raise_post else "false"
        return updates


def apply_auto_state(
    volume: BlockVolume | RegionVolume,
    *,
    version: str = DEFAULT_MINECRAFT_VERSION,
    block_index: BlockIndex | None = None,
    halo_source: BlockVolume | RegionVolume | None = None,
    halo_margin: int = DEFAULT_HALO_MARGIN,
    locked_positions: Collection[Vec3] | None = None,
    locked_node_ids: Collection[str] | None = None,
    target_bounds: AABB | None = None,
) -> AutoStateResult:
    """``AutoStateLinker`` の簡易エントリポイント。"""
    linker = AutoStateLinker(
        version=version,
        block_index=block_index,
        halo_margin=halo_margin,
    )
    return linker.apply(
        volume,
        halo_source=halo_source,
        locked_positions=locked_positions,
        locked_node_ids=locked_node_ids,
        target_bounds=target_bounds,
    )
