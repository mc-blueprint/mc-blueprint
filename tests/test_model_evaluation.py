"""モデル性能実験ハーネス（scripts/run_model_evaluation.py）の単体テスト。実APIは一切呼ばない。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
FINAL_CASES = ROOT / "evaluation/cases/final-evaluation.json"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


harness = _load_module("mcblueprint_run_model_evaluation", ROOT / "scripts/run_model_evaluation.py")
usage = _load_module("mcblueprint_aggregate_usage_for_eval", ROOT / "scripts/aggregate_usage.py")


def _sample_manifest(
    *,
    max_turns: int = 3,
    max_total_calls: int = 20,
    max_total_cost: float = 10.0,
) -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "experimentId": "exp-test-001",
        "productionMode": "single-use",
        "maxTurns": max_turns,
        "maxTotalCalls": max_total_calls,
        "maxTotalCost": max_total_cost,
        "currency": "USD",
        "groups": [
            {
                "comparisonGroupId": "baseline-blueprint",
                "kind": "baseline-blueprint",
                "provider": "openai",
                "endpoint": "https://mock.local/v1/responses",
                "apiKeyEnv": "TEST_OPENAI_KEY",
                "model": "model-large",
                "effort": "medium",
                "pricing": {
                    "inputPerMillion": 2.0,
                    "outputPerMillion": 8.0,
                    "cachedInputPerMillion": 0.5,
                },
            },
            {
                "comparisonGroupId": "buildspec",
                "kind": "buildspec",
                "provider": "openai-chat",
                "endpoint": "https://mock.local/v1/chat/completions",
                "apiKeyEnv": "TEST_OPENAI_KEY",
                "model": "model-large",
                "effort": "medium",
                "pricing": {"inputPerMillion": 2.0, "outputPerMillion": 8.0},
            },
            {
                "comparisonGroupId": "small-model-buildspec",
                "kind": "small-model-buildspec",
                "provider": "gemini",
                "endpoint": "https://mock.local/v1beta/models/small:generateContent",
                "apiKeyEnv": "TEST_GEMINI_KEY",
                "model": "model-small",
                "effort": "low",
                "pricing": {"inputPerMillion": 0.2, "outputPerMillion": 0.8},
            },
        ],
        "tasks": [
            {"caseId": "single-house", "scale": "tiny", "seed": 42},
        ],
        "assetOptions": {"download": "false"},
        "viewer": {"gpu": "swiftshader", "preset": "vanilla"},
    }


def _mock_tool_runner(
    group_kind: str, input_path: Path, output_dir: Path, minecraft_version: str, seed: int
) -> dict[str, Any]:
    out_file = output_dir / f"{input_path.stem}.schem"
    out_file.write_bytes(b"mock-schem-data")
    return {
        "ok": True,
        "generationSeconds": 1.25 if group_kind == "baseline-blueprint" else 0.45,
        "artifactPath": out_file,
        "viewerSourcePath": input_path,
        "error": None,
    }


def _mock_asset_preparer_factory(cache_hit: bool, seconds: float):
    def _prepare(minecraft_version: str, asset_options: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "assetSeconds": seconds,
            "cacheHit": cache_hit,
            "assetsDir": Path("mock-assets") / minecraft_version,
            "reason": None,
        }

    return _prepare


def _mock_display_measurer(
    source_path: Path, assets_dir: Path, viewer_options: dict[str, Any]
) -> dict[str, Any]:
    return {
        "ok": True,
        "firstDisplaySeconds": 0.85,
        "chromiumVersion": "134.0.0.0",
        "webglRenderer": "ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device))",
        "reason": None,
    }


def test_three_groups_run_records_usage_and_4_stage_timings(tmp_path: Path) -> None:
    calls: list[str] = []

    def transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
        calls.append(url)
        if "responses" in url:
            assert headers["Authorization"] == "Bearer sk-secret-openai-999"
            payload = {
                "output_text": json.dumps(
                    {"formatVersion": 1, "minecraftVersion": "1.21.11", "operations": []}
                ),
                "usage": {
                    "input_tokens": 4000,
                    "output_tokens": 2000,
                    "total_tokens": 6000,
                    "input_tokens_details": {"cached_tokens": 500, "image_tokens": 0},
                },
            }
        elif "chat/completions" in url:
            assert headers["Authorization"] == "Bearer sk-secret-openai-999"
            payload = {
                "choices": [
                    {
                        "message": {
                            "content": "```json\n"
                            + json.dumps({"formatVersion": 1, "archetype": "house"})
                            + "\n```"
                        }
                    }
                ],
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 500,
                    "total_tokens": 1500,
                    "prompt_tokens_details": {"cached_tokens": 100, "image_tokens": 0},
                },
            }
        else:
            assert headers["x-goog-api-key"] == "gm-secret-gemini-888"
            payload = {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": json.dumps({"formatVersion": 1, "archetype": "house"})}
                            ]
                        }
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 900,
                    "candidatesTokenCount": 400,
                    "totalTokenCount": 1300,
                    "cachedContentTokenCount": 50,
                    "promptTokensDetails": [{"modality": "IMAGE", "tokenCount": 0}],
                },
            }
        return 200, json.dumps(payload).encode("utf-8")

    output_path = tmp_path / "usage.json"
    timing_path = tmp_path / "usage.timings.json"
    summary = harness.run_evaluation(
        manifest=_sample_manifest(),
        cases_path=FINAL_CASES,
        output_path=output_path,
        timing_output_path=timing_path,
        artifacts_dir=tmp_path / "artifacts",
        transport=transport,
        tool_runner=_mock_tool_runner,
        asset_preparer=_mock_asset_preparer_factory(cache_hit=True, seconds=0.12),
        display_measurer=_mock_display_measurer,
        env={
            "TEST_OPENAI_KEY": "sk-secret-openai-999",
            "TEST_GEMINI_KEY": "gm-secret-gemini-888",
        },
    )

    assert len(calls) == 3
    assert summary["executedAttempts"] == 3
    assert summary["stoppedEarly"] is False

    usage_doc = json.loads(output_path.read_text(encoding="utf-8"))
    timing_doc = json.loads(timing_path.read_text(encoding="utf-8"))
    assert len(usage_doc["attempts"]) == 3
    assert len(timing_doc["records"]) == 3

    # 機械成功でも自動で accepted にしない
    for row in usage_doc["attempts"]:
        assert row["result"] == "success"
        assert row["qualityOutcome"] == "unknown"
        assert row["metrics"]["inputTokens"]["status"] == "measured"
        assert row["metrics"]["outputTokens"]["status"] == "measured"
        assert row["metrics"]["cachedInputTokens"]["includedIn"] == "inputTokens"
        assert row["metrics"]["imageTokens"]["includedIn"] == "inputTokens"

    # 4区間時間とレンダラー名・キャッシュ有無の記録を確認
    for rec in timing_doc["records"]:
        assert rec["llmSeconds"] >= 0
        assert rec["generationSeconds"] > 0
        assert rec["assetSeconds"] == 0.12
        assert rec["assetCacheHit"] is True
        assert rec["firstDisplaySeconds"] == 0.85
        assert rec["chromiumVersion"] == "134.0.0.0"
        assert "SwiftShader" in rec["webglRenderer"]
        assert rec["totalSeconds"] == pytest.approx(
            rec["llmSeconds"] + rec["generationSeconds"] + 0.12 + 0.85, abs=1e-5
        )

    # aggregate_usage.py のスキーマ検証を通過し、unknown状態ではNFR合格にならないこと
    agg = usage.aggregate(usage_doc, timings=timing_doc)
    assert agg["attemptCount"] == 3
    assert agg["nfr"]["nfr4"]["passed"] is False
    assert agg["nfr"]["nfr2b"]["passed"] is False
    assert agg["nfr"]["nfr5"]["passed"] is False

    # APIキーがどの出力ファイルにも含まれていないこと
    raw_usage = output_path.read_text(encoding="utf-8")
    raw_timing = timing_path.read_text(encoding="utf-8")
    assert "sk-secret-openai-999" not in raw_usage
    assert "gm-secret-gemini-888" not in raw_usage
    assert "sk-secret-openai-999" not in raw_timing
    assert "gm-secret-gemini-888" not in raw_timing


def test_call_limit_and_cost_limit_stop_immediately(tmp_path: Path) -> None:
    def transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
        return 200, json.dumps(
            {
                "output_text": json.dumps({"formatVersion": 1, "operations": []}),
                "usage": {
                    "input_tokens": 1000,
                    "output_tokens": 1000,
                    "total_tokens": 2000,
                    "cost": 0.6,
                },
            }
        ).encode("utf-8")

    # 呼出し上限=1 で即停止
    out_calls = tmp_path / "calls.json"
    res_calls = harness.run_evaluation(
        manifest=_sample_manifest(max_total_calls=1, max_total_cost=100.0),
        cases_path=FINAL_CASES,
        output_path=out_calls,
        transport=transport,
        tool_runner=_mock_tool_runner,
        asset_preparer=_mock_asset_preparer_factory(False, 0.5),
        display_measurer=_mock_display_measurer,
        env={"TEST_OPENAI_KEY": "k1", "TEST_GEMINI_KEY": "k2"},
    )
    assert res_calls["executedAttempts"] == 1
    assert res_calls["stoppedEarly"] is True
    assert "総呼出し上限" in res_calls["stopReason"]

    # 費用上限=0.5 で1回目終了直後に即停止（累計0.6 >= 0.5）
    out_cost = tmp_path / "cost.json"
    res_cost = harness.run_evaluation(
        manifest=_sample_manifest(max_total_calls=10, max_total_cost=0.5),
        cases_path=FINAL_CASES,
        output_path=out_cost,
        transport=transport,
        tool_runner=_mock_tool_runner,
        asset_preparer=_mock_asset_preparer_factory(False, 0.5),
        display_measurer=_mock_display_measurer,
        env={"TEST_OPENAI_KEY": "k1", "TEST_GEMINI_KEY": "k2"},
    )
    assert res_cost["executedAttempts"] == 1
    assert res_cost["stoppedEarly"] is True
    assert "費用上限" in res_cost["stopReason"]


def test_api_key_is_redacted_on_http_error_and_exception(tmp_path: Path) -> None:
    secret = "sk-super-sensitive-key-12345"
    state = {"count": 0}

    def transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
        state["count"] += 1
        if state["count"] == 1:
            return 401, f"invalid api key: {secret}".encode()
        raise RuntimeError(f"connection failed with key {secret}")

    manifest = _sample_manifest(max_turns=2, max_total_calls=2, max_total_cost=5.0)
    manifest["groups"] = [manifest["groups"][0]]
    output_path = tmp_path / "leak-check.json"
    timing_path = tmp_path / "leak-check.timings.json"

    harness.run_evaluation(
        manifest=manifest,
        cases_path=FINAL_CASES,
        output_path=output_path,
        timing_output_path=timing_path,
        transport=transport,
        tool_runner=_mock_tool_runner,
        asset_preparer=_mock_asset_preparer_factory(False, 0.5),
        display_measurer=_mock_display_measurer,
        env={"TEST_OPENAI_KEY": secret},
    )

    raw = output_path.read_text(encoding="utf-8") + timing_path.read_text(encoding="utf-8")
    assert secret not in raw
    assert "[REDACTED]" in raw


def test_resume_from_interrupted_turn_and_skip_completed(tmp_path: Path) -> None:
    attempts_seen: list[int] = []

    def transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
        attempts_seen.append(1)
        return 200, json.dumps(
            {
                "output_text": json.dumps({"formatVersion": 1, "operations": []}),
                "usage": {"input_tokens": 500, "output_tokens": 200, "total_tokens": 700},
            }
        ).encode("utf-8")

    # 1ターン目は検証失敗、2ターン目で成功するツールランナー
    tool_calls = {"n": 0}

    def flaky_tool_runner(group_kind, input_path, output_dir, mc_ver, seed):
        tool_calls["n"] += 1
        if tool_calls["n"] == 1:
            return {
                "ok": False,
                "generationSeconds": 0.3,
                "artifactPath": None,
                "error": "E201 flat_ratio超過",
            }
        return _mock_tool_runner(group_kind, input_path, output_dir, mc_ver, seed)

    manifest = _sample_manifest(max_turns=3, max_total_calls=1, max_total_cost=10.0)
    manifest["groups"] = [manifest["groups"][0]]
    output_path = tmp_path / "resume.json"
    timing_path = tmp_path / "resume.timings.json"

    # 1回目: max_total_calls=1 のためターン1失敗後に停止
    first = harness.run_evaluation(
        manifest=manifest,
        cases_path=FINAL_CASES,
        output_path=output_path,
        timing_output_path=timing_path,
        transport=transport,
        tool_runner=flaky_tool_runner,
        asset_preparer=_mock_asset_preparer_factory(False, 0.2),
        display_measurer=_mock_display_measurer,
        env={"TEST_OPENAI_KEY": "k1"},
    )
    assert first["executedAttempts"] == 1
    assert first["stoppedEarly"] is True

    # 2回目: 上限を引き上げて再開するとターン2から再開して成功
    manifest["maxTotalCalls"] = 5
    second = harness.run_evaluation(
        manifest=manifest,
        cases_path=FINAL_CASES,
        output_path=output_path,
        timing_output_path=timing_path,
        transport=transport,
        tool_runner=flaky_tool_runner,
        asset_preparer=_mock_asset_preparer_factory(True, 0.05),
        display_measurer=_mock_display_measurer,
        env={"TEST_OPENAI_KEY": "k1"},
    )
    assert second["executedAttempts"] == 1
    assert second["stoppedEarly"] is False

    doc = json.loads(output_path.read_text(encoding="utf-8"))
    assert len(doc["attempts"]) == 2
    assert doc["attempts"][0]["attemptId"].endswith("::t1")
    assert doc["attempts"][0]["result"] == "failure"
    assert doc["attempts"][1]["attemptId"].endswith("::t2")
    assert doc["attempts"][1]["correctsAttemptId"] == doc["attempts"][0]["attemptId"]
    assert doc["attempts"][1]["result"] == "success"

    # 3回目: 完了済みなのでスキップされ新規呼出しは0件
    third = harness.run_evaluation(
        manifest=manifest,
        cases_path=FINAL_CASES,
        output_path=output_path,
        timing_output_path=timing_path,
        transport=transport,
        tool_runner=flaky_tool_runner,
        asset_preparer=_mock_asset_preparer_factory(True, 0.05),
        display_measurer=_mock_display_measurer,
        env={"TEST_OPENAI_KEY": "k1"},
    )
    assert third["executedAttempts"] == 0
    assert third["skippedTasks"] == 1


def test_set_quality_updates_outcome_and_rejects_invalid_acceptance(tmp_path: Path) -> None:
    def transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
        return 200, json.dumps(
            {
                "output_text": json.dumps({"formatVersion": 1, "operations": []}),
                "usage": {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150},
            }
        ).encode("utf-8")

    manifest = _sample_manifest(max_turns=1, max_total_calls=5, max_total_cost=5.0)
    manifest["groups"] = [manifest["groups"][0]]
    output_path = tmp_path / "quality.json"

    harness.run_evaluation(
        manifest=manifest,
        cases_path=FINAL_CASES,
        output_path=output_path,
        transport=transport,
        tool_runner=_mock_tool_runner,
        asset_preparer=_mock_asset_preparer_factory(True, 0.1),
        display_measurer=_mock_display_measurer,
        env={"TEST_OPENAI_KEY": "k1"},
    )
    aid = "baseline-blueprint::single-house::tiny::s42::t1"

    updated = harness.update_quality_outcome(
        record_path=output_path,
        attempt_id=aid,
        outcome="accepted",
        evidence="3視点静止画で屋根・入口・床を目視確認し受理",
        reviewer="user-01",
    )
    assert updated["qualityOutcome"] == "accepted"
    assert "[reviewer=user-01]" in updated["qualityEvidence"]
    assert updated["qualityReviewedAt"].endswith("Z")

    # 失敗試行を accepted にしようとすると拒否されること
    doc = json.loads(output_path.read_text(encoding="utf-8"))
    doc["attempts"][0]["result"] = "failure"
    output_path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValueError, match="result=success"):
        harness.update_quality_outcome(
            record_path=output_path,
            attempt_id=aid,
            outcome="accepted",
            evidence="誤って受理",
        )
