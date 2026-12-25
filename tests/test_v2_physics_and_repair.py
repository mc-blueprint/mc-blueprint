"""v2 PhysicsPolicy 物理検証・ViolationGroup・5 戦略修復候補・永続 repair_patches テスト。"""

from __future__ import annotations

import time
from typing import Any

import pytest

from mcblueprint.model.block import BlockState
from mcblueprint.model.vec import Vec3
from mcblueprint.v2 import (
    DEFAULT_PHYSICS_POLICY,
    PhysicsPolicy,
    PhysicsVerifier,
    RepairDecision,
    apply_auto_state,
    apply_repairs_and_revalidate,
    compile_to_block_volume,
    repair_patches_from_json,
    repair_patches_to_json,
    verify_physics,
)
from mcblueprint.v2.block_index import DEFAULT_MINECRAFT_VERSION
from mcblueprint.volume import BlockVolume, CellAttributes

ALL_VERSIONS = ("1.21.11", "26.1.2", "26.2", "26.3", "26.4.1")


def _floating_carpet_scene(version: str = DEFAULT_MINECRAFT_VERSION) -> dict[str, Any]:
    """床 (y=0) の上、y=3 に 4 セルの赤カーペットが浮遊しているシーン。"""
    return {
        "formatVersion": 2,
        "minecraftVersion": version,
        "nodes": [
            {
                "type": "fill",
                "nodeId": "floor",
                "from": [0, 0, 0],
                "to": [5, 0, 5],
                "block": "minecraft:stone_bricks",
            },
            {
                "type": "fill",
                "nodeId": "awning_carpet",
                "from": [1, 3, 1],
                "to": [2, 3, 2],
                "block": "minecraft:red_carpet",
            },
        ],
    }


def _floating_sand_scene(version: str = DEFAULT_MINECRAFT_VERSION) -> dict[str, Any]:
    """床 (y=0) の上、y=3 に砂ブロック 2 セルが浮遊しているシーン。"""
    return {
        "formatVersion": 2,
        "minecraftVersion": version,
        "nodes": [
            {
                "type": "fill",
                "nodeId": "floor",
                "from": [0, 0, 0],
                "to": [4, 0, 4],
                "block": "minecraft:stone_bricks",
            },
            {
                "type": "fill",
                "nodeId": "floating_sand",
                "from": [1, 3, 1],
                "to": [2, 3, 1],
                "block": "minecraft:sand",
            },
        ],
    }


# --- 1. 基本的な物理違反検出と ViolationGroup 集約 ----------------------------


def test_carpet_floating_group_aggregation_and_default_policy() -> None:
    compiled, vol = compile_to_block_volume(_floating_carpet_scene(), auto_state=True)
    report = verify_physics(vol, compiled=compiled)

    assert report.policy == DEFAULT_PHYSICS_POLICY == "vanilla_paste"
    assert not report.is_valid
    assert report.violation_count == 4
    assert len(report.violation_groups) == 1

    group = report.violation_groups[0]
    assert group.node_id == "awning_carpet"
    assert group.violation_code == "UNSUPPORTED_BLOCK"
    assert group.block_id == "minecraft:red_carpet"
    assert group.count == 4
    assert len(group.sample_positions) == 4

    codes = {opt.code for opt in group.options}
    assert {"a", "b", "d", "e"}.issubset(codes)
    # vanilla_paste では barrier 候補 (c) を絶対に提示しない
    assert "c" not in codes
    assert all(opt.strategy != "support_with_barrier" for opt in group.options)


def test_support_face_flags_distinguish_top_bottom_and_side() -> None:
    vol = BlockVolume()
    # 上付きハーフ (up.full/rigid/center=True) の上にレール・松明 → 成立
    vol.set(Vec3(0, 0, 0), BlockState.of("oak_slab", type="top"))
    vol.set(Vec3(0, 1, 0), BlockState.of("rail"))
    vol.set(Vec3(2, 0, 0), BlockState.of("oak_slab", type="top"))
    vol.set(Vec3(2, 1, 0), BlockState.of("torch"))

    # 下付きハーフ (up.full/rigid/center=False) の上にレール・松明 → 違反
    vol.set(Vec3(4, 0, 0), BlockState.of("oak_slab", type="bottom"))
    vol.set(Vec3(4, 1, 0), BlockState.of("rail"))
    vol.set(Vec3(6, 0, 0), BlockState.of("oak_slab", type="bottom"))
    vol.set(Vec3(6, 1, 0), BlockState.of("torch"))

    # 壁掛け松明 (facing=north → 南側 z+1 の壁が full 必須)
    vol.set(Vec3(8, 1, 1), BlockState.of("stone_bricks"))
    vol.set(Vec3(8, 1, 0), BlockState.of("wall_torch", facing="north"))  # 成立
    vol.set(Vec3(10, 1, 0), BlockState.of("wall_torch", facing="north"))  # 違反

    # 吊りランタン (hanging=true → 上面 center 必須)
    vol.set(Vec3(12, 3, 0), BlockState.of("iron_chain"))
    vol.set(Vec3(12, 2, 0), BlockState.of("lantern", hanging="true"))  # 成立
    vol.set(Vec3(14, 2, 0), BlockState.of("lantern", hanging="true"))  # 違反

    report = verify_physics(vol)
    violated_positions = {pos for grp in report.violation_groups for pos in grp.positions}
    assert Vec3(0, 1, 0) not in violated_positions
    assert Vec3(2, 1, 0) not in violated_positions
    assert Vec3(8, 1, 0) not in violated_positions
    assert Vec3(12, 2, 0) not in violated_positions

    assert Vec3(4, 1, 0) in violated_positions
    assert Vec3(6, 1, 0) in violated_positions
    assert Vec3(10, 1, 0) in violated_positions
    assert Vec3(14, 2, 0) in violated_positions

    # レールは rigid 必須なので、直下に tripwire 候補 (b) は偽装生成されない
    rail_group = next(g for g in report.violation_groups if g.block_id == "minecraft:rail")
    assert all(opt.code != "b" for opt in rail_group.options)

    # 吊りランタンは上空が空きなので iron_chain 補助支持 (b) が提示される
    lantern_group = next(g for g in report.violation_groups if g.block_id == "minecraft:lantern")
    assert any(
        opt.code == "b" and opt.details.get("auxiliaryBlock") == "minecraft:iron_chain"
        for opt in lantern_group.options
    )


def test_gravity_multicell_leaves_and_adjacent_state_detection() -> None:
    vol = BlockVolume()
    # 1. 重力ブロック浮遊（砂・金床）
    vol.set(Vec3(0, 3, 0), BlockState.of("sand"), CellAttributes(element="g_sand"))
    vol.set(Vec3(2, 3, 0), BlockState.of("anvil"), CellAttributes(element="g_anvil"))

    # 2. 二体破損（ドア片側欠損・ベッド向き不一致）
    vol.set(Vec3(5, 0, 0), BlockState.of("stone_bricks"))
    vol.set(
        Vec3(5, 1, 0),
        BlockState.of("oak_door", facing="north", half="lower"),
        CellAttributes(element="broken_door"),
    )
    vol.set(
        Vec3(8, 1, 0),
        BlockState.of("red_bed", facing="north", part="foot"),
        CellAttributes(element="broken_bed"),
    )
    vol.set(
        Vec3(8, 1, -1),
        BlockState.of("red_bed", facing="east", part="head"),
        CellAttributes(element="broken_bed"),
    )

    # 3. 建築ノード配置の葉が persistent=false のまま
    vol.set(
        Vec3(12, 1, 0),
        BlockState.of("oak_leaves", persistent="false"),
        CellAttributes(element="hedge_leaves", operation="set"),
    )

    # 4. AutoState 未整合の柵（東に石レンガがあるのに east=false のまま）
    vol.set(Vec3(15, 1, 0), BlockState.of("oak_fence", east="false"), CellAttributes(element="f1"))
    vol.set(Vec3(16, 1, 0), BlockState.of("stone_bricks"), CellAttributes(element="w1"))

    report = verify_physics(vol)
    codes_by_node = {(g.node_id, g.violation_code) for g in report.violation_groups}

    assert ("g_sand", "GRAVITY_UNSUPPORTED") in codes_by_node
    assert ("g_anvil", "GRAVITY_UNSUPPORTED") in codes_by_node
    assert ("broken_door", "MULTICELL_INCOMPLETE") in codes_by_node
    assert ("broken_bed", "MULTICELL_MISMATCH") in codes_by_node
    assert ("hedge_leaves", "LEAF_NOT_PERSISTENT") in codes_by_node
    assert ("f1", "ADJACENT_STATE_MISMATCH") in codes_by_node

    # 葉の修復候補には persistent=true への更新 (d) が含まれる
    leaf_group = next(g for g in report.violation_groups if g.node_id == "hedge_leaves")
    assert any(
        opt.code == "d" and "persistent=true" in (opt.operations[0].block_state or "")
        for opt in leaf_group.options
    )


def test_crowded_bay_and_circulation_blocked_diagnostics() -> None:
    scene = {
        "formatVersion": 2,
        "minecraftVersion": DEFAULT_MINECRAFT_VERSION,
        "nodes": [
            # 過密ベイ: bayWidth=1 に x=0..1 (幅2) のブロックを詰め込む
            {
                "type": "span_layout",
                "nodeId": "crowded_facade",
                "origin": [0, 0, 0],
                "axis": "x",
                "totalLength": 4,
                "bayWidth": 1,
                "separatorWidth": 0,
                "bay": [
                    {
                        "type": "fill",
                        "nodeId": "bay_block",
                        "from": [0, 0, 0],
                        "to": [1, 1, 0],
                        "block": "minecraft:stone_bricks",
                    }
                ],
            },
            # 通路予約 (circulation) セルに固形ブロックを配置
            {
                "type": "set",
                "nodeId": "blocked_corridor",
                "position": [10, 1, 10],
                "block": "minecraft:oak_planks",
                "reserved": "circulation",
            },
            # ドア前後が両方塞がれているケース
            {
                "type": "fill",
                "nodeId": "door_floor",
                "from": [14, 0, 9],
                "to": [14, 0, 11],
                "block": "minecraft:stone_bricks",
            },
            {
                "type": "set",
                "nodeId": "front_door",
                "position": [14, 1, 10],
                "block": "minecraft:oak_door[facing=north,half=lower]",
            },
            {
                "type": "set",
                "nodeId": "door_blocker_n",
                "position": [14, 1, 9],
                "block": "minecraft:cobblestone",
            },
            {
                "type": "set",
                "nodeId": "door_blocker_s",
                "position": [14, 1, 11],
                "block": "minecraft:cobblestone",
            },
        ],
    }

    compiled, vol = compile_to_block_volume(scene, auto_state=True)
    report = verify_physics(vol, compiled=compiled)

    diag_codes = {d.code for d in report.diagnostics}
    group_codes = {g.violation_code for g in report.violation_groups}
    assert "CROWDED_BAY" in diag_codes
    assert "CROWDED_BAY" in group_codes
    assert "CIRCULATION_BLOCKED" in diag_codes
    assert "CIRCULATION_BLOCKED" in group_codes


def test_unverified_scope_reports_melt_and_fire_without_claiming_verified() -> None:
    vol = BlockVolume()
    vol.set(Vec3(0, 0, 0), BlockState.of("stone_bricks"))
    vol.set(Vec3(0, 1, 0), BlockState.of("ice"))
    vol.set(Vec3(1, 0, 0), BlockState.of("netherrack"))
    vol.set(Vec3(1, 1, 0), BlockState.of("fire"))

    report = verify_physics(vol)
    assert report.has_unverified_blocks is True
    assert "ice_melt" in report.excluded_categories
    assert "fire_spread" in report.excluded_categories

    by_cat = {n.category: n for n in report.unverified_scope}
    assert by_cat["ice_melt"].count == 1
    assert "minecraft:ice" in by_cat["ice_melt"].block_ids
    assert by_cat["fire_spread"].count == 1
    assert "minecraft:fire" in by_cat["fire_spread"].block_ids


# --- 2. 3 ポリシー（vanilla_paste / survival_strict / creative_display）差異 ---


@pytest.mark.parametrize(
    ("policy", "expect_tripwire", "expect_barrier"),
    [
        ("vanilla_paste", True, False),
        ("survival_strict", True, False),
        ("creative_display", True, True),
    ],
)
def test_carpet_policy_differences(
    policy: PhysicsPolicy, expect_tripwire: bool, expect_barrier: bool
) -> None:
    compiled, vol = compile_to_block_volume(_floating_carpet_scene(), auto_state=True)
    report = verify_physics(vol, policy=policy, compiled=compiled)
    group = report.violation_groups[0]
    strategies = {opt.strategy for opt in group.options}

    assert ("support_with_tripwire" in strategies) is expect_tripwire
    assert ("support_with_barrier" in strategies) is expect_barrier


@pytest.mark.parametrize(
    ("policy", "expect_tripwire", "expect_barrier"),
    [
        ("vanilla_paste", True, False),
        ("survival_strict", False, False),
        ("creative_display", True, True),
    ],
)
def test_gravity_policy_differences(
    policy: PhysicsPolicy, expect_tripwire: bool, expect_barrier: bool
) -> None:
    compiled, vol = compile_to_block_volume(_floating_sand_scene(), auto_state=True)
    report = verify_physics(vol, policy=policy, compiled=compiled)
    group = report.violation_groups[0]
    strategies = {opt.strategy for opt in group.options}

    assert ("support_with_tripwire" in strategies) is expect_tripwire
    assert ("support_with_barrier" in strategies) is expect_barrier
    assert {"omit", "substitute_self_supporting", "extend_understructure"}.issubset(strategies)


def test_circulation_reservation_blocks_barrier_and_understructure_options() -> None:
    scene = {
        "formatVersion": 2,
        "minecraftVersion": DEFAULT_MINECRAFT_VERSION,
        "nodes": [
            {
                "type": "fill",
                "nodeId": "floor",
                "from": [0, 0, 0],
                "to": [3, 0, 3],
                "block": "minecraft:stone_bricks",
            },
            {
                "type": "set",
                "nodeId": "corridor_air",
                "position": [1, 2, 1],
                "block": "minecraft:air",
                "reserved": "circulation",
            },
            {
                "type": "set",
                "nodeId": "hanging_carpet",
                "position": [1, 3, 1],
                "block": "minecraft:red_carpet",
            },
        ],
    }
    compiled, vol = compile_to_block_volume(scene, auto_state=True)
    report = verify_physics(vol, policy="creative_display", compiled=compiled)
    group = report.violation_groups[0]
    strategies = {opt.strategy for opt in group.options}
    # 通路予約セルを塞ぐ barrier (c) や支柱延長 (e) は生成されない
    assert "support_with_barrier" not in strategies
    assert "extend_understructure" not in strategies
    # 歩行可能な tripwire (b) や除去 (a) や自立置換 (d) は提示される
    assert {"omit", "support_with_tripwire", "substitute_self_supporting"}.issubset(strategies)


# --- 3. 5 戦略 (a)〜(e) 永続 repair_patches 適用 → 再展開 → AutoState → 再検証 ---


@pytest.mark.parametrize(
    ("code", "policy"),
    [
        ("a", "vanilla_paste"),
        ("b", "vanilla_paste"),
        ("c", "creative_display"),
        ("d", "vanilla_paste"),
        ("e", "vanilla_paste"),
    ],
)
def test_all_five_repair_strategies_reach_zero_violations(
    code: str, policy: PhysicsPolicy
) -> None:
    scene = _floating_carpet_scene()
    compiled, vol = compile_to_block_volume(scene, auto_state=True)
    initial = verify_physics(vol, policy=policy, compiled=compiled)
    assert len(initial.violation_groups) == 1
    group = initial.violation_groups[0]

    opt = next(o for o in group.options if o.code == code)
    cycle = apply_repairs_and_revalidate(
        scene,
        decisions=[RepairDecision(group.violation_group_id, opt.option_id)],
        policy=policy,
        revision=2,
        initial_report=initial,
    )

    assert cycle.report.is_valid, f"戦略 {code} 適用後に違反が残存: {cycle.report.violation_groups}"
    assert cycle.report.violation_count == 0
    assert len(cycle.active_patches) == 1
    assert cycle.active_patches[0].option_id == opt.option_id
    assert cycle.active_patches[0].applied_at_revision == 2

    # 戦略ごとの実ブロック反映確認
    if code == "a":
        assert cycle.volume.get(Vec3(1, 3, 1)) == BlockState.of("air")
    elif code == "b":
        assert cycle.volume.get(Vec3(1, 2, 1)) == BlockState.of("tripwire")
    elif code == "c":
        assert cycle.volume.get(Vec3(1, 2, 1)) == BlockState.of("barrier")
    elif code == "d":
        replaced = cycle.volume.get(Vec3(1, 3, 1))
        assert replaced is not None and replaced.id != "minecraft:red_carpet"
    elif code == "e":
        # y=1, y=2 が石レンガ支柱で埋まっている
        assert cycle.volume.get(Vec3(1, 1, 1)) == BlockState.of("stone_bricks")
        assert cycle.volume.get(Vec3(1, 2, 1)) == BlockState.of("stone_bricks")


def test_secondary_violation_detected_after_omit_repair() -> None:
    """浮遊砂ブロックの上に松明が乗っている場合、砂を omit すると松明の二次違反を検出する。"""
    scene = {
        "formatVersion": 2,
        "minecraftVersion": DEFAULT_MINECRAFT_VERSION,
        "nodes": [
            {
                "type": "fill",
                "nodeId": "floor",
                "from": [0, 0, 0],
                "to": [3, 0, 3],
                "block": "minecraft:stone_bricks",
            },
            {
                "type": "set",
                "nodeId": "floating_sand",
                "position": [1, 3, 1],
                "block": "minecraft:sand",
            },
            {
                "type": "set",
                "nodeId": "top_torch",
                "position": [1, 4, 1],
                "block": "minecraft:torch",
            },
        ],
    }

    compiled, vol = compile_to_block_volume(scene, auto_state=True)
    initial = verify_physics(vol, compiled=compiled)
    # 初期状態は砂のみ違反（松明は砂の上なので成立）
    assert len(initial.violation_groups) == 1
    sand_group = initial.violation_groups[0]
    assert sand_group.node_id == "floating_sand"

    # 砂を (a) omit で除去 → 再検証で松明の二次違反が必ず検出される
    cycle1 = apply_repairs_and_revalidate(
        scene,
        decisions=[RepairDecision(sand_group.violation_group_id, "a:omit")],
        revision=2,
        initial_report=initial,
    )
    assert not cycle1.report.is_valid
    assert len(cycle1.report.violation_groups) == 1
    torch_group = cycle1.report.violation_groups[0]
    assert torch_group.node_id == "top_torch"
    assert torch_group.violation_code == "UNSUPPORTED_BLOCK"

    # 2 段目の修復で松明も除去 → 違反 0 件確定
    cycle2 = apply_repairs_and_revalidate(
        scene,
        existing_patches=cycle1.active_patches,
        decisions=[RepairDecision(torch_group.violation_group_id, "a:omit")],
        revision=3,
        initial_report=cycle1.report,
    )
    assert cycle2.report.is_valid
    assert len(cycle2.active_patches) == 2


# --- 4. JSON ラウンドトリップと失効パッチ通知 ---------------------------------


def test_repair_patches_json_roundtrip_and_invalidation() -> None:
    scene = _floating_carpet_scene()
    compiled, vol = compile_to_block_volume(scene, auto_state=True)
    initial = verify_physics(vol, compiled=compiled)
    group = initial.violation_groups[0]

    cycle1 = apply_repairs_and_revalidate(
        scene,
        decisions=[RepairDecision(group.violation_group_id, "b:support_with_tripwire")],
        revision=2,
        initial_report=initial,
    )
    assert cycle1.report.is_valid

    # JSON 永続化 → 復元 → 再展開で 1 セル単位一致
    serialized = repair_patches_to_json(cycle1.active_patches)
    restored = repair_patches_from_json(serialized)
    assert restored == cycle1.active_patches

    cycle2 = apply_repairs_and_revalidate(scene, existing_patches=restored)
    assert cycle2.report.is_valid
    assert dict(cycle2.volume) == dict(cycle1.volume)

    # 対象ノード awning_carpet を削除したシーンで再適用するとパッチが失効通知される
    edited_scene = {
        "formatVersion": 2,
        "minecraftVersion": DEFAULT_MINECRAFT_VERSION,
        "nodes": [scene["nodes"][0]],
    }
    cycle3 = apply_repairs_and_revalidate(edited_scene, existing_patches=restored)
    assert cycle3.report.is_valid
    assert cycle3.invalidated_patch_ids == (restored[0].patch_id,)
    assert cycle3.active_patches == ()


# --- 5. 全 5 Minecraft バージョン互換性 ---------------------------------------


@pytest.mark.parametrize("version", ALL_VERSIONS)
def test_physics_and_repair_across_all_supported_versions(version: str) -> None:
    scene = _floating_carpet_scene(version=version)
    compiled, vol = compile_to_block_volume(scene, auto_state=True)
    report = verify_physics(vol, version=version, compiled=compiled)
    assert report.minecraft_version == version
    assert report.violation_count == 4

    group = report.violation_groups[0]
    cycle = apply_repairs_and_revalidate(
        scene,
        decisions=[RepairDecision(group.violation_group_id, "b:support_with_tripwire")],
        initial_report=report,
    )
    assert cycle.report.is_valid
    assert cycle.report.minecraft_version == version


# --- 6. 中規模 (64×48×64) パフォーマンス実測 ----------------------------------


def test_medium_scene_64x48x64_performance_budget() -> None:
    """中規模 (64×48×64) の展開＋AutoState＋物理検証＋修復候補生成が 1 秒未満であること。"""
    scene = {
        "formatVersion": 2,
        "minecraftVersion": DEFAULT_MINECRAFT_VERSION,
        "size": [64, 48, 64],
        "nodes": [
            # 64×64 の基礎スラブ (4,096 cells)
            {
                "type": "fill",
                "nodeId": "ground",
                "from": [0, 0, 0],
                "to": [63, 0, 63],
                "block": "minecraft:stone_bricks",
            },
            # 外周壁 4 面 (高さ 16)
            {
                "type": "fill",
                "nodeId": "wall_n",
                "from": [0, 1, 0],
                "to": [63, 16, 0],
                "block": "minecraft:stone_bricks",
            },
            {
                "type": "fill",
                "nodeId": "wall_s",
                "from": [0, 1, 63],
                "to": [63, 16, 63],
                "block": "minecraft:stone_bricks",
            },
            {
                "type": "fill",
                "nodeId": "wall_w",
                "from": [0, 1, 1],
                "to": [0, 16, 62],
                "block": "minecraft:stone_bricks",
            },
            {
                "type": "fill",
                "nodeId": "wall_e",
                "from": [63, 1, 1],
                "to": [63, 16, 62],
                "block": "minecraft:stone_bricks",
            },
            # 屋根縁の階段・柵装飾
            {
                "type": "fill",
                "nodeId": "eave_stairs",
                "from": [1, 17, 1],
                "to": [62, 17, 1],
                "block": "minecraft:oak_stairs[facing=north,half=bottom]",
            },
            {
                "type": "fill",
                "nodeId": "balustrade",
                "from": [1, 17, 62],
                "to": [62, 17, 62],
                "block": "minecraft:oak_fence",
            },
            # 浮遊カーペット群 (24 セル → 1 ViolationGroup)
            {
                "type": "fill",
                "nodeId": "floating_awning",
                "from": [10, 6, 10],
                "to": [21, 6, 11],
                "block": "minecraft:red_carpet",
            },
            # 屋上の旗ポール (高さ 47 まで到達し外形 64×48×64 を占有)
            {
                "type": "fill",
                "nodeId": "spire",
                "from": [32, 1, 32],
                "to": [32, 47, 32],
                "block": "minecraft:stone_bricks",
            },
        ],
    }

    # BlockIndex ウォームアップ（初回 JSON ロードを除く処理時間を測定）
    verifier = PhysicsVerifier(DEFAULT_MINECRAFT_VERSION)

    t0 = time.perf_counter()
    compiled, vol = compile_to_block_volume(scene, auto_state=False)
    apply_auto_state(vol, version=DEFAULT_MINECRAFT_VERSION, block_index=verifier.block_index)
    report = verifier.verify(vol, compiled=compiled)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert compiled.bounds is not None
    assert compiled.bounds.size == Vec3(64, 48, 64)
    assert report.violation_count == 24
    assert len(report.violation_groups) == 1
    assert elapsed_ms < 1000.0, (
        f"中規模 64x48x64 の処理時間が 1 秒を超過しました: {elapsed_ms:.1f}ms"
    )
