"""v2 Block-Native Scene IR および決定論的コンパイラ（Layer 2）。

v1 Layer 1（buildspec / planning / detail / materialize / pipeline）へ依存せず、
Layer 0（volume / operations.transform / model / blockdata）へ直接接続する。
"""

from __future__ import annotations

from mcblueprint.v2.compiler import (
    CompiledOperation,
    CompiledScene,
    compile_scene,
    compile_to_block_volume,
    compile_to_region_volumes,
)
from mcblueprint.v2.ir import (
    DEFAULT_MAX_SCENE_SIZE,
    MAX_EXPANDED_OPS,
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
    parse_scene,
)

__all__ = [
    "DEFAULT_MAX_SCENE_SIZE",
    "MAX_EXPANDED_OPS",
    "BlockRef",
    "CarveNode",
    "CompiledOperation",
    "CompiledScene",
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
    "compile_scene",
    "compile_to_block_volume",
    "compile_to_region_volumes",
    "parse_scene",
]
