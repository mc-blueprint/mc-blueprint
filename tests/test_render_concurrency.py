"""ヘッドレスrenderの並列排他ロック・プロファイル分離・inspection照明の検証。"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from mcblueprint import render as render_module
from mcblueprint.assets import _cache_root, _cached_assets_valid
from mcblueprint.cli import main
from mcblueprint.config import load_schema, validate_schema
from mcblueprint.errors import BlueprintError
from mcblueprint.viewer_input import prepare_input


def _has_real_render_env() -> bool:
    try:
        import playwright.async_api  # noqa: F401
    except ImportError:
        return False
    assets_dir = _cache_root() / "assets" / "1.21.11"
    return _cached_assets_valid(assets_dir)


def _japanese_house_blueprint() -> dict:
    """深い軒・白壁・濃色柱・窓を持つ和風住宅のv1 Blueprint（テスト用）。"""
    ops: list[dict] = [
        # 基礎と床
        {"type": "fill", "from": [2, 0, 1], "to": [16, 0, 13], "block": "minecraft:stone_bricks"},
        {"type": "fill", "from": [3, 1, 2], "to": [15, 1, 12], "block": "minecraft:spruce_planks"},
        # 4面の白壁（外周）
        {
            "type": "fill", "from": [3, 2, 2], "to": [15, 6, 2],
            "block": "minecraft:white_terracotta",
        },
        {
            "type": "fill", "from": [3, 2, 12], "to": [15, 6, 12],
            "block": "minecraft:white_terracotta",
        },
        {
            "type": "fill", "from": [3, 2, 2], "to": [3, 6, 12],
            "block": "minecraft:white_terracotta",
        },
        {
            "type": "fill", "from": [15, 2, 2], "to": [15, 6, 12],
            "block": "minecraft:white_terracotta",
        },
        # 正面（北面 z=2）の濃色柱と窓・入口
        {
            "type": "fill", "from": [3, 2, 2], "to": [3, 6, 2],
            "block": "minecraft:dark_oak_log[axis=y]",
        },
        {
            "type": "fill", "from": [7, 2, 2], "to": [7, 6, 2],
            "block": "minecraft:dark_oak_log[axis=y]",
        },
        {
            "type": "fill", "from": [11, 2, 2], "to": [11, 6, 2],
            "block": "minecraft:dark_oak_log[axis=y]",
        },
        {
            "type": "fill", "from": [15, 2, 2], "to": [15, 6, 2],
            "block": "minecraft:dark_oak_log[axis=y]",
        },
        {
            "type": "fill", "from": [4, 3, 2], "to": [6, 4, 2],
            "block": "minecraft:white_stained_glass_pane",
        },
        {
            "type": "fill", "from": [12, 3, 2], "to": [14, 4, 2],
            "block": "minecraft:white_stained_glass_pane",
        },
        {
            "type": "set", "position": [9, 2, 2],
            "block": "minecraft:spruce_door[facing=south,half=lower,hinge=left,open=false]",
        },
        {
            "type": "set", "position": [9, 3, 2],
            "block": "minecraft:spruce_door[facing=south,half=upper,hinge=left,open=false]",
        },
        # 深い軒を持つ段屋根（正面側へ2ブロック張り出し）
        {
            "type": "fill", "from": [1, 7, 0], "to": [17, 7, 14],
            "block": "minecraft:deepslate_tiles",
        },
        {
            "type": "fill", "from": [2, 8, 1], "to": [16, 8, 13],
            "block": "minecraft:deepslate_tiles",
        },
        {
            "type": "fill", "from": [3, 9, 2], "to": [15, 9, 12],
            "block": "minecraft:deepslate_tiles",
        },
        {
            "type": "fill", "from": [5, 10, 4], "to": [13, 10, 10],
            "block": "minecraft:deepslate_tiles",
        },
    ]
    return {
        "formatVersion": 1,
        "minecraftVersion": "1.21.11",
        "name": "japanese_house_test",
        "operations": ops,
    }


def test_render_lock_serializes_threads_and_releases_on_exception(tmp_path):
    lock_path = tmp_path / "render.lock"
    active = 0
    max_active = 0
    guard = threading.Lock()

    def worker(idx: int) -> int:
        nonlocal active, max_active
        with render_module.render_lock(timeout_seconds=5.0, lock_path=lock_path):
            with guard:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.05)
            with guard:
                active -= 1
            if idx == 1:
                raise RuntimeError("boom")
        return idx

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(worker, i) for i in range(4)]
        results = []
        errors = []
        for f in futures:
            try:
                results.append(f.result())
            except RuntimeError as exc:
                errors.append(str(exc))

    assert max_active == 1
    assert sorted(results) == [0, 2, 3]
    assert errors == ["boom"]

    # 異常終了後もロックが解放され、再取得できること
    with render_module.render_lock(timeout_seconds=1.0, lock_path=lock_path):
        pass


def test_render_lock_multiprocess_exclusion_and_timeout(tmp_path):
    lock_path = tmp_path / "mp-render.lock"
    ready_file = tmp_path / "ready.flag"
    release_file = tmp_path / "release.flag"

    holder_code = (
        "import pathlib, time\n"
        "from mcblueprint.render import render_lock\n"
        f"lock_path = pathlib.Path({str(lock_path)!r})\n"
        f"ready = pathlib.Path({str(ready_file)!r})\n"
        f"release = pathlib.Path({str(release_file)!r})\n"
        "with render_lock(timeout_seconds=10.0, lock_path=lock_path):\n"
        "    ready.write_text('ok', encoding='utf-8')\n"
        "    deadline = time.monotonic() + 10.0\n"
        "    while not release.exists() and time.monotonic() < deadline:\n"
        "        time.sleep(0.02)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", holder_code])
    try:
        wait_until = time.monotonic() + 10.0
        while not ready_file.exists() and time.monotonic() < wait_until:
            time.sleep(0.02)
        assert ready_file.exists()

        # 他プロセスが保持中は短いタイムアウトでTimeoutErrorになること
        with pytest.raises(TimeoutError):
            with render_module.render_lock(timeout_seconds=0.15, lock_path=lock_path):
                pass

        # 解放を合図し、待機して取得できること
        release_file.write_text("go", encoding="utf-8")
        with render_module.render_lock(timeout_seconds=5.0, lock_path=lock_path):
            pass
    finally:
        release_file.write_text("go", encoding="utf-8")
        proc.wait(timeout=10)
    assert proc.returncode == 0


def test_render_parallel_isolated_profiles_and_cleanup(monkeypatch, tmp_path):
    @asynccontextmanager
    async def fake_driver():
        yield object()

    lock_path = tmp_path / "mock-render.lock"
    seen_profiles: list[Path] = []
    active = 0
    max_active = 0
    guard = threading.Lock()

    async def fake_render(factory, server, views, config, preset, out, *,
                          section_max_y=None, profile_dir=None):
        nonlocal active, max_active
        assert profile_dir is not None
        assert profile_dir.is_dir()
        with guard:
            active += 1
            max_active = max(max_active, active)
            seen_profiles.append(profile_dir)
        time.sleep(0.04)
        with guard:
            active -= 1
        return {v: b"\x89PNG\r\n\x1a\nmock" for v in views}

    class FakeServer:
        def __init__(self, prepared, assets):
            self.token = "tok"
            self.closed = False

        def start(self):
            pass

        def close(self):
            self.closed = True

    monkeypatch.setattr(render_module, "_playwright", lambda: fake_driver)
    monkeypatch.setattr(render_module, "_render", fake_render)
    monkeypatch.setattr(render_module, "ViewerServer", FakeServer)

    def run_one(idx: int) -> list[Path]:
        prepared = SimpleNamespace(
            input=Path(f"house_{idx}.scene.json.gz"),
            config={
                "render": {"gpu": "swiftshader", "timeout_seconds": 10},
                "preview": {"shader": "vanilla"},
            },
        )
        return render_module.render(
            prepared, tmp_path, tmp_path / "out",
            views=("front",), lock_path=lock_path,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        outputs = list(pool.map(run_one, range(4)))

    assert max_active == 1
    assert len(seen_profiles) == 4
    assert len(set(seen_profiles)) == 4
    assert all(not p.exists() for p in seen_profiles)
    assert all(paths[0].is_file() for paths in outputs)


def test_apply_lighting_and_cli_validation():
    original_preview = {
        "enabled": True,
        "shader": "cinematic",
        "shadows": True,
        "brightness": 0.5,
        "timeOfDay": 13000,
        "blockLight": False,
        "quality": "high",
    }
    scene = {"formatVersion": 1, "size": [10, 10, 10], "preview": dict(original_preview)}
    prepared = SimpleNamespace(
        scene=scene,
        raw_scene=json.dumps(scene).encode("utf-8"),
        config={"preview": {"shader": "cinematic"}},
    )

    vanilla_prepared, vanilla_preset = render_module._apply_lighting(prepared, "vanilla")
    assert vanilla_prepared is prepared
    assert vanilla_preset == "cinematic"

    insp_prepared, insp_preset = render_module._apply_lighting(prepared, "inspection")
    assert insp_prepared is not prepared
    assert insp_preset == "vanilla"
    assert insp_prepared.scene["preview"]["shadows"] is False
    assert insp_prepared.scene["preview"]["brightness"] == 1.0
    assert insp_prepared.scene["preview"]["timeOfDay"] == 6000
    assert insp_prepared.scene["preview"]["blockLight"] is True
    assert insp_prepared.scene["preview"]["shader"] == "vanilla"
    assert json.loads(insp_prepared.raw_scene)["preview"] == insp_prepared.scene["preview"]
    # 元のpreparedは不変であること
    assert prepared.scene["preview"] == original_preview

    with pytest.raises(BlueprintError, match="lighting"):
        render_module._apply_lighting(prepared, "unknown")

    assert main(["render", "--setup", "--lighting", "inspection"]) == 2


def test_pad_scene_horizontal_preserves_schema_across_chunk_boundary():
    import base64

    sx, sy, sz = 16, 2, 16
    blocks = np.zeros((sy, sz, sx), dtype="<u2")
    sources = np.zeros((sy, sz, sx), dtype="<u4")
    # コーナーと16境界端(x=15, z=15)にブロックを配置
    blocks[0, 0, 0] = 1
    blocks[1, 15, 15] = 1
    sources[1, 15, 15] = 7
    scene = {
        "formatVersion": 1,
        "minecraftVersion": "1.21.11",
        "engine": {"version": "1.0.0", "commit": "test"},
        "source": {"kind": "blueprint", "path": "test.json", "sha256": "0" * 64},
        "size": [sx, sy, sz],
        "origin": [0, 0, 0],
        "palette": [
            {
                "state": "minecraft:air", "render": "invisible",
                "emission": 0, "opacity": 0, "tint": "none",
            },
            {
                "state": "minecraft:stone", "render": "model",
                "emission": 0, "opacity": 15, "tint": "none",
            },
        ],
        "chunks": [{
            "at": [0, 0, 0],
            "blocks": base64.b64encode(blocks.tobytes()).decode("ascii"),
            "sources": base64.b64encode(sources.tobytes()).decode("ascii"),
        }],
        "indexWidth": 16,
        "sources": [{"id": 7, "element": "wall"}],
        "blockEntities": [{"at": [15, 1, 15], "id": "minecraft:chest"}],
        "environment": {
            "biome": "plains",
            "tints": {
                "grass": {"l": 0.5, "a": -0.1, "b": 0.1},
                "foliage": {"l": 0.5, "a": -0.1, "b": 0.1},
                "water": {"l": 0.5, "a": 0.0, "b": -0.1},
            },
        },
        "preview": {
            "enabled": True, "shader": "vanilla", "shadows": True,
            "brightness": 0.5, "timeOfDay": 6000, "blockLight": True, "quality": "auto",
        },
    }
    padded = render_module._pad_scene_horizontal(scene, pad=1)
    validate_schema(padded, load_schema("scene.schema.json"), "scene")
    assert padded["size"] == [18, 2, 18]
    assert padded["origin"] == [-1, 0, -1]
    assert padded["blockEntities"] == [{"at": [16, 1, 16], "id": "minecraft:chest"}]

    # 境界を跨いだ新チャンク (16, 0, 16) に元の (15, 1, 15) が (16, 1, 16) として移動していること
    by_at = {tuple(c["at"]): c for c in padded["chunks"]}
    assert (0, 0, 0) in by_at
    assert (16, 0, 16) in by_at
    corner_chunk = by_at[(16, 0, 16)]
    c_blocks = np.frombuffer(
        base64.b64decode(corner_chunk["blocks"]), dtype="<u2",
    ).reshape((2, 2, 2))
    c_sources = np.frombuffer(
        base64.b64decode(corner_chunk["sources"]), dtype="<u4",
    ).reshape((2, 2, 2))
    assert int(c_blocks[1, 0, 0]) == 1
    assert int(c_sources[1, 0, 0]) == 7


def test_render_lock_timeout_raises_blueprint_error(monkeypatch, tmp_path):
    @asynccontextmanager
    async def fake_driver():
        yield object()

    lock_path = tmp_path / "busy.lock"
    monkeypatch.setattr(render_module, "_playwright", lambda: fake_driver)

    prepared = SimpleNamespace(
        input=Path("busy.scene.json.gz"),
        config={
            "render": {"gpu": "swiftshader", "timeout_seconds": 0.1},
            "preview": {"shader": "vanilla"},
        },
    )

    entered = threading.Event()
    release = threading.Event()

    def hold():
        with render_module.render_lock(timeout_seconds=5.0, lock_path=lock_path):
            entered.set()
            release.wait(timeout=5.0)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert entered.wait(timeout=5.0)
        with pytest.raises(BlueprintError, match="完了待ち"):
            render_module.render(
                prepared, tmp_path, tmp_path / "out",
                views=("front",), lock_path=lock_path,
            )
    finally:
        release.set()
        holder.join(timeout=5.0)


def _assert_valid_png(path: Path) -> np.ndarray:
    assert path.is_file()
    with Image.open(path) as img:
        assert img.format == "PNG"
        assert img.size == (
            render_module.VIEWPORT["width"],
            render_module.VIEWPORT["height"],
        )
        rgb = np.asarray(img.convert("RGB"), dtype=np.float32)
    assert float(rgb.std()) > 1.0
    return rgb


def _subject_luminance_stats(rgb: np.ndarray) -> tuple[float, float]:
    """空背景を除いた建物領域の平均輝度と上位75%輝度を算出する。"""
    # 四隅の平均色を空の背景色とみなす
    corners = np.stack([rgb[0, 0], rgb[0, -1], rgb[-1, 0], rgb[-1, -1]], axis=0)
    bg = np.median(corners, axis=0)
    dist = np.linalg.norm(rgb - bg, axis=2)
    mask = dist > 15.0
    assert int(mask.sum()) > 1000, "建物領域のピクセル数が不足しています"
    luma = 0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2]
    subject = luma[mask]
    return float(subject.mean()), float(np.percentile(subject, 75))


@pytest.mark.skipif(
    not _has_real_render_env(),
    reason="Playwright Chromium または Minecraft 1.21.11 アセットキャッシュが未導入",
)
def test_real_headless_render_3_parallel_threads_and_processes(tmp_path):
    bp_json = json.dumps(_japanese_house_blueprint())
    assets_dir = _cache_root() / "assets" / "1.21.11"
    lock_path = tmp_path / "real-render.lock"

    # 1) マルチスレッド 3 並列（各スレッドが独立した入力・出力で同時にrenderを呼ぶ）
    def run_thread(idx: int) -> Path:
        work_dir = tmp_path / f"thread-{idx}"
        work_dir.mkdir(parents=True, exist_ok=True)
        bp_path = work_dir / f"house_t{idx}.json"
        bp_path.write_text(bp_json, encoding="utf-8")
        out_dir = work_dir / "png"
        prepared = prepare_input(
            bp_path,
            output=work_dir / f"house_t{idx}.schem",
            overrides=["render.gpu=swiftshader", "render.timeout_seconds=120"],
        )
        paths = render_module.render(
            prepared,
            assets_dir,
            out_dir,
            views=("front",),
            lighting="inspection",
            lock_path=lock_path,
        )
        assert len(paths) == 1
        return paths[0]

    with ThreadPoolExecutor(max_workers=3) as pool:
        thread_paths = list(pool.map(run_thread, range(3)))

    for p in thread_paths:
        _assert_valid_png(p)

    # 2) マルチプロセス 3 並列
    worker_script = (
        "import pathlib, sys\n"
        "from mcblueprint.render import render\n"
        "from mcblueprint.viewer_input import prepare_input\n"
        "bp = pathlib.Path(sys.argv[1])\n"
        "work = pathlib.Path(sys.argv[2])\n"
        "assets = pathlib.Path(sys.argv[3])\n"
        "lock = pathlib.Path(sys.argv[4])\n"
        "idx = sys.argv[5]\n"
        "prepared = prepare_input(\n"
        "    bp, output=work / f'house_p{idx}.schem',\n"
        "    overrides=['render.gpu=swiftshader', 'render.timeout_seconds=120'],\n"
        ")\n"
        "paths = render(\n"
        "    prepared, assets, work / 'png',\n"
        "    views=('front',), lighting='inspection', lock_path=lock,\n"
        ")\n"
        "print(paths[0])\n"
    )
    procs = []
    for idx in range(3):
        work_dir = tmp_path / f"proc-{idx}"
        work_dir.mkdir(parents=True, exist_ok=True)
        bp_path = work_dir / f"house_p{idx}.json"
        bp_path.write_text(bp_json, encoding="utf-8")
        procs.append(
            subprocess.Popen(
                [
                    sys.executable, "-c", worker_script,
                    str(bp_path), str(work_dir), str(assets_dir), str(lock_path), str(idx),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        )

    proc_paths: list[Path] = []
    for proc in procs:
        stdout, stderr = proc.communicate(timeout=180)
        assert proc.returncode == 0, f"subprocess failed: {stderr}"
        lines = [line.strip() for line in stdout.splitlines() if line.strip()]
        proc_paths.append(Path(lines[-1]))

    assert len(proc_paths) == 3
    for p in proc_paths:
        _assert_valid_png(p)


@pytest.mark.skipif(
    not _has_real_render_env(),
    reason="Playwright Chromium または Minecraft 1.21.11 アセットキャッシュが未導入",
)
def test_real_headless_render_inspection_lighting_brightens_front_facade(tmp_path):
    bp_path = tmp_path / "japanese_house.json"
    bp_path.write_text(json.dumps(_japanese_house_blueprint()), encoding="utf-8")
    assets_dir = _cache_root() / "assets" / "1.21.11"
    lock_path = tmp_path / "lighting-render.lock"

    prepared = prepare_input(
        bp_path,
        output=tmp_path / "work" / "japanese_house.schem",
        overrides=["render.gpu=swiftshader", "render.timeout_seconds=120"],
    )

    vanilla_paths = render_module.render(
        prepared,
        assets_dir,
        tmp_path / "vanilla",
        views=("front",),
        lighting="vanilla",
        lock_path=lock_path,
    )
    inspection_paths = render_module.render(
        prepared,
        assets_dir,
        tmp_path / "inspection",
        views=("front",),
        lighting="inspection",
        lock_path=lock_path,
    )

    vanilla_rgb = _assert_valid_png(vanilla_paths[0])
    inspection_rgb = _assert_valid_png(inspection_paths[0])

    v_mean, v_p75 = _subject_luminance_stats(vanilla_rgb)
    i_mean, i_p75 = _subject_luminance_stats(inspection_rgb)

    # 検査用照明は正面の暗部潰れを抑え、白壁・窓の平均輝度および上位輝度を明確に向上させること
    assert i_mean > v_mean + 10.0, (
        f"mean luma not improved: vanilla={v_mean:.2f}, insp={i_mean:.2f}"
    )
    assert i_p75 > v_p75 + 15.0, (
        f"p75 luma not improved: vanilla={v_p75:.2f}, insp={i_p75:.2f}"
    )
