"""2D地形場から局所密度と必須空間の接続計画を評価する。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np

from mcblueprint.config import load_schema, validate_schema
from mcblueprint.errors import BlueprintError
from mcblueprint.model import AABB, Vec3
from mcblueprint.operations.base import derive_seed
from mcblueprint.terrain_field import TerrainField, _digest, sample_noise
from mcblueprint.volume import BlockVolume, RegionVolume


@dataclass(frozen=True)
class CaveNode:
    """中心と半径が整数の楕円体。隣接節点は内部を重ねて接続する。"""

    id: str
    center: Vec3
    radius: Vec3

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "center": self.center.to_list(), "radius": self.radius.to_list()}


@dataclass(frozen=True)
class CaveTunnel:
    """主空洞から山腹斜面へ貫通する減算トンネルの線分定義。"""

    start: tuple[float, float, float]
    end: tuple[float, float, float]
    radius_w: float
    radius_h: float


@dataclass(frozen=True)
class NaturalArch:
    """放物線背骨曲線とテーパー楕円断面による自然石アーチ定義。"""

    start: tuple[float, float, float]
    end: tuple[float, float, float]
    bow: tuple[float, float]
    rise: float
    base_radius_w: float
    base_radius_h: float
    taper_ratio: float
    bbox: AABB


@dataclass(frozen=True)
class DensityTile:
    """領域内だけの(y,z,x)配列。cavityは主空洞、openingはアーチの必須開口。"""

    density: np.ndarray
    cavity: np.ndarray
    support: np.ndarray
    opening: np.ndarray


def _ellipsoid(x, y, z, node, margin=0):
    c, r = node.center, node.radius
    return ((x - c.x) / (r.x + margin)) ** 2 + ((y - c.y) / (r.y + margin)) ** 2 + (
        (z - c.z) / (r.z + margin)) ** 2 <= 1


@dataclass(frozen=True)
class TerrainDensity:
    """3D配列を保持しない地形計画。fieldはH04の場をそのまま共有する。

    sampleは世界座標の閉区間を局所評価する。呼出し側が領域の寿命・大きさを管理する。
    to_dict/from_dictは形状・接続グラフと2D場をJSONへ保存・復元する。
    """

    field: TerrainField
    overhangs: bool
    arches: bool
    main_cave: bool
    entrances: int
    nodes: tuple[CaveNode, ...]
    edges: tuple[tuple[str, str], ...]
    arch: AABB | None
    chambers: tuple[CaveNode, ...]
    natural_features: bool = False
    natural_arch: NaturalArch | None = None
    cave_tunnels: tuple[CaveTunnel, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = {"formatVersion": 2, "field": self.field.to_dict(),
                "overhangs": self.overhangs, "arches": self.arches,
                "mainCave": self.main_cave, "entrances": self.entrances,
                "chambers": [n.to_dict() for n in self.chambers],
                "caveGraph": {"nodes": [n.to_dict() for n in self.nodes],
                              "edges": [list(edge) for edge in self.edges]},
                "arch": None if self.arch is None else {
                    "from": self.arch.min.to_list(), "to": self.arch.max.to_list()}}
        return {**data, "sha256": _digest(data)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TerrainDensity:
        """破損・未知版・形状不一致はBlueprintError。旧計画の移行は行わない。"""
        try:
            if data["formatVersion"] != 2:
                raise BlueprintError("密度計画の版が不一致です。再生成してください")
            field = TerrainField.from_dict(data["field"])
            validate_schema({"terrain": field.settings}, load_schema("config.schema.json"))
            if (field.heights.shape != (field.bounds.size.z, field.bounds.size.x)
                    or not field.bounds.min.y < field.band_top <= field.bounds.max.y
                    or np.any(field.heights < field.bounds.min.y)
                    or np.any(field.heights > field.band_top)
                    or not field.bounds.min.y <= field.water_level <= field.band_top):
                raise BlueprintError("密度計画の2D場と範囲が不一致です。再生成してください")
            plan = plan_density(field, overhangs=data["overhangs"], arches=data["arches"],
                                main_cave=data["mainCave"], entrances=data["entrances"],
                                chambers=tuple(CaveNode(n["id"], Vec3.from_seq(n["center"]),
                                                        Vec3.from_seq(n["radius"]))
                                               for n in data["chambers"]))
            if plan.to_dict() != data:
                raise BlueprintError("密度計画のhashまたは形状が不一致です。再生成してください")
            return plan
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise BlueprintError("密度計画が不正です。再生成してください") from exc

    @property
    def water_level(self) -> int | None:
        """主空洞の既定水位はなし。明示水位は地上と同じ世界座標。"""
        if self.main_cave and self.field.settings["water_level"] is None:
            return None
        return self.field.water_level

    def sample(self, region: AABB) -> DensityTile:
        """世界座標で局所密度を返す。計画外の照会はBlueprintError。"""
        field = self.field
        if not field.bounds.contains(region.min) or not field.bounds.contains(region.max):
            raise BlueprintError("密度サンプルが計画範囲外です")
        y, z, x = np.meshgrid(
            np.arange(region.min.y, region.max.y + 1, dtype=np.float64),
            np.arange(region.min.z, region.max.z + 1, dtype=np.float64),
            np.arange(region.min.x, region.max.x + 1, dtype=np.float64), indexing="ij")
        height = field.sample(region)[None, :, :]
        density = height - y + np.zeros_like(x)
        band = field.band_top - field.bounds.min.y
        noise = field.settings["noise"]
        coords = np.array([x.ravel(), y.ravel(), z.ravel()])
        options = {"wavelength": max(2, noise["scale"] *
                                    (2 - 1.5 * field.settings["roughness"])),
                   "octaves": noise["octaves"], "persistence": noise["persistence"]}
        if self.overhangs and field.settings["amplitude"]:
            displacement = sample_noise(coords, derive_seed(field.seed, "site.density", field.kind),
                                        **options).reshape(x.shape)
            density += displacement * band * 0.12 * field.settings["amplitude"]
        cavity = np.zeros(x.shape, dtype=bool)
        support = np.zeros(x.shape, dtype=bool)
        opening = np.zeros(x.shape, dtype=bool)
        amount = field.settings["caves"]

        if self.natural_features:
            if self.nodes or self.cave_tunnels:
                cave_noise = sample_noise(
                    coords,
                    derive_seed(field.seed, "site.natural_cave", field.kind),
                    wavelength=12.0,
                    octaves=3,
                    persistence=0.5,
                ).reshape(x.shape)
                above_floor = y > field.bounds.min.y + 1
                for node in self.nodes:
                    c, r = node.center, node.radius
                    d_main = np.sqrt(
                        ((x - c.x) / max(1.0, float(r.x))) ** 2
                        + ((y - c.y) / max(1.0, float(r.y))) ** 2
                        + ((z - c.z) / max(1.0, float(r.z))) ** 2
                    )
                    cavity |= above_floor & ((d_main + 0.24 * cave_noise) <= 1.0)
                for tun in self.cave_tunnels:
                    sx, sy, sz = tun.start
                    ex, ey, ez = tun.end
                    dx, dy, dz = ex - sx, ey - sy, ez - sz
                    len2 = max(1e-6, dx * dx + dy * dy + dz * dz)
                    t = np.clip(((x - sx) * dx + (y - sy) * dy + (z - sz) * dz) / len2, 0.0, 1.0)
                    px, py, pz = sx + dx * t, sy + dy * t, sz + dz * t
                    d_tun = np.sqrt(
                        ((x - px) ** 2 + (z - pz) ** 2) / (tun.radius_w ** 2)
                        + ((y - py) / tun.radius_h) ** 2
                    )
                    cavity |= above_floor & ((d_tun + 0.22 * cave_noise) <= 1.0)

            if amount:
                branches = sample_noise(coords, derive_seed(field.seed, "site.caves", field.kind),
                                        **options).reshape(x.shape)
                cut = ((abs(branches) < amount * 0.14) & (y < height - 3)
                       & (y > field.bounds.min.y + 2))
                density[cut] = -1

            if self.natural_arch is not None:
                arch = self.natural_arch
                a, b = arch.bbox.min, arch.bbox.max
                if not (region.max.x < a.x or region.min.x > b.x
                        or region.max.y < a.y or region.min.y > b.y
                        or region.max.z < a.z or region.min.z > b.z):
                    inside_bbox = (
                        (x >= a.x) & (x <= b.x)
                        & (y >= a.y) & (y <= b.y)
                        & (z >= a.z) & (z <= b.z)
                    )
                    arch_noise = sample_noise(
                        coords,
                        derive_seed(field.seed, "site.natural_arch", field.kind),
                        wavelength=11.0,
                        octaves=3,
                        persistence=0.5,
                    ).reshape(x.shape)
                    sx, sy, sz = arch.start
                    ex, ey, ez = arch.end
                    dx, dz = ex - sx, ez - sz
                    span_len = math.hypot(dx, dz)
                    len2 = max(1e-6, dx * dx + dz * dz)
                    t_raw = ((x - sx) * dx + (z - sz) * dz) / len2
                    t = np.clip(t_raw, 0.0, 1.0)
                    parab = 4.0 * t * (1.0 - t)
                    cx_t = sx + dx * t + arch.bow[0] * parab
                    cz_t = sz + dz * t + arch.bow[1] * parab
                    cy_t = sy + (ey - sy) * t + arch.rise * parab
                    taper = 1.0 - (1.0 - arch.taper_ratio) * parab
                    rw = arch.base_radius_w * taper
                    rh = arch.base_radius_h * taper
                    horiz_dist = np.sqrt((x - cx_t) ** 2 + (z - cz_t) ** 2)
                    end_pad = (
                        np.maximum(0.0, np.maximum(-t_raw, t_raw - 1.0))
                        * span_len / max(1.0, arch.base_radius_w)
                    )
                    d_arch = np.sqrt(
                        (horiz_dist / rw) ** 2
                        + ((y - cy_t) / rh) ** 2
                        + end_pad * end_pad
                    )
                    arch_body = inside_bbox & ((d_arch + 0.24 * arch_noise) <= 1.0)
                    # 両端の根元は地中へ接地脚を下ろし、浮きを防ぐ。
                    near_ends = (t_raw >= -0.06) & (t_raw <= 1.06) & ((t <= 0.18) | (t >= 0.82))
                    pier_width = (horiz_dist / (rw * 1.05) + 0.20 * arch_noise) <= 1.0
                    arch_piers = inside_bbox & near_ends & pier_width & (y <= cy_t) & (
                        y >= np.minimum(sy, ey) - 3.0
                    )
                    arch_solid = (arch_body | arch_piers) & ~cavity
                    # アーチ曲線下の空間を減算して貫通開口を保証する。
                    under_span = (t >= 0.18) & (t <= 0.82)
                    opening = (
                        inside_bbox
                        & under_span
                        & (horiz_dist <= rw * 1.15)
                        & (y < cy_t - rh * 0.70)
                        & (y > max(float(field.bounds.min.y), min(sy, ey) - 2.0))
                        & ~arch_solid
                        & ~cavity
                    )
                    arch_support = arch_solid & ~opening
                    support |= arch_support
                    density[opening] = -1
                    density[arch_support] = np.maximum(density[arch_support], 1)

            density[cavity] = -1
            support &= ~cavity
            density[y == field.bounds.min.y] = 1
            return DensityTile(density, cavity, support, opening)

        for node in self.nodes:
            # 主空洞の壁・床・天井も形状として確保する。
            shell = _ellipsoid(x, y, z, node, 2)
            density[shell] = np.maximum(density[shell], 1)
            support |= shell
            cavity |= _ellipsoid(x, y, z, node)
        if amount:
            branches = sample_noise(coords, derive_seed(field.seed, "site.caves", field.kind),
                                    **options).reshape(x.shape)
            cut = ((abs(branches) < amount * 0.14) & (y < height - 3)
                   & (y > field.bounds.min.y + 2))
            density[cut] = -1
        support &= ~cavity
        density[support] = np.maximum(density[support], 1)
        if self.arch is not None:
            a, b = self.arch.min, self.arch.max
            inside = ((x >= a.x) & (x <= b.x) & (z >= a.z) & (z <= b.z)
                      & (y >= a.y) & (y <= b.y))
            width = max(1, (b.x - a.x) // 5)
            opening = (inside & (y > a.y)) & (
                ((x - (a.x + b.x) / 2) / ((b.x - a.x) / 2 - width)) ** 2
                + ((y - a.y) / (b.y - a.y - 2)) ** 2 < 1
            )
            arch_support = inside & ~opening
            support = (support | arch_support) & ~opening
            density[opening] = -1
            density[arch_support] = 1
        density[cavity] = -1
        support &= ~cavity
        density[y == field.bounds.min.y] = 1
        return DensityTile(density, cavity, support, opening)


def _plan_natural_cave(
    field: TerrainField, entrances: int
) -> tuple[list[CaveNode], list[tuple[str, str]], list[CaveTunnel]]:
    """山体高標高部直下の主空洞と、低地側山腹斜面へ貫通する減算トンネルを計画する。"""
    bounds = field.bounds
    heights = field.heights
    depth, width = heights.shape
    mx = min(7, max(2, width // 5))
    mz = min(7, max(2, depth // 5))
    inner = heights[mz:depth - mz, mx:width - mx]
    iz_rel, ix_rel = np.unravel_index(int(np.argmax(inner)), inner.shape)
    ix_peak, iz_peak = int(ix_rel) + mx, int(iz_rel) + mz
    cx, cz = bounds.min.x + ix_peak, bounds.min.z + iz_peak

    # 山頂周辺の平均標高から、天井岩盤を確実に残せる主空洞高さを決定する。
    z0, z1 = max(0, iz_peak - 3), min(depth, iz_peak + 4)
    x0, x1 = max(0, ix_peak - 3), min(width, ix_peak + 4)
    local_h = float(np.mean(heights[z0:z1, x0:x1]))

    rx = max(3, min(5, width // 10))
    rz = max(3, min(5, depth // 10))
    ry = max(2, min(4, int((local_h - bounds.min.y) // 5)))

    explicit_water = field.settings["water_level"] is not None
    water_floor = (field.water_level + 1) if explicit_water else (bounds.min.y + 3)
    cy_min = max(bounds.min.y + ry + 2, min(water_floor, int(local_h) - ry - 2))
    cy_max = max(cy_min, int(local_h) - ry - 4)
    cy = (cy_min + cy_max) // 2

    main_node = CaveNode("cave#0", Vec3(cx, cy, cz), Vec3(rx, ry, rz))
    nodes: list[CaveNode] = [main_node]
    edges: list[tuple[str, str]] = []
    tunnels: list[CaveTunnel] = []

    # 16方位へ探索し、山腹斜面に自然に抜ける貫通点を候補化する。
    candidates: list[tuple[float, float, float, float, float]] = []
    max_dist = min(width, depth) * 0.52
    for idx in range(16):
        angle = idx * (math.tau / 16.0)
        ux, uz = math.cos(angle), math.sin(angle)
        hit_dist: float | None = None
        hit_h: float = float(cy)
        for step in range(max(rx, rz) + 2, int(max_dist) + 1):
            tx = cx + ux * step
            tz = cz + uz * step
            ix, iz = int(round(tx)) - bounds.min.x, int(round(tz)) - bounds.min.z
            if not (2 <= ix < width - 2 and 2 <= iz < depth - 2):
                break
            h_here = float(heights[iz, ix])
            if h_here <= cy + 1.0:
                hit_dist = float(step)
                hit_h = h_here
                break
        if hit_dist is None:
            continue
        # 水没しない山腹斜面で、主空洞から適度な距離にある出口を高スコアとする。
        water_penalty = 0.0 if (not explicit_water or hit_h >= field.water_level - 0.5) else 25.0
        ideal_dist = min(width, depth) * 0.28
        score = abs(hit_dist - ideal_dist) + water_penalty
        ex = max(bounds.min.x + 2.0, min(bounds.max.x - 2.0, cx + ux * (hit_dist + 2.5)))
        ez = max(bounds.min.z + 2.0, min(bounds.max.z - 2.0, cz + uz * (hit_dist + 2.5)))
        ey = float(max(bounds.min.y + 3, min(bounds.max.y - 3, round(max(cy, hit_h)))))
        candidates.append((score, angle, ex, ey, ez))

    candidates.sort(key=lambda item: item[0])
    chosen_angles: list[float] = []
    rw = max(2.0, min(3.0, rx * 0.65))
    rh = max(2.2, min(3.2, ry * 0.85))
    for _, angle, ex, ey, ez in candidates:
        if len(tunnels) >= entrances:
            break
        if any(abs(math.atan2(math.sin(angle - a), math.cos(angle - a))) < math.radians(65)
               for a in chosen_angles):
            continue
        chosen_angles.append(angle)
        tunnels.append(CaveTunnel((float(cx), float(cy), float(cz)), (ex, ey, ez), rw, rh))

    # 候補が不足した場合でも、bounds端へ突き抜けない短い斜坑で補完する。
    fallback_idx = 0
    while len(tunnels) < entrances:
        angle = fallback_idx * (math.tau / max(1, entrances)) + 0.4
        fallback_idx += 1
        dist = max(4.0, min(width, depth) * 0.24)
        ex = max(bounds.min.x + 2.0, min(bounds.max.x - 2.0, cx + math.cos(angle) * dist))
        ez = max(bounds.min.z + 2.0, min(bounds.max.z - 2.0, cz + math.sin(angle) * dist))
        ix, iz = int(round(ex)) - bounds.min.x, int(round(ez)) - bounds.min.z
        ey = float(min(bounds.max.y - 2, max(cy, int(heights[iz, ix]))))
        tunnels.append(CaveTunnel((float(cx), float(cy), float(cz)), (ex, ey, ez), rw, rh))

    return nodes, edges, tunnels


def _point_near_cave(
    x: float,
    z: float,
    nodes: list[CaveNode],
    tunnels: list[CaveTunnel],
    min_clearance: float,
) -> bool:
    for node in nodes:
        limit = max(node.radius.x, node.radius.z) + min_clearance
        if math.hypot(x - node.center.x, z - node.center.z) < limit:
            return True
    for tun in tunnels:
        sx, _, sz = tun.start
        ex, _, ez = tun.end
        dx, dz = ex - sx, ez - sz
        len2 = max(1e-6, dx * dx + dz * dz)
        t = max(0.0, min(1.0, ((x - sx) * dx + (z - sz) * dz) / len2))
        px, pz = sx + dx * t, sz + dz * t
        if math.hypot(x - px, z - pz) < tun.radius_w + min_clearance:
            return True
    return False


def _plan_natural_arch(
    field: TerrainField,
    nodes: list[CaveNode],
    tunnels: list[CaveTunnel],
) -> NaturalArch:
    """山腹／支尾根に接続する放物線＋テーパー楕円断面の自然石アーチを計画する。"""
    bounds = field.bounds
    heights = field.heights
    depth, width = heights.shape
    min_dim = min(width, depth)
    span = max(10.0, min(18.0, min_dim * 0.34))
    margin = max(4, min(6, min_dim // 8))
    water_y = float(field.water_level)

    # 山腹・谷・湖岸を跨ぐ最良のスパンを探索する。
    cx_center = (bounds.min.x + bounds.max.x) * 0.5
    cz_center = (bounds.min.z + bounds.max.z) * 0.5
    iz_peak, ix_peak = np.unravel_index(int(np.argmax(heights)), heights.shape)
    peak_x, peak_z = float(bounds.min.x + ix_peak), float(bounds.min.z + iz_peak)

    best_score = -1e9
    best_pair: tuple[tuple[float, float, float], tuple[float, float, float], float] | None = None

    ring_r = min_dim * 0.27
    for idx in range(16):
        theta = idx * (math.tau / 16.0)
        mx = cx_center + ring_r * math.cos(theta)
        mz = cz_center + ring_r * math.sin(theta)
        for tangent_offset in (0.0, math.pi * 0.25, -math.pi * 0.25):
            ang = theta + math.pi * 0.5 + tangent_offset
            ux, uz = math.cos(ang), math.sin(ang)
            x0, z0 = mx - ux * span * 0.5, mz - uz * span * 0.5
            x1, z1 = mx + ux * span * 0.5, mz + uz * span * 0.5
            if not (bounds.min.x + margin <= x0 <= bounds.max.x - margin
                    and bounds.min.z + margin <= z0 <= bounds.max.z - margin
                    and bounds.min.x + margin <= x1 <= bounds.max.x - margin
                    and bounds.min.z + margin <= z1 <= bounds.max.z - margin):
                continue
            if (_point_near_cave(mx, mz, nodes, tunnels, 4.5)
                    or _point_near_cave(x0, z0, nodes, tunnels, 3.0)
                    or _point_near_cave(x1, z1, nodes, tunnels, 3.0)):
                continue
            h0 = float(heights[int(round(z0)) - bounds.min.z, int(round(x0)) - bounds.min.x])
            h1 = float(heights[int(round(z1)) - bounds.min.z, int(round(x1)) - bounds.min.x])
            hm = float(heights[int(round(mz)) - bounds.min.z, int(round(mx)) - bounds.min.x])
            # 片端以上が陸地で、中央が低地・谷・湖の入江になっている開放的な場所を好む。
            land_bonus = (2.0 if h0 >= water_y else -1.5) + (2.0 if h1 >= water_y else -1.5)
            valley_bonus = max(0.0, 0.5 * (h0 + h1) - hm) * 1.8
            low_mid_bonus = 3.0 if hm <= water_y + 2.0 else 0.0
            level_penalty = abs(h0 - h1) * 0.5
            peak_dist = math.hypot(mx - peak_x, mz - peak_z)
            peak_bonus = -abs(peak_dist - min_dim * 0.34) * 0.3
            score = land_bonus + valley_bonus + low_mid_bonus + peak_bonus - level_penalty
            if score > best_score:
                best_score = score
                best_pair = ((x0, h0, z0), (x1, h1, z1), ang)

    if best_pair is None:
        # 狭い地形でも確実に収まるフォールバック配置
        x0 = float(bounds.min.x + margin)
        x1 = float(bounds.max.x - margin)
        mz = float(bounds.min.z + margin + 1)
        h0 = float(heights[int(round(mz)) - bounds.min.z, int(round(x0)) - bounds.min.x])
        h1 = float(heights[int(round(mz)) - bounds.min.z, int(round(x1)) - bounds.min.x])
        best_pair = ((x0, h0, mz), (x1, h1, mz), 0.0)

    (x0, h0, z0), (x1, h1, z1), ang = best_pair
    y0 = float(max(bounds.min.y + 2.0, min(bounds.max.y - 8.0, h0 - 0.5)))
    y1 = float(max(bounds.min.y + 2.0, min(bounds.max.y - 8.0, h1 - 0.5)))
    actual_span = math.hypot(x1 - x0, z1 - z0)
    max_rise = max(4.5, float(bounds.max.y - 3) - max(y0, y1))
    rise = min(max_rise, max(5.0, min(9.5, actual_span * 0.44)))

    # 水平方向へわずかに湾曲させ、人工的な直線感を消す。
    bow_amp = actual_span * 0.08
    bx, bz = -math.sin(ang) * bow_amp, math.cos(ang) * bow_amp

    base_rw = max(2.2, min(2.9, actual_span * 0.17))
    base_rh = max(2.0, min(2.6, actual_span * 0.15))
    taper_ratio = 0.54

    pad_xz = int(math.ceil(base_rw + abs(bow_amp) + 2.0))
    pad_y = int(math.ceil(base_rh + 2.0))
    min_x = max(bounds.min.x, int(math.floor(min(x0, x1))) - pad_xz)
    max_x = min(bounds.max.x, int(math.ceil(max(x0, x1))) + pad_xz)
    min_z = max(bounds.min.z, int(math.floor(min(z0, z1))) - pad_xz)
    max_z = min(bounds.max.z, int(math.ceil(max(z0, z1))) + pad_xz)
    min_y = max(bounds.min.y, int(math.floor(min(y0, y1))) - 3)
    max_y = min(bounds.max.y, int(math.ceil(max(y0, y1) + rise)) + pad_y)
    bbox = AABB(Vec3(min_x, min_y, min_z), Vec3(max_x, max_y, max_z))

    return NaturalArch(
        start=(x0, y0, z0),
        end=(x1, y1, z1),
        bow=(bx, bz),
        rise=rise,
        base_radius_w=base_rw,
        base_radius_h=base_rh,
        taper_ratio=taper_ratio,
        bbox=bbox,
    )


def plan_density(field: TerrainField, *, overhangs: bool = True, arches: bool = False,
                 main_cave: bool = False, entrances: int = 1,
                 chambers: tuple[CaveNode, ...] = (),
                 natural_features: bool = False) -> TerrainDensity:
    """必須空洞・アーチを計画する。収まらない寸法や入口数はエラー。

    主空洞は中央の楕円体と入口までの楕円体列で保証し、caves=0でも維持する。
    入口は西・東・北・南の順で最大4個。枝洞ノイズは接続保証の対象外。
    chambersは内部用の楕円体列で、先頭を中央空洞とする。中心高を揃え、殻厚2を
    bounds内に確保し、各補助空洞を中央空洞と共通の内部セルで接続する。
    空列は従来形状。保存形式は密度計画のみv2で、入力列もhashに含める。
    """
    if any(type(v) is not bool for v in (overhangs, arches, main_cave)):
        raise BlueprintError("密度形状の指定は真偽値が必要です")
    if type(entrances) is not int or not 1 <= entrances <= 4:
        raise BlueprintError("主空洞の入口数は1〜4が必要です")
    bounds = field.bounds
    chambers = tuple(chambers)
    if chambers and not main_cave:
        raise BlueprintError("chambersには主空洞の指定が必要です")
    band = field.band_top - bounds.min.y
    if (main_cave or arches) and (min(bounds.size.x, bounds.size.z) < 15 or band < 16):
        raise BlueprintError("必須空洞・アーチにはXZ各15以上・地形帯16以上が必要です")
    if natural_features and not chambers:
        nodes, edges, tunnels = _plan_natural_cave(field, entrances) if main_cave else ([], [], [])
        nat_arch = _plan_natural_arch(field, nodes, tunnels) if arches else None
        return TerrainDensity(
            field,
            overhangs,
            arches,
            main_cave,
            entrances,
            tuple(nodes),
            tuple(edges),
            nat_arch.bbox if nat_arch is not None else None,
            chambers,
            natural_features=True,
            natural_arch=nat_arch,
            cave_tunnels=tuple(tunnels),
        )
    nodes, edges = [], []
    cx, cz = (bounds.min.x + bounds.max.x) // 2, (bounds.min.z + bounds.max.z) // 2
    if main_cave:
        radius = Vec3(max(3, bounds.size.x // 4), max(3, band // 5),
                      max(3, bounds.size.z // 4))
        center = Vec3(cx, bounds.min.y + radius.y + 3, cz)
        if chambers:
            ids = set()
            for node in chambers:
                if (type(node.id) is not str or not node.id or node.id in ids
                        or node.id.startswith("cave.entrance#")
                        or any(type(v) is not int for v in (*node.center, *node.radius))
                        or min(node.radius) <= 0
                        or node.center.y != chambers[0].center.y
                        or not bounds.contains(node.center - node.radius - Vec3(2, 2, 2))
                        or not bounds.contains(node.center + node.radius + Vec3(2, 2, 2))):
                    raise BlueprintError("chambersのID・中心高・半径・殻厚2が不正です")
                ids.add(node.id)
                if node is not chambers[0]:
                    first = chambers[0]
                    x, z = np.meshgrid(
                        np.arange(max(first.center.x - first.radius.x,
                                      node.center.x - node.radius.x),
                                  min(first.center.x + first.radius.x,
                                      node.center.x + node.radius.x) + 1),
                        np.arange(max(first.center.z - first.radius.z,
                                      node.center.z - node.radius.z),
                                  min(first.center.z + first.radius.z,
                                      node.center.z + node.radius.z) + 1))
                    if not np.any(_ellipsoid(x, first.center.y + 1, z, first) &
                                  _ellipsoid(x, first.center.y + 1, z, node)):
                        raise BlueprintError("chambersの補助空洞が中央空洞に接続していません")
                    edges.append((first.id, node.id))
            nodes.extend(chambers)
            center, radius = chambers[0].center, chambers[0].radius
            cx, cz = center.x, center.z
        else:
            nodes.append(CaveNode("cave#0", center, radius))
        ends = [Vec3(bounds.min.x, center.y, cz), Vec3(bounds.max.x, center.y, cz),
                Vec3(cx, center.y, bounds.min.z), Vec3(cx, center.y, bounds.max.z)]
        r = max(2, min(radius.y, radius.x, radius.z) // 2)
        for entrance, end in enumerate(ends[:entrances]):
            distance = max(abs(end.x - cx), abs(end.z - cz))
            steps = math.ceil(distance / r)
            previous = nodes[0].id
            for step in range(1, steps + 1):
                p = Vec3(round(cx + (end.x - cx) * step / steps), center.y,
                         round(cz + (end.z - cz) * step / steps))
                node = CaveNode(f"cave.entrance#{entrance}.{step}", p, Vec3(r, r, r))
                nodes.append(node)
                edges.append((previous, node.id))
                previous = node.id
    arch = _plan_arch(bounds, band, cz, nodes) if arches else None
    return TerrainDensity(field, overhangs, arches, main_cave, entrances,
                          tuple(nodes), tuple(edges), arch, chambers)


def _arch_interferes_with_cave(arch: AABB, nodes: list[CaveNode] | tuple[CaveNode, ...],
                               cover: int = 2) -> bool:
    """アーチ領域が主空洞ノード群の岩盤被り厚(cover)と交差するかを判定する。"""
    margin = Vec3(cover, cover, cover)
    for node in nodes:
        node_min = node.center - node.radius - margin
        node_max = node.center + node.radius + margin
        min_x, max_x = max(arch.min.x, node_min.x), min(arch.max.x, node_max.x)
        min_y, max_y = max(arch.min.y, node_min.y), min(arch.max.y, node_max.y)
        min_z, max_z = max(arch.min.z, node_min.z), min(arch.max.z, node_max.z)
        if min_x > max_x or min_y > max_y or min_z > max_z:
            continue
        gy, gz, gx = np.meshgrid(
            np.arange(min_y, max_y + 1, dtype=np.float64),
            np.arange(min_z, max_z + 1, dtype=np.float64),
            np.arange(min_x, max_x + 1, dtype=np.float64), indexing="ij")
        if np.any(_ellipsoid(gx, gy, gz, node, cover)):
            return True
    return False


def _plan_arch(bounds: AABB, band: int, cz: int, nodes: list[CaveNode]) -> AABB:
    """アーチの配置領域を決定する。主空洞あり時は空間非干渉な位置を探索する。"""
    ax0 = bounds.min.x + bounds.size.x // 5
    ax1 = bounds.max.x - bounds.size.x // 5
    arch_height = max(8, band // 2)
    if not nodes:
        return AABB(Vec3(ax0, bounds.min.y, cz - 2),
                    Vec3(ax1, bounds.min.y + arch_height, cz + 2))
    z_starts = sorted(range(bounds.min.z, bounds.max.z - 3),
                      key=lambda z0: (abs(z0 - (cz - 2)), z0))
    for z0 in z_starts:
        candidate = AABB(Vec3(ax0, bounds.min.y, z0),
                         Vec3(ax1, bounds.min.y + arch_height, z0 + 4))
        if not _arch_interferes_with_cave(candidate, nodes):
            return candidate
    cave_shell_top = max(n.center.y + n.radius.y + 2 for n in nodes)
    ay0 = cave_shell_top + 1
    ay1 = min(bounds.max.y, ay0 + arch_height)
    if ay1 - ay0 >= 8:
        candidate = AABB(Vec3(ax0, ay0, cz - 2), Vec3(ax1, ay1, cz + 2))
        if not _arch_interferes_with_cave(candidate, nodes):
            return candidate
    raise BlueprintError("主空洞とアーチが空間干渉するため共存できません")


def check_density_region(plan: TerrainDensity, volume: BlockVolume | RegionVolume,
                         region: AABB) -> list[str]:
    """完成coreの必須空洞・アーチ開口・支持部を照合する。欠落を種類ごとに返す。

    空洞の水は明示水位以下だけ許す。建物予約や落下ブロック検査とは独立した検査。
    volumeは世界座標のgetを持つ完成領域で、region内の全セルを参照できること。
    """
    failures = set()
    for y in range(region.min.y, region.max.y + 1, 16):
        for z in range(region.min.z, region.max.z + 1, 32):
            for x in range(region.min.x, region.max.x + 1, 32):
                box = AABB(Vec3(x, y, z), Vec3(min(x + 31, region.max.x),
                                             min(y + 15, region.max.y),
                                             min(z + 31, region.max.z)))
                tile = plan.sample(box)
                for cavity, kind, mask in ((True, "主空洞が閉塞しています", tile.cavity),
                                           (True, "アーチの開口が閉塞しています", tile.opening),
                                           (False, "地形支持部が欠落しています", tile.support)):
                    if kind in failures:
                        continue
                    for iy, iz, ix in np.argwhere(mask):
                        p = box.min + Vec3(int(ix), int(iy), int(iz))
                        state = volume.get(p)
                        allowed = {"minecraft:air", "minecraft:cave_air", "minecraft:void_air"}
                        if plan.water_level is not None and p.y <= plan.water_level:
                            allowed.add("minecraft:water")
                        if (state is None or (state.id not in allowed if cavity
                                              else state.id != "minecraft:stone")):
                            failures.add(kind)
                            break
    return sorted(failures)
