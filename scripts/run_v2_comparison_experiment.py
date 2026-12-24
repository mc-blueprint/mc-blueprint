"""Issue #303: GCP Vertex AI (Gemini 4 系) 4 課題 × 3 経路 実測比較実験 CLI。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from mcblueprint.evaluation.v2_cases import REPRESENTATIVE_CASES, load_cases_file
from mcblueprint.evaluation.v2_comparison import (
    VALID_COMPARISON_PATHS,
    ApiCallGuard,
    write_comparison_report_json,
    write_comparison_report_markdown,
)
from mcblueprint.evaluation.vertex_runner import (
    DEFAULT_MAX_API_CALLS,
    DEFAULT_MAX_COST_USD,
    DEFAULT_V1_MAX_TURNS,
    DEFAULT_V2_MAX_TURNS,
    DEFAULT_VERTEX_EFFORT,
    DEFAULT_VERTEX_LOCATION,
    DEFAULT_VERTEX_MODEL,
    DEFAULT_VERTEX_PROJECT,
    VertexConfig,
    render_experiment_stills,
    run_vertex_comparison_experiment,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--experiment-id", default="issue-303-v2-comparison-gemini4")
    parser.add_argument("--cases", type=Path, default=None)
    parser.add_argument("--preserved-dir", type=Path, required=True)
    parser.add_argument("--json-out", type=Path, required=True)
    parser.add_argument("--md-out", type=Path, required=True)
    parser.add_argument("--project", default=DEFAULT_VERTEX_PROJECT)
    parser.add_argument("--location", default=DEFAULT_VERTEX_LOCATION)
    parser.add_argument("--model", default=DEFAULT_VERTEX_MODEL)
    parser.add_argument("--effort", default=DEFAULT_VERTEX_EFFORT)
    parser.add_argument("--allow-api-call", action="store_true")
    parser.add_argument("--max-api-calls", type=int, default=DEFAULT_MAX_API_CALLS)
    parser.add_argument("--max-cost-usd", type=float, default=DEFAULT_MAX_COST_USD)
    parser.add_argument("--v1-max-turns", type=int, default=DEFAULT_V1_MAX_TURNS)
    parser.add_argument("--v2-max-turns", type=int, default=DEFAULT_V2_MAX_TURNS)
    parser.add_argument("--retry-failed", action="store_true")
    parser.add_argument("--render-stills", action="store_true")
    parser.add_argument("--render-only", action="store_true")
    args = parser.parse_args(argv)

    cases = load_cases_file(args.cases) if args.cases else REPRESENTATIVE_CASES

    if args.render_only:
        cp_path = args.preserved_dir / "checkpoint.json"
        if not cp_path.is_file():
            print(f"ERROR: checkpoint が見つかりません: {cp_path}", file=sys.stderr)
            return 2
        checkpoint = json.loads(cp_path.read_text(encoding="utf-8"))
        rendered = render_experiment_stills(checkpoint, args.preserved_dir)
        print(json.dumps({"rendered": rendered}, ensure_ascii=False, indent=2))
        return 0

    guard = ApiCallGuard(
        allow_api_call=args.allow_api_call,
        max_calls=args.max_api_calls if args.allow_api_call else 0,
        max_cost_usd=args.max_cost_usd,
    )
    config = VertexConfig(
        project=args.project,
        location=args.location,
        model=args.model,
        effort=args.effort,
    )
    report, checkpoint = run_vertex_comparison_experiment(
        experiment_id=args.experiment_id,
        preserved_dir=args.preserved_dir,
        cases=cases,
        paths=VALID_COMPARISON_PATHS,
        config=config,
        guard=guard,
        v1_max_turns=args.v1_max_turns,
        v2_max_turns=args.v2_max_turns,
        retry_failed=args.retry_failed,
    )
    write_comparison_report_json(report, args.json_out)
    write_comparison_report_markdown(report, args.md_out)

    summary: dict[str, object] = {
        "experimentId": args.experiment_id,
        "usageSummary": report.get("usageSummary"),
        "acceptance": report["acceptance"]["overallStatus"],
        "resultCount": len(report["results"]),
        "succeededCount": sum(1 for r in report["results"] if r["succeeded"]),
    }
    if args.render_stills:
        summary["rendered"] = render_experiment_stills(checkpoint, args.preserved_dir)

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
