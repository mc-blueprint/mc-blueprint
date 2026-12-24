"""GCP Vertex AI（Gemini 4 系）による代表 4 課題 × 3 経路実測比較ドライバ。

- 認証は `gcloud auth print-access-token` によるメモリ内 Bearer トークンのみ使用し、
  トークンをログ・ファイル・標準出力・例外メッセージへ一切出力しない。
- `ApiCallGuard` により総呼出回数（既定 48 calls）および推定費用（既定 $15.00 USD）の上限を
  超過前に自動停止する。
- 成功・完了済みケースをディスクへ原子的にチェックポイント保存し、中断再開時に
  完了済みケースを再課金・再実行しない。
"""

from __future__ import annotations

import asyncio
import copy
import io
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcblueprint.assets import ensure_assets
from mcblueprint.errors import BlueprintError
from mcblueprint.evaluation.v2_cases import REPRESENTATIVE_CASES, ComparisonCase
from mcblueprint.evaluation.v2_comparison import (
    VALID_COMPARISON_PATHS,
    ApiCallBlockedError,
    ApiCallGuard,
    ApiCallLimitError,
    ApiCostLimitError,
    ComparisonPath,
    EfficiencyMetrics,
    PathEvaluationResult,
    PhysicsMetrics,
    RepetitionMetrics,
    SizeMetrics,
    VisualEvaluation,
    WorldviewMetrics,
    build_comparison_report,
    evaluate_volume,
)
from mcblueprint.exporters import SchemExporter
from mcblueprint.generator import generate as generate_v1_blueprint
from mcblueprint.importers import read_schematic
from mcblueprint.loader import load_blueprint_dict
from mcblueprint.pipeline import make as run_v1_make
from mcblueprint.render import render as render_viewer_stills
from mcblueprint.v2.auto_state import apply_auto_state
from mcblueprint.v2.block_index import BlockIndex, load_block_index
from mcblueprint.v2.compiler import compile_to_block_volume
from mcblueprint.v2.export import export_v2_scene
from mcblueprint.v2.mcp_server import create_mcp_server
from mcblueprint.v2.repair import apply_repair_patches_to_volume, deserialize_repair_patches
from mcblueprint.v2.state_store import SceneStateStore
from mcblueprint.validator import validate as validate_v1_blueprint
from mcblueprint.viewer_input import prepare_input

DEFAULT_VERTEX_PROJECT = "vlm-connect"
DEFAULT_VERTEX_LOCATION = "global"
DEFAULT_VERTEX_MODEL = "gemini-4-neon"
DEFAULT_VERTEX_EFFORT = "default"
DEFAULT_MAX_API_CALLS = 48
DEFAULT_MAX_COST_USD = 15.0
DEFAULT_V1_MAX_TURNS = 2
DEFAULT_V2_MAX_TURNS = 8

# #285 (evaluation/records/usage.json) と同一の単価表（USD / 1M tokens）
GEMINI_4_NEON_PRICING: dict[str, float] = {
    "inputPerMillion": 3.0,
    "outputPerMillion": 15.0,
    "cachedInputPerMillion": 0.75,
}

RETRYABLE_HTTP_CODES = frozenset({429, 500, 502, 503, 504})
BACKOFF_SECONDS: tuple[float, ...] = (5.0, 15.0, 30.0)
REPO_ROOT = Path(__file__).resolve().parents[3]
SKILL_MD_PATH = REPO_ROOT / ".agents" / "skills" / "minecraft-blueprint" / "SKILL.md"

HttpTransport = Callable[[str, dict[str, str], bytes, float], tuple[int, bytes]]
TokenProvider = Callable[[], str]
SleepFn = Callable[[float], None]


@dataclass(frozen=True, slots=True)
class VertexConfig:
    """Vertex AI Gemini 呼出し設定。"""

    project: str = DEFAULT_VERTEX_PROJECT
    location: str = DEFAULT_VERTEX_LOCATION
    model: str = DEFAULT_VERTEX_MODEL
    effort: str = DEFAULT_VERTEX_EFFORT
    timeout_seconds: float = 720.0
    max_retries: int = 3
    pricing: Mapping[str, float] = field(default_factory=lambda: dict(GEMINI_4_NEON_PRICING))

    @property
    def endpoint_url(self) -> str:
        return (
            f"https://aiplatform.googleapis.com/v1/projects/{self.project}"
            f"/locations/{self.location}/publishers/google/models/{self.model}:generateContent"
        )


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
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
        tmp_path.unlink(missing_ok=True)
        raise


def _sanitize_secrets(text: str, secrets: Sequence[str]) -> str:
    cleaned = text
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def get_gcloud_access_token() -> str:
    """`gcloud auth print-access-token` でアクセストークンをメモリ内取得する。"""
    exe = shutil.which("gcloud") or shutil.which("gcloud.cmd")
    if not exe:
        raise BlueprintError("gcloud CLI が見つかりません。認証環境を確認してください。")
    proc = subprocess.run(
        [exe, "auth", "print-access-token"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise BlueprintError("gcloud auth print-access-token に失敗しました。")
    token = proc.stdout.strip()
    if not token:
        raise BlueprintError("gcloud から空のアクセストークンが返されました。")
    return token


def _default_http_transport(
    url: str, headers: dict[str, str], body: bytes, timeout: float
) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        payload = exc.read() if exc.fp is not None else b""
        return exc.code, payload


def _as_int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def parse_vertex_usage(
    payload: Mapping[str, Any],
    pricing: Mapping[str, float] = GEMINI_4_NEON_PRICING,
) -> dict[str, Any]:
    """Vertex AI generateContent 応答からトークン・実使用 modelVersion・推定費用を抽出する。"""
    model_version = payload.get("modelVersion")
    if not isinstance(model_version, str) or not model_version.strip():
        model_version = None

    usage = payload.get("usageMetadata")
    input_tokens: int | None = None
    output_tokens: int | None = None
    thoughts_tokens: int | None = None
    cached_tokens: int | None = None
    image_tokens: int | None = None

    if isinstance(usage, Mapping):
        input_tokens = _as_int_or_none(usage.get("promptTokenCount"))
        cand_tokens = _as_int_or_none(usage.get("candidatesTokenCount"))
        thoughts_tokens = _as_int_or_none(usage.get("thoughtsTokenCount"))
        if cand_tokens is not None and thoughts_tokens is not None:
            output_tokens = cand_tokens + thoughts_tokens
        elif cand_tokens is not None:
            output_tokens = cand_tokens
        elif thoughts_tokens is not None:
            output_tokens = thoughts_tokens
        cached_tokens = _as_int_or_none(usage.get("cachedContentTokenCount"))
        details = usage.get("promptTokensDetails")
        if isinstance(details, list):
            has_image = any(
                isinstance(item, Mapping) and item.get("modality") == "IMAGE" for item in details
            )
            if has_image:
                image_tokens = sum(
                    item["tokenCount"]
                    for item in details
                    if isinstance(item, Mapping)
                    and item.get("modality") == "IMAGE"
                    and isinstance(item.get("tokenCount"), int)
                )

    estimated_cost: float | None = None
    cost_status: str = "not-collected"
    if input_tokens is not None and output_tokens is not None:
        cached = cached_tokens or 0
        non_cached = max(0, input_tokens - cached)
        in_rate = float(pricing.get("inputPerMillion", 0.0))
        out_rate = float(pricing.get("outputPerMillion", 0.0))
        cached_rate = float(pricing.get("cachedInputPerMillion", in_rate))
        raw_cost = non_cached * in_rate + cached * cached_rate + output_tokens * out_rate
        cost = raw_cost / 1_000_000.0
        if math.isfinite(cost) and cost >= 0:
            estimated_cost = round(cost, 8)
            cost_status = "estimated"

    return {
        "modelVersion": model_version,
        "inputTokens": input_tokens,
        "outputTokens": output_tokens,
        "thoughtsTokens": thoughts_tokens,
        "cachedInputTokens": cached_tokens,
        "imageTokens": image_tokens,
        "estimatedCostUsd": estimated_cost,
        "costStatus": cost_status,
    }


def extract_text_from_vertex_response(payload: Mapping[str, Any]) -> str:
    """Vertex AI 応答の非思考テキストパートを結合して返す。"""
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return ""
    parts = candidates[0].get("content", {}).get("parts", [])
    if not isinstance(parts, list):
        return ""
    return "\n".join(
        part["text"]
        for part in parts
        if isinstance(part, Mapping)
        and part.get("thought") is not True
        and isinstance(part.get("text"), str)
    )


def extract_json_object(text: str) -> dict[str, Any]:
    """モデル出力から JSON オブジェクトを抽出する。"""
    stripped = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", stripped, flags=re.DOTALL)
    candidate = fence.group(1) if fence else stripped
    if not candidate.startswith("{"):
        first = candidate.find("{")
        last = candidate.rfind("}")
        if first != -1 and last > first:
            candidate = candidate[first : last + 1]
    parsed = json.loads(candidate)
    if not isinstance(parsed, dict):
        raise ValueError("モデル出力は JSON オブジェクトである必要があります")
    return parsed


class VertexClient:
    """ApiCallGuard と指数バックオフを備えた Vertex AI Gemini クライアント。"""

    def __init__(
        self,
        config: VertexConfig,
        guard: ApiCallGuard,
        *,
        transport: HttpTransport = _default_http_transport,
        token_provider: TokenProvider = get_gcloud_access_token,
        sleep_fn: SleepFn = time.sleep,
    ) -> None:
        self.config = config
        self.guard = guard
        self._transport = transport
        self._token_provider = token_provider
        self._sleep = sleep_fn
        self._cached_token: str | None = None

    def _get_token(self, *, force_refresh: bool = False) -> str:
        if force_refresh or not self._cached_token:
            self._cached_token = self._token_provider()
        return self._cached_token

    def generate_content(
        self,
        contents: list[dict[str, Any]],
        *,
        system_instruction: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        label: str = "vertex_generate_content",
    ) -> tuple[dict[str, Any], dict[str, Any], int]:
        """generateContent を呼び出し、(応答JSON, usage辞書, 消費呼出回数) を返す。"""
        body_dict: dict[str, Any] = {"contents": contents}
        if system_instruction:
            body_dict["systemInstruction"] = {"parts": [{"text": system_instruction}]}
        if tools:
            body_dict["tools"] = tools
        body = json.dumps(body_dict, ensure_ascii=False).encode("utf-8")

        calls_used = 0
        refreshed_auth = False
        last_error: str | None = None

        for attempt in range(self.config.max_retries + 1):
            token = self._get_token()
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
                "x-goog-user-project": self.config.project,
            }
            self.guard.check_and_consume(label=f"{label}#try{attempt + 1}")
            calls_used += 1

            try:
                status, raw = self._transport(
                    self.config.endpoint_url, headers, body, self.config.timeout_seconds
                )
            except TimeoutError as exc:
                last_error = _sanitize_secrets(str(exc), [token])
                raise BlueprintError(
                    f"Vertex AI タイムアウト ({self.config.timeout_seconds:.0f}s): {last_error}"
                ) from exc
            except Exception as exc:
                last_error = _sanitize_secrets(str(exc), [token])
                if attempt < self.config.max_retries and self.guard.remaining_calls > 0:
                    delay = BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)]
                    self._sleep(delay)
                    continue
                raise BlueprintError(f"Vertex AI 通信エラー: {last_error}") from exc

            if status == 401 and not refreshed_auth and self.guard.remaining_calls > 0:
                refreshed_auth = True
                self._get_token(force_refresh=True)
                continue

            if status in RETRYABLE_HTTP_CODES:
                snippet = _sanitize_secrets(raw.decode("utf-8", errors="replace")[:400], [token])
                last_error = f"HTTP {status}: {snippet}"
                if attempt < self.config.max_retries and self.guard.remaining_calls > 0:
                    delay = BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)]
                    self._sleep(delay)
                    continue
                raise BlueprintError(f"Vertex AI リトライ上限超過: {last_error}")

            if status < 200 or status >= 300:
                snippet = _sanitize_secrets(raw.decode("utf-8", errors="replace")[:600], [token])
                raise BlueprintError(f"Vertex AI HTTP {status}: {snippet}")

            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                raise BlueprintError(f"Vertex AI 応答 JSON の解析に失敗: {exc}") from exc

            usage = parse_vertex_usage(payload, self.config.pricing)
            self.guard.record_cost(usage.get("estimatedCostUsd"))
            return payload, usage, calls_used

        raise BlueprintError(f"Vertex AI 呼出しに失敗しました: {last_error or 'unknown'}")


# --- トークン集計ヘルパー -----------------------------------------------------


class _UsageAccumulator:
    """単一ケース×経路の複数ターンにわたるトークン・費用・呼出回数を合算する。"""

    def __init__(self, effort: str) -> None:
        self.effort = effort
        self.input_tokens: int | None = None
        self.output_tokens: int | None = None
        self.thoughts_tokens: int | None = None
        self.cached_input_tokens: int | None = None
        self.image_tokens: int | None = None
        self.estimated_cost_usd: float | None = None
        self.cost_status: str = "not-collected"
        self.api_calls: int = 0
        self.round_trips: int = 0
        self.error_fix_round_trips: int = 0
        self.actual_model: str | None = None

    def add(self, usage: Mapping[str, Any], calls_used: int, *, is_error_fix: bool = False) -> None:
        self.api_calls += calls_used
        self.round_trips += 1
        if is_error_fix:
            self.error_fix_round_trips += 1
        if usage.get("modelVersion"):
            self.actual_model = str(usage["modelVersion"])
        for attr, key in (
            ("input_tokens", "inputTokens"),
            ("output_tokens", "outputTokens"),
            ("thoughts_tokens", "thoughtsTokens"),
            ("cached_input_tokens", "cachedInputTokens"),
            ("image_tokens", "imageTokens"),
        ):
            val = usage.get(key)
            if isinstance(val, int):
                cur = getattr(self, attr)
                setattr(self, attr, (cur or 0) + val)
        cost = usage.get("estimatedCostUsd")
        if isinstance(cost, (int, float)):
            self.estimated_cost_usd = round((self.estimated_cost_usd or 0.0) + float(cost), 8)
            self.cost_status = "estimated"

    def to_efficiency(self, elapsed_ms: float) -> EfficiencyMetrics:
        mode = "measured" if self.output_tokens is not None else "mock"
        return EfficiencyMetrics(
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            thoughts_tokens=self.thoughts_tokens,
            cached_input_tokens=self.cached_input_tokens,
            image_tokens=self.image_tokens,
            api_calls=self.api_calls,
            round_trips=self.round_trips,
            error_fix_round_trips=self.error_fix_round_trips,
            elapsed_ms=round(elapsed_ms, 2),
            actual_model=self.actual_model,
            actual_effort=self.effort,
            estimated_cost_usd=self.estimated_cost_usd,
            cost_status=self.cost_status,  # type: ignore[arg-type]
            measurement_mode=mode,  # type: ignore[arg-type]
        )


# --- プロンプト & Vertex Function Calling 定義 --------------------------------

_V1_DIRECT_JSON_GUIDE = """Blueprint JSON (formatVersion=1) 仕様要約:
- 必須キー: "formatVersion": 1, "minecraftVersion": "26.4.1", "name": "<名>", "operations": [...]
- 任意キー: "seed": <int>, "size": [w, h, l], "palettes": {...}, "description": "..."
- 未知のトップレベルキーや未知の operation キーは検証エラー。
- 主な operation (必ず "type" キーを使う。"op" ではない):
  - {"type": "set", "position": [x,y,z], "block": "minecraft:..."}
  - {"type": "fill", "from": [x1,y1,z1], "to": [x2,y2,z2], "block": "minecraft:..."}
  - {"type": "box", "from": [x1,y1,z1], "to": [x2,y2,z2], "hollow": true, "block": "..."}
  - {"type": "wall", "from": [x1,y1,z1], "to": [x2,y2,z2], "height": h, "block": "..."}
  - {"type": "floor", "from": [x1,y1,z1], "to": [x2,y2,z2], "block": "..."}
  - {"type": "line", "from": [x1,y1,z1], "to": [x2,y2,z2], "block": "..."}
  - {"type": "circle", "center": [x,y,z], "radius": r, "filled": false, "block": "..."}
  - {"type": "cylinder", "center": [x,y,z], "radius": r, "height": h, "hollow": true, "block": ".."}
  - {"type": "sphere", "center": [x,y,z], "radius": r, "hollow": false, "block": "..."}
  - {"type": "mirror", "axis": "x"|"z", "at": n, "operations": [...]}
  - {"type": "repeat", "count": n, "offset": [dx,dy,dz], "operations": [...]}
- 座標はすべて [0, 0, 0] 以上、指定サイズ以内に収めること。
- JSON オブジェクトのみを出力すること（説明文は不要）。"""

_V2_MCP_SYSTEM_INSTRUCTION = """あなたは Minecraft 建築設計エージェントです。
提供された v2 MCP ツールを使って、要求を満たす高品質な建築・地形を Scene IR v2 で構築し、
物理違反ゼロで export_schematic まで完了してください。

推奨手順:
1. `search_blocks`（allowFantasy=false, version="26.4.1"）や `read_resource` で
   世界観に合う実在ブロック・様式を確認する。
2. `apply_scene`（初回は expectedRevision=0, minecraftVersion="26.4.1",
   physicsPolicy="vanilla_paste"）で Scene IR v2 を構築する。
3. 応答に `violationGroups` が残っている場合は、`apply_repairs`（violationGroupId と
   optionId を指定）または `apply_scene(mode="patch")` で物理違反を 0 件にする。
4. 必要に応じて `inspect_and_render`（modes=["summary"] や ["y_slices"]）で
   寸法・断面・ブロック構成を確認する。
5. `violationGroups` が空になったら、`export_schematic`（formats=[".schem",
   ".scene.json.gz"]）を呼んで出力を確定し、最後に簡潔に完了報告する。

Scene IR v2 スキーマ要約 (`scene` 引数に渡すオブジェクト):
- ルート: `formatVersion: 2`, `minecraftVersion: "26.4.1"`, `seed: <int>`,
  `size: [W, H, D]`, `palette: {"key": "minecraft:block[prop=val]"}`, `nodes: [...]`
- 共通任意キー: `nodeId`, `label`, `role`, `stage`
  ("terrain_base"|"grading_water"|"structure"|"detail_opening"|"surface_layer")
- ノード種別 (`type`):
  - `set`: `position: [x,y,z]`, `palette` または `block`
  - `fill`: `from: [x1,y1,z1]`, `to: [x2,y2,z2]`, `palette` または `block`
  - `replace`: `from`, `to`, `match: ["minecraft:..."]`, `palette` または `block`
  - `carve`: `from`, `to` (任意 `match`)
  - `group`: `origin: [x,y,z]`, `rotation: 0|90|180|270`, `mirror: "x"|"z"`, `children: [...]`
  - `radial_place`: `center: [x,y,z]`, `radius`, `count`,
    `facingMode: "outward"|"inward"|"none"`, `children: [...]`
  - `span_layout`: `origin`, `axis: "x"|"y"|"z"`, `totalLength`, `bayWidth`,
    `separatorWidth`, `cornerStartWidth`, `cornerEndWidth`,
    `remainderPolicy: "reject"|"pad_corners"|"distribute_end_bays"`,
    `cornerStart`, `cornerEnd`, `separatorPost`, `bay`,
    `slotOverrides: {"center"|"first"|"last"|"0": [...]}`
    ※totalLength = cornerStartWidth + cornerEndWidth + N*bayWidth + (N-1)*separatorWidth
  - `tapered_roof`: `footprint: "rect"|"circle"`, `style: "cone"|"pyramid"|"gable"|"hip"`,
    `origin: [x,y,z]`, (rect は `width` & `depth`, circle は `radius`), `overhang`, `height`,
    `ridgeAxis: "x"|"z"`, `materials: {"full": {"palette": "..."}, "stairs": ..., "slab": ...}`
  - `terrain_decl`: `from: [0,0,0]`, `to: [W-1,H-1,D-1]`,
      `kind: "flat"|"hill"|"mountain"|"plateau"|"valley"|"island"`,
    `seed`, `amplitude`, `roughness`,
    `erosion`, `caves`, `waterLevel`, `vegetation`, `overhangs`, `arches`, `mainCave`, `entrances`
  - `surface_layer`: `from`, `to`, `palette` or `block`, `placement: "above"|"replace"`,
    `minY`, `maxY`, `maxSlope`, `requireSkyVisible: true`

注意:
- 全ての座標は [0, 0, 0] 以上、`size` 未満に収めること。
- Nether・End 等のファンタジー系ブロックは使用禁止。
- 最大 8 ターン以内で必ず `export_schematic` まで完了させること。"""


def build_v2_mcp_vertex_tools() -> list[dict[str, Any]]:
    """FastMCP 5 ツール＋リソース参照を Vertex AI Function Calling 定義として返す。"""
    return [
        {
            "functionDeclarations": [
                {
                    "name": "search_blocks",
                    "description": (
                        "色・形状・材質・支持条件・世界観で Minecraft 26.4.1 ブロックを検索する。"
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "version": {"type": "STRING", "description": "Minecraft版 (26.4.1)"},
                            "text": {"type": "STRING", "description": "検索キーワード"},
                            "targetHex": {"type": "STRING", "description": "目標色 #RRGGBB"},
                            "shapes": {
                                "type": "ARRAY",
                                "items": {"type": "STRING"},
                                "description": "full, stairs, slab, wall, fence, pane, door 等",
                            },
                            "materials": {
                                "type": "ARRAY",
                                "items": {"type": "STRING"},
                                "description": "wood, stone, brick, terracotta, glass 等",
                            },
                            "allowFantasy": {
                                "type": "BOOLEAN",
                                "description": "Nether/End 系を許可するか（通常 false）",
                            },
                            "roleHint": {"type": "STRING", "description": "wall, roof, floor 等"},
                            "limit": {"type": "INTEGER", "description": "最大件数 (既定 12)"},
                        },
                    },
                },
                {
                    "name": "apply_scene",
                    "description": "Scene IR v2 を適用・検証する。新規は expectedRevision=0。",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "expectedRevision": {
                                "type": "INTEGER",
                                "description": "期待リビジョン（新規は 0）",
                            },
                            "buildId": {"type": "STRING", "description": "既存ビルドID"},
                            "mode": {
                                "type": "STRING",
                                "enum": ["replace", "patch"],
                                "description": "replace または patch",
                            },
                            "minecraftVersion": {"type": "STRING", "description": "26.4.1"},
                            "physicsPolicy": {
                                "type": "STRING",
                                "enum": ["vanilla_paste", "survival_strict", "creative_display"],
                            },
                            "scene": {
                                "type": "OBJECT",
                                "description": (
                                    "Scene IR v2 ルートオブジェクト "
                                    "(formatVersion, size, palette, nodes 等)"
                                ),
                            },
                            "nodes": {"type": "ARRAY", "items": {"type": "OBJECT"}},
                            "size": {"type": "ARRAY", "items": {"type": "INTEGER"}},
                            "palette": {"type": "OBJECT"},
                            "seed": {"type": "INTEGER"},
                            "patchOps": {
                                "type": "ARRAY",
                                "items": {"type": "OBJECT"},
                                "description": "mode=patch 時の操作配列 [{op, nodeId, node}]",
                            },
                        },
                        "required": ["expectedRevision"],
                    },
                },
                {
                    "name": "apply_repairs",
                    "description": "物理違反グループに対する修復候補を適用して再検証する。",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "buildId": {"type": "STRING"},
                            "expectedRevision": {"type": "INTEGER"},
                            "decisions": {
                                "type": "ARRAY",
                                "items": {
                                    "type": "OBJECT",
                                    "properties": {
                                        "violationGroupId": {"type": "STRING"},
                                        "optionId": {"type": "STRING"},
                                        "removePatchId": {"type": "STRING"},
                                    },
                                },
                            },
                        },
                        "required": ["buildId", "expectedRevision", "decisions"],
                    },
                },
                {
                    "name": "inspect_and_render",
                    "description": "ビルドの要約・Y断面・歩行確認を行う。",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "buildId": {"type": "STRING"},
                            "revision": {"type": "INTEGER"},
                            "modes": {
                                "type": "ARRAY",
                                "items": {
                                    "type": "STRING",
                                    "enum": ["summary", "y_slices", "walkability", "render"],
                                },
                            },
                            "yLevels": {
                                "type": "ARRAY",
                                "items": {"type": "INTEGER"},
                            },
                            "views": {
                                "type": "ARRAY",
                                "items": {
                                    "type": "STRING",
                                    "enum": ["iso", "front", "top", "section"],
                                },
                            },
                            "sectionY": {"type": "INTEGER"},
                            "lighting": {
                                "type": "STRING",
                                "enum": ["vanilla", "inspection"],
                            },
                            "route": {
                                "type": "ARRAY",
                                "items": {"type": "ARRAY", "items": {"type": "INTEGER"}},
                            },
                        },
                        "required": ["buildId"],
                    },
                },
                {
                    "name": "export_schematic",
                    "description": "検証済みビルドを .schem / .scene.json.gz へ書き出す。",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "buildId": {"type": "STRING"},
                            "outputName": {"type": "STRING"},
                            "expectedRevision": {"type": "INTEGER"},
                            "formats": {
                                "type": "ARRAY",
                                "items": {
                                    "type": "STRING",
                                    "enum": [".schem", ".litematic", ".scene.json.gz"],
                                },
                            },
                            "allowUnresolvedViolations": {"type": "BOOLEAN"},
                        },
                        "required": ["buildId", "outputName"],
                    },
                },
                {
                    "name": "read_resource",
                    "description": (
                        "MCP 読み取り専用リソースを取得する。"
                        "例: blueprint://catalog/versions, blueprint://catalog/policies, "
                        "blueprint://catalog/tags, blueprint://patterns/styles/japanese, "
                        "blueprint://patterns/idioms/medieval"
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "uri": {"type": "STRING", "description": "blueprint:// で始まる URI"},
                        },
                        "required": ["uri"],
                    },
                },
            ]
        }
    ]


# --- 3 経路の Vertex AI 実行関数 ----------------------------------------------


def _build_v1_make_prompt(case: ComparisonCase, skill_text: str) -> str:
    w, h, d = case.expected_size
    return "\n".join(
        [
            f"課題ID: {case.case_id}（{case.title}）",
            f"要求: {case.prompt}",
            f"Minecraft版: {case.minecraft_version}",
            f"目標サイズ上限: {w}x{h}x{d}",
            f"seed: {case.seed}",
            f"physicsPolicy: {case.physics_policy} / allowFantasy: {case.allow_fantasy}",
            "出力形式: BuildSpec JSON のみを返すこと（説明文不要）。",
            "参照 Skill 文書 (.agents/skills/minecraft-blueprint/SKILL.md):",
            skill_text,
        ]
    )


def _build_v1_direct_prompt(case: ComparisonCase) -> str:
    w, h, d = case.expected_size
    return "\n".join(
        [
            f"課題ID: {case.case_id}（{case.title}）",
            f"要求: {case.prompt}",
            f"Minecraft版: {case.minecraft_version}",
            f"最大サイズ (size): [{w}, {h}, {d}]",
            f"seed: {case.seed}",
            f"physicsPolicy: {case.physics_policy} / allowFantasy: {case.allow_fantasy}",
            _V1_DIRECT_JSON_GUIDE,
        ]
    )


def run_v1_make_case(
    case: ComparisonCase,
    client: VertexClient,
    *,
    artifact_dir: Path,
    max_turns: int = DEFAULT_V1_MAX_TURNS,
    block_index: BlockIndex | None = None,
    skill_path: Path = SKILL_MD_PATH,
) -> tuple[PathEvaluationResult, dict[str, Any]]:
    """v1_make 経路: BuildSpec JSON 生成 → `mcblueprint make`（最大 2 ターン）。"""
    artifact_dir.mkdir(parents=True, exist_ok=True)
    skill_text = skill_path.read_text(encoding="utf-8") if skill_path.is_file() else ""
    acc = _UsageAccumulator(client.config.effort)
    start = time.monotonic()

    contents: list[dict[str, Any]] = [
        {"role": "user", "parts": [{"text": _build_v1_make_prompt(case, skill_text)}]}
    ]
    last_error: str | None = None
    best_schem: Path | None = None
    best_scene: Path | None = None
    make_code: int | None = None

    for turn in range(1, max_turns + 1):
        payload, usage, calls_used = client.generate_content(
            contents, label=f"{case.case_id}:v1_make:t{turn}"
        )
        acc.add(usage, calls_used, is_error_fix=(turn > 1))
        text = extract_text_from_vertex_response(payload)

        candidates = payload.get("candidates")
        if (
            isinstance(candidates, list)
            and candidates
            and isinstance(candidates[0].get("content"), dict)
        ):
            contents.append(candidates[0]["content"])
        else:
            contents.append({"role": "model", "parts": [{"text": text}]})

        try:
            spec = extract_json_object(text)
            spec.setdefault("minecraftVersion", case.minecraft_version)
            spec_path = artifact_dir / f"{case.case_id}.turn{turn}.buildspec.json"
            spec_text = json.dumps(spec, ensure_ascii=False, indent=2) + "\n"
            spec_path.write_text(spec_text, encoding="utf-8")
            out_schem = artifact_dir / f"{case.case_id}.schem"
            make_res = run_v1_make(
                spec_path,
                output=out_schem,
                overrides=["preview.enabled=false"],
                project_dir=artifact_dir,
                user_config=artifact_dir / "no-user-config.yaml",
            )
            make_code = make_res.code
            if make_res.output.is_file():
                best_schem = make_res.output
                cand_scene = make_res.output.with_name(make_res.output.stem + ".scene.json.gz")
                if cand_scene.is_file():
                    best_scene = cand_scene
            if make_res.code == 0 and best_schem is not None:
                last_error = None
                break
            diag_msg = (
                "; ".join(make_res.diagnostics[:8])
                if make_res.diagnostics
                else f"make exit={make_res.code}"
            )
            last_error = f"mcblueprint make code={make_res.code}: {diag_msg}"
        except Exception as exc:
            last_error = str(exc)

        if turn < max_turns:
            contents.append(
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": (
                                "前回の BuildSpec で以下のエラー・診断が発生しました。"
                                "修正した完全な BuildSpec JSON のみを出力してください:\n"
                                f"{(last_error or '')[:2500]}"
                            )
                        }
                    ],
                }
            )

    elapsed_ms = (time.monotonic() - start) * 1000.0
    eff = acc.to_efficiency(elapsed_ms)

    if best_schem is not None and best_schem.is_file():
        imported = read_schematic(best_schem)
        res = evaluate_volume(
            case,
            "v1_make",
            imported.volume,
            efficiency=eff,
            block_index=block_index,
        )
        return res, {
            "schemPath": str(best_schem),
            "scenePath": str(best_scene) if best_scene else None,
            "makeCode": make_code,
            "makeWarningOrError": last_error,
        }

    return (
        PathEvaluationResult(
            case_id=case.case_id,
            path="v1_make",
            minecraft_version=case.minecraft_version,
            succeeded=False,
            error=last_error or "v1_make failed",
            worldview=None,
            physics=None,
            repetition=None,
            size=None,
            efficiency=eff,
        ),
        {"schemPath": None, "scenePath": None, "makeCode": make_code},
    )


def run_v1_direct_json_case(
    case: ComparisonCase,
    client: VertexClient,
    *,
    artifact_dir: Path,
    max_turns: int = DEFAULT_V1_MAX_TURNS,
    block_index: BlockIndex | None = None,
) -> tuple[PathEvaluationResult, dict[str, Any]]:
    """v1_direct_json 経路: 直接 Blueprint JSON 生成 → validate/build（最大 2 ターン）。"""
    artifact_dir.mkdir(parents=True, exist_ok=True)
    acc = _UsageAccumulator(client.config.effort)
    start = time.monotonic()

    contents: list[dict[str, Any]] = [
        {"role": "user", "parts": [{"text": _build_v1_direct_prompt(case)}]}
    ]
    last_error: str | None = None
    schem_path: Path | None = None
    volume = None

    for turn in range(1, max_turns + 1):
        payload, usage, calls_used = client.generate_content(
            contents, label=f"{case.case_id}:v1_direct_json:t{turn}"
        )
        acc.add(usage, calls_used, is_error_fix=(turn > 1))
        text = extract_text_from_vertex_response(payload)

        candidates = payload.get("candidates")
        if (
            isinstance(candidates, list)
            and candidates
            and isinstance(candidates[0].get("content"), dict)
        ):
            contents.append(candidates[0]["content"])
        else:
            contents.append({"role": "model", "parts": [{"text": text}]})

        try:
            doc = extract_json_object(text)
            doc.setdefault("formatVersion", 1)
            doc.setdefault("minecraftVersion", case.minecraft_version)
            doc.setdefault("name", case.case_id)
            bp_path = artifact_dir / f"{case.case_id}.turn{turn}.blueprint.json"
            bp_text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
            bp_path.write_text(bp_text, encoding="utf-8")

            errors = validate_v1_blueprint(doc)
            if errors:
                msg = "; ".join(f"{e.path}: {e.message}" for e in errors[:10])
                raise BlueprintError(f"Blueprint 検証エラー ({len(errors)}件): {msg}")
            blueprint = load_blueprint_dict(doc)
            volume = generate_v1_blueprint(blueprint, seed=case.seed)
            out_schem = artifact_dir / f"{case.case_id}.schem"
            SchemExporter().export(volume, blueprint, out_schem)
            schem_path = out_schem
            last_error = None
            break
        except Exception as exc:
            last_error = str(exc)
            volume = None

        if turn < max_turns:
            contents.append(
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": (
                                "前回の Blueprint JSON で以下の検証・生成エラーが発生しました。"
                                "修正した完全な Blueprint JSON のみを出力してください:\n"
                                f"{(last_error or '')[:2500]}"
                            )
                        }
                    ],
                }
            )

    elapsed_ms = (time.monotonic() - start) * 1000.0
    eff = acc.to_efficiency(elapsed_ms)

    if volume is not None and schem_path is not None:
        res = evaluate_volume(
            case,
            "v1_direct_json",
            volume,
            efficiency=eff,
            block_index=block_index,
        )
        return res, {"schemPath": str(schem_path), "scenePath": None}

    return (
        PathEvaluationResult(
            case_id=case.case_id,
            path="v1_direct_json",
            minecraft_version=case.minecraft_version,
            succeeded=False,
            error=last_error or "v1_direct_json failed",
            worldview=None,
            physics=None,
            repetition=None,
            size=None,
            efficiency=eff,
        ),
        {"schemPath": None, "scenePath": None},
    )


async def _dispatch_mcp_tool_call(
    server: Any,
    name: str,
    args: Mapping[str, Any],
) -> dict[str, Any]:
    """FastMCP サーバーへツール呼出しまたはリソース読取を実行し JSON 応答を返す。"""
    try:
        if name == "read_resource":
            uri = str(args.get("uri", ""))
            contents = await server.read_resource(uri)
            if isinstance(contents, list) and contents:
                first = contents[0]
                raw_text = (
                    getattr(first, "content", None)
                    or getattr(first, "text", None)
                    or str(first)
                )
                try:
                    return {"uri": uri, "data": json.loads(raw_text)}
                except Exception:
                    return {"uri": uri, "text": str(raw_text)[:4000]}
            return {"uri": uri, "data": None}

        call_res = await server.call_tool(name, dict(args))
        structured = getattr(call_res, "structuredContent", None)
        if isinstance(structured, dict):
            out = copy.deepcopy(structured)
            if getattr(call_res, "isError", False):
                out["isError"] = True
            return out
        # フォールバック: content[0].text を JSON パース
        content_list = getattr(call_res, "content", None) or []
        if content_list:
            first_text = getattr(content_list[0], "text", "")
            try:
                parsed = json.loads(first_text)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                is_err = bool(getattr(call_res, "isError", False))
                return {"text": first_text[:4000], "isError": is_err}
        return {"ok": not bool(getattr(call_res, "isError", False))}
    except Exception as exc:
        return {"isError": True, "error": str(exc)}


def run_v2_mcp_case(
    case: ComparisonCase,
    client: VertexClient,
    *,
    artifact_dir: Path,
    max_turns: int = DEFAULT_V2_MAX_TURNS,
    block_index: BlockIndex | None = None,
) -> tuple[PathEvaluationResult, dict[str, Any]]:
    """v2_mcp 経路: FastMCP 5 ツール＋リソースを Vertex AI Function Calling ループで実行。"""
    artifact_dir.mkdir(parents=True, exist_ok=True)
    state_dir = artifact_dir / "mcp_state"
    export_dir = artifact_dir / "mcp_export"
    server = create_mcp_server(state_dir, export_dir)
    tools = build_v2_mcp_vertex_tools()

    w, h, d = case.expected_size
    user_prompt = "\n".join(
        [
            f"課題ID: {case.case_id}（{case.title}）",
            f"要求: {case.prompt}",
            f"Minecraft版: {case.minecraft_version}",
            f"宣言サイズ上限: [{w}, {h}, {d}]",
            f"seed: {case.seed}",
            f"physicsPolicy: {case.physics_policy} / allowFantasy: {case.allow_fantasy}",
            "上記の要求を満たす建築・地形を v2 MCP ツールで構築し、物理違反 0 件を確認した上で",
            f"export_schematic(outputName='{case.case_id}', "
            "formats=['.schem', '.scene.json.gz']) を実行してください。",
        ]
    )

    acc = _UsageAccumulator(client.config.effort)
    start = time.monotonic()
    contents: list[dict[str, Any]] = [{"role": "user", "parts": [{"text": user_prompt}]}]

    latest_build_id: str | None = None
    latest_revision: int | None = None
    exported_schem: Path | None = None
    exported_scene: Path | None = None
    tool_trace: list[dict[str, Any]] = []
    last_error: str | None = None

    for turn in range(1, max_turns + 1):
        payload, usage, calls_used = client.generate_content(
            contents,
            system_instruction=_V2_MCP_SYSTEM_INSTRUCTION,
            tools=tools,
            label=f"{case.case_id}:v2_mcp:t{turn}",
        )
        acc.add(usage, calls_used, is_error_fix=False)

        candidates = payload.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            last_error = "Vertex AI 応答に candidates がありません"
            break
        model_content = candidates[0].get("content")
        if not isinstance(model_content, dict):
            last_error = "Vertex AI 応答に content がありません"
            break
        contents.append(model_content)

        parts = model_content.get("parts") or []
        fn_calls = [
            part["functionCall"]
            for part in parts
            if isinstance(part, Mapping) and isinstance(part.get("functionCall"), Mapping)
        ]
        if not fn_calls:
            # モデルがツール呼出しを終えて最終応答を返した
            break

        response_parts: list[dict[str, Any]] = []
        for fc in fn_calls:
            fc_name = str(fc.get("name", ""))
            fc_args = fc.get("args") if isinstance(fc.get("args"), Mapping) else {}
            res_dict = asyncio.run(_dispatch_mcp_tool_call(server, fc_name, fc_args))
            tool_trace.append(
                {
                    "turn": turn,
                    "tool": fc_name,
                    "isError": bool(res_dict.get("isError")),
                }
            )
            if fc_name in ("apply_scene", "apply_repairs") and not res_dict.get("isError"):
                if isinstance(res_dict.get("buildId"), str):
                    latest_build_id = res_dict["buildId"]
                if isinstance(res_dict.get("revision"), int):
                    latest_revision = res_dict["revision"]
            if fc_name == "export_schematic" and not res_dict.get("isError"):
                for art in res_dict.get("artifacts", []):
                    if isinstance(art, Mapping) and isinstance(art.get("localPath"), str):
                        p = Path(art["localPath"])
                        if art.get("format") == ".schem" and p.is_file():
                            exported_schem = p
                        elif art.get("format") == ".scene.json.gz" and p.is_file():
                            exported_scene = p

            response_parts.append(
                {
                    "functionResponse": {
                        "name": fc_name,
                        "response": res_dict,
                    }
                }
            )

        contents.append({"role": "user", "parts": response_parts})
        if exported_schem is not None and exported_scene is not None:
            # 既に出力完了していれば追加ターンを消費せず終了できる
            break

    elapsed_ms = (time.monotonic() - start) * 1000.0
    eff = acc.to_efficiency(elapsed_ms)

    # 最終状態を SceneStateStore から復元して共通メトリクス評価・出力保全
    if latest_build_id is not None and latest_revision is not None:
        try:
            store = SceneStateStore(state_dir)
            state = store.load(latest_build_id, latest_revision)
            if state is None:
                raise BlueprintError("MCP 保存状態の読込に失敗しました")
            compiled, volume = compile_to_block_volume(state.scene)
            if state.repair_patches:
                patches = deserialize_repair_patches(state.repair_patches)
                apply_repair_patches_to_volume(volume, patches)
            apply_auto_state(volume, version=case.minecraft_version)

            final_schem = artifact_dir / f"{case.case_id}.schem"
            final_scene = artifact_dir / f"{case.case_id}.scene.json.gz"
            if exported_schem is not None and exported_schem.is_file():
                shutil.copy2(exported_schem, final_schem)
            if exported_scene is not None and exported_scene.is_file():
                shutil.copy2(exported_scene, final_scene)
            if not final_schem.is_file() or not final_scene.is_file():
                export_v2_scene(
                    compiled,
                    verified_volume=volume,
                    name=case.case_id,
                    lighting="inspection",
                    schem_path=final_schem,
                    scene_path=final_scene,
                )

            declared_size = (
                (compiled.scene.size.x, compiled.scene.size.y, compiled.scene.size.z)
                if compiled.scene.size is not None
                else case.expected_size
            )
            res = evaluate_volume(
                case,
                "v2_mcp",
                volume,
                efficiency=eff,
                compiled=compiled,
                declared_size=declared_size,
                block_index=block_index,
            )
            return res, {
                "schemPath": str(final_schem),
                "scenePath": str(final_scene),
                "buildId": latest_build_id,
                "revision": latest_revision,
                "exportedByModel": exported_schem is not None,
                "toolTrace": tool_trace,
            }
        except Exception as exc:
            last_error = str(exc)

    return (
        PathEvaluationResult(
            case_id=case.case_id,
            path="v2_mcp",
            minecraft_version=case.minecraft_version,
            succeeded=False,
            error=last_error or "v2_mcp: 有効なシーンが構築されませんでした",
            worldview=None,
            physics=None,
            repetition=None,
            size=None,
            efficiency=eff,
        ),
        {
            "schemPath": None,
            "scenePath": None,
            "toolTrace": tool_trace,
        },
    )


# --- チェックポイント直列化・復元 --------------------------------------------


def _result_from_dict(data: Mapping[str, Any]) -> PathEvaluationResult:
    wv_raw = data.get("worldview")
    wv = (
        WorldviewMetrics(
            allow_fantasy=bool(wv_raw["allowFantasy"]),
            disallowed_block_types=tuple(wv_raw["disallowedBlockTypes"]),
            disallowed_block_type_count=int(wv_raw["disallowedBlockTypeCount"]),
            disallowed_cell_count=int(wv_raw["disallowedCellCount"]),
            per_block_counts=dict(wv_raw.get("perBlockCounts", {})),
        )
        if isinstance(wv_raw, Mapping)
        else None
    )
    phy_raw = data.get("physics")
    phy = (
        PhysicsMetrics(
            policy=phy_raw["policy"],
            checked_cells=int(phy_raw["checkedCells"]),
            violation_group_count=int(phy_raw["violationGroupCount"]),
            violation_cell_count=int(phy_raw["violationCellCount"]),
            is_valid=bool(phy_raw["isValid"]),
            unverified_scope_count=int(phy_raw["unverifiedScopeCount"]),
            violation_codes=dict(phy_raw.get("violationCodes", {})),
        )
        if isinstance(phy_raw, Mapping)
        else None
    )
    rep_raw = data.get("repetition")
    rep = (
        RepetitionMetrics(
            mode=str(rep_raw["mode"]),
            applicable=bool(rep_raw["applicable"]),
            drift_count=int(rep_raw["driftCount"]),
            span_diagnostic_errors=int(rep_raw["spanDiagnosticErrors"]),
            slot_mismatch_count=int(rep_raw["slotMismatchCount"]),
            symmetry_mismatch_cells=int(rep_raw["symmetryMismatchCells"]),
            symmetry_ratio=rep_raw.get("symmetryRatio"),
            details=tuple(rep_raw.get("details", ())),
        )
        if isinstance(rep_raw, Mapping)
        else None
    )
    sz_raw = data.get("size")
    sz = (
        SizeMetrics(
            declared_size=(
                tuple(sz_raw["declaredSize"])
                if sz_raw.get("declaredSize") is not None
                else None
            ),
            actual_size=tuple(sz_raw["actualSize"]),
            non_air_cells=int(sz_raw["nonAirCells"]),
            size_mismatch=bool(sz_raw["sizeMismatch"]),
        )
        if isinstance(sz_raw, Mapping)
        else None
    )
    eff_raw = data["efficiency"]
    eff = EfficiencyMetrics(
        input_tokens=eff_raw.get("inputTokens"),
        output_tokens=eff_raw.get("outputTokens"),
        thoughts_tokens=eff_raw.get("thoughtsTokens"),
        cached_input_tokens=eff_raw.get("cachedInputTokens"),
        cache_creation_tokens=eff_raw.get("cacheCreationTokens"),
        image_tokens=eff_raw.get("imageTokens"),
        api_calls=eff_raw.get("apiCalls"),
        round_trips=eff_raw.get("roundTrips"),
        error_fix_round_trips=eff_raw.get("errorFixRoundTrips"),
        elapsed_ms=eff_raw.get("elapsedMs"),
        actual_model=eff_raw.get("actualModel"),
        actual_effort=eff_raw.get("actualEffort"),
        estimated_cost_usd=eff_raw.get("estimatedCostUsd"),
        cost_status=eff_raw.get("costStatus"),
        measurement_mode=eff_raw.get("measurementMode", "mock"),
    )
    return PathEvaluationResult(
        case_id=str(data["caseId"]),
        path=data["path"],
        minecraft_version=str(data["minecraftVersion"]),
        succeeded=bool(data["succeeded"]),
        error=data.get("error"),
        worldview=wv,
        physics=phy,
        repetition=rep,
        size=sz,
        efficiency=eff,
    )


def summarize_usage(
    results: Sequence[PathEvaluationResult],
    *,
    total_api_calls: int,
    total_cost_usd: float,
    stop_reason: str | None = None,
) -> dict[str, Any]:
    """全ケースの消費実績サマリを作成する。"""
    in_tok = sum(r.efficiency.input_tokens or 0 for r in results)
    out_tok = sum(r.efficiency.output_tokens or 0 for r in results)
    th_tok = sum(r.efficiency.thoughts_tokens or 0 for r in results)
    cached_tok = sum(r.efficiency.cached_input_tokens or 0 for r in results)
    img_tok = sum(r.efficiency.image_tokens or 0 for r in results)
    models = sorted({r.efficiency.actual_model for r in results if r.efficiency.actual_model})
    return {
        "totalApiCalls": total_api_calls,
        "totalInputTokens": in_tok,
        "totalOutputTokens": out_tok,
        "totalThoughtsTokens": th_tok,
        "totalCachedInputTokens": cached_tok,
        "totalImageTokens": img_tok,
        "totalEstimatedCostUsd": round(total_cost_usd, 6),
        "costStatus": "estimated",
        "observedModelVersions": models,
        "stopReason": stop_reason,
    }


def run_vertex_comparison_experiment(
    *,
    experiment_id: str,
    preserved_dir: Path,
    cases: Sequence[ComparisonCase] = REPRESENTATIVE_CASES,
    paths: Sequence[ComparisonPath] = VALID_COMPARISON_PATHS,
    config: VertexConfig | None = None,
    guard: ApiCallGuard | None = None,
    transport: HttpTransport = _default_http_transport,
    token_provider: TokenProvider = get_gcloud_access_token,
    sleep_fn: SleepFn = time.sleep,
    v1_max_turns: int = DEFAULT_V1_MAX_TURNS,
    v2_max_turns: int = DEFAULT_V2_MAX_TURNS,
    retry_failed: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """代表課題 × 3 経路を直列実行し、チェックポイント保全しつつ比較レポートを返す。"""
    cfg = config or VertexConfig()
    preserved_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_path = preserved_dir / "checkpoint.json"

    # 既存チェックポイントの復元（成功済みケースは再課金・再実行しない）
    checkpoint: dict[str, Any] = {
        "schemaVersion": 1,
        "experimentId": experiment_id,
        "updatedAt": _now_iso(),
        "totalApiCalls": 0,
        "totalEstimatedCostUsd": 0.0,
        "entries": {},
    }
    if checkpoint_path.is_file():
        loaded = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict) and isinstance(loaded.get("entries"), dict):
            checkpoint = loaded

    restored_calls = int(checkpoint.get("totalApiCalls", 0))
    restored_cost = float(checkpoint.get("totalEstimatedCostUsd", 0.0))

    active_guard = guard or ApiCallGuard(
        allow_api_call=False,
        max_calls=0,
        max_cost_usd=DEFAULT_MAX_COST_USD,
        initial_calls=restored_calls,
        initial_cost_usd=restored_cost,
    )
    if guard is not None:
        # チェックポイントの累計消費を引き継ぐ
        active_guard.call_count = max(active_guard.call_count, restored_calls)
        active_guard.spent_cost_usd = max(active_guard.spent_cost_usd, restored_cost)

    client = VertexClient(
        cfg,
        active_guard,
        transport=transport,
        token_provider=token_provider,
        sleep_fn=sleep_fn,
    )
    block_index = load_block_index(cases[0].minecraft_version) if cases else None
    stop_reason: str | None = None
    entries: dict[str, dict[str, Any]] = checkpoint["entries"]

    for case in cases:
        if stop_reason is not None:
            break
        for path in paths:
            if stop_reason is not None:
                break
            key = f"{case.case_id}::{path}"
            existing = entries.get(key)
            if existing is not None:
                prev_succeeded = bool(existing.get("result", {}).get("succeeded"))
                if prev_succeeded or not retry_failed:
                    continue

            case_art_dir = preserved_dir / case.case_id / path
            try:
                if path == "v1_make":
                    res, art_meta = run_v1_make_case(
                        case,
                        client,
                        artifact_dir=case_art_dir,
                        max_turns=v1_max_turns,
                        block_index=block_index,
                    )
                elif path == "v1_direct_json":
                    res, art_meta = run_v1_direct_json_case(
                        case,
                        client,
                        artifact_dir=case_art_dir,
                        max_turns=v1_max_turns,
                        block_index=block_index,
                    )
                elif path == "v2_mcp":
                    res, art_meta = run_v2_mcp_case(
                        case,
                        client,
                        artifact_dir=case_art_dir,
                        max_turns=v2_max_turns,
                        block_index=block_index,
                    )
                else:
                    raise BlueprintError(f"未対応の比較経路です: {path!r}")
            except ApiCallBlockedError:
                raise
            except (ApiCostLimitError, ApiCallLimitError) as exc:
                stop_reason = str(exc)
                checkpoint["updatedAt"] = _now_iso()
                checkpoint["totalApiCalls"] = active_guard.call_count
                checkpoint["totalEstimatedCostUsd"] = active_guard.spent_cost_usd
                checkpoint["stopReason"] = stop_reason
                _atomic_write_json(checkpoint_path, checkpoint)
                break
            except BlueprintError as exc:
                res = PathEvaluationResult(
                    case_id=case.case_id,
                    path=path,
                    minecraft_version=case.minecraft_version,
                    succeeded=False,
                    error=str(exc),
                    worldview=None,
                    physics=None,
                    repetition=None,
                    size=None,
                    efficiency=EfficiencyMetrics(
                        actual_effort=cfg.effort,
                        measurement_mode="measured",
                    ),
                )
                art_meta = {"schemPath": None, "scenePath": None}

            entries[key] = {
                "recordedAt": _now_iso(),
                "result": res.to_dict(),
                "artifacts": art_meta,
            }
            checkpoint["updatedAt"] = _now_iso()
            checkpoint["totalApiCalls"] = active_guard.call_count
            checkpoint["totalEstimatedCostUsd"] = active_guard.spent_cost_usd
            checkpoint["stopReason"] = stop_reason
            _atomic_write_json(checkpoint_path, checkpoint)
            print(
                f"[progress] {key} succeeded={res.succeeded} "
                f"calls={active_guard.call_count}/{active_guard.max_calls} "
                f"cost=${active_guard.spent_cost_usd:.4f}",
                flush=True,
            )

    ordered_results: list[PathEvaluationResult] = []
    for case in cases:
        for path in paths:
            entry = entries.get(f"{case.case_id}::{path}")
            if entry is not None and isinstance(entry.get("result"), Mapping):
                ordered_results.append(_result_from_dict(entry["result"]))

    usage_summary = summarize_usage(
        ordered_results,
        total_api_calls=active_guard.call_count,
        total_cost_usd=active_guard.spent_cost_usd,
        stop_reason=stop_reason,
    )
    visuals = {case.case_id: VisualEvaluation() for case in cases}
    report = build_comparison_report(
        experiment_id=experiment_id,
        cases=cases,
        results=ordered_results,
        visual_evaluations=visuals,
        parent_model=cfg.model,
        parent_effort=cfg.effort,
        notes=(
            f"GCP Vertex AI ({cfg.model}, effort={cfg.effort}) 実測比較実験。"
            "ユーザー目視評価は pending。"
        ),
        usage_summary=usage_summary,
    )
    return report, checkpoint


# --- 3D 静止画レンダリング ----------------------------------------------------


def render_experiment_stills(
    checkpoint: Mapping[str, Any],
    preserved_dir: Path,
    *,
    views: tuple[str, ...] = ("iso", "front", "top"),
    lighting: str = "inspection",
) -> dict[str, list[str]]:
    """チェックポイント内の成功ケースすべてについて固定 3 視点の 3D 静止画 PNG を生成する。"""
    entries = checkpoint.get("entries", {})
    rendered: dict[str, list[str]] = {}
    for key, entry in entries.items():
        if not isinstance(entry, Mapping):
            continue
        result = entry.get("result", {})
        if not result.get("succeeded"):
            continue
        artifacts = entry.get("artifacts", {})
        scene_path_str = artifacts.get("scenePath")
        schem_path_str = artifacts.get("schemPath")
        source_path: Path | None = None
        if isinstance(scene_path_str, str) and Path(scene_path_str).is_file():
            source_path = Path(scene_path_str)
        elif isinstance(schem_path_str, str) and Path(schem_path_str).is_file():
            source_path = Path(schem_path_str)
        if source_path is None:
            continue

        case_id = str(result["caseId"])
        path_name = str(result["path"])
        mc_version = str(result.get("minecraftVersion", "26.4.1"))
        out_dir = preserved_dir / case_id / path_name
        out_dir.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory(prefix="mcb-still-") as tmp:
            prepared = prepare_input(source_path, output=Path(tmp) / "viewer")
            assets = ensure_assets(mc_version, prepared.config["assets"], stdin=io.StringIO())
            pngs = render_viewer_stills(
                prepared,
                assets,
                out_dir,
                views=views,
                lighting=lighting,
                out=io.StringIO(),
            )
            rendered[key] = [str(p) for p in pngs]
    return rendered
