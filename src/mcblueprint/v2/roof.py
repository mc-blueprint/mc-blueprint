"""汎用傾斜・円錐・寄棟・切妻・反り勾配屋根プリミティブ（tapered_roof）。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

from mcblueprint.model.block import BlockState
from mcblueprint.model.vec import Vec3

RoofFootprint = Literal["rect", "circle"]
RoofStyle = Literal["cone", "pyramid", "gable", "hip"]
RoofProfileKind = Literal["full", "stairs", "slab"]


@dataclass(frozen=True, slots=True)
class ResolvedRoofMaterials:
    """解決済みの屋根ブロック群。"""

    full: BlockState
    stairs: BlockState | None = None
    slab: BlockState | None = None
    ridge: BlockState | None = None
    gable_wall: BlockState | None = None


def _with_props(base: BlockState, updates: dict[str, str]) -> BlockState:
    props = dict(base.properties)
    props.update(updates)
    return BlockState(base.id, tuple(sorted(props.items())))


def _eval_curve(t: float, total_height: float, curve: float) -> float:
    """正規化距離 t (0=軒先, 1=棟/頂点) から反り勾配高さを評価する。"""
    if curve > 0.0:
        # 凹型（反り勾配）: 軒先が緩やかで棟側が急になる
        ratio = (1.0 - curve) * t + curve * (t * t)
    elif curve < 0.0:
        # 凸型（ドーム寄り）: 軒先が急で棟側が緩やかになる
        c = -curve
        ratio = (1.0 - c) * t + c * (2.0 * t - t * t)
    else:
        ratio = t
    return total_height * ratio


def _select_block(
    materials: ResolvedRoofMaterials,
    *,
    uphill: str | None,
    frac: float,
    local_slope: float,
    explicit_kind: RoofProfileKind | None,
) -> BlockState:
    if uphill is None:
        if materials.ridge is not None:
            return materials.ridge
        if explicit_kind == "slab" and materials.slab is not None:
            return _with_props(materials.slab, {"type": "bottom"})
        if explicit_kind is None and materials.slab is not None and frac < 0.45:
            return _with_props(materials.slab, {"type": "bottom"})
        return materials.full

    if explicit_kind == "slab" and materials.slab is not None:
        return _with_props(materials.slab, {"type": "bottom"})
    if explicit_kind == "stairs" and materials.stairs is not None:
        return _with_props(materials.stairs, {"facing": uphill, "half": "bottom"})
    if explicit_kind == "full":
        return materials.full

    if materials.slab is not None and frac < 0.45 and local_slope < 0.85:
        return _with_props(materials.slab, {"type": "bottom"})
    if materials.stairs is not None and (frac >= 0.45 or local_slope >= 0.85):
        return _with_props(materials.stairs, {"facing": uphill, "half": "bottom"})
    return materials.full


def generate_tapered_roof_cells(
    *,
    footprint: RoofFootprint,
    style: RoofStyle,
    width: int | None,
    depth: int | None,
    radius: float | None,
    overhang: int,
    slope: float,
    height: int | None,
    curve: float,
    ridge_axis: Literal["x", "z"],
    profile: tuple[RoofProfileKind, ...],
    materials: ResolvedRoofMaterials,
) -> list[tuple[Vec3, BlockState]]:
    """ローカル座標上の (pos, BlockState) リストを決定論的に生成する。"""
    # (x, z) -> (continuous_height, uphill_direction_or_none, edge_step_index)
    surface_map: dict[tuple[int, int], tuple[float, str | None, int]] = {}
    gable_end_coords: set[tuple[int, int]] = set()

    if footprint == "circle":
        assert radius is not None
        eff_r = radius + overhang
        max_span = max(1.0, eff_r)
        total_h = float(height) if height is not None else max(1.0, round(max_span * slope))
        bound = int(math.ceil(eff_r))
        for z in range(-bound, bound + 1):
            for x in range(-bound, bound + 1):
                dist = math.hypot(x, z)
                if dist > eff_r + 0.25:
                    continue
                t = max(0.0, min(1.0, (eff_r - dist) / eff_r)) if eff_r > 0 else 1.0
                if dist < 0.5:
                    uphill: str | None = None
                elif abs(x) >= abs(z):
                    uphill = "west" if x > 0 else "east"
                else:
                    uphill = "north" if z > 0 else "south"
                step_idx = max(0, int(round(eff_r - dist)))
                surface_map[(x, z)] = (_eval_curve(t, total_h, curve), uphill, step_idx)
    else:
        assert width is not None and depth is not None
        x_min, x_max = -overhang, width - 1 + overhang
        z_min, z_max = -overhang, depth - 1 + overhang
        cx = (width - 1) / 2.0
        cz = (depth - 1) / 2.0
        hx = (x_max - x_min) / 2.0
        hz = (z_max - z_min) / 2.0

        if style == "gable":
            max_span = max(1.0, hz if ridge_axis == "x" else hx)
        elif style == "hip":
            max_span = max(1.0, min(hx, hz))
        else:  # pyramid
            max_span = max(1.0, max(hx, hz))
        total_h = float(height) if height is not None else max(1.0, round(max_span * slope))

        for z in range(z_min, z_max + 1):
            for x in range(x_min, x_max + 1):
                dx_edge = min(x - x_min, x_max - x)
                dz_edge = min(z - z_min, z_max - z)
                if style == "gable":
                    if ridge_axis == "x":
                        t = (dz_edge / hz) if hz > 0 else 1.0
                        uphill = None if abs(z - cz) < 0.5 else ("south" if z < cz else "north")
                        step_idx = dz_edge
                        if x in (0, width - 1) and 0 <= z <= depth - 1:
                            gable_end_coords.add((x, z))
                    else:
                        t = (dx_edge / hx) if hx > 0 else 1.0
                        uphill = None if abs(x - cx) < 0.5 else ("east" if x < cx else "west")
                        step_idx = dx_edge
                        if z in (0, depth - 1) and 0 <= x <= width - 1:
                            gable_end_coords.add((x, z))
                elif style == "hip":
                    max_edge = min(hx, hz)
                    edge_dist = min(dx_edge, dz_edge)
                    t = (edge_dist / max_edge) if max_edge > 0 else 1.0
                    if edge_dist >= max_edge - 0.5:
                        uphill = None
                    elif dx_edge < dz_edge:
                        uphill = "east" if x < cx else "west"
                    elif dz_edge < dx_edge:
                        uphill = "south" if z < cz else "north"
                    elif hx >= hz:
                        uphill = "south" if z < cz else "north"
                    else:
                        uphill = "east" if x < cx else "west"
                    step_idx = edge_dist
                else:  # pyramid
                    nx = (abs(x - cx) / hx) if hx > 0 else 0.0
                    nz = (abs(z - cz) / hz) if hz > 0 else 0.0
                    d_norm = max(nx, nz)
                    t = max(0.0, min(1.0, 1.0 - d_norm))
                    if d_norm < 1e-6:
                        uphill = None
                    elif nx >= nz:
                        uphill = "west" if x > cx else "east"
                    else:
                        uphill = "north" if z > cz else "south"
                    step_idx = min(dx_edge, dz_edge)

                surface_map[(x, z)] = (_eval_curve(t, total_h, curve), uphill, step_idx)

    y_int_map = {k: int(math.floor(v[0])) for k, v in surface_map.items()}
    cells: list[tuple[Vec3, BlockState]] = []

    for (x, z) in sorted(surface_map, key=lambda p: (p[1], p[0])):
        y_f, uphill, step_idx = surface_map[(x, z)]
        y_int = y_int_map[(x, z)]
        frac = y_f - y_int

        neighbor_heights = [
            surface_map[(nx, nz)][0]
            for nx, nz in ((x - 1, z), (x + 1, z), (x, z - 1), (x, z + 1))
            if (nx, nz) in surface_map
        ]
        if neighbor_heights:
            local_slope = max((nh - y_f for nh in neighbor_heights if nh > y_f), default=slope)
        else:
            local_slope = slope

        # 急勾配や反り勾配で段差が 2 以上開く箇所はフルブロックの垂直スカートで塞ぐ
        lower_neighbors = [
            y_int_map[(nx, nz)]
            for nx, nz in ((x - 1, z), (x + 1, z), (x, z - 1), (x, z + 1))
            if (nx, nz) in y_int_map and y_int_map[(nx, nz)] < y_int
        ]
        if lower_neighbors:
            min_lower = min(lower_neighbors)
            for fill_y in range(min_lower + 1, y_int):
                cells.append((Vec3(x, fill_y, z), materials.full))

        # 切妻の妻壁（指定時のみ）
        if materials.gable_wall is not None and (x, z) in gable_end_coords:
            for fill_y in range(0, y_int):
                cells.append((Vec3(x, fill_y, z), materials.gable_wall))

        explicit_kind: RoofProfileKind | None = (
            profile[min(step_idx, len(profile) - 1)] if profile else None
        )
        block = _select_block(
            materials,
            uphill=uphill,
            frac=frac,
            local_slope=local_slope,
            explicit_kind=explicit_kind,
        )
        cells.append((Vec3(x, y_int, z), block))

    return cells
