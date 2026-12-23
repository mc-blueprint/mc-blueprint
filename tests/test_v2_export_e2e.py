"""v2 Exporter・scene v1 互換アダプタ・Step 0 代表 4 例の E2E 回帰テスト。"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from jsonschema import validate

from mcblueprint import assets as assets_module
from mcblueprint import blockdata
from mcblueprint.errors import BlueprintError
from mcblueprint.importers import read_schematic
from mcblueprint.model.block import BlockState
from mcblueprint.model.vec import Vec3
from mcblueprint.v2 import (
    CompiledTerrainOperation,
    compile_scene,
    compile_to_block_volume,
    export_block_volume,
    export_scene_v1,
    export_schematic,
    export_v2_scene,
    iter_compiled_regions,
)
from mcblueprint.viewer_input import prepare_input, read_scene

ROOT = Path(__file__).resolve().parents[1]
FIXTURES_DIR = ROOT / "tests" / "fixtures" / "v2"
SCENE_SCHEMA = json.loads((ROOT / "schema" / "scene.schema.json").read_text(encoding="utf-8"))
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

STEP0_CASES = (
    "japanese_house",
    "medieval_tower",
    "mountain_terrain",
    "medieval_castle",
)


def _load_fixture(name: str) -> tuple[str, dict[str, Any]]:
    path = FIXTURES_DIR / f"{name}.json"
    raw_text = path.read_text(encoding="utf-8")
    return raw_text, json.loads(raw_text)


def _canonical_non_air_blocks(
    volume_items, minecraft_version: str
) -> dict[Vec3, BlockState]:
    bdata = blockdata.load_block_data(minecraft_version)
    result: dict[Vec3, BlockState] = {}
    for pos, state in volume_items:
        if state.id in ("minecraft:air", "minecraft:cave_air", "minecraft:void_air"):
            continue
        result[pos] = bdata.complete(state)
    return result


def _decode_scene_blocks(scene: dict[str, Any]) -> dict[Vec3, str]:
    size = scene["size"]
    origin = scene["origin"]
    palette = [entry["state"] for entry in scene["palette"]]
    dtype = "<u2" if scene["indexWidth"] == 16 else "<u4"
    result: dict[Vec3, str] = {}
    for chunk in scene["chunks"]:
        cx, cy, cz = chunk["at"]
        sx = min(16, size[0] - cx)
        sy = min(16, size[1] - cy)
        sz = min(16, size[2] - cz)
        arr = np.frombuffer(base64.b64decode(chunk["blocks"]), dtype=dtype).reshape((sy, sz, sx))
        nz = np.argwhere(arr != 0)
        for ly, lz, lx in nz:
            world = Vec3(
                origin[0] + cx + int(lx),
                origin[1] + cy + int(ly),
                origin[2] + cz + int(lz),
            )
            result[world] = palette[int(arr[ly, lz, lx])]
    return result


# --- 1. Step 0 代表 4 例の E2E（コンパイル・3 形式出力・スキーマ/内容検証） --------


@pytest.mark.parametrize("case_name", STEP0_CASES)
def test_step0_representative_e2e_export_and_schema(case_name: str, tmp_path: Path) -> None:
    """代表 4 例が Scene IR 検証・コンパイル・3 形式出力・scene v1 スキーマ検証を通過する。"""
    _, doc = _load_fixture(case_name)
    compiled, bv = compile_to_block_volume(doc)
    assert compiled.bounds is not None

    schem_path = tmp_path / f"{case_name}.schem"
    litematic_path = tmp_path / f"{case_name}.litematic"
    scene_path = tmp_path / f"{case_name}.scene.json.gz"

    result = export_v2_scene(
        doc,
        schem_path=schem_path,
        litematic_path=litematic_path,
        scene_path=scene_path,
        name=case_name,
        region_size=Vec3(16, 16, 16),
    )

    assert result.bounds == compiled.bounds
    assert result.minecraft_version == doc["minecraftVersion"]
    assert schem_path.is_file() and schem_path.stat().st_size > 0
    assert litematic_path.is_file() and litematic_path.stat().st_size > 0
    assert scene_path.is_file() and scene_path.stat().st_size > 0
    assert result.scene_sha256 is not None and len(result.scene_sha256) == 64
    assert result.source_count > 0

    # scene.schema.json 厳密検証および viewer_input.read_scene の配列整合検証
    raw_scene, scene = read_scene(scene_path)
    validate(scene, SCENE_SCHEMA)
    assert hashlib.sha256(raw_scene).hexdigest() == result.scene_sha256
    assert scene["formatVersion"] == 1
    assert scene["minecraftVersion"] == doc["minecraftVersion"]
    assert scene["size"] == compiled.bounds.size.to_list()
    assert scene["origin"] == compiled.bounds.min.to_list()
    assert scene["source"]["kind"] == "blueprint"

    # v2 nodeId が sources[].element へ対応付いていること
    source_elements = {entry["element"] for entry in scene["sources"] if "element" in entry}
    expected_root_ids = {node["nodeId"] for node in doc["nodes"] if "nodeId" in node}
    assert source_elements & expected_root_ids, (
        f"{case_name}: sources[].element に v2 nodeId が含まれていません"
    )

    # BlockVolume 展開と .schem / .litematic / scene.json.gz のブロック完全一致
    expected_blocks = _canonical_non_air_blocks(bv, doc["minecraftVersion"])
    assert len(expected_blocks) > 0

    imported_schem = read_schematic(schem_path)
    schem_blocks = {
        pos + imported_schem.offset: state
        for pos, state in _canonical_non_air_blocks(
            imported_schem.volume, doc["minecraftVersion"]
        ).items()
    }
    assert schem_blocks == expected_blocks

    imported_litematic = read_schematic(litematic_path)
    litematic_blocks = {
        pos + imported_litematic.offset: state
        for pos, state in _canonical_non_air_blocks(
            imported_litematic.volume, doc["minecraftVersion"]
        ).items()
    }
    assert litematic_blocks == expected_blocks

    scene_blocks = _decode_scene_blocks(scene)
    expected_str = {pos: st.to_string() for pos, st in expected_blocks.items()}
    assert scene_blocks == expected_str


# --- 2. Step 0 固有課題の回帰検証 ---------------------------------------------


def test_japanese_house_span_layout_zero_drift_and_eaved_roof() -> None:
    """和風住宅: SpanLayout 反復ずれ 0・中央扉配置・軒付き反り勾配屋根を確認する。"""
    raw_text, doc = _load_fixture("japanese_house")
    assert len(raw_text) < 5_000
    compiled, bv = compile_to_block_volume(doc)

    # 宣言サイズ内に収まっていること
    assert compiled.bounds is not None
    assert compiled.bounds.min.x >= 0 and compiled.bounds.max.x < 19
    assert compiled.bounds.min.y >= 0 and compiled.bounds.max.y < 15
    assert compiled.bounds.min.z >= 0 and compiled.bounds.max.z < 15

    # 正面 (z=2) の柱位置が植木算どおり x=3, 7, 11, 15 で一切ずれていないこと
    pillar = BlockState.parse("minecraft:dark_oak_log[axis=y]")
    for px in (3, 7, 11, 15):
        for py in range(2, 7):
            assert bv.get(Vec3(px, py, 2)) == pillar

    # 中央ベイ (slot "center" -> x=8..10) の中央 x=9 に扉が配置されていること
    assert bv.get(Vec3(9, 2, 2)) is not None
    assert bv.get(Vec3(9, 2, 2)).id == "minecraft:spruce_door"
    assert bv.get(Vec3(9, 3, 2)) is not None
    assert bv.get(Vec3(9, 3, 2)).id == "minecraft:spruce_door"

    # 軒の出 (overhang=2) が壁 (x=3..15, z=2..12) の外側 x=1, 17 / z=0, 14 まで伸びていること
    roof_box = compiled.node_bounds["house_roof"]
    assert roof_box.min.x == 1 and roof_box.max.x == 17
    assert roof_box.min.z == 0 and roof_box.max.z == 14


def test_medieval_tower_conical_roof_and_vertical_span() -> None:
    """中世丸塔: 円錐屋根が四角い段屋根にならず、縦 SpanLayout 窓が等間隔配置される。"""
    _, doc = _load_fixture("medieval_tower")
    compiled, bv = compile_to_block_volume(doc)
    roof_box = compiled.node_bounds["tower_cone_roof"]

    # 円錐屋根の外接矩形の四隅にはブロックが置かれないこと（丸塔に合う円錐形）
    for corner in (
        Vec3(roof_box.min.x, roof_box.min.y, roof_box.min.z),
        Vec3(roof_box.max.x, roof_box.min.y, roof_box.min.z),
        Vec3(roof_box.min.x, roof_box.min.y, roof_box.max.z),
        Vec3(roof_box.max.x, roof_box.min.y, roof_box.max.z),
    ):
        assert bv.get(corner) is None

    # 縦 SpanLayout (y=6..16, bay=3, sep=1 -> y=6..7, 10..11, 14..16) の窓配置が正確
    for wy in (6, 7, 10, 11, 14, 15, 16):
        st = bv.get(Vec3(12, wy, 6))
        assert st is not None and st.id == "minecraft:glass_pane"


def test_mountain_terrain_concise_decl_and_zero_arch_z_leakage() -> None:
    """山岳例: 巨大 plan 配列なしの簡潔宣言で、洞窟・アーチ共存かつアーチ z 漏れ 0 を確認する。"""
    raw_text, doc = _load_fixture("mountain_terrain")
    # Step 0 の 125,338 文字から劇的に簡潔化されていること
    assert len(raw_text) < 2_000
    assert "plan" not in doc

    compiled, bv = compile_to_block_volume(doc)
    terrain_ops = [op for op in compiled.operations if isinstance(op, CompiledTerrainOperation)]
    assert len(terrain_ops) == 1
    plan = terrain_ops[0].plan

    # アーチが生成されており、z 範囲外への開口漏れが全領域で 0 であること
    assert plan.arch is not None, "山岳例に石アーチが計画されていません"
    tile = plan.sample(plan.field.bounds)
    assert bool(np.any(tile.opening)), "アーチ開口が存在しません"
    z_start = plan.arch.min.z - plan.field.bounds.min.z
    z_end = plan.arch.max.z - plan.field.bounds.min.z
    if z_start > 0:
        assert not bool(np.any(tile.opening[:, :z_start, :])), (
            f"アーチ開口が z < {plan.arch.min.z} へ漏れています"
        )
    if z_end + 1 < tile.opening.shape[1]:
        assert not bool(np.any(tile.opening[:, z_end + 1 :, :])), (
            f"アーチ開口が z > {plan.arch.max.z} へ漏れています"
        )

    # 滝の水ブロックと山頂積雪（surface_layer）が存在すること
    block_ids = {st.id for _, st in bv}
    assert "minecraft:water" in block_ids
    assert "minecraft:snow" in block_ids


def test_medieval_castle_curtain_walls_gate_and_corner_towers() -> None:
    """中世城郭: 反復城壁・中央門開口・四隅角塔・主棟・堀の整合を確認する。"""
    _, doc = _load_fixture("medieval_castle")
    compiled, bv = compile_to_block_volume(doc)
    assert compiled.bounds is not None

    # 北城壁中央 (x=24..26, z=13, y=6..9) は門開口（carve）で空いていること
    for gx in (24, 25, 26):
        for gy in (6, 7, 8, 9):
            st = bv.get(Vec3(gx, gy, 13))
            assert st is None or st.id == "minecraft:air"
        # 門の上 (y=10..13) は石レンガのまぐさ壁があること
        lintel = bv.get(Vec3(gx, 10, 13))
        assert lintel is not None and lintel.id == "minecraft:stone_bricks"

    # 四隅の角塔がすべて展開されていること
    for tower_id in (
        "corner_tower_nw",
        "corner_tower_ne",
        "corner_tower_sw",
        "corner_tower_se",
    ):
        assert tower_id in compiled.node_bounds


# --- 3. RegionSpool ストリーミング・BlockVolume 整合・決定論性 -------------------


def test_block_volume_and_region_spool_export_equivalence(tmp_path: Path) -> None:
    """BlockVolume 直接出力と RegionSpool 出力が .schem / .litematic で完全一致する。"""
    _, doc = _load_fixture("japanese_house")
    compiled, bv = compile_to_block_volume(doc)

    bv_schem = export_block_volume(bv, compiled, tmp_path / "bv.schem", format="schem")
    sp_schem = export_schematic(
        compiled, tmp_path / "sp.schem", format="schem", region_size=Vec3(8, 8, 8)
    )
    bv_lit = export_block_volume(bv, compiled, tmp_path / "bv.litematic", format="litematic")
    sp_lit = export_schematic(
        compiled, tmp_path / "sp.litematic", format="litematic", region_size=Vec3(8, 8, 8)
    )

    for left, right in ((bv_schem, sp_schem), (bv_lit, sp_lit)):
        a = read_schematic(left)
        b = read_schematic(right)
        assert a.offset == b.offset
        assert _canonical_non_air_blocks(a.volume, "1.21.11") == _canonical_non_air_blocks(
            b.volume, "1.21.11"
        )


def test_scene_v1_determinism_across_region_sizes_and_lighting_presets(tmp_path: Path) -> None:
    """region_size を変えても scene.json.gz がバイト一致し、inspection 照明もスキーマ準拠。"""
    _, doc = _load_fixture("medieval_tower")
    s1 = tmp_path / "r16.scene.json.gz"
    s2 = tmp_path / "r32.scene.json.gz"
    s_insp = tmp_path / "inspection.scene.json.gz"

    r1 = export_scene_v1(doc, s1, name="tower", region_size=Vec3(16, 16, 16))
    r2 = export_scene_v1(doc, s2, name="tower", region_size=Vec3(32, 32, 32))
    assert r1.scene_sha256 == r2.scene_sha256
    assert s1.read_bytes() == s2.read_bytes()

    r_insp = export_scene_v1(
        doc, s_insp, name="tower", lighting="inspection", region_size=Vec3(16, 16, 16)
    )
    assert r_insp.scene_sha256 is not None
    _, insp_scene = read_scene(s_insp)
    validate(insp_scene, SCENE_SCHEMA)
    assert insp_scene["preview"]["shadows"] is False
    assert insp_scene["preview"]["brightness"] == 0.85


def test_viewer_prepare_input_accepts_v2_scene_and_streaming_regions(tmp_path: Path) -> None:
    """v2 出力の scene.json.gz が既存 viewer_input.prepare_input の入力として受理される。"""
    _, doc = _load_fixture("japanese_house")
    compiled = compile_scene(doc)
    assert compiled.bounds is not None

    # iter_compiled_regions が重複なく全領域を被覆すること
    regions = list(iter_compiled_regions(compiled, region_size=Vec3(10, 8, 10)))
    assert len(regions) > 1
    assert sum(r.core.volume for r in regions) == compiled.bounds.volume

    scene_path = tmp_path / "house.scene.json.gz"
    export_scene_v1(doc, scene_path, name="house", lighting="inspection")

    out_dir = tmp_path / "viewer_out"
    prepared = prepare_input(scene_path, output=out_dir)
    assert prepared.scene["formatVersion"] == 1
    assert prepared.scene["size"] == compiled.bounds.size.to_list()
    assert len(prepared.scene["chunks"]) > 0


def test_export_error_guards(tmp_path: Path) -> None:
    """出力先未指定・空シーン・メモリ予算超過が BlueprintError として拒否される。"""
    _, doc = _load_fixture("japanese_house")

    with pytest.raises(BlueprintError, match="いずれか 1 つ以上"):
        export_v2_scene(doc)

    empty_doc = {
        "formatVersion": 2,
        "minecraftVersion": "1.21.11",
        "nodes": [],
    }
    with pytest.raises(BlueprintError, match="出力対象のブロックがありません"):
        export_v2_scene(empty_doc, schem_path=tmp_path / "empty.schem")

    with pytest.raises(BlueprintError, match="max_memory_mb"):
        export_schematic(
            doc,
            tmp_path / "tiny_mem.schem",
            format="schem",
            max_memory_bytes=64,
        )


# --- 4. ヘッドレス 3D 静止画描画（環境利用可能時のみ実行） -----------------------


def test_headless_render_representative_v2_scene(tmp_path: Path) -> None:
    """Playwright とローカル Minecraft アセットが利用可能なら v2 scene の PNG 描画を検証する。"""
    try:
        import playwright.async_api  # noqa: F401
    except ImportError:
        pytest.skip("playwright (render extra) が未導入のためヘッドレス 3D 描画をスキップ")

    cache_dir = assets_module._cache_root() / "assets" / "1.21.11"
    if not (cache_dir / "manifest.json").is_file():
        pytest.skip(
            "ローカルキャッシュに Minecraft 1.21.11 の viewer アセットが存在しないためスキップ"
        )

    from mcblueprint.render import render

    _, doc = _load_fixture("japanese_house")
    scene_path = tmp_path / "japanese_house.scene.json.gz"
    export_scene_v1(doc, scene_path, name="japanese_house", lighting="inspection")

    prepared = prepare_input(
        scene_path,
        output=tmp_path / "out",
        overrides=["render.gpu=swiftshader", "render.timeout_seconds=90"],
    )
    png_paths = render(prepared, cache_dir, tmp_path / "png", views=("iso",))
    assert len(png_paths) == 1
    png_bytes = png_paths[0].read_bytes()
    assert len(png_bytes) > 100
    assert png_bytes.startswith(PNG_SIGNATURE)
