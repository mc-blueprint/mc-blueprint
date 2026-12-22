"""使用量記録を検証し、比較グループごとの集計を出力する。"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

METRICS = (
    "inputTokens",
    "outputTokens",
    "providerTotalTokens",
    "imageTokens",
    "cachedInputTokens",
    "cost",
    "elapsedSeconds",
    "calls",
    "humanEdits",
)
STATUSES = {"measured", "estimated", "not-collected", "not-applicable"}
UNITS = {
    "inputTokens": "token",
    "outputTokens": "token",
    "providerTotalTokens": "token",
    "imageTokens": "token",
    "cachedInputTokens": "token",
    "elapsedSeconds": "second",
    "calls": "call",
    "humanEdits": "edit",
}
INTEGER_METRICS = {
    "inputTokens",
    "outputTokens",
    "providerTotalTokens",
    "imageTokens",
    "cachedInputTokens",
    "calls",
    "humanEdits",
}


def _validate(document: Any) -> list[dict[str, Any]]:
    if (
        not isinstance(document, dict)
        or document.get("schemaVersion") != 1
        or document.get("recordType") != "usage"
    ):
        raise ValueError("schemaVersion=1、recordType=usage のオブジェクトが必要です")
    attempts = document.get("attempts")
    if not isinstance(attempts, list):
        raise ValueError("attempts は配列である必要があります")
    known_ids = {
        row["attemptId"]
        for row in attempts
        if isinstance(row, dict) and isinstance(row.get("attemptId"), str)
    }
    ids: set[str] = set()
    for index, row in enumerate(attempts):
        prefix = f"attempts[{index}]"
        if not isinstance(row, dict):
            raise ValueError(f"{prefix} はオブジェクトである必要があります")
        required = (
            "attemptId",
            "comparisonGroupId",
            "taskId",
            "artifactId",
            "model",
            "effort",
            "result",
            "correctsAttemptId",
            "productionMode",
            "qualityOutcome",
            "qualityEvidence",
            "recordedAt",
            "source",
            "artifactRef",
            "metrics",
        )
        for key in required:
            if key not in row:
                raise ValueError(f"{prefix}.{key} がありません")
        attempt_id = row["attemptId"]
        if not isinstance(attempt_id, str) or not attempt_id or attempt_id in ids:
            raise ValueError(f"{prefix}.attemptId は重複しない文字列が必要です")
        ids.add(attempt_id)
        if not isinstance(row["comparisonGroupId"], str) or not row["comparisonGroupId"]:
            raise ValueError(f"{prefix}.comparisonGroupId が必要です")
        for key in ("taskId", "model", "effort"):
            if not isinstance(row[key], str) or not row[key]:
                raise ValueError(f"{prefix}.{key} は空でない文字列が必要です")
        if not isinstance(row["result"], str) or row["result"] not in {
            "success",
            "failure",
            "interrupted",
        }:
            raise ValueError(f"{prefix}.result が不正です")
        if not isinstance(row["qualityOutcome"], str) or row["qualityOutcome"] not in {
            "accepted",
            "rejected",
            "unknown",
        }:
            raise ValueError(f"{prefix}.qualityOutcome が不正です")
        if not isinstance(row["qualityEvidence"], str) or not row["qualityEvidence"]:
            raise ValueError(f"{prefix}.qualityEvidence が必要です")
        if not isinstance(row["productionMode"], str) or row["productionMode"] not in {
            "single-use",
            "reused-production",
            "library-preparation",
        }:
            raise ValueError(f"{prefix}.productionMode が不正です")
        if row["artifactId"] is not None and (
            not isinstance(row["artifactId"], str) or not row["artifactId"]
        ):
            raise ValueError(f"{prefix}.artifactId は文字列またはnullが必要です")
        if row["artifactId"] is None and row["qualityOutcome"] == "accepted":
            raise ValueError(f"{prefix}: acceptedにはartifactIdが必要です")
        correction = row["correctsAttemptId"]
        if correction is not None and (
            not isinstance(correction, str) or correction not in known_ids
        ):
            raise ValueError(f"{prefix}.correctsAttemptId が記録内にありません")
        if correction == attempt_id:
            raise ValueError(f"{prefix}.correctsAttemptId が自身を参照しています")
        if (
            not isinstance(row["source"], dict)
            or not row["source"].get("kind")
            or not row["source"].get("reference")
        ):
            raise ValueError(f"{prefix}.source.kind/reference が必要です")
        artifact_ref = row["artifactRef"]
        if artifact_ref is not None and (
            not isinstance(artifact_ref, dict)
            or not artifact_ref.get("kind")
            or not artifact_ref.get("reference")
        ):
            raise ValueError(f"{prefix}.artifactRef は kind/reference またはnullが必要です")
        if row["artifactId"] is not None and artifact_ref is None:
            raise ValueError(f"{prefix}.artifactId にはartifactRefが必要です")
        try:
            timestamp = datetime.fromisoformat(row["recordedAt"].replace("Z", "+00:00"))
        except (AttributeError, TypeError, ValueError) as error:
            raise ValueError(f"{prefix}.recordedAt はタイムゾーン付きISO 8601が必要です") from error
        if timestamp.utcoffset() is None:
            raise ValueError(f"{prefix}.recordedAt はタイムゾーン付きISO 8601が必要です")
        metrics = row["metrics"]
        if not isinstance(metrics, dict):
            raise ValueError(f"{prefix}.metrics はオブジェクトである必要があります")
        for name in METRICS:
            metric = metrics.get(name)
            if not isinstance(metric, dict) or not isinstance(metric.get("status"), str):
                raise ValueError(f"{prefix}.metrics.{name} は value/status/unit が必要です")
            if "value" not in metric:
                raise ValueError(f"{prefix}.metrics.{name} は value/status/unit が必要です")
            if metric["status"] not in STATUSES:
                raise ValueError(f"{prefix}.metrics.{name}.status が不正です")
            if name == "cost":
                currency = metric.get("currency")
                if currency is not None and (
                    not isinstance(currency, str) or not currency
                ):
                    raise ValueError(f"{prefix}.metrics.cost.currency は文字列が必要です")
                if metric["status"] in {"measured", "estimated"} and currency is None:
                    raise ValueError(f"{prefix}.metrics.cost.currency が必要です")
                expected_unit = currency or "currency"
            else:
                expected_unit = UNITS.get(name)
            if not isinstance(metric.get("unit"), str) or not metric["unit"]:
                raise ValueError(f"{prefix}.metrics.{name}.unit は文字列が必要です")
            if metric["unit"] != expected_unit:
                raise ValueError(f"{prefix}.metrics.{name}.unit が不正です")
            value = metric["value"]
            if metric["status"] in {"not-collected", "not-applicable"}:
                if value is not None or not metric.get("reason"):
                    raise ValueError(
                        f"{prefix}.metrics.{name}: 未取得/対象外にはnullとreasonが必要です"
                    )
            elif (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
            ):
                raise ValueError(f"{prefix}.metrics.{name}: 実測/推定には0以上の数値が必要です")
            if name in INTEGER_METRICS and metric["status"] in {"measured", "estimated"}:
                if not float(value).is_integer():
                    raise ValueError(f"{prefix}.metrics.{name} は整数である必要があります")
            if (
                name in {"imageTokens", "cachedInputTokens"}
                and metric.get("includedIn") != "inputTokens"
            ):
                raise ValueError(f"{prefix}.metrics.{name}.includedIn は inputTokens が必要です")
    return attempts


def _metric_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    values = {status: [] for status in STATUSES}
    for row in rows:
        values[row["status"]].append(row["value"])

    def subtotal(status: str) -> dict[str, Any]:
        entries = values[status]
        return {"total": sum(entries) if entries else None, "count": len(entries)}

    return {
        "measured": subtotal("measured"),
        "estimated": subtotal("estimated"),
        "notCollectedCount": len(values["not-collected"]),
        "notApplicableCount": len(values["not-applicable"]),
        "complete": not values["not-collected"],
    }


def _metric_groups(rows: list[dict[str, Any]], name: str) -> dict[str, Any]:
    entries = [row["metrics"][name] for row in rows]
    if name == "cost":
        currencies = sorted({entry.get("currency") for entry in entries if entry.get("currency")})
        by_currency = {
            currency: _metric_summary(
                [entry for entry in entries if entry.get("currency") == currency]
            )
            for currency in currencies
        }
        unknown_currency = _metric_summary(
            [entry for entry in entries if not entry.get("currency")]
        )
        not_collected = unknown_currency["notCollectedCount"] + sum(
            summary["notCollectedCount"] for summary in by_currency.values()
        )
        return {
            "byCurrency": by_currency,
            "unknownCurrency": unknown_currency,
            "notCollectedCount": not_collected,
            "complete": not not_collected,
        }
    return _metric_summary(entries)


DEFAULT_BASELINE_GROUP = "baseline-blueprint"
DEFAULT_BUILDSPEC_GROUP = "buildspec"
DEFAULT_SMALL_MODEL_GROUP = "small-model-buildspec"


def _attempt_group(row: dict[str, Any]) -> tuple[str, str, str, str]:
    return (
        row["comparisonGroupId"],
        row["model"],
        row["effort"],
        row["productionMode"],
    )


def _finite_non_negative(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return float(value)


def _load_timing_map(
    attempts: list[dict[str, Any]], timings: dict[str, Any] | None
) -> dict[str, dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for row in attempts:
        entry = row.get("nfr2b")
        if isinstance(entry, dict):
            by_id[row["attemptId"]] = entry
    if timings is not None:
        if (
            not isinstance(timings, dict)
            or timings.get("schemaVersion") != 1
            or timings.get("recordType") != "nfr2b-timings"
            or not isinstance(timings.get("records"), list)
        ):
            raise ValueError("timings は schemaVersion=1、recordType=nfr2b-timings が必要です")
        for record in timings["records"]:
            if isinstance(record, dict) and isinstance(record.get("attemptId"), str):
                by_id[record["attemptId"]] = record
    return by_id


def _measured_only_total(metric: dict[str, Any]) -> float | None:
    if (
        metric["notCollectedCount"] > 0
        or metric["notApplicableCount"] > 0
        or metric["estimated"]["count"] > 0
        or metric["measured"]["total"] is None
    ):
        return None
    return float(metric["measured"]["total"])


def _evaluate_nfr4(
    summaries: list[dict[str, Any]], baseline_group: str, buildspec_group: str
) -> dict[str, Any]:
    by_context: dict[tuple[str, str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    for summary in summaries:
        ctx = (summary["model"], summary["effort"], summary["productionMode"])
        if summary["comparisonGroupId"] in {baseline_group, buildspec_group}:
            by_context[ctx][summary["comparisonGroupId"]] = summary

    comparisons = []
    for ctx in sorted(by_context):
        pair = by_context[ctx]
        if baseline_group not in pair or buildspec_group not in pair:
            continue
        base = pair[baseline_group]
        spec = pair[buildspec_group]
        base_in = _measured_only_total(base["metrics"]["inputTokens"])
        base_out = _measured_only_total(base["metrics"]["outputTokens"])
        spec_in = _measured_only_total(spec["metrics"]["inputTokens"])
        spec_out = _measured_only_total(spec["metrics"]["outputTokens"])
        base_acc = base["acceptedArtifactCount"]
        spec_acc = spec["acceptedArtifactCount"]

        if (
            base_acc <= 0
            or spec_acc <= 0
            or base_in is None
            or base_out is None
            or spec_in is None
            or spec_out is None
        ):
            comparisons.append(
                {
                    "model": ctx[0],
                    "effort": ctx[1],
                    "productionMode": ctx[2],
                    "baselineGroupId": baseline_group,
                    "buildspecGroupId": buildspec_group,
                    "baselineAcceptedArtifacts": base_acc,
                    "buildspecAcceptedArtifacts": spec_acc,
                    "baselineTokensPerAccepted": None,
                    "buildspecTokensPerAccepted": None,
                    "reductionRatio": None,
                    "status": "insufficient-data",
                    "passed": False,
                    "reason": "実測の入出力トークンまたは受理成果物が不足しています",
                }
            )
            continue

        base_per = (base_in + base_out) / base_acc
        spec_per = (spec_in + spec_out) / spec_acc
        if base_per <= 0:
            comparisons.append(
                {
                    "model": ctx[0],
                    "effort": ctx[1],
                    "productionMode": ctx[2],
                    "baselineGroupId": baseline_group,
                    "buildspecGroupId": buildspec_group,
                    "baselineAcceptedArtifacts": base_acc,
                    "buildspecAcceptedArtifacts": spec_acc,
                    "baselineTokensPerAccepted": base_per,
                    "buildspecTokensPerAccepted": spec_per,
                    "reductionRatio": None,
                    "status": "insufficient-data",
                    "passed": False,
                    "reason": "ベースラインの受理成果あたりトークン数が0のため算出不可",
                }
            )
            continue

        reduction = (base_per - spec_per) / base_per
        passed = reduction >= 0.5
        comparisons.append(
            {
                "model": ctx[0],
                "effort": ctx[1],
                "productionMode": ctx[2],
                "baselineGroupId": baseline_group,
                "buildspecGroupId": buildspec_group,
                "baselineAcceptedArtifacts": base_acc,
                "buildspecAcceptedArtifacts": spec_acc,
                "baselineTokensPerAccepted": round(base_per, 6),
                "buildspecTokensPerAccepted": round(spec_per, 6),
                "reductionRatio": round(reduction, 6),
                "status": "pass" if passed else "fail",
                "passed": passed,
                "reason": None,
            }
        )

    if not comparisons or any(item["status"] == "insufficient-data" for item in comparisons):
        status = "insufficient-data"
    elif all(item["passed"] for item in comparisons):
        status = "pass"
    else:
        status = "fail"
    return {
        "criterion": "受理成果あたり入力+出力トークン 50%以上削減",
        "baselineGroupId": baseline_group,
        "buildspecGroupId": buildspec_group,
        "status": status,
        "passed": status == "pass",
        "comparisons": comparisons,
    }


def _summarize_nfr2b_side(
    rows: list[dict[str, Any]], timing_map: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    ordered = sorted(
        rows,
        key=lambda item: datetime.fromisoformat(
            item["recordedAt"].replace("Z", "+00:00")
        ).astimezone(UTC),
    )
    artifact_outcomes: dict[str, str] = {}
    accepted_rows: list[dict[str, Any]] = []
    for row in ordered:
        art_id = row["artifactId"]
        if art_id is not None and row["qualityOutcome"] != "unknown":
            artifact_outcomes[art_id] = row["qualityOutcome"]
    accepted_ids = {aid for aid, outcome in artifact_outcomes.items() if outcome == "accepted"}
    accepted_rows = [row for row in ordered if row["artifactId"] in accepted_ids]
    if not accepted_ids or not accepted_rows:
        return {
            "complete": False,
            "acceptedArtifactCount": 0,
            "llmSeconds": None,
            "generationSeconds": None,
            "assetSeconds": None,
            "firstDisplaySeconds": None,
            "totalSeconds": None,
            "assetCacheHit": None,
            "chromiumVersion": None,
            "webglRenderer": None,
            "reason": "受理成果物がないため判定不可",
        }

    llm_vals: list[float] = []
    gen_vals: list[float] = []
    for row in ordered:
        entry = timing_map.get(row["attemptId"])
        if not isinstance(entry, dict):
            return {
                "complete": False,
                "acceptedArtifactCount": len(accepted_ids),
                "llmSeconds": None,
                "generationSeconds": None,
                "assetSeconds": None,
                "firstDisplaySeconds": None,
                "totalSeconds": None,
                "assetCacheHit": None,
                "chromiumVersion": None,
                "webglRenderer": None,
                "reason": "4区間時間記録が不足しています",
            }
        llm_v = _finite_non_negative(entry.get("llmSeconds"))
        gen_v = _finite_non_negative(entry.get("generationSeconds"))
        if llm_v is None or gen_v is None:
            return {
                "complete": False,
                "acceptedArtifactCount": len(accepted_ids),
                "llmSeconds": llm_v,
                "generationSeconds": gen_v,
                "assetSeconds": None,
                "firstDisplaySeconds": None,
                "totalSeconds": None,
                "assetCacheHit": entry.get("assetCacheHit"),
                "chromiumVersion": entry.get("chromiumVersion"),
                "webglRenderer": entry.get("webglRenderer"),
                "reason": "llmSeconds または generationSeconds が未実測です",
            }
        llm_vals.append(llm_v)
        gen_vals.append(gen_v)

    final_entry = timing_map.get(accepted_rows[-1]["attemptId"], {})
    asset_v = _finite_non_negative(final_entry.get("assetSeconds"))
    disp_v = _finite_non_negative(final_entry.get("firstDisplaySeconds"))
    llm_sum = round(sum(llm_vals), 6)
    gen_sum = round(sum(gen_vals), 6)
    if asset_v is None or disp_v is None:
        return {
            "complete": False,
            "acceptedArtifactCount": len(accepted_ids),
            "llmSeconds": llm_sum,
            "generationSeconds": gen_sum,
            "assetSeconds": asset_v,
            "firstDisplaySeconds": disp_v,
            "totalSeconds": None,
            "assetCacheHit": final_entry.get("assetCacheHit"),
            "chromiumVersion": final_entry.get("chromiumVersion"),
            "webglRenderer": final_entry.get("webglRenderer"),
            "reason": "assetSeconds または firstDisplaySeconds が未実測です",
        }
    total = round(llm_sum + gen_sum + asset_v + disp_v, 6)
    return {
        "complete": True,
        "acceptedArtifactCount": len(accepted_ids),
        "llmSeconds": llm_sum,
        "generationSeconds": gen_sum,
        "assetSeconds": round(asset_v, 6),
        "firstDisplaySeconds": round(disp_v, 6),
        "totalSeconds": total,
        "assetCacheHit": final_entry.get("assetCacheHit"),
        "chromiumVersion": final_entry.get("chromiumVersion"),
        "webglRenderer": final_entry.get("webglRenderer"),
        "reason": None,
    }


def _evaluate_nfr2b(
    attempts: list[dict[str, Any]],
    timing_map: dict[str, dict[str, Any]],
    baseline_group: str,
    buildspec_group: str,
) -> dict[str, Any]:
    buckets: dict[tuple[str, str, str, str], dict[str, list[dict[str, Any]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for row in attempts:
        gid = row["comparisonGroupId"]
        if gid in {baseline_group, buildspec_group}:
            ctx = (row["model"], row["effort"], row["productionMode"], row["taskId"])
            buckets[ctx][gid].append(row)

    comparisons = []
    for ctx in sorted(buckets):
        pair = buckets[ctx]
        if baseline_group not in pair or buildspec_group not in pair:
            continue
        base_side = _summarize_nfr2b_side(pair[baseline_group], timing_map)
        spec_side = _summarize_nfr2b_side(pair[buildspec_group], timing_map)
        if not base_side["complete"] or not spec_side["complete"] or not base_side["totalSeconds"]:
            comparisons.append(
                {
                    "model": ctx[0],
                    "effort": ctx[1],
                    "productionMode": ctx[2],
                    "taskId": ctx[3],
                    "baseline": base_side,
                    "buildspec": spec_side,
                    "totalTimeRatio": None,
                    "status": "insufficient-data",
                    "passed": False,
                }
            )
            continue
        ratio = spec_side["totalSeconds"] / base_side["totalSeconds"]
        passed = ratio <= 0.5
        comparisons.append(
            {
                "model": ctx[0],
                "effort": ctx[1],
                "productionMode": ctx[2],
                "taskId": ctx[3],
                "baseline": base_side,
                "buildspec": spec_side,
                "totalTimeRatio": round(ratio, 6),
                "status": "pass" if passed else "fail",
                "passed": passed,
            }
        )

    if not comparisons or any(item["status"] == "insufficient-data" for item in comparisons):
        status = "insufficient-data"
    elif all(item["passed"] for item in comparisons):
        status = "pass"
    else:
        status = "fail"
    return {
        "criterion": "同一モデル・effort・課題で4区間総時間 50%以下",
        "baselineGroupId": baseline_group,
        "buildspecGroupId": buildspec_group,
        "status": status,
        "passed": status == "pass",
        "comparisons": comparisons,
    }


def _evaluate_nfr5(attempts: list[dict[str, Any]], small_model_group: str) -> dict[str, Any]:
    rows = [row for row in attempts if row["comparisonGroupId"] == small_model_group]
    if not rows:
        return {
            "criterion": "小型モデル群での受理成果数・課題別達成状況",
            "smallModelGroupId": small_model_group,
            "status": "insufficient-data",
            "passed": False,
            "attemptCount": 0,
            "acceptedArtifactCount": 0,
            "unknownQualityAttemptCount": 0,
            "tasks": [],
            "byModel": [],
        }

    ordered = sorted(
        rows,
        key=lambda item: datetime.fromisoformat(
            item["recordedAt"].replace("Z", "+00:00")
        ).astimezone(UTC),
    )
    by_task: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_model: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in ordered:
        by_task[row["taskId"]].append(row)
        by_model[(row["model"], row["effort"], row["productionMode"])].append(row)

    task_summaries = []
    all_accepted: set[str] = set()
    for task_id in sorted(by_task):
        trows = by_task[task_id]
        outcomes: dict[str, str] = {}
        for row in trows:
            if row["artifactId"] is not None and row["qualityOutcome"] != "unknown":
                outcomes[row["artifactId"]] = row["qualityOutcome"]
        accepted = sorted(aid for aid, out in outcomes.items() if out == "accepted")
        rejected = sorted(aid for aid, out in outcomes.items() if out == "rejected")
        unknown_count = sum(row["qualityOutcome"] == "unknown" for row in trows)
        all_accepted.update(accepted)
        task_summaries.append(
            {
                "taskId": task_id,
                "attemptCount": len(trows),
                "acceptedArtifacts": accepted,
                "acceptedArtifactCount": len(accepted),
                "rejectedArtifactCount": len(rejected),
                "unknownQualityAttemptCount": unknown_count,
                "achieved": len(accepted) > 0,
            }
        )

    model_summaries = []
    for ctx in sorted(by_model):
        mrows = by_model[ctx]
        outcomes = {}
        for row in mrows:
            if row["artifactId"] is not None and row["qualityOutcome"] != "unknown":
                outcomes[row["artifactId"]] = row["qualityOutcome"]
        accepted = sorted(aid for aid, out in outcomes.items() if out == "accepted")
        model_summaries.append(
            {
                "model": ctx[0],
                "effort": ctx[1],
                "productionMode": ctx[2],
                "attemptCount": len(mrows),
                "acceptedArtifacts": accepted,
                "acceptedArtifactCount": len(accepted),
                "unknownQualityAttemptCount": sum(
                    row["qualityOutcome"] == "unknown" for row in mrows
                ),
            }
        )

    if all(item["achieved"] for item in task_summaries):
        status = "pass"
    elif any(
        not item["achieved"] and item["unknownQualityAttemptCount"] > 0 for item in task_summaries
    ):
        status = "insufficient-data"
    else:
        status = "fail"

    return {
        "criterion": "小型モデル群での受理成果数・課題別達成状況",
        "smallModelGroupId": small_model_group,
        "status": status,
        "passed": status == "pass",
        "attemptCount": len(rows),
        "acceptedArtifactCount": len(all_accepted),
        "unknownQualityAttemptCount": sum(row["qualityOutcome"] == "unknown" for row in rows),
        "tasks": task_summaries,
        "byModel": model_summaries,
    }


def aggregate(
    document: Any,
    *,
    timings: dict[str, Any] | None = None,
    baseline_group: str = DEFAULT_BASELINE_GROUP,
    buildspec_group: str = DEFAULT_BUILDSPEC_GROUP,
    small_model_group: str = DEFAULT_SMALL_MODEL_GROUP,
) -> dict[str, Any]:
    attempts = _validate(document)
    timing_map = _load_timing_map(attempts, timings)
    groups: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in attempts:
        groups[_attempt_group(row)].append(row)

    summaries = []
    for key in sorted(groups):
        rows = groups[key]
        artifact_outcomes: dict[str, str] = {}
        for row in sorted(
            rows,
            key=lambda item: datetime.fromisoformat(
                item["recordedAt"].replace("Z", "+00:00")
            ).astimezone(UTC),
        ):
            artifact_id = row["artifactId"]
            if artifact_id is not None and row["qualityOutcome"] != "unknown":
                artifact_outcomes[artifact_id] = row["qualityOutcome"]
        accepted = sorted(
            artifact_id
            for artifact_id, outcome in artifact_outcomes.items()
            if outcome == "accepted"
        )
        metrics = {name: _metric_groups(rows, name) for name in METRICS}
        per_accepted = {}
        for name in METRICS:
            grouped = metrics[name]
            if name == "cost":
                per_accepted[name] = {
                    "status": (
                        "no-accepted-artifacts"
                        if not accepted
                        else "partial"
                        if grouped["notCollectedCount"]
                        else "complete"
                    ),
                    "denominator": len(accepted),
                    "notCollectedCount": grouped["notCollectedCount"],
                    "byCurrency": {
                        currency: _normalized_metric(metric, len(accepted))
                        for currency, metric in grouped["byCurrency"].items()
                    },
                    "unknownCurrency": _normalized_metric(
                        grouped["unknownCurrency"], len(accepted)
                    ),
                }
            else:
                per_accepted[name] = _normalized_metric(grouped, len(accepted))
        quality_unknown = sum(row["qualityOutcome"] == "unknown" for row in rows)
        summaries.append(
            {
                "comparisonGroupId": key[0],
                "model": key[1],
                "effort": key[2],
                "productionMode": key[3],
                "attemptCount": len(rows),
                "attemptIds": [row["attemptId"] for row in rows],
                "correctionCount": sum(row["correctsAttemptId"] is not None for row in rows),
                "acceptedArtifacts": accepted,
                "acceptedArtifactCount": len(accepted),
                "unknownQualityAttemptCount": quality_unknown,
                "metrics": metrics,
                "perAcceptedArtifact": per_accepted,
                "acceptedArtifactsOnly": _accepted_only(rows, accepted),
            }
        )
    return {
        "schemaVersion": 1,
        "recordType": "usage-summary",
        "attemptCount": len(attempts),
        "groups": summaries,
        "nfr": {
            "nfr4": _evaluate_nfr4(summaries, baseline_group, buildspec_group),
            "nfr2b": _evaluate_nfr2b(attempts, timing_map, baseline_group, buildspec_group),
            "nfr5": _evaluate_nfr5(attempts, small_model_group),
        },
    }


def _normalized_metric(metric: dict[str, Any], denominator: int) -> dict[str, Any]:
    if denominator == 0:
        return {
            "status": "no-accepted-artifacts",
            "measuredKnownSubtotal": metric["measured"],
            "estimatedKnownSubtotal": metric["estimated"],
            "notCollectedCount": metric["notCollectedCount"],
        }
    return {
        "status": "partial" if metric["notCollectedCount"] else "complete",
        "denominator": denominator,
        "measuredKnownSubtotalPerAcceptedArtifact": (
            metric["measured"]["total"] / denominator
            if metric["measured"]["total"] is not None
            else None
        ),
        "estimatedKnownSubtotalPerAcceptedArtifact": (
            metric["estimated"]["total"] / denominator
            if metric["estimated"]["total"] is not None
            else None
        ),
        "notCollectedCount": metric["notCollectedCount"],
    }


def _accepted_only(rows: list[dict[str, Any]], accepted: list[str]) -> dict[str, Any]:
    accepted_rows = [row for row in rows if row["artifactId"] in accepted]
    return {
        "attemptCount": len(accepted_rows),
        "attemptIds": [row["attemptId"] for row in accepted_rows],
        "metrics": {name: _metric_groups(accepted_rows, name) for name in METRICS},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("record", type=Path, help="usage記録JSONのパス")
    parser.add_argument(
        "--timings", type=Path, default=None, help="NFR2b 4区間時間記録JSONのパス（任意）"
    )
    parser.add_argument(
        "--baseline-group",
        default=DEFAULT_BASELINE_GROUP,
        help="NFR比較のベースライン群ID",
    )
    parser.add_argument(
        "--buildspec-group",
        default=DEFAULT_BUILDSPEC_GROUP,
        help="NFR比較のBuildSpec群ID",
    )
    parser.add_argument(
        "--small-model-group",
        default=DEFAULT_SMALL_MODEL_GROUP,
        help="NFR5の小型モデル群ID",
    )
    args = parser.parse_args()
    try:
        document = json.loads(args.record.read_text(encoding="utf-8"))
        timings = (
            json.loads(args.timings.read_text(encoding="utf-8"))
            if args.timings is not None
            else None
        )
        result = aggregate(
            document,
            timings=timings,
            baseline_group=args.baseline_group,
            buildspec_group=args.buildspec_group,
            small_model_group=args.small_model_group,
        )
    except (OSError, json.JSONDecodeError, ValueError) as error:
        print(f"使用量記録エラー: {error}", file=sys.stderr)
        return 2
    json.dump(result, sys.stdout, ensure_ascii=False, indent=2, sort_keys=True)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
