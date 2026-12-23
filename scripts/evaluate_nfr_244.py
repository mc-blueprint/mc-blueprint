"""Issue #244 の NFR2/NFR3 性能測定を基準端末上で完全直列実行・記録する。"""

from __future__ import annotations

import argparse
import copy
import cProfile
import hashlib
import importlib.metadata
import json
import os
import platform
import pstats
import re
import statistics
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import benchmark  # noqa: E402
import evaluate_make_performance as make_perf  # noqa: E402
import evaluate_structure as structure  # noqa: E402
import yaml  # noqa: E402

from mcblueprint import colorpack, pipeline  # noqa: E402
from mcblueprint.buildspec import load_buildspec, resolve_buildspec  # noqa: E402
from mcblueprint.importers import read_schematic  # noqa: E402

PLAN = ROOT / "evaluation/cases/large-scale.json"
DEFAULT_RECORD = ROOT / "evaluation/records/nfr-244-gce.json"
DEFAULT_WORK = ROOT / "benchmarks/.tmp/issue-244-nfr"
DEPENDENCIES = ("numpy", "pyfastnoiselite", "nbtlib", "jsonschema", "PyYAML")
NFR2_LIMITS = {"medium": 10.0, "huge": 120.0}
NFR3_LIMIT_BYTES = 2 * 1024 * 1024 * 1024
NFR3_DECIMAL_GB_BYTES = 2_000_000_000
PATH_FIELDS = {"path", "recordpath", "source", "input_path", "output_path", "file"}
PROFILE_FOCUS = (
    "validate_schema",
    "validate",
    "validate_and_load",
    "plan_buildspec",
    "plan_detail",
    "materialize",
    "materialize_plan",
    "generate_regions",
    "first_draws",
    "apply_weather",
    "_water_distances",
    "consume",
    "finalize",
    "check_support",
    "_support",
    "route",
    "check_routes",
    "_source_descriptor",
    "capture_sources",
    "write_scene",
    "_export_spool",
    "_working_budget",
    "check_density_region",
)


def digest_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def current_rss_bytes() -> int | None:
    if sys.platform == "linux":
        try:
            text = Path("/proc/self/status").read_text(encoding="utf-8")
            match = re.search(r"^VmRSS:\s+(\d+)\s+kB$", text, re.MULTILINE)
            return int(match.group(1)) * 1024 if match else None
        except (OSError, ValueError):
            return None
    return benchmark._process_rss()


def peak_rss_bytes() -> int | None:
    return benchmark._process_peak_rss()


def machine_environment() -> dict[str, Any]:
    """OSユーザー名・ホスト名・外部IPを含まない実行端末仕様を収集する。"""
    deps = {name: importlib.metadata.version(name) for name in DEPENDENCIES}
    if sys.platform != "linux":
        env = benchmark._profile_environment()
        return {
            "os": env["os"],
            "kernel": platform.release(),
            "architecture": platform.machine(),
            "cpu_model": env["cpu"],
            "physical_cores": None,
            "logical_cpus": env["logical_cpu_count"],
            "memory_total_bytes": env["memory_total_bytes"],
            "gpu": env["gpu"],
            "python_version": platform.python_version(),
            "python_implementation": platform.python_implementation(),
            "dependencies": deps,
        }

    cpu_model = None
    physical_pairs: set[tuple[str, str]] = set()
    try:
        cpuinfo = Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace")
        current_phys: str | None = None
        for line in cpuinfo.splitlines():
            if line.startswith("model name") and cpu_model is None:
                cpu_model = line.split(":", 1)[1].strip()
            elif line.startswith("physical id"):
                current_phys = line.split(":", 1)[1].strip()
            elif line.startswith("core id") and current_phys is not None:
                physical_pairs.add((current_phys, line.split(":", 1)[1].strip()))
    except OSError:
        pass

    memory_total = None
    try:
        meminfo = Path("/proc/meminfo").read_text(encoding="utf-8", errors="replace")
        match = re.search(r"^MemTotal:\s+(\d+)\s+kB$", meminfo, re.MULTILINE)
        if match:
            memory_total = int(match.group(1)) * 1024
    except OSError:
        pass

    os_pretty = platform.platform()
    try:
        os_release = Path("/etc/os-release").read_text(encoding="utf-8", errors="replace")
        match = re.search(r'^PRETTY_NAME="([^"]+)"$', os_release, re.MULTILINE)
        if match:
            os_pretty = match.group(1)
    except OSError:
        pass

    has_dri = Path("/dev/dri").exists()
    return {
        "os": os_pretty,
        "kernel": platform.release(),
        "architecture": platform.machine(),
        "cpu_model": cpu_model,
        "physical_cores": len(physical_pairs) if physical_pairs else None,
        "logical_cpus": os.cpu_count(),
        "memory_total_bytes": memory_total,
        "gpu": "dri-device-present" if has_dri else "none (headless compute VM)",
        "python_version": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "dependencies": deps,
    }


def sanitize_value(value: Any, key: str | None = None) -> Any:
    if isinstance(value, dict):
        return {name: sanitize_value(item, name.lower()) for name, item in value.items()}
    if isinstance(value, list):
        return [sanitize_value(item) for item in value]
    if isinstance(value, str):
        if key in PATH_FIELDS and Path(value).is_absolute():
            return benchmark._record_path(value)
        return benchmark._record_text(value)
    return value


def write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(sanitize_value(value), stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def stage_durations(samples: list[dict[str, Any]], total_runtime: float) -> dict[str, float]:
    durations: dict[str, float] = {}
    for index, sample in enumerate(samples):
        next_time = (
            samples[index + 1]["elapsed_seconds"]
            if index + 1 < len(samples)
            else total_runtime
        )
        durations[sample["stage"]] = round(max(0.0, next_time - sample["elapsed_seconds"]), 6)
    return durations


def build_cases(work: Path) -> list[dict[str, Any]]:
    plan = json.loads(PLAN.read_bytes())
    frozen = {
        (item["caseId"], item["scale"], item["seed"]): item["sha256"]
        for item in plan["inputs"]
    }
    items: list[dict[str, Any]] = []
    for case in plan["cases"]:
        case_id = case["id"]
        for scale in ("medium", "huge"):
            raw = copy.deepcopy(case["buildSpec"])
            raw.update({"scale": scale, "size": plan["scales"][scale], "seed": 42})
            frozen_sha = hashlib.sha256(
                json.dumps(raw, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False).encode("utf-8")
            ).hexdigest()
            if frozen_sha != frozen[(case_id, scale, 42)]:
                raise ValueError(f"固定入力hashが一致しません: {case_id} {scale}")
            raw["minecraftVersion"] = "1.21.11"
            config = raw.setdefault("config", {})
            config["preview"] = {**config.get("preview", {}), "enabled": False}
            config["output"] = {**config.get("output", {}), "format": "schem"}
            raw.setdefault("overrides", [])
            raw.setdefault("elements", {})

            case_dir = work / "cases" / f"{case_id}-{scale}"
            case_dir.mkdir(parents=True, exist_ok=True)
            spec_path = case_dir / "spec.yaml"
            spec_path.write_text(
                yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
                newline="\n",
            )
            loaded = load_buildspec(spec_path)
            spec_path.write_text(
                yaml.safe_dump(loaded, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
                newline="\n",
            )
            resolved = resolve_buildspec(spec_path)
            items.append({
                "name": f"{case_id}-{scale}",
                "group": "large-scale",
                "case_id": case_id,
                "archetype": loaded["archetype"],
                "scale": scale,
                "size": plan["scales"][scale],
                "seed": 42,
                "version": "1.21.11",
                "format": "schem",
                "frozen_input_sha256": frozen_sha,
                "input_sha256": digest_file(spec_path),
                "composed_config_sha256": pipeline._hash(resolved.config),
                "spec_path": spec_path,
                "nfr2_limit_seconds": NFR2_LIMITS[scale],
            })

    for archetype in ("house", "tower"):
        for scale in ("medium", "large"):
            spec = structure.performance_spec(archetype, scale)
            spec["seed"] = 42
            config = spec.setdefault("config", {})
            config["preview"] = {**config.get("preview", {}), "enabled": False}
            config["output"] = {**config.get("output", {}), "format": "schem"}
            name = f"{archetype}-{scale}"
            case_dir = work / "cases" / name
            case_dir.mkdir(parents=True, exist_ok=True)
            spec_path = case_dir / "spec.yaml"
            spec_path.write_text(
                yaml.safe_dump(spec, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
                newline="\n",
            )
            resolved = resolve_buildspec(spec_path)
            items.append({
                "name": name,
                "group": "h01-control",
                "case_id": name,
                "archetype": archetype,
                "scale": scale,
                "size": spec["size"],
                "seed": 42,
                "version": "1.21.11",
                "format": "schem",
                "frozen_input_sha256": None,
                "input_sha256": digest_file(spec_path),
                "composed_config_sha256": pipeline._hash(resolved.config),
                "spec_path": spec_path,
                "nfr2_limit_seconds": NFR2_LIMITS.get(scale),
            })
    return items


def worker(source: Path, output: Path, profile_path: Path | None) -> dict[str, Any]:
    samples: list[dict[str, Any]] = []
    started = time.perf_counter()

    def hook(stage: str) -> None:
        samples.append({
            "stage": stage,
            "elapsed_seconds": time.perf_counter() - started,
            "rss_at_stage_start_bytes": current_rss_bytes(),
        })

    profiler = cProfile.Profile() if profile_path is not None else None
    if profiler is not None:
        profiler.enable()
    result = pipeline.make(source, output=output, emit=[], stage_hook=hook)
    if profiler is not None:
        profiler.disable()
        profiler.dump_stats(profile_path)
    elapsed = time.perf_counter() - started
    peak = peak_rss_bytes()
    run_record = (
        json.loads(result.record.read_bytes())
        if result.record and result.record.exists()
        else {}
    )
    pack_info = run_record.get("colorpack")
    colorpack_identity = (
        {
            "packVersion": pack_info.get("packVersion"),
            "taxonomyVersion": pack_info.get("taxonomyVersion"),
            "vocabularyVersion": pack_info.get("vocabularyVersion"),
            "packSha256": pack_info.get("packSha256"),
        }
        if isinstance(pack_info, dict)
        else None
    )
    return {
        "code": result.code,
        "run_status": run_record.get("status"),
        "make_runtime_seconds": elapsed,
        "process_peak_rss_bytes": peak,
        "stage_hook_samples": samples,
        "stage_durations_seconds": stage_durations(samples, elapsed),
        "colorpack_identity": colorpack_identity,
        "implementation": {
            "pipeline": benchmark._record_path(Path(pipeline.__file__).resolve()),
            "environment": run_record.get("environment"),
        },
    }


def summarize_profile(path: Path) -> dict[str, Any]:
    stats = pstats.Stats(str(path))
    rows = []
    for (filename, line, name), (primitive, calls, own, cumulative, _) in stats.stats.items():
        rows.append({
            "file": benchmark._record_path(filename),
            "line": line,
            "function": name,
            "primitive_calls": primitive,
            "calls": calls,
            "own_seconds": round(own, 6),
            "cumulative_seconds": round(cumulative, 6),
        })
    focus = [
        row for row in rows
        if row["function"] in PROFILE_FOCUS and row["file"].startswith("src/mcblueprint/")
    ]
    focus.sort(key=lambda row: row["cumulative_seconds"], reverse=True)
    return {
        "total_seconds": round(stats.total_tt, 6),
        "total_calls": stats.total_calls,
        "focus_functions": focus[:30],
        "top_cumulative": sorted(rows, key=lambda r: r["cumulative_seconds"], reverse=True)[:25],
        "top_own": sorted(rows, key=lambda r: r["own_seconds"], reverse=True)[:20],
    }


def provenance_block() -> dict[str, Any]:
    loaded = colorpack.load_colorpack()
    return {
        "benchmark": benchmark._benchmark_provenance(),
        "implementation": pipeline._environment(colorpack=loaded),
        "plan_sha256": digest_file(PLAN),
        "script_sha256": digest_file(Path(__file__).resolve()),
        "benchmark_script_sha256": digest_file(ROOT / "scripts/benchmark.py"),
        "make_perf_script_sha256": digest_file(ROOT / "scripts/evaluate_make_performance.py"),
    }


def run_suite(args: argparse.Namespace) -> int:
    record_path = args.record if args.record.is_absolute() else ROOT / args.record
    work = args.work if args.work.is_absolute() else ROOT / args.work
    work.mkdir(parents=True, exist_ok=True)
    prov = provenance_block()
    env = machine_environment()

    if record_path.exists():
        record = json.loads(record_path.read_bytes())
        if record.get("provenance") != prov:
            raise ValueError(
                "既存記録のprovenanceが現在実装と一致しません。新しい記録先を指定してください"
            )
    else:
        record = {
            "schemaVersion": 1,
            "recordType": "nfr2-nfr3-reference-terminal",
            "issue": 244,
            "machineProfile": env,
            "provenance": prov,
            "thresholds": {
                "nfr2_medium_seconds_max": NFR2_LIMITS["medium"],
                "nfr2_huge_seconds_max": NFR2_LIMITS["huge"],
                "nfr3_peak_rss_bytes_max_gib": NFR3_LIMIT_BYTES,
                "nfr3_peak_rss_bytes_max_gb": NFR3_DECIMAL_GB_BYTES,
            },
            "method": (
                "独立Python子プロセス起動からmake完了・成果物/scene/run確定・worker JSON出力までを"
                "他負荷と競合しない完全直列で各条件3反復計時する。"
                "4種hash(placement/metrics/structuredDiagnostics/scene)と出力寸法・セル数は"
                "計時外で親プロセスが検証する。cProfileは通常計時と分離した別実行とする。"
            ),
            "results": {},
            "profiles": {},
        }

    all_cases = build_cases(work)
    selected = [
        item for item in all_cases
        if not args.case or any(token in item["name"] for token in args.case)
    ]
    if not selected:
        raise ValueError("対象ケースが0件です")

    if args.suite == "nfr":
        for item in selected:
            name = item["name"]
            existing = record["results"].get(name)
            if (
                existing is not None
                and existing.get("input_sha256") == item["input_sha256"]
                and len(existing.get("samples", [])) >= args.repetitions
            ):
                print(f"[skip] {name} ({len(existing['samples'])} samples)", flush=True)
                continue
            samples = list(existing.get("samples", [])) if existing else []
            output = item["spec_path"].parent / f"result.{item['format']}"
            for index in range(len(samples), args.repetitions):
                command = [
                    sys.executable,
                    "-X",
                    "utf8",
                    str(Path(__file__).resolve()),
                    "--worker",
                    str(item["spec_path"]),
                    str(output),
                ]
                started_at = datetime.now(UTC).isoformat()
                elapsed, sample = benchmark._isolated(command)
                sample["started_at"] = started_at
                sample["seconds"] = elapsed
                sample["signature"] = (
                    make_perf.signature(output)
                    if sample["code"] == 0 and output.is_file()
                    else None
                )
                samples.append(sample)
                rss_mib = (
                    sample["process_peak_rss_bytes"] / (1024 * 1024)
                    if sample["process_peak_rss_bytes"] is not None
                    else float("nan")
                )
                print(
                    f"[nfr] {name} {index + 1}/{args.repetitions}: "
                    f"{elapsed:.3f}s rss={rss_mib:.1f}MiB code={sample['code']}",
                    flush=True,
                )

            actual_dims = None
            occupied_cells = None
            output_bytes = None
            if output.is_file():
                imported = read_schematic(output)
                actual_dims = imported.volume.bounds().size.to_list()
                occupied_cells = len(imported.volume)
                output_bytes = output.stat().st_size

            seconds_values = [s["seconds"] for s in samples]
            rss_values = [
                s["process_peak_rss_bytes"]
                for s in samples
                if s["process_peak_rss_bytes"] is not None
            ]
            stages = list(samples[0]["stage_durations_seconds"].keys())
            stage_medians = {
                stage: round(
                    statistics.median(
                        s["stage_durations_seconds"][stage]
                        for s in samples
                        if stage in s["stage_durations_seconds"]
                    ),
                    6,
                )
                for stage in stages
            }
            first_sig = samples[0]["signature"]
            reproducible = first_sig is not None and all(
                s["signature"] == first_sig and s["code"] == samples[0]["code"]
                for s in samples
            )
            all_passed = all(s["code"] == 0 and s["run_status"] == "passed" for s in samples)
            sec_median = statistics.median(seconds_values)
            rss_max = max(rss_values) if rss_values else None
            limit = item["nfr2_limit_seconds"]
            nfr2_passed = (all_passed and sec_median <= limit) if limit is not None else None
            nfr2_all_passed = (
                (all_passed and max(seconds_values) <= limit) if limit is not None else None
            )
            nfr3_passed = (
                rss_max is not None and rss_max <= NFR3_LIMIT_BYTES
            )

            entry = {
                "case": name,
                "group": item["group"],
                "case_id": item["case_id"],
                "archetype": item["archetype"],
                "scale": item["scale"],
                "size": item["size"],
                "seed": item["seed"],
                "version": item["version"],
                "format": item["format"],
                "frozen_input_sha256": item["frozen_input_sha256"],
                "input_sha256": item["input_sha256"],
                "composed_config_sha256": item["composed_config_sha256"],
                "actual_dimensions": actual_dims,
                "occupied_cells": occupied_cells,
                "output_bytes": output_bytes,
                "repetitions": len(samples),
                "samples": samples,
                "seconds_median": sec_median,
                "seconds_min": min(seconds_values),
                "seconds_max": max(seconds_values),
                "process_peak_rss_bytes_median": (
                    statistics.median(rss_values) if rss_values else None
                ),
                "process_peak_rss_bytes_max": rss_max,
                "process_peak_rss_mib_max": (
                    round(rss_max / (1024 * 1024), 3) if rss_max is not None else None
                ),
                "stage_durations_median_seconds": stage_medians,
                "reproducible": reproducible,
                "all_passed": all_passed,
                "nfr2_limit_seconds": limit,
                "nfr2_passed": nfr2_passed,
                "nfr2_all_samples_passed": nfr2_all_passed,
                "nfr3_passed_gib": nfr3_passed,
                "nfr3_passed_decimal_gb": (
                    rss_max is not None and rss_max <= NFR3_DECIMAL_GB_BYTES
                ),
            }
            record["results"][name] = entry
            record["updatedAt"] = datetime.now(UTC).isoformat()
            write_json(record_path, record)
    else:
        for item in selected:
            name = item["name"]
            if (
                name in record["profiles"]
                and record["profiles"][name].get("input_sha256") == item["input_sha256"]
            ):
                print(f"[skip-profile] {name}", flush=True)
                continue
            output = item["spec_path"].parent / f"profile.{item['format']}"
            prof_path = item["spec_path"].parent / "make.prof"
            command = [
                sys.executable,
                "-X",
                "utf8",
                str(Path(__file__).resolve()),
                "--worker",
                str(item["spec_path"]),
                str(output),
                "--profile",
                str(prof_path),
            ]
            started_at = datetime.now(UTC).isoformat()
            elapsed, sample = benchmark._isolated(command)
            sample["started_at"] = started_at
            sample["seconds"] = elapsed
            sample["signature"] = (
                make_perf.signature(output) if sample["code"] == 0 and output.is_file() else None
            )
            record["profiles"][name] = {
                "case": name,
                "input_sha256": item["input_sha256"],
                "sample": sample,
                "profile": summarize_profile(prof_path),
            }
            record["updatedAt"] = datetime.now(UTC).isoformat()
            write_json(record_path, record)
            print(f"[profile] {name}: {elapsed:.3f}s code={sample['code']}", flush=True)

    summary = build_summary(record)
    record["summary"] = summary
    write_json(record_path, record)
    return 0


def build_summary(record: dict[str, Any]) -> dict[str, Any]:
    rows = list(record.get("results", {}).values())
    large_scale = [r for r in rows if r.get("group") == "large-scale"]
    medium = [r for r in large_scale if r.get("scale") == "medium"]
    huge = [r for r in large_scale if r.get("scale") == "huge"]
    controls = [r for r in rows if r.get("group") == "h01-control"]
    max_rss = max(
        (
            r["process_peak_rss_bytes_max"]
            for r in rows
            if r.get("process_peak_rss_bytes_max") is not None
        ),
        default=None,
    )
    return {
        "totalCases": len(rows),
        "largeScaleCases": len(large_scale),
        "controlCases": len(controls),
        "allQualityPassed": bool(rows) and all(r.get("all_passed") for r in rows),
        "allReproducible": bool(rows) and all(r.get("reproducible") for r in rows),
        "nfr2MediumTotal": len(medium),
        "nfr2MediumPassed": sum(1 for r in medium if r.get("nfr2_passed")),
        "nfr2MediumFailedCases": [r["case"] for r in medium if r.get("nfr2_passed") is False],
        "nfr2HugeTotal": len(huge),
        "nfr2HugePassed": sum(1 for r in huge if r.get("nfr2_passed")),
        "nfr2HugeFailedCases": [r["case"] for r in huge if r.get("nfr2_passed") is False],
        "nfr2ControlMediumFailedCases": [
            r["case"]
            for r in controls
            if r.get("nfr2_limit_seconds") is not None and r.get("nfr2_passed") is False
        ],
        "nfr2OverallPassed": (
            len(large_scale) == 24
            and all(r.get("nfr2_passed") is True for r in large_scale)
            and all(
                r.get("nfr2_passed") is True
                for r in controls
                if r.get("nfr2_limit_seconds") is not None
            )
        ),
        "nfr3MaxPeakRssBytes": max_rss,
        "nfr3MaxPeakRssMiB": round(max_rss / (1024 * 1024), 3) if max_rss is not None else None,
        "nfr3OverallPassed": bool(rows) and all(r.get("nfr3_passed_gib") is True for r in rows),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("nfr", "profile"), default="nfr")
    parser.add_argument("--record", type=Path, default=DEFAULT_RECORD)
    parser.add_argument("--work", type=Path, default=DEFAULT_WORK)
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--case", action="append")
    parser.add_argument("--worker", nargs=2, type=Path)
    parser.add_argument("--profile", type=Path)
    args = parser.parse_args(argv)
    if args.worker:
        source, output = args.worker
        print(json.dumps(worker(source, output, args.profile)))
        return 0
    return run_suite(args)


if __name__ == "__main__":
    raise SystemExit(main())
