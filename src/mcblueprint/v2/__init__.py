"""v2 Block-Native Scene IR および決定論的コンパイラ（Layer 2）。

v1 Layer 1（buildspec / planning / detail / materialize / pipeline）へ依存せず、
Layer 0（volume / operations.transform / model / blockdata）へ直接接続する。
"""

from __future__ import annotations

from mcblueprint.v2.compiler import (
    CompiledOperation,
    CompiledScene,
    CompiledStep,
    CompiledTerrainOperation,
    compile_scene,
    compile_to_block_volume,
    compile_to_region_volumes,
)
from mcblueprint.v2.ir import (
    DEFAULT_MAX_SCENE_SIZE,
    MAX_EXPANDED_OPS,
    STAGE_NAME_TO_NUMBER,
    STAGE_NUMBER_TO_NAME,
    BlockRef,
    CarveNode,
    Diagnostic,
    FillNode,
    GroupNode,
    RadialPlaceNode,
    ReplaceNode,
    SceneIR,
    SceneNode,
    SceneValidationError,
    SetNode,
    SpanLayoutNode,
    SurfaceLayerNode,
    TaperedRoofMaterials,
    TaperedRoofNode,
    TerrainDeclNode,
    parse_scene,
)
from mcblueprint.v2.surface_layer import CompiledSurfaceLayer
from mcblueprint.v2.terrain_decl import clear_terrain_cache, terrain_cache_size

__all__ = [
    "DEFAULT_MAX_SCENE_SIZE",
    "MAX_EXPANDED_OPS",
    "STAGE_NAME_TO_NUMBER",
    "STAGE_NUMBER_TO_NAME",
    "BlockRef",
    "CarveNode",
    "CompiledOperation",
    "CompiledScene",
    "CompiledStep",
    "CompiledSurfaceLayer",
    "CompiledTerrainOperation",
    "Diagnostic",
    "FillNode",
    "GroupNode",
    "RadialPlaceNode",
    "ReplaceNode",
    "SceneIR",
    "SceneNode",
    "SceneValidationError",
    "SetNode",
    "SpanLayoutNode",
    "SurfaceLayerNode",
    "TaperedRoofMaterials",
    "TaperedRoofNode",
    "TerrainDeclNode",
    "clear_terrain_cache",
    "compile_scene",
    "compile_to_block_volume",
    "compile_to_region_volumes",
    "parse_scene",
    "terrain_cache_size",
]
