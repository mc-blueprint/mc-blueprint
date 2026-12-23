"""ブラインド比較の採点票と対応表を照合し、§5.1の合否を決定的に集計する。"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

VALID_GROUPS = frozenset({"experienced", "general"})
VALID_PREFERENCES = frozenset({"A", "B", "tie"})
VALID_REQ_STATUSES = frozenset({"pass", "fail", "unknown"})
MIN_EXPERIENCED_EVALUATORS = 3


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _load_key(key_path: Path, expected_sha256: str | None) -> tuple[dict[str, Any], str]:
    raw = key_path.read_bytes()
    actual_sha = sha256_bytes(raw)
    if expected_sha256 is not None:
        if expected_sha256.strip().lower() != actual_sha:
            raise ValueError(
                "blinding-key.json の SHA-256 が一致しません（改ざんまたは別ファイル）"
            )
    else:
        sidecar = key_path.with_suffix(key_path.suffix + ".sha256")
        if sidecar.is_file():
            recorded = sidecar.read_text(encoding="utf-8").strip().split()[0].lower()
            if recorded != actual_sha:
                raise ValueError("blinding-key.json の SHA-256 が記録値と一致しません")

    doc = json.loads(raw.decode("utf-8"))
    if (
        not isinstance(doc, dict)
        or doc.get("schemaVersion") != 1
        or doc.get("recordType") != "blind-comparison-key"
    ):
        raise ValueError(
            "blinding-key.json は schemaVersion=1、recordType=blind-comparison-key が必要です"
        )
    pairs = doc.get("pairs")
    if not isinstance(pairs, list) or not pairs:
        raise ValueError("blinding-key.json.pairs は1件以上の配列が必要です")
    seen: set[str] = set()
    for idx, pair in enumerate(pairs):
        if not isinstance(pair, dict):
            raise ValueError(f"pairs[{idx}] はオブジェクトが必要です")
        case_id = pair.get("caseId")
        mapping = pair.get("mapping")
        if not isinstance(case_id, str) or not case_id or case_id in seen:
            raise ValueError(f"pairs[{idx}].caseId が不正です")
        seen.add(case_id)
        if (
            not isinstance(mapping, dict)
            or set(mapping.keys()) != {"A", "B"}
            or set(mapping.values()) != {"generated", "human"}
        ):
            raise ValueError(f"{case_id}: mapping は A/B と generated/human の1対1対応が必要です")
    return doc, actual_sha


def _validate_score(value: Any, label: str) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int) or not (1 <= value <= 5):
        raise ValueError(f"{label} は 1〜5 の整数または null が必要です")


def _load_ballot(
    path: Path, key_sha: str, expected_cases: set[str], seen_evaluators: set[str],
) -> dict[str, Any]:
    doc = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(doc, dict)
        or doc.get("schemaVersion") != 1
        or doc.get("recordType") != "blind-comparison-ballot"
    ):
        raise ValueError(
            f"{path.name}: schemaVersion=1、recordType=blind-comparison-ballot が必要です"
        )
    ballot_key_sha = doc.get("blindingKeySha256")
    if ballot_key_sha is not None and str(ballot_key_sha).lower() != key_sha:
        raise ValueError(f"{path.name}: blindingKeySha256 が対応表の SHA-256 と一致しません")

    evaluator = doc.get("evaluator")
    if not isinstance(evaluator, dict):
        raise ValueError(f"{path.name}: evaluator オブジェクトが必要です")
    evaluator_id = evaluator.get("evaluatorId")
    if not isinstance(evaluator_id, str) or not evaluator_id.strip():
        raise ValueError(f"{path.name}: evaluator.evaluatorId が必要です")
    if evaluator_id in seen_evaluators:
        raise ValueError(f"評価者IDが重複しています: {evaluator_id}")
    seen_evaluators.add(evaluator_id)

    group = evaluator.get("group")
    if group not in VALID_GROUPS:
        raise ValueError(f"{path.name}: evaluator.group は experienced または general が必要です")
    if group == "experienced":
        basis = evaluator.get("experienceBasis")
        if not isinstance(basis, str) or not basis.strip():
            raise ValueError(f"{path.name}: 熟練評価者には experienceBasis が必要です")

    cases = doc.get("cases")
    if not isinstance(cases, list):
        raise ValueError(f"{path.name}: cases 配列が必要です")
    by_case: dict[str, dict[str, Any]] = {}
    for idx, item in enumerate(cases):
        if not isinstance(item, dict):
            raise ValueError(f"{path.name}: cases[{idx}] はオブジェクトが必要です")
        case_id = item.get("caseId")
        if not isinstance(case_id, str) or case_id not in expected_cases:
            raise ValueError(f"{path.name}: 未知の caseId です: {case_id!r}")
        if case_id in by_case:
            raise ValueError(f"{path.name}: caseId が重複しています: {case_id}")
        pref = item.get("preference")
        if pref is not None and pref not in VALID_PREFERENCES:
            raise ValueError(
                f"{path.name} ({case_id}): preference は A / B / tie / null が必要です"
            )
        for metric in ("appearance", "interior"):
            scores = item.get(metric)
            if scores is not None:
                if not isinstance(scores, dict):
                    raise ValueError(f"{path.name} ({case_id}): {metric} はオブジェクトが必要です")
                for slot in ("A", "B"):
                    _validate_score(scores.get(slot), f"{path.name} ({case_id}) {metric}.{slot}")
        req_met = item.get("requirementsMet")
        if req_met is not None:
            if not isinstance(req_met, dict):
                raise ValueError(
                    f"{path.name} ({case_id}): requirementsMet はオブジェクトが必要です"
                )
            for slot in ("A", "B"):
                slot_map = req_met.get(slot)
                if slot_map is not None:
                    if not isinstance(slot_map, dict):
                        raise ValueError(
                            f"{path.name} ({case_id}): requirementsMet.{slot} が不正です"
                        )
                    for status in slot_map.values():
                        if status not in VALID_REQ_STATUSES:
                            raise ValueError(
                                f"{path.name} ({case_id}): "
                                f"requirementsMet の値が不正です: {status!r}"
                            )
        by_case[case_id] = item
    return {"evaluator": evaluator, "cases": by_case}


def _average(values: list[int]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 4)


def _summarize_group(
    pairs: list[dict[str, Any]], ballots: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    evaluator_count = len(ballots)
    results: list[dict[str, Any]] = []
    for pair in pairs:
        case_id = pair["caseId"]
        mapping = pair["mapping"]
        gen_wins = 0
        ties = 0
        human_wins = 0
        not_evaluated = 0
        scores: dict[str, dict[str, list[int]]] = {
            "generated": {"appearance": [], "interior": []},
            "human": {"appearance": [], "interior": []},
        }

        for ballot in ballots:
            entry = ballot["cases"].get(case_id)
            if entry is None or entry.get("preference") is None:
                not_evaluated += 1
            else:
                pref = entry["preference"]
                if pref == "tie":
                    ties += 1
                elif mapping[pref] == "generated":
                    gen_wins += 1
                else:
                    human_wins += 1
            if entry is not None:
                for metric in ("appearance", "interior"):
                    metric_map = entry.get(metric) or {}
                    for slot in ("A", "B"):
                        val = metric_map.get(slot)
                        if isinstance(val, int) and not isinstance(val, bool):
                            scores[mapping[slot]][metric].append(val)

        valid_votes = gen_wins + ties + human_wins
        gen_or_tie = gen_wins + ties

        if evaluator_count < MIN_EXPERIENCED_EVALUATORS or valid_votes < MIN_EXPERIENCED_EVALUATORS:
            status = "fail"
            reason = "insufficient_evaluators"
        elif gen_or_tie * 2 > evaluator_count:
            status = "pass"
            reason = "majority_generated_or_tie"
        elif gen_or_tie * 2 == evaluator_count:
            status = "fail"
            reason = "tie_vote"
        else:
            status = "fail"
            reason = "human_majority"

        results.append({
            "caseId": case_id,
            "evaluatorCount": evaluator_count,
            "validVotes": valid_votes,
            "notEvaluated": not_evaluated,
            "generatedWins": gen_wins,
            "ties": ties,
            "humanWins": human_wins,
            "generatedOrTieVotes": gen_or_tie,
            "status": status,
            "reason": reason,
            "scores": {
                side: {
                    "appearance": {
                        "mean": _average(scores[side]["appearance"]),
                        "count": len(scores[side]["appearance"]),
                    },
                    "interior": {
                        "mean": _average(scores[side]["interior"]),
                        "count": len(scores[side]["interior"]),
                    },
                }
                for side in ("generated", "human")
            },
        })
    return results


def _collect_ballot_paths(paths: list[Path]) -> list[Path]:
    collected: list[Path] = []
    for path in paths:
        if path.is_dir():
            collected.extend(sorted(p for p in path.glob("*.json") if p.is_file()))
        elif path.is_file():
            collected.append(path)
        else:
            raise ValueError(f"採点票が見つかりません: {path}")
    return collected


def aggregate(
    key_path: Path,
    ballot_paths: list[Path],
    *,
    expected_key_sha256: str | None = None,
) -> dict[str, Any]:
    key_doc, key_sha = _load_key(key_path, expected_key_sha256)
    pairs = key_doc["pairs"]
    expected_cases = {pair["caseId"] for pair in pairs}

    files = _collect_ballot_paths(ballot_paths)
    seen_evaluators: set[str] = set()
    experienced: list[dict[str, Any]] = []
    general: list[dict[str, Any]] = []

    for path in files:
        ballot = _load_ballot(path, key_sha, expected_cases, seen_evaluators)
        if ballot["evaluator"]["group"] == "experienced":
            experienced.append(ballot)
        else:
            general.append(ballot)

    exp_cases = _summarize_group(pairs, experienced)
    gen_cases = _summarize_group(pairs, general)
    overall = (
        "pass"
        if len(experienced) >= MIN_EXPERIENCED_EVALUATORS
        and all(case["status"] == "pass" for case in exp_cases)
        else "fail"
    )

    return {
        "schemaVersion": 1,
        "recordType": "blind-comparison-summary",
        "packageId": key_doc["packageId"],
        "blindingKeySha256": key_sha,
        "minimumExperiencedEvaluators": MIN_EXPERIENCED_EVALUATORS,
        "experiencedEvaluatorCount": len(experienced),
        "generalEvaluatorCount": len(general),
        "overallStatus": overall,
        "cases": exp_cases,
        "generalGroup": {
            "evaluatorCount": len(general),
            "cases": gen_cases,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="ブラインド比較の採点票を開票・集計し、§5.1の合否を判定する。"
    )
    parser.add_argument("--key", type=Path, required=True, help="対応表(blinding-key.json)")
    parser.add_argument("--key-sha256", default=None, help="対応表の期待SHA-256（改ざん検証用）")
    parser.add_argument(
        "-o", "--out", type=Path, default=None, help="集計JSONの出力先（省略時は標準出力）",
    )
    parser.add_argument(
        "ballots", nargs="+", type=Path, help="採点票JSONファイルまたはディレクトリ",
    )
    args = parser.parse_args(argv)
    try:
        summary = aggregate(args.key, args.ballots, expected_key_sha256=args.key_sha256)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    text = json.dumps(summary, ensure_ascii=False, indent=2) + "\n"
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8", newline="\n")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
