"""ビルドごとの現在状態と楽観ロック。"""

import json
import math
import re
from pathlib import Path, PureWindowsPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt

from mcblueprint.errors import BlueprintError
from mcblueprint.output_lock import lock_paths
from mcblueprint.v2.block_index import DEFAULT_MINECRAFT_VERSION
from mcblueprint.v2.physics import DEFAULT_PHYSICS_POLICY, PhysicsPolicy
from mcblueprint.viewer_input import atomic_write


def identifier(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", value) or PureWindowsPath(value).is_reserved():
        raise BlueprintError("識別子には英数字・ハイフン・下線のみ使用できます（予約名を除く）")
    return value


def confined(root: Path, *parts: str) -> Path:
    path = root.joinpath(*parts)
    if not path.is_relative_to(root) or path.resolve() != path:
        raise BlueprintError("保存先のリンクや相対参照は使用できません")
    return path


class SceneState(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, populate_by_name=True
    )
    format_version: Literal[1] = Field(default=1, alias="formatVersion")
    build_id: str = Field(alias="buildId")
    revision: PositiveInt
    minecraft_version: str = Field(default=DEFAULT_MINECRAFT_VERSION, alias="minecraftVersion")
    physics_policy: PhysicsPolicy = Field(default=DEFAULT_PHYSICS_POLICY, alias="physicsPolicy")
    scene: dict
    repair_patches: list[dict] = Field(default_factory=list, alias="repairPatches")
    metadata: dict = Field(default_factory=dict)


class RevisionConflict(BlueprintError):
    def __init__(self, current: SceneState | None):
        self.revision = current.revision if current else 0
        self.summary = current.metadata if current else {}
        super().__init__("リビジョンが一致しません")


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise BlueprintError("状態に重複キーがあります")
    return data


def _finite(value):
    number = float(value)
    if not math.isfinite(number):
        raise BlueprintError("状態に非有限数があります")
    return number


class SceneStateStore:
    """最新状態のみを保存する。新規作成時の期待リビジョンは 0。"""

    def __init__(self, root: Path):
        self.root = Path(root).resolve()

    def _path(self, build_id: str) -> Path:
        return confined(self.root, "builds", identifier(build_id), "state.json")

    def load(self, build_id: str, expected_revision: int | None = None) -> SceneState | None:
        """未作成なら None、指定リビジョンと異なる場合は RevisionConflict。"""
        path = self._path(build_id)
        state = None
        if path.exists():
            raw = json.loads(
                path.read_bytes(),
                object_pairs_hook=_unique,
                parse_constant=_finite,
                parse_float=_finite,
            )
            if raw.get("formatVersion") != 1 or raw.get("buildId") != build_id:
                raise BlueprintError("保存状態の形式または識別子が一致しません")
            state = SceneState.model_validate(raw)
            if (
                state.scene.get("minecraftVersion", state.minecraft_version)
                != state.minecraft_version
            ):
                raise BlueprintError("保存状態の Minecraft 版が一致しません")
        if expected_revision is not None and expected_revision != (state.revision if state else 0):
            raise RevisionConflict(state)
        return state

    def save(self, state: SceneState, expected_revision: int) -> None:
        """検証中に別の更新があれば破棄し、連続する次の版だけを原子的に保存する。"""
        path = self._path(state.build_id)
        if state.revision != expected_revision + 1:
            raise BlueprintError("次のリビジョンを指定してください")
        raw = json.dumps(state.model_dump(by_alias=True), allow_nan=False, ensure_ascii=False)
        try:
            with lock_paths(path):
                current = self.load(state.build_id, expected_revision)
                if current and current.minecraft_version != state.minecraft_version:
                    raise BlueprintError("同一ビルドの Minecraft 版は変更できません")
                atomic_write(path, raw.encode())
        except BlockingIOError as exc:
            raise RevisionConflict(self.load(state.build_id)) from exc
