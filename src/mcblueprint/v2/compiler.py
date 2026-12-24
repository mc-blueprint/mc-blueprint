"""v2 Scene IR コンパイラ（事前 bounds 検証・SpanLayout 展開・Volume 実行）。"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from mcblueprint import blockdata
from mcblueprint.errors import BlueprintError
from mcblueprint.model.block import BlockState
from mcblueprint.model.vec import AABB, Vec3
from mcblueprint.operations.base import intersect
from mcblueprint.operations.box_like import iter_box
from mcblueprint.operations.replace import AIR, matches
from mcblueprint.operations.transform import Transform
from mcblueprint.terrain_density import TerrainDensity
from mcblueprint.v2.ir import (
    DEFAULT_MAX_SCENE_SIZE,
    MAX_EXPANDED_OPS,
    BlockRef,
    CarveNode,
    Diagnostic,
    FillNode,
    GroupNode,
    NodeMeta,
    RadialPlaceNode,
    ReplaceNode,
    SceneIR,
    SceneNode,
    SceneValidationError,
    SetNode,
    SpanLayoutNode,
    SurfaceLayerNode,
    TaperedRoofNode,
    TerrainDeclNode,
    parse_scene,
)
from mcblueprint.v2.roof import ResolvedRoofMaterials, generate_tapered_roof_cells
from mcblueprint.v2.surface_layer import CompiledSurfaceLayer
from mcblueprint.v2.terrain_decl import (
    TerrainDeclSpec,
    adaptive_noise_scale,
    apply_terrain_density,
    resolve_terrain_density,
    terrain_world_bounds,
)
from mcblueprint.volume import EMPTY_ATTRIBUTES, BlockVolume, CellAttributes, RegionVolume

CompiledOpKind = Literal["set", "fill", "replace", "carve"]
DEFAULT_REGION_SIZE = Vec3(16, 16, 16)


@dataclass(frozen=True, slots=True)
class CompiledOperation:
    """ワールド座標・変換済みブロック状態へ確定された原子操作。"""

    kind: CompiledOpKind
    node_id: str
    root_node_id: str
    path: str
    box: AABB
    state: BlockState
    match: tuple[BlockState, ...] | None
    attributes: CellAttributes
    on_conflict: str
    stage: int = 3

    def apply(self, volume: BlockVolume | RegionVolume) -> None:
        if isinstance(volume, RegionVolume):
            area = intersect(self.box, volume.region)
            if area is None:
                return
            if self.kind in ("set", "fill") or (self.kind == "carve" and self.match is None):
                volume.set_box(
                    area, (self.state,), None, self.attributes, on_conflict=self.on_conflict
                )
                return
            assert self.match is not None
            for pos in iter_box(area):
                current = volume.get(pos) or AIR
                if any(matches(current, pattern) for pattern in self.match):
                    volume.set(pos, self.state, self.attributes, on_conflict=self.on_conflict)
            return

        if self.kind == "set":
            volume.set(self.box.min, self.state, self.attributes, on_conflict=self.on_conflict)
            return
        if self.kind == "fill" or (self.kind == "carve" and self.match is None):
            for pos in iter_box(self.box):
                volume.set(pos, self.state, self.attributes, on_conflict=self.on_conflict)
            return
        assert self.match is not None
        for pos in iter_box(self.box):
            current = volume.get(pos) or AIR
            if any(matches(current, pattern) for pattern in self.match):
                volume.set(pos, self.state, self.attributes, on_conflict=self.on_conflict)


@dataclass(frozen=True, slots=True)
class CompiledTerrainOperation:
    """簡潔地形宣言から導出済みの地形密度展開ステップ。"""

    node_id: str
    root_node_id: str
    path: str
    box: AABB
    plan: TerrainDensity
    minecraft_version: str
    transform: Transform
    attributes: CellAttributes
    seed: int
    on_conflict: str
    stage: int = 1

    def apply(self, volume: BlockVolume | RegionVolume) -> None:
        if isinstance(volume, RegionVolume) and intersect(self.box, volume.region) is None:
            return
        apply_terrain_density(
            plan=self.plan,
            minecraft_version=self.minecraft_version,
            volume=volume,
            transform=self.transform,
            attributes=self.attributes,
            node_id=self.node_id,
            path=self.path,
            seed=self.seed,
            on_conflict=self.on_conflict,
        )


CompiledStep = CompiledOperation | CompiledTerrainOperation | CompiledSurfaceLayer


@dataclass(frozen=True, slots=True)
class CompiledScene:
    """展開・事前 bounds 検証・5 段合成順確定済みの決定論的シーン。"""

    scene: SceneIR
    operations: tuple[CompiledStep, ...]
    bounds: AABB | None
    node_bounds: dict[str, AABB]
    diagnostics: tuple[Diagnostic, ...] = ()
    locked_node_ids: frozenset[str] = frozenset()

    def execute(self, volume: BlockVolume | RegionVolume) -> None:
        """5 段合成順でコンパイル済み操作列を対象ボリュームへ適用する。"""
        if isinstance(volume, BlockVolume):
            scan_y = (self.bounds.min.y, self.bounds.max.y) if self.bounds is not None else None
            for op in self.operations:
                if isinstance(op, CompiledSurfaceLayer):
                    op.apply(volume, source=volume, scan_y_bounds=scan_y)
                else:
                    op.apply(volume)
            return

        surface_indices = [
            idx
            for idx, op in enumerate(self.operations)
            if isinstance(op, CompiledSurfaceLayer)
            and intersect(op.box, volume.region) is not None
        ]
        if not surface_indices:
            for op in self.operations:
                if not isinstance(op, CompiledSurfaceLayer):
                    op.apply(volume)
            return

        last_surface_idx = surface_indices[-1]
        margin = min(4, len(surface_indices))
        r = volume.region
        full_min_y = min(r.min.y, self.bounds.min.y) if self.bounds is not None else r.min.y
        full_max_y = max(r.max.y, self.bounds.max.y) if self.bounds is not None else r.max.y
        halo_box = AABB(
            Vec3(r.min.x - margin, full_min_y, r.min.z - margin),
            Vec3(r.max.x + margin, full_max_y, r.max.z + margin),
        )
        halo_vol = RegionVolume(halo_box)
        scan_y = (full_min_y, full_max_y)

        for idx, op in enumerate(self.operations):
            if isinstance(op, CompiledSurfaceLayer):
                op.apply(volume, source=halo_vol, scan_y_bounds=scan_y)
                if idx < last_surface_idx:
                    op.apply(halo_vol, source=halo_vol, scan_y_bounds=scan_y)
            else:
                op.apply(volume)
                if idx < last_surface_idx:
                    op.apply(halo_vol)


def _compose_local_transform(
    *, origin: Vec3, rotation: int, mirror: str | None, mirror_at: float, pivot: Vec3
) -> Transform:
    """ローカル座標から親座標への剛体変換を構築する（mirror -> rotation -> translation）。"""
    tf = Transform.identity()
    if mirror is not None:
        tf = tf.then(Transform.mirror(mirror, mirror_at))
    if rotation != 0:
        tf = tf.then(Transform.rotation(rotation, pivot))
    if origin != Vec3(0, 0, 0):
        tf = tf.then(Transform.translation(origin))
    return tf


def _merge_attributes(
    parent: CellAttributes, meta: NodeMeta, op_kind: str
) -> tuple[CellAttributes, str]:
    role = meta.role if meta.role is not None else parent.role
    reserved = meta.reserved if meta.reserved is not None else parent.reserved
    owner = meta.owner if meta.owner is not None else parent.owner
    if reserved is not None and owner is None:
        owner = meta.node_id
    attrs = CellAttributes(
        role=role,
        element=meta.node_id,
        face=parent.face,
        reserved=reserved,
        owner=owner,
        source=meta.path,
        operation=op_kind,
    )
    on_conflict = meta.on_conflict or "error"
    return attrs, on_conflict


def _axis_vec(axis: str, value: int) -> Vec3:
    return Vec3(0, 0, 0).with_axis(axis, value)


class _Compiler:
    def __init__(
        self,
        scene: SceneIR,
        *,
        validate_blocks: bool = True,
        max_scene_size: Vec3 = DEFAULT_MAX_SCENE_SIZE,
        max_expanded_ops: int = MAX_EXPANDED_OPS,
    ) -> None:
        self.scene = scene
        self.validate_blocks = validate_blocks
        self.max_scene_size = max_scene_size
        self.max_expanded_ops = max_expanded_ops
        self._bdata = (
            blockdata.load_block_data(scene.minecraft_version) if validate_blocks else None
        )
        self.errors: list[Diagnostic] = []
        self.ops: list[CompiledStep] = []
        self.node_bounds: dict[str, AABB] = {}
        self.locked_node_ids: set[str] = set()

    def _add_error(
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

    def _check_block_state(self, state: BlockState, path: str, node_id: str) -> None:
        if self._bdata is None:
            return
        err = self._bdata.check_state(state)
        if err is not None:
            self._add_error(
                "INVALID_BLOCK_STATE",
                path,
                f"{state.to_string()}: {err}",
                node_id=node_id,
                details={
                    "blockState": state.to_string(),
                    "minecraftVersion": self.scene.minecraft_version,
                },
            )

    def _resolve_ref(
        self,
        ref: BlockRef,
        palettes: Mapping[str, BlockState],
        path: str,
        node_id: str,
    ) -> BlockState | None:
        try:
            state = ref.resolve(palettes, path)
        except SceneValidationError as exc:
            for d in exc.diagnostics:
                self.errors.append(
                    Diagnostic(
                        code=d.code,
                        severity=d.severity,
                        path=d.path,
                        message=d.message,
                        node_id=node_id,
                        details=d.details,
                    )
                )
            return None
        self._check_block_state(state, path, node_id)
        return state

    def _emit(self, op: CompiledStep) -> None:
        if len(self.ops) >= self.max_expanded_ops:
            self._add_error(
                "MAX_EXPANSION_EXCEEDED",
                op.path,
                f"展開後の操作数が上限 ({self.max_expanded_ops}) を超えました。",
                node_id=op.node_id,
            )
            raise SceneValidationError(self.errors)
        self.ops.append(op)
        prev = self.node_bounds.get(op.root_node_id)
        self.node_bounds[op.root_node_id] = op.box if prev is None else prev.union(op.box)

    def _compile_node(
        self,
        node: SceneNode,
        *,
        transform: Transform,
        palettes: Mapping[str, BlockState],
        parent_attrs: CellAttributes,
        parent_conflict: str,
        parent_stage: int | None,
        parent_lock_state: bool = False,
        root_node_id: str,
        path_prefix: str = "",
    ) -> None:
        meta = node.meta
        eff_path = f"{path_prefix}/{meta.path}" if path_prefix else meta.path
        eff_conflict = meta.on_conflict or parent_conflict
        inherited_stage = meta.stage if meta.stage is not None else parent_stage
        eff_lock_state = meta.lock_state if meta.lock_state is not None else parent_lock_state
        if eff_lock_state:
            self.locked_node_ids.add(meta.node_id)
        default_stage = (
            1
            if isinstance(node, TerrainDeclNode)
            else (5 if isinstance(node, SurfaceLayerNode) else 3)
        )
        eff_stage = inherited_stage if inherited_stage is not None else default_stage
        attrs, _ = _merge_attributes(parent_attrs, meta, type(node).__name__)

        if isinstance(node, SetNode):
            resolved = self._resolve_ref(node.block_ref, palettes, eff_path, meta.node_id)
            if resolved is None:
                return
            world_pos = transform.apply(node.position)
            state = transform.apply_state(resolved)
            self._emit(
                CompiledOperation(
                    kind="set",
                    node_id=meta.node_id,
                    root_node_id=root_node_id,
                    path=eff_path,
                    box=AABB(world_pos, world_pos),
                    state=state,
                    match=None,
                    attributes=CellAttributes(
                        role=attrs.role,
                        element=meta.node_id,
                        face=attrs.face,
                        reserved=attrs.reserved,
                        owner=attrs.owner,
                        source=eff_path,
                        operation="set",
                    ),
                    on_conflict=eff_conflict,
                    stage=eff_stage,
                )
            )
            return

        if isinstance(node, FillNode):
            resolved = self._resolve_ref(node.block_ref, palettes, eff_path, meta.node_id)
            if resolved is None:
                return
            world_box = transform.bounds(AABB.of(node.start, node.end))
            state = transform.apply_state(resolved)
            self._emit(
                CompiledOperation(
                    kind="fill",
                    node_id=meta.node_id,
                    root_node_id=root_node_id,
                    path=eff_path,
                    box=world_box,
                    state=state,
                    match=None,
                    attributes=CellAttributes(
                        role=attrs.role,
                        element=meta.node_id,
                        face=attrs.face,
                        reserved=attrs.reserved,
                        owner=attrs.owner,
                        source=eff_path,
                        operation="fill",
                    ),
                    on_conflict=eff_conflict,
                    stage=eff_stage,
                )
            )
            return

        if isinstance(node, ReplaceNode):
            resolved = self._resolve_ref(node.block_ref, palettes, eff_path, meta.node_id)
            match_states: list[BlockState] = []
            for idx, mref in enumerate(node.match):
                ms = self._resolve_ref(mref, palettes, f"{eff_path}.match[{idx}]", meta.node_id)
                if ms is not None:
                    match_states.append(transform.apply_state(ms))
            if resolved is None or len(match_states) != len(node.match):
                return
            world_box = transform.bounds(AABB.of(node.start, node.end))
            state = transform.apply_state(resolved)
            self._emit(
                CompiledOperation(
                    kind="replace",
                    node_id=meta.node_id,
                    root_node_id=root_node_id,
                    path=eff_path,
                    box=world_box,
                    state=state,
                    match=tuple(match_states),
                    attributes=CellAttributes(
                        role=attrs.role,
                        element=meta.node_id,
                        face=attrs.face,
                        reserved=attrs.reserved,
                        owner=attrs.owner,
                        source=eff_path,
                        operation="replace",
                    ),
                    on_conflict=eff_conflict,
                    stage=eff_stage,
                )
            )
            return

        if isinstance(node, CarveNode):
            match_states_opt: tuple[BlockState, ...] | None = None
            if node.match is not None:
                ms_list: list[BlockState] = []
                for idx, mref in enumerate(node.match):
                    ms = self._resolve_ref(mref, palettes, f"{eff_path}.match[{idx}]", meta.node_id)
                    if ms is not None:
                        ms_list.append(transform.apply_state(ms))
                if len(ms_list) != len(node.match):
                    return
                match_states_opt = tuple(ms_list)
            world_box = transform.bounds(AABB.of(node.start, node.end))
            self._emit(
                CompiledOperation(
                    kind="carve",
                    node_id=meta.node_id,
                    root_node_id=root_node_id,
                    path=eff_path,
                    box=world_box,
                    state=AIR,
                    match=match_states_opt,
                    attributes=CellAttributes(
                        role=attrs.role,
                        element=meta.node_id,
                        face=attrs.face,
                        reserved=attrs.reserved,
                        owner=attrs.owner,
                        source=eff_path,
                        operation="carve",
                    ),
                    on_conflict=eff_conflict,
                    stage=eff_stage,
                )
            )
            return

        if isinstance(node, GroupNode):
            local_tf = _compose_local_transform(
                origin=node.origin,
                rotation=node.rotation,
                mirror=node.mirror,
                mirror_at=node.mirror_at,
                pivot=node.pivot,
            )
            next_tf = local_tf.then(transform)
            merged_palettes = dict(palettes)
            for pkey, pstate in node.palette.items():
                self._check_block_state(pstate, f"{eff_path}.palette.{pkey}", meta.node_id)
                merged_palettes[pkey] = pstate
            group_attrs = CellAttributes(
                role=attrs.role,
                element=meta.node_id,
                face=attrs.face,
                reserved=attrs.reserved,
                owner=attrs.owner,
                source=eff_path,
                operation="group",
            )
            for child in node.children:
                self._compile_node(
                    child,
                    transform=next_tf,
                    palettes=merged_palettes,
                    parent_attrs=group_attrs,
                    parent_conflict=eff_conflict,
                    parent_stage=inherited_stage,
                    parent_lock_state=eff_lock_state,
                    root_node_id=root_node_id,
                    path_prefix=eff_path,
                )
            return

        if isinstance(node, RadialPlaceNode):
            self._compile_radial(
                node,
                transform=transform,
                palettes=palettes,
                parent_attrs=attrs,
                parent_conflict=eff_conflict,
                parent_stage=inherited_stage,
                parent_lock_state=eff_lock_state,
                root_node_id=root_node_id,
                eff_path=eff_path,
            )
            return

        if isinstance(node, SpanLayoutNode):
            self._compile_span_layout(
                node,
                transform=transform,
                palettes=palettes,
                parent_attrs=attrs,
                parent_conflict=eff_conflict,
                parent_stage=inherited_stage,
                parent_lock_state=eff_lock_state,
                root_node_id=root_node_id,
                eff_path=eff_path,
            )
            return

        if isinstance(node, TaperedRoofNode):
            self._compile_tapered_roof(
                node,
                transform=transform,
                palettes=palettes,
                parent_attrs=attrs,
                parent_conflict=eff_conflict,
                stage=eff_stage,
                root_node_id=root_node_id,
                eff_path=eff_path,
            )
            return

        if isinstance(node, TerrainDeclNode):
            self._compile_terrain_decl(
                node,
                transform=transform,
                parent_attrs=attrs,
                parent_conflict=eff_conflict,
                stage=eff_stage,
                root_node_id=root_node_id,
                eff_path=eff_path,
            )
            return

        if isinstance(node, SurfaceLayerNode):
            self._compile_surface_layer(
                node,
                transform=transform,
                palettes=palettes,
                parent_attrs=attrs,
                parent_conflict=eff_conflict,
                stage=eff_stage,
                root_node_id=root_node_id,
                eff_path=eff_path,
            )
            return

    def _compile_radial(
        self,
        node: RadialPlaceNode,
        *,
        transform: Transform,
        palettes: Mapping[str, BlockState],
        parent_attrs: CellAttributes,
        parent_conflict: str,
        parent_stage: int | None,
        parent_lock_state: bool = False,
        root_node_id: str,
        eff_path: str,
    ) -> None:
        seen_positions: set[Vec3] = set()
        step_deg = 360.0 / node.count
        for idx in range(node.count):
            angle_deg = (node.start_angle_deg + idx * step_deg) % 360.0
            rad = math.radians(angle_deg)
            dx = int(round(node.radius * math.sin(rad)))
            dz = int(round(-node.radius * math.cos(rad)))
            pos = Vec3(node.center.x + dx, node.center.y, node.center.z + dz)
            if node.deduplicate and pos in seen_positions:
                continue
            seen_positions.add(pos)

            if node.facing_mode == "none":
                rot = 0
            else:
                rot = (int(round(angle_deg / 90.0)) * 90) % 360
                if node.facing_mode == "inward":
                    rot = (rot + 180) % 360

            local_tf = _compose_local_transform(
                origin=pos, rotation=rot, mirror=None, mirror_at=0.0, pivot=Vec3(0, 0, 0)
            )
            next_tf = local_tf.then(transform)
            for child in node.children:
                self._compile_node(
                    child,
                    transform=next_tf,
                    palettes=palettes,
                    parent_attrs=parent_attrs,
                    parent_conflict=parent_conflict,
                    parent_stage=parent_stage,
                    parent_lock_state=parent_lock_state,
                    root_node_id=root_node_id,
                    path_prefix=f"{eff_path}#radial[{idx}]",
                )

    def _compile_span_layout(
        self,
        node: SpanLayoutNode,
        *,
        transform: Transform,
        palettes: Mapping[str, BlockState],
        parent_attrs: CellAttributes,
        parent_conflict: str,
        parent_stage: int | None,
        parent_lock_state: bool = False,
        root_node_id: str,
        eff_path: str,
    ) -> None:
        nid = node.meta.node_id
        inner = node.total_length - node.corner_start_width - node.corner_end_width
        if inner < node.bay_width:
            self._add_error(
                "SPAN_TOO_SHORT",
                eff_path,
                f"内法長 ({inner}) が bayWidth ({node.bay_width}) 未満です。",
                node_id=nid,
                details={
                    "totalLength": node.total_length,
                    "cornerStartWidth": node.corner_start_width,
                    "cornerEndWidth": node.corner_end_width,
                    "innerLength": inner,
                    "bayWidth": node.bay_width,
                },
            )
            return

        stride = node.bay_width + node.separator_width
        bay_count = (inner + node.separator_width) // stride
        used = bay_count * node.bay_width + (bay_count - 1) * node.separator_width
        remainder = inner - used

        if remainder > 0 and node.remainder_policy == "reject":
            valid_low = node.corner_start_width + used + node.corner_end_width
            valid_high = valid_low + stride
            self._add_error(
                "SPAN_REMAINDER_REJECTED",
                eff_path,
                f"全長 {node.total_length} は端数 {remainder} が生じるため整数分割できません。",
                node_id=nid,
                details={
                    "totalLength": node.total_length,
                    "innerLength": inner,
                    "bayCount": bay_count,
                    "bayWidth": node.bay_width,
                    "separatorWidth": node.separator_width,
                    "remainder": remainder,
                    "nearestValidLengths": [valid_low, valid_high],
                },
            )
            return

        # slot_overrides を実インデックスへ解決
        resolved_overrides: dict[int, tuple[SceneNode, ...]] = {}
        for skey, ops in node.slot_overrides.items():
            targets: list[int]
            if skey == "first":
                targets = [0]
            elif skey == "last":
                targets = [bay_count - 1]
            elif skey == "center":
                if bay_count % 2 == 1:
                    targets = [bay_count // 2]
                elif node.even_center_policy == "reject":
                    self._add_error(
                        "SPAN_EVEN_CENTER_REJECTED",
                        f"{eff_path}.slotOverrides.center",
                        f"ベイ数 {bay_count} が偶数のため 'center' を一意に決定できません。",
                        node_id=nid,
                        details={
                            "bayCount": bay_count,
                            "candidateIndices": [bay_count // 2 - 1, bay_count // 2],
                            "evenCenterPolicy": node.even_center_policy,
                        },
                    )
                    return
                elif node.even_center_policy == "pair_center":
                    targets = [bay_count // 2 - 1, bay_count // 2]
                else:  # bias_low
                    targets = [bay_count // 2 - 1]
            else:
                idx = int(skey)
                if idx < 0 or idx >= bay_count:
                    self._add_error(
                        "SPAN_SLOT_OUT_OF_RANGE",
                        f"{eff_path}.slotOverrides.{skey}",
                        f"スロット番号 {idx} は有効範囲 0..{bay_count - 1} の外です。",
                        node_id=nid,
                        details={"slotIndex": idx, "bayCount": bay_count},
                    )
                    return
                targets = [idx]

            for target in targets:
                if target in resolved_overrides:
                    self._add_error(
                        "SPAN_SLOT_CONFLICT",
                        f"{eff_path}.slotOverrides.{skey}",
                        f"スロット番号 {target} に対して複数の slotOverrides が競合しています。",
                        node_id=nid,
                        details={"slotIndex": target, "slotKey": skey},
                    )
                    return
                resolved_overrides[target] = ops

        pad_start = remainder // 2
        pad_end = remainder - pad_start

        span_tf = _compose_local_transform(
            origin=node.origin,
            rotation=node.rotation,
            mirror=node.mirror,
            mirror_at=node.mirror_at,
            pivot=Vec3(0, 0, 0),
        ).then(transform)

        def emit_children(children: Sequence[SceneNode], axis_offset: int, tag: str) -> None:
            if not children:
                return
            child_tf = Transform.translation(_axis_vec(node.axis, axis_offset)).then(span_tf)
            for child in children:
                self._compile_node(
                    child,
                    transform=child_tf,
                    palettes=palettes,
                    parent_attrs=parent_attrs,
                    parent_conflict=parent_conflict,
                    parent_stage=parent_stage,
                    parent_lock_state=parent_lock_state,
                    root_node_id=root_node_id,
                    path_prefix=f"{eff_path}#{tag}",
                )

        # 1. 開始端コーナー（幅 1 の端部材なら pad_corners 余白分も端部材で埋める）
        if node.corner_start_width > 0:
            emit_children(node.corner_start, 0, "corner_start")
        if (
            remainder > 0
            and node.remainder_policy == "pad_corners"
            and node.corner_start_width == 1
        ):
            for i in range(pad_start):
                emit_children(
                    node.corner_start,
                    node.corner_start_width + i,
                    f"corner_start_pad[{i}]",
                )

        # 2. ベイと区切り柱の展開
        if remainder > 0 and node.remainder_policy == "pad_corners":
            cursor = node.corner_start_width + pad_start
            first_bay_extra = 0
        elif remainder > 0 and node.remainder_policy == "distribute_end_bays":
            cursor = node.corner_start_width + (pad_start if bay_count == 1 else 0)
            first_bay_extra = pad_start if bay_count > 1 else 0
        else:
            cursor = node.corner_start_width
            first_bay_extra = 0

        for bay_idx in range(bay_count):
            bay_ops = resolved_overrides.get(bay_idx, node.bay)
            emit_children(bay_ops, cursor, f"bay[{bay_idx}]")
            cursor += node.bay_width + (first_bay_extra if bay_idx == 0 else 0)
            if bay_idx < bay_count - 1:
                if node.separator_width > 0:
                    emit_children(node.separator_post, cursor, f"sep[{bay_idx}]")
                cursor += node.separator_width

        # 3. 終了端コーナー
        if remainder > 0 and node.remainder_policy == "pad_corners" and node.corner_end_width == 1:
            pad_end_origin = node.total_length - node.corner_end_width - pad_end
            for i in range(pad_end):
                emit_children(node.corner_end, pad_end_origin + i, f"corner_end_pad[{i}]")
        if node.corner_end_width > 0:
            emit_children(node.corner_end, node.total_length - node.corner_end_width, "corner_end")

    def _compile_tapered_roof(
        self,
        node: TaperedRoofNode,
        *,
        transform: Transform,
        palettes: Mapping[str, BlockState],
        parent_attrs: CellAttributes,
        parent_conflict: str,
        stage: int,
        root_node_id: str,
        eff_path: str,
    ) -> None:
        nid = node.meta.node_id
        full = self._resolve_ref(
            node.materials.full, palettes, f"{eff_path}.materials.full", nid
        )
        stairs = (
            self._resolve_ref(
                node.materials.stairs, palettes, f"{eff_path}.materials.stairs", nid
            )
            if node.materials.stairs is not None
            else None
        )
        slab = (
            self._resolve_ref(node.materials.slab, palettes, f"{eff_path}.materials.slab", nid)
            if node.materials.slab is not None
            else None
        )
        ridge = (
            self._resolve_ref(node.materials.ridge, palettes, f"{eff_path}.materials.ridge", nid)
            if node.materials.ridge is not None
            else None
        )
        gable_wall = (
            self._resolve_ref(
                node.materials.gable_wall, palettes, f"{eff_path}.materials.gableWall", nid
            )
            if node.materials.gable_wall is not None
            else None
        )
        if full is None:
            return
        if node.materials.stairs is not None and stairs is None:
            return
        if node.materials.slab is not None and slab is None:
            return
        if node.materials.ridge is not None and ridge is None:
            return
        if node.materials.gable_wall is not None and gable_wall is None:
            return

        cells = generate_tapered_roof_cells(
            footprint=node.footprint,
            style=node.style,
            width=node.width,
            depth=node.depth,
            radius=node.radius,
            overhang=node.overhang,
            slope=node.slope,
            height=node.height,
            curve=node.curve,
            ridge_axis=node.ridge_axis,
            profile=node.profile,
            materials=ResolvedRoofMaterials(
                full=full,
                stairs=stairs,
                slab=slab,
                ridge=ridge,
                gable_wall=gable_wall,
            ),
        )

        local_tf = _compose_local_transform(
            origin=node.origin,
            rotation=node.rotation,
            mirror=node.mirror,
            mirror_at=node.mirror_at,
            pivot=node.pivot,
        )
        next_tf = local_tf.then(transform)
        roof_attrs = CellAttributes(
            role=parent_attrs.role or "roof",
            element=nid,
            face=parent_attrs.face,
            reserved=parent_attrs.reserved,
            owner=parent_attrs.owner,
            source=eff_path,
            operation="tapered_roof",
        )
        checked_states: set[BlockState] = set()
        for local_pos, local_state in cells:
            world_pos = next_tf.apply(local_pos)
            world_state = next_tf.apply_state(local_state)
            if world_state not in checked_states:
                self._check_block_state(world_state, eff_path, nid)
                checked_states.add(world_state)
            self._emit(
                CompiledOperation(
                    kind="set",
                    node_id=nid,
                    root_node_id=root_node_id,
                    path=eff_path,
                    box=AABB(world_pos, world_pos),
                    state=world_state,
                    match=None,
                    attributes=roof_attrs,
                    on_conflict=parent_conflict,
                    stage=stage,
                )
            )

    def _compile_terrain_decl(
        self,
        node: TerrainDeclNode,
        *,
        transform: Transform,
        parent_attrs: CellAttributes,
        parent_conflict: str,
        stage: int,
        root_node_id: str,
        eff_path: str,
    ) -> None:
        nid = node.meta.node_id
        local_bounds = AABB.of(node.start, node.end)
        eff_seed = node.seed if node.seed is not None else self.scene.seed
        noise_scale = (
            node.noise_scale
            if node.noise_scale is not None
            else adaptive_noise_scale(local_bounds)
        )
        spec = TerrainDeclSpec(
            bounds=local_bounds,
            kind=node.kind,
            seed=eff_seed,
            amplitude=node.amplitude,
            roughness=node.roughness,
            erosion=node.erosion,
            caves=node.caves,
            water_level=node.water_level,
            vegetation=node.vegetation,
            noise_scale=noise_scale,
            noise_octaves=node.noise_octaves,
            noise_persistence=node.noise_persistence,
            overhangs=node.overhangs,
            arches=node.arches,
            main_cave=node.main_cave,
            entrances=node.entrances,
            clearance=node.clearance,
        )
        try:
            plan = resolve_terrain_density(spec, self.scene.minecraft_version)
        except BlueprintError as exc:
            self._add_error("TERRAIN_PLAN_ERROR", eff_path, str(exc), node_id=nid)
            return

        world_box = terrain_world_bounds(node.start, node.end, transform)
        terrain_attrs = CellAttributes(
            role=parent_attrs.role,
            element=nid,
            face=parent_attrs.face,
            reserved=parent_attrs.reserved,
            owner=parent_attrs.owner,
            source=eff_path,
            operation="terrain_decl",
        )
        self._emit(
            CompiledTerrainOperation(
                node_id=nid,
                root_node_id=root_node_id,
                path=eff_path,
                box=world_box,
                plan=plan,
                minecraft_version=self.scene.minecraft_version,
                transform=transform,
                attributes=terrain_attrs,
                seed=eff_seed,
                on_conflict=parent_conflict,
                stage=stage,
            )
        )

    def _compile_surface_layer(
        self,
        node: SurfaceLayerNode,
        *,
        transform: Transform,
        palettes: Mapping[str, BlockState],
        parent_attrs: CellAttributes,
        parent_conflict: str,
        stage: int,
        root_node_id: str,
        eff_path: str,
    ) -> None:
        nid = node.meta.node_id
        resolved = self._resolve_ref(node.block_ref, palettes, eff_path, nid)
        on_states: tuple[BlockState, ...] | None = None
        if node.on_blocks is not None:
            on_list: list[BlockState] = []
            for idx, ref in enumerate(node.on_blocks):
                st = self._resolve_ref(ref, palettes, f"{eff_path}.onBlocks[{idx}]", nid)
                if st is not None:
                    on_list.append(transform.apply_state(st))
            if len(on_list) != len(node.on_blocks):
                return
            on_states = tuple(on_list)
        exclude_list: list[BlockState] = []
        for idx, ref in enumerate(node.exclude_blocks):
            st = self._resolve_ref(ref, palettes, f"{eff_path}.excludeBlocks[{idx}]", nid)
            if st is not None:
                exclude_list.append(transform.apply_state(st))
        if resolved is None or len(exclude_list) != len(node.exclude_blocks):
            return

        world_box = transform.bounds(AABB.of(node.start, node.end))
        state = transform.apply_state(resolved)
        eff_seed = node.seed if node.seed is not None else self.scene.seed
        eff_conflict = (
            node.meta.on_conflict
            if node.meta.on_conflict is not None
            else ("skip" if node.skip_reserved else parent_conflict)
        )
        surface_attrs = CellAttributes(
            role=parent_attrs.role or "surface.layer",
            element=nid,
            face=parent_attrs.face,
            reserved=parent_attrs.reserved,
            owner=parent_attrs.owner,
            source=eff_path,
            operation="surface_layer",
        )
        self._emit(
            CompiledSurfaceLayer(
                node_id=nid,
                root_node_id=root_node_id,
                path=eff_path,
                box=world_box,
                state=state,
                placement=node.placement,
                min_y=node.min_y,
                max_y=node.max_y,
                min_slope=node.min_slope,
                max_slope=node.max_slope,
                require_sky_visible=node.require_sky_visible,
                on_blocks=on_states,
                exclude_blocks=tuple(exclude_list),
                density=node.density,
                seed=eff_seed,
                skip_reserved=node.skip_reserved,
                attributes=surface_attrs,
                on_conflict=eff_conflict,
                stage=stage,
                minecraft_version=self.scene.minecraft_version,
            )
        )

    def compile(self) -> CompiledScene:
        # ルートパレットのブロック状態を事前検証
        for pkey, pstate in self.scene.palette.items():
            self._check_block_state(pstate, f"palette.{pkey}", f"palette.{pkey}")

        for node in self.scene.nodes:
            self._compile_node(
                node,
                transform=Transform.identity(),
                palettes=self.scene.palette,
                parent_attrs=EMPTY_ATTRIBUTES,
                parent_conflict="error",
                parent_stage=None,
                root_node_id=node.meta.node_id,
            )

        total_bounds: AABB | None = None
        for box in self.node_bounds.values():
            total_bounds = box if total_bounds is None else total_bounds.union(box)

        # 事前 bounds 検証（宣言 size 超過の構造化診断）
        if self.scene.size is not None:
            limit_max = self.scene.size - Vec3(1, 1, 1)
            for nid, box in self.node_bounds.items():
                overflow_min = [
                    max(0, -box.min.x),
                    max(0, -box.min.y),
                    max(0, -box.min.z),
                ]
                overflow_max = [
                    max(0, box.max.x - limit_max.x),
                    max(0, box.max.y - limit_max.y),
                    max(0, box.max.z - limit_max.z),
                ]
                if any(overflow_min) or any(overflow_max):
                    self._add_error(
                        "BOUNDS_EXCEEDED",
                        nid,
                        (
                            f"ノード {nid!r} の実寸範囲 {box} が宣言サイズ "
                            f"{self.scene.size.to_list()} を超過しています。"
                        ),
                        node_id=nid,
                        details={
                            "declaredSize": self.scene.size.to_list(),
                            "actualBounds": [box.min.to_list(), box.max.to_list()],
                            "overflowMin": overflow_min,
                            "overflowMax": overflow_max,
                        },
                    )

        if self.scene.size is None and total_bounds is not None:
            actual_size = total_bounds.size
            if (
                actual_size.x > self.max_scene_size.x
                or actual_size.y > self.max_scene_size.y
                or actual_size.z > self.max_scene_size.z
            ):
                self._add_error(
                    "SIZE_LIMIT_EXCEEDED",
                    "nodes",
                    (
                        f"展開後の実寸サイズ {actual_size.to_list()} が上限 "
                        f"{self.max_scene_size.to_list()} を超えています。"
                    ),
                    details={
                        "actualSize": actual_size.to_list(),
                        "maxSceneSize": self.max_scene_size.to_list(),
                    },
                )

        if self.errors:
            raise SceneValidationError(self.errors)

        # 5 段空間合成順（1:地形基盤 -> 2:造成/堀/水域 -> 3:建築構造 -> 4:装飾/開口 -> 5:条件表層）
        ordered_ops = tuple(sorted(self.ops, key=lambda op: op.stage))
        return CompiledScene(
            scene=self.scene,
            operations=ordered_ops,
            bounds=total_bounds,
            node_bounds=dict(self.node_bounds),
            locked_node_ids=frozenset(self.locked_node_ids),
        )


def compile_scene(
    scene_or_data: SceneIR | Mapping[str, Any],
    *,
    validate_blocks: bool = True,
    max_scene_size: Vec3 = DEFAULT_MAX_SCENE_SIZE,
    max_expanded_ops: int = MAX_EXPANDED_OPS,
) -> CompiledScene:
    """Scene IR（または辞書）を検証・展開し、事前 bounds 確定済みの CompiledScene を返す。"""
    scene = (
        scene_or_data
        if isinstance(scene_or_data, SceneIR)
        else parse_scene(scene_or_data, max_scene_size=max_scene_size)
    )
    return _Compiler(
        scene,
        validate_blocks=validate_blocks,
        max_scene_size=max_scene_size,
        max_expanded_ops=max_expanded_ops,
    ).compile()


def compile_to_block_volume(
    scene_or_data: SceneIR | Mapping[str, Any],
    *,
    validate_blocks: bool = True,
    max_scene_size: Vec3 = DEFAULT_MAX_SCENE_SIZE,
    auto_state: bool = False,
) -> tuple[CompiledScene, BlockVolume]:
    """Scene IR をコンパイルして単一 BlockVolume へ展開する。"""
    compiled = compile_scene(
        scene_or_data, validate_blocks=validate_blocks, max_scene_size=max_scene_size
    )
    volume = BlockVolume()
    compiled.execute(volume)
    if auto_state:
        from mcblueprint.v2.auto_state import AutoStateLinker

        AutoStateLinker(compiled.scene.minecraft_version).link_block_volume(
            volume,
            locked_node_ids=compiled.locked_node_ids,
        )
    return compiled, volume


def compile_to_region_volumes(
    scene_or_data: SceneIR | Mapping[str, Any],
    *,
    region_size: Vec3 = DEFAULT_REGION_SIZE,
    validate_blocks: bool = True,
    max_scene_size: Vec3 = DEFAULT_MAX_SCENE_SIZE,
    auto_state: bool = False,
) -> tuple[CompiledScene, list[RegionVolume]]:
    """Scene IR をコンパイルし、領域分割した RegionVolume 群へ展開する。"""
    compiled = compile_scene(
        scene_or_data, validate_blocks=validate_blocks, max_scene_size=max_scene_size
    )
    if compiled.bounds is None:
        return compiled, []
    b = compiled.bounds
    linker = None
    if auto_state:
        from mcblueprint.v2.auto_state import AutoStateLinker

        linker = AutoStateLinker(compiled.scene.minecraft_version)
    volumes: list[RegionVolume] = []
    for y0 in range(b.min.y, b.max.y + 1, region_size.y):
        y1 = min(y0 + region_size.y - 1, b.max.y)
        for z0 in range(b.min.z, b.max.z + 1, region_size.z):
            z1 = min(z0 + region_size.z - 1, b.max.z)
            for x0 in range(b.min.x, b.max.x + 1, region_size.x):
                x1 = min(x0 + region_size.x - 1, b.max.x)
                rv = RegionVolume(AABB(Vec3(x0, y0, z0), Vec3(x1, y1, z1)))
                compiled.execute(rv)
                if linker is not None:
                    linker.link_compiled_region(compiled, rv)
                volumes.append(rv)
    return compiled, volumes
