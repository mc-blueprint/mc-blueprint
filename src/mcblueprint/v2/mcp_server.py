"""v2 の MCP ツールと読み取り専用リソース。"""

import asyncio
import base64
import copy
import hashlib
import hmac
import io
import json
import re
import string
import tempfile
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Literal

import yaml
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, ImageContent, TextContent
from starlette.requests import Request
from starlette.responses import Response

from mcblueprint import blockdata
from mcblueprint.assets import ensure_assets
from mcblueprint.errors import BlueprintError
from mcblueprint.model.vec import Vec3
from mcblueprint.output_lock import lock_paths
from mcblueprint.render import compute_horizontal_section_max_y, render
from mcblueprint.traversal import check_route
from mcblueprint.v2 import block_index
from mcblueprint.v2.block_index import DEFAULT_MINECRAFT_VERSION
from mcblueprint.v2.export import LightingPreset, export_v2_scene
from mcblueprint.v2.physics import DEFAULT_PHYSICS_POLICY, VALID_PHYSICS_POLICIES, PhysicsPolicy
from mcblueprint.v2.repair import (
    RepairCycleResult,
    apply_repairs_and_revalidate,
    deserialize_repair_patches,
    serialize_repair_patches,
)
from mcblueprint.v2.state_store import (
    RevisionConflict,
    SceneState,
    SceneStateStore,
    confined,
    identifier,
)
from mcblueprint.viewer_input import prepare_input

MAX_BODY = 2 * 1024 * 1024
DATA = Path(__file__).parents[1] / "data"
FORMATS = {".schem": "schem_path", ".litematic": "litematic_path", ".scene.json.gz": "scene_path"}
Point = tuple[int, int, int]


def _result(data, images=(), *, error=False):
    text = TextContent(type="text", text=json.dumps(data, ensure_ascii=False))
    return CallToolResult(content=[text, *images], structuredContent=data, isError=error)


class _Server(FastMCP):
    def __init__(self, token, host, port):
        super().__init__(
            "mcblueprint",
            host=host,
            port=port,
            stateless_http=True,
            json_response=True,
            log_level="WARNING",
        )
        self._authorization = ("Bearer " + token).encode() if token else None

    def streamable_http_app(self):
        if not self._authorization:
            raise BlueprintError("HTTP には Bearer トークンの環境変数が必要です")
        app = super().streamable_http_app()

        def protect(app):
            async def dispatch(scope, receive, send):
                if scope["type"] != "http":
                    return await app(scope, receive, send)
                request = Request(scope, receive)
                result = await check(request)
                if isinstance(result, Response):
                    return await result(scope, receive, send)

                async def replay():
                    nonlocal result
                    if result is None:
                        return await receive()
                    body, result = result, None
                    return {"type": "http.request", "body": body, "more_body": False}

                await app(scope, replay, send)

            return dispatch

        async def check(request: Request):
            headers = request.headers.getlist("authorization")
            if len(headers) != 1 or not hmac.compare_digest(
                headers[0].encode("latin1"), self._authorization
            ):
                return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
            length = request.headers.get("content-length")
            if length and (not length.isdecimal() or len(length) > 10 or int(length) > MAX_BODY):
                return Response(status_code=413)
            # Content-Length がない分割転送も、SDK が本文を読む前に制限する。
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_BODY:
                    return Response(status_code=413)
                body.extend(chunk)
            return bytes(body)

        app.add_middleware(protect)
        return app

    async def call_tool(self, name, arguments):
        # 契約の camelCase と Python クライアントの snake_case を同じ引数へ正規化。
        args = {re.sub(r"_([a-z])", lambda m: m[1].upper(), k): v for k, v in arguments.items()}
        if name == "search_blocks" and "minecraftVersion" in args:
            args["version"] = args.pop("minecraftVersion")
        tool = self._tool_manager.get_tool(name)
        if tool and (
            len(args) != len(arguments) or args.keys() - tool.parameters["properties"].keys()
        ):
            return _result({"code": "INVALID_ARGUMENT"}, error=True)
        try:
            return await super().call_tool(name, args)
        except ToolError as exc:
            if isinstance(exc.__cause__, RevisionConflict):
                conflict = exc.__cause__
                return _result(
                    {
                        "code": "REVISION_CONFLICT",
                        "status": 409,
                        "revision": conflict.revision,
                        "summary": conflict.summary,
                    },
                    error=True,
                )
            raise


def _cycle(state: SceneState, decisions=()):
    patches = deserialize_repair_patches(state.repair_patches)
    if any(set(d) not in ({"removePatchId"}, {"violationGroupId", "optionId"}) for d in decisions):
        raise BlueprintError("修復候補の選択と取り消しは別々の要素で指定してください")
    removals = [d["removePatchId"] for d in decisions if "removePatchId" in d]
    if set(removals) - {p.patch_id for p in patches}:
        raise BlueprintError("取り消す修復が存在しません")
    return apply_repairs_and_revalidate(
        state.scene,
        existing_patches=patches,
        policy=state.physics_policy,
        decisions=[d for d in decisions if "removePatchId" not in d],
        remove_patch_ids=removals,
        revision=state.revision,
    )


def _patch(nodes, ops):
    for op in ops:
        key = op["nodeId"]
        parent, idx = next(
            ((group, i) for target, group, i, _ in _targets(nodes) if target == key), (nodes, None)
        )
        if idx is None and op["op"] != "upsert":
            raise BlueprintError("対象ノードがありません")
        if op["op"] == "remove":
            parent.pop(idx)
        elif op["op"] in ("upsert", "replace"):
            node = {**op["node"], "nodeId": key}
            if idx is None:
                nodes.append(node)
            else:
                parent[idx] = node
        else:
            raise BlueprintError("不正なパッチ操作です")


def _targets(nodes, prefix="nodes", parents=()):
    child_fields = ("children", "operations", "cornerStart", "cornerEnd", "separatorPost", "bay")
    for i, node in enumerate(nodes):
        path = f"{prefix}[{i}]"
        key = node.get("nodeId", node.get("id", path))
        attrs = {k: v for k, v in node.items() if k not in child_fields and k != "slotOverrides"}
        lineage = (*parents, attrs)
        yield key, nodes, i, lineage
        for field in child_fields:
            if field in node:
                yield from _targets(node[field], f"{path}.{field}", lineage)
        for slot, children in node.get("slotOverrides", {}).items():
            yield from _targets(children, f"{path}.slotOverrides.{slot}", lineage)


def _summary(cycle: RepairCycleResult):
    bounds = cycle.volume.bounds()
    return {
        "bounds": [bounds.min.to_list(), bounds.max.to_list()] if bounds else None,
        "stats": {"nonAirCells": sum(b.id != "minecraft:air" for _, b in cycle.volume)},
        "autoStateAppliedCount": cycle.auto_state_result.applied_count,
    }


def _slices(volume, levels):
    bounds = volume.bounds()
    symbols = iter(string.ascii_letters + string.digits)
    legend = {"minecraft:air": "."}
    slices = {}
    if bounds:
        for y in levels or [bounds.min.y]:
            rows = []
            for z in range(bounds.min.z, bounds.max.z + 1):
                row = []
                for x in range(bounds.min.x, bounds.max.x + 1):
                    b = volume.get(Vec3(x, y, z))
                    key = b.id if b else "minecraft:air"
                    if key not in legend:
                        legend[key] = next(symbols, "?")
                    row.append(legend[key])
                rows.append("".join(row))
            slices[str(y)] = "\n".join(rows)
    labels = {v: k for k, v in legend.items()}
    if "?" in labels:
        labels["?"] = "その他"
    return {"ySlices": slices, "legend": labels}


def _write(cycle, state, paths, lighting="vanilla"):
    export_v2_scene(
        cycle.compiled,
        verified_volume=cycle.volume,
        name=state.build_id,
        source_sha256=hashlib.sha256(state.model_dump_json(by_alias=True).encode()).hexdigest(),
        lighting=lighting,
        **{FORMATS[fmt]: p for fmt, p in paths.items()},
    )


def _images(cycle, state, views, lighting, section_y):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "preview.scene.json.gz"
        _write(cycle, state, {".scene.json.gz": path}, lighting)
        prepared = prepare_input(path, output=Path(tmp) / "viewer")
        assets = ensure_assets(
            state.minecraft_version, prepared.config["assets"], stdin=io.StringIO()
        )
        section = None
        if "section" in views:
            section = (
                compute_horizontal_section_max_y(prepared.scene)
                if section_y is None
                else section_y - cycle.volume.bounds().min.y
            )
        normal = tuple(v for v in views if v != "section")
        files = render(
            prepared,
            assets,
            Path(tmp),
            views=normal or ("top",),
            lighting=lighting,
            section_max_y=section,
            out=io.StringIO(),
        )
        return [
            ImageContent(
                type="image", mimeType="image/png", data=base64.b64encode(f.read_bytes()).decode()
            )
            for f in (files if normal else files[-1:])
        ]


def create_mcp_server(
    state_dir: Path,
    export_dir: Path,
    *,
    transport: Literal["stdio", "streamable-http"] = "stdio",
    host: str = "127.0.0.1",
    port: int = 8000,
    bearer_token: str | None = None,
) -> FastMCP:
    """専用の保存先で起動する。HTTP では空でない Bearer トークンが必須。"""
    remote = transport == "streamable-http"
    if remote and (not bearer_token or not re.fullmatch(r"[!-~]+", bearer_token)):
        raise BlueprintError("HTTP には有効な Bearer トークンの環境変数が必要です")
    server = _Server(bearer_token if remote else None, host, port)
    store = SceneStateStore(state_dir)
    root = Path(export_dir).resolve()
    render_slot = asyncio.Semaphore(1)

    def current(build_id, revision):
        state = store.load(build_id, revision)
        if not state:
            raise BlueprintError("ビルドが存在しません")
        return state

    def commit(state, decisions=(), invalid=()):
        start = time.monotonic()
        cycle = _cycle(state, decisions)
        state.repair_patches = serialize_repair_patches(cycle.active_patches)
        state.metadata = _summary(cycle)
        state.metadata["stats"]["elapsedMs"] = round((time.monotonic() - start) * 1000)
        store.save(state, state.revision - 1)
        groups = [g.to_dict() for g in cycle.report.violation_groups]
        return {
            "buildId": state.build_id,
            "revision": state.revision,
            **state.metadata,
            "minecraftVersion": state.minecraft_version,
            "physicsPolicy": state.physics_policy,
            "activeRepairPatches": state.repair_patches,
            "invalidatedRepairPatches": [*invalid, *cycle.invalidated_patch_ids],
            "violationGroups": groups,
            "diagnostics": [d.to_dict() for d in cycle.compiled.diagnostics],
            "unverifiedScope": [n.to_dict() for n in cycle.report.unverified_scope],
        }

    @server.tool()
    def search_blocks(
        version: str = DEFAULT_MINECRAFT_VERSION,
        text: str | None = None,
        targetOklab: tuple[float, float, float] | None = None,
        targetHex: str | None = None,
        face: str = "side",
        shapes: list[str] | None = None,
        materials: list[str] | None = None,
        requireSelfSupporting: bool = False,
        requireSupportSurface: str | None = None,
        includeTags: list[str] | None = None,
        excludeTags: list[str] | None = None,
        allowFantasy: bool = False,
        styleHint: str | None = None,
        roleHint: str | None = None,
        limit: int = 12,
    ) -> CallToolResult:
        """色・形状・材質・支持条件・世界観でブロックを検索する。"""
        hits = block_index.search_blocks(
            version,
            text=text,
            target_oklab=targetOklab,
            target_hex=targetHex,
            face=face,
            shapes=shapes,
            materials=materials,
            require_self_supporting=requireSelfSupporting,
            require_support_surface=requireSupportSurface,
            include_tags=includeTags,
            exclude_tags=excludeTags,
            allow_fantasy=allowFantasy,
            style_hint=styleHint,
            role_hint=roleHint,
            limit=limit,
        )
        return _result({"candidates": [h.to_dict() for h in hits]})

    @server.tool()
    def apply_scene(
        expectedRevision: int,
        buildId: str | None = None,
        scene: dict | None = None,
        minecraftVersion: str | None = None,
        physicsPolicy: PhysicsPolicy | None = None,
        mode: Literal["replace", "patch"] = "replace",
        nodes: list[dict] | None = None,
        patchOps: list[dict] | None = None,
        size: Point | None = None,
        palette: dict | None = None,
        seed: int | None = None,
    ) -> CallToolResult:
        """新規は期待版0。Scene IR 全体か nodes を渡す（仕様: blueprint://catalog/scene-ir）。

        patchOps は op,nodeId,node で指定。
        """
        bid = uuid.uuid4().hex if buildId is None else buildId
        old = store.load(bid, expectedRevision)
        if mode == "patch":
            if not old or scene is not None or nodes is not None or not patchOps:
                raise BlueprintError("patch には既存ビルドと patchOps が必要です")
            raw = copy.deepcopy(old.scene)
            _patch(raw["nodes"], patchOps)
        else:
            if patchOps is not None or (scene is None) == (nodes is None):
                raise BlueprintError("scene または nodes の一方を指定してください")
            raw = dict(scene) if scene is not None else {"nodes": nodes}
        for key, value in (
            ("size", list(size) if size else None),
            ("palette", palette),
            ("seed", seed),
        ):
            if value is not None:
                raw[key] = value
        version = (
            minecraftVersion
            if minecraftVersion is not None
            else (old.minecraft_version if old else DEFAULT_MINECRAFT_VERSION)
        )
        version = raw.setdefault("minecraftVersion", version)
        if minecraftVersion is not None and version != minecraftVersion:
            raise BlueprintError("Minecraft 版の指定が矛盾しています")
        raw.setdefault("formatVersion", 2)
        policy = physicsPolicy or (old.physics_policy if old else DEFAULT_PHYSICS_POLICY)
        state = SceneState(
            build_id=bid,
            revision=expectedRevision + 1,
            scene=raw,
            minecraft_version=version,
            physics_policy=policy,
        )
        invalid = []
        if old and old.repair_patches:
            before = {k: lineage for k, _, _, lineage in _targets(old.scene["nodes"])}
            after = {k: lineage for k, _, _, lineage in _targets(raw["nodes"])}
            for patch in old.repair_patches:
                key = patch["targetNodeId"]
                if (
                    key not in after
                    or before.get(key) != after[key]
                    or old.physics_policy != policy
                    or any(old.scene.get(k) != raw.get(k) for k in ("seed", "palette", "palettes"))
                ):
                    invalid.append(patch["patchId"])
                else:
                    state.repair_patches.append(patch)
        return _result(commit(state, invalid=invalid))

    @server.tool()
    def apply_repairs(buildId: str, expectedRevision: int, decisions: list[dict]) -> CallToolResult:
        """violationGroupId と optionId、または removePatchId を指定して再検証する。"""
        state = current(buildId, expectedRevision)
        state.revision += 1
        result = commit(state, decisions)
        result["remainingViolationGroups"] = result.pop("violationGroups")
        return _result(result)

    @server.tool()
    async def inspect_and_render(
        buildId: str,
        revision: int | None = None,
        modes: tuple[Literal["summary", "y_slices", "walkability", "render"], ...] = ("summary",),
        yLevels: list[int] | None = None,
        views: tuple[Literal["iso", "front", "top", "section"], ...] = ("iso", "front"),
        sectionY: int | None = None,
        lighting: LightingPreset = "inspection",
        route: tuple[Point, Point] | None = None,
    ) -> CallToolResult:
        """Y 断面、歩行経路（route は足元座標の組）、指定視点の PNG を確認する。"""
        state = current(buildId, revision)
        cycle = _cycle(state)
        volume = cycle.volume
        result = {"buildId": buildId, "revision": state.revision, **state.metadata}
        if "summary" in modes:
            result["palette"] = volume.count_by_state()
            result["roles"] = dict(
                Counter(
                    volume.attributes(p).role or "-" for p, b in volume if b.id != "minecraft:air"
                )
            )
        if "y_slices" in modes:
            if yLevels and len(yLevels) > 128:
                raise BlueprintError("断面は128枚以内で指定してください")
            result.update(_slices(volume, yLevels))
        if "walkability" in modes:
            if not route:
                raise BlueprintError("歩行確認には route が必要です")
            result["walkability"] = check_route(
                volume, Vec3(*route[0]), Vec3(*route[1]), state.minecraft_version
            ).to_dict()
        images = []
        if "render" in modes:
            if not views or len(set(views)) != len(views):
                raise BlueprintError("視点を重複なく指定してください")
            async with render_slot:
                images = await asyncio.to_thread(_images, cycle, state, views, lighting, sectionY)
        return _result(result, images)

    @server.tool()
    def export_schematic(
        buildId: str,
        outputName: str,
        expectedRevision: int | None = None,
        formats: tuple[Literal[".schem", ".litematic", ".scene.json.gz"], ...] = (".schem",),
        allowUnresolvedViolations: bool = False,
    ) -> CallToolResult:
        """出力名には拡張子なしの識別子を指定する。未解決違反があれば既定で拒否。"""
        state = current(buildId, expectedRevision)
        stem = identifier(outputName)
        if not formats or len(set(formats)) != len(formats):
            raise BlueprintError("形式を重複なく指定してください")
        directory = confined(root, buildId, str(state.revision))
        paths = {fmt: confined(directory, stem + fmt) for fmt in formats}
        cycle = _cycle(state)
        if cycle.report.violation_groups and not allowUnresolvedViolations:
            return _result(
                {
                    "code": "UNRESOLVED_VIOLATIONS",
                    "violationGroups": [g.to_dict() for g in cycle.report.violation_groups],
                },
                error=True,
            )
        artifacts = []
        with lock_paths(*paths.values()):
            directory.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=directory) as tmp:
                staged = {fmt: Path(tmp) / p.name for fmt, p in paths.items()}
                _write(cycle, state, staged)
                for fmt, path in paths.items():
                    staged[fmt].replace(path)
                    artifact = {
                        "format": fmt,
                        "byteSize": path.stat().st_size,
                        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                        "bounds": state.metadata["bounds"],
                    }
                    if remote:
                        artifact["resourceUri"] = (
                            f"blueprint://exports/{buildId}/{state.revision}/{path.name}"
                        )
                    else:
                        artifact["localPath"] = str(path)
                    artifacts.append(artifact)
        return _result({"buildId": buildId, "revision": state.revision, "artifacts": artifacts})

    @server.resource("blueprint://catalog/versions")
    def versions() -> dict:
        return {"versions": blockdata.supported_versions(), "default": DEFAULT_MINECRAFT_VERSION}

    @server.resource("blueprint://catalog/policies")
    def policies() -> dict:
        return {"policies": sorted(VALID_PHYSICS_POLICIES), "default": DEFAULT_PHYSICS_POLICY}

    @server.resource("blueprint://catalog/tags")
    def tags() -> dict:
        records = block_index.load_block_index().records()
        return {
            "tags": sorted({tag for b in records for tag in b.context_tags}),
            "fantasy": sorted(block_index.FANTASY_TAGS),
        }

    @server.resource("blueprint://catalog/scene-ir")
    def scene_ir_catalog() -> dict:
        """Scene IR v2 のノード種別・列挙値・5段合成順・水域合成ガイドを返す。"""
        return {
            "formatVersion": 2,
            "topLevelKeys": [
                "formatVersion",
                "minecraftVersion",
                "seed",
                "size",
                "palette",
                "nodes",
            ],
            "commonNodeKeys": [
                "type",
                "nodeId",
                "label",
                "stage",
                "role",
                "reserved",
                "owner",
                "onConflict",
                "lockState",
            ],
            "stages": [
                {
                    "stage": 1,
                    "name": "terrain_base",
                    "description": "地形基盤（terrain_decl の既定）",
                },
                {
                    "stage": 2,
                    "name": "grading_water",
                    "description": (
                        "造成・堀・滝・池などの水域合成"
                        "（carve で地形を掘り、fill で minecraft:water を充填）"
                    ),
                },
                {
                    "stage": 3,
                    "name": "structure",
                    "description": "建築構造（一般ノードの既定）",
                },
                {
                    "stage": 4,
                    "name": "detail_opening",
                    "description": "装飾・開口（同一 owner による carve 等）",
                },
                {
                    "stage": 5,
                    "name": "surface_layer",
                    "description": "条件付き表層・積雪・植生（surface_layer の既定）",
                },
            ],
            "stage2WaterGuide": (
                "terrain_decl の waterLevel は地形全体の基準水面を張る。"
                "滝・池・堀などの局所水域は stage='grading_water'（2）で carve/fill を配置すると、"
                "Stage 1 地形の上に反映され、Stage 5 surface_layer の上空・水面判定と整合する。"
            ),
            "nodeTypes": {
                "set": {"required": ["position", "block|palette"], "optional": ["state"]},
                "fill": {"required": ["from", "to", "block|palette"], "optional": ["state"]},
                "replace": {
                    "required": ["from", "to", "match", "block|palette"],
                    "optional": ["state"],
                },
                "carve": {"required": ["from", "to"], "optional": ["match"]},
                "group": {
                    "required": ["children"],
                    "optional": ["origin", "rotation", "mirror", "mirrorAt", "pivot", "palette"],
                },
                "radial_place": {
                    "required": ["center", "radius", "count", "children"],
                    "optional": ["startAngleDeg", "facingMode", "deduplicate"],
                    "enums": {"facingMode": ["outward", "inward", "none"]},
                },
                "span_layout": {
                    "required": ["totalLength", "bayWidth", "bay"],
                    "optional": [
                        "origin",
                        "axis",
                        "rotation",
                        "mirror",
                        "mirrorAt",
                        "cornerStartWidth",
                        "cornerEndWidth",
                        "cornerStart",
                        "cornerEnd",
                        "separatorWidth",
                        "separatorPost",
                        "remainderPolicy",
                        "evenCenterPolicy",
                        "slotOverrides",
                    ],
                    "enums": {
                        "axis": ["x", "y", "z"],
                        "remainderPolicy": ["reject", "pad_corners", "distribute_end_bays"],
                        "evenCenterPolicy": ["reject", "pair_center", "bias_low"],
                    },
                },
                "tapered_roof": {
                    "required": ["footprint", "style", "materials"],
                    "optional": [
                        "origin",
                        "width",
                        "depth",
                        "radius",
                        "overhang",
                        "slope",
                        "height",
                        "curve",
                        "ridgeAxis",
                        "profile",
                        "rotation",
                        "mirror",
                        "mirrorAt",
                        "pivot",
                    ],
                    "enums": {
                        "footprint": ["rect", "circle"],
                        "style": ["gable", "hip", "pyramid", "cone"],
                        "ridgeAxis": ["x", "z"],
                    },
                },
                "terrain_decl": {
                    "required": ["from", "to"],
                    "optional": [
                        "kind",
                        "seed",
                        "amplitude",
                        "roughness",
                        "erosion",
                        "caves",
                        "waterLevel",
                        "vegetation",
                        "noise",
                        "overhangs",
                        "arches",
                        "mainCave",
                        "entrances",
                        "clearance",
                    ],
                    "enums": {
                        "kind": ["flat", "hill", "mountain", "plateau", "valley", "island"],
                    },
                },
                "surface_layer": {
                    "required": ["from", "to", "block|palette"],
                    "optional": [
                        "state",
                        "placement",
                        "minY",
                        "maxY",
                        "minSlope",
                        "maxSlope",
                        "requireSkyVisible",
                        "onBlocks",
                        "excludeBlocks",
                        "density",
                        "seed",
                        "skipReserved",
                    ],
                    "enums": {"placement": ["above", "replace"]},
                },
            },
        }

    @server.resource("blueprint://patterns/styles/{style}")
    def styles(style: str) -> dict:
        return yaml.safe_load(
            (DATA / "patterns/styles" / f"{identifier(style)}.yaml").read_text("utf8")
        )

    @server.resource("blueprint://patterns/idioms/{category}")
    def idioms(category: str) -> dict:
        """様式名または部位名でイディオムを取得する。"""
        items = []
        for path in sorted((DATA / "idioms").glob("*.yaml")):
            data = yaml.safe_load(path.read_text("utf8"))
            if data["style"] == category:
                return data
            items.extend(i for i in data["idioms"] if i["category"] == category)
        return {"category": category, "idioms": items}

    if remote:

        @server.resource(
            "blueprint://exports/{buildId}/{revision}/{filename}",
            mime_type="application/octet-stream",
        )
        def artifact(buildId: str, revision: int, filename: str) -> bytes:
            if not any(
                filename.endswith(fmt) and identifier(filename.removesuffix(fmt)) for fmt in FORMATS
            ):
                raise BlueprintError("不正な出力名です")
            return confined(root, identifier(buildId), str(revision), filename).read_bytes()

    return server
