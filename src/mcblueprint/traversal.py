"""明示した足元セル間を、限定した歩行・直進階段モデルで検査する。"""

from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Literal

from mcblueprint import blockdata
from mcblueprint.errors import BlueprintError
from mcblueprint.model.block import BlockState
from mcblueprint.model.vec import AABB, Vec3
from mcblueprint.operations.building import BuildingLayout
from mcblueprint.volume import BlockVolume

WOODS = (
    "oak", "spruce", "birch", "jungle", "acacia", "dark_oak", "mangrove", "cherry",
    "bamboo", "pale_oak", "crimson", "warped", "poplar",
)
FULL_BLOCKS = frozenset({
    "stone", "cobblestone", "mossy_cobblestone", "stone_bricks", "mossy_stone_bricks",
    "cracked_stone_bricks", "chiseled_stone_bricks", "bricks", "dirt", "grass_block",
    "glass", "deepslate", "cobbled_deepslate", "deepslate_bricks", "polished_andesite",
    "andesite", "granite", "diorite", "sandstone", "smooth_sandstone", "quartz_block",
    "smooth_quartz", "iron_block", "gold_block", "diamond_block", "emerald_block",
    *(f"{wood}_planks" for wood in WOODS),
})
DOORS = frozenset({
    *(f"{wood}_door" for wood in WOODS),
    *(f"{wax}{age}copper_door" for wax in ("", "waxed_")
      for age in ("", "exposed_", "weathered_", "oxidized_")),
})
DIRECTIONS = (("north", Vec3(0, 0, -1)), ("east", Vec3(1, 0, 0)),
              ("south", Vec3(0, 0, 1)), ("west", Vec3(-1, 0, 0)))
DIRECTIONS_XYZ = (("north", 0, -1), ("east", 1, 0), ("south", 0, 1), ("west", -1, 0))
OPPOSITE = {"north": "south", "south": "north", "east": "west", "west": "east"}
UP = Vec3(0, 1, 0)


@dataclass(frozen=True, slots=True)
class TraversalIssue:
    position: Vec3
    reason: str
    block: str | None

    def to_dict(self) -> dict:
        return {"position": self.position.to_list(), "reason": self.reason, "block": self.block}


@dataclass(frozen=True, slots=True)
class TraversalResult:
    """reachable はこの限定モデルの到達性であり、実機全動作の保証ではない。

    path は各床・階段上端の足元セル列。blocked / unsupported では空。
    issues は階段の進行を妨げる原因を優先し、終了点に近い順で返す。
    探索境界の報告であり、最短修復箇所とは限らない。
    """

    start: Vec3
    end: Vec3
    status: Literal["reachable", "blocked", "unsupported"]
    path: tuple[Vec3, ...]
    issues: tuple[TraversalIssue, ...]

    def to_dict(self) -> dict:
        return {"start": self.start.to_list(), "end": self.end.to_list(), "status": self.status,
                "path": [p.to_list() for p in self.path],
                "issues": [issue.to_dict() for issue in self.issues]}


class _Walker:
    def __init__(self, volume: BlockVolume, minecraft_version: str, max_nodes: int | None = None):
        self.volume = volume
        self.max_nodes = max_nodes
        self.blocks = blockdata.load_block_data(minecraft_version)
        bounds = volume.bounds()
        self.bounds = AABB(bounds.min + UP, bounds.max + UP) if bounds is not None else None
        if bounds is not None:
            self._min_x, self._min_y, self._min_z = bounds.min.x, bounds.min.y + 1, bounds.min.z
            self._max_x, self._max_y, self._max_z = bounds.max.x, bounds.max.y + 1, bounds.max.z
        else:
            self._min_x = self._min_y = self._min_z = 0
            self._max_x = self._max_y = self._max_z = -1
        self.kinds: dict[BlockState | None, str] = {}
        self.stands: OrderedDict[tuple[int, int, int], bool] = OrderedDict()
        self.cache_limit = 4096 if max_nodes is None else min(16384, max_nodes // 8)
        self.facings: dict[BlockState, str | None] = {}
        self._door_props: dict[
            BlockState, tuple[str | None, str | None, str | None, str | None]
        ] = {}

        if hasattr(volume, "get_index_xyz") and hasattr(volume, "spool"):
            self._has_spool_index = True
            self._get_index_xyz = volume.get_index_xyz
            self._get_xyz = volume.get_xyz
            palette = volume.spool.palette
            self._palette_states = palette
            self._palette_kinds = [self.kind(state) for state in palette]
            self._palette_facings: list[str | None] = [
                self._state_facing(state) if kind == "stairs" else None
                for state, kind in zip(palette, self._palette_kinds, strict=True)
            ]
        else:
            self._has_spool_index = False
            self._get_xyz = (
                volume.get_xyz
                if hasattr(volume, "get_xyz")
                else (lambda x, y, z: volume.get(Vec3(x, y, z)))
            )

    def _state_facing(self, state: BlockState | None) -> str | None:
        if state is None:
            return None
        if state not in self.facings:
            self.facings[state] = self.blocks.complete(state).get("facing")
        return self.facings[state]

    def _get_door_props(
        self, state: BlockState
    ) -> tuple[str | None, str | None, str | None, str | None]:
        props = self._door_props.get(state)
        if props is None:
            complete = self.blocks.complete(state)
            props = (
                complete.get("half"),
                complete.get("facing"),
                complete.get("hinge"),
                complete.get("open"),
            )
            self._door_props[state] = props
        return props

    def kind(self, state: BlockState | None) -> str:
        if state in self.kinds:
            return self.kinds[state]
        if state is None:
            kind = "air"
        elif self.blocks.check_state(state) is not None or not state.id.startswith("minecraft:"):
            kind = "unsupported"
        else:
            name = state.id.removeprefix("minecraft:")
            complete = self.blocks.complete(state)
            if name in ("air", "cave_air", "void_air"):
                kind = "air"
            elif name in FULL_BLOCKS or (
                name.endswith("_slab") and complete.get("type") == "double"
            ):
                kind = "full"
            elif name.endswith("_stairs") and all(
                complete.get(key) == value
                for key, value in (("half", "bottom"), ("shape", "straight"),
                                   ("waterlogged", "false"))
            ):
                kind = "stairs"
            elif name in DOORS:
                kind = "door"
            else:
                kind = "unsupported"
        self.kinds[state] = kind
        return kind

    def _kind_xyz(self, x: int, y: int, z: int) -> str:
        if self._has_spool_index:
            return self._palette_kinds[self._get_index_xyz(x, y, z)]
        return self.kind(self._get_xyz(x, y, z))

    def _stairs_facing_xyz(self, x: int, y: int, z: int) -> str | None:
        if self._has_spool_index:
            return self._palette_facings[self._get_index_xyz(x, y, z)]
        state = self._get_xyz(x, y, z)
        if self.kind(state) != "stairs":
            return None
        return self._state_facing(state)

    def _door_ok_xyz(self, x: int, y: int, z: int, state: BlockState) -> bool:
        half, facing, hinge, opened = self._get_door_props(state)
        other_y = y + 1 if half == "lower" else y - 1
        other = self._get_xyz(x, other_y, z)
        if other is None or other.id != state.id:
            return False
        o_half, o_facing, o_hinge, o_opened = self._get_door_props(other)
        return (
            o_half != half
            and o_facing == facing
            and o_hinge == hinge
            and o_opened == opened
        )

    def _clear_xyz(self, x: int, y: int, z: int) -> bool:
        if self._has_spool_index:
            idx = self._get_index_xyz(x, y, z)
            kind = self._palette_kinds[idx]
            if kind == "air":
                return True
            if kind == "door":
                state = self._palette_states[idx]
                assert state is not None
                return self._door_ok_xyz(x, y, z, state)
            return False
        state = self._get_xyz(x, y, z)
        kind = self.kind(state)
        if kind == "air":
            return True
        if kind == "door":
            assert state is not None
            return self._door_ok_xyz(x, y, z, state)
        return False

    def _can_stand_xyz(self, feet: tuple[int, int, int]) -> bool:
        cached = self.stands.get(feet)
        if cached is not None:
            self.stands.move_to_end(feet)
            return cached
        x, y, z = feet
        if (
            self.bounds is None
            or not (
                self._min_x <= x <= self._max_x
                and self._min_y <= y <= self._max_y
                and self._min_z <= z <= self._max_z
            )
        ):
            ok = False
        else:
            below_kind = self._kind_xyz(x, y - 1, z)
            ok = (
                below_kind in ("full", "stairs")
                and self._clear_xyz(x, y, z)
                and self._clear_xyz(x, y + 1, z)
            )
        if self.cache_limit:
            if len(self.stands) >= self.cache_limit:
                self.stands.popitem(last=False)
            self.stands[feet] = ok
        return ok

    def _issue_xyz(self, x: int, y: int, z: int, reason: str) -> TraversalIssue:
        state = self._get_xyz(x, y, z)
        return TraversalIssue(Vec3(x, y, z), reason, state.to_string() if state else None)

    def _clearance_issue_xyz(self, x: int, y: int, z: int) -> TraversalIssue | None:
        state = self._get_xyz(x, y, z)
        kind = self.kind(state)
        if kind == "door":
            assert state is not None
            if not self._door_ok_xyz(x, y, z, state):
                return self._issue_xyz(x, y, z, "unsupported_door_pair")
            return None
        if kind == "unsupported":
            return self._issue_xyz(x, y, z, "unsupported_shape")
        if kind != "air":
            return self._issue_xyz(x, y, z, "body_or_head_blocked")
        return None

    def _stand_issue_xyz(self, x: int, y: int, z: int) -> TraversalIssue | None:
        if (
            self.bounds is None
            or not (
                self._min_x <= x <= self._max_x
                and self._min_y <= y <= self._max_y
                and self._min_z <= z <= self._max_z
            )
        ):
            return self._issue_xyz(x, y, z, "outside_search_bounds")
        issue = self._clearance_issue_xyz(x, y, z)
        if issue is not None:
            return issue
        issue = self._clearance_issue_xyz(x, y + 1, z)
        if issue is not None:
            return issue
        kind = self._kind_xyz(x, y - 1, z)
        if kind == "unsupported" or kind == "door":
            return self._issue_xyz(x, y - 1, z, "unsupported_support")
        if kind not in ("full", "stairs"):
            return self._issue_xyz(x, y - 1, z, "missing_floor")
        return None

    def route(self, start: Vec3, end: Vec3) -> TraversalResult:
        for feet in (start, end):
            issue = self._stand_issue_xyz(feet.x, feet.y, feet.z)
            if issue:
                status = "unsupported" if issue.reason.startswith("unsupported") else "blocked"
                return TraversalResult(start, end, status, (), (issue,))
        start_xyz = (start.x, start.y, start.z)
        end_xyz = (end.x, end.y, end.z)
        queue = deque([start_xyz])
        previous: dict[tuple[int, int, int], tuple[int, int, int] | None] = {start_xyz: None}
        max_nodes = self.max_nodes
        while queue:
            if max_nodes is not None and len(previous) > max_nodes:
                raise BlueprintError("traversalの探索状態が limits.max_memory_mb に収まりません")
            current = queue.popleft()
            if current == end_xyz:
                path = []
                point: tuple[int, int, int] | None = end_xyz
                while point is not None:
                    path.append(Vec3(*point))
                    point = previous[point]
                return TraversalResult(start, end, "reachable", tuple(reversed(path)), ())
            cx, cy, cz = current
            source_direction = self._stairs_facing_xyz(cx, cy - 1, cz)
            for direction, dx, dz in DIRECTIONS_XYZ:
                opp = OPPOSITE[direction]
                if source_direction is not None and source_direction not in (direction, opp):
                    continue
                nx, nz = cx + dx, cz + dz
                for dy in (0, 1, -1):
                    if dy == -1 and source_direction != opp:
                        continue
                    ny = cy + dy
                    target = (nx, ny, nz)
                    if target in previous:
                        continue
                    if dy == 1:
                        if self._stairs_facing_xyz(nx, ny - 1, nz) != direction:
                            continue
                    else:
                        target_direction = self._stairs_facing_xyz(nx, ny - 1, nz)
                        if (
                            target_direction is not None
                            and target_direction not in (direction, opp)
                        ):
                            continue
                    if not self._can_stand_xyz(target):
                        continue
                    if dy:
                        lower_x, lower_y, lower_z = current if dy > 0 else target
                        if not self._clear_xyz(lower_x, lower_y + 2, lower_z):
                            continue
                    previous[target] = current
                    queue.append(target)

        # 未到達時のみ訪問済み集合の境界近傍から診断を構築する
        issues: set[TraversalIssue] = set()
        stairs_issues: set[TraversalIssue] = set()
        seen: set[tuple[int, int, int]] = {start_xyz}
        for current in previous:
            if max_nodes is not None and (
                len(previous) + len(issues) + len(stairs_issues) > max_nodes
            ):
                raise BlueprintError("traversalの探索状態が limits.max_memory_mb に収まりません")
            cx, cy, cz = current
            source_direction = self._stairs_facing_xyz(cx, cy - 1, cz)
            for direction, dx, dz in DIRECTIONS_XYZ:
                opp = OPPOSITE[direction]
                nx, nz = cx + dx, cz + dz
                for dy in (0, 1, -1):
                    ny = cy + dy
                    target = (nx, ny, nz)
                    if target in seen:
                        continue
                    if target in previous and previous[target] == current:
                        seen.add(target)
                        continue
                    issue = self._stand_issue_xyz(nx, ny, nz)
                    if issue is not None:
                        issues.add(issue)
                        if self._kind_xyz(nx, ny - 1, nz) == "stairs":
                            stairs_issues.add(issue)
                        continue
                    target_direction = self._stairs_facing_xyz(nx, ny - 1, nz)
                    if (
                        (dy == 1 and target_direction != direction)
                        or (dy == -1 and source_direction != opp)
                        or (
                            source_direction is not None
                            and source_direction not in (direction, opp)
                        )
                        or (
                            target_direction is not None
                            and target_direction not in (direction, opp)
                        )
                    ):
                        issue = self._issue_xyz(nx, ny - 1, nz, "stairs_direction_or_step")
                        issues.add(issue)
                        if source_direction is not None or target_direction is not None:
                            stairs_issues.add(issue)
                        continue
                    if dy:
                        lower_x, lower_y, lower_z = current if dy > 0 else target
                        issue = self._clearance_issue_xyz(lower_x, lower_y + 2, lower_z)
                        if issue is not None:
                            issues.add(issue)
                            stairs_issues.add(issue)
                            continue
                    seen.add(target)

        ordered = tuple(sorted(issues, key=lambda issue: (
            issue not in stairs_issues,
            sum(abs(a - b) for a, b in zip(issue.position, end, strict=True)),
            tuple(issue.position), issue.reason,
        )))
        status = (
            "unsupported" if any(i.reason.startswith("unsupported") for i in ordered) else "blocked"
        )
        return TraversalResult(start, end, status, (), ordered)


def check_route(
    volume: BlockVolume, start: Vec3, end: Vec3, minecraft_version: str,
    *, max_nodes: int | None = None,
) -> TraversalResult:
    """立位の足元セル間の歩行と直進階段を検査する。volume は変更しない。

    通常の木・銅ドアは開閉可能とみなす。未知形状・半slab等は通行可能と推測しない。
    足場なし・頭上2セルの障害・階段方向の不一致はblocked。未知形状が探索境界に
    残り既知経路が見つからなければunsupported。未対応版はBlueprintError。
    max_nodes指定時は探索・境界状態の件数を制限し、超過はBlueprintError。
    """
    return _Walker(volume, minecraft_version, max_nodes=max_nodes).route(start, end)


def check_building(
    volume: BlockVolume, layout: BuildingLayout, minecraft_version: str,
) -> tuple[TraversalResult, ...]:
    """入口→一階到着点→次階到着点の順で検査する。layoutはvolumeと同じ座標系。

    外側のネスト変換がある場合は、呼出し元が変換済みlayoutを渡す。
    """
    points = (layout.entrance, *layout.arrivals)
    return tuple(check_routes(volume, zip(points, points[1:], strict=False), minecraft_version))


def check_routes(
    volume: BlockVolume, pairs: Iterable[tuple[Vec3, Vec3]], minecraft_version: str,
    *, max_nodes: int | None = None,
) -> Iterator[TraversalResult]:
    """不変のvolumeに対する複数経路を入力順に遅延検査する。

    check_routeと同じ判定・経路・診断順を保ち、立位判定を上限付きで再利用する。
    反復中はvolumeを変更しない。max_nodesは各経路の探索状態上限であり、
    キャッシュはその1/8件（最大16384件）まで。上限超過はBlueprintError。
    """
    walker = _Walker(volume, minecraft_version, max_nodes=max_nodes)
    for start, end in pairs:
        yield walker.route(start, end)
