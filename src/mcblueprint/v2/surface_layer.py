"""条件付き表層・積雪・植生配置（surface_layer）。"""

from __future__ import annotations

import random
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from mcblueprint.model.block import BlockState
from mcblueprint.model.vec import AABB, Vec3
from mcblueprint.operations.base import derive_seed, intersect
from mcblueprint.operations.replace import matches
from mcblueprint.v2.block_index import (
    DEFAULT_MINECRAFT_VERSION,
    BlockIndex,
    BlockRecord,
    load_block_index,
)
from mcblueprint.volume import BlockVolume, CellAttributes, RegionVolume

SurfacePlacementMode = Literal["above", "replace"]

_NON_SOLID_IDS = frozenset(
    {
        "minecraft:air",
        "minecraft:cave_air",
        "minecraft:void_air",
        "minecraft:water",
        "minecraft:lava",
    }
)


@dataclass(frozen=True, slots=True)
class CompiledSurfaceLayer:
    """コンパイル済みの条件表層操作。"""

    node_id: str
    root_node_id: str
    path: str
    box: AABB
    state: BlockState
    placement: SurfacePlacementMode
    min_y: int | None
    max_y: int | None
    min_slope: int | None
    max_slope: int | None
    require_sky_visible: bool
    on_blocks: tuple[BlockState, ...] | None
    exclude_blocks: tuple[BlockState, ...]
    density: float
    seed: int
    skip_reserved: bool
    attributes: CellAttributes
    on_conflict: str
    stage: int = 5
    minecraft_version: str = DEFAULT_MINECRAFT_VERSION

    def _is_air(self, state: BlockState | None) -> bool:
        return state is None or state.id in (
            "minecraft:air",
            "minecraft:cave_air",
            "minecraft:void_air",
        )

    @staticmethod
    def _effective_props(state: BlockState, rec: BlockRecord) -> dict[str, str]:
        if not state.properties:
            return dict(rec.default_properties)
        props = dict(rec.default_properties)
        props.update(state.properties)
        return props

    @staticmethod
    def _resolve_down_support_requirement(
        place_rec: BlockRecord, eff_props: Mapping[str, str]
    ) -> str | None:
        sr = place_rec.survival_rule
        kind = sr.kind
        face = sr.face
        required = sr.required_support
        if sr.when_rules:
            matched: list[Mapping[str, Any]] = [
                rule
                for rule in sr.when_rules
                if all(eff_props.get(k) == v for k, v in rule.get("when", {}).items())
            ]
            if matched:
                best = max(matched, key=lambda r: len(r.get("when", {})))
                kind = str(best.get("kind", kind))
                face = best.get("face", face)
                required = best.get("requiredSupport", required)
        if place_rec.physics.gravity or kind == "gravity":
            return "non_replaceable"
        if kind in ("solid_support", "carpet_like", "snow_layer"):
            if face == "down" or (face == "attached" and eff_props.get("face") == "floor"):
                return required
        return None

    def _is_surface_candidate(
        self,
        state: BlockState | None,
        attrs: CellAttributes,
        bindex: BlockIndex,
    ) -> bool:
        if state is None:
            return False
        if self.on_blocks is not None:
            return any(matches(state, pat) for pat in self.on_blocks)
        if state.id in _NON_SOLID_IDS:
            return False
        if attrs.role == "terrain.vegetation":
            return False
        rec = bindex.get(state.id)
        if rec is not None and (rec.physics.replaceable or not rec.is_self_supporting):
            return False
        return True

    def _can_support_above(
        self,
        surf_state: BlockState,
        bindex: BlockIndex,
        required_support: str | None,
    ) -> bool:
        if required_support is None:
            return True
        surf_rec = bindex.get(surf_state.id)
        if surf_rec is None:
            return False
        if required_support == "non_replaceable":
            return not surf_rec.physics.replaceable
        surf_eff = self._effective_props(surf_state, surf_rec)
        flags = surf_rec.support_for_state(surf_eff, "up")
        if required_support == "full":
            return flags.full
        if required_support == "center":
            return flags.center
        if required_support == "rigid":
            return flags.rigid
        if required_support == "non_air_or_carpet_support":
            return flags.carpet_support
        return True

    def _column_top_y(
        self,
        source: BlockVolume | RegionVolume,
        x: int,
        z: int,
        y_min: int,
        y_max: int,
    ) -> int | None:
        """列 (x, z) で最上部の非空気ブロック Y を返す。"""
        for y in range(y_max, y_min - 1, -1):
            st = source.get(Vec3(x, y, z))
            if not self._is_air(st):
                return y
        return None

    def apply(
        self,
        target: BlockVolume | RegionVolume,
        *,
        source: BlockVolume | RegionVolume | None = None,
        scan_y_bounds: tuple[int, int] | None = None,
    ) -> None:
        """条件に一致する表層セルへ配置する。

        ``source`` は全高＋XZ 1セルの halo を含む参照ボリューム。
        RegionVolume 実行時は ``source`` から上空露出・4近傍傾斜・上面ブロックを判定し、
        ``target.region`` 内のセルだけを書き込むことで BlockVolume と完全同値にする。
        """
        ref = source if source is not None else target
        if isinstance(target, RegionVolume):
            write_box = intersect(self.box, target.region)
            if write_box is None:
                return
            xz_min_x, xz_max_x = write_box.min.x, write_box.max.x
            xz_min_z, xz_max_z = write_box.min.z, write_box.max.z
        else:
            write_box = self.box
            xz_min_x, xz_max_x = self.box.min.x, self.box.max.x
            xz_min_z, xz_max_z = self.box.min.z, self.box.max.z

        if scan_y_bounds is not None:
            scan_min_y = min(scan_y_bounds[0], self.box.min.y)
            scan_max_y = max(scan_y_bounds[1], self.box.max.y)
        else:
            scan_min_y, scan_max_y = self.box.min.y, self.box.max.y

        bindex = load_block_index(self.minecraft_version)
        required_support: str | None = None
        if self.placement == "above":
            place_rec = bindex.get(self.state.id)
            if place_rec is not None:
                required_support = self._resolve_down_support_requirement(
                    place_rec, self._effective_props(self.state, place_rec)
                )

        # 4 近傍傾斜算出のため XZ に 1 セルの余白を取って列最高標高をキャッシュ
        top_cache: dict[tuple[int, int], int | None] = {}
        for z in range(xz_min_z - 1, xz_max_z + 2):
            for x in range(xz_min_x - 1, xz_max_x + 2):
                top_cache[(x, z)] = self._column_top_y(ref, x, z, scan_min_y, scan_max_y)

        placements: list[Vec3] = []
        for z in range(xz_min_z, xz_max_z + 1):
            for x in range(xz_min_x, xz_max_x + 1):
                if self.require_sky_visible:
                    top_y = top_cache[(x, z)]
                    if top_y is None:
                        continue
                    candidate_ys = [top_y] if self.box.min.y <= top_y <= self.box.max.y else []
                else:
                    candidate_ys = [
                        y
                        for y in range(self.box.min.y, self.box.max.y + 1)
                        if not self._is_air(ref.get(Vec3(x, y, z)))
                        and self._is_air(ref.get(Vec3(x, y + 1, z)))
                    ]

                for surf_y in candidate_ys:
                    if self.min_y is not None and surf_y < self.min_y:
                        continue
                    if self.max_y is not None and surf_y > self.max_y:
                        continue

                    surf_pos = Vec3(x, surf_y, z)
                    surf_state = ref.get(surf_pos)
                    surf_attrs = ref.attributes(surf_pos)
                    if not self._is_surface_candidate(surf_state, surf_attrs, bindex):
                        continue
                    assert surf_state is not None
                    if self.exclude_blocks and any(
                        matches(surf_state, pat) for pat in self.exclude_blocks
                    ):
                        continue
                    if self.placement == "above" and not self._can_support_above(
                        surf_state, bindex, required_support
                    ):
                        continue

                    if self.min_slope is not None or self.max_slope is not None:
                        diffs = [
                            abs(surf_y - nh)
                            for nx, nz in ((x - 1, z), (x + 1, z), (x, z - 1), (x, z + 1))
                            if (nh := top_cache.get((nx, nz))) is not None
                        ]
                        slope = max(diffs, default=0)
                        if self.min_slope is not None and slope < self.min_slope:
                            continue
                        if self.max_slope is not None and slope > self.max_slope:
                            continue

                    place_pos = Vec3(x, surf_y + 1, z) if self.placement == "above" else surf_pos
                    if not self.box.contains(place_pos):
                        continue
                    if isinstance(target, RegionVolume) and not target.region.contains(place_pos):
                        continue

                    if self.placement == "above" and not self._is_air(ref.get(place_pos)):
                        continue

                    if self.skip_reserved:
                        if (
                            ref.attributes(surf_pos).reserved is not None
                            or ref.attributes(place_pos).reserved is not None
                        ):
                            continue

                    if self.density < 1.0:
                        rng = random.Random(
                            derive_seed(
                                self.seed,
                                "v2.surface_layer",
                                f"{self.node_id}:{place_pos.x},{place_pos.y},{place_pos.z}",
                            )
                        )
                        if rng.random() >= self.density:
                            continue

                    placements.append(place_pos)

        for pos in placements:
            target.set(pos, self.state, self.attributes, on_conflict=self.on_conflict)
