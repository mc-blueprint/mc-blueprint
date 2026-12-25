"""v2 同一親モデル 3 経路比較評価ハーネス・メトリクス計測・受入判定・レポート生成。

Layer 2（``src/mcblueprint/v2/``）の Layer 1 非依存制約を守るため、
v1（``make`` / 直接 Blueprint JSON）と v2（MCP 5 ツール）を横断比較する処理は
``src/mcblueprint/evaluation/`` に配置する。
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from mcblueprint.errors import BlueprintError
from mcblueprint.evaluation.v2_cases import (
    DEFAULT_BENCHMARK_POLICY,
    DEFAULT_BENCHMARK_VERSION,
    REPRESENTATIVE_CASES,
    ComparisonCase,
    get_representative_case,
    load_cases_file,
)
from mcblueprint.generator import generate as generate_v1_blueprint
from mcblueprint.importers import read_schematic
from mcblueprint.loader import load_blueprint_dict
from mcblueprint.model.block import BlockState
from mcblueprint.model.vec import Vec3
from mcblueprint.pipeline import make as run_v1_make
from mcblueprint.v2.auto_state import apply_auto_state
from mcblueprint.v2.block_index import FANTASY_TAGS, BlockIndex, load_block_index
from mcblueprint.v2.compiler import CompiledScene, compile_to_block_volume
from mcblueprint.v2.ir import GroupNode, RadialPlaceNode, SceneNode, SpanLayoutNode
from mcblueprint.v2.mcp_server import create_mcp_server
from mcblueprint.v2.physics import PhysicsPolicy, PhysicsReport, PhysicsVerifier
from mcblueprint.v2.repair import deserialize_repair_patches
from mcblueprint.v2.state_store import SceneStateStore
from mcblueprint.validator import validate as validate_v1_blueprint
from mcblueprint.volume import BlockVolume

ComparisonPath = Literal["v1_make", "v1_direct_json", "v2_mcp"]
VALID_COMPARISON_PATHS: tuple[ComparisonPath, ...] = (
    "v1_make",
    "v1_direct_json",
    "v2_mcp",
)
MeasurementMode = Literal["measured", "estimated", "mock"]
CriterionStatus = Literal["passed", "failed", "pending"]
VisualStatus = Literal[
    "pending",
    "v2_superior",
    "tie",
    "v1_superior",
    "direct_json_superior",
    "failed",
]

AIR_IDS = frozenset({"minecraft:air", "minecraft:cave_air", "minecraft:void_air"})
DEFAULT_TOKEN_REDUCTION_RATIO = 0.30


class ApiCallBlockedError(BlueprintError):
    """明示オプトイン（--allow-api-call）なしで外部モデル API を呼ぼうとした際のエラー。"""


class ApiCallLimitError(BlueprintError):
    """設定された最大 API 呼出し回数上限に達した際のエラー。"""


class ApiCostLimitError(ApiCallLimitError):
    """設定された推定費用上限に達した際のエラー。"""


class ApiCallGuard:
    """外部モデル API 呼出しのオプトイン、回数上限および推定費用上限ガード。"""

    def __init__(
        self,
        *,
        allow_api_call: bool = False,
        max_calls: int = 0,
        max_cost_usd: float | None = None,
        initial_calls: int = 0,
        initial_cost_usd: float = 0.0,
    ) -> None:
        if isinstance(allow_api_call, bool) is False:
            raise BlueprintError("allow_api_call は真偽値で指定してください")
        if isinstance(max_calls, bool) or not isinstance(max_calls, int) or max_calls < 0:
            raise BlueprintError("max_calls は 0 以上の整数で指定してください")
        if allow_api_call and max_calls <= 0:
            raise BlueprintError(
                "外部モデル API 呼出しを許可する場合は max_calls に 1 以上を指定してください"
            )
        if max_cost_usd is not None and (
            isinstance(max_cost_usd, bool)
            or not isinstance(max_cost_usd, (int, float))
            or max_cost_usd <= 0
        ):
            raise BlueprintError("max_cost_usd は正の数値で指定してください")
        if (
            isinstance(initial_calls, bool)
            or not isinstance(initial_calls, int)
            or initial_calls < 0
        ):
            raise BlueprintError("initial_calls は 0 以上の整数で指定してください")
        if (
            isinstance(initial_cost_usd, bool)
            or not isinstance(initial_cost_usd, (int, float))
            or initial_cost_usd < 0
        ):
            raise BlueprintError("initial_cost_usd は 0 以上の数値で指定してください")
        self.allow_api_call = allow_api_call
        self.max_calls = max_calls
        self.max_cost_usd = float(max_cost_usd) if max_cost_usd is not None else None
        self.call_count = initial_calls
        self.spent_cost_usd = float(initial_cost_usd)

    def check_and_consume(self, *, label: str = "external_model_api") -> int:
        """API 呼出し 1 回分の許可を検証し、カウンタを進める。"""
        if not self.allow_api_call:
            raise ApiCallBlockedError(
                f"外部モデル API 呼出しは既定で無効です（対象: {label}）。"
                "ユーザー承認後に --allow-api-call と --max-api-calls を明示指定してください。"
            )
        if self.call_count >= self.max_calls:
            raise ApiCallLimitError(
                f"外部モデル API 呼出し上限（{self.max_calls} 回）を超過しました（対象: {label}）。"
            )
        if self.max_cost_usd is not None and self.spent_cost_usd >= self.max_cost_usd:
            raise ApiCostLimitError(
                f"推定費用上限（${self.max_cost_usd:.2f} USD）に到達しました"
                f"（累計 ${self.spent_cost_usd:.4f} USD、対象: {label}）。"
            )
        self.call_count += 1
        return self.call_count

    def record_cost(self, cost_usd: float | None) -> float:
        """実測・推定費用を累計へ加算する。"""
        if cost_usd is not None and cost_usd > 0:
            self.spent_cost_usd = round(self.spent_cost_usd + float(cost_usd), 8)
        return self.spent_cost_usd

    @property
    def remaining_calls(self) -> int:
        if not self.allow_api_call:
            return 0
        return max(0, self.max_calls - self.call_count)

    @property
    def remaining_cost_usd(self) -> float | None:
        if self.max_cost_usd is None:
            return None
        return max(0.0, round(self.max_cost_usd - self.spent_cost_usd, 8))


@dataclass(frozen=True, slots=True)
class WorldviewMetrics:
    """世界観不整合ブロック混入の計測結果。"""

    allow_fantasy: bool
    disallowed_block_types: tuple[str, ...]
    disallowed_block_type_count: int
    disallowed_cell_count: int
    per_block_counts: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowFantasy": self.allow_fantasy,
            "disallowedBlockTypes": list(self.disallowed_block_types),
            "disallowedBlockTypeCount": self.disallowed_block_type_count,
            "disallowedCellCount": self.disallowed_cell_count,
            "perBlockCounts": dict(self.per_block_counts),
        }


@dataclass(frozen=True, slots=True)
class PhysicsMetrics:
    """対象 PhysicsPolicy 下の物理検証計測結果。"""

    policy: PhysicsPolicy
    checked_cells: int
    violation_group_count: int
    violation_cell_count: int
    is_valid: bool
    unverified_scope_count: int
    violation_codes: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy": self.policy,
            "checkedCells": self.checked_cells,
            "violationGroupCount": self.violation_group_count,
            "violationCellCount": self.violation_cell_count,
            "isValid": self.is_valid,
            "unverifiedScopeCount": self.unverified_scope_count,
            "violationCodes": dict(self.violation_codes),
        }


@dataclass(frozen=True, slots=True)
class RepetitionMetrics:
    """反復ずれ・構造規則性の計測結果。"""

    mode: str
    applicable: bool
    drift_count: int
    span_diagnostic_errors: int
    slot_mismatch_count: int
    symmetry_mismatch_cells: int
    symmetry_ratio: float | None
    details: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "applicable": self.applicable,
            "driftCount": self.drift_count,
            "spanDiagnosticErrors": self.span_diagnostic_errors,
            "slotMismatchCount": self.slot_mismatch_count,
            "symmetryMismatchCells": self.symmetry_mismatch_cells,
            "symmetryRatio": self.symmetry_ratio,
            "details": list(self.details),
        }


@dataclass(frozen=True, slots=True)
class SizeMetrics:
    """宣言サイズと実寸の整合計測結果。"""

    declared_size: tuple[int, int, int] | None
    actual_size: tuple[int, int, int]
    non_air_cells: int
    size_mismatch: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "declaredSize": list(self.declared_size) if self.declared_size is not None else None,
            "actualSize": list(self.actual_size),
            "nonAirCells": self.non_air_cells,
            "sizeMismatch": self.size_mismatch,
        }


@dataclass(frozen=True, slots=True)
class EfficiencyMetrics:
    """トークン・コスト・往復回数・所要時間・実使用モデルの記録。"""

    input_tokens: int | None = None
    output_tokens: int | None = None
    thoughts_tokens: int | None = None
    cached_input_tokens: int | None = None
    cache_creation_tokens: int | None = None
    image_tokens: int | None = None
    api_calls: int | None = None
    round_trips: int | None = None
    error_fix_round_trips: int | None = None
    elapsed_ms: float | None = None
    actual_model: str | None = None
    actual_effort: str | None = None
    estimated_cost_usd: float | None = None
    cost_status: Literal["measured", "estimated", "not-collected"] | None = None
    measurement_mode: MeasurementMode = "mock"

    @property
    def total_tokens(self) -> int | None:
        if self.input_tokens is None or self.output_tokens is None:
            return None
        return self.input_tokens + self.output_tokens

    def to_dict(self) -> dict[str, Any]:
        return {
            "inputTokens": self.input_tokens,
            "outputTokens": self.output_tokens,
            "thoughtsTokens": self.thoughts_tokens,
            "totalTokens": self.total_tokens,
            "cachedInputTokens": self.cached_input_tokens,
            "cacheCreationTokens": self.cache_creation_tokens,
            "imageTokens": self.image_tokens,
            "apiCalls": self.api_calls,
            "roundTrips": self.round_trips,
            "errorFixRoundTrips": self.error_fix_round_trips,
            "elapsedMs": self.elapsed_ms,
            "actualModel": self.actual_model,
            "actualEffort": self.actual_effort,
            "estimatedCostUsd": self.estimated_cost_usd,
            "costStatus": self.cost_status,
            "measurementMode": self.measurement_mode,
        }


@dataclass(frozen=True, slots=True)
class VisualEvaluation:
    """ユーザー目視による造形・配色品質評価（未実施を合格扱いしない）。"""

    status: VisualStatus = "pending"
    vs_v1_make: Literal["pending", "v2_superior", "tie", "v1_superior"] = "pending"
    vs_v1_direct_json: Literal["pending", "v2_superior", "tie", "v1_direct_json_superior"] = (
        "pending"
    )
    reviewer: str | None = None
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "vsV1Make": self.vs_v1_make,
            "vsV1DirectJson": self.vs_v1_direct_json,
            "reviewer": self.reviewer,
            "notes": self.notes,
        }


@dataclass(frozen=True, slots=True)
class PathEvaluationResult:
    """単一課題・単一経路の計測結果。"""

    case_id: str
    path: ComparisonPath
    minecraft_version: str
    succeeded: bool
    error: str | None
    worldview: WorldviewMetrics | None
    physics: PhysicsMetrics | None
    repetition: RepetitionMetrics | None
    size: SizeMetrics | None
    efficiency: EfficiencyMetrics

    def to_dict(self) -> dict[str, Any]:
        return {
            "caseId": self.case_id,
            "path": self.path,
            "minecraftVersion": self.minecraft_version,
            "succeeded": self.succeeded,
            "error": self.error,
            "worldview": self.worldview.to_dict() if self.worldview else None,
            "physics": self.physics.to_dict() if self.physics else None,
            "repetition": self.repetition.to_dict() if self.repetition else None,
            "size": self.size.to_dict() if self.size else None,
            "efficiency": self.efficiency.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class CriterionCheck:
    """§4 成功基準の個別判定結果。"""

    criterion_id: str
    label: str
    status: CriterionStatus
    summary: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "criterionId": self.criterion_id,
            "label": self.label,
            "status": self.status,
            "summary": self.summary,
            "details": dict(self.details),
        }


@dataclass(frozen=True, slots=True)
class AcceptanceDecision:
    """代表課題全体の受入判定結果。"""

    overall_status: CriterionStatus
    criteria: tuple[CriterionCheck, ...]
    pending_reasons: tuple[str, ...]
    failed_reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "overallStatus": self.overall_status,
            "criteria": [c.to_dict() for c in self.criteria],
            "pendingReasons": list(self.pending_reasons),
            "failedReasons": list(self.failed_reasons),
        }


# --- 共通メトリクス計測器 -----------------------------------------------------


def measure_worldview(
    volume: BlockVolume,
    *,
    version: str = DEFAULT_BENCHMARK_VERSION,
    allow_fantasy: bool = False,
    block_index: BlockIndex | None = None,
) -> WorldviewMetrics:
    """BlockIndex の NETHER / END_FANTASY タグにより世界観不整合ブロック混入を計測する。"""
    index = block_index or load_block_index(version)
    counts: Counter[str] = Counter()
    if not allow_fantasy:
        for _, state in volume:
            if state.id in AIR_IDS:
                continue
            rec = index.get(state.id)
            if rec is None:
                continue
            if any(tag in FANTASY_TAGS for tag in rec.context_tags):
                counts[state.id] += 1
    disallowed_types = tuple(sorted(counts))
    return WorldviewMetrics(
        allow_fantasy=allow_fantasy,
        disallowed_block_types=disallowed_types,
        disallowed_block_type_count=len(disallowed_types),
        disallowed_cell_count=sum(counts.values()),
        per_block_counts=dict(sorted(counts.items())),
    )


def measure_physics(
    volume: BlockVolume,
    *,
    version: str = DEFAULT_BENCHMARK_VERSION,
    policy: PhysicsPolicy = DEFAULT_BENCHMARK_POLICY,
    block_index: BlockIndex | None = None,
    compiled: CompiledScene | None = None,
) -> tuple[PhysicsMetrics, PhysicsReport]:
    """PhysicsVerifier により同一基準で物理違反グループ数・違反セル数を計測する。"""
    verifier = PhysicsVerifier(
        version=version,
        policy=policy,
        block_index=block_index or load_block_index(version),
    )
    report = verifier.verify(volume, compiled=compiled, generate_options=False)
    code_counts: Counter[str] = Counter()
    for group in report.violation_groups:
        code_counts[group.violation_code] += group.count
    metrics = PhysicsMetrics(
        policy=policy,
        checked_cells=report.checked_cells,
        violation_group_count=len(report.violation_groups),
        violation_cell_count=report.violation_count,
        is_valid=report.is_valid,
        unverified_scope_count=sum(n.count for n in report.unverified_scope),
        violation_codes=dict(sorted(code_counts.items())),
    )
    return metrics, report


def _collect_span_nodes(nodes: Sequence[SceneNode]) -> list[SpanLayoutNode]:
    found: list[SpanLayoutNode] = []
    for node in nodes:
        if isinstance(node, SpanLayoutNode):
            found.append(node)
            found.extend(_collect_span_nodes(node.bay))
            for ops in node.slot_overrides.values():
                found.extend(_collect_span_nodes(ops))
        elif isinstance(node, (GroupNode, RadialPlaceNode)):
            found.extend(_collect_span_nodes(node.children))
    return found


def _measure_span_slot_consistency(compiled: CompiledScene) -> tuple[int, list[str]]:
    """コンパイル済み SpanLayout の通常ベイ展開結果に揺らぎ・ずれがないか検証する。"""
    span_nodes = _collect_span_nodes(compiled.scene.nodes)
    if not span_nodes:
        return 0, []

    bay_ops: dict[tuple[str, str, int], list[tuple[Vec3, Vec3, str]]] = {}
    for op in compiled.operations:
        marker = "#bay["
        if marker not in op.path:
            continue
        prefix, rest = op.path.split(marker, 1)
        idx_str, _, _ = rest.partition("]")
        if not idx_str.isdigit():
            continue
        bay_ops.setdefault((prefix, op.root_node_id, int(idx_str)), []).append(
            (op.box.min, op.box.max, op.state.id)
        )

    by_span: dict[tuple[str, str], dict[int, list[tuple[Vec3, Vec3, str]]]] = {}
    for (prefix, root_id, bay_idx), ops in bay_ops.items():
        by_span.setdefault((prefix, root_id), {})[bay_idx] = ops

    span_by_id = {span.meta.node_id: span for span in span_nodes}

    mismatches = 0
    details: list[str] = []
    for (prefix, root_id), bays in sorted(by_span.items()):
        if len(bays) <= 1:
            continue
        normalized_signatures: dict[int, tuple[tuple[int, int, int, int, int, int, str], ...]] = {}
        for bay_idx, ops in sorted(bays.items()):
            min_x = min(bmin.x for bmin, _, _ in ops)
            min_y = min(bmin.y for bmin, _, _ in ops)
            min_z = min(bmin.z for bmin, _, _ in ops)
            sig = tuple(
                sorted(
                    (
                        bmin.x - min_x,
                        bmin.y - min_y,
                        bmin.z - min_z,
                        bmax.x - min_x,
                        bmax.y - min_y,
                        bmax.z - min_z,
                        block_id,
                    )
                    for bmin, bmax, block_id in ops
                )
            )
            normalized_signatures[bay_idx] = sig
        counts = Counter(normalized_signatures.values())
        dominant_sig, _ = counts.most_common(1)[0]
        # 明示的な slotOverrides は仕様通りの上書きのため反復ずれから除外する。
        override_slots: set[int] = set()
        span = span_by_id.get(root_id)
        if span is not None:
            total_bays = len(bays)
            for key in span.slot_overrides:
                if key == "first":
                    override_slots.add(0)
                elif key == "last":
                    override_slots.add(total_bays - 1)
                elif key == "center" and total_bays % 2 == 1:
                    override_slots.add(total_bays // 2)
                elif key.isdigit():
                    override_slots.add(int(key))
        for bay_idx, sig in sorted(normalized_signatures.items()):
            if bay_idx in override_slots:
                continue
            if sig != dominant_sig:
                mismatches += 1
                details.append(f"{prefix}#bay[{bay_idx}]: 通常ベイとの反復パターン不一致")
    return mismatches, details


def _measure_volume_symmetry(
    volume: BlockVolume,
    mode: str,
) -> tuple[int, float | None, list[str]]:
    """SpanLayout メタデータを持たない経路（v1 等）向けに構造対称性のずれを計測する。"""
    bounds = volume.bounds()
    if bounds is None:
        return 0, None, []

    non_air: dict[Vec3, BlockState] = {
        pos: state for pos, state in volume if state.id not in AIR_IDS
    }
    if not non_air:
        return 0, None, []

    min_x, max_x = bounds.min.x, bounds.max.x
    min_z, max_z = bounds.min.z, bounds.max.z
    checked = 0
    mismatched = 0

    if mode == "span_or_x_symmetry":
        for pos, state in non_air.items():
            mirror_x = min_x + max_x - pos.x
            if pos.x > mirror_x:
                continue
            checked += 1
            other = non_air.get(Vec3(mirror_x, pos.y, pos.z))
            if other is None or other.id != state.id:
                mismatched += 1
    elif mode in ("span_or_radial_symmetry", "span_or_perimeter_symmetry"):
        for pos, state in non_air.items():
            mirror_x = min_x + max_x - pos.x
            mirror_z = min_z + max_z - pos.z
            checked += 2
            other_x = non_air.get(Vec3(mirror_x, pos.y, pos.z))
            other_z = non_air.get(Vec3(pos.x, pos.y, mirror_z))
            if other_x is None or other_x.id != state.id:
                mismatched += 1
            if other_z is None or other_z.id != state.id:
                mismatched += 1
    else:
        return 0, None, []

    ratio = round(1.0 - (mismatched / checked), 4) if checked else 1.0
    details = (
        [f"対称性不一致セル: {mismatched}/{checked} (一致率 {ratio:.2%})"] if mismatched else []
    )
    return mismatched, ratio, details


def measure_repetition(
    volume: BlockVolume,
    *,
    mode: str,
    compiled: CompiledScene | None = None,
) -> RepetitionMetrics:
    """反復ずれ・規則性指標を計測する。"""
    if mode == "none":
        return RepetitionMetrics(
            mode=mode,
            applicable=False,
            drift_count=0,
            span_diagnostic_errors=0,
            slot_mismatch_count=0,
            symmetry_mismatch_cells=0,
            symmetry_ratio=None,
        )

    span_diag_errors = 0
    slot_mismatches = 0
    details: list[str] = []

    if compiled is not None:
        for diag in compiled.diagnostics:
            if diag.severity == "error" and (
                "SPAN" in diag.code.upper() or "REMAINDER" in diag.code.upper()
            ):
                span_diag_errors += 1
                details.append(f"{diag.code}: {diag.message}")
        slot_mismatches, slot_details = _measure_span_slot_consistency(compiled)
        details.extend(slot_details)
        has_span_or_radial = bool(_collect_span_nodes(compiled.scene.nodes)) or any(
            isinstance(node, RadialPlaceNode) for node in compiled.scene.nodes
        )
        if has_span_or_radial:
            drift = span_diag_errors + slot_mismatches
            return RepetitionMetrics(
                mode=mode,
                applicable=True,
                drift_count=drift,
                span_diagnostic_errors=span_diag_errors,
                slot_mismatch_count=slot_mismatches,
                symmetry_mismatch_cells=0,
                symmetry_ratio=1.0 if drift == 0 else None,
                details=tuple(details),
            )

    sym_mismatches, sym_ratio, sym_details = _measure_volume_symmetry(volume, mode)
    details.extend(sym_details)
    drift = span_diag_errors + slot_mismatches + sym_mismatches
    return RepetitionMetrics(
        mode=mode,
        applicable=True,
        drift_count=drift,
        span_diagnostic_errors=span_diag_errors,
        slot_mismatch_count=slot_mismatches,
        symmetry_mismatch_cells=sym_mismatches,
        symmetry_ratio=sym_ratio,
        details=tuple(details),
    )


def measure_size(
    volume: BlockVolume,
    *,
    declared_size: tuple[int, int, int] | None,
) -> SizeMetrics:
    """ボリューム実寸と宣言サイズの整合性を計測する。"""
    bounds = volume.bounds()
    non_air_cells = sum(1 for _, state in volume if state.id not in AIR_IDS)
    if bounds is None:
        actual = (0, 0, 0)
        mismatch = declared_size is not None and non_air_cells == 0
        return SizeMetrics(
            declared_size=declared_size,
            actual_size=actual,
            non_air_cells=0,
            size_mismatch=mismatch,
        )
    actual = (bounds.size.x, bounds.size.y, bounds.size.z)
    mismatch = False
    if declared_size is not None:
        dx, dy, dz = declared_size
        if (
            bounds.min.x < 0
            or bounds.min.y < 0
            or bounds.min.z < 0
            or bounds.max.x >= dx
            or bounds.max.y >= dy
            or bounds.max.z >= dz
            or actual[0] > dx
            or actual[1] > dy
            or actual[2] > dz
        ):
            mismatch = True
    return SizeMetrics(
        declared_size=declared_size,
        actual_size=actual,
        non_air_cells=non_air_cells,
        size_mismatch=mismatch,
    )


def evaluate_volume(
    case: ComparisonCase,
    path: ComparisonPath,
    volume: BlockVolume,
    *,
    efficiency: EfficiencyMetrics | None = None,
    compiled: CompiledScene | None = None,
    declared_size: tuple[int, int, int] | None = None,
    block_index: BlockIndex | None = None,
) -> PathEvaluationResult:
    """生成済みボリュームに対し、全経路共通の決定論的メトリクスを計測する。"""
    index = block_index or load_block_index(case.minecraft_version)
    worldview = measure_worldview(
        volume,
        version=case.minecraft_version,
        allow_fantasy=case.allow_fantasy,
        block_index=index,
    )
    physics, _ = measure_physics(
        volume,
        version=case.minecraft_version,
        policy=case.physics_policy,
        block_index=index,
        compiled=compiled,
    )
    repetition = measure_repetition(
        volume,
        mode=case.repetition_check_mode,
        compiled=compiled,
    )
    size = measure_size(
        volume,
        declared_size=declared_size if declared_size is not None else case.expected_size,
    )
    return PathEvaluationResult(
        case_id=case.case_id,
        path=path,
        minecraft_version=case.minecraft_version,
        succeeded=True,
        error=None,
        worldview=worldview,
        physics=physics,
        repetition=repetition,
        size=size,
        efficiency=efficiency or EfficiencyMetrics(),
    )


# --- 3 経路評価ランナー -------------------------------------------------------


def evaluate_v1_make_spec(
    case: ComparisonCase,
    buildspec: Mapping[str, Any],
    *,
    efficiency: EfficiencyMetrics | None = None,
    block_index: BlockIndex | None = None,
) -> PathEvaluationResult:
    """v1_make 経路: BuildSpec を ``make`` で生成し共通メトリクスで評価する。"""
    start = time.monotonic()
    spec_payload = copy.deepcopy(dict(buildspec))
    spec_payload.setdefault("minecraftVersion", case.minecraft_version)
    try:
        with tempfile.TemporaryDirectory(prefix="mcb-eval-v1make-") as tmp:
            tmp_dir = Path(tmp)
            spec_path = tmp_dir / f"{case.case_id}.json"
            out_path = tmp_dir / f"{case.case_id}.schem"
            spec_path.write_text(
                json.dumps(spec_payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            make_result = run_v1_make(
                spec_path,
                output=out_path,
                overrides=["preview.enabled=false"],
                project_dir=tmp_dir,
                user_config=tmp_dir / "no-user-config.yaml",
            )
            imported = read_schematic(make_result.output)
            elapsed_ms = round((time.monotonic() - start) * 1000.0, 2)
            eff = efficiency or EfficiencyMetrics(elapsed_ms=elapsed_ms, measurement_mode="mock")
            if eff.elapsed_ms is None:
                eff = replace(eff, elapsed_ms=elapsed_ms)
            return evaluate_volume(
                case,
                "v1_make",
                imported.volume,
                efficiency=eff,
                block_index=block_index,
            )
    except Exception as exc:
        elapsed_ms = round((time.monotonic() - start) * 1000.0, 2)
        return PathEvaluationResult(
            case_id=case.case_id,
            path="v1_make",
            minecraft_version=case.minecraft_version,
            succeeded=False,
            error=str(exc),
            worldview=None,
            physics=None,
            repetition=None,
            size=None,
            efficiency=efficiency
            or EfficiencyMetrics(elapsed_ms=elapsed_ms, measurement_mode="mock"),
        )


def evaluate_v1_direct_json(
    case: ComparisonCase,
    blueprint_doc: Mapping[str, Any],
    *,
    efficiency: EfficiencyMetrics | None = None,
    block_index: BlockIndex | None = None,
) -> PathEvaluationResult:
    """v1_direct_json 経路: 直接 Blueprint JSON を検証・生成し共通メトリクスで評価する。"""
    start = time.monotonic()
    doc = copy.deepcopy(dict(blueprint_doc))
    doc.setdefault("formatVersion", 1)
    doc.setdefault("minecraftVersion", case.minecraft_version)
    try:
        errors = validate_v1_blueprint(doc)
        if errors:
            msg = "; ".join(f"{e.path}: {e.message}" for e in errors[:5])
            raise BlueprintError(f"Blueprint 検証エラー: {msg}")
        blueprint = load_blueprint_dict(doc)
        volume = generate_v1_blueprint(blueprint, seed=case.seed)
        elapsed_ms = round((time.monotonic() - start) * 1000.0, 2)
        eff = efficiency or EfficiencyMetrics(elapsed_ms=elapsed_ms, measurement_mode="mock")
        if eff.elapsed_ms is None:
            eff = replace(eff, elapsed_ms=elapsed_ms)
        return evaluate_volume(
            case,
            "v1_direct_json",
            volume,
            efficiency=eff,
            block_index=block_index,
        )
    except Exception as exc:
        elapsed_ms = round((time.monotonic() - start) * 1000.0, 2)
        return PathEvaluationResult(
            case_id=case.case_id,
            path="v1_direct_json",
            minecraft_version=case.minecraft_version,
            succeeded=False,
            error=str(exc),
            worldview=None,
            physics=None,
            repetition=None,
            size=None,
            efficiency=efficiency
            or EfficiencyMetrics(elapsed_ms=elapsed_ms, measurement_mode="mock"),
        )


def evaluate_v2_mcp_scene(
    case: ComparisonCase,
    scene_doc: Mapping[str, Any],
    *,
    repair_decisions: Sequence[Mapping[str, Any]] = (),
    auto_apply_repairs: bool = False,
    efficiency: EfficiencyMetrics | None = None,
    block_index: BlockIndex | None = None,
) -> PathEvaluationResult:
    """v2_mcp 経路: MCP サーバー（apply_scene → 必要時 apply_repairs）経由で実行し評価する。"""
    start = time.monotonic()
    doc = copy.deepcopy(dict(scene_doc))
    doc["minecraftVersion"] = case.minecraft_version
    doc.setdefault("formatVersion", 2)
    try:
        with tempfile.TemporaryDirectory(prefix="mcb-eval-v2mcp-") as tmp:
            tmp_dir = Path(tmp)
            state_dir = tmp_dir / "state"
            export_dir = tmp_dir / "export"
            server = create_mcp_server(state_dir, export_dir)

            async def _run_mcp() -> tuple[str, int]:
                apply_res = await server.call_tool(
                    "apply_scene",
                    {
                        "expectedRevision": 0,
                        "scene": doc,
                        "minecraftVersion": case.minecraft_version,
                        "physicsPolicy": case.physics_policy,
                    },
                )
                if apply_res.isError:
                    raise BlueprintError(f"apply_scene 失敗: {apply_res.structuredContent}")
                payload = apply_res.structuredContent or {}
                build_id = str(payload["buildId"])
                revision = int(payload["revision"])
                decisions: list[dict[str, Any]] = [dict(d) for d in repair_decisions]
                if not decisions and auto_apply_repairs:
                    groups = payload.get("violationGroups", [])
                    for _ in range(3):
                        if not groups:
                            break
                        round_decisions: list[dict[str, Any]] = []
                        for group in groups:
                            options = group.get("options", [])
                            if not options:
                                continue
                            # 造形維持を優先（e: 下構造延長 → b: 補助支持 → d: 置換 → 先頭）
                            chosen = next(
                                (
                                    opt
                                    for code in ("e", "b", "d", "a")
                                    for opt in options
                                    if opt.get("code") == code
                                ),
                                options[0],
                            )
                            round_decisions.append(
                                {
                                    "violationGroupId": group["violationGroupId"],
                                    "optionId": chosen["optionId"],
                                }
                            )
                        if not round_decisions:
                            break
                        rep_res = await server.call_tool(
                            "apply_repairs",
                            {
                                "buildId": build_id,
                                "expectedRevision": revision,
                                "decisions": round_decisions,
                            },
                        )
                        if rep_res.isError:
                            raise BlueprintError(f"apply_repairs 失敗: {rep_res.structuredContent}")
                        rep_payload = rep_res.structuredContent or {}
                        revision = int(rep_payload["revision"])
                        groups = rep_payload.get("remainingViolationGroups", [])
                elif decisions:
                    rep_res = await server.call_tool(
                        "apply_repairs",
                        {
                            "buildId": build_id,
                            "expectedRevision": revision,
                            "decisions": decisions,
                        },
                    )
                    if rep_res.isError:
                        raise BlueprintError(f"apply_repairs 失敗: {rep_res.structuredContent}")
                    revision = int((rep_res.structuredContent or {})["revision"])
                return build_id, revision

            build_id, revision = asyncio.run(_run_mcp())
            store = SceneStateStore(state_dir)
            state = store.load(build_id, revision)
            if state is None:
                raise BlueprintError("MCP 保存状態の読込に失敗しました")

            compiled, volume = compile_to_block_volume(state.scene)
            if state.repair_patches:
                from mcblueprint.v2.repair import apply_repair_patches_to_volume

                patches = deserialize_repair_patches(state.repair_patches)
                apply_repair_patches_to_volume(volume, patches)
            apply_auto_state(volume, version=case.minecraft_version)

            declared_size = (
                (compiled.scene.size.x, compiled.scene.size.y, compiled.scene.size.z)
                if compiled.scene.size is not None
                else case.expected_size
            )
            elapsed_ms = round((time.monotonic() - start) * 1000.0, 2)
            eff = efficiency or EfficiencyMetrics(elapsed_ms=elapsed_ms, measurement_mode="mock")
            if eff.elapsed_ms is None:
                eff = replace(eff, elapsed_ms=elapsed_ms)
            return evaluate_volume(
                case,
                "v2_mcp",
                volume,
                efficiency=eff,
                compiled=compiled,
                declared_size=declared_size,
                block_index=block_index,
            )
    except Exception as exc:
        elapsed_ms = round((time.monotonic() - start) * 1000.0, 2)
        return PathEvaluationResult(
            case_id=case.case_id,
            path="v2_mcp",
            minecraft_version=case.minecraft_version,
            succeeded=False,
            error=str(exc),
            worldview=None,
            physics=None,
            repetition=None,
            size=None,
            efficiency=efficiency
            or EfficiencyMetrics(elapsed_ms=elapsed_ms, measurement_mode="mock"),
        )


# --- 成功基準判定 -------------------------------------------------------------


def evaluate_acceptance(
    cases: Sequence[ComparisonCase],
    results: Sequence[PathEvaluationResult],
    visual_evaluations: Mapping[str, VisualEvaluation] | None = None,
    *,
    min_output_token_reduction_ratio: float = DEFAULT_TOKEN_REDUCTION_RATIO,
    allow_mock_efficiency: bool = False,
) -> AcceptanceDecision:
    """requirements.md §4.2 の成功基準を自動照合し、達成／未達／未確定を判定する。"""
    by_key: dict[tuple[str, ComparisonPath], PathEvaluationResult] = {
        (res.case_id, res.path): res for res in results
    }
    visuals = visual_evaluations or {}
    criteria: list[CriterionCheck] = []

    # 1. 世界観不整合ブロック混入 0 件（v2 経路）
    wv_missing: list[str] = []
    wv_failures: dict[str, int] = {}
    for case in cases:
        res = by_key.get((case.case_id, "v2_mcp"))
        if res is None or not res.succeeded or res.worldview is None:
            wv_missing.append(case.case_id)
        elif res.worldview.disallowed_cell_count > 0:
            wv_failures[case.case_id] = res.worldview.disallowed_cell_count
    if wv_failures:
        criteria.append(
            CriterionCheck(
                criterion_id="worldview_zero",
                label="世界観不整合ブロック混入 0 件",
                status="failed",
                summary=f"許可外ファンタジーブロックが検出されました: {wv_failures}",
                details={"failures": wv_failures},
            )
        )
    elif wv_missing:
        criteria.append(
            CriterionCheck(
                criterion_id="worldview_zero",
                label="世界観不整合ブロック混入 0 件",
                status="pending",
                summary=f"v2 経路の未計測課題があります: {wv_missing}",
                details={"missingCases": wv_missing},
            )
        )
    else:
        criteria.append(
            CriterionCheck(
                criterion_id="worldview_zero",
                label="世界観不整合ブロック混入 0 件",
                status="passed",
                summary=f"全 {len(cases)} 課題で世界観不整合ブロック混入 0 件を確認。",
            )
        )

    # 2. 反復ずれ 0 件（v2 経路）
    rep_missing: list[str] = []
    rep_failures: dict[str, int] = {}
    for case in cases:
        res = by_key.get((case.case_id, "v2_mcp"))
        if res is None or not res.succeeded or res.repetition is None:
            rep_missing.append(case.case_id)
        elif res.repetition.drift_count > 0:
            rep_failures[case.case_id] = res.repetition.drift_count
    if rep_failures:
        criteria.append(
            CriterionCheck(
                criterion_id="repetition_zero",
                label="反復ずれ 0 件",
                status="failed",
                summary=f"反復ずれが検出されました: {rep_failures}",
                details={"failures": rep_failures},
            )
        )
    elif rep_missing:
        criteria.append(
            CriterionCheck(
                criterion_id="repetition_zero",
                label="反復ずれ 0 件",
                status="pending",
                summary=f"v2 経路の未計測課題があります: {rep_missing}",
                details={"missingCases": rep_missing},
            )
        )
    else:
        criteria.append(
            CriterionCheck(
                criterion_id="repetition_zero",
                label="反復ずれ 0 件",
                status="passed",
                summary=f"全 {len(cases)} 課題で反復ずれ 0 件を確認。",
            )
        )

    # 3. 対象 PhysicsPolicy 物理違反 0 件（v2 経路）
    phy_missing: list[str] = []
    phy_failures: dict[str, int] = {}
    for case in cases:
        res = by_key.get((case.case_id, "v2_mcp"))
        if res is None or not res.succeeded or res.physics is None:
            phy_missing.append(case.case_id)
        elif res.physics.violation_cell_count > 0:
            phy_failures[case.case_id] = res.physics.violation_cell_count
    if phy_failures:
        criteria.append(
            CriterionCheck(
                criterion_id="physics_zero",
                label="対象 PhysicsPolicy 物理違反 0 件",
                status="failed",
                summary=f"物理違反が検出されました: {phy_failures}",
                details={"failures": phy_failures},
            )
        )
    elif phy_missing:
        criteria.append(
            CriterionCheck(
                criterion_id="physics_zero",
                label="対象 PhysicsPolicy 物理違反 0 件",
                status="pending",
                summary=f"v2 経路の未計測課題があります: {phy_missing}",
                details={"missingCases": phy_missing},
            )
        )
    else:
        criteria.append(
            CriterionCheck(
                criterion_id="physics_zero",
                label="対象 PhysicsPolicy 物理違反 0 件",
                status="passed",
                summary=f"全 {len(cases)} 課題で物理違反 0 件を確認。",
            )
        )

    # 4. 宣言 size と実寸の不整合 0 件（v2 経路）
    size_missing: list[str] = []
    size_failures: list[str] = []
    for case in cases:
        res = by_key.get((case.case_id, "v2_mcp"))
        if res is None or not res.succeeded or res.size is None:
            size_missing.append(case.case_id)
        elif res.size.size_mismatch:
            size_failures.append(case.case_id)
    if size_failures:
        criteria.append(
            CriterionCheck(
                criterion_id="size_consistent",
                label="宣言サイズと実寸の整合",
                status="failed",
                summary=f"宣言サイズ不整合が検出されました: {size_failures}",
                details={"failures": size_failures},
            )
        )
    elif size_missing:
        criteria.append(
            CriterionCheck(
                criterion_id="size_consistent",
                label="宣言サイズと実寸の整合",
                status="pending",
                summary=f"v2 経路の未計測課題があります: {size_missing}",
                details={"missingCases": size_missing},
            )
        )
    else:
        criteria.append(
            CriterionCheck(
                criterion_id="size_consistent",
                label="宣言サイズと実寸の整合",
                status="passed",
                summary=f"全 {len(cases)} 課題で宣言サイズ整合を確認。",
            )
        )

    # 5. トークン大幅削減（同一親モデルの v1_direct_json vs v2_mcp）
    direct_out_total = 0
    v2_out_total = 0
    unmeasured_cases: list[str] = []
    for case in cases:
        d_res = by_key.get((case.case_id, "v1_direct_json"))
        v_res = by_key.get((case.case_id, "v2_mcp"))
        if d_res is None or v_res is None or not d_res.succeeded or not v_res.succeeded:
            unmeasured_cases.append(case.case_id)
            continue
        d_eff = d_res.efficiency
        v_eff = v_res.efficiency
        if (
            d_eff.output_tokens is None
            or v_eff.output_tokens is None
            or (
                not allow_mock_efficiency
                and (d_eff.measurement_mode != "measured" or v_eff.measurement_mode != "measured")
            )
        ):
            unmeasured_cases.append(case.case_id)
            continue
        direct_out_total += d_eff.output_tokens
        v2_out_total += v_eff.output_tokens

    if unmeasured_cases:
        criteria.append(
            CriterionCheck(
                criterion_id="token_reduction",
                label="直接 Blueprint JSON 比での出力トークン大幅削減",
                status="pending",
                summary=(
                    f"実測トークン未取得の課題があるため未確定です: {unmeasured_cases}"
                ),
                details={"unmeasuredCases": unmeasured_cases},
            )
        )
    elif direct_out_total <= 0:
        criteria.append(
            CriterionCheck(
                criterion_id="token_reduction",
                label="直接 Blueprint JSON 比での出力トークン大幅削減",
                status="failed",
                summary="直接 Blueprint JSON 経路の出力トークン合計が 0 以下です。",
            )
        )
    else:
        reduction = round(1.0 - (v2_out_total / direct_out_total), 4)
        if reduction >= min_output_token_reduction_ratio:
            criteria.append(
                CriterionCheck(
                    criterion_id="token_reduction",
                    label="直接 Blueprint JSON 比での出力トークン大幅削減",
                    status="passed",
                    summary=(
                        f"出力トークン削減率 {reduction:.1%} "
                        f"（直接JSON {direct_out_total} → v2 MCP {v2_out_total}、"
                        f"基準 {min_output_token_reduction_ratio:.0%} 以上）を達成。"
                    ),
                    details={
                        "directOutputTokens": direct_out_total,
                        "v2OutputTokens": v2_out_total,
                        "reductionRatio": reduction,
                        "thresholdRatio": min_output_token_reduction_ratio,
                    },
                )
            )
        else:
            criteria.append(
                CriterionCheck(
                    criterion_id="token_reduction",
                    label="直接 Blueprint JSON 比での出力トークン大幅削減",
                    status="failed",
                    summary=(
                        f"出力トークン削減率 {reduction:.1%} が基準 "
                        f"{min_output_token_reduction_ratio:.0%} 未満です "
                        f"（直接JSON {direct_out_total} → v2 MCP {v2_out_total}）。"
                    ),
                    details={
                        "directOutputTokens": direct_out_total,
                        "v2OutputTokens": v2_out_total,
                        "reductionRatio": reduction,
                        "thresholdRatio": min_output_token_reduction_ratio,
                    },
                )
            )

    # 6. ユーザー目視品質評価（未実施を合格扱いにしない）
    vis_pending: list[str] = []
    vis_failed: list[str] = []
    for case in cases:
        vis = visuals.get(case.case_id, VisualEvaluation())
        if (
            vis.status == "pending"
            or vis.vs_v1_make == "pending"
            or vis.vs_v1_direct_json == "pending"
        ):
            vis_pending.append(case.case_id)
        elif (
            vis.status in ("v1_superior", "direct_json_superior", "failed")
            or vis.vs_v1_make != "v2_superior"
            or vis.vs_v1_direct_json not in ("v2_superior", "tie")
        ):
            vis_failed.append(case.case_id)
    if vis_failed:
        criteria.append(
            CriterionCheck(
                criterion_id="visual_quality",
                label="目視品質優位（v1 make 優位・直接 JSON 同等以上）",
                status="failed",
                summary=f"目視品質基準を満たさない課題があります: {vis_failed}",
                details={"failedCases": vis_failed},
            )
        )
    elif vis_pending:
        criteria.append(
            CriterionCheck(
                criterion_id="visual_quality",
                label="目視品質優位（v1 make 優位・直接 JSON 同等以上）",
                status="pending",
                summary=f"ユーザー目視評価待ちの課題があります: {vis_pending}",
                details={"pendingCases": vis_pending},
            )
        )
    else:
        criteria.append(
            CriterionCheck(
                criterion_id="visual_quality",
                label="目視品質優位（v1 make 優位・直接 JSON 同等以上）",
                status="passed",
                summary=f"全 {len(cases)} 課題で目視品質基準を達成。",
            )
        )

    failed_reasons = tuple(c.summary for c in criteria if c.status == "failed")
    pending_reasons = tuple(c.summary for c in criteria if c.status == "pending")
    if failed_reasons:
        overall: CriterionStatus = "failed"
    elif pending_reasons:
        overall = "pending"
    else:
        overall = "passed"

    return AcceptanceDecision(
        overall_status=overall,
        criteria=tuple(criteria),
        pending_reasons=pending_reasons,
        failed_reasons=failed_reasons,
    )


# --- レポート生成（JSON ＋ Markdown） -----------------------------------------


def build_comparison_report(
    *,
    experiment_id: str,
    cases: Sequence[ComparisonCase],
    results: Sequence[PathEvaluationResult],
    visual_evaluations: Mapping[str, VisualEvaluation] | None = None,
    min_output_token_reduction_ratio: float = DEFAULT_TOKEN_REDUCTION_RATIO,
    allow_mock_efficiency: bool = False,
    parent_model: str | None = None,
    parent_effort: str | None = None,
    notes: str = "",
    usage_summary: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """JSON 出力向けの構造化比較評価レポートを生成する。"""
    visuals = {
        case.case_id: (visual_evaluations or {}).get(case.case_id, VisualEvaluation())
        for case in cases
    }
    acceptance = evaluate_acceptance(
        cases,
        results,
        visuals,
        min_output_token_reduction_ratio=min_output_token_reduction_ratio,
        allow_mock_efficiency=allow_mock_efficiency,
    )
    generated_at = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    report: dict[str, Any] = {
        "schemaVersion": 1,
        "recordType": "v2-comparison-report",
        "experimentId": experiment_id,
        "generatedAt": generated_at,
        "parentModel": parent_model,
        "parentEffort": parent_effort,
        "notes": notes,
        "cases": [c.to_dict() for c in cases],
        "results": [r.to_dict() for r in results],
        "visualEvaluations": {cid: v.to_dict() for cid, v in visuals.items()},
        "acceptance": acceptance.to_dict(),
    }
    if usage_summary is not None:
        report["usageSummary"] = dict(usage_summary)
    return report


def _status_badge(status: str) -> str:
    return {
        "passed": "達成 (passed)",
        "failed": "未達 (failed)",
        "pending": "未確定 (pending)",
    }.get(status, status)


def render_comparison_report_markdown(report: Mapping[str, Any]) -> str:
    """構造化比較評価レポートを日本語 Markdown へ整形する。"""
    acceptance = report["acceptance"]
    lines = [
        f"# v2 同一親モデル比較評価レポート: {report['experimentId']}",
        "",
        f"- 生成日時 (UTC): `{report['generatedAt']}`",
        f"- 親モデル: `{report.get('parentModel') or '未指定 (null)'}`",
        f"- effort: `{report.get('parentEffort') or '未指定 (null)'}`",
        f"- 総合判定: **{_status_badge(acceptance['overallStatus'])}**",
    ]
    if report.get("notes"):
        lines.append(f"- 備考: {report['notes']}")
    usage_summary = report.get("usageSummary")
    if isinstance(usage_summary, Mapping):
        lines.extend(["", "## 消費実績サマリ", ""])
        lines.append(f"- 総 API 呼出数: `{usage_summary.get('totalApiCalls', 0)}`")
        lines.append(f"- 総入力トークン: `{usage_summary.get('totalInputTokens', 0)}`")
        lines.append(
            f"- 総出力トークン（思考含む）: `{usage_summary.get('totalOutputTokens', 0)}`"
            f"（うち思考トークン: `{usage_summary.get('totalThoughtsTokens', 0)}`）"
        )
        cached_total = usage_summary.get("totalCachedInputTokens", 0)
        lines.append(f"- 総キャッシュ入力トークン: `{cached_total}`")
        lines.append(f"- 総画像トークン: `{usage_summary.get('totalImageTokens', 0)}`")
        est_cost = usage_summary.get("totalEstimatedCostUsd")
        cost_str = f"${est_cost:.6f} USD (estimated)" if isinstance(est_cost, (int, float)) else "-"
        lines.append(f"- 総推定費用: `{cost_str}`")
        models = usage_summary.get("observedModelVersions")
        if models:
            lines.append(f"- 実使用 modelVersion: `{', '.join(models)}`")
        if usage_summary.get("stopReason"):
            lines.append(f"- 停止理由: {usage_summary['stopReason']}")

    lines.extend(["", "## 成功基準判定（requirements.md §4）", ""])
    lines.append("| 基準 | 判定 | 内容 |")
    lines.append("| --- | --- | --- |")
    for item in acceptance["criteria"]:
        lines.append(
            f"| {item['label']} | {_status_badge(item['status'])} | {item['summary']} |"
        )

    lines.extend(["", "## 課題別・経路別メトリクス", ""])
    lines.append(
        "| 課題 | 経路 | 成功 | 世界観不整合(セル) | 物理違反(G/セル) | 反復ずれ | サイズ不整合 | "
        "出力ブロック数 | 入力/出力(思考)トークン | 往復 | 所要(ms) | 推定費用(USD) | 計測区分 |"
    )
    lines.append(
        "| --- | --- | --- | ---: | ---: | ---: | --- | ---: | --- | ---: | ---: | ---: | --- |"
    )
    for res in report["results"]:
        wv = res["worldview"]
        phy = res["physics"]
        rep = res["repetition"]
        sz = res["size"]
        eff = res["efficiency"]
        wv_str = str(wv["disallowedCellCount"]) if wv else "-"
        phy_str = f"{phy['violationGroupCount']}/{phy['violationCellCount']}" if phy else "-"
        rep_str = str(rep["driftCount"]) if rep else "-"
        sz_str = ("不整合" if sz["sizeMismatch"] else "OK") if sz else "-"
        blocks_str = str(sz["nonAirCells"]) if sz else "-"
        in_tok = "-" if eff["inputTokens"] is None else str(eff["inputTokens"])
        out_tok = "-" if eff["outputTokens"] is None else str(eff["outputTokens"])
        th_tok = eff.get("thoughtsTokens")
        out_disp = f"{out_tok}({th_tok})" if th_tok is not None else out_tok
        rt_str = "-" if eff["roundTrips"] is None else str(eff["roundTrips"])
        ms_str = "-" if eff["elapsedMs"] is None else f"{eff['elapsedMs']:.1f}"
        cost_val = eff.get("estimatedCostUsd")
        cost_str = "-" if cost_val is None else f"{cost_val:.4f}"
        lines.append(
            f"| `{res['caseId']}` | `{res['path']}` | {'OK' if res['succeeded'] else 'NG'} | "
            f"{wv_str} | {phy_str} | {rep_str} | {sz_str} | {blocks_str} | "
            f"{in_tok} / {out_disp} | {rt_str} | {ms_str} | {cost_str} | "
            f"`{eff['measurementMode']}` |"
        )

    lines.extend(["", "## ユーザー目視評価", ""])
    lines.append("| 課題 | 状態 | vs v1 make | vs 直接 Blueprint JSON | 評価者 | メモ |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for case_id, vis in report["visualEvaluations"].items():
        lines.append(
            f"| `{case_id}` | `{vis['status']}` | `{vis['vsV1Make']}` | "
            f"`{vis['vsV1DirectJson']}` | {vis['reviewer'] or '-'} | {vis['notes'] or '-'} |"
        )
    lines.append("")
    return "\n".join(lines)


def write_comparison_report_json(report: Mapping[str, Any], path: str | Path) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out


def write_comparison_report_markdown(report: Mapping[str, Any], path: str | Path) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_comparison_report_markdown(report), encoding="utf-8")
    return out


# --- API ガード付き実験エントリポイント ---------------------------------------

ExternalModelInvoker = Callable[
    [ComparisonCase, ComparisonPath],
    tuple[dict[str, Any], EfficiencyMetrics],
]


def run_guarded_comparison(
    *,
    experiment_id: str,
    cases: Sequence[ComparisonCase] = REPRESENTATIVE_CASES,
    paths: Sequence[ComparisonPath] = VALID_COMPARISON_PATHS,
    guard: ApiCallGuard | None = None,
    invoker: ExternalModelInvoker | None = None,
    visual_evaluations: Mapping[str, VisualEvaluation] | None = None,
    allow_mock_efficiency: bool = False,
) -> dict[str, Any]:
    """API 呼出しガード付きで 3 経路比較を実行し構造化レポートを返す。

    ``invoker`` を指定して外部モデルを呼び出す場合、各呼出し前に ``guard.check_and_consume`` を
    必ず通過する。既定（``guard=None``）では ``allow_api_call=False`` となり外部通信を遮断する。
    """
    active_guard = guard if guard is not None else ApiCallGuard(allow_api_call=False, max_calls=0)
    results: list[PathEvaluationResult] = []
    if invoker is None:
        # ドライラン: 外部通信を行わず、未計測レポートの骨格を返す
        return build_comparison_report(
            experiment_id=experiment_id,
            cases=cases,
            results=results,
            visual_evaluations=visual_evaluations,
            allow_mock_efficiency=allow_mock_efficiency,
            notes="dry-run（外部 API 呼出し 0 回）",
        )

    for case in cases:
        for path in paths:
            active_guard.check_and_consume(label=f"{case.case_id}:{path}")
            payload, eff = invoker(case, path)
            if path == "v1_make":
                results.append(evaluate_v1_make_spec(case, payload, efficiency=eff))
            elif path == "v1_direct_json":
                results.append(evaluate_v1_direct_json(case, payload, efficiency=eff))
            elif path == "v2_mcp":
                results.append(evaluate_v2_mcp_scene(case, payload, efficiency=eff))
            else:
                raise BlueprintError(f"未対応の比較経路です: {path!r}")

    return build_comparison_report(
        experiment_id=experiment_id,
        cases=cases,
        results=results,
        visual_evaluations=visual_evaluations,
        allow_mock_efficiency=allow_mock_efficiency,
    )


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mcblueprint-v2-comparison",
        description=(
            "v2 代表 4 課題 3 経路比較評価ハーネス"
            "（既定ドライラン、API 呼出しは要明示オプトイン）"
        ),
    )
    parser.add_argument("--experiment-id", default="v2-comparison-dry-run")
    parser.add_argument("--cases", type=Path, default=None, help="課題定義 JSON ファイル")
    parser.add_argument("--case-id", action="append", default=None, help="対象課題 ID（複数可）")
    parser.add_argument("--json-out", type=Path, default=None, help="JSON レポート出力先")
    parser.add_argument("--md-out", type=Path, default=None, help="Markdown レポート出力先")
    parser.add_argument(
        "--allow-api-call",
        action="store_true",
        help="外部モデル API 呼出しを明示許可する（事前承認必須）",
    )
    parser.add_argument(
        "--max-api-calls",
        type=int,
        default=0,
        help="外部モデル API 呼出し回数の上限（--allow-api-call 指定時は 1 以上必須）",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_cli_parser()
    args = parser.parse_args(argv)
    cases = load_cases_file(args.cases) if args.cases else REPRESENTATIVE_CASES
    if args.case_id:
        by_id = {c.case_id: c for c in cases}
        selected: list[ComparisonCase] = []
        for cid in args.case_id:
            if cid in by_id:
                selected.append(by_id[cid])
            else:
                selected.append(get_representative_case(cid))
        cases = tuple(selected)

    # ガード設定の妥当性を先に検証する
    guard = ApiCallGuard(allow_api_call=args.allow_api_call, max_calls=args.max_api_calls)
    report = run_guarded_comparison(
        experiment_id=args.experiment_id,
        cases=cases,
        guard=guard,
        invoker=None,
    )
    if args.json_out is not None:
        write_comparison_report_json(report, args.json_out)
    if args.md_out is not None:
        write_comparison_report_markdown(report, args.md_out)
    if args.json_out is None and args.md_out is None:
        print(render_comparison_report_markdown(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
