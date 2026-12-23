"""v2 同一親モデル比較評価の代表 4 課題ベンチマーク定義。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from mcblueprint.errors import BlueprintError
from mcblueprint.v2.block_index import DEFAULT_MINECRAFT_VERSION
from mcblueprint.v2.physics import DEFAULT_PHYSICS_POLICY, VALID_PHYSICS_POLICIES, PhysicsPolicy

RepetitionCheckMode = Literal[
    "span_or_x_symmetry",
    "span_or_radial_symmetry",
    "span_or_perimeter_symmetry",
    "none",
]

VALID_REPETITION_CHECK_MODES = frozenset(
    {
        "span_or_x_symmetry",
        "span_or_radial_symmetry",
        "span_or_perimeter_symmetry",
        "none",
    }
)

DEFAULT_BENCHMARK_VERSION: str = DEFAULT_MINECRAFT_VERSION
DEFAULT_BENCHMARK_POLICY: PhysicsPolicy = DEFAULT_PHYSICS_POLICY
DEFAULT_RENDER_VIEWS: tuple[str, ...] = ("iso", "front", "top")
DEFAULT_LIGHTING_PRESET: str = "inspection"


@dataclass(frozen=True, slots=True)
class ComparisonCase:
    """3 経路（v1_make / v1_direct_json / v2_mcp）で共通使用する代表課題定義。"""

    case_id: str
    title: str
    prompt: str
    expected_size: tuple[int, int, int]
    seed: int
    expected_checks: tuple[str, ...]
    repetition_check_mode: RepetitionCheckMode
    minecraft_version: str = DEFAULT_BENCHMARK_VERSION
    physics_policy: PhysicsPolicy = DEFAULT_BENCHMARK_POLICY
    allow_fantasy: bool = False
    render_views: tuple[str, ...] = DEFAULT_RENDER_VIEWS
    lighting: str = DEFAULT_LIGHTING_PRESET

    def to_dict(self) -> dict[str, Any]:
        return {
            "caseId": self.case_id,
            "title": self.title,
            "prompt": self.prompt,
            "minecraftVersion": self.minecraft_version,
            "physicsPolicy": self.physics_policy,
            "allowFantasy": self.allow_fantasy,
            "expectedSize": list(self.expected_size),
            "seed": self.seed,
            "expectedChecks": list(self.expected_checks),
            "repetitionCheckMode": self.repetition_check_mode,
            "renderViews": list(self.render_views),
            "lighting": self.lighting,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ComparisonCase:
        if not isinstance(raw, dict):
            raise BlueprintError("ComparisonCase はオブジェクトである必要があります")
        case_id = raw.get("caseId")
        title = raw.get("title")
        prompt = raw.get("prompt")
        if not isinstance(case_id, str) or not case_id.strip():
            raise BlueprintError("caseId は空でない文字列が必要です")
        if not isinstance(title, str) or not title.strip():
            raise BlueprintError(f"{case_id}: title は空でない文字列が必要です")
        if not isinstance(prompt, str) or not prompt.strip():
            raise BlueprintError(f"{case_id}: prompt は空でない文字列が必要です")

        raw_size = raw.get("expectedSize")
        if (
            not isinstance(raw_size, list)
            or len(raw_size) != 3
            or not all(isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in raw_size)
        ):
            raise BlueprintError(f"{case_id}: expectedSize は正整数 3 要素が必要です")

        seed = raw.get("seed")
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise BlueprintError(f"{case_id}: seed は整数が必要です")

        version = raw.get("minecraftVersion", DEFAULT_BENCHMARK_VERSION)
        if not isinstance(version, str) or not version.strip():
            raise BlueprintError(f"{case_id}: minecraftVersion は文字列が必要です")

        policy = raw.get("physicsPolicy", DEFAULT_BENCHMARK_POLICY)
        if policy not in VALID_PHYSICS_POLICIES:
            raise BlueprintError(f"{case_id}: 未対応の physicsPolicy です: {policy!r}")

        allow_fantasy = raw.get("allowFantasy", False)
        if not isinstance(allow_fantasy, bool):
            raise BlueprintError(f"{case_id}: allowFantasy は真偽値が必要です")

        mode = raw.get("repetitionCheckMode", "none")
        if mode not in VALID_REPETITION_CHECK_MODES:
            raise BlueprintError(f"{case_id}: 未対応の repetitionCheckMode です: {mode!r}")

        checks = raw.get("expectedChecks", [])
        if not isinstance(checks, list) or not all(isinstance(c, str) and c for c in checks):
            raise BlueprintError(f"{case_id}: expectedChecks は文字列配列が必要です")

        views = raw.get("renderViews", list(DEFAULT_RENDER_VIEWS))
        if not isinstance(views, list) or not views or not all(isinstance(v, str) for v in views):
            raise BlueprintError(f"{case_id}: renderViews は空でない文字列配列が必要です")

        lighting = raw.get("lighting", DEFAULT_LIGHTING_PRESET)
        if not isinstance(lighting, str) or not lighting.strip():
            raise BlueprintError(f"{case_id}: lighting は文字列が必要です")

        return cls(
            case_id=case_id,
            title=title,
            prompt=prompt,
            expected_size=(raw_size[0], raw_size[1], raw_size[2]),
            seed=seed,
            expected_checks=tuple(checks),
            repetition_check_mode=mode,
            minecraft_version=version,
            physics_policy=policy,
            allow_fantasy=allow_fantasy,
            render_views=tuple(views),
            lighting=lighting,
        )


REPRESENTATIVE_CASES: tuple[ComparisonCase, ...] = (
    ComparisonCase(
        case_id="japanese_house",
        title="和風住宅",
        prompt=(
            "Minecraft Java Edition 26.4.1 向けに、19x15x15 以内で伝統的な和風住宅を設計せよ。"
            "基礎は石レンガ、床はトウヒ板、白漆喰調の壁に濃色の木軸組（柱・梁）、"
            "左右対称で等間隔の柱間・窓割り、正面中央の玄関扉、深い軒先を持つ寄棟または入母屋系の暗色瓦屋根を備えること。"
            "Nether・End 等のファンタジー系ブロックは使用禁止とし、"
            "vanilla_paste ポリシーで物理破綻ゼロを満たすこと。"
        ),
        expected_size=(19, 15, 15),
        seed=7,
        expected_checks=(
            "白壁と濃色木軸組の配色整合",
            "柱間・窓割りの反復ずれ 0 件",
            "寄棟/入母屋系屋根と軒先の成立",
            "世界観不整合ブロック混入 0 件",
            "vanilla_paste 物理違反 0 件",
            "宣言サイズ 19x15x15 以内",
        ),
        repetition_check_mode="span_or_x_symmetry",
    ),
    ComparisonCase(
        case_id="medieval_tower",
        title="中世丸塔",
        prompt=(
            "Minecraft Java Edition 26.4.1 向けに、25x32x25 以内で中世の石造丸塔を設計せよ。"
            "石基壇の上に円筒状の石壁を立ち上げ、均等配置の開口と上階床、円錐状の赤レンガ屋根、"
            "頂部の旗または屋上細部を備えること。"
            "Nether・End 等のファンタジー系ブロックは使用禁止とし、"
            "vanilla_paste ポリシーで物理破綻ゼロを満たすこと。"
        ),
        expected_size=(25, 32, 25),
        seed=11,
        expected_checks=(
            "円筒石壁と円錐屋根の造形整合",
            "円周・軸対称構造の反復ずれ 0 件",
            "開口と屋上細部の成立",
            "世界観不整合ブロック混入 0 件",
            "vanilla_paste 物理違反 0 件",
            "宣言サイズ 25x32x25 以内",
        ),
        repetition_check_mode="span_or_radial_symmetry",
    ),
    ComparisonCase(
        case_id="mountain_terrain",
        title="山岳（自然地形）",
        prompt=(
            "Minecraft Java Edition 26.4.1 向けに、48x40x48 以内で立体的な山岳自然地形を設計せよ。"
            "起伏のある山体・主洞窟と開口・石アーチ・高所から湖へ落ちる滝・山頂付近の積雪・地表植生を"
            "一体空間として構成すること。"
            "Nether・End 等のファンタジー系ブロックは使用禁止とし、"
            "vanilla_paste ポリシーで物理破綻ゼロを満たすこと。"
        ),
        expected_size=(48, 40, 48),
        seed=23,
        expected_checks=(
            "洞窟・石アーチ・滝・湖・山頂積雪・植生の一体合成",
            "世界観不整合ブロック混入 0 件",
            "vanilla_paste 物理違反 0 件",
            "宣言サイズ 48x40x48 以内",
        ),
        repetition_check_mode="none",
    ),
    ComparisonCase(
        case_id="medieval_castle",
        title="中世城郭",
        prompt=(
            "Minecraft Java Edition 26.4.1 向けに、51x32x51 以内で中世城郭を設計せよ。"
            "外周を囲む環状堀と石または木製の橋、段状の丘と中庭、規則的な胸壁を持つ外壁、"
            "四隅の隅櫓（塔）、中央主棟を備えること。"
            "Nether・End 等のファンタジー系ブロックは使用禁止とし、"
            "vanilla_paste ポリシーで物理破綻ゼロを満たすこと。"
        ),
        expected_size=(51, 32, 51),
        seed=17,
        expected_checks=(
            "段状の丘・環状堀・橋・外壁・四隅塔・中央主棟の全体構成",
            "外壁・胸壁・四隅塔の反復ずれ 0 件",
            "世界観不整合ブロック混入 0 件",
            "vanilla_paste 物理違反 0 件",
            "宣言サイズ 51x32x51 以内",
        ),
        repetition_check_mode="span_or_perimeter_symmetry",
    ),
)

REPRESENTATIVE_CASES_BY_ID: dict[str, ComparisonCase] = {
    case.case_id: case for case in REPRESENTATIVE_CASES
}


def get_representative_case(case_id: str) -> ComparisonCase:
    """代表 4 課題から ``case_id`` に対応する定義を取得する。"""
    try:
        return REPRESENTATIVE_CASES_BY_ID[case_id]
    except KeyError:
        known = ", ".join(REPRESENTATIVE_CASES_BY_ID)
        raise BlueprintError(f"未知の代表課題 ID です: {case_id!r}（候補: {known}）") from None


def dump_cases_document(cases: tuple[ComparisonCase, ...] = REPRESENTATIVE_CASES) -> dict[str, Any]:
    """代表課題一覧を JSON 保存用の辞書構造へ変換する。"""
    return {
        "schemaVersion": 1,
        "recordType": "v2-comparison-cases",
        "defaultMinecraftVersion": DEFAULT_BENCHMARK_VERSION,
        "defaultPhysicsPolicy": DEFAULT_BENCHMARK_POLICY,
        "cases": [case.to_dict() for case in cases],
    }


def load_cases_file(path: str | Path) -> tuple[ComparisonCase, ...]:
    """JSON ファイルから代表課題定義を読み込む。"""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("schemaVersion") != 1:
        raise BlueprintError("課題定義 JSON は schemaVersion=1 のオブジェクトである必要があります")
    raw_cases = raw.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise BlueprintError("課題定義 JSON に 1 件以上の cases 配列が必要です")
    cases = tuple(ComparisonCase.from_dict(item) for item in raw_cases)
    seen: set[str] = set()
    for case in cases:
        if case.case_id in seen:
            raise BlueprintError(f"課題 ID が重複しています: {case.case_id!r}")
        seen.add(case.case_id)
    return cases
