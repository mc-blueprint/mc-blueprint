"""v2 halo 参照付き AutoStateLinker の単体テスト・領域境界一致テスト。"""

from __future__ import annotations

from typing import Any

import pytest

from mcblueprint.errors import BlueprintError
from mcblueprint.model.block import BlockState
from mcblueprint.model.vec import AABB, Vec3
from mcblueprint.v2 import (
    DEFAULT_HALO_MARGIN,
    AutoStateLinker,
    SceneValidationError,
    apply_auto_state,
    compile_to_block_volume,
    compile_to_region_volumes,
    expand_region_with_halo,
    parse_scene,
)
from mcblueprint.v2.block_index import DEFAULT_MINECRAFT_VERSION
from mcblueprint.volume import BlockVolume, RegionVolume

ALL_VERSIONS = ("1.21.11", "26.1.2", "26.2", "26.3", "26.4.1")


def _merge_regions(regions: list[RegionVolume]) -> dict[Vec3, BlockState]:
    merged: dict[Vec3, BlockState] = {}
    for rv in regions:
        for pos, state in rv:
            assert pos not in merged, f"領域間でセル {pos} が重複しています"
            merged[pos] = state
    return merged


def _tile_bounds(bounds: AABB, region_size: Vec3) -> list[AABB]:
    tiles: list[AABB] = []
    for y0 in range(bounds.min.y, bounds.max.y + 1, region_size.y):
        y1 = min(y0 + region_size.y - 1, bounds.max.y)
        for z0 in range(bounds.min.z, bounds.max.z + 1, region_size.z):
            z1 = min(z0 + region_size.z - 1, bounds.max.z)
            for x0 in range(bounds.min.x, bounds.max.x + 1, region_size.x):
                x1 = min(x0 + region_size.x - 1, bounds.max.x)
                tiles.append(AABB(Vec3(x0, y0, z0), Vec3(x1, y1, z1)))
    return tiles


# --- 階段コーナー shape 全パターン --------------------------------------------


@pytest.mark.parametrize(
    ("center_facing", "neighbor_offset", "neighbor_facing", "expected_shape"),
    [
        # outer_left: front(north) に ccw(north)=west 向きの階段
        ("north", Vec3(0, 0, -1), "west", "outer_left"),
        # outer_right: front(north) に cw(north)=east 向きの階段
        ("north", Vec3(0, 0, -1), "east", "outer_right"),
        # inner_left: back(south) に ccw(north)=west 向きの階段
        ("north", Vec3(0, 0, 1), "west", "inner_left"),
        # inner_right: back(south) に cw(north)=east 向きの階段
        ("north", Vec3(0, 0, 1), "east", "inner_right"),
        # 他方位でも同様に成立することを確認
        ("east", Vec3(1, 0, 0), "north", "outer_left"),
        ("east", Vec3(1, 0, 0), "south", "outer_right"),
        ("south", Vec3(0, 0, -1), "east", "inner_left"),
        ("west", Vec3(1, 0, 0), "north", "inner_right"),
    ],
)
def test_stairs_all_corner_shapes(
    center_facing: str,
    neighbor_offset: Vec3,
    neighbor_facing: str,
    expected_shape: str,
) -> None:
    vol = BlockVolume()
    center = Vec3(5, 0, 5)
    vol.set(center, BlockState.of("oak_stairs", facing=center_facing, half="bottom"))
    vol.set(
        center + neighbor_offset,
        BlockState.of("oak_stairs", facing=neighbor_facing, half="bottom"),
    )

    result = apply_auto_state(vol)
    state = vol.get(center)
    assert state is not None
    assert state.get("shape") == expected_shape
    assert result.stairs_updated >= 1


def test_stairs_straight_when_different_half_or_same_side_blocks_corner() -> None:
    vol = BlockVolume()
    # half が異なる階段とはコーナー結合しない
    vol.set(Vec3(0, 0, 0), BlockState.of("oak_stairs", facing="north", half="bottom"))
    vol.set(Vec3(0, 0, -1), BlockState.of("oak_stairs", facing="west", half="top"))

    # outer_left の反対側（east）に同 facing・同 half の階段がある場合は straight を維持
    vol.set(Vec3(5, 0, 5), BlockState.of("oak_stairs", facing="north", half="bottom"))
    vol.set(Vec3(5, 0, 4), BlockState.of("oak_stairs", facing="west", half="bottom"))
    vol.set(Vec3(6, 0, 5), BlockState.of("oak_stairs", facing="north", half="bottom"))

    apply_auto_state(vol)
    assert vol.get(Vec3(0, 0, 0)) == BlockState.of(
        "oak_stairs", facing="north", half="bottom", shape="straight"
    )
    assert vol.get(Vec3(5, 0, 5)) == BlockState.of(
        "oak_stairs", facing="north", half="bottom", shape="straight"
    )


# --- 柵・塀・ガラス板・鉄格子の接続 -------------------------------------------


def test_fence_connections_wood_nether_gate_full_and_exceptions() -> None:
    vol = BlockVolume()
    # 中央の木柵
    center = Vec3(5, 0, 5)
    vol.set(center, BlockState.of("oak_fence"))
    vol.set(center + Vec3(0, 0, -1), BlockState.of("spruce_fence"))  # north: 同系木柵 -> true
    vol.set(center + Vec3(1, 0, 0), BlockState.of("stone_bricks"))  # east: フルブロック -> true
    vol.set(center + Vec3(0, 0, 1), BlockState.of("nether_brick_fence"))  # south: 異系柵 -> false
    vol.set(center + Vec3(-1, 0, 0), BlockState.of("oak_leaves"))  # west: 葉（例外） -> false

    # フェンスゲート（直交のみ接続）とバリア（例外で非接続）
    f2 = Vec3(10, 0, 5)
    vol.set(f2, BlockState.of("oak_fence"))
    vol.set(f2 + Vec3(0, 0, -1), BlockState.of("oak_fence_gate", facing="east"))  # 直交 -> true
    vol.set(f2 + Vec3(0, 0, 1), BlockState.of("oak_fence_gate", facing="south"))  # 平行 -> false
    vol.set(f2 + Vec3(1, 0, 0), BlockState.of("barrier"))  # 例外 -> false

    # ネザーレンガ柵同士は接続
    nf = Vec3(15, 0, 5)
    vol.set(nf, BlockState.of("nether_brick_fence"))
    vol.set(nf + Vec3(1, 0, 0), BlockState.of("nether_brick_fence"))

    result = apply_auto_state(vol)
    assert result.connections_updated >= 3

    st_center = vol.get(center)
    assert st_center is not None
    assert (
        st_center.get("north"),
        st_center.get("east"),
        st_center.get("south"),
        st_center.get("west"),
    ) == ("true", "true", "false", "false")

    st_f2 = vol.get(f2)
    assert st_f2 is not None
    assert (
        st_f2.get("north"),
        st_f2.get("east"),
        st_f2.get("south"),
        st_f2.get("west"),
    ) == ("true", "false", "false", "false")

    st_nf = vol.get(nf)
    assert st_nf is not None
    assert st_nf.get("east") == "true"


def test_pane_and_iron_bars_connections() -> None:
    vol = BlockVolume()
    p = Vec3(2, 0, 2)
    vol.set(p, BlockState.of("glass_pane"))
    vol.set(p + Vec3(1, 0, 0), BlockState.of("iron_bars"))  # pane <-> iron_bars
    vol.set(p + Vec3(-1, 0, 0), BlockState.of("cobblestone_wall"))  # pane <-> wall
    vol.set(p + Vec3(0, 0, -1), BlockState.of("white_concrete"))  # pane <-> full
    # iron_bars の東側に色付きガラス板
    vol.set(p + Vec3(2, 0, 0), BlockState.of("blue_stained_glass_pane"))

    apply_auto_state(vol)

    st_pane = vol.get(p)
    assert st_pane is not None
    assert (
        st_pane.get("north"),
        st_pane.get("east"),
        st_pane.get("south"),
        st_pane.get("west"),
    ) == ("true", "true", "false", "true")

    st_bars = vol.get(p + Vec3(1, 0, 0))
    assert st_bars is not None
    assert (
        st_bars.get("north"),
        st_bars.get("east"),
        st_bars.get("south"),
        st_bars.get("west"),
    ) == ("false", "true", "false", "true")


def test_wall_low_tall_and_up_rules() -> None:
    vol = BlockVolume()
    # 1. 直線 3 連の塀（上空は空気）: 両端 up=true, 中央 up=false, 全辺 low
    for x in range(3):
        vol.set(Vec3(x, 0, 0), BlockState.of("cobblestone_wall"))

    # 2. 直線 3 連の塀の上にフルブロック梁: 中央は east/west=tall, up=false
    for x in range(3):
        vol.set(Vec3(x, 0, 4), BlockState.of("stone_brick_wall"))
        vol.set(Vec3(x, 1, 4), BlockState.of("stone_bricks"))

    # 3. 直線 3 連の塀の中央上に松明: 中央は east/west=low, up=true
    for x in range(3):
        vol.set(Vec3(x, 0, 8), BlockState.of("cobblestone_wall"))
    vol.set(Vec3(1, 1, 8), BlockState.of("torch"))

    # 4. 2 段積み塀（上段は北接続あり・東接続なし → 下段は north=tall, east=low, up=true）
    vol.set(Vec3(10, 0, 10), BlockState.of("cobblestone_wall"))
    vol.set(Vec3(10, 0, 9), BlockState.of("cobblestone_wall"))
    vol.set(Vec3(11, 0, 10), BlockState.of("cobblestone_wall"))
    vol.set(Vec3(10, 1, 10), BlockState.of("cobblestone_wall"))
    vol.set(Vec3(10, 1, 9), BlockState.of("cobblestone_wall"))

    apply_auto_state(vol)

    # ケース 1
    w_end = vol.get(Vec3(0, 0, 0))
    w_mid = vol.get(Vec3(1, 0, 0))
    assert w_end is not None and w_mid is not None
    assert w_end.get("east") == "low" and w_end.get("up") == "true"
    assert w_mid.get("west") == "low" and w_mid.get("east") == "low" and w_mid.get("up") == "false"

    # ケース 2
    w_beam = vol.get(Vec3(1, 0, 4))
    assert w_beam is not None
    assert (
        w_beam.get("west"),
        w_beam.get("east"),
        w_beam.get("north"),
        w_beam.get("south"),
        w_beam.get("up"),
    ) == ("tall", "tall", "none", "none", "false")

    # ケース 3
    w_torch = vol.get(Vec3(1, 0, 8))
    assert w_torch is not None
    assert w_torch.get("west") == "low"
    assert w_torch.get("east") == "low"
    assert w_torch.get("up") == "true"

    # ケース 4
    w_stack = vol.get(Vec3(10, 0, 10))
    assert w_stack is not None
    assert w_stack.get("north") == "tall"
    assert w_stack.get("east") == "low"
    assert w_stack.get("up") == "true"


# --- 葉 persistent=true 自動付与 ----------------------------------------------


def test_leaves_get_persistent_true_and_preserve_other_props() -> None:
    vol = BlockVolume()
    vol.set(Vec3(0, 0, 0), BlockState.of("oak_leaves"))
    vol.set(Vec3(1, 0, 0), BlockState.of("cherry_leaves", waterlogged="true", distance="3"))
    vol.set(Vec3(2, 0, 0), BlockState.of("birch_leaves", persistent="true"))

    result = apply_auto_state(vol)
    assert result.leaves_updated == 2

    s0 = vol.get(Vec3(0, 0, 0))
    s1 = vol.get(Vec3(1, 0, 0))
    s2 = vol.get(Vec3(2, 0, 0))
    assert s0 is not None and s0.get("persistent") == "true"
    assert s1 is not None
    assert s1.get("persistent") == "true"
    assert s1.get("waterlogged") == "true"
    assert s1.get("distance") == "3"
    assert s2 is not None and s2.get("persistent") == "true"


# --- 二体ブロック（ドア・ベッド・2 段植物）ペア補完と整合 ----------------------


def test_multicell_door_bed_and_tall_plant_completion_and_alignment() -> None:
    vol = BlockVolume()
    # 1. ドア下段のみ -> 上段を自動補完
    vol.set(
        Vec3(0, 0, 0),
        BlockState.of("oak_door", facing="east", half="lower", hinge="right", open="true"),
    )
    # 2. ドア上段のみ -> 下段を自動補完
    vol.set(
        Vec3(2, 1, 0),
        BlockState.of("spruce_door", facing="south", half="upper", open="true"),
    )
    # 3. ドア上下不整合 -> lower に upper を揃える
    vol.set(
        Vec3(4, 0, 0),
        BlockState.of("oak_door", facing="west", half="lower", hinge="right", open="true"),
    )
    vol.set(
        Vec3(4, 1, 0),
        BlockState.of("oak_door", facing="north", half="upper", hinge="left", open="false"),
    )
    # 4. ベッド foot のみ -> facing 方向へ head を自動補完
    vol.set(Vec3(0, 0, 5), BlockState.of("red_bed", facing="east", part="foot"))
    # 5. ベッド head のみ -> 逆方向へ foot を自動補完
    vol.set(Vec3(5, 0, 5), BlockState.of("blue_bed", facing="south", part="head"))
    # 6. ベッド不整合 -> foot に head を揃える
    vol.set(Vec3(0, 0, 8), BlockState.of("white_bed", facing="east", part="foot", occupied="true"))
    vol.set(
        Vec3(1, 0, 8),
        BlockState.of("white_bed", facing="north", part="head", occupied="false"),
    )
    # 7. 2 段植物下段のみ -> 上段を自動補完
    vol.set(Vec3(8, 0, 0), BlockState.of("rose_bush", half="lower"))
    # 8. 対セルが固形ブロックで塞がれている場合は上書きしない
    vol.set(Vec3(10, 0, 0), BlockState.of("oak_door", facing="north", half="lower"))
    vol.set(Vec3(10, 1, 0), BlockState.of("stone"))

    result = apply_auto_state(vol)
    assert result.completed_partners == 5

    # 1. ドア上段補完
    d1_up = vol.get(Vec3(0, 1, 0))
    assert d1_up is not None
    assert (
        d1_up.id,
        d1_up.get("half"),
        d1_up.get("facing"),
        d1_up.get("hinge"),
        d1_up.get("open"),
    ) == (
        "minecraft:oak_door",
        "upper",
        "east",
        "right",
        "true",
    )

    # 2. ドア下段補完
    d2_lo = vol.get(Vec3(2, 0, 0))
    assert d2_lo is not None
    assert (d2_lo.id, d2_lo.get("half"), d2_lo.get("facing"), d2_lo.get("open")) == (
        "minecraft:spruce_door",
        "lower",
        "south",
        "true",
    )

    # 3. ドア整合
    d3_up = vol.get(Vec3(4, 1, 0))
    assert d3_up is not None
    assert (d3_up.get("facing"), d3_up.get("hinge"), d3_up.get("open")) == ("west", "right", "true")

    # 4. ベッド head 補完
    b1_head = vol.get(Vec3(1, 0, 5))
    assert b1_head is not None
    assert (b1_head.id, b1_head.get("part"), b1_head.get("facing")) == (
        "minecraft:red_bed",
        "head",
        "east",
    )

    # 5. ベッド foot 補完（facing=south なので foot は北側 z=4）
    b2_foot = vol.get(Vec3(5, 0, 4))
    assert b2_foot is not None
    assert (b2_foot.id, b2_foot.get("part"), b2_foot.get("facing")) == (
        "minecraft:blue_bed",
        "foot",
        "south",
    )

    # 6. ベッド整合
    b3_head = vol.get(Vec3(1, 0, 8))
    assert b3_head is not None
    assert (b3_head.get("part"), b3_head.get("facing"), b3_head.get("occupied")) == (
        "head",
        "east",
        "true",
    )

    # 7. 2 段植物上段補完
    p_up = vol.get(Vec3(8, 1, 0))
    assert p_up is not None
    assert (p_up.id, p_up.get("half")) == ("minecraft:rose_bush", "upper")

    # 8. 固形ブロックは保護
    assert vol.get(Vec3(10, 1, 0)) == BlockState.of("stone")


# --- lock_state 保護 ----------------------------------------------------------


def test_lock_state_protects_positions_and_scene_nodes() -> None:
    # 座標集合による lock_state 保護
    vol = BlockVolume()
    locked_stair = Vec3(0, 0, 0)
    vol.set(
        locked_stair,
        BlockState.of("oak_stairs", facing="north", half="bottom", shape="straight"),
    )
    vol.set(Vec3(0, 0, -1), BlockState.of("oak_stairs", facing="west", half="bottom"))
    locked_leaf = Vec3(3, 0, 0)
    vol.set(locked_leaf, BlockState.of("oak_leaves", persistent="false"))
    locked_fence = Vec3(5, 0, 0)
    vol.set(locked_fence, BlockState.of("oak_fence", east="false"))
    vol.set(Vec3(6, 0, 0), BlockState.of("stone"))

    result = apply_auto_state(
        vol, locked_positions={locked_stair, locked_leaf, locked_fence}
    )
    assert result.skipped_locked == 3
    assert vol.get(locked_stair) == BlockState.of(
        "oak_stairs", facing="north", half="bottom", shape="straight"
    )
    assert vol.get(locked_leaf) == BlockState.of("oak_leaves", persistent="false")
    assert vol.get(locked_fence) == BlockState.of("oak_fence", east="false")

    # Scene IR の lockState / lock_state（Group 継承含む）による保護
    scene_doc: dict[str, Any] = {
        "formatVersion": 2,
        "nodes": [
            {
                "type": "set",
                "nodeId": "locked_corner",
                "position": [0, 0, 1],
                "block": "minecraft:oak_stairs[facing=north,half=bottom,shape=straight]",
                "lockState": True,
            },
            {
                "type": "set",
                "nodeId": "unlocked_neighbor",
                "position": [0, 0, 0],
                "block": "minecraft:oak_stairs[facing=west,half=bottom]",
            },
            {
                "type": "group",
                "nodeId": "locked_group",
                "lock_state": True,
                "children": [
                    {
                        "type": "set",
                        "nodeId": "grouped_leaf",
                        "position": [2, 0, 0],
                        "block": "minecraft:oak_leaves[persistent=false]",
                    },
                    {
                        "type": "set",
                        "nodeId": "explicit_unlock",
                        "position": [3, 0, 0],
                        "block": "minecraft:oak_leaves[persistent=false]",
                        "lockState": False,
                    },
                ],
            },
        ],
    }
    compiled, bvol = compile_to_block_volume(scene_doc, auto_state=True)
    assert "locked_corner" in compiled.locked_node_ids
    assert "grouped_leaf" in compiled.locked_node_ids
    assert "explicit_unlock" not in compiled.locked_node_ids

    assert bvol.get(Vec3(0, 0, 1)) == BlockState.of(
        "oak_stairs", facing="north", half="bottom", shape="straight"
    )
    assert bvol.get(Vec3(2, 0, 0)) == BlockState.of("oak_leaves", persistent="false")
    unlocked_leaf = bvol.get(Vec3(3, 0, 0))
    assert unlocked_leaf is not None and unlocked_leaf.get("persistent") == "true"


def test_lock_state_ir_validation_rejects_conflict_and_non_bool() -> None:
    with pytest.raises(SceneValidationError):
        parse_scene(
            {
                "formatVersion": 2,
                "nodes": [
                    {
                        "type": "set",
                        "position": [0, 0, 0],
                        "block": "minecraft:stone",
                        "lockState": True,
                        "lock_state": True,
                    }
                ],
            }
        )

    with pytest.raises(SceneValidationError):
        parse_scene(
            {
                "formatVersion": 2,
                "nodes": [
                    {
                        "type": "set",
                        "position": [0, 0, 0],
                        "block": "minecraft:stone",
                        "lockState": "yes",
                    }
                ],
            }
        )


# --- halo 参照による BlockVolume vs RegionVolume 100% 完全一致 ----------------


def _build_boundary_crossing_scene() -> dict[str, Any]:
    """X=4,8 / Y=4 / Z=4,8 の領域境界を跨ぐ全種ブロック複合シーンを構築する。"""
    return {
        "formatVersion": 2,
        "minecraftVersion": DEFAULT_MINECRAFT_VERSION,
        "nodes": [
            # 土台床（境界全体を覆う 0..15, y=0..6 の外枠確保）
            {
                "type": "fill",
                "nodeId": "floor",
                "from": [0, 0, 0],
                "to": [15, 0, 15],
                "block": "minecraft:stone_bricks",
            },
            # 境界 (x=3/4, z=3/4) を跨ぐ階段コーナー群（outer/inner 複合）
            {
                "type": "set",
                "nodeId": "stair_1",
                "position": [3, 1, 4],
                "block": "minecraft:oak_stairs[facing=north,half=bottom]",
            },
            {
                "type": "set",
                "nodeId": "stair_2",
                "position": [3, 1, 3],
                "block": "minecraft:oak_stairs[facing=west,half=bottom]",
            },
            {
                "type": "set",
                "nodeId": "stair_3",
                "position": [2, 1, 4],
                "block": "minecraft:oak_stairs[facing=north,half=bottom]",
            },
            {
                "type": "set",
                "nodeId": "stair_4",
                "position": [5, 1, 3],
                "block": "minecraft:oak_stairs[facing=north,half=bottom]",
            },
            {
                "type": "set",
                "nodeId": "stair_5",
                "position": [5, 1, 4],
                "block": "minecraft:oak_stairs[facing=east,half=bottom]",
            },
            # 境界 (x=7/8) を跨ぐ柵・ゲート・ガラス板・鉄格子
            {
                "type": "fill",
                "nodeId": "fence_row",
                "from": [6, 1, 4],
                "to": [9, 1, 4],
                "block": "minecraft:oak_fence",
            },
            {
                "type": "set",
                "nodeId": "gate_cross",
                "position": [7, 1, 3],
                "block": "minecraft:oak_fence_gate[facing=east]",
            },
            {
                "type": "set",
                "nodeId": "pane_a",
                "position": [7, 1, 7],
                "block": "minecraft:glass_pane",
            },
            {
                "type": "set",
                "nodeId": "bars_b",
                "position": [8, 1, 7],
                "block": "minecraft:iron_bars",
            },
            {
                "type": "set",
                "nodeId": "wall_c",
                "position": [8, 1, 8],
                "block": "minecraft:cobblestone_wall",
            },
            # Y=3/4 境界を跨ぐ 2 段積み塀＋上梁＋松明
            {
                "type": "fill",
                "nodeId": "wall_lower",
                "from": [2, 3, 10],
                "to": [6, 3, 10],
                "block": "minecraft:stone_brick_wall",
            },
            {
                "type": "fill",
                "nodeId": "wall_upper",
                "from": [3, 4, 10],
                "to": [5, 4, 10],
                "block": "minecraft:stone_brick_wall",
            },
            {
                "type": "set",
                "nodeId": "wall_beam",
                "position": [4, 5, 10],
                "block": "minecraft:stone_bricks",
            },
            # Y=3/4 境界を跨ぐドア（lower が y=3、補完される upper が y=4）
            {
                "type": "set",
                "nodeId": "boundary_door",
                "position": [11, 3, 3],
                "block": "minecraft:oak_door[facing=east,half=lower,open=true,hinge=right]",
            },
            # X=7/8 境界を跨ぐベッド（foot が x=7、補完される head が x=8）
            {
                "type": "set",
                "nodeId": "boundary_bed",
                "position": [7, 1, 12],
                "block": "minecraft:red_bed[facing=east,part=foot]",
            },
            # Z=7/8 境界を跨ぐ葉ブロック（一方は lockState=True）
            {
                "type": "set",
                "nodeId": "leaf_unlocked",
                "position": [12, 1, 7],
                "block": "minecraft:oak_leaves",
            },
            {
                "type": "set",
                "nodeId": "leaf_locked",
                "position": [12, 1, 8],
                "block": "minecraft:oak_leaves[persistent=false]",
                "lockState": True,
            },
            # 天井マーカー（bounds が y=0..6 を確実に含むように）
            {
                "type": "set",
                "nodeId": "top_marker",
                "position": [15, 6, 15],
                "block": "minecraft:stone",
            },
        ],
    }


@pytest.mark.parametrize(
    "region_size",
    [
        Vec3(3, 3, 3),
        Vec3(4, 4, 4),
        Vec3(8, 4, 8),
        Vec3(16, 16, 16),
    ],
)
def test_block_volume_and_region_volume_100_percent_equivalence(region_size: Vec3) -> None:
    doc = _build_boundary_crossing_scene()
    _, bvol = compile_to_block_volume(doc, auto_state=True)
    _, rvols = compile_to_region_volumes(doc, region_size=region_size, auto_state=True)

    bv_cells = dict(bvol)
    rv_cells = _merge_regions(rvols)

    assert rv_cells == bv_cells

    # 主要な境界跨ぎセルが期待どおり自動補完されていることも検証
    assert bvol.get(Vec3(3, 1, 4)) == BlockState.of(
        "oak_stairs", facing="north", half="bottom", shape="outer_left"
    )
    door_upper = bvol.get(Vec3(11, 4, 3))
    assert door_upper is not None
    assert (
        door_upper.id,
        door_upper.get("half"),
        door_upper.get("facing"),
        door_upper.get("open"),
    ) == (
        "minecraft:oak_door",
        "upper",
        "east",
        "true",
    )
    bed_head = bvol.get(Vec3(8, 1, 12))
    assert bed_head is not None
    assert (bed_head.id, bed_head.get("part"), bed_head.get("facing")) == (
        "minecraft:red_bed",
        "head",
        "east",
    )
    leaf_unlocked = bvol.get(Vec3(12, 1, 7))
    assert leaf_unlocked is not None and leaf_unlocked.get("persistent") == "true"
    assert bvol.get(Vec3(12, 1, 8)) == BlockState.of("oak_leaves", persistent="false")


def test_direct_region_volume_with_explicit_halo_matches_block_volume() -> None:
    """CompiledScene を経由せず直接構築した BlockVolume / RegionVolume でも完全一致する。"""
    source = BlockVolume()
    # x=3/4 境界を跨ぐ 2 段塀・階段・ベッド・ドア
    for x in range(8):
        source.set(Vec3(x, 0, 0), BlockState.of("stone_bricks"))
    source.set(Vec3(3, 1, 0), BlockState.of("oak_stairs", facing="north", half="bottom"))
    source.set(Vec3(3, 1, -1), BlockState.of("oak_stairs", facing="west", half="bottom"))
    source.set(Vec3(4, 1, 0), BlockState.of("cobblestone_wall"))
    source.set(Vec3(5, 1, 0), BlockState.of("cobblestone_wall"))
    source.set(Vec3(4, 2, 0), BlockState.of("cobblestone_wall"))
    source.set(Vec3(3, 1, 2), BlockState.of("red_bed", facing="east", part="foot"))
    source.set(Vec3(3, 1, 4), BlockState.of("oak_door", facing="south", half="lower"))

    bounds = AABB(Vec3(0, 0, -2), Vec3(7, 3, 5))
    # BlockVolume 側へ適用
    bv_copy = BlockVolume()
    for pos, st in source:
        bv_copy.set(pos, st)
    apply_auto_state(bv_copy, target_bounds=bounds)

    # RegionVolume 側（4x2x4 分割）へ halo 付きで適用
    linker = AutoStateLinker()
    rvols: list[RegionVolume] = []
    for tile in _tile_bounds(bounds, Vec3(4, 2, 4)):
        rv = RegionVolume(tile)
        halo_box = expand_region_with_halo(tile, DEFAULT_HALO_MARGIN)
        halo_rv = RegionVolume(halo_box)
        for pos, st in source:
            if tile.contains(pos):
                rv.set(pos, st)
            if halo_box.contains(pos):
                halo_rv.set(pos, st)
        linker.link_region_volume(rv, halo_source=halo_rv)
        rvols.append(rv)

    assert _merge_regions(rvols) == dict(bv_copy)


def test_region_volume_requires_sufficient_halo_source() -> None:
    rv = RegionVolume(AABB(Vec3(0, 0, 0), Vec3(3, 3, 3)))
    with pytest.raises(BlueprintError, match="halo_source"):
        apply_auto_state(rv)

    small_halo = RegionVolume(AABB(Vec3(-1, -1, -1), Vec3(4, 4, 4)))
    with pytest.raises(BlueprintError, match="halo"):
        apply_auto_state(rv, halo_source=small_halo, halo_margin=2)


# --- 既定 26.4.1 および全 5 版での動作 ----------------------------------------


def test_default_version_is_26_4_1() -> None:
    linker = AutoStateLinker()
    assert linker.version == DEFAULT_MINECRAFT_VERSION == "26.4.1"


@pytest.mark.parametrize("version", ALL_VERSIONS)
def test_auto_state_works_across_all_five_minecraft_versions(version: str) -> None:
    vol = BlockVolume()
    vol.set(Vec3(0, 0, 0), BlockState.of("oak_stairs", facing="north", half="bottom"))
    vol.set(Vec3(0, 0, -1), BlockState.of("oak_stairs", facing="west", half="bottom"))
    vol.set(Vec3(2, 0, 0), BlockState.of("oak_fence"))
    vol.set(Vec3(3, 0, 0), BlockState.of("stone_bricks"))
    vol.set(Vec3(5, 0, 0), BlockState.of("oak_leaves"))
    vol.set(Vec3(7, 0, 0), BlockState.of("oak_door", facing="east", half="lower"))

    result = apply_auto_state(vol, version=version)
    assert result.applied_count >= 4

    stair = vol.get(Vec3(0, 0, 0))
    fence = vol.get(Vec3(2, 0, 0))
    leaf = vol.get(Vec3(5, 0, 0))
    door_up = vol.get(Vec3(7, 1, 0))
    assert stair is not None and stair.get("shape") == "outer_left"
    assert fence is not None and fence.get("east") == "true"
    assert leaf is not None and leaf.get("persistent") == "true"
    assert door_up is not None and door_up.get("half") == "upper"
