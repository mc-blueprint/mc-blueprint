"""blockdata v2 サイドカー整合検証および NumPy BlockIndex 検索エンジンのテスト。"""

from __future__ import annotations

import hashlib
import json
import shutil
import time
from pathlib import Path
from types import MappingProxyType

import pytest

from mcblueprint import blockdata
from mcblueprint.errors import BlueprintError
from mcblueprint.v2.block_index import (
    DEFAULT_MINECRAFT_VERSION,
    EMPTY_SUPPORT,
    FANTASY_TAGS,
    BlockIndex,
    BlockRecord,
    PhysicsFlags,
    SearchQuery,
    SupportFlags,
    SupportProfile,
    SurvivalRule,
    hex_to_oklab,
    load_block_index,
    search_blocks,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "src" / "mcblueprint" / "data"
SIDECAR_DIR = DATA_DIR / "blockdata" / "v2"
ALL_VERSIONS = ("1.21.11", "26.1.2", "26.2", "26.3", "26.4.1")


def test_all_five_sidecars_lock_and_base_sha256_integrity() -> None:
    lock = json.loads((DATA_DIR / "lock.json").read_text(encoding="utf-8"))
    sidecar_lock = lock["blockdataV2Sidecar"]
    base_lock = lock["blockdata"]

    assert sidecar_lock["repository"] == "https://github.com/mc-blueprint/mc-blueprint-blockdata"
    assert set(sidecar_lock["baseBlockdataSha256"]) == set(ALL_VERSIONS)
    bundled_files = {p.name: p for p in SIDECAR_DIR.iterdir() if p.is_file()}
    assert set(sidecar_lock["sha256"]) == set(bundled_files)

    for version in ALL_VERSIONS:
        sidecar_name = f"blockdata-v2-sidecar-{version}.json"
        base_name = f"blockdata-{version}.json"
        sidecar_path = SIDECAR_DIR / sidecar_name
        base_path = DATA_DIR / "blockdata" / base_name

        actual_sidecar_sha = hashlib.sha256(sidecar_path.read_bytes()).hexdigest()
        actual_base_sha = hashlib.sha256(base_path.read_bytes()).hexdigest()

        assert actual_sidecar_sha == sidecar_lock["sha256"][sidecar_name]
        assert actual_base_sha == base_lock["sha256"][base_name]
        assert actual_base_sha == sidecar_lock["baseBlockdataSha256"][version]

        raw = blockdata.verify_v2_sidecar(version)
        assert raw["formatVersion"] == 1
        assert raw["minecraftVersion"] == version
        assert raw["dataVersion"] == blockdata.data_version(version)
        assert raw["baseBlockdataSha256"] == actual_base_sha
        base_ids = {info.id for info in blockdata.load_block_data(version).blocks()}
        assert set(raw["blocks"]) == base_ids


def _copy_minimal_data(tmp_path: Path, version: str = "26.3") -> Path:
    (tmp_path / "blockdata" / "v2").mkdir(parents=True)
    shutil.copy2(DATA_DIR / "lock.json", tmp_path / "lock.json")
    shutil.copy2(
        DATA_DIR / "blockdata" / f"blockdata-{version}.json",
        tmp_path / "blockdata" / f"blockdata-{version}.json",
    )
    shutil.copy2(
        SIDECAR_DIR / f"blockdata-v2-sidecar-{version}.json",
        tmp_path / "blockdata" / "v2" / f"blockdata-v2-sidecar-{version}.json",
    )
    return tmp_path


def test_verify_v2_sidecar_rejects_tampered_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _copy_minimal_data(tmp_path, "26.3")
    target = root / "blockdata" / "v2" / "blockdata-v2-sidecar-26.3.json"
    target.write_bytes(target.read_bytes() + b" ")
    monkeypatch.setattr(blockdata, "_data_root", lambda: root)
    with pytest.raises(BlueprintError, match="SHA-256"):
        blockdata.verify_v2_sidecar("26.3")


def test_verify_v2_sidecar_rejects_mismatched_base_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _copy_minimal_data(tmp_path, "26.3")
    sidecar_path = root / "blockdata" / "v2" / "blockdata-v2-sidecar-26.3.json"
    raw = json.loads(sidecar_path.read_text(encoding="utf-8"))
    raw["baseBlockdataSha256"] = "0" * 64
    modified_bytes = json.dumps(raw).encode("utf-8")
    sidecar_path.write_bytes(modified_bytes)

    lock_path = root / "lock.json"
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock["blockdataV2Sidecar"]["sha256"]["blockdata-v2-sidecar-26.3.json"] = (
        hashlib.sha256(modified_bytes).hexdigest()
    )
    lock_path.write_text(json.dumps(lock), encoding="utf-8")

    monkeypatch.setattr(blockdata, "_data_root", lambda: root)
    with pytest.raises(BlueprintError, match="baseBlockdataSha256"):
        blockdata.verify_v2_sidecar("26.3")


def test_verify_v2_sidecar_rejects_unknown_format_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _copy_minimal_data(tmp_path, "26.3")
    sidecar_path = root / "blockdata" / "v2" / "blockdata-v2-sidecar-26.3.json"
    raw = json.loads(sidecar_path.read_text(encoding="utf-8"))
    raw["formatVersion"] = 99
    modified_bytes = json.dumps(raw).encode("utf-8")
    sidecar_path.write_bytes(modified_bytes)

    lock_path = root / "lock.json"
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock["blockdataV2Sidecar"]["sha256"]["blockdata-v2-sidecar-26.3.json"] = (
        hashlib.sha256(modified_bytes).hexdigest()
    )
    lock_path.write_text(json.dumps(lock), encoding="utf-8")

    monkeypatch.setattr(blockdata, "_data_root", lambda: root)
    with pytest.raises(BlueprintError, match="formatVersion"):
        blockdata.verify_v2_sidecar("26.3")


@pytest.mark.parametrize("version", ALL_VERSIONS)
def test_default_search_excludes_nether_and_end_fantasy(version: str) -> None:
    index = load_block_index(version)
    assert index is load_block_index(version)

    # 紫系・暗赤系など End/Nether ブロックが近い OKLab 色でも既定では 0 件混入
    queries = (
        SearchQuery(limit=50),
        SearchQuery(target_hex="#A97CA9", limit=50),
        SearchQuery(target_hex="#6A2424", limit=50),
        SearchQuery(text="purpur", limit=50),
        SearchQuery(text="netherrack", limit=50),
        SearchQuery(text="end_stone", limit=50),
        SearchQuery(text="crimson", limit=50),
    )
    for query in queries:
        results = index.search(query)
        for candidate in results:
            assert not (FANTASY_TAGS & set(candidate.context_tags)), (
                version,
                query,
                candidate.block_id,
                candidate.context_tags,
            )


def test_allow_fantasy_true_returns_nether_and_end_blocks() -> None:
    index = load_block_index("26.3")
    end_results = index.search(SearchQuery(text="purpur", allow_fantasy=True, limit=20))
    assert any(c.block_id == "minecraft:purpur_pillar" for c in end_results)
    assert any("END_FANTASY" in c.context_tags for c in end_results)

    nether_results = index.search(SearchQuery(text="netherrack", allow_fantasy=True, limit=20))
    assert any(c.block_id == "minecraft:netherrack" for c in nether_results)
    assert any("NETHER" in c.context_tags for c in nether_results)


def test_search_filters_shapes_materials_support_and_hex() -> None:
    index = load_block_index("26.3")
    stone_rec = index.get("minecraft:stone_bricks")
    assert stone_rec is not None
    assert stone_rec.is_self_supporting
    assert stone_rec.default_up_support.full

    # 形状・材質・自立条件・支持面フィルタ
    results = search_blocks(
        "26.3",
        target_hex="#7A7A7A",
        shapes=("full", "stairs"),
        materials=("stone",),
        require_self_supporting=True,
        require_support_surface="full",
        limit=10,
    )
    assert 1 <= len(results) <= 10
    distances = [c.color_distance for c in results]
    assert all(d is not None for d in distances)
    assert distances == sorted(distances)
    for c in results:
        assert c.shape in {"full", "stairs"}
        assert c.material == "stone"
        assert c.support_summary["selfSupporting"] is True
        assert c.support_summary["upFull"] is True
        payload = c.to_dict()
        assert set(payload) == {
            "blockId",
            "family",
            "shape",
            "material",
            "medianOklab",
            "colorDistance",
            "harmonyScore",
            "supportSummary",
            "contextTags",
            "familyVariants",
        }

    # 状態依存支持の参照（後続 AutoStateLinker / PhysicsPolicy 向け API）
    slab = index.get("minecraft:oak_slab")
    assert slab is not None
    assert slab.support_for_state({"type": "top"}, "up").full is True
    assert slab.support_for_state({"type": "bottom"}, "up").full is False


def test_colorpack_harmony_present_absent_and_out_of_scope() -> None:
    # 1. 同梱 colorpack あり・対象条件あり（wall_main / floor は同梱パックに存在）
    index_with_pack = load_block_index("26.3")
    hits = index_with_pack.search(
        SearchQuery(
            target_hex="#D8D4C8",
            shapes=("full",),
            style_hint="medieval",
            role_hint="wall_main",
            limit=8,
        )
    )
    assert len(hits) > 0
    assert all(
        c.harmony_score is not None and 0.0 <= c.harmony_score <= 1.0 for c in hits
    )

    # 2. 同梱 colorpack あり・条件外（未知 style / 未知 role / role 未指定）
    unknown_style = index_with_pack.search(
        SearchQuery(
            target_hex="#D8D4C8",
            style_hint="cyberpunk_unknown",
            role_hint="wall_main",
            limit=5,
        )
    )
    assert len(unknown_style) > 0
    assert all(c.harmony_score is None for c in unknown_style)

    unknown_role = index_with_pack.search(
        SearchQuery(
            target_hex="#D8D4C8",
            style_hint="medieval",
            role_hint="nonexistent_role",
            limit=5,
        )
    )
    assert len(unknown_role) > 0
    assert all(c.harmony_score is None for c in unknown_role)

    no_role = index_with_pack.search(
        SearchQuery(target_hex="#D8D4C8", style_hint="medieval", limit=5)
    )
    assert len(no_role) > 0
    assert all(c.harmony_score is None for c in no_role)

    # 3. colorpack 不在でも正常動作し harmonyScore は None
    index_without_pack = BlockIndex.from_version("26.3", use_bundled_colorpack=False)
    hits_no_pack = index_without_pack.search(
        SearchQuery(
            target_hex="#D8D4C8",
            shapes=("full",),
            style_hint="medieval",
            role_hint="wall_main",
            limit=8,
        )
    )
    assert [c.block_id for c in hits_no_pack] == [c.block_id for c in hits]
    assert all(c.harmony_score is None for c in hits_no_pack)


def test_deterministic_tie_break_on_equal_oklab_distance() -> None:
    same_color = (0.6, 0.01, -0.02)
    full_support = SupportFlags(full=True, center=True, rigid=True, carpet_support=True)
    profile = SupportProfile(
        when=MappingProxyType({}),
        faces=MappingProxyType(
            {face: full_support for face in ("up", "down", "north", "south", "east", "west")}
        ),
    )
    physics = PhysicsFlags(
        gravity=False,
        waterloggable=False,
        replaceable=False,
        needs_persistent=False,
        multiblock=False,
        auto_connect=False,
        auto_state_kind="none",
        dynamic_unverified="none",
        flags=(),
    )

    def make_record(block_id: str) -> BlockRecord:
        return BlockRecord(
            block_id=block_id,
            family=None,
            shape="full",
            material="stone",
            render="model",
            tint="none",
            default_properties=MappingProxyType({}),
            context_tags=("BUILDING_STANDARD",),
            physics=physics,
            support_profiles=(profile,),
            survival_rule=SurvivalRule(kind="none"),
            multi_cell=None,
            default_up_support=full_support,
            default_down_support=full_support,
            default_side_support=full_support,
            is_self_supporting=True,
            median_oklab=MappingProxyType(
                {"side": same_color, "top": same_color, "bottom": same_color}
            ),
            family_variants=MappingProxyType({}),
        )

    # 入力順を意図的に逆順・混在にしても常に block_id 昇順でタイブレークされる
    records_a = [
        make_record("minecraft:z_stone"),
        make_record("minecraft:a_stone"),
        make_record("minecraft:m_stone"),
    ]
    records_b = list(reversed(records_a))

    idx_a = BlockIndex("26.3", records_a, colorpack=None)
    idx_b = BlockIndex("26.3", records_b, colorpack=None)

    query = SearchQuery(target_oklab=same_color, limit=3)
    ids_a = [c.block_id for c in idx_a.search(query)]
    ids_b = [c.block_id for c in idx_b.search(query)]
    assert ids_a == ["minecraft:a_stone", "minecraft:m_stone", "minecraft:z_stone"]
    assert ids_b == ids_a


def test_warm_search_latency_under_5ms() -> None:
    # ウォームアップ（サイドカー読込・NumPy 配列構築）
    index = load_block_index("26.3")
    warm_queries = (
        SearchQuery(
            target_oklab=hex_to_oklab("#B89F7D"),
            shapes=("full", "stairs", "slab"),
            materials=("wood", "stone"),
            require_self_supporting=True,
            style_hint="medieval",
            role_hint="wall_main",
            limit=12,
        ),
        SearchQuery(
            target_hex="#4C5258",
            require_support_surface="full",
            limit=12,
        ),
        SearchQuery(
            target_oklab=(0.75, 0.0, 0.0),
            shapes=("full",),
            limit=20,
        ),
    )
    for query in warm_queries:
        index.search(query)

    iterations = 100
    elapsed_ms: list[float] = []
    for i in range(iterations):
        query = warm_queries[i % len(warm_queries)]
        t0 = time.perf_counter()
        result = index.search(query)
        elapsed_ms.append((time.perf_counter() - t0) * 1000.0)
        assert len(result) > 0

    avg_ms = sum(elapsed_ms) / len(elapsed_ms)
    p95_ms = sorted(elapsed_ms)[int(iterations * 0.95)]
    assert avg_ms < 5.0, f"平均検索時間が 5ms を超過: {avg_ms:.3f}ms"
    assert p95_ms < 5.0, f"p95 検索時間が 5ms を超過: {p95_ms:.3f}ms"


def test_default_version_is_26_4_1_and_explicit_versions_still_work() -> None:
    assert DEFAULT_MINECRAFT_VERSION == "26.4.1"
    default_index = load_block_index()
    assert default_index.version == "26.4.1"
    assert default_index is load_block_index("26.4.1")
    assert BlockIndex.from_version().version == "26.4.1"
    assert default_index.get("minecraft:calcite_pillar") is not None

    default_hits = search_blocks(text="calcite_pillar", limit=5)
    assert any(c.block_id == "minecraft:calcite_pillar" for c in default_hits)

    for version in ("1.21.11", "26.1.2", "26.2", "26.3"):
        explicit = load_block_index(version)
        assert explicit.version == version
        assert explicit.get("minecraft:calcite_pillar") is None


def test_query_validation_errors() -> None:
    index = load_block_index("26.3")
    with pytest.raises(BlueprintError):
        index.search(SearchQuery(face="invalid"))
    with pytest.raises(BlueprintError):
        index.search(SearchQuery(limit=0))
    with pytest.raises(BlueprintError):
        index.search(SearchQuery(limit=51))
    with pytest.raises(BlueprintError):
        index.search(SearchQuery(target_oklab=(0.5, 0.0, 0.0), target_hex="#FFFFFF"))
    with pytest.raises(BlueprintError):
        index.search(SearchQuery(target_hex="#GGGGGG"))
    with pytest.raises(BlueprintError):
        index.search(SearchQuery(require_support_surface="unknown"))
    assert EMPTY_SUPPORT.matches("full") is False
