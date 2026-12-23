import copy
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "evaluation/records/usage-example.json"

spec = importlib.util.spec_from_file_location(
    "mcblueprint_aggregate_usage", ROOT / "scripts" / "aggregate_usage.py"
)
assert spec is not None and spec.loader is not None
usage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(usage)
aggregate, main = usage.aggregate, usage.main


def read_example() -> dict:
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


def find_group(result: dict, mode: str = "single-use") -> dict:
    return next(group for group in result["groups"] if group["productionMode"] == mode)


def test_usage_keeps_failures_in_primary_rate_and_does_not_add_token_breakdowns() -> None:
    result = aggregate(read_example())
    group = find_group(result)

    assert group["attemptCount"] == 2
    assert group["correctionCount"] == 1
    assert group["acceptedArtifactCount"] == 1
    assert group["metrics"]["inputTokens"]["estimated"]["total"] == 1800
    assert group["metrics"]["imageTokens"]["estimated"]["total"] == 200
    assert (
        group["perAcceptedArtifact"]["inputTokens"]["estimatedKnownSubtotalPerAcceptedArtifact"]
        == 1800
    )
    assert group["metrics"]["providerTotalTokens"]["notCollectedCount"] == 2
    assert group["metrics"]["inputTokens"]["notCollectedCount"] == 0
    assert group["acceptedArtifactsOnly"]["attemptIds"] == ["house-try-1", "house-try-2"]


def test_no_accepted_artifact_has_no_per_artifact_rate() -> None:
    record = read_example()
    for row in record["attempts"]:
        row["qualityOutcome"] = "unknown"
    group = find_group(aggregate(record))

    assert group["acceptedArtifactCount"] == 0
    assert group["perAcceptedArtifact"]["inputTokens"]["status"] == "no-accepted-artifacts"
    assert group["perAcceptedArtifact"]["inputTokens"]["measuredKnownSubtotal"]["total"] is None
    assert group["perAcceptedArtifact"]["inputTokens"]["estimatedKnownSubtotal"]["total"] == 1800


def test_missing_measurements_make_normalized_value_partial_not_zero() -> None:
    record = read_example()
    group = find_group(aggregate(record))
    rate = group["perAcceptedArtifact"]["providerTotalTokens"]

    assert rate["status"] == "partial"
    assert rate["measuredKnownSubtotalPerAcceptedArtifact"] is None
    assert rate["notCollectedCount"] == 2


def test_modes_keep_library_preparation_cost_separate() -> None:
    record = read_example()
    library = copy.deepcopy(record["attempts"][0])
    library.update(
        attemptId="library-setup",
        comparisonGroupId="house-comparison",
        artifactId=None,
        result="success",
        correctsAttemptId=None,
        productionMode="library-preparation",
        qualityOutcome="unknown",
    )
    record["attempts"].append(library)
    reused = copy.deepcopy(record["attempts"][1])
    reused.update(
        attemptId="reused-house",
        comparisonGroupId="house-reuse-comparison",
        artifactId="reused-final",
        correctsAttemptId=None,
        productionMode="reused-production",
    )
    record["attempts"].append(reused)
    result = aggregate(record)

    assert {group["productionMode"] for group in result["groups"]} == {
        "single-use",
        "reused-production",
        "library-preparation",
    }
    assert find_group(result, "library-preparation")["acceptedArtifactCount"] == 0
    assert find_group(result, "reused-production")["acceptedArtifacts"] == ["reused-final"]


def test_cost_currency_and_estimate_are_not_collapsed() -> None:
    group = find_group(aggregate(read_example()))
    cost = group["metrics"]["cost"]["byCurrency"]["USD"]

    assert cost["estimated"] == {"total": 0.035, "count": 2}
    assert group["metrics"]["elapsedSeconds"]["measured"]["total"] == 105


def test_unknown_cost_currency_marks_the_whole_group_incomplete() -> None:
    record = read_example()
    missing = copy.deepcopy(record["attempts"][0])
    missing.update(
        attemptId="unpriced-attempt",
        artifactId=None,
        artifactRef=None,
        result="interrupted",
        correctsAttemptId=None,
        qualityOutcome="unknown",
        qualityEvidence="中断し、費用を取得できなかった",
    )
    missing["metrics"]["cost"].update(
        value=None,
        unit="currency",
        currency=None,
        status="not-collected",
        reason="費用と通貨を取得できなかった",
    )
    record["attempts"].append(missing)
    cost = find_group(aggregate(record))["metrics"]["cost"]
    rate = find_group(aggregate(record))["perAcceptedArtifact"]["cost"]

    assert cost["byCurrency"]["USD"]["complete"] is True
    assert cost["unknownCurrency"]["notCollectedCount"] == 1
    assert cost["notCollectedCount"] == 1
    assert cost["complete"] is False
    assert rate["status"] == "partial"
    assert rate["notCollectedCount"] == 1


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            lambda row: row["metrics"]["inputTokens"].update(
                value=0, status="not-collected", reason="未取得"
            ),
            "未取得/対象外",
        ),
        (lambda row: row["metrics"]["imageTokens"].update(includedIn="outputTokens"), "includedIn"),
        (lambda row: row.update(correctsAttemptId="missing"), "記録内にありません"),
        (
            lambda row: row["metrics"]["cost"].update(currency=None, unit="currency"),
            "currency",
        ),
        (
            lambda row: row["metrics"]["cost"].update(currency=["USD"], unit=["USD"]),
            "currency",
        ),
        (lambda row: row["metrics"]["inputTokens"].update(unit="character"), "unit"),
        (lambda row: row.update(artifactRef=None), "artifactRefが必要です"),
    ],
)
def test_invalid_usage_record_is_rejected(change, message: str) -> None:
    record = read_example()
    change(record["attempts"][0])

    with pytest.raises(ValueError, match=message):
        aggregate(record)


def test_identical_input_produces_identical_aggregate() -> None:
    record = read_example()

    assert aggregate(record) == aggregate(copy.deepcopy(record))


def test_cli_returns_2_for_non_string_cost_currency(tmp_path, monkeypatch, capsys) -> None:
    record = read_example()
    record["attempts"][0]["metrics"]["cost"].update(currency=["USD"], unit=["USD"])
    path = tmp_path / "invalid-usage.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["aggregate_usage.py", str(path)])

    assert main() == 2
    assert "metrics.cost.currency" in capsys.readouterr().err


def _make_measured_attempt(
    *,
    attempt_id: str,
    group_id: str,
    task_id: str,
    artifact_id: str | None,
    model: str,
    effort: str,
    quality_outcome: str,
    input_tokens: int,
    output_tokens: int,
    recorded_at: str = "2026-12-23T00:00:00Z",
    nfr2b: dict | None = None,
) -> dict:
    row = {
        "attemptId": attempt_id,
        "comparisonGroupId": group_id,
        "taskId": task_id,
        "artifactId": artifact_id,
        "model": model,
        "effort": effort,
        "result": "success" if artifact_id else "failure",
        "correctsAttemptId": None,
        "productionMode": "single-use",
        "qualityOutcome": quality_outcome,
        "qualityEvidence": "テスト用証跡",
        "recordedAt": recorded_at,
        "source": {"kind": "api:openai", "reference": "test"},
        "artifactRef": {"kind": "file", "reference": f"out/{artifact_id}.schem"}
        if artifact_id
        else None,
        "metrics": {
            "inputTokens": {"value": input_tokens, "unit": "token", "status": "measured"},
            "outputTokens": {"value": output_tokens, "unit": "token", "status": "measured"},
            "providerTotalTokens": {
                "value": input_tokens + output_tokens,
                "unit": "token",
                "status": "measured",
            },
            "imageTokens": {
                "value": 0,
                "unit": "token",
                "status": "measured",
                "includedIn": "inputTokens",
            },
            "cachedInputTokens": {
                "value": 0,
                "unit": "token",
                "status": "measured",
                "includedIn": "inputTokens",
            },
            "cost": {"value": 0.01, "unit": "USD", "currency": "USD", "status": "measured"},
            "elapsedSeconds": {"value": 10.0, "unit": "second", "status": "measured"},
            "calls": {"value": 1, "unit": "call", "status": "measured"},
            "humanEdits": {
                "value": None,
                "unit": "edit",
                "status": "not-applicable",
                "reason": "自動実験",
            },
        },
    }
    if nfr2b is not None:
        row["nfr2b"] = nfr2b
    return row


def test_nfr4_nfr2b_nfr5_pass_when_measured_criteria_met() -> None:
    record = {
        "schemaVersion": 1,
        "recordType": "usage",
        "attempts": [
            _make_measured_attempt(
                attempt_id="base-1",
                group_id="baseline-blueprint",
                task_id="single-house",
                artifact_id="art-base-1",
                model="model-large",
                effort="medium",
                quality_outcome="accepted",
                input_tokens=8000,
                output_tokens=2000,
                nfr2b={
                    "llmSeconds": 15.0,
                    "generationSeconds": 3.0,
                    "assetSeconds": 1.0,
                    "firstDisplaySeconds": 1.0,
                    "assetCacheHit": True,
                    "chromiumVersion": "134.0.0.0",
                    "webglRenderer": "SwiftShader",
                },
            ),
            _make_measured_attempt(
                attempt_id="spec-1",
                group_id="buildspec",
                task_id="single-house",
                artifact_id="art-spec-1",
                model="model-large",
                effort="medium",
                quality_outcome="accepted",
                input_tokens=3000,
                output_tokens=1000,
                nfr2b={
                    "llmSeconds": 5.0,
                    "generationSeconds": 2.0,
                    "assetSeconds": 1.0,
                    "firstDisplaySeconds": 1.0,
                    "assetCacheHit": True,
                    "chromiumVersion": "134.0.0.0",
                    "webglRenderer": "SwiftShader",
                },
            ),
            _make_measured_attempt(
                attempt_id="small-1",
                group_id="small-model-buildspec",
                task_id="single-house",
                artifact_id="art-small-1",
                model="model-small",
                effort="low",
                quality_outcome="accepted",
                input_tokens=2500,
                output_tokens=800,
            ),
        ],
    }

    result = aggregate(record)
    nfr = result["nfr"]

    # NFR4: 10000 -> 4000 (60%削減 >= 50%)
    assert nfr["nfr4"]["status"] == "pass"
    assert nfr["nfr4"]["passed"] is True
    assert nfr["nfr4"]["comparisons"][0]["reductionRatio"] == pytest.approx(0.6)

    # NFR2b: 20.0s -> 9.0s (45% <= 50%)
    assert nfr["nfr2b"]["status"] == "pass"
    assert nfr["nfr2b"]["passed"] is True
    assert nfr["nfr2b"]["comparisons"][0]["totalTimeRatio"] == pytest.approx(0.45)
    assert nfr["nfr2b"]["comparisons"][0]["buildspec"]["webglRenderer"] == "SwiftShader"

    # NFR5: 小型モデル群で課題達成
    assert nfr["nfr5"]["status"] == "pass"
    assert nfr["nfr5"]["passed"] is True
    assert nfr["nfr5"]["acceptedArtifactCount"] == 1
    assert nfr["nfr5"]["tasks"][0]["achieved"] is True


def test_nfr_never_passes_with_unknown_or_estimated_or_missing_timings() -> None:
    record = {
        "schemaVersion": 1,
        "recordType": "usage",
        "attempts": [
            _make_measured_attempt(
                attempt_id="base-1",
                group_id="baseline-blueprint",
                task_id="single-house",
                artifact_id="art-base-1",
                model="model-large",
                effort="medium",
                quality_outcome="accepted",
                input_tokens=8000,
                output_tokens=2000,
            ),
            _make_measured_attempt(
                attempt_id="spec-1",
                group_id="buildspec",
                task_id="single-house",
                artifact_id="art-spec-1",
                model="model-large",
                effort="medium",
                quality_outcome="unknown",
                input_tokens=1000,
                output_tokens=500,
            ),
            _make_measured_attempt(
                attempt_id="small-1",
                group_id="small-model-buildspec",
                task_id="single-house",
                artifact_id="art-small-1",
                model="model-small",
                effort="low",
                quality_outcome="unknown",
                input_tokens=1000,
                output_tokens=500,
            ),
        ],
    }
    # 推定トークンのみの場合も合格不可にする検証
    record["attempts"][0]["metrics"]["inputTokens"]["status"] = "estimated"

    result = aggregate(record)
    assert result["nfr"]["nfr4"]["status"] == "insufficient-data"
    assert result["nfr"]["nfr4"]["passed"] is False
    assert result["nfr"]["nfr2b"]["status"] == "insufficient-data"
    assert result["nfr"]["nfr2b"]["passed"] is False
    assert result["nfr"]["nfr5"]["status"] == "insufficient-data"
    assert result["nfr"]["nfr5"]["passed"] is False


def test_cli_supports_external_timings_file_and_keeps_legacy_args(
    tmp_path, monkeypatch, capsys
) -> None:
    record = {
        "schemaVersion": 1,
        "recordType": "usage",
        "attempts": [
            _make_measured_attempt(
                attempt_id="base-1",
                group_id="baseline-blueprint",
                task_id="single-house",
                artifact_id="art-base-1",
                model="model-large",
                effort="medium",
                quality_outcome="accepted",
                input_tokens=6000,
                output_tokens=2000,
            ),
            _make_measured_attempt(
                attempt_id="spec-1",
                group_id="buildspec",
                task_id="single-house",
                artifact_id="art-spec-1",
                model="model-large",
                effort="medium",
                quality_outcome="accepted",
                input_tokens=4000,
                output_tokens=2000,
            ),
        ],
    }
    timings = {
        "schemaVersion": 1,
        "recordType": "nfr2b-timings",
        "experimentId": "exp-cli",
        "records": [
            {
                "attemptId": "base-1",
                "llmSeconds": 10.0,
                "generationSeconds": 4.0,
                "assetSeconds": 2.0,
                "firstDisplaySeconds": 4.0,
                "assetCacheHit": False,
                "chromiumVersion": "134.0.0.0",
                "webglRenderer": "SwiftShader",
            },
            {
                "attemptId": "spec-1",
                "llmSeconds": 8.0,
                "generationSeconds": 3.0,
                "assetSeconds": 2.0,
                "firstDisplaySeconds": 2.0,
                "assetCacheHit": True,
                "chromiumVersion": "134.0.0.0",
                "webglRenderer": "SwiftShader",
            },
        ],
    }
    usage_path = tmp_path / "usage.json"
    timings_path = tmp_path / "timings.json"
    usage_path.write_text(json.dumps(record), encoding="utf-8")
    timings_path.write_text(json.dumps(timings), encoding="utf-8")

    monkeypatch.setattr(
        sys, "argv", ["aggregate_usage.py", str(usage_path), "--timings", str(timings_path)]
    )
    assert main() == 0
    out = json.loads(capsys.readouterr().out)
    # NFR4: 8000 -> 6000 (25%削減 < 50% => fail)
    assert out["nfr"]["nfr4"]["status"] == "fail"
    assert out["nfr"]["nfr4"]["passed"] is False
    # NFR2b: 20s -> 15s (75% > 50% => fail)
    assert out["nfr"]["nfr2b"]["status"] == "fail"
    assert out["nfr"]["nfr2b"]["passed"] is False
