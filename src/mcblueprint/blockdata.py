"""版固定した blockdata v1 のブロック情報を読む（docs/ARCHITECTURE.md §10）。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from functools import cache
from importlib import resources
from importlib.resources.abc import Traversable
from typing import Any

from mcblueprint.errors import BlueprintError
from mcblueprint.model.block import BlockState


@dataclass(frozen=True)
class BlockInfo:
    id: str
    properties: dict[str, tuple[str, ...]]
    default: dict[str, str]
    material: str = "other"
    tint: str = "none"
    faces: dict[str, dict[str, Any]] = field(default_factory=dict)
    family: str | None = None
    shape: str = "full"
    weathering: dict[str, str] = field(default_factory=dict)
    light: tuple[dict[str, Any], ...] = ()
    render: str = "model"


class BlockData:
    """Block registry of one Minecraft version."""

    def __init__(
        self, version: str, blocks: dict[str, BlockInfo],
        tints: dict[str, dict[str, list[float]]] | None = None,
        families: dict[str, dict[str, str]] | None = None,
    ) -> None:
        self.version = version
        self._blocks = blocks
        self.tints = tints if tints is not None else {}
        self.families = families if families is not None else {}

    def blocks(self) -> tuple[BlockInfo, ...]:
        """この版の全ブロック情報を登録順で返す。"""
        return tuple(self._blocks.values())

    def __contains__(self, block_id: str) -> bool:
        return block_id in self._blocks

    def __len__(self) -> int:
        return len(self._blocks)

    def get(self, block_id: str) -> BlockInfo | None:
        return self._blocks.get(block_id)

    def check_state(self, state: BlockState) -> str | None:
        """Return an error message if ``state`` is not valid for this version, else None."""
        info = self._blocks.get(state.id)
        if info is None:
            return "Unknown block id."
        for name, value in state.properties:
            allowed = info.properties.get(name)
            if allowed is None:
                known = ", ".join(sorted(info.properties)) or "none"
                return f"Unknown property {name!r} for {state.id} (valid: {known})."
            if value not in allowed:
                return (
                    f"Invalid value {value!r} for property {name!r} (valid: {', '.join(allowed)})."
                )
        return None

    def complete(self, state: BlockState) -> BlockState:
        """Fill unspecified properties with defaults; the state must be valid."""
        info = self._blocks.get(state.id)
        if info is None:
            raise BlueprintError(f"Unknown block id: {state.id}")
        return state.with_defaults(info.default)

    def drawing(self, state: BlockState) -> tuple[int, int, str, str, list[float] | None]:
        """ブロック状態に一致する光・描画属性とtint色を返す。"""
        info = self._blocks.get(state.id)
        if info is None:
            raise BlueprintError(f"Unknown block id: {state.id}")
        properties = dict(state.properties)
        matches = [rule for rule in info.light if all(
            properties.get(key) == value for key, value in rule["when"].items()
        )]
        light = (max(matches, key=lambda rule: len(rule["when"])) if matches else
                 {"emission": 0, "opacity": 15})
        tint_color = self.tints.get("fixed", {}).get(state.id) if info.tint == "fixed" else None
        return light["emission"], light["opacity"], info.render, info.tint, tint_color


def _data_root() -> Traversable:
    return resources.files("mcblueprint").joinpath("data")


@cache
def _read_block_data(filename: str) -> dict[str, Any]:
    return json.loads(_data_root().joinpath("blockdata", filename).read_text(encoding="utf-8"))


@cache
def _versions() -> dict[str, dict[str, int]]:
    lock = json.loads(_data_root().joinpath("lock.json").read_text(encoding="utf-8"))
    versions = {}
    for filename in lock["blockdata"]["sha256"]:
        if filename.startswith("blockdata-") and filename.endswith(".json"):
            raw = _read_block_data(filename)
            versions[raw["minecraftVersion"]] = {"dataVersion": raw["dataVersion"]}
    return dict(sorted(versions.items(), key=lambda item: item[1]["dataVersion"]))


def supported_versions() -> list[str]:
    """Minecraft versions with bundled block data."""
    return list(_versions())


def is_supported(version: str) -> bool:
    return version in _versions()


def data_version(version: str) -> int:
    """The DataVersion stored in schematics for ``version``."""
    try:
        return _versions()[version]["dataVersion"]
    except KeyError:
        raise BlueprintError(_unsupported_message(version)) from None


def version_for_data_version(data_version: int) -> str | None:
    """The bundled version whose DataVersion is exactly ``data_version``."""
    for version, info in _versions().items():
        if info["dataVersion"] == data_version:
            return version
    return None


def nearest_version(data_version: int) -> str:
    """The newest bundled version not newer than ``data_version`` (or the oldest one
    when the file predates every bundled version)."""
    older = [v for v, info in _versions().items() if info["dataVersion"] <= data_version]
    return older[-1] if older else supported_versions()[0]


@cache
def load_block_data(version: str) -> BlockData:
    """Load (once) the block registry for ``version``."""
    if not is_supported(version):
        raise BlueprintError(_unsupported_message(version))
    raw = _read_block_data(f"blockdata-{version}.json")
    blocks = {
        block_id: BlockInfo(
            id=block_id,
            properties={name: tuple(values) for name, values in entry["properties"].items()},
            default=dict(entry["default"]),
            material=entry["material"],
            tint=entry["tint"],
            faces=entry.get("faces", {}),
            family=entry.get("family"),
            shape=entry["shape"],
            weathering=entry.get("weathering", {}),
            light=tuple(entry.get("light", ())),
            render=entry.get("render", "model"),
        )
        for block_id, entry in raw["blocks"].items()
    }
    return BlockData(version, blocks, raw["tints"], raw["families"])


def _unsupported_message(version: str) -> str:
    return (
        f"Unsupported Minecraft version {version!r}. "
        f"Supported versions: {', '.join(supported_versions())}"
    )


def verify_v2_sidecar(version: str) -> dict[str, Any]:
    """指定版の blockdata v2 サイドカーの lock・SHA-256・ベース整合を検証して返す。

    不整合・欠損・未知 formatVersion は BlueprintError を送出する。
    """
    if not is_supported(version):
        raise BlueprintError(_unsupported_message(version))
    data_root = _data_root()
    try:
        lock = json.loads(data_root.joinpath("lock.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError) as exc:
        raise BlueprintError(f"data/lock.json の読込に失敗しました: {exc}") from exc
    if not isinstance(lock, dict):
        raise BlueprintError("data/lock.json のルートは object である必要があります")

    sidecar_lock = lock.get("blockdataV2Sidecar")
    if not isinstance(sidecar_lock, dict):
        raise BlueprintError("data/lock.json に blockdataV2Sidecar 項目がありません")
    base_lock = lock.get("blockdata")
    if not isinstance(base_lock, dict):
        raise BlueprintError("data/lock.json に blockdata 項目がありません")

    sidecar_name = f"blockdata-v2-sidecar-{version}.json"
    base_name = f"blockdata-{version}.json"
    expected_sidecar_sha = sidecar_lock.get("sha256", {}).get(sidecar_name)
    expected_base_sha = sidecar_lock.get("baseBlockdataSha256", {}).get(version)
    locked_base_sha = base_lock.get("sha256", {}).get(base_name)
    if not isinstance(expected_sidecar_sha, str) or not isinstance(expected_base_sha, str):
        raise BlueprintError(f"data/lock.json に版 {version} のサイドカー登録がありません")
    if expected_base_sha != locked_base_sha:
        raise BlueprintError(
            f"data/lock.json の baseBlockdataSha256({version}) が blockdata lock と一致しません"
        )

    sidecar_res = data_root.joinpath("blockdata", "v2", sidecar_name)
    base_res = data_root.joinpath("blockdata", base_name)
    if not sidecar_res.is_file():
        raise BlueprintError(f"blockdata v2 サイドカーが見つかりません: {sidecar_name}")
    if not base_res.is_file():
        raise BlueprintError(f"ベース blockdata が見つかりません: {base_name}")

    sidecar_bytes = sidecar_res.read_bytes()
    actual_sidecar_sha = hashlib.sha256(sidecar_bytes).hexdigest()
    if actual_sidecar_sha != expected_sidecar_sha:
        raise BlueprintError(
            f"{sidecar_name} の SHA-256 が lock.json と一致しません"
        )

    actual_base_sha = hashlib.sha256(base_res.read_bytes()).hexdigest()
    if actual_base_sha != expected_base_sha:
        raise BlueprintError(
            f"{base_name} の実 SHA-256 が baseBlockdataSha256 と一致しません"
        )

    try:
        raw = json.loads(sidecar_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise BlueprintError(f"{sidecar_name} の JSON が不正です: {exc}") from exc
    if not isinstance(raw, dict):
        raise BlueprintError(f"{sidecar_name} のルートは object である必要があります")
    if raw.get("formatVersion") != 1:
        raise BlueprintError(
            f"{sidecar_name} の formatVersion が未対応です: {raw.get('formatVersion')!r}"
        )
    if raw.get("minecraftVersion") != version:
        raise BlueprintError(
            f"{sidecar_name} の minecraftVersion({raw.get('minecraftVersion')!r}) が不一致です"
        )
    if raw.get("dataVersion") != data_version(version):
        raise BlueprintError(
            f"{sidecar_name} の dataVersion({raw.get('dataVersion')!r}) が不一致です"
        )
    if raw.get("baseBlockdataSha256") != actual_base_sha:
        raise BlueprintError(
            f"{sidecar_name} 内の baseBlockdataSha256 が同梱 {base_name} と一致しません"
        )
    if not isinstance(raw.get("blocks"), dict):
        raise BlueprintError(f"{sidecar_name} の blocks は object である必要があります")
    return raw


@cache
def load_v2_sidecar(version: str) -> dict[str, Any]:
    """検証済みの blockdata v2 サイドカーをキャッシュ付きで読み込む。"""
    return verify_v2_sidecar(version)
