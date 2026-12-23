"""モデル性能実験（NFR2b・NFR4・NFR5）の統制実行ハーネスと品質判定反映CLI。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

VALID_GROUP_KINDS = ("baseline-blueprint", "buildspec", "small-model-buildspec")
VALID_PROVIDERS = ("openai", "openai-chat", "gemini")
VALID_PRODUCTION_MODES = ("single-use", "reused-production", "library-preparation")
MAX_ALLOWED_TURNS = 3
DEFAULT_CASES_PATH = Path("evaluation/cases/final-evaluation.json")
SKILL_PATH = Path(__file__).resolve().parents[1] / ".agents/skills/minecraft-blueprint/SKILL.md"

HttpTransport = Callable[[str, dict[str, str], bytes, float], tuple[int, bytes]]
ToolRunner = Callable[[str, Path, Path, str, int], dict[str, Any]]
AssetPreparer = Callable[[str, dict[str, Any]], dict[str, Any]]
DisplayMeasurer = Callable[[Path, Path, dict[str, Any]], dict[str, Any]]


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _sanitize_secrets(text: str, secrets: list[str]) -> str:
    cleaned = text
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def _validate_manifest(manifest: Any) -> dict[str, Any]:
    if not isinstance(manifest, dict) or manifest.get("schemaVersion") != 1:
        raise ValueError("manifest は schemaVersion=1 のオブジェクトである必要があります")
    experiment_id = manifest.get("experimentId")
    if not isinstance(experiment_id, str) or not experiment_id.strip():
        raise ValueError("manifest.experimentId は空でない文字列が必要です")
    production_mode = manifest.get("productionMode", "single-use")
    if production_mode not in VALID_PRODUCTION_MODES:
        raise ValueError(f"manifest.productionMode が不正です: {production_mode}")
    max_turns = manifest.get("maxTurns", MAX_ALLOWED_TURNS)
    if (
        isinstance(max_turns, bool)
        or not isinstance(max_turns, int)
        or not (1 <= max_turns <= MAX_ALLOWED_TURNS)
    ):
        raise ValueError(f"manifest.maxTurns は 1〜{MAX_ALLOWED_TURNS} の整数が必要です")
    max_total_calls = manifest.get("maxTotalCalls")
    if (
        isinstance(max_total_calls, bool)
        or not isinstance(max_total_calls, int)
        or max_total_calls <= 0
    ):
        raise ValueError("manifest.maxTotalCalls は 1 以上の整数が必要です")
    max_total_cost = manifest.get("maxTotalCost")
    if (
        isinstance(max_total_cost, bool)
        or not isinstance(max_total_cost, (int, float))
        or not math.isfinite(max_total_cost)
        or max_total_cost <= 0
    ):
        raise ValueError("manifest.maxTotalCost は 0 より大きい数値が必要です")
    currency = manifest.get("currency", "USD")
    if not isinstance(currency, str) or not currency.strip():
        raise ValueError("manifest.currency は空でない文字列が必要です")
    groups = manifest.get("groups")
    if not isinstance(groups, list) or not groups:
        raise ValueError("manifest.groups は 1 件以上の配列が必要です")
    seen_groups: set[str] = set()
    for idx, group in enumerate(groups):
        prefix = f"manifest.groups[{idx}]"
        if not isinstance(group, dict):
            raise ValueError(f"{prefix} はオブジェクトである必要があります")
        gid = group.get("comparisonGroupId")
        if not isinstance(gid, str) or not gid.strip() or gid in seen_groups:
            raise ValueError(f"{prefix}.comparisonGroupId は重複しない文字列が必要です")
        seen_groups.add(gid)
        if group.get("kind") not in VALID_GROUP_KINDS:
            raise ValueError(f"{prefix}.kind は {VALID_GROUP_KINDS} のいずれかが必要です")
        if group.get("provider") not in VALID_PROVIDERS:
            raise ValueError(f"{prefix}.provider は {VALID_PROVIDERS} のいずれかが必要です")
        for key in ("endpoint", "apiKeyEnv", "model", "effort"):
            val = group.get(key)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"{prefix}.{key} は空でない文字列が必要です")
    tasks = manifest.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("manifest.tasks は 1 件以上の配列が必要です")
    for idx, task in enumerate(tasks):
        prefix = f"manifest.tasks[{idx}]"
        if not isinstance(task, dict):
            raise ValueError(f"{prefix} はオブジェクトである必要があります")
        if not isinstance(task.get("caseId"), str) or not task["caseId"]:
            raise ValueError(f"{prefix}.caseId が必要です")
        if not isinstance(task.get("scale"), str) or not task["scale"]:
            raise ValueError(f"{prefix}.scale が必要です")
        seed = task.get("seed")
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise ValueError(f"{prefix}.seed は整数が必要です")
    return manifest


def _load_cases(cases_path: Path) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    doc = json.loads(cases_path.read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or not isinstance(doc.get("cases"), list):
        raise ValueError("固定課題ファイルに cases 配列がありません")
    by_id: dict[str, dict[str, Any]] = {}
    for case in doc["cases"]:
        if isinstance(case, dict) and isinstance(case.get("id"), str):
            by_id[case["id"]] = case
    return doc, by_id


def _build_prompt(
    case: dict[str, Any],
    scale: str,
    dimensions: list[int],
    seed: int,
    group_kind: str,
    minecraft_version: str,
    feedback: str | None,
) -> str:
    reqs = "\n".join(f"- {item}" for item in case.get("requirements", []))
    target_format = (
        "Blueprint JSON (formatVersion=1, operations配列)"
        if group_kind == "baseline-blueprint"
        else "BuildSpec JSON (formatVersion=1, archetype/style/features/size等)"
    )
    lines = [
        f"課題ID: {case['id']}",
        f"要求: {case['task']}",
        f"Minecraft版: {minecraft_version}",
        f"規模: {scale} ({dimensions[0]}x{dimensions[1]}x{dimensions[2]})",
        f"seed: {seed}",
        "必須条件:",
        reqs,
        f"出力形式: {target_format} のみをJSONで返すこと。",
    ]
    if group_kind != "baseline-blueprint":
        lines.extend(["BuildSpec用Skill文書:", SKILL_PATH.read_text(encoding="utf-8")])
    if feedback:
        lines.append("前回の機械検証エラーを修正すること:")
        lines.append(feedback)
    return "\n".join(lines)


def _default_http_transport(
    url: str, headers: dict[str, str], body: bytes, timeout: float
) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        payload = exc.read() if exc.fp is not None else b""
        return exc.code, payload


def _build_provider_request(
    group: dict[str, Any], prompt: str, api_key: str
) -> tuple[str, dict[str, str], bytes]:
    provider = group["provider"]
    endpoint = group["endpoint"]
    model = group["model"]
    effort = group["effort"]
    headers = {"Content-Type": "application/json"}
    if provider == "openai":
        headers["Authorization"] = f"Bearer {api_key}"
        payload: dict[str, Any] = {
            "model": model,
            "input": prompt,
            "reasoning": {"effort": effort},
        }
    elif provider == "openai-chat":
        headers["Authorization"] = f"Bearer {api_key}"
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "reasoning_effort": effort,
        }
    elif provider == "gemini":
        if group.get("authType", "api-key") == "bearer":
            headers["Authorization"] = f"Bearer {api_key}"
            if group.get("userProject"):
                headers["x-goog-user-project"] = group["userProject"]
        else:
            headers["x-goog-api-key"] = api_key
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        }
    else:
        raise ValueError(f"未対応の provider です: {provider}")
    return endpoint, headers, json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _extract_provider_response(
    provider: str, payload: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    text = ""
    usage_info: dict[str, Any] = {
        "inputTokens": None,
        "outputTokens": None,
        "providerTotalTokens": None,
        "cachedInputTokens": None,
        "imageTokens": None,
        "cost": None,
    }
    if provider == "openai":
        if isinstance(payload.get("output_text"), str):
            text = payload["output_text"]
        elif isinstance(payload.get("output"), list):
            parts: list[str] = []
            for item in payload["output"]:
                if isinstance(item, dict) and isinstance(item.get("content"), list):
                    for content in item["content"]:
                        if isinstance(content, dict) and isinstance(content.get("text"), str):
                            parts.append(content["text"])
            text = "\n".join(parts)
        usage = payload.get("usage")
        if isinstance(usage, dict):
            usage_info["inputTokens"] = _as_int_or_none(usage.get("input_tokens"))
            usage_info["outputTokens"] = _as_int_or_none(usage.get("output_tokens"))
            usage_info["providerTotalTokens"] = _as_int_or_none(usage.get("total_tokens"))
            details = usage.get("input_tokens_details")
            if isinstance(details, dict):
                usage_info["cachedInputTokens"] = _as_int_or_none(details.get("cached_tokens"))
                usage_info["imageTokens"] = _as_int_or_none(details.get("image_tokens"))
            usage_info["cost"] = _as_float_or_none(usage.get("cost"))
    elif provider == "openai-chat":
        choices = payload.get("choices")
        if isinstance(choices, list) and choices:
            message = choices[0].get("message", {})
            if isinstance(message, dict) and isinstance(message.get("content"), str):
                text = message["content"]
        usage = payload.get("usage")
        if isinstance(usage, dict):
            usage_info["inputTokens"] = _as_int_or_none(usage.get("prompt_tokens"))
            usage_info["outputTokens"] = _as_int_or_none(usage.get("completion_tokens"))
            usage_info["providerTotalTokens"] = _as_int_or_none(usage.get("total_tokens"))
            details = usage.get("prompt_tokens_details")
            if isinstance(details, dict):
                usage_info["cachedInputTokens"] = _as_int_or_none(details.get("cached_tokens"))
                usage_info["imageTokens"] = _as_int_or_none(details.get("image_tokens"))
            usage_info["cost"] = _as_float_or_none(usage.get("cost"))
    elif provider == "gemini":
        candidates = payload.get("candidates")
        if isinstance(candidates, list) and candidates:
            parts_list = candidates[0].get("content", {}).get("parts", [])
            if isinstance(parts_list, list):
                text = "\n".join(
                    p["text"]
                    for p in parts_list
                    if isinstance(p, dict) and p.get("thought") is not True
                    and isinstance(p.get("text"), str)
                )
        usage = payload.get("usageMetadata")
        if isinstance(usage, dict):
            usage_info["inputTokens"] = _as_int_or_none(usage.get("promptTokenCount"))
            usage_info["outputTokens"] = _as_int_or_none(usage.get("candidatesTokenCount"))
            thoughts = _as_int_or_none(usage.get("thoughtsTokenCount"))
            if usage_info["outputTokens"] is not None and thoughts is not None:
                usage_info["outputTokens"] += thoughts
            usage_info["providerTotalTokens"] = _as_int_or_none(usage.get("totalTokenCount"))
            usage_info["cachedInputTokens"] = _as_int_or_none(usage.get("cachedContentTokenCount"))
            details = usage.get("promptTokensDetails")
            if isinstance(details, list):
                img_tokens = sum(
                    item["tokenCount"]
                    for item in details
                    if isinstance(item, dict)
                    and item.get("modality") == "IMAGE"
                    and isinstance(item.get("tokenCount"), int)
                )
                has_image = any(
                    isinstance(item, dict) and item.get("modality") == "IMAGE" for item in details
                )
                if has_image:
                    usage_info["imageTokens"] = img_tokens
    return text, usage_info


def _as_int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _as_float_or_none(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return float(value)


def _extract_json_payload(text: str) -> dict[str, Any]:
    stripped = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", stripped, flags=re.DOTALL)
    candidate = fence.group(1) if fence else stripped
    parsed = json.loads(candidate)
    if not isinstance(parsed, dict):
        raise ValueError("モデル出力は JSON オブジェクトである必要があります")
    return parsed


def _estimate_cost(
    usage_info: dict[str, Any], pricing: dict[str, Any] | None, currency: str
) -> dict[str, Any]:
    if usage_info.get("cost") is not None:
        return {
            "value": round(float(usage_info["cost"]), 8),
            "unit": currency,
            "currency": currency,
            "status": "measured",
        }
    if not isinstance(pricing, dict):
        return {
            "value": None,
            "unit": "currency",
            "currency": None,
            "status": "not-collected",
            "reason": "公式費用と単価表が未設定",
        }
    inp = usage_info.get("inputTokens")
    out = usage_info.get("outputTokens")
    if inp is None or out is None:
        return {
            "value": None,
            "unit": "currency",
            "currency": None,
            "status": "not-collected",
            "reason": "実測トークン数が不足しているため費用を算出できない",
        }
    cached = usage_info.get("cachedInputTokens") or 0
    non_cached = max(0, inp - cached)
    in_rate = float(pricing.get("inputPerMillion", 0.0))
    out_rate = float(pricing.get("outputPerMillion", 0.0))
    cached_rate = float(pricing.get("cachedInputPerMillion", in_rate))
    estimated = (non_cached * in_rate + cached * cached_rate + out * out_rate) / 1_000_000.0
    return {
        "value": round(estimated, 8),
        "unit": currency,
        "currency": currency,
        "status": "estimated",
    }


def _token_metric(value: int | None, reason: str, included_in: str | None = None) -> dict[str, Any]:
    if value is None:
        metric: dict[str, Any] = {
            "value": None,
            "unit": "token",
            "status": "not-collected",
            "reason": reason,
        }
    else:
        metric = {"value": value, "unit": "token", "status": "measured"}
    if included_in is not None:
        metric["includedIn"] = included_in
    return metric


def _default_tool_runner(
    group_kind: str,
    input_path: Path,
    output_dir: Path,
    minecraft_version: str,
    seed: int,
) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    start = time.perf_counter()
    if group_kind == "baseline-blueprint":
        val = subprocess.run(
            [
                sys.executable,
                "-m",
                "mcblueprint",
                "validate",
                str(input_path),
                "--minecraft-version",
                minecraft_version,
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if val.returncode != 0:
            elapsed = time.perf_counter() - start
            return {
                "ok": False,
                "generationSeconds": round(elapsed, 6),
                "artifactPath": None,
                "error": (val.stdout or val.stderr).strip() or f"validate exit={val.returncode}",
            }
        out_file = output_dir / f"{input_path.stem}.schem"
        bld = subprocess.run(
            [
                sys.executable,
                "-m",
                "mcblueprint",
                "build",
                str(input_path),
                "-o",
                str(out_file),
                "--seed",
                str(seed),
                "--minecraft-version",
                minecraft_version,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        elapsed = time.perf_counter() - start
        if bld.returncode != 0:
            return {
                "ok": False,
                "generationSeconds": round(elapsed, 6),
                "artifactPath": None,
                "error": (bld.stdout or bld.stderr).strip() or f"build exit={bld.returncode}",
            }
        return {
            "ok": True,
            "generationSeconds": round(elapsed, 6),
            "artifactPath": out_file,
            "viewerSourcePath": out_file,
            "error": None,
        }
    out_file = output_dir / f"{input_path.stem}.schem"
    mk = subprocess.run(
        [
            sys.executable,
            "-m",
            "mcblueprint",
            "make",
            str(input_path),
            "-o",
            str(out_file),
            "--seed",
            str(seed),
            "--set",
            "preview.enabled=false",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    elapsed = time.perf_counter() - start
    if mk.returncode != 0:
        return {
            "ok": False,
            "generationSeconds": round(elapsed, 6),
            "artifactPath": out_file if out_file.exists() else None,
            "error": (mk.stdout or mk.stderr).strip() or f"make exit={mk.returncode}",
        }
    return {
        "ok": True,
        "generationSeconds": round(elapsed, 6),
        "artifactPath": out_file,
        "viewerSourcePath": out_file,
        "error": None,
    }


def _default_asset_preparer(
    minecraft_version: str, asset_options: dict[str, Any]
) -> dict[str, Any]:
    from mcblueprint.assets import _cache_root, ensure_assets

    cache_manifest = _cache_root() / "assets" / minecraft_version / "manifest.json"
    cache_hit = cache_manifest.is_file()
    start = time.perf_counter()
    try:
        assets_dir = ensure_assets(minecraft_version, asset_options)
    except Exception as exc:
        return {
            "ok": False,
            "assetSeconds": None,
            "cacheHit": cache_hit,
            "assetsDir": None,
            "reason": str(exc),
        }
    elapsed = time.perf_counter() - start
    return {
        "ok": True,
        "assetSeconds": round(elapsed, 6),
        "cacheHit": cache_hit,
        "assetsDir": assets_dir,
        "reason": None,
    }


def _default_display_measurer(
    source_path: Path, assets_dir: Path, viewer_options: dict[str, Any]
) -> dict[str, Any]:
    from mcblueprint.render import _playwright

    try:
        playwright_factory = _playwright()
    except Exception as exc:
        return {
            "ok": False,
            "firstDisplaySeconds": None,
            "chromiumVersion": None,
            "webglRenderer": None,
            "reason": str(exc),
        }
    gpu = str(viewer_options.get("gpu", "swiftshader"))
    preset = str(viewer_options.get("preset", "vanilla"))
    timeout_seconds = float(viewer_options.get("timeoutSeconds", 60))
    software = gpu == "swiftshader"
    try:
        return _measure_display(
            source_path, assets_dir, playwright_factory, preset, timeout_seconds, software
        )
    except Exception as exc:
        return {
            "ok": False,
            "firstDisplaySeconds": None,
            "chromiumVersion": None,
            "webglRenderer": None,
            "reason": str(exc),
        }


def _measure_display(
    source_path, assets_dir, playwright_factory, preset, timeout_seconds, software
):
    from mcblueprint.render import PROBE, READY, SWIFTSHADER_ARGS, VIEWPORT
    from mcblueprint.viewer_input import prepare_input
    from mcblueprint.viewer_server import ViewerServer

    with tempfile.TemporaryDirectory(prefix="mcb-eval-viewer-") as tmp:
        prepared = prepare_input(source_path, output=Path(tmp) / "prepared")
        server = ViewerServer(prepared, assets_dir)
        server.start()
        try:
            async def _measure() -> dict[str, Any]:
                async with playwright_factory() as pw:
                    browser = await pw.chromium.launch(
                        channel="chromium",
                        headless=True,
                        chromium_sandbox=True,
                        args=SWIFTSHADER_ARGS if software else [],
                    )
                    try:
                        context = await browser.new_context(
                            viewport=VIEWPORT,
                            device_scale_factor=1,
                            service_workers="block",
                        )
                        try:
                            page = await context.new_page()
                            renderer = await page.evaluate(PROBE)
                            version = browser.version
                            query = urlencode({"still": "iso", "preset": preset})
                            url = f"{server.origin}/?{query}#token={server.token}"
                            t0 = time.perf_counter()
                            timeout_ms = int(timeout_seconds * 1000)
                            await page.goto(
                                url, wait_until="domcontentloaded", timeout=timeout_ms
                            )
                            await page.wait_for_function(READY, timeout=timeout_ms)
                            elapsed = time.perf_counter() - t0
                            alert = await page.locator('[role="alert"]').all_text_contents()
                            if alert:
                                return {
                                    "ok": False,
                                    "firstDisplaySeconds": None,
                                    "chromiumVersion": version,
                                    "webglRenderer": renderer,
                                    "reason": f"viewer alert: {'; '.join(alert)}",
                                }
                            return {
                                "ok": True,
                                "firstDisplaySeconds": round(elapsed, 6),
                                "chromiumVersion": version,
                                "webglRenderer": renderer,
                                "reason": None,
                            }
                        finally:
                            await context.close()
                    finally:
                        await browser.close()

            return asyncio.run(_measure())
        finally:
            server.close()


def _load_or_init_usage(path: Path) -> dict[str, Any]:
    if path.is_file():
        doc = json.loads(path.read_text(encoding="utf-8"))
        if doc.get("schemaVersion") != 1 or doc.get("recordType") != "usage":
            raise ValueError(f"既存の usage 記録形式が不正です: {path}")
        return doc
    return {"schemaVersion": 1, "recordType": "usage", "attempts": []}


def _load_or_init_timings(path: Path, experiment_id: str) -> dict[str, Any]:
    if path.is_file():
        doc = json.loads(path.read_text(encoding="utf-8"))
        if doc.get("schemaVersion") != 1 or doc.get("recordType") != "nfr2b-timings":
            raise ValueError(f"既存の timing 記録形式が不正です: {path}")
        return doc
    return {
        "schemaVersion": 1,
        "recordType": "nfr2b-timings",
        "experimentId": experiment_id,
        "records": [],
    }


def _existing_totals(attempts: list[dict[str, Any]]) -> tuple[int, float]:
    total_calls = 0
    total_cost = 0.0
    for row in attempts:
        calls = row.get("metrics", {}).get("calls", {}).get("value")
        if isinstance(calls, int):
            total_calls += calls
        cost = row.get("metrics", {}).get("cost", {}).get("value")
        if isinstance(cost, (int, float)) and not isinstance(cost, bool):
            total_cost += float(cost)
    return total_calls, total_cost


def _attempt_id(group_id: str, case_id: str, scale: str, seed: int, turn: int) -> str:
    return f"{group_id}::{case_id}::{scale}::s{seed}::t{turn}"


def _artifact_id(group_id: str, case_id: str, scale: str, seed: int) -> str:
    return f"{group_id}::{case_id}::{scale}::s{seed}"


def run_evaluation(
    manifest: dict[str, Any],
    cases_path: Path,
    output_path: Path,
    timing_output_path: Path | None = None,
    artifacts_dir: Path | None = None,
    transport: HttpTransport = _default_http_transport,
    tool_runner: ToolRunner = _default_tool_runner,
    asset_preparer: AssetPreparer = _default_asset_preparer,
    display_measurer: DisplayMeasurer = _default_display_measurer,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """承認済みマニフェストに従い統制実験を実行し、usageとNFR2b時間記録を原子的に保存する。"""
    _validate_manifest(manifest)
    cases_doc, cases_by_id = _load_cases(cases_path)
    minecraft_version = str(cases_doc.get("minecraftVersion", "1.21.11"))
    scales_map: dict[str, list[int]] = cases_doc.get("scales", {})

    if timing_output_path is None:
        timing_output_path = output_path.with_name(f"{output_path.stem}.timings.json")
    if artifacts_dir is None:
        artifacts_dir = output_path.parent / "artifacts"

    usage_doc = _load_or_init_usage(output_path)
    timing_doc = _load_or_init_timings(timing_output_path, manifest["experimentId"])
    env_map = os.environ if env is None else env

    max_turns = int(manifest.get("maxTurns", MAX_ALLOWED_TURNS))
    max_total_calls = int(manifest["maxTotalCalls"])
    max_total_cost = float(manifest["maxTotalCost"])
    currency = str(manifest.get("currency", "USD"))
    production_mode = str(manifest.get("productionMode", "single-use"))
    timeout_seconds = float(manifest.get("requestTimeoutSeconds", 120.0))
    asset_options = dict(manifest.get("assetOptions", {"download": "false"}))
    viewer_options = dict(manifest.get("viewer", {"gpu": "swiftshader", "preset": "vanilla"}))

    total_calls, total_cost = _existing_totals(usage_doc["attempts"])
    by_attempt_id = {row["attemptId"]: row for row in usage_doc["attempts"]}
    stop_reason: str | None = None
    executed_attempts = 0
    skipped_tasks = 0

    for group in manifest["groups"]:
        if stop_reason is not None:
            break
        group_id = group["comparisonGroupId"]
        group_kind = group["kind"]
        api_key = env_map.get(group["apiKeyEnv"], "")
        if not api_key:
            raise ValueError(f"環境変数 {group['apiKeyEnv']} が設定されていません")
        secrets = [api_key]

        for task in manifest["tasks"]:
            if stop_reason is not None:
                break
            case_id = task["caseId"]
            scale = task["scale"]
            seed = int(task["seed"])
            if case_id not in cases_by_id:
                raise ValueError(f"固定課題に存在しない caseId です: {case_id}")
            if scale not in scales_map:
                raise ValueError(f"固定課題に存在しない scale です: {scale}")
            case = cases_by_id[case_id]
            dimensions = scales_map[scale]

            # 中断再開: 既存ターンを確認し、完了済みならスキップ、途中なら次ターンから再開
            existing_turns: list[tuple[int, dict[str, Any]]] = []
            for turn in range(1, max_turns + 1):
                aid = _attempt_id(group_id, case_id, scale, seed, turn)
                if aid in by_attempt_id:
                    existing_turns.append((turn, by_attempt_id[aid]))
            if existing_turns and (
                existing_turns[-1][1]["result"] == "success"
                or len(existing_turns) >= max_turns
            ):
                skipped_tasks += 1
                continue

            start_turn = (existing_turns[-1][0] + 1) if existing_turns else 1
            prev_attempt_id = existing_turns[-1][1]["attemptId"] if existing_turns else None
            feedback: str | None = (
                existing_turns[-1][1].get("qualityEvidence") if existing_turns else None
            )

            for turn in range(start_turn, max_turns + 1):
                if total_calls >= max_total_calls:
                    stop_reason = f"総呼出し上限({max_total_calls})に到達したため停止"
                    break
                if total_cost >= max_total_cost:
                    stop_reason = f"費用上限({max_total_cost} {currency})に到達したため停止"
                    break

                aid = _attempt_id(group_id, case_id, scale, seed, turn)
                art_id = _artifact_id(group_id, case_id, scale, seed)
                prompt = _build_prompt(
                    case=case,
                    scale=scale,
                    dimensions=dimensions,
                    seed=seed,
                    group_kind=group_kind,
                    minecraft_version=minecraft_version,
                    feedback=feedback,
                )
                url, headers, body = _build_provider_request(group, prompt, api_key)

                attempt_start = time.perf_counter()
                llm_start = time.perf_counter()
                status_code = 0
                raw_response = b""
                call_error: str | None = None
                call_count = 0
                for retry in range(3):
                    try:
                        status_code, raw_response = transport(url, headers, body, timeout_seconds)
                    except Exception as exc:
                        call_error = _sanitize_secrets(str(exc), secrets)
                    call_count += 1
                    total_calls += 1
                    if call_error is not None or status_code != 429 or retry == 2:
                        break
                    if total_calls >= max_total_calls:
                        break
                    time.sleep((20, 40)[retry])
                llm_seconds = round(time.perf_counter() - llm_start, 6)

                usage_info: dict[str, Any] = {
                    "inputTokens": None,
                    "outputTokens": None,
                    "providerTotalTokens": None,
                    "cachedInputTokens": None,
                    "imageTokens": None,
                    "cost": None,
                }
                model_text = ""
                if call_error is None:
                    if status_code < 200 or status_code >= 300:
                        snippet = _sanitize_secrets(
                            raw_response.decode("utf-8", errors="replace")[:300], secrets
                        )
                        call_error = f"HTTP {status_code}: {snippet}"
                    else:
                        try:
                            resp_json = json.loads(raw_response.decode("utf-8"))
                            model_text, usage_info = _extract_provider_response(
                                group["provider"], resp_json
                            )
                        except Exception as exc:
                            call_error = _sanitize_secrets(f"レスポンス解析失敗: {exc}", secrets)

                cost_metric = _estimate_cost(usage_info, group.get("pricing"), currency)
                if isinstance(cost_metric.get("value"), (int, float)):
                    total_cost += float(cost_metric["value"])

                generation_seconds: float | None = None
                asset_seconds: float | None = None
                asset_cache_hit: bool | None = None
                first_display_seconds: float | None = None
                chromium_version: str | None = None
                webgl_renderer: str | None = None
                display_reason: str | None = None
                asset_reason: str | None = None
                result_status = "failure"
                artifact_path: Path | None = None
                quality_evidence = ""

                if call_error is not None:
                    result_status = "interrupted" if status_code == 0 else "failure"
                    quality_evidence = f"API呼出し失敗（未判定）: {call_error}"
                    feedback = call_error
                else:
                    task_dir = artifacts_dir / group_id / case_id / f"{scale}-s{seed}" / f"t{turn}"
                    task_dir.mkdir(parents=True, exist_ok=True)
                    try:
                        parsed_payload = _extract_json_payload(model_text)
                    except Exception as exc:
                        err = _sanitize_secrets(f"JSON抽出失敗: {exc}", secrets)
                        quality_evidence = f"出力JSON解析失敗（未判定）: {err}"
                        feedback = err
                    else:
                        input_name = (
                            "blueprint.json"
                            if group_kind == "baseline-blueprint"
                            else "buildspec.json"
                        )
                        input_path = task_dir / input_name
                        _atomic_write_json(input_path, parsed_payload)
                        tool_res = tool_runner(
                            group_kind, input_path, task_dir, minecraft_version, seed
                        )
                        generation_seconds = tool_res.get("generationSeconds")
                        if not tool_res.get("ok"):
                            err = _sanitize_secrets(str(tool_res.get("error", "検証失敗")), secrets)
                            quality_evidence = f"機械検証失敗（未判定）: {err}"
                            feedback = err
                        else:
                            result_status = "success"
                            artifact_path = Path(tool_res["artifactPath"])
                            quality_evidence = (
                                "機械検証完了（ユーザーによる3D視覚確認待ち。自動accepted禁止）"
                            )
                            asset_res = asset_preparer(minecraft_version, asset_options)
                            asset_seconds = asset_res.get("assetSeconds")
                            asset_cache_hit = asset_res.get("cacheHit")
                            asset_reason = asset_res.get("reason")
                            if asset_res.get("ok") and asset_res.get("assetsDir") is not None:
                                viewer_source = Path(tool_res.get("viewerSourcePath", input_path))
                                disp_res = display_measurer(
                                    viewer_source, Path(asset_res["assetsDir"]), viewer_options
                                )
                                first_display_seconds = disp_res.get("firstDisplaySeconds")
                                chromium_version = disp_res.get("chromiumVersion")
                                webgl_renderer = disp_res.get("webglRenderer")
                                display_reason = disp_res.get("reason")
                            else:
                                display_reason = (
                                    asset_reason or "アセット未準備のため初回表示未計測"
                                )

                elapsed_total = round(time.perf_counter() - attempt_start, 6)
                if (
                    generation_seconds is not None
                    and asset_seconds is not None
                    and first_display_seconds is not None
                ):
                    nfr2b_total: float | None = round(
                        llm_seconds + generation_seconds + asset_seconds + first_display_seconds, 6
                    )
                else:
                    nfr2b_total = None

                nfr2b_entry = {
                    "attemptId": aid,
                    "comparisonGroupId": group_id,
                    "groupKind": group_kind,
                    "taskId": case_id,
                    "scale": scale,
                    "seed": seed,
                    "turn": turn,
                    "model": group["model"],
                    "effort": group["effort"],
                    "productionMode": production_mode,
                    "llmSeconds": llm_seconds,
                    "generationSeconds": generation_seconds,
                    "assetSeconds": asset_seconds,
                    "assetCacheHit": asset_cache_hit,
                    "assetReason": asset_reason,
                    "firstDisplaySeconds": first_display_seconds,
                    "totalSeconds": nfr2b_total,
                    "chromiumVersion": chromium_version,
                    "webglRenderer": webgl_renderer,
                    "displayReason": display_reason,
                }

                artifact_ref: dict[str, str] | None = None
                recorded_artifact_id: str | None = None
                if artifact_path is not None and artifact_path.exists():
                    recorded_artifact_id = art_id
                    digest = _sha256_bytes(artifact_path.read_bytes())
                    artifact_ref = {
                        "kind": "file",
                        "reference": f"{artifact_path.as_posix()}#sha256={digest}",
                    }
                elif artifact_path is not None:
                    recorded_artifact_id = art_id
                    artifact_ref = {"kind": "file", "reference": artifact_path.as_posix()}

                attempt_record = {
                    "attemptId": aid,
                    "comparisonGroupId": group_id,
                    "taskId": case_id,
                    "artifactId": recorded_artifact_id,
                    "model": group["model"],
                    "effort": group["effort"],
                    "result": result_status,
                    "correctsAttemptId": prev_attempt_id,
                    "productionMode": production_mode,
                    "qualityOutcome": "unknown",
                    "qualityEvidence": quality_evidence,
                    "recordedAt": _now_iso(),
                    "source": {
                        "kind": f"api:{group['provider']}",
                        "reference": (
                            f"experiment={manifest['experimentId']};env={group['apiKeyEnv']}"
                        ),
                    },
                    "artifactRef": artifact_ref,
                    "metrics": {
                        "inputTokens": _token_metric(
                            usage_info["inputTokens"], "プロバイダ応答にinputTokensが含まれていない"
                        ),
                        "outputTokens": _token_metric(
                            usage_info["outputTokens"],
                            "プロバイダ応答にoutputTokensが含まれていない",
                        ),
                        "providerTotalTokens": _token_metric(
                            usage_info["providerTotalTokens"],
                            "プロバイダ応答にtotalTokensが含まれていない",
                        ),
                        "imageTokens": _token_metric(
                            usage_info["imageTokens"],
                            "プロバイダ応答にimageTokensが含まれていない",
                            included_in="inputTokens",
                        ),
                        "cachedInputTokens": _token_metric(
                            usage_info["cachedInputTokens"],
                            "プロバイダ応答にcachedInputTokensが含まれていない",
                            included_in="inputTokens",
                        ),
                        "cost": cost_metric,
                        "elapsedSeconds": {
                            "value": elapsed_total,
                            "unit": "second",
                            "status": "measured",
                        },
                        "calls": {"value": call_count, "unit": "call", "status": "measured"},
                        "humanEdits": {
                            "value": None,
                            "unit": "edit",
                            "status": "not-applicable",
                            "reason": "自動統制実行のため人間の手直しなし",
                        },
                    },
                    "nfr2b": nfr2b_entry,
                }

                usage_doc["attempts"].append(attempt_record)
                by_attempt_id[aid] = attempt_record
                timing_doc["records"].append(nfr2b_entry)
                _atomic_write_json(output_path, usage_doc)
                _atomic_write_json(timing_output_path, timing_doc)
                executed_attempts += 1
                prev_attempt_id = aid

                if status_code in (401, 402, 403, 404, 429):
                    stop_reason = f"API呼出しが HTTP {status_code} で失敗したため停止"
                    break
                if result_status == "success":
                    break
                if total_cost >= max_total_cost:
                    stop_reason = f"費用上限({max_total_cost} {currency})に到達したため停止"
                    break

    return {
        "experimentId": manifest["experimentId"],
        "outputPath": str(output_path),
        "timingOutputPath": str(timing_output_path),
        "executedAttempts": executed_attempts,
        "skippedTasks": skipped_tasks,
        "totalCalls": total_calls,
        "totalCost": round(total_cost, 8),
        "stoppedEarly": stop_reason is not None,
        "stopReason": stop_reason,
    }


def update_quality_outcome(
    record_path: Path,
    attempt_id: str,
    outcome: str,
    evidence: str,
    reviewer: str | None = None,
) -> dict[str, Any]:
    """記録済み試行の qualityOutcome と根拠を証跡付きで更新し原子的に保存する。"""
    if outcome not in {"accepted", "rejected"}:
        raise ValueError("outcome は accepted または rejected のみ指定できます")
    if not isinstance(evidence, str) or not evidence.strip():
        raise ValueError("evidence（判定根拠）は空でない文字列が必要です")
    if not record_path.is_file():
        raise ValueError(f"usage 記録ファイルが見つかりません: {record_path}")
    doc = _load_or_init_usage(record_path)
    target = next((row for row in doc["attempts"] if row.get("attemptId") == attempt_id), None)
    if target is None:
        raise ValueError(f"attemptId が見つかりません: {attempt_id}")
    if outcome == "accepted":
        if target.get("result") != "success":
            raise ValueError("accepted にできるのは機械検証成功(result=success)の試行だけです")
        if not target.get("artifactId") or target.get("artifactRef") is None:
            raise ValueError("accepted には artifactId と artifactRef が必要です")
    note = evidence.strip()
    if reviewer and reviewer.strip():
        note = f"[reviewer={reviewer.strip()}] {note}"
    target["qualityOutcome"] = outcome
    target["qualityEvidence"] = note
    target["qualityReviewedAt"] = _now_iso()
    _atomic_write_json(record_path, doc)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="承認済みマニフェストで統制実験を実行する")
    run_parser.add_argument("--manifest", type=Path, required=True, help="実験マニフェストJSON")
    run_parser.add_argument(
        "--cases", type=Path, default=DEFAULT_CASES_PATH, help="固定課題JSONのパス"
    )
    run_parser.add_argument("--output", type=Path, required=True, help="usage.json の出力先")
    run_parser.add_argument(
        "--timing-output", type=Path, default=None, help="NFR2b 4区間時間記録JSONの出力先"
    )
    run_parser.add_argument(
        "--artifacts-dir", type=Path, default=None, help="生成物・入力保存ディレクトリ"
    )

    quality_parser = subparsers.add_parser(
        "set-quality", help="試行の qualityOutcome と証跡を反映する"
    )
    quality_parser.add_argument("--record", type=Path, required=True, help="usage.json のパス")
    quality_parser.add_argument("--attempt-id", required=True, help="対象の attemptId")
    quality_parser.add_argument(
        "--outcome", choices=("accepted", "rejected"), required=True, help="確定した品質判定"
    )
    quality_parser.add_argument("--evidence", required=True, help="視覚確認などの判定根拠")
    quality_parser.add_argument("--reviewer", default=None, help="判定者ID（任意）")

    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
            summary = run_evaluation(
                manifest=manifest,
                cases_path=args.cases,
                output_path=args.output,
                timing_output_path=args.timing_output,
                artifacts_dir=args.artifacts_dir,
            )
            json.dump(summary, sys.stdout, ensure_ascii=False, indent=2)
            print()
            return 0
        updated = update_quality_outcome(
            record_path=args.record,
            attempt_id=args.attempt_id,
            outcome=args.outcome,
            evidence=args.evidence,
            reviewer=args.reviewer,
        )
        json.dump(
            {
                "attemptId": updated["attemptId"],
                "qualityOutcome": updated["qualityOutcome"],
                "qualityEvidence": updated["qualityEvidence"],
                "qualityReviewedAt": updated["qualityReviewedAt"],
            },
            sys.stdout,
            ensure_ascii=False,
            indent=2,
        )
        print()
        return 0
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"モデル性能実験エラー: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
