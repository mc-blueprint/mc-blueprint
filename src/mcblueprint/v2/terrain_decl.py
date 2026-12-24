"""簡潔地形宣言（terrain_decl）から既存地形密度計画を決定論的に導出・キャッシュする。"""

from __future__ import annotations

import hashlib
import json
import random
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from mcblueprint.model.vec import AABB, Vec3
from mcblueprint.operations.base import ExecutionContext
from mcblueprint.operations.terrain_density import TerrainDensityOperation
from mcblueprint.operations.transform import Transform
from mcblueprint.terrain_density import TerrainDensity, plan_density
from mcblueprint.terrain_field import RELIEF, plan_terrain
from mcblueprint.volume import BlockVolume, CellAttributes, RegionVolume

TERRAIN_KINDS = frozenset(RELIEF.keys())
DEFAULT_MINECRAFT_VERSION = "26.4.1"
_MAX_CACHE_ENTRIES = 32
_PLAN_CACHE: OrderedDict[tuple[str, str], TerrainDensity] = OrderedDict()


@dataclass(frozen=True, slots=True)
class TerrainDeclSpec:
    """地形計画導出に必要な正規化済みパラメータ。"""

    bounds: AABB
    kind: str
    seed: int
    amplitude: float
    roughness: float
    erosion: float
    caves: float
    water_level: int | None
    vegetation: float
    noise_scale: float
    noise_octaves: int
    noise_persistence: float
    overhangs: bool
    arches: bool
    main_cave: bool
    entrances: int
    clearance: int

    def terrain_settings(self) -> dict[str, Any]:
        return {
            "amplitude": self.amplitude,
            "roughness": self.roughness,
            "erosion": self.erosion,
            "caves": self.caves,
            "water_level": self.water_level,
            "vegetation": self.vegetation,
            "noise": {
                "scale": self.noise_scale,
                "octaves": self.noise_octaves,
                "persistence": self.noise_persistence,
            },
        }

    def digest(self) -> str:
        payload = {
            "bounds": [self.bounds.min.to_list(), self.bounds.max.to_list()],
            "kind": self.kind,
            "seed": self.seed,
            "settings": self.terrain_settings(),
            "overhangs": self.overhangs,
            "arches": self.arches,
            "mainCave": self.main_cave,
            "entrances": self.entrances,
            "clearance": self.clearance,
        }
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def resolve_terrain_density(
    spec: TerrainDeclSpec, minecraft_version: str = DEFAULT_MINECRAFT_VERSION
) -> TerrainDensity:
    """簡潔地形宣言から TerrainDensity を決定論的に導出し、(hash, version) でキャッシュする。"""
    cache_key = (spec.digest(), minecraft_version)
    cached = _PLAN_CACHE.get(cache_key)
    if cached is not None:
        _PLAN_CACHE.move_to_end(cache_key)
        return cached

    field = plan_terrain(
        spec.bounds,
        spec.kind,
        spec.terrain_settings(),
        spec.seed,
        clearance=spec.clearance,
        organic=True,
    )
    density = plan_density(
        field,
        overhangs=spec.overhangs,
        arches=spec.arches,
        main_cave=spec.main_cave,
        entrances=spec.entrances,
        natural_features=True,
    )
    _PLAN_CACHE[cache_key] = density
    if len(_PLAN_CACHE) > _MAX_CACHE_ENTRIES:
        _PLAN_CACHE.popitem(last=False)
    return density


def clear_terrain_cache() -> None:
    """テスト・メモリ解放用に地形計画キャッシュをクリアする。"""
    _PLAN_CACHE.clear()


def terrain_cache_size() -> int:
    return len(_PLAN_CACHE)


def apply_terrain_density(
    *,
    plan: TerrainDensity,
    minecraft_version: str = DEFAULT_MINECRAFT_VERSION,
    volume: BlockVolume | RegionVolume,
    transform: Transform,
    attributes: CellAttributes,
    node_id: str,
    path: str,
    seed: int,
    on_conflict: str,
) -> None:
    """Layer 0 の TerrainDensityOperation を介して BlockVolume / RegionVolume へ展開する。"""
    op = TerrainDensityOperation(path, plan, minecraft_version)
    ctx = ExecutionContext(
        volume=volume,
        rng=random.Random(seed),
        palettes={},
        transform=transform,
        seed=seed,
        attributes=attributes,
        operation_id=node_id,
        on_conflict=on_conflict,
    )
    op.apply(ctx)


def adaptive_noise_scale(bounds: AABB) -> float:
    """terrain_decl の noise.scale 未指定時に bounds の水平寸法へ適応した波長を返す。"""
    return min(64.0, max(16.0, min(bounds.size.x, bounds.size.z) * 0.65))


def default_noise_from_mapping(
    raw: Mapping[str, Any] | None, *, bounds: AABB | None = None
) -> tuple[float, int, float]:
    default_scale = adaptive_noise_scale(bounds) if bounds is not None else 64.0
    if raw is None:
        return (default_scale, 5, 0.5)
    return (
        float(raw.get("scale", default_scale)),
        int(raw.get("octaves", 5)),
        float(raw.get("persistence", 0.5)),
    )


def terrain_world_bounds(start: Vec3, end: Vec3, transform: Transform) -> AABB:
    return transform.bounds(AABB.of(start, end))
