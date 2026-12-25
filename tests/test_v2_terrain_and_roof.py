"""v2 tapered_roof・terrain_decl・surface_layer・5 段空間合成の単体・統合テスト。"""

from __future__ import annotations

import json
from typing import Any

import pytest

from mcblueprint.errors import BlueprintError
from mcblueprint.model.block import BlockState
from mcblueprint.model.vec import Vec3
from mcblueprint.v2 import (
    SceneValidationError,
    clear_terrain_cache,
    compile_scene,
    compile_to_block_volume,
    compile_to_region_volumes,
    terrain_cache_size,
)
from mcblueprint.volume import BlockVolume, CellAttributes, RegionVolume

MC_VERSION = "1.21.11"


def _scene(
    nodes: list[dict[str, Any]],
    *,
    palette: dict[str, Any] | None = None,
    size: list[int] | None = None,
    seed: int = 42,
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "formatVersion": 2,
        "minecraftVersion": MC_VERSION,
        "seed": seed,
        "nodes": nodes,
    }
    if palette is not None:
        doc["palette"] = palette
    if size is not None:
        doc["size"] = size
    return doc


def _snapshot_bv(vol: BlockVolume) -> tuple[dict[Vec3, BlockState], dict[Vec3, CellAttributes]]:
    blocks = dict(vol)
    attrs = {pos: vol.attributes(pos) for pos in blocks}
    return blocks, attrs


def _snapshot_rvs(
    vols: list[RegionVolume],
) -> tuple[dict[Vec3, BlockState], dict[Vec3, CellAttributes]]:
    blocks: dict[Vec3, BlockState] = {}
    attrs: dict[Vec3, CellAttributes] = {}
    for rv in vols:
        for pos, state in rv:
            assert pos not in blocks, f"領域間でセル {pos} が重複しています"
            blocks[pos] = state
            attrs[pos] = rv.attributes(pos)
    return blocks, attrs


# --- 1. 丸塔の円錐屋根（tapered_roof: circle / cone） -------------------------


def test_round_tower_conical_roof_and_pre_bounds() -> None:
    """丸塔へ円錐屋根を破綻なく生成でき、宣言高さ超過時は事前 bounds 診断を返す。"""
    palette = {
        "tower_wall": "minecraft:stone_bricks",
        "roof_full": "minecraft:spruce_planks",
        "roof_stairs": "minecraft:spruce_stairs",
        "roof_slab": "minecraft:spruce_slab",
        "roof_ridge": "minecraft:spruce_fence",
    }
    tower_nodes: list[dict[str, Any]] = [
        {
            "type": "radial_place",
            "nodeId": "tower_body",
            "center": [10, 0, 10],
            "radius": 4,
            "count": 32,
            "facingMode": "none",
            "children": [
                {"type": "fill", "from": [0, 0, 0], "to": [0, 11, 0], "palette": "tower_wall"}
            ],
        },
        {
            "type": "tapered_roof",
            "nodeId": "tower_cone",
            "footprint": "circle",
            "style": "cone",
            "origin": [10, 12, 10],
            "radius": 4,
            "overhang": 1,
            "slope": 1.6,
            "materials": {
                "full": {"palette": "roof_full"},
                "stairs": {"palette": "roof_stairs"},
                "slab": {"palette": "roof_slab"},
                "ridge": {"palette": "roof_ridge"},
            },
        },
    ]

    compiled, vol = compile_to_block_volume(_scene(tower_nodes, palette=palette, size=[21, 22, 21]))
    roof_box = compiled.node_bounds["tower_cone"]
    assert roof_box.min == Vec3(5, 12, 5)
    assert roof_box.max == Vec3(15, 20, 15)

    # 四隅 (5, 12, 5) 等の矩形角は円錐外なので空（四角い段屋根になっていない）
    for corner in (Vec3(5, 12, 5), Vec3(15, 12, 5), Vec3(5, 12, 15), Vec3(15, 12, 15)):
        assert vol.get(corner) is None

    # 4 方位の軒先階段がそれぞれ中心（上り勾配）向き
    assert vol.get(Vec3(10, 12, 15)) == BlockState.parse(
        "minecraft:spruce_stairs[facing=north,half=bottom]"
    )
    assert vol.get(Vec3(10, 12, 5)) == BlockState.parse(
        "minecraft:spruce_stairs[facing=south,half=bottom]"
    )
    assert vol.get(Vec3(15, 12, 10)) == BlockState.parse(
        "minecraft:spruce_stairs[facing=west,half=bottom]"
    )
    assert vol.get(Vec3(5, 12, 10)) == BlockState.parse(
        "minecraft:spruce_stairs[facing=east,half=bottom]"
    )

    # 頂点に finial/ridge ブロックが配置される
    assert vol.get(Vec3(10, 20, 10)) == BlockState.of("spruce_fence")

    # 急勾配でも垂直方向に穴（空き段差）が生じない
    for x in range(6, 15):
        ys = [y for y in range(12, 21) if vol.get(Vec3(x, y, 10)) is not None]
        assert ys, f"x={x} の屋根断面が空です"
        if x < 10:
            next_ys = [y for y in range(12, 21) if vol.get(Vec3(x + 1, y, 10)) is not None]
            assert min(next_ys) <= max(ys) + 1

    # Step 0 再現: 宣言高さが 1 足りない場合は展開前に BOUNDS_EXCEEDED を報告
    with pytest.raises(SceneValidationError) as exc:
        compile_scene(_scene(tower_nodes, palette=palette, size=[21, 20, 21]))
    diags = [d for d in exc.value.diagnostics if d.code == "BOUNDS_EXCEEDED"]
    assert len(diags) == 1
    assert diags[0].node_id == "tower_cone"
    assert diags[0].details["overflowMax"] == [0, 1, 0]


# --- 2. 和風住宅の軒付き反り勾配屋根・切妻・方形・回転鏡映 -------------------


def test_japanese_house_curved_overhanging_hip_roof() -> None:
    """和風住宅の軒付き反り勾配寄棟屋根がハーフ・階段・フル・棟へ量子化される。"""
    palette = {
        "wall": "minecraft:white_concrete",
        "post": "minecraft:dark_oak_log[axis=y]",
        "tile_full": "minecraft:deepslate_tiles",
        "tile_stairs": "minecraft:deepslate_tile_stairs",
        "tile_slab": "minecraft:deepslate_tile_slab",
        "ridge": "minecraft:polished_deepslate_slab[type=bottom]",
    }
    doc = _scene(
        palette=palette,
        size=[24, 16, 20],
        nodes=[
            {
                "type": "fill",
                "nodeId": "house_core",
                "reserved": "structure",
                "from": [4, 0, 4],
                "to": [14, 4, 12],
                "palette": "wall",
            },
            {
                "type": "tapered_roof",
                "nodeId": "japanese_roof",
                "footprint": "rect",
                "style": "hip",
                "origin": [4, 5, 4],
                "width": 11,
                "depth": 9,
                "overhang": 2,
                "slope": 0.65,
                "curve": 0.5,
                "materials": {
                    "full": {"palette": "tile_full"},
                    "stairs": {"palette": "tile_stairs"},
                    "slab": {"palette": "tile_slab"},
                    "ridge": {"palette": "ridge"},
                },
            },
        ],
    )
    compiled, vol = compile_to_block_volume(doc)
    rbox = compiled.node_bounds["japanese_roof"]
    # 壁 [4..14, 4..12] に対して軒の出 2 -> [2..16, 2..14]
    assert rbox.min.x == 2 and rbox.max.x == 16
    assert rbox.min.z == 2 and rbox.max.z == 14
    assert rbox.min.y == 5 and rbox.max.y == 9

    # 反り勾配により軒先は薄い下付きハーフ、中腹は階段、棟は ridge が混在量子化される
    roof_states = {
        vol.get(Vec3(x, y, z))
        for y in range(rbox.min.y, rbox.max.y + 1)
        for z in range(rbox.min.z, rbox.max.z + 1)
        for x in range(rbox.min.x, rbox.max.x + 1)
        if vol.get(Vec3(x, y, z)) is not None
    }
    assert any(s.id == "minecraft:deepslate_tile_slab" for s in roof_states)
    assert any(s.id == "minecraft:deepslate_tile_stairs" for s in roof_states)
    assert BlockState.parse("minecraft:polished_deepslate_slab[type=bottom]") in roof_states
    # 軒先 (x=9, y=5, z=2) は緩やかな反り先端のため下付きハーフ
    assert vol.get(Vec3(9, 5, 2)) == BlockState.parse("minecraft:deepslate_tile_slab[type=bottom]")
    # 棟中央 (x=9, y=9, z=8) は ridge
    assert vol.get(Vec3(9, 9, 8)) == BlockState.parse(
        "minecraft:polished_deepslate_slab[type=bottom]"
    )


def test_tapered_roof_gable_pyramid_rotation_and_mirror() -> None:
    """切妻・方形と 90 度回転・鏡映で座標と階段向きが連動変換される。"""
    doc = _scene(
        nodes=[
            {
                "type": "tapered_roof",
                "nodeId": "gable_rot90",
                "footprint": "rect",
                "style": "gable",
                "origin": [10, 0, 10],
                "width": 5,
                "depth": 5,
                "ridgeAxis": "x",
                "slope": 1.0,
                "rotation": 90,
                "materials": {
                    "full": "minecraft:oak_planks",
                    "stairs": "minecraft:oak_stairs",
                    "gableWall": "minecraft:white_concrete",
                },
            },
            {
                "type": "tapered_roof",
                "nodeId": "pyramid_mirror",
                "footprint": "rect",
                "style": "pyramid",
                "origin": [25, 0, 10],
                "width": 5,
                "depth": 5,
                "slope": 1.0,
                "mirror": "x",
                "materials": {
                    "full": "minecraft:spruce_planks",
                    "stairs": "minecraft:spruce_stairs",
                },
            },
        ]
    )
    _, vol = compile_to_block_volume(doc)

    # gable (ridgeAxis="x") はローカル z=0 が facing=south。
    # 90度時計回りで (0,0,0)->(10,0,10) かつ south->west
    assert vol.get(Vec3(10, 0, 10)) == BlockState.parse(
        "minecraft:oak_stairs[facing=west,half=bottom]"
    )
    # 妻壁はローカル (0, 0, 2) に配置 -> 90度回転で (-2, 0, 0) + (10, 0, 10) = (8, 0, 10)
    assert vol.get(Vec3(8, 0, 10)) == BlockState.of("white_concrete")

    # pyramid_mirror: ローカル (0, 0, 2) は facing=east。
    # mirror="x" で (0,0,2)+(25,0,10)=(25,0,12), east->west
    assert vol.get(Vec3(25, 0, 12)) == BlockState.parse(
        "minecraft:spruce_stairs[facing=west,half=bottom]"
    )


# --- 3. 山岳（洞窟・アーチ・水・積雪・植生）の簡潔定義生成 --------------------


def test_mountain_concise_terrain_decl_with_cave_arch_water_snow_vegetation() -> None:
    """簡潔な JSON 宣言のみから山岳・主洞窟・アーチ・水域・積雪・植生を生成しキャッシュする。"""
    clear_terrain_cache()
    doc = _scene(
        seed=1234,
        size=[32, 32, 32],
        palette={
            "snow": "minecraft:snow",
            "alpine_flower": "minecraft:poppy",
        },
        nodes=[
            {
                "type": "terrain_decl",
                "nodeId": "mountain_base",
                "from": [0, 0, 0],
                "to": [31, 31, 31],
                "kind": "mountain",
                "amplitude": 0.9,
                "roughness": 0.5,
                "erosion": 0.25,
                "caves": 0.25,
                "waterLevel": 5,
                "vegetation": 0.7,
                "overhangs": True,
                "arches": True,
                "mainCave": True,
                "entrances": 1,
            },
            {
                "type": "surface_layer",
                "nodeId": "summit_snow",
                "from": [0, 0, 0],
                "to": [31, 31, 31],
                "palette": "snow",
                "placement": "above",
                "minY": 16,
                "maxSlope": 2,
                "requireSkyVisible": True,
                "excludeBlocks": [
                    "minecraft:oak_leaves",
                    "minecraft:oak_log",
                    "minecraft:short_grass",
                ],
            },
            {
                "type": "surface_layer",
                "nodeId": "meadow_flowers",
                "from": [0, 0, 0],
                "to": [31, 31, 31],
                "palette": "alpine_flower",
                "placement": "above",
                "minY": 6,
                "maxY": 15,
                "maxSlope": 1,
                "onBlocks": ["minecraft:grass_block"],
                "density": 0.35,
            },
        ],
    )

    # 巨大 plan 配列を埋め込まない簡潔 JSON（2KB 未満）
    assert len(json.dumps(doc)) < 2000

    compiled, vol = compile_to_block_volume(doc)
    assert terrain_cache_size() == 1
    # 同一宣言の再コンパイルはキャッシュを再利用する
    compile_scene(doc)
    assert terrain_cache_size() == 1

    roles = {vol.attributes(pos).role for pos in vol.positions()}
    block_ids = {state.id for _, state in vol}

    assert "terrain.cavity" in roles
    assert "terrain.opening" in roles
    assert "terrain.support" in roles
    assert "minecraft:water" in block_ids
    assert "minecraft:grass_block" in block_ids
    assert "minecraft:snow" in block_ids
    assert "minecraft:poppy" in block_ids
    # 植生（草または樹木）が生成されている
    assert "minecraft:short_grass" in block_ids or "minecraft:oak_log" in block_ids

    # 積雪は minY=16 以上の上面（設置先 y >= 17）かつ上空露出セルにのみ配置される
    snow_positions = [pos for pos, st in vol if st.id == "minecraft:snow"]
    assert snow_positions
    for pos in snow_positions:
        assert pos.y >= 17
        for above_y in range(pos.y + 1, 32):
            above = vol.get(Vec3(pos.x, above_y, pos.z))
            assert above is None or above.id == "minecraft:air"


def test_terrain_decl_invalid_bounds_reports_structured_error() -> None:
    """主空洞・アーチに対して狭すぎる範囲は TERRAIN_PLAN_ERROR を返す。"""
    doc = _scene(
        nodes=[
            {
                "type": "terrain_decl",
                "nodeId": "too_small",
                "from": [0, 0, 0],
                "to": [8, 8, 8],
                "kind": "mountain",
                "mainCave": True,
                "arches": True,
            }
        ]
    )
    with pytest.raises(SceneValidationError) as exc:
        compile_scene(doc)
    assert any(d.code == "TERRAIN_PLAN_ERROR" for d in exc.value.diagnostics)


# --- 4. 5 段空間合成順と予約衝突規則 ------------------------------------------


def test_five_stage_synthesis_order_and_reservation_rules() -> None:
    """記述順に依らず 1.地形 -> 2.造成/水域 -> 3.構造 -> 4.装飾/開口 -> 5.表層 の順で合成される。"""
    # 意図的に 5 -> 4 -> 3 -> 2 -> 1 の逆順で記述
    doc = _scene(
        size=[20, 16, 20],
        nodes=[
            {
                "type": "surface_layer",
                "nodeId": "stage5_snow",
                "from": [0, 0, 0],
                "to": [19, 15, 19],
                "block": "minecraft:snow",
                "placement": "above",
                "minY": 0,
                "requireSkyVisible": True,
                "skipReserved": True,
            },
            {
                "type": "carve",
                "nodeId": "stage4_window",
                "stage": "detail_opening",
                "owner": "stage3_house",
                "from": [8, 4, 6],
                "to": [8, 5, 6],
            },
            {
                "type": "fill",
                "nodeId": "stage3_house",
                "stage": "structure",
                "reserved": "structure",
                "from": [6, 3, 6],
                "to": [10, 6, 10],
                "block": "minecraft:stone_bricks",
            },
            {
                "type": "group",
                "nodeId": "stage2_moat",
                "stage": "grading_water",
                "children": [
                    {"type": "carve", "from": [2, 2, 2], "to": [4, 10, 14]},
                    {
                        "type": "fill",
                        "from": [2, 2, 2],
                        "to": [4, 3, 14],
                        "block": "minecraft:water",
                    },
                ],
            },
            {
                "type": "terrain_decl",
                "nodeId": "stage1_ground",
                "from": [0, 0, 0],
                "to": [19, 15, 19],
                "kind": "flat",
                "amplitude": 0.0,
                "erosion": 0.0,
                "vegetation": 0.0,
                "waterLevel": 0,
            },
        ],
    )
    compiled, vol = compile_to_block_volume(doc)
    stages = [op.stage for op in compiled.operations]
    assert stages == sorted(stages)
    assert set(stages) == {1, 2, 3, 4, 5}

    # Stage 2 の堀と水が Stage 1 地形を正しく切削・充填している
    assert vol.get(Vec3(3, 3, 8)) == BlockState.of("water")
    assert vol.get(Vec3(3, 4, 8)) == BlockState.of("air")
    # Stage 3 の構造物が予約付きで配置されている
    assert vol.get(Vec3(7, 4, 6)) == BlockState.of("stone_bricks")
    assert vol.attributes(Vec3(7, 4, 6)).reserved == "structure"
    # Stage 4 の開口が同一 owner により構造壁を貫通している
    assert vol.get(Vec3(8, 4, 6)) == BlockState.of("air")
    assert vol.get(Vec3(8, 5, 6)) == BlockState.of("air")
    # Stage 5 の積雪は予約済み建物屋根（y=6 の上 y=7）には乗らず、非予約の地表には乗る
    assert vol.get(Vec3(7, 7, 7)) == BlockState.of("air")
    assert vol.get(Vec3(15, 3, 15)) == BlockState.of("snow")


def test_reservation_conflict_error_and_skip() -> None:
    """他 owner による予約セル上書きは onConflict='error' で拒否、'skip' で保全される。"""
    base_nodes = [
        {
            "type": "fill",
            "nodeId": "keep",
            "reserved": "structure",
            "from": [0, 0, 0],
            "to": [3, 3, 3],
            "block": "minecraft:stone_bricks",
        },
        {
            "type": "set",
            "nodeId": "intruder",
            "stage": "detail_opening",
            "position": [1, 1, 1],
            "block": "minecraft:oak_planks",
            "onConflict": "error",
        },
    ]
    with pytest.raises(BlueprintError, match="予約セル"):
        compile_to_block_volume(_scene(base_nodes))

    skip_nodes = [base_nodes[0], {**base_nodes[1], "onConflict": "skip"}]
    _, vol = compile_to_block_volume(_scene(skip_nodes))
    assert vol.get(Vec3(1, 1, 1)) == BlockState.of("stone_bricks")
    assert vol.attributes(Vec3(1, 1, 1)).owner == "keep"


# --- 5. 同一 seed 決定論的再現性と BlockVolume / RegionVolume 同値性 ----------


@pytest.mark.parametrize("region_size", [Vec3(7, 8, 7), Vec3(16, 12, 16)])
def test_determinism_and_region_volume_equivalence(region_size: Vec3) -> None:
    """地形・造成・屋根・開口・連鎖 surface_layer の複合シーンで決定論性と同値性を満たす。"""
    doc = _scene(
        seed=777,
        size=[24, 24, 24],
        palette={
            "wall": "minecraft:white_concrete",
            "roof_full": "minecraft:dark_oak_planks",
            "roof_stairs": "minecraft:dark_oak_stairs",
            "roof_slab": "minecraft:dark_oak_slab",
            "snow": "minecraft:snow",
            "moss": "minecraft:moss_block",
        },
        nodes=[
            {
                "type": "terrain_decl",
                "nodeId": "hills",
                "from": [0, 0, 0],
                "to": [23, 23, 23],
                "kind": "hill",
                "amplitude": 0.6,
                "erosion": 0.2,
                "vegetation": 0.4,
                "waterLevel": 3,
                "overhangs": True,
            },
            {
                "type": "fill",
                "nodeId": "pond",
                "stage": "grading_water",
                "from": [2, 2, 2],
                "to": [5, 3, 5],
                "block": "minecraft:water",
            },
            {
                "type": "group",
                "nodeId": "pavilion",
                "stage": "structure",
                "reserved": "structure",
                "origin": [10, 6, 10],
                "children": [
                    {
                        "type": "fill",
                        "from": [0, 0, 0],
                        "to": [6, 3, 6],
                        "palette": "wall",
                    },
                    {
                        "type": "tapered_roof",
                        "footprint": "rect",
                        "style": "hip",
                        "origin": [0, 4, 0],
                        "width": 7,
                        "depth": 7,
                        "overhang": 1,
                        "slope": 0.75,
                        "curve": 0.35,
                        "materials": {
                            "full": {"palette": "roof_full"},
                            "stairs": {"palette": "roof_stairs"},
                            "slab": {"palette": "roof_slab"},
                        },
                    },
                ],
            },
            {
                "type": "carve",
                "nodeId": "pavilion_door",
                "stage": "detail_opening",
                "owner": "pavilion",
                "from": [13, 6, 10],
                "to": [13, 7, 10],
            },
            {
                "type": "surface_layer",
                "nodeId": "moss_patch",
                "from": [0, 0, 0],
                "to": [23, 23, 23],
                "palette": "moss",
                "placement": "replace",
                "minY": 4,
                "maxY": 8,
                "maxSlope": 1,
                "onBlocks": ["minecraft:grass_block"],
                "density": 0.5,
            },
            {
                "type": "surface_layer",
                "nodeId": "high_snow",
                "from": [0, 0, 0],
                "to": [23, 23, 23],
                "palette": "snow",
                "placement": "above",
                "minY": 7,
                "maxSlope": 2,
                "requireSkyVisible": True,
                "excludeBlocks": ["minecraft:oak_leaves", "minecraft:oak_log"],
            },
        ],
    )

    clear_terrain_cache()
    compiled_bv1, bv1 = compile_to_block_volume(doc)
    clear_terrain_cache()
    compiled_bv2, bv2 = compile_to_block_volume(doc)
    compiled_rv, rvs = compile_to_region_volumes(doc, region_size=region_size)

    assert compiled_bv1.bounds == compiled_bv2.bounds == compiled_rv.bounds
    assert compiled_bv1.node_bounds == compiled_bv2.node_bounds == compiled_rv.node_bounds

    bv1_blocks, bv1_attrs = _snapshot_bv(bv1)
    bv2_blocks, bv2_attrs = _snapshot_bv(bv2)
    rv_blocks, rv_attrs = _snapshot_rvs(rvs)

    # 同一 seed 決定論的再現性
    assert bv1_blocks == bv2_blocks
    assert bv1_attrs == bv2_attrs
    # BlockVolume と RegionVolume の 1 セル単位同値性
    assert bv1_blocks == rv_blocks
    assert bv1_attrs == rv_attrs


def test_terrain_decl_default_minecraft_version_is_26_4_1() -> None:
    """terrain_decl API の既定 Minecraft 版が 26.4.1 である。"""
    from mcblueprint.model.vec import AABB
    from mcblueprint.v2.terrain_decl import (
        DEFAULT_MINECRAFT_VERSION,
        TerrainDeclSpec,
        resolve_terrain_density,
    )

    assert DEFAULT_MINECRAFT_VERSION == "26.4.1"
    spec = TerrainDeclSpec(
        bounds=AABB(Vec3(0, 0, 0), Vec3(7, 7, 7)),
        kind="flat",
        seed=1,
        amplitude=0.0,
        roughness=0.5,
        erosion=0.0,
        caves=0.0,
        water_level=0,
        vegetation=0.0,
        noise_scale=64.0,
        noise_octaves=5,
        noise_persistence=0.5,
        overhangs=False,
        arches=False,
        main_cave=False,
        entrances=1,
        clearance=0,
    )
    clear_terrain_cache()
    plan_default = resolve_terrain_density(spec)
    plan_explicit = resolve_terrain_density(spec, "26.4.1")
    assert plan_default is plan_explicit
    assert terrain_cache_size() == 1


# --- 6. Issue #317: 有機山岳・減算洞窟・曲線アーチ・surface_layer 物理支持整合 ---


def test_organic_mountain_asymmetric_ridge_adaptive_scale_and_no_summit_dirt() -> None:
    """v2 mountain は適応 noise.scale・非対称尾根を持ち、高標高で dirt を露出させない。"""
    import numpy as np

    from mcblueprint.v2 import CompiledTerrainOperation

    doc_auto = _scene(
        seed=23,
        size=[48, 40, 48],
        nodes=[
            {
                "type": "terrain_decl",
                "nodeId": "mtn",
                "from": [0, 0, 0],
                "to": [47, 39, 47],
                "kind": "mountain",
                "amplitude": 0.9,
                "roughness": 0.55,
                "erosion": 0.3,
                "waterLevel": 8,
                "vegetation": 0.5,
            }
        ],
    )
    compiled_auto, vol_auto = compile_to_block_volume(doc_auto)
    plan_auto = next(
        op.plan for op in compiled_auto.operations if isinstance(op, CompiledTerrainOperation)
    )
    # 48x48 では min(64, max(16, 48 * 0.65)) = 31.2 が自動採用される
    assert plan_auto.field.settings["noise"]["scale"] == pytest.approx(31.2)
    assert plan_auto.field.organic is True

    # 明示指定時は指定値を維持する
    doc_explicit = _scene(
        seed=23,
        size=[48, 40, 48],
        nodes=[
            {
                **doc_auto["nodes"][0],
                "noise": {"scale": 48.0, "octaves": 4, "persistence": 0.5},
            }
        ],
    )
    compiled_exp = compile_scene(doc_explicit)
    plan_exp = next(
        op.plan for op in compiled_exp.operations if isinstance(op, CompiledTerrainOperation)
    )
    assert plan_exp.field.settings["noise"]["scale"] == pytest.approx(48.0)

    # 非対称尾根: 最高峰が完全な中心 (23.5, 23.5) 固定ではなくオフセットしている
    heights = plan_auto.field.heights
    iz_peak, ix_peak = np.unravel_index(int(np.argmax(heights)), heights.shape)
    assert (ix_peak, iz_peak) != (23, 23) and (ix_peak, iz_peak) != (24, 24)
    # 左右・前後対称でないこと
    assert not np.array_equal(heights, np.fliplr(heights))
    assert not np.array_equal(heights, np.flipud(heights))

    # 高標高帯（y >= 24）に dirt が露出しないこと
    high_dirt = [pos for pos, st in vol_auto if pos.y >= 24 and st.id == "minecraft:dirt"]
    assert high_dirt == []


def test_natural_subtractive_cave_and_curved_tapered_arch_without_box_wall() -> None:
    """v2 の mainCave/arches は地上ドーム殻・直方体アーチを作らず RegionVolume と完全一致する。"""
    import numpy as np

    from mcblueprint.v2 import CompiledTerrainOperation

    doc = _scene(
        seed=23,
        size=[48, 40, 48],
        nodes=[
            {
                "type": "terrain_decl",
                "nodeId": "mtn",
                "from": [0, 0, 0],
                "to": [47, 39, 47],
                "kind": "mountain",
                "amplitude": 0.9,
                "roughness": 0.55,
                "erosion": 0.3,
                "caves": 0.35,
                "waterLevel": 8,
                "vegetation": 0.5,
                "overhangs": True,
                "arches": True,
                "mainCave": True,
                "entrances": 2,
            }
        ],
    )
    compiled, bv = compile_to_block_volume(doc)
    _, rvs = compile_to_region_volumes(doc, region_size=Vec3(16, 16, 16))
    bv_blocks, bv_attrs = _snapshot_bv(bv)
    rv_blocks, rv_attrs = _snapshot_rvs(rvs)
    assert bv_blocks == rv_blocks
    assert bv_attrs == rv_attrs

    plan = next(op.plan for op in compiled.operations if isinstance(op, CompiledTerrainOperation))
    assert plan.natural_features is True
    assert plan.natural_arch is not None
    assert len(plan.cave_tunnels) == 2

    # 自然洞窟は地上石殻を強制増築しない（洞窟ノード周辺に support が張られない）
    tile = plan.sample(plan.field.bounds)
    assert bool(np.any(tile.cavity))
    assert bool(np.any(tile.opening))
    assert bool(np.any(tile.support))

    # 自然石アーチが外接 AABB 全面を直方体充填していないこと（充填率が直方体壁より大幅に低い）
    arch_box = plan.natural_arch.bbox
    arch_tile = plan.sample(arch_box)
    fill_ratio = float(np.count_nonzero(arch_tile.support)) / float(arch_tile.support.size)
    assert 0.01 < fill_ratio < 0.45

    # トンネル出口が bounds 外周端に張り付く石パイプになっていないこと
    for tun in plan.cave_tunnels:
        ex, _, ez = tun.end
        assert 1.5 <= ex <= 45.5
        assert 1.5 <= ez <= 45.5


def test_surface_layer_physical_support_and_no_floating_snow_without_exclude() -> None:
    """surface_layer は excludeBlocks 未指定でも short_grass・葉・非支持面の上へ浮遊配置しない。"""
    from mcblueprint.v2.physics import PhysicsVerifier

    doc = _scene(
        seed=99,
        size=[12, 10, 12],
        nodes=[
            {
                "type": "fill",
                "nodeId": "ground",
                "stage": "terrain_base",
                "from": [0, 0, 0],
                "to": [11, 2, 11],
                "block": "minecraft:grass_block",
            },
            {
                "type": "set",
                "nodeId": "grass_blade",
                "stage": "structure",
                "position": [3, 3, 3],
                "block": "minecraft:short_grass",
            },
            {
                "type": "set",
                "nodeId": "tree_leaf",
                "stage": "structure",
                "role": "terrain.vegetation",
                "position": [5, 3, 5],
                "block": "minecraft:oak_leaves[persistent=true]",
            },
            {
                "type": "set",
                "nodeId": "bottom_slab",
                "stage": "structure",
                "position": [7, 3, 7],
                "block": "minecraft:stone_slab[type=bottom]",
            },
            {
                "type": "surface_layer",
                "nodeId": "snow_cover",
                "from": [0, 0, 0],
                "to": [11, 9, 11],
                "block": "minecraft:snow[layers=1]",
                "placement": "above",
                "requireSkyVisible": True,
            },
        ],
    )
    compiled, bv = compile_to_block_volume(doc, auto_state=True)
    _, rvs = compile_to_region_volumes(doc, region_size=Vec3(6, 5, 6), auto_state=True)
    assert _snapshot_bv(bv) == _snapshot_rvs(rvs)

    # 非支持セル（short_grass, terrain.vegetation の葉, 下付きハーフ）の直上には snow が置かれない
    assert bv.get(Vec3(3, 4, 3)) is None
    assert bv.get(Vec3(5, 4, 5)) is None
    assert bv.get(Vec3(7, 4, 7)) is None
    # 通常の grass_block の直上には snow が置かれる
    assert bv.get(Vec3(1, 3, 1)) == BlockState.parse("minecraft:snow[layers=1]")

    report = PhysicsVerifier(MC_VERSION, policy="vanilla_paste").verify(bv, compiled=compiled)
    assert report.violation_count == 0


def test_mountain_fixture_and_repro303_zero_physics_violations_without_repairs() -> None:
    """mountain_terrain fixture と Issue #303 再現 Scene IR が修復なしで物理違反 0 件を満たす。"""
    from pathlib import Path

    from mcblueprint.v2.physics import PhysicsVerifier

    fixture_path = Path(__file__).resolve().parent / "fixtures" / "v2" / "mountain_terrain.json"
    fixture_doc = json.loads(fixture_path.read_text(encoding="utf-8"))
    compiled_fix, vol_fix = compile_to_block_volume(fixture_doc, auto_state=True)
    rep_fix = PhysicsVerifier(
        fixture_doc["minecraftVersion"], policy="vanilla_paste"
    ).verify(vol_fix, compiled=compiled_fix)
    assert rep_fix.violation_count == 0, [g.to_dict() for g in rep_fix.violation_groups]

    # Issue #303 実験再現 Scene IR（excludeBlocks 未指定の 2 段 surface_layer + terrain_decl）
    repro_doc: dict[str, Any] = {
        "formatVersion": 2,
        "minecraftVersion": "26.4.1",
        "seed": 23,
        "size": [48, 40, 48],
        "palette": {
            "snow_block": "minecraft:snow_block",
            "snow": "minecraft:snow[layers=1]",
        },
        "nodes": [
            {
                "type": "terrain_decl",
                "nodeId": "terrain_main",
                "from": [0, 0, 0],
                "to": [47, 39, 47],
                "kind": "mountain",
                "seed": 23,
                "amplitude": 0.96,
                "roughness": 0.56,
                "erosion": 0.3,
                "caves": 0.55,
                "waterLevel": 8,
                "vegetation": 0.75,
                "overhangs": True,
                "arches": True,
                "mainCave": True,
                "entrances": 2,
                "stage": "terrain_base",
            },
            {
                "type": "surface_layer",
                "nodeId": "summit_snow_blocks",
                "from": [0, 24, 0],
                "to": [47, 39, 47],
                "palette": "snow_block",
                "placement": "replace",
                "minY": 24,
                "maxY": 39,
                "maxSlope": 4,
                "requireSkyVisible": True,
                "stage": "surface_layer",
            },
            {
                "type": "surface_layer",
                "nodeId": "summit_snow_layers",
                "from": [0, 22, 0],
                "to": [47, 38, 47],
                "palette": "snow",
                "placement": "above",
                "minY": 22,
                "maxY": 38,
                "maxSlope": 3,
                "requireSkyVisible": True,
                "stage": "surface_layer",
            },
        ],
    }
    compiled_repro, vol_repro = compile_to_block_volume(repro_doc, auto_state=True)
    rep_repro = PhysicsVerifier(
        repro_doc["minecraftVersion"], policy="vanilla_paste"
    ).verify(vol_repro, compiled=compiled_repro)
    assert rep_repro.violation_count == 0, [g.to_dict() for g in rep_repro.violation_groups]
    assert any(st.id == "minecraft:snow" for _, st in vol_repro)
