"""v2 Scene Compiler 出力の Exporter / RegionSpool / scene v1 互換アダプタ。

v1 Layer 1（buildspec / generator / pipeline 等）へ依存せず、Layer 0 の
``RegionSpool``・``EXPORTERS``・``scene.py`` へ直接接続する。
"""

from __future__ import annotations

import hashlib
import json
import tempfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from mcblueprint.errors import BlueprintError
from mcblueprint.exporters import EXPORTERS
from mcblueprint.exporters._spool import RegionSpool
from mcblueprint.model.blueprint import Blueprint
from mcblueprint.model.vec import AABB, Vec3
from mcblueprint.scene import capture_sources, write_scene
from mcblueprint.v2.compiler import (
    DEFAULT_REGION_SIZE,
    CompiledOperation,
    CompiledScene,
    CompiledTerrainOperation,
    compile_scene,
)
from mcblueprint.v2.ir import DEFAULT_MAX_SCENE_SIZE, SceneIR
from mcblueprint.v2.surface_layer import CompiledSurfaceLayer
from mcblueprint.volume import BlockVolume, RegionVolume

LightingPreset = Literal["vanilla", "inspection"]

SCENE_PREVIEW_VANILLA: dict[str, Any] = {
    "enabled": True,
    "shader": "vanilla",
    "shadows": True,
    "brightness": 0.5,
    "timeOfDay": 6000,
    "blockLight": True,
    "quality": "auto",
}

SCENE_PREVIEW_INSPECTION: dict[str, Any] = {
    "enabled": True,
    "shader": "vanilla",
    "shadows": False,
    "brightness": 0.85,
    "timeOfDay": 6000,
    "blockLight": True,
    "quality": "auto",
}


@dataclass(frozen=True, slots=True)
class CompiledRegion:
    """``RegionSpool`` および ``scene.capture_sources`` 互換の非重複領域チャンク。"""

    core: AABB
    volume: RegionVolume


@dataclass(frozen=True, slots=True)
class ExportResult:
    """v2 シーン出力の結果サマリ。"""

    bounds: AABB
    minecraft_version: str
    schem_path: Path | None = None
    litematic_path: Path | None = None
    scene_path: Path | None = None
    scene_sha256: str | None = None
    source_count: int = 0


def build_blueprint_adapter(
    compiled: CompiledScene,
    *,
    name: str = "v2-scene",
    description: str | None = None,
    author: str | None = None,
    origin: Vec3 | None = None,
) -> Blueprint:
    """既存 Exporter / ``scene.py`` が要求する ``Blueprint`` メタデータアダプタを構築する。"""
    return Blueprint(
        format_version=1,
        minecraft_version=compiled.scene.minecraft_version,
        name=name,
        operations=[],
        description=description,
        author=author,
        seed=compiled.scene.seed,
        origin=Vec3(0, 0, 0) if origin is None else origin,
        size=compiled.scene.size,
    )


def _scene_source_sha256(
    scene_or_compiled: CompiledScene | SceneIR | Mapping[str, Any],
    compiled: CompiledScene,
) -> str:
    """scene v1 の ``source.sha256`` 用の決定論的 64 桁 SHA-256 を算出する。"""
    if isinstance(scene_or_compiled, Mapping):
        raw = json.dumps(
            scene_or_compiled, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    digest = hashlib.sha256()
    header = {
        "formatVersion": compiled.scene.format_version,
        "minecraftVersion": compiled.scene.minecraft_version,
        "seed": compiled.scene.seed,
        "size": compiled.scene.size.to_list() if compiled.scene.size is not None else None,
        "bounds": (
            [compiled.bounds.min.to_list(), compiled.bounds.max.to_list()]
            if compiled.bounds is not None
            else None
        ),
    }
    digest.update(json.dumps(header, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    for op in compiled.operations:
        if isinstance(op, CompiledOperation):
            item = (
                op.kind,
                op.node_id,
                op.box.min.to_list(),
                op.box.max.to_list(),
                op.state.to_string(),
                op.stage,
            )
        elif isinstance(op, CompiledTerrainOperation):
            item = (
                "terrain_decl",
                op.node_id,
                op.box.min.to_list(),
                op.box.max.to_list(),
                op.seed,
                op.stage,
            )
        elif isinstance(op, CompiledSurfaceLayer):
            item = (
                "surface_layer",
                op.node_id,
                op.box.min.to_list(),
                op.box.max.to_list(),
                op.state.to_string(),
                op.placement,
                op.stage,
            )
        else:
            item = (type(op).__name__, op.node_id, op.box.min.to_list(), op.box.max.to_list())
        digest.update(json.dumps(item, separators=(",", ":")).encode("utf-8"))
    return digest.hexdigest()


def _resolve_preview(
    lighting: LightingPreset,
    preview: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if preview is not None:
        return dict(preview)
    if lighting == "inspection":
        return dict(SCENE_PREVIEW_INSPECTION)
    if lighting == "vanilla":
        return dict(SCENE_PREVIEW_VANILLA)
    raise BlueprintError(f"未対応の照明プリセットです: {lighting!r}")


def iter_compiled_regions(
    compiled: CompiledScene,
    *,
    region_size: Vec3 = DEFAULT_REGION_SIZE,
    bounds: AABB | None = None,
) -> Iterator[CompiledRegion]:
    """``CompiledScene`` を非重複 ``RegionVolume`` 単位で逐次展開して返す。

    全ボリュームを同時にメモリへ保持せず、``RegionSpool`` へストリーミング退避できる。
    """
    target_bounds = compiled.bounds if bounds is None else bounds
    if target_bounds is None:
        raise BlueprintError("出力対象のブロックがありません")
    if any(type(v) is not int or v <= 0 for v in region_size):
        raise BlueprintError("region_size の各軸は正整数である必要があります")

    for y0 in range(target_bounds.min.y, target_bounds.max.y + 1, region_size.y):
        y1 = min(y0 + region_size.y - 1, target_bounds.max.y)
        for z0 in range(target_bounds.min.z, target_bounds.max.z + 1, region_size.z):
            z1 = min(z0 + region_size.z - 1, target_bounds.max.z)
            for x0 in range(target_bounds.min.x, target_bounds.max.x + 1, region_size.x):
                x1 = min(x0 + region_size.x - 1, target_bounds.max.x)
                core = AABB(Vec3(x0, y0, z0), Vec3(x1, y1, z1))
                rv = RegionVolume(core)
                compiled.execute(rv)
                yield CompiledRegion(core=core, volume=rv)


def export_v2_scene(
    scene_or_compiled: CompiledScene | SceneIR | Mapping[str, Any],
    *,
    verified_volume: BlockVolume | None = None,
    schem_path: str | Path | None = None,
    litematic_path: str | Path | None = None,
    scene_path: str | Path | None = None,
    name: str = "v2-scene",
    description: str | None = None,
    author: str | None = None,
    origin: Vec3 | None = None,
    region_size: Vec3 = DEFAULT_REGION_SIZE,
    biome: str = "plains",
    lighting: LightingPreset = "vanilla",
    preview: Mapping[str, Any] | None = None,
    source_path: str | None = None,
    source_sha256: str | None = None,
    max_memory_bytes: int | None = None,
    validate_blocks: bool = True,
    max_scene_size: Vec3 = DEFAULT_MAX_SCENE_SIZE,
) -> ExportResult:
    """v2 シーンを ``RegionSpool`` 経由で ``.schem`` / ``.litematic`` / ``scene`` へ出力する。

    1 回のストリーミング展開で複数形式を出力でき、``scene.json.gz`` は既存
    ``scene.schema.json``（v1）へ厳密準拠し、各セルの ``nodeId`` を ``sources[].element``
    へ対応付ける。修復・状態解決済みの場合は、同じシーンの verified_volume を
    渡すと再展開せず、その実寸と最終状態を全形式で共有する。
    """
    if schem_path is None and litematic_path is None and scene_path is None:
        raise BlueprintError(
            "schem_path / litematic_path / scene_path のいずれか 1 つ以上を指定してください"
        )

    compiled = (
        scene_or_compiled
        if isinstance(scene_or_compiled, CompiledScene)
        else compile_scene(
            scene_or_compiled,
            validate_blocks=validate_blocks,
            max_scene_size=max_scene_size,
        )
    )
    if verified_volume is not None:
        compiled = replace(compiled, bounds=verified_volume.bounds())
    if compiled.bounds is None:
        raise BlueprintError("出力対象のブロックがありません")

    out_schem = Path(schem_path) if schem_path is not None else None
    out_litematic = Path(litematic_path) if litematic_path is not None else None
    out_scene = Path(scene_path) if scene_path is not None else None

    anchor = next(p for p in (out_schem, out_litematic, out_scene) if p is not None)
    anchor.parent.mkdir(parents=True, exist_ok=True)
    for target in (out_schem, out_litematic, out_scene):
        if target is not None:
            target.parent.mkdir(parents=True, exist_ok=True)

    adapter_bp = build_blueprint_adapter(
        compiled, name=name, description=description, author=author, origin=origin
    )
    preview_cfg = _resolve_preview(lighting, preview) if out_scene is not None else None
    source_meta = (
        {
            "kind": "blueprint",
            "path": source_path or f"{name}.v2.json",
            "sha256": source_sha256 or _scene_source_sha256(scene_or_compiled, compiled),
        }
        if out_scene is not None
        else None
    )

    scene_digest: str | None = None
    source_table: dict[int, dict[str, Any]] = {}

    try:
        with tempfile.TemporaryDirectory(
            prefix=f".{anchor.name}-v2spool-", dir=anchor.parent
        ) as tmp:
            tmp_dir = Path(tmp)
            cells_spool = RegionSpool(tmp_dir / "cells", compiled.bounds)
            if verified_volume is None:
                regions = iter_compiled_regions(
                    compiled, region_size=region_size, bounds=compiled.bounds
                )
            else:
                region = RegionVolume(compiled.bounds)
                for pos, state in verified_volume:
                    region.set(pos, state, verified_volume.attributes(pos))
                regions = iter([CompiledRegion(compiled.bounds, region)])
            source_spool_path = tmp_dir / "sources"
            if out_scene is not None:
                regions = capture_sources(
                    regions, compiled.bounds, source_spool_path, {}, source_table
                )
            cells_spool.write(regions)

            if out_schem is not None:
                EXPORTERS["schem"]().export_rows(
                    cells_spool.rows(),
                    cells_spool.bounds,
                    adapter_bp,
                    out_schem,
                    palette=cells_spool.palette,
                    max_memory_bytes=max_memory_bytes,
                )

            if out_litematic is not None:
                EXPORTERS["litematic"]().export_rows(
                    cells_spool.rows(),
                    cells_spool.bounds,
                    adapter_bp,
                    out_litematic,
                    palette=cells_spool.palette,
                    max_memory_bytes=max_memory_bytes,
                )

            if out_scene is not None:
                assert source_meta is not None and preview_cfg is not None
                with tempfile.TemporaryDirectory(
                    prefix=f".{out_scene.name}-stage-", dir=out_scene.parent
                ) as stage_tmp:
                    staged_scene = Path(stage_tmp) / out_scene.name
                    scene_digest = write_scene(
                        staged_scene,
                        source_spool_path,
                        cells_spool,
                        source_table,
                        adapter_bp,
                        {},
                        source_meta,
                        preview_cfg,
                        biome,
                    )
                    staged_scene.replace(out_scene)
    except OSError as exc:
        raise BlueprintError(f"v2 シーンの出力に失敗しました: {exc}") from exc

    return ExportResult(
        bounds=compiled.bounds,
        minecraft_version=compiled.scene.minecraft_version,
        schem_path=out_schem,
        litematic_path=out_litematic,
        scene_path=out_scene,
        scene_sha256=scene_digest,
        source_count=len(source_table),
    )


def export_schematic(
    scene_or_compiled: CompiledScene | SceneIR | Mapping[str, Any],
    out_path: str | Path,
    *,
    format: Literal["schem", "litematic"] = "schem",
    name: str = "v2-scene",
    description: str | None = None,
    author: str | None = None,
    origin: Vec3 | None = None,
    region_size: Vec3 = DEFAULT_REGION_SIZE,
    max_memory_bytes: int | None = None,
    validate_blocks: bool = True,
    max_scene_size: Vec3 = DEFAULT_MAX_SCENE_SIZE,
) -> Path:
    """v2 シーンを ``RegionSpool`` 経由で ``.schem`` または ``.litematic`` へ出力する。"""
    if format == "schem":
        result = export_v2_scene(
            scene_or_compiled,
            schem_path=out_path,
            name=name,
            description=description,
            author=author,
            origin=origin,
            region_size=region_size,
            max_memory_bytes=max_memory_bytes,
            validate_blocks=validate_blocks,
            max_scene_size=max_scene_size,
        )
        assert result.schem_path is not None
        return result.schem_path
    if format == "litematic":
        result = export_v2_scene(
            scene_or_compiled,
            litematic_path=out_path,
            name=name,
            description=description,
            author=author,
            origin=origin,
            region_size=region_size,
            max_memory_bytes=max_memory_bytes,
            validate_blocks=validate_blocks,
            max_scene_size=max_scene_size,
        )
        assert result.litematic_path is not None
        return result.litematic_path
    raise BlueprintError(f"未対応の出力形式です: {format!r}")


def export_scene_v1(
    scene_or_compiled: CompiledScene | SceneIR | Mapping[str, Any],
    out_path: str | Path,
    *,
    name: str = "v2-scene",
    origin: Vec3 | None = None,
    region_size: Vec3 = DEFAULT_REGION_SIZE,
    biome: str = "plains",
    lighting: LightingPreset = "vanilla",
    preview: Mapping[str, Any] | None = None,
    source_path: str | None = None,
    source_sha256: str | None = None,
    validate_blocks: bool = True,
    max_scene_size: Vec3 = DEFAULT_MAX_SCENE_SIZE,
) -> ExportResult:
    """v2 シーンを既存 ``scene.schema.json``（v1）互換の ``.scene.json.gz`` へ出力する。"""
    return export_v2_scene(
        scene_or_compiled,
        scene_path=out_path,
        name=name,
        origin=origin,
        region_size=region_size,
        biome=biome,
        lighting=lighting,
        preview=preview,
        source_path=source_path,
        source_sha256=source_sha256,
        validate_blocks=validate_blocks,
        max_scene_size=max_scene_size,
    )


def export_block_volume(
    volume: BlockVolume,
    compiled: CompiledScene,
    out_path: str | Path,
    *,
    format: Literal["schem", "litematic"] = "schem",
    name: str = "v2-scene",
    description: str | None = None,
    author: str | None = None,
    origin: Vec3 | None = None,
) -> Path:
    """展開済み ``BlockVolume`` を既存 Exporter へ直接渡して出力する。"""
    if format not in EXPORTERS:
        raise BlueprintError(f"未対応の出力形式です: {format!r}")
    target = Path(out_path)
    adapter_bp = build_blueprint_adapter(
        compiled, name=name, description=description, author=author, origin=origin
    )
    EXPORTERS[format]().export(volume, adapter_bp, target)
    return target
