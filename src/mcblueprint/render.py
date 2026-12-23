"""同梱viewerを専用のヘッドレスChromiumで撮影する。"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import errno
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit

import numpy as np

from mcblueprint.assets import _cache_root
from mcblueprint.errors import BlueprintError
from mcblueprint.viewer_input import ViewerInput, atomic_write
from mcblueprint.viewer_server import ViewerServer

VIEWS = ("iso", "front", "top")
SECTION_VIEW = "horizontal-section"
LIGHTING_PRESETS = ("vanilla", "inspection")
INSPECTION_PREVIEW_OVERRIDES = {
    "shader": "vanilla",
    "shadows": False,
    "brightness": 1.0,
    "timeOfDay": 6000,
    "blockLight": True,
}
VIEWPORT = {"width": 1280, "height": 720}
SWIFTSHADER_ARGS = [
    "--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader",
]
_LOCK_POLL_INTERVAL = 0.05
_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[str, threading.Lock] = {}
INSTALL = 'pip install ".[render]"（cloneしたリポジトリのルートで実行）'
SETUP = "mcblueprint render --setup"
PROBE = """() => {
    const gl = document.createElement('canvas').getContext('webgl2');
    if (!gl) return null;
    const debug = gl.getExtension('WEBGL_debug_renderer_info');
    const renderer = gl.getParameter(debug ? debug.UNMASKED_RENDERER_WEBGL : gl.RENDERER);
    gl.getExtension('WEBGL_lose_context')?.loseContext();
    return renderer;
}"""
READY = """() => window.viewer?.ready === true ||
    document.querySelector('[role="alert"]') !== null"""
APPLY_SECTION = """async (maxY) => {
    const slider = document.querySelector('#section');
    if (!slider) throw new Error('#section が見つかりません');
    slider.value = String(maxY);
    const output = document.querySelector('#section-value');
    if (output) output.textContent = String(maxY);
    await window.viewer.renderFrame();
}"""


def compute_horizontal_section_max_y(scene: dict, *, headroom: int = 4) -> int:
    """地下空洞の主床面と歩行頭上を含む代表水平断面のmaxYを決定的に算出する。"""
    sx, sy, sz = scene["size"]
    if sy <= 0:
        raise BlueprintError("sceneの高さが不正です")
    dtype = "<u2" if scene["indexWidth"] == 16 else "<u4"
    solid = np.zeros((sy, sz, sx), dtype=bool)
    for chunk in scene["chunks"]:
        cx, cy, cz = chunk["at"]
        csx, csy, csz = min(16, sx - cx), min(16, sy - cy), min(16, sz - cz)
        blocks = np.frombuffer(
            base64.b64decode(chunk["blocks"]), dtype=dtype,
        ).reshape((csy, csz, csx))
        solid[cy:cy + csy, cz:cz + csz, cx:cx + csx] = blocks != 0
    has_any = solid.any(axis=0)
    top_y = (sy - 1) - np.argmax(solid[::-1], axis=0)
    best_y, best_count = None, 0
    for y in range(max(0, sy - 2)):
        mask = solid[y] & (~solid[y + 1]) & (~solid[y + 2]) & has_any & ((y + 2) < top_y)
        count = int(mask.sum())
        if count > best_count:
            best_count = count
            best_y = y
    floor_y = best_y if best_y is not None else sy // 2
    return min(sy - 1, max(0, floor_y + headroom))


def _playwright():
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise BlueprintError(f"render extraが必要です。{INSTALL} を実行してください") from exc
    return async_playwright


def setup() -> None:
    """現在のPythonのPlaywrightに対応するChromiumのみ取得する。OS依存は導入しない。"""
    _playwright()
    try:
        result = subprocess.run(
            [sys.executable, "-m", "playwright", "install", "chromium", "--no-shell"],
            check=False,
        )
    except OSError as exc:
        raise BlueprintError(f"Chromiumの取得を開始できません。{INSTALL}: {exc}") from exc
    if result.returncode:
        raise BlueprintError(
            f"Chromiumの取得に失敗しました。通信環境を確認し {SETUP} を再実行してください"
        )


class _WebGLUnavailable(BlueprintError):
    pass


def _render_lock_path() -> Path:
    override = os.environ.get("MCBLUEPRINT_RENDER_LOCK_PATH")
    if override:
        return Path(override)
    return _cache_root() / "locks" / "render.lock"


def _remove_tree_with_retry(path: Path, *, attempts: int = 5) -> None:
    for attempt in range(attempts):
        if not path.exists():
            return
        try:
            shutil.rmtree(path)
            return
        except OSError:
            if attempt + 1 >= attempts:
                shutil.rmtree(path, ignore_errors=True)
                return
            time.sleep(0.05 * (attempt + 1))


@contextmanager
def _isolated_profile_dir() -> Iterator[Path]:
    """Chromium実行ごとに独立した一時プロファイルディレクトリを用意し、終了時に削除する。"""
    profile_dir = Path(tempfile.mkdtemp(prefix="mcblueprint-render-profile-"))
    try:
        yield profile_dir
    finally:
        _remove_tree_with_retry(profile_dir)


@contextmanager
def render_lock(
    timeout_seconds: float | None = None,
    *,
    lock_path: Path | None = None,
) -> Iterator[None]:
    """ヘッドレス描画の並列競合を防ぐため、スレッド間およびプロセス間の排他ロックを取得する。"""
    if timeout_seconds is not None and timeout_seconds < 0:
        raise ValueError("timeout_secondsは0以上で指定してください")
    path = (lock_path or _render_lock_path()).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    key = os.path.normcase(str(path))
    deadline = None if timeout_seconds is None else time.monotonic() + float(timeout_seconds)

    with _PROCESS_LOCKS_GUARD:
        thread_lock = _PROCESS_LOCKS.setdefault(key, threading.Lock())

    if deadline is None:
        acquired_thread = thread_lock.acquire()
    else:
        acquired_thread = thread_lock.acquire(timeout=max(0.0, deadline - time.monotonic()))
    if not acquired_thread:
        raise TimeoutError("renderロックの取得がタイムアウトしました")

    try:
        with path.open("a+b") as stream:
            fd = stream.fileno()
            locked = False
            if os.name == "nt":
                import msvcrt

                stream.seek(0, os.SEEK_END)
                if stream.tell() == 0:
                    stream.write(b"0")
                    stream.flush()
                while True:
                    stream.seek(0)
                    try:
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError as exc:
                        if exc.errno not in (errno.EACCES, errno.EDEADLK, 13, 36):
                            raise
                        if deadline is not None:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise TimeoutError(
                                    "renderロックの取得がタイムアウトしました"
                                ) from exc
                            time.sleep(min(_LOCK_POLL_INTERVAL, remaining))
                        else:
                            time.sleep(_LOCK_POLL_INTERVAL)
                try:
                    yield
                finally:
                    if locked:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                        break
                    except OSError as exc:
                        if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                            raise
                        if deadline is not None:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise TimeoutError(
                                    "renderロックの取得がタイムアウトしました"
                                ) from exc
                            time.sleep(min(_LOCK_POLL_INTERVAL, remaining))
                        else:
                            time.sleep(_LOCK_POLL_INTERVAL)
                try:
                    yield
                finally:
                    if locked:
                        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        thread_lock.release()


def _pad_scene_horizontal(scene: dict, *, pad: int = 1) -> dict:
    """軒下や境界付近の正面壁へ空光が正しく流入するよう、水平周囲へ空気パディングを追加する。"""
    if pad <= 0 or "chunks" not in scene or "size" not in scene:
        return dict(scene)
    sx, sy, sz = scene["size"]
    nsx, nsy, nsz = sx + pad * 2, sy, sz + pad * 2
    dtype = "<u2" if scene.get("indexWidth", 16) == 16 else "<u4"

    new_chunks: dict[tuple[int, int, int], tuple[np.ndarray, np.ndarray]] = {}

    def _get_chunk(cx: int, cy: int, cz: int) -> tuple[np.ndarray, np.ndarray]:
        key = (cx, cy, cz)
        pair = new_chunks.get(key)
        if pair is None:
            csx, csy, csz = min(16, nsx - cx), min(16, nsy - cy), min(16, nsz - cz)
            pair = (
                np.zeros((csy, csz, csx), dtype=dtype),
                np.zeros((csy, csz, csx), dtype="<u4"),
            )
            new_chunks[key] = pair
        return pair

    for chunk in scene["chunks"]:
        cx, cy, cz = chunk["at"]
        csx, csy, csz = min(16, sx - cx), min(16, sy - cy), min(16, sz - cz)
        blocks = np.frombuffer(
            base64.b64decode(chunk["blocks"]), dtype=dtype,
        ).reshape((csy, csz, csx))
        sources = np.frombuffer(
            base64.b64decode(chunk["sources"]), dtype="<u4",
        ).reshape((csy, csz, csx))

        # 新座標 [cx + pad, cx + pad + csx) と [cz + pad, cz + pad + csz) を16境界で分割コピー
        x_start, x_end = cx + pad, cx + pad + csx
        z_start, z_end = cz + pad, cz + pad + csz
        x_ranges: list[tuple[int, int, int]] = []
        cur_x = x_start
        while cur_x < x_end:
            ncx = (cur_x // 16) * 16
            seg_end = min(x_end, ncx + 16)
            x_ranges.append((ncx, cur_x, seg_end))
            cur_x = seg_end
        z_ranges: list[tuple[int, int, int]] = []
        cur_z = z_start
        while cur_z < z_end:
            ncz = (cur_z // 16) * 16
            seg_end = min(z_end, ncz + 16)
            z_ranges.append((ncz, cur_z, seg_end))
            cur_z = seg_end

        for ncz, zs, ze in z_ranges:
            sz0, sz1 = zs - z_start, ze - z_start
            dz0, dz1 = zs - ncz, ze - ncz
            for ncx, xs, xe in x_ranges:
                sx0, sx1 = xs - x_start, xe - x_start
                dx0, dx1 = xs - ncx, xe - ncx
                sub_b = blocks[:, sz0:sz1, sx0:sx1]
                if not np.any(sub_b):
                    continue
                dst_b, dst_s = _get_chunk(ncx, cy, ncz)
                dst_b[:, dz0:dz1, dx0:dx1] = sub_b
                dst_s[:, dz0:dz1, dx0:dx1] = sources[:, sz0:sz1, sx0:sx1]

    encoded_chunks = []
    for ncx, ncy, ncz in sorted(new_chunks, key=lambda k: (k[1], k[2], k[0])):
        dst_b, dst_s = new_chunks[(ncx, ncy, ncz)]
        if not np.any(dst_b):
            continue
        encoded_chunks.append({
            "at": [ncx, ncy, ncz],
            "blocks": base64.b64encode(dst_b.tobytes()).decode("ascii"),
            "sources": base64.b64encode(dst_s.tobytes()).decode("ascii"),
        })

    padded = dict(scene)
    padded["size"] = [nsx, nsy, nsz]
    if "origin" in scene:
        ox, oy, oz = scene["origin"]
        padded["origin"] = [ox - pad, oy, oz - pad]
    padded["chunks"] = encoded_chunks
    if "blockEntities" in scene:
        padded["blockEntities"] = [
            {**be, "at": [be["at"][0] + pad, be["at"][1], be["at"][2] + pad]}
            for be in scene["blockEntities"]
        ]
    return padded


def _apply_lighting(prepared: ViewerInput, lighting: str) -> tuple[ViewerInput, str]:
    """指定された照明プリセットに応じた配信用入力とシェーダープリセットを返す。"""
    if lighting not in LIGHTING_PRESETS:
        raise BlueprintError(
            f"lightingは{', '.join(LIGHTING_PRESETS)}のいずれかを指定してください"
        )
    if lighting == "vanilla":
        return prepared, prepared.config["preview"]["shader"]

    # 検査用照明では元のpreparedやディスク上のsceneを変更せず、配信用コピーのみ上書きする。
    scene = _pad_scene_horizontal(prepared.scene, pad=1)
    scene["preview"] = {**prepared.scene["preview"], **INSPECTION_PREVIEW_OVERRIDES}
    raw_scene = (
        json.dumps(scene, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    if dataclasses.is_dataclass(prepared):
        updated = dataclasses.replace(prepared, scene=scene, raw_scene=raw_scene)
    else:
        updated = SimpleNamespace(**vars(prepared))
        updated.scene = scene
        updated.raw_scene = raw_scene
    return updated, "vanilla"


async def _capture_on_context(context, browser_version: str, server, views, preset, software, out,
                              *, section_max_y: int | None = None):
    async def guard(route):
        url = urlsplit(route.request.url)
        if f"{url.scheme}://{url.netloc}" == server.origin:
            await route.continue_()
        else:
            await route.abort()

    await context.route("**/*", guard)
    existing_pages = getattr(context, "pages", None)
    page = existing_pages[0] if existing_pages else await context.new_page()
    renderer = await page.evaluate(PROBE)
    if renderer is None:
        raise _WebGLUnavailable("WebGL2 contextを作成できません")
    print(f"Chromium {browser_version}; WebGL renderer: {renderer}", file=out)
    if software and "swiftshader" not in renderer.lower():
        raise BlueprintError(f"SwiftShaderが使われていません: {renderer}")
    images = {}
    for view in views:
        query = urlencode({"still": view, "preset": preset})
        await page.goto(f"{server.origin}/?{query}#token={server.token}",
                        wait_until="domcontentloaded", timeout=0)
        await page.wait_for_function(READY, timeout=0)
        alert = await page.locator('[role="alert"]').all_text_contents()
        if alert:
            raise BlueprintError(f"viewer: {'; '.join(alert)}")
        images[view] = await page.locator("#viewport canvas").screenshot(
            type="png", timeout=0,
        )
    if section_max_y is not None:
        query = urlencode({"still": "top", "preset": preset})
        await page.goto(f"{server.origin}/?{query}#token={server.token}",
                        wait_until="domcontentloaded", timeout=0)
        await page.wait_for_function(READY, timeout=0)
        alert = await page.locator('[role="alert"]').all_text_contents()
        if alert:
            raise BlueprintError(f"viewer: {'; '.join(alert)}")
        await page.evaluate(APPLY_SECTION, section_max_y)
        alert = await page.locator('[role="alert"]').all_text_contents()
        if alert:
            raise BlueprintError(f"viewer: {'; '.join(alert)}")
        images[SECTION_VIEW] = await page.locator("#viewport canvas").screenshot(
            type="png", timeout=0,
        )
    return images


async def _capture(playwright, server, views, preset, software, out, *,
                   section_max_y: int | None = None,
                   profile_dir: Path | None = None):
    args = SWIFTSHADER_ARGS if software else []
    if profile_dir is not None and hasattr(playwright.chromium, "launch_persistent_context"):
        profile_dir.mkdir(parents=True, exist_ok=True)
        context = await playwright.chromium.launch_persistent_context(
            str(profile_dir),
            channel="chromium",
            headless=True,
            chromium_sandbox=True,
            args=args,
            viewport=VIEWPORT,
            device_scale_factor=1,
            service_workers="block",
        )
        try:
            browser_version = context.browser.version if context.browser else "unknown"
            return await _capture_on_context(
                context, browser_version, server, views, preset, software, out,
                section_max_y=section_max_y,
            )
        finally:
            await context.close()

    browser = await playwright.chromium.launch(
        channel="chromium", headless=True, chromium_sandbox=True,
        args=args,
    )
    try:
        context = await browser.new_context(
            viewport=VIEWPORT, device_scale_factor=1, service_workers="block",
        )
        try:
            return await _capture_on_context(
                context, browser.version, server, views, preset, software, out,
                section_max_y=section_max_y,
            )
        finally:
            await context.close()
    finally:
        await browser.close()


async def _render(playwright_factory, server, views, config, preset, out, *,
                  section_max_y: int | None = None,
                  profile_dir: Path | None = None):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + config["timeout_seconds"]
    kwargs = {"section_max_y": section_max_y} if section_max_y is not None else {}
    primary_kwargs = {**kwargs, "profile_dir": profile_dir / "primary"} if profile_dir else kwargs
    fallback_kwargs = {**kwargs, "profile_dir": profile_dir / "fallback"} if profile_dir else kwargs
    try:
        # ドライバーの起動途中はキャンセルせず、入場後に期限を検査して確実に閉じる。
        async with playwright_factory() as playwright:
            async with asyncio.timeout_at(deadline):
                if loop.time() >= deadline:
                    raise TimeoutError
                software = config["gpu"] == "swiftshader"
                try:
                    return await _capture(playwright, server, views, preset, software, out,
                                          **primary_kwargs)
                except _WebGLUnavailable:
                    if software:
                        raise
                    print("WebGL2が利用できないためSwiftShaderで一度再起動します", file=out)
                    return await _capture(playwright, server, views, preset, True, out,
                                          **fallback_kwargs)
    except TimeoutError as exc:
        raise BlueprintError(
            f"{config['timeout_seconds']}秒の共通上限を超えました。"
            "入力・アセットと render.timeout_seconds を確認してください"
        ) from exc


def render(prepared: ViewerInput, assets: Path, output: Path, *,
           views: tuple[str, ...] = VIEWS, out=None,
           section_max_y: int | None = None,
           lighting: str = "vanilla",
           lock_path: Path | None = None) -> list[Path]:
    """準備済み入力を撮影し、全視点成功後に各PNGを原子的に公開する。

    viewportは1280×720、倍率1。設定の共通期限内に全視点を撮影する。
    並列呼び出し時はOSファイルロックと独立プロファイルにより安全に直列化する。
    失敗はBlueprintErrorとし、ブラウザとサーバーを閉じる。撮影失敗時は既存PNGを保つ。
    公開中のI/O失敗で複数PNG全体のロールバックは行わない。
    """
    if not views or len(set(views)) != len(views) or any(v not in VIEWS for v in views):
        raise BlueprintError("--viewsはiso,front,topから重複なしで指定してください")
    if section_max_y is not None:
        if isinstance(section_max_y, bool) or not isinstance(section_max_y, int):
            raise BlueprintError("section_max_yは整数で指定してください")
        max_height = prepared.scene["size"][1]
        if section_max_y < 0 or section_max_y >= max_height:
            raise BlueprintError(
                f"section_max_yは0以上{max_height - 1}以下で指定してください"
            )
    prepared_for_render, preset = _apply_lighting(prepared, lighting)
    factory = _playwright()
    timeout_seconds = prepared.config["render"]["timeout_seconds"]
    kwargs = {"section_max_y": section_max_y} if section_max_y is not None else {}
    try:
        with render_lock(timeout_seconds=timeout_seconds, lock_path=lock_path):
            server = ViewerServer(prepared_for_render, assets)
            try:
                server.start()
                with _isolated_profile_dir() as profile_dir:
                    images = asyncio.run(_render(
                        factory, server, views, prepared.config["render"],
                        preset, out, profile_dir=profile_dir, **kwargs,
                    ))
                stem = prepared.input.name.removesuffix(".scene.json.gz")
                if stem == prepared.input.name:
                    stem = prepared.input.stem
                paths = []
                for view, image in images.items():
                    path = Path(output) / f"{stem}-{view}.png"
                    atomic_write(path, image)
                    paths.append(path)
                return paths
            except Exception as exc:
                message = str(exc).replace(server.token, "<token>")
                raise BlueprintError(
                    f"render: {message}\nブラウザ未導入なら {SETUP} を実行してください。"
                    "LinuxのOS依存不足はPlaywright公式のシステム要件を確認してください。"
                    "WebGL2不可なら --set render.gpu=swiftshader を指定してください"
                ) from exc
            finally:
                server.close()
    except TimeoutError as exc:
        raise BlueprintError(
            f"render: 他の描画処理の完了待ちが{timeout_seconds}秒を超えました。"
            "render.timeout_seconds を確認してください"
        ) from exc
