"""v2 Scene IR コンパイラ（事前 bounds 検証・SpanLayout 展開・Volume 実行）。"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from mcblueprint import blockdata
from mcblueprint.model.block import BlockState
from mcblueprint.model.vec import AABB, Vec3
from mcblueprint.operations.base import intersect
from mcblueprint.operations.box_like import iter_box
from mcblueprint.operations.replace import AIR, matches
from mcblueprint.operations.transform import Transform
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
    parse_scene,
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
class CompiledScene:
    """展開・事前 bounds 検証済みの決定論的シーン。"""

    scene: SceneIR
    operations: tuple[CompiledOperation, ...]
    bounds: AABB | None
    node_bounds: dict[str, AABB]
    diagnostics: tuple[Diagnostic, ...] = ()

    def execute(self, volume: BlockVolume | RegionVolume) -> None:
        """コンパイル済み操作列を対象ボリュームへ順番に適用する。"""
        for op in self.operations:
            op.apply(volume)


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
    owner = parent.owner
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
        self.ops: list[CompiledOperation] = []
        self.node_bounds: dict[str, AABB] = {}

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

    def _emit(self, op: CompiledOperation) -> None:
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
        root_node_id: str,
        path_prefix: str = "",
    ) -> None:
        meta = node.meta
        eff_path = f"{path_prefix}/{meta.path}" if path_prefix else meta.path
        eff_conflict = meta.on_conflict or parent_conflict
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

        return CompiledScene(
            scene=self.scene,
            operations=tuple(self.ops),
            bounds=total_bounds,
            node_bounds=dict(self.node_bounds),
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
) -> tuple[CompiledScene, BlockVolume]:
    """Scene IR をコンパイルして単一 BlockVolume へ展開する。"""
    compiled = compile_scene(
        scene_or_data, validate_blocks=validate_blocks, max_scene_size=max_scene_size
    )
    volume = BlockVolume()
    compiled.execute(volume)
    return compiled, volume


def compile_to_region_volumes(
    scene_or_data: SceneIR | Mapping[str, Any],
    *,
    region_size: Vec3 = DEFAULT_REGION_SIZE,
    validate_blocks: bool = True,
    max_scene_size: Vec3 = DEFAULT_MAX_SCENE_SIZE,
) -> tuple[CompiledScene, list[RegionVolume]]:
    """Scene IR をコンパイルし、領域分割した RegionVolume 群へ展開する。"""
    compiled = compile_scene(
        scene_or_data, validate_blocks=validate_blocks, max_scene_size=max_scene_size
    )
    if compiled.bounds is None:
        return compiled, []
    b = compiled.bounds
    volumes: list[RegionVolume] = []
    for y0 in range(b.min.y, b.max.y + 1, region_size.y):
        y1 = min(y0 + region_size.y - 1, b.max.y)
        for z0 in range(b.min.z, b.max.z + 1, region_size.z):
            z1 = min(z0 + region_size.z - 1, b.max.z)
            for x0 in range(b.min.x, b.max.x + 1, region_size.x):
                x1 = min(x0 + region_size.x - 1, b.max.x)
                rv = RegionVolume(AABB(Vec3(x0, y0, z0), Vec3(x1, y1, z1)))
                compiled.execute(rv)
                volumes.append(rv)
    return compiled, volumes
