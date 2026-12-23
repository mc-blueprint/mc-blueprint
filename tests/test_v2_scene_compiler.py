"""v2 Scene IR スキーマ・基本操作・回転対応 SpanLayout コンパイラの単体テスト。"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from mcblueprint.model.block import BlockState
from mcblueprint.model.vec import AABB, Vec3
from mcblueprint.v2 import (
    SceneValidationError,
    compile_scene,
    compile_to_block_volume,
    compile_to_region_volumes,
    parse_scene,
)
from mcblueprint.volume import BlockVolume, CellAttributes, RegionVolume

MC_VERSION = "1.21.11"
V1_LAYER1_MODULES = frozenset(
    {
        "buildspec",
        "planning",
        "detail",
        "materialize",
        "pipeline",
        "critic",
        "generator",
        "loader",
        "validator",
    }
)


def _scene(
    nodes: list[dict[str, Any]],
    *,
    palette: dict[str, Any] | None = None,
    size: list[int] | None = None,
    use_palettes_key: bool = False,
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "formatVersion": 2,
        "minecraftVersion": MC_VERSION,
        "nodes": nodes,
    }
    if palette is not None:
        doc["palettes" if use_palettes_key else "palette"] = palette
    if size is not None:
        doc["size"] = size
    return doc


def _merge_region_volumes(
    volumes: list[RegionVolume],
) -> tuple[dict[Vec3, BlockState], dict[Vec3, CellAttributes]]:
    blocks: dict[Vec3, BlockState] = {}
    attrs: dict[Vec3, CellAttributes] = {}
    for rv in volumes:
        for pos, state in rv:
            assert pos not in blocks, f"領域間でセル {pos} が重複しています"
            blocks[pos] = state
            attrs[pos] = rv.attributes(pos)
    return blocks, attrs


def _block_volume_snapshot(
    volume: BlockVolume,
) -> tuple[dict[Vec3, BlockState], dict[Vec3, CellAttributes]]:
    blocks = dict(volume)
    attrs = {pos: volume.attributes(pos) for pos in blocks}
    return blocks, attrs


# --- Layer 分離テスト ---------------------------------------------------------


def test_v2_does_not_depend_on_v1_layer1() -> None:
    """src/mcblueprint/v2/ は v1 Layer 1 モジュールを一切インポートしない。"""
    v2_dir = Path(__file__).resolve().parent.parent / "src" / "mcblueprint" / "v2"
    py_files = sorted(v2_dir.rglob("*.py"))
    assert py_files, "v2 モジュールが見つかりません"

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    if len(parts) >= 2 and parts[0] == "mcblueprint":
                        assert parts[1] not in V1_LAYER1_MODULES, (
                            f"{py_file.name} が Layer 1 モジュール {alias.name} を参照しています"
                        )
            elif isinstance(node, ast.ImportFrom) and node.module:
                parts = node.module.split(".")
                if parts[0] == "mcblueprint":
                    if len(parts) >= 2:
                        assert parts[1] not in V1_LAYER1_MODULES, (
                            f"{py_file.name} が Layer 1 モジュール {node.module} を参照しています"
                        )
                    else:
                        for alias in node.names:
                            assert alias.name not in V1_LAYER1_MODULES, (
                                f"{py_file.name} が Layer 1 モジュール "
                                f"{alias.name} を参照しています"
                            )


# --- 上位パレット束縛とスキーマ検証 -------------------------------------------


def test_palette_binding_and_state_override() -> None:
    doc = _scene(
        palette={
            "wall": "minecraft:white_concrete",
            "roof_stairs": "minecraft:dark_oak_stairs[half=bottom]",
        },
        use_palettes_key=True,
        nodes=[
            {"type": "set", "nodeId": "p1", "position": [0, 0, 0], "palette": "wall"},
            {
                "type": "set",
                "nodeId": "p2",
                "position": [1, 0, 0],
                "palette": "roof_stairs",
                "state": {"facing": "south", "half": "top"},
            },
        ],
    )
    _, vol = compile_to_block_volume(doc)
    assert vol.get(Vec3(0, 0, 0)) == BlockState.of("white_concrete")
    assert vol.get(Vec3(1, 0, 0)) == BlockState.parse(
        "minecraft:dark_oak_stairs[facing=south,half=top]"
    )


def test_non_deterministic_palette_is_rejected() -> None:
    doc = _scene(
        palette={"wall": [{"block": "minecraft:stone", "weight": 1}]},
        nodes=[],
    )
    with pytest.raises(SceneValidationError) as exc:
        parse_scene(doc)
    assert any(d.code == "PALETTE_NON_DETERMINISTIC" for d in exc.value.diagnostics)


def test_repetition_forbids_palette_rebind() -> None:
    doc = _scene(
        palette={"wall": "minecraft:stone_bricks"},
        nodes=[
            {
                "type": "span_layout",
                "nodeId": "facade",
                "totalLength": 5,
                "bayWidth": 5,
                "bay": [
                    {
                        "type": "group",
                        "palette": {"wall": "minecraft:oak_planks"},
                        "children": [
                            {"type": "set", "position": [0, 0, 0], "palette": "wall"},
                        ],
                    }
                ],
            }
        ],
    )
    with pytest.raises(SceneValidationError) as exc:
        parse_scene(doc)
    assert any(d.code == "REPETITION_PALETTE_REBIND_FORBIDDEN" for d in exc.value.diagnostics)


def test_unknown_palette_unknown_field_duplicate_id_and_invalid_block() -> None:
    with pytest.raises(SceneValidationError) as exc_unknown:
        compile_scene(
            _scene(
                palette={},
                nodes=[
                    {"type": "set", "nodeId": "s1", "position": [0, 0, 0], "palette": "missing"}
                ],
            )
        )
    assert any(d.code == "UNKNOWN_PALETTE" for d in exc_unknown.value.diagnostics)

    with pytest.raises(SceneValidationError) as exc_field:
        parse_scene({**_scene([]), "unexpectedKey": 123})
    assert any(d.code == "UNKNOWN_FIELD" for d in exc_field.value.diagnostics)

    with pytest.raises(SceneValidationError) as exc_dup:
        parse_scene(
            _scene(
                [
                    {
                        "type": "set",
                        "nodeId": "dup",
                        "position": [0, 0, 0],
                        "block": "minecraft:stone",
                    },
                    {
                        "type": "set",
                        "nodeId": "dup",
                        "position": [1, 0, 0],
                        "block": "minecraft:stone",
                    },
                ]
            )
        )
    assert any(d.code == "DUPLICATE_NODE_ID" for d in exc_dup.value.diagnostics)

    with pytest.raises(SceneValidationError) as exc_blk:
        compile_scene(
            _scene(
                [
                    {
                        "type": "set",
                        "nodeId": "bad_blk",
                        "position": [0, 0, 0],
                        "block": "minecraft:not_a_real_block",
                    }
                ]
            )
        )
    assert any(d.code == "INVALID_BLOCK_STATE" for d in exc_blk.value.diagnostics)


# --- 事前 bounds 算出と宣言サイズ超過診断 -------------------------------------


def test_pre_bounds_validation_reports_overflow_with_node_id() -> None:
    """Step 0 再現: 宣言高さ 30 に対して塔屋根が y=30 (高さ31) へ超過した際を事前診断する。"""
    doc = _scene(
        size=[16, 30, 16],
        palette={"stone": "minecraft:stone_bricks", "roof": "minecraft:spruce_planks"},
        nodes=[
            {
                "type": "fill",
                "nodeId": "tower_body",
                "from": [4, 0, 4],
                "to": [11, 24, 11],
                "palette": "stone",
            },
            {
                "type": "fill",
                "nodeId": "tower_roof",
                "from": [3, 25, 3],
                "to": [12, 30, 12],
                "palette": "roof",
            },
        ],
    )
    with pytest.raises(SceneValidationError) as exc:
        compile_scene(doc)
    diags = [d for d in exc.value.diagnostics if d.code == "BOUNDS_EXCEEDED"]
    assert len(diags) == 1
    d = diags[0]
    assert d.node_id == "tower_roof"
    assert d.details["declaredSize"] == [16, 30, 16]
    assert d.details["actualBounds"] == [[3, 25, 3], [12, 30, 12]]
    assert d.details["overflowMin"] == [0, 0, 0]
    assert d.details["overflowMax"] == [0, 1, 0]


def test_pre_bounds_detects_negative_overflow() -> None:
    doc = _scene(
        size=[10, 10, 10],
        nodes=[
            {
                "type": "set",
                "nodeId": "out_neg",
                "position": [-2, 0, 0],
                "block": "minecraft:stone",
            }
        ],
    )
    with pytest.raises(SceneValidationError) as exc:
        compile_scene(doc)
    d = exc.value.diagnostics[0]
    assert d.code == "BOUNDS_EXCEEDED"
    assert d.node_id == "out_neg"
    assert d.details["overflowMin"] == [2, 0, 0]


# --- 基本操作（set / fill / replace / carve / group / radial_place） ----------


def test_basic_ops_fill_replace_carve() -> None:
    doc = _scene(
        palette={"base": "minecraft:stone_bricks", "mossy": "minecraft:mossy_stone_bricks"},
        nodes=[
            {
                "type": "fill",
                "nodeId": "box",
                "from": [0, 0, 0],
                "to": [3, 2, 3],
                "palette": "base",
            },
            {
                "type": "replace",
                "nodeId": "weathered",
                "from": [0, 0, 0],
                "to": [3, 0, 3],
                "match": {"palette": "base"},
                "palette": "mossy",
            },
            {
                "type": "carve",
                "nodeId": "doorway",
                "from": [1, 0, 0],
                "to": [2, 1, 0],
            },
        ],
    )
    compiled, vol = compile_to_block_volume(doc)
    assert compiled.bounds == AABB(Vec3(0, 0, 0), Vec3(3, 2, 3))
    assert vol.get(Vec3(0, 0, 0)) == BlockState.of("mossy_stone_bricks")
    assert vol.get(Vec3(0, 1, 0)) == BlockState.of("stone_bricks")
    assert vol.get(Vec3(1, 0, 0)) == BlockState.of("air")
    assert vol.get(Vec3(2, 1, 0)) == BlockState.of("air")
    assert vol.get(Vec3(1, 2, 0)) == BlockState.of("stone_bricks")


def test_group_rotation_and_mirror_transform_block_states() -> None:
    doc = _scene(
        nodes=[
            {
                "type": "group",
                "nodeId": "rot90",
                "origin": [10, 0, 10],
                "rotation": 90,
                "children": [
                    {
                        "type": "set",
                        "position": [1, 0, 0],
                        "block": "minecraft:oak_stairs[facing=north,half=bottom,shape=outer_left]",
                    },
                    {
                        "type": "set",
                        "position": [0, 0, 1],
                        "block": "minecraft:oak_log[axis=x]",
                    },
                ],
            },
            {
                "type": "group",
                "nodeId": "mirror_x",
                "origin": [20, 0, 10],
                "mirror": "x",
                "children": [
                    {
                        "type": "set",
                        "position": [1, 0, 0],
                        "block": "minecraft:oak_door[facing=east,hinge=left,half=lower]",
                    },
                    {
                        "type": "set",
                        "position": [2, 0, 0],
                        "block": "minecraft:oak_stairs[facing=north,shape=inner_left]",
                    },
                ],
            },
        ],
    )
    _, vol = compile_to_block_volume(doc)
    # 90度時計回り: (1, 0, 0) -> (0, 0, 1) + (10, 0, 10) = (10, 0, 11)
    assert vol.get(Vec3(10, 0, 11)) == BlockState.parse(
        "minecraft:oak_stairs[facing=east,half=bottom,shape=outer_left]"
    )
    # (0, 0, 1) -> (-1, 0, 0) + (10, 0, 10) = (9, 0, 10), axis x -> z
    assert vol.get(Vec3(9, 0, 10)) == BlockState.parse("minecraft:oak_log[axis=z]")

    # x 鏡映: (1, 0, 0) -> (-1, 0, 0) + (20, 0, 10) = (19, 0, 10)
    # east -> west, hinge left -> right
    assert vol.get(Vec3(19, 0, 10)) == BlockState.parse(
        "minecraft:oak_door[facing=west,half=lower,hinge=right]"
    )
    # north -> north, inner_left -> inner_right
    assert vol.get(Vec3(18, 0, 10)) == BlockState.parse(
        "minecraft:oak_stairs[facing=north,shape=inner_right]"
    )


def test_radial_place_outward_and_inward_facing() -> None:
    doc = _scene(
        palette={"crenel": "minecraft:stone_brick_stairs[facing=north]"},
        nodes=[
            {
                "type": "radial_place",
                "nodeId": "tower_out",
                "center": [10, 0, 10],
                "radius": 4,
                "count": 4,
                "facingMode": "outward",
                "children": [
                    {"type": "set", "position": [0, 0, 0], "palette": "crenel"},
                ],
            },
            {
                "type": "radial_place",
                "nodeId": "tower_in",
                "center": [30, 0, 10],
                "radius": 3,
                "count": 4,
                "facingMode": "inward",
                "children": [
                    {"type": "set", "position": [0, 0, 0], "palette": "crenel"},
                ],
            },
        ],
    )
    _, vol = compile_to_block_volume(doc)
    assert vol.get(Vec3(10, 0, 6)) == BlockState.parse("minecraft:stone_brick_stairs[facing=north]")
    assert vol.get(Vec3(14, 0, 10)) == BlockState.parse("minecraft:stone_brick_stairs[facing=east]")
    assert vol.get(Vec3(10, 0, 14)) == BlockState.parse(
        "minecraft:stone_brick_stairs[facing=south]"
    )
    assert vol.get(Vec3(6, 0, 10)) == BlockState.parse("minecraft:stone_brick_stairs[facing=west]")

    assert vol.get(Vec3(30, 0, 7)) == BlockState.parse("minecraft:stone_brick_stairs[facing=south]")
    assert vol.get(Vec3(33, 0, 10)) == BlockState.parse("minecraft:stone_brick_stairs[facing=west]")
    assert vol.get(Vec3(30, 0, 13)) == BlockState.parse(
        "minecraft:stone_brick_stairs[facing=north]"
    )
    assert vol.get(Vec3(27, 0, 10)) == BlockState.parse("minecraft:stone_brick_stairs[facing=east]")


# --- SpanLayout コンパイラ（植木算・端数・偶奇中央・空スロット・回転鏡映） ----


def test_span_layout_exact_fencepost_and_center_override() -> None:
    """architecture.md §4.2 の例: 1 + (5*3) + (4*1) + 1 = 21 を厳密分解。"""
    doc = _scene(
        palette={
            "post": "minecraft:dark_oak_log[axis=y]",
            "wall": "minecraft:white_concrete",
            "door_bay": "minecraft:oak_planks",
        },
        nodes=[
            {
                "type": "span_layout",
                "nodeId": "front_wall",
                "origin": [0, 0, 0],
                "axis": "x",
                "totalLength": 21,
                "cornerStart": [
                    {"type": "fill", "from": [0, 0, 0], "to": [0, 2, 0], "palette": "post"}
                ],
                "cornerEnd": [
                    {"type": "fill", "from": [0, 0, 0], "to": [0, 2, 0], "palette": "post"}
                ],
                "bayWidth": 3,
                "separatorPost": [
                    {"type": "fill", "from": [0, 0, 0], "to": [0, 2, 0], "palette": "post"}
                ],
                "bay": [{"type": "fill", "from": [0, 0, 0], "to": [2, 2, 0], "palette": "wall"}],
                "slotOverrides": {
                    "center": [
                        {"type": "fill", "from": [0, 0, 0], "to": [2, 2, 0], "palette": "door_bay"}
                    ],
                    "0": [],  # 空スロット（開口スパン）
                },
            }
        ],
    )
    compiled, vol = compile_to_block_volume(doc)
    assert compiled.bounds == AABB(Vec3(0, 0, 0), Vec3(20, 2, 0))

    post = BlockState.parse("minecraft:dark_oak_log[axis=y]")
    wall = BlockState.of("white_concrete")
    door_bay = BlockState.of("oak_planks")

    # 柱位置: 0, 4, 8, 12, 16, 20
    for x in (0, 4, 8, 12, 16, 20):
        assert vol.get(Vec3(x, 0, 0)) == post
    # bay[0] (1..3): 空スロットのため未配置
    for x in (1, 2, 3):
        assert vol.get(Vec3(x, 0, 0)) is None
    # bay[2] (9..11): center 上書き
    for x in (9, 10, 11):
        assert vol.get(Vec3(x, 0, 0)) == door_bay
    # 標準ベイ (bay[1]=5..7, bay[3]=13..15, bay[4]=17..19) はすべて同一ブロック種別
    for x in (5, 6, 7, 13, 14, 15, 17, 18, 19):
        assert vol.get(Vec3(x, 0, 0)) == wall


def test_span_layout_remainder_policies() -> None:
    base_node: dict[str, Any] = {
        "type": "span_layout",
        "nodeId": "wall",
        "totalLength": 11,  # corner 1+1, inner=9, bay=3, sep=1 -> 2 bays use 7, remainder=2
        "cornerStart": [{"type": "set", "position": [0, 0, 0], "block": "minecraft:oak_log"}],
        "cornerEnd": [{"type": "set", "position": [0, 0, 0], "block": "minecraft:oak_log"}],
        "bayWidth": 3,
        "separatorPost": [{"type": "set", "position": [0, 0, 0], "block": "minecraft:spruce_log"}],
        "bay": [{"type": "fill", "from": [0, 0, 0], "to": [2, 0, 0], "block": "minecraft:stone"}],
    }

    # reject（既定）
    with pytest.raises(SceneValidationError) as exc:
        compile_scene(_scene([base_node]))
    d = exc.value.diagnostics[0]
    assert d.code == "SPAN_REMAINDER_REJECTED"
    assert d.details["remainder"] == 2
    assert d.details["nearestValidLengths"] == [9, 13]

    # pad_corners: 0,1=corner_start, 2..4=bay0, 5=sep, 6..8=bay1, 9,10=corner_end
    _, vol_pad = compile_to_block_volume(_scene([{**base_node, "remainderPolicy": "pad_corners"}]))
    assert vol_pad.get(Vec3(0, 0, 0)) == BlockState.of("oak_log")
    assert vol_pad.get(Vec3(1, 0, 0)) == BlockState.of("oak_log")
    assert vol_pad.get(Vec3(2, 0, 0)) == BlockState.of("stone")
    assert vol_pad.get(Vec3(5, 0, 0)) == BlockState.of("spruce_log")
    assert vol_pad.get(Vec3(9, 0, 0)) == BlockState.of("oak_log")
    assert vol_pad.get(Vec3(10, 0, 0)) == BlockState.of("oak_log")

    # distribute_end_bays: 0=corner_start, 1..3=bay0(+1余白), 5=sep, 6..8=bay1, 10=corner_end
    _, vol_dist = compile_to_block_volume(
        _scene([{**base_node, "remainderPolicy": "distribute_end_bays"}])
    )
    assert vol_dist.get(Vec3(0, 0, 0)) == BlockState.of("oak_log")
    assert vol_dist.get(Vec3(1, 0, 0)) == BlockState.of("stone")
    assert vol_dist.get(Vec3(5, 0, 0)) == BlockState.of("spruce_log")
    assert vol_dist.get(Vec3(10, 0, 0)) == BlockState.of("oak_log")


def test_span_layout_even_center_policies() -> None:
    # totalLength=17: 1 + (4*3) + (3*1) + 1 = 17 (4 bays: even)
    base_node: dict[str, Any] = {
        "type": "span_layout",
        "nodeId": "even_wall",
        "totalLength": 17,
        "cornerStart": [{"type": "set", "position": [0, 0, 0], "block": "minecraft:oak_log"}],
        "cornerEnd": [{"type": "set", "position": [0, 0, 0], "block": "minecraft:oak_log"}],
        "bayWidth": 3,
        "separatorPost": [{"type": "set", "position": [0, 0, 0], "block": "minecraft:oak_log"}],
        "bay": [{"type": "fill", "from": [0, 0, 0], "to": [2, 0, 0], "block": "minecraft:stone"}],
        "slotOverrides": {
            "center": [
                {"type": "fill", "from": [0, 0, 0], "to": [2, 0, 0], "block": "minecraft:glass"}
            ]
        },
    }

    with pytest.raises(SceneValidationError) as exc:
        compile_scene(_scene([base_node]))
    d = exc.value.diagnostics[0]
    assert d.code == "SPAN_EVEN_CENTER_REJECTED"
    assert d.details["bayCount"] == 4
    assert d.details["candidateIndices"] == [1, 2]

    # pair_center: bay 1 (5..7) と bay 2 (9..11) の両方
    _, vol_pair = compile_to_block_volume(
        _scene([{**base_node, "evenCenterPolicy": "pair_center"}])
    )
    assert vol_pair.get(Vec3(1, 0, 0)) == BlockState.of("stone")
    assert vol_pair.get(Vec3(5, 0, 0)) == BlockState.of("glass")
    assert vol_pair.get(Vec3(9, 0, 0)) == BlockState.of("glass")
    assert vol_pair.get(Vec3(13, 0, 0)) == BlockState.of("stone")

    # bias_low: bay 1 (5..7) のみ
    _, vol_low = compile_to_block_volume(_scene([{**base_node, "evenCenterPolicy": "bias_low"}]))
    assert vol_low.get(Vec3(5, 0, 0)) == BlockState.of("glass")
    assert vol_low.get(Vec3(9, 0, 0)) == BlockState.of("stone")


def test_span_layout_rotation_and_mirror_state_transforms() -> None:
    """SpanLayout の 90度回転・鏡映で座標とブロック状態（階段・ドア）が連動変換される。"""
    doc = _scene(
        palette={
            "sill": "minecraft:oak_stairs[facing=north,half=top]",
            "door": "minecraft:oak_door[facing=north,hinge=left,half=lower]",
        },
        nodes=[
            {
                "type": "span_layout",
                "nodeId": "east_facade",
                "origin": [10, 0, 2],
                "axis": "x",
                "rotation": 90,
                "totalLength": 7,
                "bayWidth": 3,
                "separatorWidth": 1,
                "separatorPost": [
                    {"type": "set", "position": [0, 0, 0], "block": "minecraft:oak_log"}
                ],
                "bay": [{"type": "set", "position": [1, 0, 0], "palette": "sill"}],
                "slotOverrides": {
                    "last": [{"type": "set", "position": [1, 0, 0], "palette": "door"}]
                },
            },
            {
                "type": "span_layout",
                "nodeId": "mirrored_facade",
                "origin": [20, 0, 2],
                "axis": "x",
                "mirror": "x",
                "totalLength": 3,
                "bayWidth": 3,
                "bay": [{"type": "set", "position": [1, 0, 0], "palette": "door"}],
            },
        ],
    )
    _, vol = compile_to_block_volume(doc)
    # 90度時計回り: x 軸の進行方向が +z 方向へ回る
    # bay[0] のローカル (1, 0, 0) -> (0, 0, 1) + (10, 0, 2) = (10, 0, 3), facing north -> east
    assert vol.get(Vec3(10, 0, 3)) == BlockState.parse("minecraft:oak_stairs[facing=east,half=top]")
    # sep[0] のローカル (3, 0, 0) -> (0, 0, 3) + (10, 0, 2) = (10, 0, 5)
    assert vol.get(Vec3(10, 0, 5)) == BlockState.of("oak_log")
    # bay[1] ("last") のローカル (4+1, 0, 0) -> (0, 0, 5) + (10, 0, 2) = (10, 0, 7)
    assert vol.get(Vec3(10, 0, 7)) == BlockState.parse(
        "minecraft:oak_door[facing=east,half=lower,hinge=left]"
    )

    # mirror="x": (1,0,0)->(-1,0,0)+(20,0,2)=(19,0,2), hinge left->right
    assert vol.get(Vec3(19, 0, 2)) == BlockState.parse(
        "minecraft:oak_door[facing=north,half=lower,hinge=right]"
    )


# --- BlockVolume と RegionVolume の展開同値性テスト ---------------------------


@pytest.mark.parametrize("region_size", [Vec3(4, 3, 4), Vec3(7, 5, 7), Vec3(32, 32, 32)])
def test_block_volume_and_region_volume_equivalence(region_size: Vec3) -> None:
    """複合シーンで BlockVolume と領域分割 RegionVolume の展開結果が 1 セル単位で一致する。"""
    doc = _scene(
        size=[24, 12, 24],
        palette={
            "plinth": "minecraft:stone_bricks",
            "wall": "minecraft:white_concrete",
            "post": "minecraft:dark_oak_log[axis=y]",
            "stairs": "minecraft:oak_stairs[facing=north,half=bottom]",
            "mossy": "minecraft:mossy_stone_bricks",
        },
        nodes=[
            {
                "type": "fill",
                "nodeId": "base_plinth",
                "role": "foundation",
                "reserved": "structure",
                "from": [1, 0, 1],
                "to": [21, 0, 21],
                "palette": "plinth",
            },
            {
                "type": "replace",
                "nodeId": "plinth_accent",
                "from": [1, 0, 1],
                "to": [21, 0, 4],
                "match": {"palette": "plinth"},
                "palette": "mossy",
                "onConflict": "skip",
            },
            {
                "type": "span_layout",
                "nodeId": "north_wall",
                "role": "facade",
                "origin": [1, 1, 1],
                "axis": "x",
                "totalLength": 21,
                "cornerStart": [
                    {"type": "fill", "from": [0, 0, 0], "to": [0, 3, 0], "palette": "post"}
                ],
                "cornerEnd": [
                    {"type": "fill", "from": [0, 0, 0], "to": [0, 3, 0], "palette": "post"}
                ],
                "bayWidth": 3,
                "separatorPost": [
                    {"type": "fill", "from": [0, 0, 0], "to": [0, 3, 0], "palette": "post"}
                ],
                "bay": [
                    {"type": "fill", "from": [0, 0, 0], "to": [2, 3, 0], "palette": "wall"},
                    {
                        "type": "set",
                        "position": [1, 1, 0],
                        "palette": "stairs",
                        "state": {"half": "top"},
                    },
                ],
                "slotOverrides": {"center": []},
            },
            {
                "type": "group",
                "nodeId": "rotated_east_wing",
                "origin": [21, 1, 1],
                "rotation": 90,
                "children": [
                    {
                        "type": "span_layout",
                        "origin": [0, 0, 0],
                        "axis": "x",
                        "totalLength": 13,
                        "cornerStart": [
                            {"type": "fill", "from": [0, 0, 0], "to": [0, 2, 0], "palette": "post"}
                        ],
                        "cornerEnd": [
                            {"type": "fill", "from": [0, 0, 0], "to": [0, 2, 0], "palette": "post"}
                        ],
                        "bayWidth": 3,
                        "separatorPost": [
                            {"type": "fill", "from": [0, 0, 0], "to": [0, 2, 0], "palette": "post"}
                        ],
                        "bay": [
                            {"type": "fill", "from": [0, 0, 0], "to": [2, 2, 0], "palette": "wall"},
                            {"type": "set", "position": [1, 2, 0], "palette": "stairs"},
                        ],
                    }
                ],
            },
            {
                "type": "radial_place",
                "nodeId": "courtyard_lanterns",
                "center": [11, 1, 11],
                "radius": 4,
                "count": 8,
                "facingMode": "outward",
                "children": [
                    {"type": "set", "position": [0, 0, 0], "palette": "stairs"},
                ],
            },
            {
                "type": "carve",
                "nodeId": "passage_cut",
                "from": [10, 1, 1],
                "to": [12, 2, 2],
            },
        ],
    )

    compiled_bv, bv = compile_to_block_volume(doc)
    compiled_rv, rvs = compile_to_region_volumes(doc, region_size=region_size)

    assert compiled_bv.bounds == compiled_rv.bounds
    assert compiled_bv.node_bounds == compiled_rv.node_bounds

    bv_blocks, bv_attrs = _block_volume_snapshot(bv)
    rv_blocks, rv_attrs = _merge_region_volumes(rvs)

    assert bv_blocks == rv_blocks
    assert bv_attrs == rv_attrs


def test_rotated_group_replace_and_conditional_carve() -> None:
    """回転済み group 内の replace が向き連動で一致し、match 付き carve が対象のみ削る。"""
    doc = _scene(
        nodes=[
            {
                "type": "group",
                "nodeId": "rotated",
                "origin": [5, 0, 5],
                "rotation": 90,
                "children": [
                    {
                        "type": "fill",
                        "from": [0, 0, 0],
                        "to": [2, 0, 0],
                        "block": "minecraft:oak_stairs[facing=north]",
                    },
                    {
                        "type": "replace",
                        "from": [0, 0, 0],
                        "to": [1, 0, 0],
                        "match": "minecraft:oak_stairs[facing=north]",
                        "block": "minecraft:spruce_stairs[facing=north]",
                    },
                    {
                        "type": "carve",
                        "from": [0, 0, 0],
                        "to": [2, 0, 0],
                        "match": "minecraft:oak_stairs",
                    },
                ],
            }
        ],
    )
    _, vol = compile_to_block_volume(doc)
    # 90度回転: (0,0,0)->(5,0,5), (1,0,0)->(5,0,6), (2,0,0)->(5,0,7), facing north->east
    assert vol.get(Vec3(5, 0, 5)) == BlockState.parse("minecraft:spruce_stairs[facing=east]")
    assert vol.get(Vec3(5, 0, 6)) == BlockState.parse("minecraft:spruce_stairs[facing=east]")
    assert vol.get(Vec3(5, 0, 7)) == BlockState.of("air")


def test_span_layout_error_diagnostics_and_y_z_axes() -> None:
    # 内法長不足
    with pytest.raises(SceneValidationError) as exc_short:
        compile_scene(
            _scene([
                {
                    "type": "span_layout",
                    "nodeId": "short",
                    "totalLength": 3,
                    "cornerStartWidth": 2,
                    "cornerEndWidth": 2,
                    "bayWidth": 2,
                    "bay": [],
                }
            ])
        )
    assert exc_short.value.diagnostics[0].code == "SPAN_TOO_SHORT"

    # スロット範囲外
    with pytest.raises(SceneValidationError) as exc_oob:
        compile_scene(
            _scene([
                {
                    "type": "span_layout",
                    "nodeId": "oob",
                    "totalLength": 6,
                    "bayWidth": 3,
                    "bay": [],
                    "slotOverrides": {"2": []},
                }
            ])
        )
    assert exc_oob.value.diagnostics[0].code == "SPAN_SLOT_OUT_OF_RANGE"

    # スロット競合 ("0" と "first")
    with pytest.raises(SceneValidationError) as exc_conflict:
        compile_scene(
            _scene([
                {
                    "type": "span_layout",
                    "nodeId": "conflict",
                    "totalLength": 6,
                    "bayWidth": 3,
                    "bay": [],
                    "slotOverrides": {"0": [], "first": []},
                }
            ])
        )
    assert exc_conflict.value.diagnostics[0].code == "SPAN_SLOT_CONFLICT"

    # y 軸・z 軸展開
    _, vol = compile_to_block_volume(
        _scene([
            {
                "type": "span_layout",
                "nodeId": "y_tower",
                "origin": [0, 0, 0],
                "axis": "y",
                "totalLength": 5,
                "bayWidth": 2,
                "separatorWidth": 1,
                "separatorPost": [
                    {"type": "set", "position": [0, 0, 0], "block": "minecraft:oak_planks"}
                ],
                "bay": [{"type": "set", "position": [0, 0, 0], "block": "minecraft:stone"}],
            },
            {
                "type": "span_layout",
                "nodeId": "z_colonnade",
                "origin": [4, 0, 0],
                "axis": "z",
                "totalLength": 5,
                "bayWidth": 2,
                "separatorWidth": 1,
                "separatorPost": [
                    {"type": "set", "position": [0, 0, 0], "block": "minecraft:oak_planks"}
                ],
                "bay": [{"type": "set", "position": [0, 0, 0], "block": "minecraft:stone"}],
            },
        ])
    )
    assert vol.get(Vec3(0, 0, 0)) == BlockState.of("stone")
    assert vol.get(Vec3(0, 2, 0)) == BlockState.of("oak_planks")
    assert vol.get(Vec3(0, 3, 0)) == BlockState.of("stone")
    assert vol.get(Vec3(4, 0, 0)) == BlockState.of("stone")
    assert vol.get(Vec3(4, 0, 2)) == BlockState.of("oak_planks")
    assert vol.get(Vec3(4, 0, 3)) == BlockState.of("stone")


def test_default_minecraft_version_is_26_4_1_and_explicit_versions_work() -> None:
    """minecraftVersion 省略時は 26.4.1 が既定となり、既存 4 版の明示指定も動作する。"""
    doc_default: dict[str, Any] = {
        "formatVersion": 2,
        "nodes": [
            {
                "type": "set",
                "nodeId": "p1",
                "position": [0, 0, 0],
                "block": "minecraft:calcite_pillar",
            }
        ],
    }
    parsed = parse_scene(doc_default)
    assert parsed.minecraft_version == "26.4.1"
    compiled, vol = compile_to_block_volume(doc_default)
    assert compiled.scene.minecraft_version == "26.4.1"
    assert vol.get(Vec3(0, 0, 0)) == BlockState.of("calcite_pillar")

    # 既存 26.3 を明示指定した場合は 26.4.1 専用ブロックが拒否される
    doc_26_3 = {**doc_default, "minecraftVersion": "26.3"}
    with pytest.raises(SceneValidationError) as exc:
        compile_scene(doc_26_3)
    assert any(d.code == "INVALID_BLOCK_STATE" for d in exc.value.diagnostics)
