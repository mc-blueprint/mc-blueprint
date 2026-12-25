"""v2 永続修復差分（repair_patches）のシリアライズと再展開・Auto-State・物理再検証サイクル。

Layer 1（buildspec / planning / detail / materialize / pipeline 等）へ依存せず、
Layer 0（volume / model）および v2 compiler / auto_state / physics へ直接接続する。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from mcblueprint.errors import BlueprintError
from mcblueprint.model.block import BlockState
from mcblueprint.model.vec import Vec3
from mcblueprint.operations.replace import AIR
from mcblueprint.v2.auto_state import AutoStateLinker, AutoStateResult
from mcblueprint.v2.block_index import BlockIndex, load_block_index
from mcblueprint.v2.compiler import CompiledScene, compile_scene
from mcblueprint.v2.ir import DEFAULT_MAX_SCENE_SIZE, SceneIR
from mcblueprint.v2.physics import (
    DEFAULT_PHYSICS_POLICY,
    PhysicsPolicy,
    PhysicsReport,
    PhysicsVerifier,
    RepairCellOp,
    ViolationGroup,
)
from mcblueprint.volume import BlockVolume, CellAttributes

REPAIR_PATCH_FORMAT_VERSION = 1


@dataclass(frozen=True, slots=True)
class RepairDecision:
    """親モデルによる違反グループ別の修復候補選択。"""

    violation_group_id: str
    option_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "violationGroupId": self.violation_group_id,
            "optionId": self.option_id,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> RepairDecision:
        if not isinstance(raw, Mapping):
            raise BlueprintError("RepairDecision はオブジェクトである必要があります")
        gid = raw.get("violationGroupId")
        oid = raw.get("optionId")
        if not isinstance(gid, str) or not gid:
            raise BlueprintError("violationGroupId は空でない文字列が必要です")
        if not isinstance(oid, str) or not oid:
            raise BlueprintError("optionId は空でない文字列が必要です")
        return cls(violation_group_id=gid, option_id=oid)


@dataclass(frozen=True, slots=True)
class RepairPatch:
    """SceneState 上に永続保存し、再展開時に再適用される修復差分。"""

    patch_id: str
    violation_group_id: str
    target_node_id: str
    strategy: str
    option_id: str
    compiled_ops: tuple[RepairCellOp, ...]
    applied_at_revision: int = 0
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "patchId": self.patch_id,
            "violationGroupId": self.violation_group_id,
            "targetNodeId": self.target_node_id,
            "strategy": self.strategy,
            "optionId": self.option_id,
            "compiledOps": [op.to_dict() for op in self.compiled_ops],
            "appliedAtRevision": self.applied_at_revision,
            "summary": self.summary,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> RepairPatch:
        if not isinstance(raw, Mapping):
            raise BlueprintError("RepairPatch はオブジェクトである必要があります")
        allowed = {
            "patchId",
            "violationGroupId",
            "targetNodeId",
            "strategy",
            "optionId",
            "compiledOps",
            "appliedAtRevision",
            "summary",
        }
        unknown = sorted(set(raw.keys()) - allowed)
        if unknown:
            raise BlueprintError(f"RepairPatch に未知キーがあります: {', '.join(unknown)}")
        patch_id = raw.get("patchId")
        vgid = raw.get("violationGroupId")
        target_node_id = raw.get("targetNodeId")
        strategy = raw.get("strategy")
        option_id = raw.get("optionId")
        raw_ops = raw.get("compiledOps")
        applied_at_revision = raw.get("appliedAtRevision", 0)
        summary = raw.get("summary", "")

        for field_name, value in (
            ("patchId", patch_id),
            ("violationGroupId", vgid),
            ("targetNodeId", target_node_id),
            ("strategy", strategy),
            ("optionId", option_id),
        ):
            if not isinstance(value, str) or not value:
                raise BlueprintError(f"RepairPatch.{field_name} は空でない文字列が必要です")
        if not isinstance(raw_ops, list):
            raise BlueprintError("RepairPatch.compiledOps は配列である必要があります")
        if not isinstance(applied_at_revision, int) or isinstance(applied_at_revision, bool):
            raise BlueprintError("RepairPatch.appliedAtRevision は整数である必要があります")
        if not isinstance(summary, str):
            raise BlueprintError("RepairPatch.summary は文字列である必要があります")

        ops = tuple(RepairCellOp.from_dict(item) for item in raw_ops)
        return cls(
            patch_id=patch_id,
            violation_group_id=vgid,
            target_node_id=target_node_id,
            strategy=strategy,
            option_id=option_id,
            compiled_ops=ops,
            applied_at_revision=applied_at_revision,
            summary=summary,
        )


@dataclass(frozen=True, slots=True)
class RepairCycleResult:
    """再展開（永続パッチ適用）→ AutoStateLinker → 物理再検証サイクルの実行結果。"""

    compiled: CompiledScene
    volume: BlockVolume
    auto_state_result: AutoStateResult
    report: PhysicsReport
    active_patches: tuple[RepairPatch, ...]
    applied_patch_ids: tuple[str, ...]
    invalidated_patch_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "activeRepairPatches": [p.to_dict() for p in self.active_patches],
            "appliedPatchIds": list(self.applied_patch_ids),
            "invalidatedPatchIds": list(self.invalidated_patch_ids),
            "autoStateAppliedCount": self.auto_state_result.applied_count,
            "remainingViolationGroups": [g.to_dict() for g in self.report.violation_groups],
            "report": self.report.to_dict(),
        }


def _deterministic_patch_id(
    violation_group_id: str,
    option_id: str,
    ops: Sequence[RepairCellOp],
) -> str:
    payload = {
        "violationGroupId": violation_group_id,
        "optionId": option_id,
        "ops": [op.to_dict() for op in ops],
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()[:12]
    return f"rp-{digest}"


def build_repair_patch(
    group: ViolationGroup,
    option_id: str,
    *,
    applied_at_revision: int = 0,
) -> RepairPatch:
    """``ViolationGroup`` から選択された ``option_id`` の永続 ``RepairPatch`` を生成する。"""
    opt = group.get_option(option_id)
    if opt is None:
        valid = ", ".join(o.option_id for o in group.options) or "none"
        raise BlueprintError(
            f"ViolationGroup {group.violation_group_id!r} に候補 {option_id!r} は存在しません "
            f"(有効候補: {valid})"
        )
    patch_id = _deterministic_patch_id(group.violation_group_id, opt.option_id, opt.operations)
    return RepairPatch(
        patch_id=patch_id,
        violation_group_id=group.violation_group_id,
        target_node_id=group.node_id,
        strategy=opt.strategy,
        option_id=opt.option_id,
        compiled_ops=opt.operations,
        applied_at_revision=applied_at_revision,
        summary=opt.summary,
    )


def serialize_repair_patches(patches: Sequence[RepairPatch]) -> list[dict[str, Any]]:
    """``RepairPatch`` 列を JSON シリアライズ可能な辞書配列へ変換する。"""
    return [patch.to_dict() for patch in patches]


def deserialize_repair_patches(raw: Sequence[Mapping[str, Any]]) -> tuple[RepairPatch, ...]:
    """辞書配列から ``RepairPatch`` 列を復元・検証する。"""
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise BlueprintError("repair_patches は配列である必要があります")
    return tuple(RepairPatch.from_dict(item) for item in raw)


def repair_patches_to_json(patches: Sequence[RepairPatch]) -> str:
    """``RepairPatch`` 列を formatVersion 付き JSON 文字列へシリアライズする。"""
    payload = {
        "formatVersion": REPAIR_PATCH_FORMAT_VERSION,
        "repairPatches": serialize_repair_patches(patches),
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def repair_patches_from_json(text: str) -> tuple[RepairPatch, ...]:
    """JSON 文字列から ``RepairPatch`` 列を復元する。"""
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise BlueprintError(f"repair_patches JSON のパースに失敗しました: {exc}") from exc
    if not isinstance(raw, Mapping):
        raise BlueprintError("repair_patches JSON のルートはオブジェクトである必要があります")
    if raw.get("formatVersion") != REPAIR_PATCH_FORMAT_VERSION:
        raise BlueprintError(
            f"未対応の repair_patches formatVersion です: {raw.get('formatVersion')!r}"
        )
    unknown = sorted(set(raw.keys()) - {"formatVersion", "repairPatches"})
    if unknown:
        raise BlueprintError(
            f"repair_patches JSON に未知キーがあります: {', '.join(unknown)}"
        )
    return deserialize_repair_patches(raw["repairPatches"])


def _collect_compiled_node_ids(compiled: CompiledScene) -> set[str]:
    ids: set[str] = set(compiled.node_bounds.keys())
    for op in compiled.operations:
        ids.add(op.node_id)
        ids.add(op.root_node_id)
    return ids


def apply_repair_patches_to_volume(
    volume: BlockVolume,
    patches: Sequence[RepairPatch],
    *,
    valid_node_ids: Collection[str] | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...], frozenset[Vec3]]:
    """展開済み ``BlockVolume`` へ永続 ``RepairPatch`` 列を適用する。

    Returns:
        ``(applied_patch_ids, invalidated_patch_ids, locked_positions)``
    """
    applied: list[str] = []
    invalidated: list[str] = []
    locked_positions: set[Vec3] = set()

    for patch in patches:
        if (
            valid_node_ids is not None
            and patch.target_node_id != "<root>"
            and patch.target_node_id not in valid_node_ids
        ):
            invalidated.append(patch.patch_id)
            continue

        for cell_op in patch.compiled_ops:
            existing_attrs = volume.attributes(cell_op.position)
            attrs = CellAttributes(
                role=existing_attrs.role,
                element=patch.target_node_id,
                face=existing_attrs.face,
                reserved=existing_attrs.reserved,
                owner=existing_attrs.owner,
                source=f"repair_patch:{patch.patch_id}",
                operation="repair_patch",
            )
            if cell_op.op == "remove":
                # 予約チェックを尊重しつつ、同一ノードの修復除去として空気で上書きする
                volume.set(cell_op.position, AIR, attrs)
            else:
                assert cell_op.block_state is not None
                state = BlockState.parse(cell_op.block_state)
                volume.set(cell_op.position, state, attrs)
                if cell_op.lock_state:
                    locked_positions.add(cell_op.position)
        applied.append(patch.patch_id)

    return tuple(applied), tuple(invalidated), frozenset(locked_positions)


def apply_repairs_and_revalidate(
    scene_or_data: SceneIR | Mapping[str, Any],
    *,
    existing_patches: Sequence[RepairPatch] = (),
    decisions: Sequence[RepairDecision | Mapping[str, Any]] = (),
    remove_patch_ids: Collection[str] = (),
    policy: PhysicsPolicy = DEFAULT_PHYSICS_POLICY,
    revision: int = 0,
    initial_report: PhysicsReport | None = None,
    block_index: BlockIndex | None = None,
    validate_blocks: bool = True,
    max_scene_size: Vec3 = DEFAULT_MAX_SCENE_SIZE,
    max_extend_depth: int = 12,
) -> RepairCycleResult:
    """選択された修復差分を永続パッチ化し、必ず「再展開 → AutoStateLinker → 物理再検証」を行う。

    1. 既存 ``existing_patches`` から ``remove_patch_ids`` を除外。
    2. ``decisions`` がある場合、現在の ``PhysicsReport``（未指定なら現行状態で事前検証）から
       各 ``(violation_group_id, option_id)`` を解決して ``RepairPatch`` を生成・マージ。
    3. Scene IR を新規にコンパイル＆展開し、有効な ``repair_patches`` を一括適用。
    4. ``AutoStateLinker`` を実行。
    5. ``PhysicsVerifier`` で物理再検証を実行し、二次違反を含め残存違反を返す。
    """
    compiled = compile_scene(
        scene_or_data,
        validate_blocks=validate_blocks,
        max_scene_size=max_scene_size,
    )
    version = compiled.scene.minecraft_version
    b_index = block_index if block_index is not None else load_block_index(version)
    linker = AutoStateLinker(version=version, block_index=b_index)
    verifier = PhysicsVerifier(
        version=version,
        policy=policy,
        block_index=b_index,
        max_extend_depth=max_extend_depth,
    )

    remove_set = set(remove_patch_ids)
    kept_patches = [p for p in existing_patches if p.patch_id not in remove_set]
    valid_nodes = _collect_compiled_node_ids(compiled)

    parsed_decisions = [
        d if isinstance(d, RepairDecision) else RepairDecision.from_dict(d)
        for d in decisions
    ]

    if parsed_decisions:
        ref_report = initial_report
        if ref_report is None:
            pre_vol = BlockVolume()
            compiled.execute(pre_vol)
            _, _, pre_locked = apply_repair_patches_to_volume(
                pre_vol, kept_patches, valid_node_ids=valid_nodes
            )
            linker.link_block_volume(
                pre_vol,
                locked_positions=pre_locked,
                locked_node_ids=compiled.locked_node_ids,
            )
            ref_report = verifier.verify(
                pre_vol,
                compiled=compiled,
                locked_positions=pre_locked,
                locked_node_ids=compiled.locked_node_ids,
            )

        by_group: dict[str, RepairPatch] = {p.violation_group_id: p for p in kept_patches}
        for dec in parsed_decisions:
            group = ref_report.get_group(dec.violation_group_id)
            if group is None:
                raise BlueprintError(
                    f"指定された violationGroupId が見つかりません: {dec.violation_group_id!r}"
                )
            new_patch = build_repair_patch(
                group, dec.option_id, applied_at_revision=revision
            )
            by_group[new_patch.violation_group_id] = new_patch
        candidate_patches = list(by_group.values())
    else:
        candidate_patches = kept_patches

    # 再展開（永続パッチ適用）→ AutoStateLinker → 物理再検証
    volume = BlockVolume()
    compiled.execute(volume)
    applied_ids, invalidated_ids, patch_locked = apply_repair_patches_to_volume(
        volume, candidate_patches, valid_node_ids=valid_nodes
    )
    invalidated_set = set(invalidated_ids)
    active_patches = tuple(p for p in candidate_patches if p.patch_id not in invalidated_set)

    auto_result = linker.link_block_volume(
        volume,
        locked_positions=patch_locked,
        locked_node_ids=compiled.locked_node_ids,
    )
    report = verifier.verify(
        volume,
        compiled=compiled,
        locked_positions=patch_locked,
        locked_node_ids=compiled.locked_node_ids,
    )

    return RepairCycleResult(
        compiled=compiled,
        volume=volume,
        auto_state_result=auto_result,
        report=report,
        active_patches=active_patches,
        applied_patch_ids=applied_ids,
        invalidated_patch_ids=invalidated_ids,
    )
