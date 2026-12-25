"""公式 SDK から両トランスポートで v2 の編集・修復・出力を検証する。"""

import asyncio
import base64
import gzip
import hashlib
import importlib.util
import json
import math
import secrets
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Barrier

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from pydantic import AnyUrl

from mcblueprint.assets import _cache_root
from mcblueprint.errors import BlueprintError
from mcblueprint.v2 import SceneStateStore, create_mcp_server
from mcblueprint.v2.mcp_server import MAX_BODY
from mcblueprint.v2.state_store import RevisionConflict, SceneState

NODES = [
    {
        "type": "fill",
        "nodeId": "floor",
        "from": [0, 0, 0],
        "to": [4, 0, 4],
        "block": "minecraft:stone",
    },
    {
        "type": "fill",
        "nodeId": "rug",
        "from": [1, 3, 1],
        "to": [2, 3, 2],
        "block": "minecraft:red_carpet",
    },
]
URL = "http://127.0.0.1:8000/mcp"


@asynccontextmanager
async def connect(tmp, remote):
    state = tmp / "state"
    out = tmp / "exports"
    if not remote:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "mcblueprint", "mcp", "--state-dir", str(state), "--export-dir", str(out)],
        )
        async with stdio_client(params) as streams:
            yield streams
        return
    token = secrets.token_urlsafe()
    server = create_mcp_server(state, out, transport="streamable-http", bearer_token=token)
    app = server.streamable_http_app()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), timeout=60) as client,
    ):
        assert (await client.post(URL)).status_code == 401
        assert (await client.get(URL, headers={"Authorization": "Bearer wrong"})).status_code == 401
        client.headers["Authorization"] = "Bearer " + token
        assert (await client.post(URL, content=b"x" * (MAX_BODY + 1))).status_code == 413

        async def chunks():
            yield b"x" * MAX_BODY
            yield b"!"

        assert (await client.post(URL, content=chunks())).status_code == 413
        async with streamable_http_client(URL, http_client=client) as streams:
            yield streams[:2]


async def exercise(tmp, remote, render):
    async with connect(tmp, remote) as streams, ClientSession(*streams) as client:
        await client.initialize()
        tools = (await client.list_tools()).tools
        assert len(tools) == 5
        schema = json.dumps(
            [t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in tools],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        print(len(schema), len(schema.encode()), math.ceil(len(schema) / 4))
        assert math.ceil(len(schema.encode()) / 4) <= 4000

        async def read(uri):
            return (await client.read_resource(AnyUrl(uri))).contents[0]

        async def resource(path):
            return json.loads((await read("blueprint://" + path)).text)

        async def call(name, **args):
            reply = await client.call_tool(name, args)
            assert not reply.isError, reply.content[0].text
            return reply.structuredContent

        assert set((await resource("catalog/versions"))["versions"]) == {
            "1.21.11",
            "26.1.2",
            "26.2",
            "26.3",
            "26.4.1",
        }
        assert set((await resource("catalog/policies"))["policies"]) == {
            "vanilla_paste",
            "creative_display",
            "survival_strict",
        }
        assert "NETHER" in (await resource("catalog/tags"))["tags"]
        scene_ir = await resource("catalog/scene-ir")
        assert scene_ir["formatVersion"] == 2
        assert set(scene_ir["nodeTypes"]["terrain_decl"]["enums"]["kind"]) == {
            "flat",
            "hill",
            "mountain",
            "plateau",
            "valley",
            "island",
        }
        assert [s["stage"] for s in scene_ir["stages"]] == [1, 2, 3, 4, 5]
        assert "stage2WaterGuide" in scene_ir
        apply_tool = next(t for t in tools if t.name == "apply_scene")
        assert "blueprint://catalog/scene-ir" in (apply_tool.description or "")
        for style in ("japanese", "medieval", "modern"):
            assert (await resource("patterns/idioms/" + style))["idioms"][0]["min_bay_width"] > 0
            assert (await resource("patterns/styles/" + style))["grid"]
        hits = await call("search_blocks", text="stone", limit=2)
        assert hits["candidates"]
        bid = "temple"
        for bad in ("../escape", str(tmp.resolve()), "a/b", "CON"):
            assert (
                await client.call_tool(
                    "apply_scene", dict(buildId=bad, expectedRevision=0, nodes=NODES)
                )
            ).isError
        first = await call("apply_scene", buildId=bid, expected_revision=0, nodes=NODES)
        assert first["revision"] == 1 and first["minecraftVersion"] == "26.4.1"
        assert first["physicsPolicy"] == "vanilla_paste"
        (group,) = first["violationGroups"]
        conflict = await client.call_tool(
            "apply_scene", dict(buildId=bid, expectedRevision=0, nodes=NODES)
        )
        assert conflict.isError and conflict.structuredContent["code"] == "REVISION_CONFLICT"
        assert conflict.structuredContent["revision"] == 1
        refused = await client.call_tool("export_schematic", dict(buildId=bid, outputName="before"))
        assert refused.structuredContent["code"] == "UNRESOLVED_VIOLATIONS"
        option = next(o for o in group["options"] if o["optionId"].startswith("b:"))
        repaired = await call(
            "apply_repairs",
            buildId=bid,
            expectedRevision=1,
            decisions=[
                {"violationGroupId": group["violationGroupId"], "optionId": option["optionId"]}
            ],
        )
        assert repaired["revision"] == 2 and not repaired["remainingViolationGroups"]
        state = SceneStateStore(tmp / "state").load(bid, 2)
        assert state.repair_patches == repaired["activeRepairPatches"]
        with pytest.raises(RevisionConflict):
            SceneStateStore(tmp / "state").save(state, 1)
        sliced = await call("inspect_and_render", buildId=bid, modes=["y_slices"], yLevels=[2])
        assert "minecraft:tripwire" in sliced["legend"].values()
        assert len(sliced["ySlices"]["2"].splitlines()) == 5
        if render:
            render_args = dict(buildId=bid, modes=["render"], views=["front"])
            if remote:
                render_args["lighting"] = "vanilla"
            image = await client.call_tool("inspect_and_render", render_args)
            assert not image.isError, image.content[0].text
            assert image.content[1].mimeType == "image/png"
            assert base64.b64decode(image.content[1].data).startswith(b"\x89PNG")
        for bad in ("../escape", str(tmp.resolve()), "a/b", "nul"):
            assert (
                await client.call_tool("export_schematic", dict(buildId=bid, outputName=bad))
            ).isError
        formats = [".schem", ".litematic", ".scene.json.gz"]
        out = await call(
            "export_schematic", buildId=bid, expectedRevision=2, formats=formats, outputName="house"
        )
        assert [a["format"] for a in out["artifacts"]] == formats
        for a in out["artifacts"]:
            if remote:
                assert "localPath" not in a
                data = base64.b64decode((await read(a["resourceUri"])).blob)
            else:
                path = Path(a["localPath"])
                assert path.is_relative_to(tmp / "exports")
                data = path.read_bytes()
            assert hashlib.sha256(data).hexdigest() == a["sha256"]
            if a["format"] == ".scene.json.gz":
                assert b"minecraft:tripwire" in gzip.decompress(data)
        kept = await call(
            "apply_scene",
            buildId=bid,
            expectedRevision=2,
            mode="patch",
            patchOps=[
                {
                    "op": "replace",
                    "nodeId": "floor",
                    "node": {**NODES[0], "block": "minecraft:stone_bricks"},
                }
            ],
        )
        assert kept["activeRepairPatches"] == state.repair_patches
        assert not kept["violationGroups"]
        edited = await call(
            "apply_scene",
            buildId=bid,
            expectedRevision=3,
            mode="patch",
            patchOps=[{"op": "remove", "nodeId": "rug"}],
        )
        assert edited["invalidatedRepairPatches"] == [state.repair_patches[0]["patchId"]]
        assert not edited["activeRepairPatches"]


@pytest.mark.parametrize("remote", [False, True], ids=["stdio", "streamable-http"])
@pytest.mark.parametrize("render", [False, True], ids=["text", "png"])
def test_e2e(tmp_path, remote, render):
    if render and (
        not importlib.util.find_spec("playwright")
        or not (_cache_root() / "assets/26.4.1/manifest.json").is_file()
    ):
        pytest.skip("PNG 確認には Playwright と 26.4.1 のアセットキャッシュが必要です")
    asyncio.run(exercise(tmp_path, remote, render))


def test_concurrent_create(tmp_path):
    ready = Barrier(2)

    def create(seed):
        store = SceneStateStore(tmp_path)
        state = SceneState(build_id="house", revision=1, scene={"nodes": NODES, "seed": seed})
        ready.wait(timeout=5)
        try:
            store.save(state, 0)
        except RevisionConflict:
            return None
        return seed

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(create, [1, 2]))
    assert results.count(None) == 1
    assert SceneStateStore(tmp_path).load("house", 1).scene["seed"] in results


def test_failed_replace_keeps_previous_state(tmp_path, monkeypatch):
    store = SceneStateStore(tmp_path)
    state = SceneState(build_id="house", revision=1, scene={"nodes": NODES})
    store.save(state, 0)

    def fail(source, target):
        assert Path(source).parent == target.parent
        raise OSError("置換失敗")

    monkeypatch.setattr("os.replace", fail)
    with pytest.raises(OSError, match="置換失敗"):
        store.save(state.model_copy(update={"revision": 2}), 1)
    assert store.load("house") == state
    assert [p.name for p in (tmp_path / "builds/house").iterdir()] == ["state.json"]


def test_patch_inside_span(tmp_path):
    server = create_mcp_server(tmp_path, tmp_path / "exports")
    block = {"type": "set", "nodeId": "tile", "position": [0, 0, 0], "block": "minecraft:stone"}
    span = {
        "type": "span_layout",
        "nodeId": "wall",
        "totalLength": 6,
        "bayWidth": 3,
        "origin": [0, 0, 0],
        "axis": "x",
        "bay": [block],
    }
    asyncio.run(
        server.call_tool("apply_scene", {"buildId": "span", "expectedRevision": 0, "nodes": [span]})
    )
    args = {
        "buildId": "span",
        "expectedRevision": 1,
        "mode": "patch",
        "patchOps": [
            {
                "op": "replace",
                "nodeId": "tile",
                "node": {**block, "block": "minecraft:stone_bricks"},
            }
        ],
    }
    asyncio.run(server.call_tool("apply_scene", args))
    reply = asyncio.run(server.call_tool("inspect_and_render", {"buildId": "span"}))
    assert reply.structuredContent["palette"] == {"minecraft:stone_bricks": 2}


def test_http_requires_token(tmp_path):
    with pytest.raises(BlueprintError, match="Bearer"):
        create_mcp_server(tmp_path, tmp_path, transport="streamable-http")
    with pytest.raises(BlueprintError, match="Bearer"):
        create_mcp_server(tmp_path, tmp_path).streamable_http_app()
