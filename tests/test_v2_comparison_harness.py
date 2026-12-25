"""v2 同一親モデル 3 経路比較評価ハーネスの単体・統合テスト（外部 API 呼出し 0 回）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mcblueprint.errors import BlueprintError
from mcblueprint.evaluation import (
    DEFAULT_BENCHMARK_POLICY,
    DEFAULT_BENCHMARK_VERSION,
    REPRESENTATIVE_CASES,
    ApiCallBlockedError,
    ApiCallGuard,
    ApiCallLimitError,
    ApiCostLimitError,
    EfficiencyMetrics,
    PathEvaluationResult,
    VisualEvaluation,
    build_comparison_report,
    dump_cases_document,
    evaluate_acceptance,
    evaluate_v1_direct_json,
    evaluate_v1_make_spec,
    evaluate_v2_mcp_scene,
    evaluate_volume,
    get_representative_case,
    load_cases_file,
    measure_physics,
    measure_repetition,
    measure_worldview,
    render_comparison_report_markdown,
    run_guarded_comparison,
    write_comparison_report_json,
    write_comparison_report_markdown,
)
from mcblueprint.evaluation.v2_comparison import main as cli_main
from mcblueprint.evaluation.vertex_runner import (
    _V2_MCP_SYSTEM_INSTRUCTION,
    GEMINI_4_NEON_PRICING,
    VertexClient,
    VertexConfig,
    build_v2_mcp_vertex_tools,
    parse_vertex_usage,
    run_v2_mcp_case,
    run_vertex_comparison_experiment,
)
from mcblueprint.model.block import BlockState
from mcblueprint.model.vec import Vec3
from mcblueprint.v2.mcp_server import create_mcp_server
from mcblueprint.v2.physics import VALID_PHYSICS_POLICIES
from mcblueprint.volume import BlockVolume

REPO_ROOT = Path(__file__).resolve().parent.parent
V2_FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "v2"
CASES_JSON_PATH = REPO_ROOT / "evaluation" / "cases" / "v2-comparison-cases.json"


def test_vertex_mcp_scene_and_render_schema_match_server(tmp_path):
    server = create_mcp_server(tmp_path / "state", tmp_path / "exports")
    declarations = {
        item["name"]: item["parameters"]
        for item in build_v2_mcp_vertex_tools()[0]["functionDeclarations"]
    }
    for name in ("apply_scene", "inspect_and_render"):
        server_schema = server._tool_manager.get_tool(name).parameters
        assert set(declarations[name]["properties"]) == set(server_schema["properties"])
        assert set(declarations[name]["required"]) == set(server_schema["required"])

    scene = declarations["apply_scene"]["properties"]
    assert set(scene["physicsPolicy"]["enum"]) == VALID_PHYSICS_POLICIES
    render = declarations["inspect_and_render"]["properties"]
    assert set(render["modes"]["items"]["enum"]) == {
        "summary", "y_slices", "walkability", "render"
    }
    assert set(render["views"]["items"]["enum"]) == {"iso", "front", "top", "section"}
    assert '"flat"|"hill"|"mountain"|"plateau"|"valley"|"island"' in (
        _V2_MCP_SYSTEM_INSTRUCTION
    )


def _load_v2_fixture(case_id: str) -> dict[str, Any]:
    path = V2_FIXTURES_DIR / f"{case_id}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _minimal_direct_blueprint(
    *,
    minecraft_version: str = DEFAULT_BENCHMARK_VERSION,
    include_fantasy: bool = False,
    include_floating_carpet: bool = False,
    asymmetric: bool = False,
) -> dict[str, Any]:
    ops: list[dict[str, Any]] = [
        {"type": "fill", "from": [0, 0, 0], "to": [6, 0, 6], "block": "minecraft:stone_bricks"},
        {"type": "fill", "from": [0, 1, 0], "to": [0, 3, 6], "block": "minecraft:white_terracotta"},
        {"type": "fill", "from": [6, 1, 0], "to": [6, 3, 6], "block": "minecraft:white_terracotta"},
    ]
    if include_fantasy:
        ops.append({"type": "set", "position": [2, 1, 2], "block": "minecraft:netherrack"})
        ops.append({"type": "set", "position": [3, 1, 2], "block": "minecraft:end_stone"})
    if include_floating_carpet:
        ops.append({"type": "set", "position": [3, 3, 3], "block": "minecraft:white_carpet"})
    if asymmetric:
        ops.append({"type": "set", "position": [1, 2, 1], "block": "minecraft:dark_oak_log"})
    return {
        "formatVersion": 1,
        "minecraftVersion": minecraft_version,
        "name": "mock-direct-json",
        "operations": ops,
    }


def _minimal_buildspec(minecraft_version: str = DEFAULT_BENCHMARK_VERSION) -> dict[str, Any]:
    return {
        "minecraftVersion": minecraft_version,
        "archetype": "house",
        "style": "medieval",
        "scale": "tiny",
        "seed": 42,
        "features": {
            "floors": 1,
            "floor_height": 4,
            "roof": "gable",
        },
        "interior": "minimal",
    }


# --- 代表 4 課題定義テスト ----------------------------------------------------


def test_representative_cases_match_json_file_and_defaults() -> None:
    """代表 4 課題定数と evaluation/cases/v2-comparison-cases.json が完全一致する。"""
    loaded = load_cases_file(CASES_JSON_PATH)
    assert [c.case_id for c in loaded] == [
        "japanese_house",
        "medieval_tower",
        "mountain_terrain",
        "medieval_castle",
    ]
    assert loaded == REPRESENTATIVE_CASES
    assert dump_cases_document(loaded) == json.loads(CASES_JSON_PATH.read_text(encoding="utf-8"))

    for case in loaded:
        assert case.minecraft_version == DEFAULT_BENCHMARK_VERSION == "26.4.1"
        assert case.physics_policy == DEFAULT_BENCHMARK_POLICY == "vanilla_paste"
        assert case.allow_fantasy is False
        assert case.prompt.strip()
        assert case.expected_checks


def test_get_representative_case_unknown_raises() -> None:
    with pytest.raises(BlueprintError, match="未知の代表課題"):
        get_representative_case("unknown_case")


# --- 共通定量メトリクス計測器テスト -------------------------------------------


def test_measure_worldview_detects_nether_and_end_fantasy_blocks() -> None:
    volume = BlockVolume()
    volume.set(Vec3(0, 0, 0), BlockState("minecraft:stone_bricks"))
    volume.set(Vec3(1, 0, 0), BlockState("minecraft:netherrack"))
    volume.set(Vec3(2, 0, 0), BlockState("minecraft:netherrack"))
    volume.set(Vec3(3, 0, 0), BlockState("minecraft:purpur_block"))

    disallowed = measure_worldview(
        volume, version=DEFAULT_BENCHMARK_VERSION, allow_fantasy=False
    )
    assert disallowed.disallowed_block_type_count == 2
    assert disallowed.disallowed_cell_count == 3
    assert disallowed.disallowed_block_types == (
        "minecraft:netherrack",
        "minecraft:purpur_block",
    )
    assert disallowed.per_block_counts == {
        "minecraft:netherrack": 2,
        "minecraft:purpur_block": 1,
    }

    allowed = measure_worldview(volume, version=DEFAULT_BENCHMARK_VERSION, allow_fantasy=True)
    assert allowed.disallowed_block_type_count == 0
    assert allowed.disallowed_cell_count == 0


def test_measure_physics_detects_floating_carpet_and_gravity_under_vanilla_paste() -> None:
    volume = BlockVolume()
    volume.set(Vec3(0, 0, 0), BlockState("minecraft:stone_bricks"))
    # 浮遊カーペット（下が空洞）と浮遊砂（重力ブロック）
    volume.set(Vec3(0, 3, 0), BlockState("minecraft:white_carpet"))
    volume.set(Vec3(2, 3, 0), BlockState("minecraft:sand"))

    metrics, report = measure_physics(
        volume, version=DEFAULT_BENCHMARK_VERSION, policy="vanilla_paste"
    )
    assert metrics.policy == "vanilla_paste"
    assert metrics.is_valid is False
    assert metrics.violation_group_count >= 2
    assert metrics.violation_cell_count >= 2
    assert report.violation_count == metrics.violation_cell_count


def test_measure_repetition_detects_asymmetry_in_direct_volume() -> None:
    symmetric = BlockVolume()
    for y in range(3):
        symmetric.set(Vec3(0, y, 0), BlockState("minecraft:stone_bricks"))
        symmetric.set(Vec3(4, y, 0), BlockState("minecraft:stone_bricks"))

    sym_metrics = measure_repetition(symmetric, mode="span_or_x_symmetry")
    assert sym_metrics.applicable is True
    assert sym_metrics.drift_count == 0
    assert sym_metrics.symmetry_ratio == 1.0

    # 片側のみブロックを追加して反復ずれを発生させる
    symmetric.set(Vec3(1, 1, 0), BlockState("minecraft:dark_oak_log"))
    asym_metrics = measure_repetition(symmetric, mode="span_or_x_symmetry")
    assert asym_metrics.drift_count > 0
    assert asym_metrics.symmetry_mismatch_cells > 0
    assert asym_metrics.symmetry_ratio is not None and asym_metrics.symmetry_ratio < 1.0


# --- 3 経路統合テスト（v1_make / v1_direct_json / v2_mcp） --------------------


def test_three_paths_end_to_end_without_external_api() -> None:
    """v1_make / v1_direct_json / v2_mcp の 3 経路を外部 API なしで実行・計測できる。"""
    case = get_representative_case("japanese_house")

    v1_make_res = evaluate_v1_make_spec(
        case,
        _minimal_buildspec(case.minecraft_version),
        efficiency=EfficiencyMetrics(
            input_tokens=600,
            output_tokens=280,
            round_trips=1,
            error_fix_round_trips=0,
            actual_model=None,
            actual_effort=None,
            measurement_mode="mock",
        ),
    )
    assert v1_make_res.succeeded is True, v1_make_res.error
    assert v1_make_res.worldview is not None
    assert v1_make_res.physics is not None
    assert v1_make_res.size is not None and v1_make_res.size.non_air_cells > 0
    assert v1_make_res.efficiency.actual_model is None

    v1_direct_res = evaluate_v1_direct_json(
        case,
        _minimal_direct_blueprint(
            minecraft_version=case.minecraft_version,
            include_fantasy=True,
            include_floating_carpet=True,
            asymmetric=True,
        ),
        efficiency=EfficiencyMetrics(
            input_tokens=1200,
            output_tokens=3200,
            cached_input_tokens=200,
            round_trips=3,
            error_fix_round_trips=2,
            actual_model="mock-parent",
            actual_effort="medium",
            measurement_mode="mock",
        ),
    )
    assert v1_direct_res.succeeded is True, v1_direct_res.error
    assert v1_direct_res.worldview is not None
    assert v1_direct_res.worldview.disallowed_cell_count == 2
    assert v1_direct_res.physics is not None
    assert v1_direct_res.physics.violation_cell_count >= 1
    assert v1_direct_res.repetition is not None
    assert v1_direct_res.repetition.drift_count > 0

    v2_res = evaluate_v2_mcp_scene(
        case,
        _load_v2_fixture("japanese_house"),
        efficiency=EfficiencyMetrics(
            input_tokens=1100,
            output_tokens=900,
            cached_input_tokens=500,
            round_trips=2,
            error_fix_round_trips=0,
            actual_model="mock-parent",
            actual_effort="medium",
            measurement_mode="mock",
        ),
    )
    assert v2_res.succeeded is True, v2_res.error
    assert v2_res.worldview is not None and v2_res.worldview.disallowed_cell_count == 0
    assert v2_res.physics is not None and v2_res.physics.violation_cell_count == 0
    assert v2_res.repetition is not None and v2_res.repetition.drift_count == 0
    assert v2_res.size is not None and v2_res.size.size_mismatch is False


@pytest.mark.parametrize(
    "case_id",
    ["japanese_house", "medieval_tower", "mountain_terrain", "medieval_castle"],
)
def test_v2_mcp_representative_fixtures_pass_deterministic_metrics(case_id: str) -> None:
    """代表 4 例 v2 フィクスチャすべてが 26.4.1 / vanilla_paste で決定論基準を満たす。"""
    case = get_representative_case(case_id)
    res = evaluate_v2_mcp_scene(
        case,
        _load_v2_fixture(case_id),
        auto_apply_repairs=True,
    )
    assert res.succeeded is True, res.error
    assert res.worldview is not None and res.worldview.disallowed_cell_count == 0
    assert res.physics is not None and res.physics.violation_cell_count == 0
    assert res.repetition is not None and res.repetition.drift_count == 0
    assert res.size is not None and res.size.size_mismatch is False


# --- 成功基準判定とレポート生成テスト -----------------------------------------


def _make_clean_pair_results(
    *,
    direct_out_tokens: int = 4000,
    v2_out_tokens: int = 1200,
    measurement_mode: str = "measured",
) -> list[PathEvaluationResult]:
    vol = BlockVolume()
    for x in range(5):
        for z in range(5):
            vol.set(Vec3(x, 0, z), BlockState("minecraft:stone_bricks"))
    results: list[PathEvaluationResult] = []
    for case in REPRESENTATIVE_CASES:
        results.append(
            evaluate_volume(
                case,
                "v1_direct_json",
                vol,
                efficiency=EfficiencyMetrics(
                    input_tokens=1500,
                    output_tokens=direct_out_tokens,
                    round_trips=4,
                    error_fix_round_trips=2,
                    elapsed_ms=12000.0,
                    actual_model="mock-parent",
                    actual_effort="medium",
                    measurement_mode=measurement_mode,  # type: ignore[arg-type]
                ),
            )
        )
        results.append(
            evaluate_volume(
                case,
                "v2_mcp",
                vol,
                efficiency=EfficiencyMetrics(
                    input_tokens=1200,
                    output_tokens=v2_out_tokens,
                    cached_input_tokens=400,
                    round_trips=2,
                    error_fix_round_trips=0,
                    elapsed_ms=4200.0,
                    actual_model="mock-parent",
                    actual_effort="medium",
                    measurement_mode=measurement_mode,  # type: ignore[arg-type]
                ),
            )
        )
    return results


def test_acceptance_pending_when_visual_not_completed() -> None:
    """目視評価が pending の場合、他の定量基準をすべて満たしても合格扱いしない。"""
    results = _make_clean_pair_results(measurement_mode="measured")
    decision = evaluate_acceptance(REPRESENTATIVE_CASES, results)
    assert decision.overall_status == "pending"
    by_id = {c.criterion_id: c for c in decision.criteria}
    assert by_id["worldview_zero"].status == "passed"
    assert by_id["repetition_zero"].status == "passed"
    assert by_id["physics_zero"].status == "passed"
    assert by_id["size_consistent"].status == "passed"
    assert by_id["token_reduction"].status == "passed"
    assert by_id["visual_quality"].status == "pending"


def test_acceptance_passed_when_all_criteria_and_visual_met() -> None:
    """全定量基準と目視評価を満たした場合のみ overall_status == 'passed' になる。"""
    results = _make_clean_pair_results(measurement_mode="measured")
    visuals = {
        case.case_id: VisualEvaluation(
            status="v2_superior",
            vs_v1_make="v2_superior",
            vs_v1_direct_json="v2_superior",
            reviewer="human-reviewer",
            notes="造形・配色ともに優位",
        )
        for case in REPRESENTATIVE_CASES
    }
    decision = evaluate_acceptance(REPRESENTATIVE_CASES, results, visuals)
    assert decision.overall_status == "passed"
    assert all(c.status == "passed" for c in decision.criteria)
    assert decision.failed_reasons == ()
    assert decision.pending_reasons == ()


def test_acceptance_failed_on_worldview_or_token_or_visual_failure() -> None:
    """世界観不整合・トークン削減未達・目視劣位をそれぞれ未達 (failed) として検出する。"""
    results = _make_clean_pair_results(
        direct_out_tokens=2000,
        v2_out_tokens=1900,
        measurement_mode="measured",
    )
    # 1 件に世界観不整合ブロックを混入させる
    bad_vol = BlockVolume()
    bad_vol.set(Vec3(0, 0, 0), BlockState("minecraft:netherrack"))
    case0 = REPRESENTATIVE_CASES[0]
    results = [r for r in results if not (r.case_id == case0.case_id and r.path == "v2_mcp")]
    results.append(
        evaluate_volume(
            case0,
            "v2_mcp",
            bad_vol,
            efficiency=EfficiencyMetrics(
                input_tokens=1000,
                output_tokens=1900,
                measurement_mode="measured",
            ),
        )
    )
    visuals = {
        case.case_id: VisualEvaluation(
            status="v1_superior" if case.case_id == case0.case_id else "v2_superior",
            vs_v1_make="v1_superior" if case.case_id == case0.case_id else "v2_superior",
            vs_v1_direct_json="tie",
        )
        for case in REPRESENTATIVE_CASES
    }

    decision = evaluate_acceptance(REPRESENTATIVE_CASES, results, visuals)
    assert decision.overall_status == "failed"
    by_id = {c.criterion_id: c for c in decision.criteria}
    assert by_id["worldview_zero"].status == "failed"
    assert by_id["token_reduction"].status == "failed"
    assert by_id["visual_quality"].status == "failed"


def test_acceptance_distinguishes_mock_vs_measured_tokens() -> None:
    """モックトークンは既定では実測扱いせず pending に留める。"""
    results = _make_clean_pair_results(measurement_mode="mock")
    decision_default = evaluate_acceptance(REPRESENTATIVE_CASES, results)
    by_id = {c.criterion_id: c for c in decision_default.criteria}
    assert by_id["token_reduction"].status == "pending"

    decision_mock_ok = evaluate_acceptance(
        REPRESENTATIVE_CASES, results, allow_mock_efficiency=True
    )
    by_id_ok = {c.criterion_id: c for c in decision_mock_ok.criteria}
    assert by_id_ok["token_reduction"].status == "passed"


def test_json_and_markdown_report_generation(tmp_path: Path) -> None:
    """JSON と Markdown の比較評価レポートが正しく生成・保存される。"""
    results = _make_clean_pair_results(measurement_mode="measured")
    report = build_comparison_report(
        experiment_id="exp-mock-001",
        cases=REPRESENTATIVE_CASES,
        results=results,
        parent_model="mock-parent-model",
        parent_effort="medium",
        notes="API 消費なしの構造検証レポート",
    )
    json_path = write_comparison_report_json(report, tmp_path / "report.json")
    md_path = write_comparison_report_markdown(report, tmp_path / "report.md")

    loaded = json.loads(json_path.read_text(encoding="utf-8"))
    assert loaded["experimentId"] == "exp-mock-001"
    assert loaded["acceptance"]["overallStatus"] == "pending"
    assert len(loaded["cases"]) == 4

    md_text = md_path.read_text(encoding="utf-8")
    assert md_text == render_comparison_report_markdown(report)
    assert "# v2 同一親モデル比較評価レポート: exp-mock-001" in md_text
    assert "## 成功基準判定（requirements.md §4）" in md_text
    assert "## 課題別・経路別メトリクス" in md_text
    assert "## ユーザー目視評価" in md_text
    assert "japanese_house" in md_text
    assert "未確定 (pending)" in md_text


# --- API 呼出しガード・CLI ドライランテスト -----------------------------------


def test_api_call_guard_blocks_by_default_and_enforces_limit() -> None:
    """既定では外部 API 呼出しを拒否し、許可時も max_calls 上限を厳密に守る。"""
    default_guard = ApiCallGuard()
    with pytest.raises(ApiCallBlockedError):
        default_guard.check_and_consume(label="japanese_house:v2_mcp")

    with pytest.raises(BlueprintError, match="max_calls"):
        ApiCallGuard(allow_api_call=True, max_calls=0)

    limited_guard = ApiCallGuard(allow_api_call=True, max_calls=2)
    assert limited_guard.check_and_consume(label="call-1") == 1
    assert limited_guard.check_and_consume(label="call-2") == 2
    assert limited_guard.remaining_calls == 0
    with pytest.raises(ApiCallLimitError):
        limited_guard.check_and_consume(label="call-3")


def test_run_guarded_comparison_enforces_guard_before_invoker() -> None:
    """run_guarded_comparison はガード拒否時に invoker を 1 度も呼ばない。"""
    called = 0

    def _never_called(case: Any, path: Any) -> tuple[dict[str, Any], EfficiencyMetrics]:
        nonlocal called
        called += 1
        return {}, EfficiencyMetrics()

    with pytest.raises(ApiCallBlockedError):
        run_guarded_comparison(
            experiment_id="blocked-exp",
            cases=(get_representative_case("japanese_house"),),
            paths=("v1_direct_json",),
            guard=ApiCallGuard(allow_api_call=False, max_calls=0),
            invoker=_never_called,
        )
    assert called == 0

    # 上限 1 回で 2 経路を要求した場合、2 回目の前に停止し invoker は 1 回しか呼ばれない
    def _mock_invoker(case: Any, path: Any) -> tuple[dict[str, Any], EfficiencyMetrics]:
        nonlocal called
        called += 1
        payload = _minimal_direct_blueprint(minecraft_version=case.minecraft_version)
        return payload, EfficiencyMetrics(output_tokens=100, measurement_mode="mock")

    with pytest.raises(ApiCallLimitError):
        run_guarded_comparison(
            experiment_id="limited-exp",
            cases=(get_representative_case("japanese_house"),),
            paths=("v1_direct_json", "v2_mcp"),
            guard=ApiCallGuard(allow_api_call=True, max_calls=1),
            invoker=_mock_invoker,
        )
    assert called == 1


def test_cli_dry_run_writes_reports_without_api_calls(tmp_path: Path) -> None:
    """CLI の既定ドライランは外部通信なしで JSON/Markdown レポートを出力する。"""
    json_out = tmp_path / "dry.json"
    md_out = tmp_path / "dry.md"
    code = cli_main(
        [
            "--experiment-id",
            "cli-dry-run",
            "--cases",
            str(CASES_JSON_PATH),
            "--json-out",
            str(json_out),
            "--md-out",
            str(md_out),
        ]
    )
    assert code == 0
    assert json_out.is_file()
    assert md_out.is_file()
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert payload["experimentId"] == "cli-dry-run"
    assert payload["acceptance"]["overallStatus"] == "pending"
    assert payload["results"] == []


# --- Vertex AI ドライバ単体テスト（実 API 呼出し 0 回） -----------------------


def test_parse_vertex_usage_adds_thoughts_to_output_and_estimates_cost() -> None:
    """thoughtsTokenCount を出力へ合算しつつ内訳を保持し、#285 同一単価で費用算出する。"""
    payload = {
        "modelVersion": "gemini-4-neon-001",
        "usageMetadata": {
            "promptTokenCount": 176,
            "candidatesTokenCount": 7468,
            "thoughtsTokenCount": 40000,
            "cachedContentTokenCount": 0,
            "promptTokensDetails": [
                {"modality": "TEXT", "tokenCount": 176},
                {"modality": "IMAGE", "tokenCount": 258},
            ],
        },
    }
    usage = parse_vertex_usage(payload, GEMINI_4_NEON_PRICING)
    assert usage["modelVersion"] == "gemini-4-neon-001"
    assert usage["inputTokens"] == 176
    assert usage["thoughtsTokens"] == 40000
    assert usage["outputTokens"] == 47468
    assert usage["imageTokens"] == 258
    assert usage["estimatedCostUsd"] == 0.712548
    assert usage["costStatus"] == "estimated"


def test_api_call_guard_enforces_cost_limit() -> None:
    """推定費用上限に達した時点で ApiCostLimitError を送出し後続呼出しを止める。"""
    guard = ApiCallGuard(allow_api_call=True, max_calls=10, max_cost_usd=1.50)
    guard.check_and_consume(label="call-1")
    guard.record_cost(1.50)
    assert guard.remaining_cost_usd == 0.0
    with pytest.raises(ApiCostLimitError):
        guard.check_and_consume(label="call-2")


def test_vertex_client_retries_429_and_sanitizes_token() -> None:
    """HTTP 429 を指数バックオフで再試行し、エラー時にトークンを漏洩しない。"""
    calls: list[dict[str, str]] = []
    slept: list[float] = []
    secret_token = "ya29.fake-secret-token-xyz"

    def _transport(
        url: str, headers: dict[str, str], body: bytes, timeout: float
    ) -> tuple[int, bytes]:
        calls.append(headers)
        if len(calls) == 1:
            return 429, f"rate limit for {secret_token}".encode()
        resp = {
            "modelVersion": "gemini-4-neon-test",
            "candidates": [{"content": {"role": "model", "parts": [{"text": "{}"}]}}],
            "usageMetadata": {
                "promptTokenCount": 100,
                "candidatesTokenCount": 50,
                "thoughtsTokenCount": 20,
            },
        }
        return 200, json.dumps(resp).encode("utf-8")

    guard = ApiCallGuard(allow_api_call=True, max_calls=5, max_cost_usd=5.0)
    client = VertexClient(
        VertexConfig(project="vlm-connect", model="gemini-4-neon"),
        guard,
        transport=_transport,
        token_provider=lambda: secret_token,
        sleep_fn=slept.append,
    )
    payload, usage, used = client.generate_content(
        [{"role": "user", "parts": [{"text": "hello"}]}],
        label="retry-test",
    )
    assert used == 2
    assert len(slept) == 1
    assert calls[0]["Authorization"] == f"Bearer {secret_token}"
    assert calls[0]["x-goog-user-project"] == "vlm-connect"
    assert usage["outputTokens"] == 70
    assert payload["modelVersion"] == "gemini-4-neon-test"

    # 400 エラー時にトークンがサニタイズされることも確認
    def _fail_transport(
        url: str, headers: dict[str, str], body: bytes, timeout: float
    ) -> tuple[int, bytes]:
        return 400, f"bad token {secret_token}".encode()

    fail_client = VertexClient(
        VertexConfig(project="vlm-connect", model="gemini-4-neon", max_retries=0),
        guard,
        transport=_fail_transport,
        token_provider=lambda: secret_token,
        sleep_fn=slept.append,
    )
    with pytest.raises(BlueprintError) as exc_info:
        fail_client.generate_content([{"role": "user", "parts": [{"text": "x"}]}], label="fail")
    assert secret_token not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


def test_vertex_v2_mcp_function_calling_loop_and_checkpoint_resume(tmp_path: Path) -> None:
    """モック Vertex AI Function Calling で実 FastMCP ループとチェックポイント再開を検証。"""
    case = get_representative_case("japanese_house")
    fixture = _load_v2_fixture("japanese_house")
    fixture["minecraftVersion"] = case.minecraft_version

    turn_counter = 0

    def _mock_transport(
        url: str, headers: dict[str, str], body: bytes, timeout: float
    ) -> tuple[int, bytes]:
        nonlocal turn_counter
        turn_counter += 1
        req = json.loads(body.decode("utf-8"))
        # tools あり = v2_mcp Function Calling
        if "tools" in req:
            contents = req["contents"]
            if len(contents) == 1:
                resp = {
                    "modelVersion": "gemini-4-neon-mock",
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "search_blocks",
                                            "args": {
                                                "version": "26.4.1",
                                                "text": "spruce",
                                                "allowFantasy": False,
                                                "limit": 3,
                                            },
                                        }
                                    }
                                ],
                            }
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 500,
                        "candidatesTokenCount": 100,
                        "thoughtsTokenCount": 50,
                    },
                }
            elif len(contents) == 3:
                resp = {
                    "modelVersion": "gemini-4-neon-mock",
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "apply_scene",
                                            "args": {
                                                "expectedRevision": 0,
                                                "minecraftVersion": "26.4.1",
                                                "physicsPolicy": "vanilla_paste",
                                                "scene": fixture,
                                            },
                                        }
                                    }
                                ],
                            }
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 800,
                        "candidatesTokenCount": 300,
                        "thoughtsTokenCount": 100,
                    },
                }
            else:
                last_resp = contents[-1]["parts"][0]["functionResponse"]["response"]
                resp = {
                    "modelVersion": "gemini-4-neon-mock",
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "export_schematic",
                                            "args": {
                                                "buildId": last_resp["buildId"],
                                                "outputName": case.case_id,
                                                "expectedRevision": last_resp["revision"],
                                                "formats": [".schem", ".scene.json.gz"],
                                            },
                                        }
                                    }
                                ],
                            }
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 900,
                        "candidatesTokenCount": 80,
                        "thoughtsTokenCount": 20,
                    },
                }
            return 200, json.dumps(resp).encode("utf-8")

        # v1_direct_json 向け
        resp = {
            "modelVersion": "gemini-4-neon-mock",
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [
                            {
                                "text": json.dumps(
                                    _minimal_direct_blueprint(
                                        minecraft_version=case.minecraft_version
                                    )
                                )
                            }
                        ],
                    }
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 400,
                "candidatesTokenCount": 1500,
                "thoughtsTokenCount": 50,
            },
        }
        return 200, json.dumps(resp).encode("utf-8")

    # 1. 単体 run_v2_mcp_case 確認
    guard_single = ApiCallGuard(allow_api_call=True, max_calls=10, max_cost_usd=5.0)
    client_single = VertexClient(
        VertexConfig(),
        guard_single,
        transport=_mock_transport,
        token_provider=lambda: "mock-token",
        sleep_fn=lambda _: None,
    )
    res_v2, meta_v2 = run_v2_mcp_case(
        case, client_single, artifact_dir=tmp_path / "single_v2", max_turns=6
    )
    assert res_v2.succeeded is True, res_v2.error
    assert res_v2.worldview is not None and res_v2.worldview.disallowed_cell_count == 0
    assert res_v2.physics is not None and res_v2.physics.violation_cell_count == 0
    assert res_v2.efficiency.round_trips == 3
    assert res_v2.efficiency.thoughts_tokens == 170
    assert res_v2.efficiency.output_tokens == 650
    assert res_v2.efficiency.actual_model == "gemini-4-neon-mock"
    assert meta_v2["exportedByModel"] is True
    assert Path(meta_v2["schemPath"]).is_file()
    assert Path(meta_v2["scenePath"]).is_file()

    # 2. run_vertex_comparison_experiment のチェックポイント保存と再開スキップ確認
    turn_counter = 0
    preserved = tmp_path / "preserved"
    report1, _ = run_vertex_comparison_experiment(
        experiment_id="cp-test",
        preserved_dir=preserved,
        cases=(case,),
        paths=("v1_direct_json", "v2_mcp"),
        guard=ApiCallGuard(allow_api_call=True, max_calls=20, max_cost_usd=5.0),
        transport=_mock_transport,
        token_provider=lambda: "mock-token",
        sleep_fn=lambda _: None,
    )
    assert turn_counter == 4
    assert len(report1["results"]) == 2
    assert report1["acceptance"]["overallStatus"] == "pending"  # 目視は pending

    # 再開時は 0 回しか API を呼ばない
    turn_counter = 0
    report2, _ = run_vertex_comparison_experiment(
        experiment_id="cp-test",
        preserved_dir=preserved,
        cases=(case,),
        paths=("v1_direct_json", "v2_mcp"),
        guard=ApiCallGuard(allow_api_call=True, max_calls=20, max_cost_usd=5.0),
        transport=_mock_transport,
        token_provider=lambda: "mock-token",
        sleep_fn=lambda _: None,
    )
    assert turn_counter == 0
    assert len(report2["results"]) == 2
