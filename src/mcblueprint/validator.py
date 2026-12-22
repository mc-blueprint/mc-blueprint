"""Blueprint validation: JSON Schema first, then semantic checks (docs/ARCHITECTURE.md §8)."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError as SchemaError

from mcblueprint import blockdata, components
from mcblueprint.errors import BlueprintError, ValidationError
from mcblueprint.loader import load_blueprint_dict
from mcblueprint.model.block import BlockState
from mcblueprint.model.blueprint import Blueprint
from mcblueprint.model.vec import Vec3
from mcblueprint.operations.base import MAX_DEPTH
from mcblueprint.schema import load_component_schema, load_schema
from mcblueprint.volume import MAX_VOLUME

DEFAULT_MAX_DIMENSION = 1024

PLACEMENT_TYPES = frozenset(
    {
        "set",
        "fill",
        "box",
        "wall",
        "floor",
        "line",
        "circle",
        "cylinder",
        "sphere",
        "replace",
        "stairs",
        "spiral_stairs",
        "roof",
        "pillar",
        "arch",
        "gate",
        "path",
    }
)
NESTED_TYPES = frozenset({"mirror", "repeat", "translate", "rotate"})
SAME_Y_TYPES = frozenset({"wall", "floor", "roof", "garden", "landform"})
# optional single-block keys of high-level operations, validated like ``block``
# (``a.b`` reaches into a nested object such as ``doorway.arch``)
EXTRA_BLOCK_KEYS: dict[str, tuple[str, ...]] = {
    "building": ("wall", "floor", "roof", "stairs", "window", "door"),
    "join_buildings": ("wall",),
    "building_junction": ("wall", "floor", "frame", "stairs", "roof"),
    "stairs": ("base",),
    "spiral_stairs": ("column",),
    "roof": ("gable", "ridgeBlock"),
    "pillar": ("base", "cap"),
    "doorway": ("door",),
    "window": ("block",),
    "arch": ("trim", "fill"),
    "tower": ("windows.block", "door.block"),
    "bridge": ("stairs", "railing"),
    "gate": ("door", "portcullis.block"),
    "garden": ("crop", "fence", "gate.block", "lanterns.block"),
    "path": ("edge", "stairs", "lights.block"),
}
# keys holding a block string or a ``{"block"}`` / ``{"palette"}`` object (``arch``
# objects also carry ``trim``); ``a.b`` reaches into a nested object
SPEC_KEYS: dict[str, tuple[str, ...]] = {
    "doorway": ("arch",),
    "window": ("arch",),
    "room": ("wall", "floor", "ceiling", "corners"),
    "tower": ("wall", "floor", "stairs.block", "battlement.block", "windows.arch", "door.arch"),
    "bridge": ("deck", "piers.block"),
    "garden": ("ground", "plants"),
    "landform": ("surface", "subsurface"),
    "gate": (
        "arch",
        "battlement.block",
        "towers.wall",
        "towers.floor",
        "towers.stairs.block",
        "towers.battlement.block",
        "towers.windows.arch",
        "towers.door.arch",
    ),
}
# ``room`` openings: lists of objects with their own block keys and ``arch``
ROOM_OPENING_KEYS = {"doors": ("door",), "windows": ("block",)}


def validate(
    data: Mapping[str, Any], *, max_dimension: int = DEFAULT_MAX_DIMENSION,
    base_dir: Path | None = None,
) -> list[ValidationError]:
    """検証結果を返す。base_dirは地形sourceの相対パス基準（既定cwd）。"""
    return validate_and_load(data, max_dimension=max_dimension, base_dir=base_dir)[1]


def validate_and_load(
    data: Mapping[str, Any], *, max_dimension: int = DEFAULT_MAX_DIMENSION,
    base_dir: Path | None = None, terrain_snapshot=None,
) -> tuple[Blueprint | None, list[ValidationError]]:
    """全段階を検証し、成功時は検証に使った同じモデルと空のエラー列を返す。

    失敗時のモデルはNone。base_dirは地形sourceの相対パス基準（既定cwd）。
    地形は一度だけ読み取り、生成時まで不変snapshotとして保持する。
    terrain_snapshotはSiteで読取済みの地形を引き継ぐ内部パイプライン用。
    """
    errors = validate_schema(data)
    if errors:
        return None, errors
    errors = _validate_semantics(data)
    if errors:
        return None, errors
    try:
        blueprint = load_blueprint_dict(data, base_dir=base_dir, terrain_snapshot=terrain_snapshot)
    except BlueprintError as exc:
        return None, [ValidationError("", f"{exc}.")]
    errors = _validate_bounds(blueprint, max_dimension)
    return (None if errors else blueprint), errors


def validate_schema(data: Any, *, component: bool = False) -> list[ValidationError]:
    bundle = _schema_bundle(component)
    errors = [_convert_schema_error(err, data) for err in bundle.top_validator.iter_errors(data)]
    if isinstance(data, Mapping):
        ops = data.get("operations")
        if isinstance(ops, list):
            _validate_operations_list(ops, ("operations",), data, bundle, errors)
    return _dedupe(sorted(errors, key=lambda e: e.path))


def format_errors(errors: Sequence[ValidationError]) -> str:
    if not errors:
        return "Blueprint is valid."
    blocks = [err.format() for err in errors]
    noun = "error" if len(errors) == 1 else "errors"
    return "\n\n".join(blocks) + f"\n\n{len(errors)} {noun} found."


# --- schema -----------------------------------------------------------------

_STOP_REFS = frozenset({"#/$defs/operation", "#/$defs/operations"})
_FAST_SUPPORTED_KEYWORDS = frozenset(
    {
        "type",
        "const",
        "enum",
        "pattern",
        "minLength",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "multipleOf",
        "minItems",
        "maxItems",
        "items",
        "uniqueItems",
        "contains",
        "properties",
        "required",
        "additionalProperties",
        "propertyNames",
        "allOf",
        "oneOf",
        "anyOf",
        "not",
        "if",
        "then",
        "else",
        "default",
        "description",
        "title",
        "$comment",
    }
)


@dataclass(frozen=True, slots=True)
class _SchemaBundle:
    top_validator: Draft202012Validator
    fallback_operation: Draft202012Validator
    op_validators: dict[str, Draft202012Validator]
    op_fast_checks: dict[str, Callable[[Any], bool] | None]
    junction_building_validator: Draft202012Validator | None
    junction_building_fast: Callable[[Any], bool] | None


def _resolve_pointer(root: Mapping[str, Any], ref: str) -> Any:
    node: Any = root
    for part in ref.removeprefix("#/").split("/"):
        node = node[part]
    return node


def _replace_dynamic_block_ref(node: Any) -> Any:
    if isinstance(node, dict):
        if node == {"$dynamicRef": "#block"}:
            return {"$ref": "#/$defs/block"}
        return {
            k: _replace_dynamic_block_ref(v)
            for k, v in node.items()
            if k != "$dynamicAnchor"
        }
    if isinstance(node, list):
        return [_replace_dynamic_block_ref(item) for item in node]
    return node


def _inline_schema(
    node: Any,
    root: Mapping[str, Any],
    *,
    stop_refs: frozenset[str] = _STOP_REFS,
    seen: frozenset[str] = frozenset(),
) -> Any:
    if isinstance(node, dict):
        if node == {"$dynamicRef": "#block"}:
            return _inline_schema(
                _resolve_pointer(root, "#/$defs/block"),
                root,
                stop_refs=stop_refs,
                seen=seen | {"#/$defs/block"},
            )
        ref = node.get("$ref")
        if (
            isinstance(ref, str)
            and ref.startswith("#/")
            and ref not in stop_refs
            and ref not in seen
        ):
            target = _inline_schema(
                _resolve_pointer(root, ref),
                root,
                stop_refs=stop_refs,
                seen=seen | {ref},
            )
            if len(node) == 1:
                return target
            merged = dict(target) if isinstance(target, dict) else {}
            for k, v in node.items():
                if k not in ("$ref", "$dynamicAnchor"):
                    merged[k] = _inline_schema(v, root, stop_refs=stop_refs, seen=seen)
            return merged
        return {
            k: _inline_schema(v, root, stop_refs=stop_refs, seen=seen)
            for k, v in node.items()
            if k != "$dynamicAnchor"
        }
    if isinstance(node, list):
        return [_inline_schema(item, root, stop_refs=stop_refs, seen=seen) for item in node]
    return node


def _is_json_int(value: Any) -> bool:
    return type(value) is int or (type(value) is float and value.is_integer())


def _is_json_number(value: Any) -> bool:
    return type(value) is int or type(value) is float


def _json_equal(a: Any, b: Any) -> bool:
    if type(a) is bool or type(b) is bool:
        return type(a) is type(b) and a == b
    return a == b


def _compile_fast_check(schema: Any) -> Callable[[Any], bool] | None:
    """展開済みサブスキーマから厳密等価な軽量プリチェッカーを導出する。"""
    if not isinstance(schema, dict):
        return None
    if not set(schema).issubset(_FAST_SUPPORTED_KEYWORDS):
        return None

    # 最頻出パターン: 3整数座標 [x, y, z]
    if (
        schema.get("type") == "array"
        and schema.get("minItems") == 3
        and schema.get("maxItems") == 3
        and schema.get("items") == {"type": "integer"}
        and set(schema) <= {"type", "minItems", "maxItems", "items", "default", "description"}
    ):
        def _check_pos(v: Any) -> bool:
            return (
                type(v) is list
                and len(v) == 3
                and _is_json_int(v[0])
                and _is_json_int(v[1])
                and _is_json_int(v[2])
            )

        return _check_pos

    # 最頻出パターン: 文字列 + pattern（block / paletteName 等）
    if (
        schema.get("type") == "string"
        and "pattern" in schema
        and set(schema) <= {"type", "pattern", "default", "description"}
    ):
        regex_search = re.compile(schema["pattern"]).search

        def _check_pattern_str(v: Any) -> bool:
            return type(v) is str and regex_search(v) is not None

        return _check_pattern_str

    checks: list[Callable[[Any], bool]] = []

    if "type" in schema:
        expected_type = schema["type"]
        types = (expected_type,) if isinstance(expected_type, str) else tuple(expected_type)
        type_fns: list[Callable[[Any], bool]] = []
        for t in types:
            if t == "object":
                type_fns.append(lambda v: type(v) is dict)
            elif t == "array":
                type_fns.append(lambda v: type(v) is list)
            elif t == "string":
                type_fns.append(lambda v: type(v) is str)
            elif t == "integer":
                type_fns.append(_is_json_int)
            elif t == "number":
                type_fns.append(_is_json_number)
            elif t == "boolean":
                type_fns.append(lambda v: type(v) is bool)
            elif t == "null":
                type_fns.append(lambda v: v is None)
            else:
                return None
        if len(type_fns) == 1:
            checks.append(type_fns[0])
        else:
            fns_tuple = tuple(type_fns)
            checks.append(lambda v, _fns=fns_tuple: any(fn(v) for fn in _fns))

    if "const" in schema:
        const_val = schema["const"]
        checks.append(lambda v, _c=const_val: _json_equal(v, _c))

    if "enum" in schema:
        enum_vals = tuple(schema["enum"])
        if all(type(x) is str for x in enum_vals):
            str_set = frozenset(enum_vals)
            checks.append(lambda v, _s=str_set: type(v) is str and v in _s)
        elif all(type(x) is int for x in enum_vals):
            int_set = frozenset(enum_vals)
            checks.append(lambda v, _s=int_set: _is_json_int(v) and v in _s)
        else:
            checks.append(lambda v, _e=enum_vals: any(_json_equal(v, item) for item in _e))

    if "pattern" in schema:
        regex_search = re.compile(schema["pattern"]).search
        checks.append(lambda v, _s=regex_search: type(v) is not str or _s(v) is not None)

    if "minLength" in schema:
        min_len = schema["minLength"]
        checks.append(lambda v, _m=min_len: type(v) is not str or len(v) >= _m)

    if "minimum" in schema:
        minimum = schema["minimum"]
        checks.append(lambda v, _m=minimum: not _is_json_number(v) or v >= _m)

    if "maximum" in schema:
        maximum = schema["maximum"]
        checks.append(lambda v, _m=maximum: not _is_json_number(v) or v <= _m)

    if "exclusiveMinimum" in schema:
        ex_min = schema["exclusiveMinimum"]
        checks.append(lambda v, _m=ex_min: not _is_json_number(v) or v > _m)

    if "multipleOf" in schema:
        mult = schema["multipleOf"]
        if type(mult) is int and mult > 0:
            checks.append(
                lambda v, _m=mult: not _is_json_number(v) or (_is_json_int(v) and int(v) % _m == 0)
            )
        elif mult == 0.5:
            checks.append(
                lambda v: not _is_json_number(v) or float(v * 2).is_integer()
            )
        else:
            return None

    if "minItems" in schema:
        min_items = schema["minItems"]
        checks.append(lambda v, _m=min_items: type(v) is not list or len(v) >= _m)

    if "maxItems" in schema:
        max_items = schema["maxItems"]
        checks.append(lambda v, _m=max_items: type(v) is not list or len(v) <= _m)

    if "items" in schema:
        item_check = _compile_fast_check(schema["items"])
        if item_check is None:
            return None
        checks.append(
            lambda v, _c=item_check: type(v) is not list or all(_c(item) for item in v)
        )

    if schema.get("uniqueItems"):
        return None

    if "contains" in schema:
        contains_check = _compile_fast_check(schema["contains"])
        if contains_check is None:
            return None
        checks.append(
            lambda v, _c=contains_check: type(v) is not list or any(_c(item) for item in v)
        )

    if "required" in schema:
        req = tuple(schema["required"])
        checks.append(lambda v, _r=req: type(v) is not dict or all(k in v for k in _r))

    if "propertyNames" in schema:
        pn_check = _compile_fast_check(schema["propertyNames"])
        if pn_check is None:
            return None
        checks.append(
            lambda v, _c=pn_check: type(v) is not dict or all(_c(k) for k in v)
        )

    if "properties" in schema or "additionalProperties" in schema:
        props = schema.get("properties", {})
        prop_checks: dict[str, Callable[[Any], bool]] = {}
        for k, sub in props.items():
            compiled = _compile_fast_check(sub)
            if compiled is None:
                return None
            prop_checks[k] = compiled
        add_props = schema.get("additionalProperties", True)
        if add_props is False:
            def _check_props_closed(
                v: Any, _pc: dict[str, Callable[[Any], bool]] = prop_checks
            ) -> bool:
                if type(v) is not dict:
                    return True
                for k, val in v.items():
                    chk = _pc.get(k)
                    if chk is None or not chk(val):
                        return False
                return True

            checks.append(_check_props_closed)
        elif add_props is True:
            if prop_checks:
                def _check_props_open(
                    v: Any, _pc: dict[str, Callable[[Any], bool]] = prop_checks
                ) -> bool:
                    if type(v) is not dict:
                        return True
                    for k, val in v.items():
                        chk = _pc.get(k)
                        if chk is not None and not chk(val):
                            return False
                    return True

                checks.append(_check_props_open)
        else:
            add_check = _compile_fast_check(add_props)
            if add_check is None:
                return None

            def _check_props_schema(
                v: Any,
                _pc: dict[str, Callable[[Any], bool]] = prop_checks,
                _ac: Callable[[Any], bool] = add_check,
            ) -> bool:
                if type(v) is not dict:
                    return True
                for k, val in v.items():
                    chk = _pc.get(k)
                    if not (chk(val) if chk is not None else _ac(val)):
                        return False
                return True

            checks.append(_check_props_schema)

    if "allOf" in schema:
        sub_checks = []
        for sub in schema["allOf"]:
            compiled = _compile_fast_check(sub)
            if compiled is None:
                return None
            sub_checks.append(compiled)
        checks.extend(sub_checks)

    if "oneOf" in schema:
        one_checks = []
        for sub in schema["oneOf"]:
            compiled = _compile_fast_check(sub)
            if compiled is None:
                return None
            one_checks.append(compiled)
        one_tuple = tuple(one_checks)
        checks.append(lambda v, _cs=one_tuple: sum(1 for c in _cs if c(v)) == 1)

    if "anyOf" in schema:
        any_checks = []
        for sub in schema["anyOf"]:
            compiled = _compile_fast_check(sub)
            if compiled is None:
                return None
            any_checks.append(compiled)
        any_tuple = tuple(any_checks)
        checks.append(lambda v, _cs=any_tuple: any(c(v) for c in _cs))

    if "not" in schema:
        not_check = _compile_fast_check(schema["not"])
        if not_check is None:
            return None
        checks.append(lambda v, _c=not_check: not _c(v))

    if "if" in schema:
        if_check = _compile_fast_check(schema["if"])
        if if_check is None:
            return None
        then_check = _compile_fast_check(schema["then"]) if "then" in schema else None
        else_check = _compile_fast_check(schema["else"]) if "else" in schema else None
        if ("then" in schema and then_check is None) or ("else" in schema and else_check is None):
            return None

        def _check_if(
            v: Any,
            _ic: Callable[[Any], bool] = if_check,
            _tc: Callable[[Any], bool] | None = then_check,
            _ec: Callable[[Any], bool] | None = else_check,
        ) -> bool:
            if _ic(v):
                return True if _tc is None else _tc(v)
            return True if _ec is None else _ec(v)

        checks.append(_check_if)

    if not checks:
        return lambda _v: True
    if len(checks) == 1:
        return checks[0]
    checks_tuple = tuple(checks)
    return lambda v, _cs=checks_tuple: all(c(v) for c in _cs)


@cache
def _schema_bundle(component: bool) -> _SchemaBundle:
    raw = load_component_schema() if component else load_schema()

    top_schema = {k: v for k, v in raw.items() if k != "$defs"}
    top_props = dict(top_schema["properties"])
    top_props["operations"] = {"type": "array", "minItems": 1}
    top_schema["properties"] = top_props
    top_inlined = _inline_schema(top_schema, raw)
    top_validator = Draft202012Validator(top_inlined)

    fallback_defs = _replace_dynamic_block_ref(raw["$defs"])
    fallback_schema = {
        "$schema": raw.get("$schema", "https://json-schema.org/draft/2020-12/schema"),
        "$defs": fallback_defs,
        **fallback_defs["operation"],
    }
    fallback_operation = Draft202012Validator(fallback_schema)

    op_validators: dict[str, Draft202012Validator] = {}
    op_fast_checks: dict[str, Callable[[Any], bool] | None] = {}
    junction_building_validator: Draft202012Validator | None = None
    junction_building_fast: Callable[[Any], bool] | None = None
    for op_type, op_def in raw["$defs"]["ops"].items():
        inlined = _inline_schema(op_def, raw)
        if op_type in NESTED_TYPES:
            props = dict(inlined["properties"])
            props["operations"] = {"type": "array", "minItems": 1}
            inlined = {**inlined, "properties": props}
        elif op_type == "building_junction":
            props = dict(inlined["properties"])
            buildings_schema = dict(props["buildings"])
            items_all_of = [
                sub
                for sub in buildings_schema["items"].get("allOf", ())
                if sub != {"$ref": "#/$defs/operation"}
            ]
            if items_all_of:
                extra_schema = (
                    items_all_of[0] if len(items_all_of) == 1 else {"allOf": items_all_of}
                )
                junction_building_validator = Draft202012Validator(extra_schema)
                junction_building_fast = _compile_fast_check(extra_schema)
            buildings_schema.pop("items", None)
            props["buildings"] = buildings_schema
            inlined = {**inlined, "properties": props}
        op_validators[op_type] = Draft202012Validator(inlined)
        op_fast_checks[op_type] = _compile_fast_check(inlined)

    return _SchemaBundle(
        top_validator,
        fallback_operation,
        op_validators,
        op_fast_checks,
        junction_building_validator,
        junction_building_fast,
    )


def _validate_operations_list(
    ops: list[Any],
    prefix: tuple[str | int, ...],
    root_data: Any,
    bundle: _SchemaBundle,
    errors: list[ValidationError],
    *,
    extra_validator: Draft202012Validator | None = None,
    extra_fast: Callable[[Any], bool] | None = None,
) -> None:
    op_validators = bundle.op_validators
    op_fast_checks = bundle.op_fast_checks
    fallback = bundle.fallback_operation
    for idx, op in enumerate(ops):
        op_prefix = (*prefix, idx)
        if type(op) is dict:
            op_type = op.get("type")
            if isinstance(op_type, str) and op_type in op_validators:
                fast = op_fast_checks[op_type]
                if fast is None or not fast(op):
                    for err in op_validators[op_type].iter_errors(op):
                        errors.append(_convert_schema_error(err, root_data, op_prefix))
                if op_type in NESTED_TYPES:
                    children = op.get("operations")
                    if isinstance(children, list):
                        _validate_operations_list(
                            children, (*op_prefix, "operations"), root_data, bundle, errors
                        )
                elif op_type == "building_junction":
                    children = op.get("buildings")
                    if isinstance(children, list):
                        _validate_operations_list(
                            children,
                            (*op_prefix, "buildings"),
                            root_data,
                            bundle,
                            errors,
                            extra_validator=bundle.junction_building_validator,
                            extra_fast=bundle.junction_building_fast,
                        )
            else:
                for err in fallback.iter_errors(op):
                    errors.append(_convert_schema_error(err, root_data, op_prefix))
        else:
            for err in fallback.iter_errors(op):
                errors.append(_convert_schema_error(err, root_data, op_prefix))
        if extra_validator is not None and (extra_fast is None or not extra_fast(op)):
            for err in extra_validator.iter_errors(op):
                errors.append(_convert_schema_error(err, root_data, op_prefix))


def _convert_schema_error(
    err: SchemaError, data: Any, prefix: tuple[str | int, ...] = ()
) -> ValidationError:
    full_path = [*prefix, *err.absolute_path]
    path = _format_path(full_path)
    op_type = _op_type_for_path(data, full_path)
    value = err.instance if isinstance(err.instance, str | int | float | bool) else None
    return ValidationError(path, _schema_message(err, full_path), op_type, value, "schema")


def _schema_message(err: SchemaError, full_path: Sequence[str | int] | None = None) -> str:
    parts = err.absolute_path if full_path is None else full_path
    key = parts[-1] if parts else None
    name = f"'{key}'" if isinstance(key, str) else "value"
    v = err.validator_value
    match err.validator:
        case "required":
            missing = [k for k in v if k not in err.instance]
            return f"Missing required {_plural('property', missing)}: {', '.join(missing)}."
        case "additionalProperties":
            extra = sorted(set(err.instance) - set(err.schema.get("properties", {})))
            return f"Unknown {_plural('property', extra)}: {', '.join(extra)}."
        case "minimum":
            return f"{name} must be >= {v}."
        case "maximum":
            return f"{name} must be <= {v}."
        case "exclusiveMinimum":
            return f"{name} must be > {v}."
        case "const":
            return f"{name} must be {v!r}."
        case "enum":
            return f"{name} must be one of: {', '.join(repr(x) for x in v)}."
        case "type":
            return f"{name} must be of type {v}."
        case "pattern":
            return f"{name} does not match the required format."
        case "minItems":
            return f"{name} must contain at least {v} item{'s' if v != 1 else ''}."
        case "maxItems":
            return f"{name} must contain at most {v} item{'s' if v != 1 else ''}."
        case "minLength":
            return f"{name} must not be empty."
        case "multipleOf":
            return f"{name} must be a multiple of {v}."
        case _:
            return err.message.rstrip(".") + "."


def _plural(word: str, items: Sequence[Any]) -> str:
    return word if len(items) == 1 else word[:-1] + "ies"


def _format_path(parts: Iterable[str | int]) -> str:
    out = ""
    for part in parts:
        out += f"[{part}]" if isinstance(part, int) else (f".{part}" if out else part)
    return out


def _op_type_for_path(data: Any, parts: list[str | int]) -> str | None:
    """The ``type`` of the innermost operation that contains ``parts``."""
    node = data
    op_type = None
    for i, part in enumerate(parts):
        try:
            node = node[part]
        except (KeyError, IndexError, TypeError):
            break
        if (
            isinstance(part, int)
            and i > 0
            and parts[i - 1] == "operations"
            and isinstance(node, dict)
        ):
            t = node.get("type")
            if isinstance(t, str):
                op_type = t
    return op_type


def _dedupe(errors: list[ValidationError]) -> list[ValidationError]:
    seen: set[tuple[str, str]] = set()
    unique = []
    for err in errors:
        key = (err.path, err.message)
        if key not in seen:
            seen.add(key)
            unique.append(err)
    return unique


# --- semantics ----------------------------------------------------------------


def _validate_semantics(data: Mapping[str, Any]) -> list[ValidationError]:
    errors: list[ValidationError] = []
    version = data["minecraftVersion"]
    if not blockdata.is_supported(version):
        supported = ", ".join(blockdata.supported_versions())
        errors.append(
            ValidationError(
                "minecraftVersion",
                f"Unsupported Minecraft version. Supported versions: {supported}. "
                "Use --minecraft-version to check against one of them.",
                None,
                version,
            )
        )
        return errors
    blocks = blockdata.load_block_data(version)

    palettes = data.get("palettes", {})
    for name, entries in palettes.items():
        for index, entry in enumerate(entries):
            _check_block(entry["block"], f"palettes.{name}[{index}].block", None, blocks, errors)

    _walk_operations(data["operations"], "operations", 1, palettes, blocks, errors)
    return errors


def _walk_operations(
    ops: Sequence[Mapping[str, Any]],
    path: str,
    depth: int,
    palettes: Mapping[str, Any],
    blocks: blockdata.BlockData,
    errors: list[ValidationError],
) -> None:
    for index, op in enumerate(ops):
        op_path = f"{path}[{index}]"
        op_type = op["type"]
        if op_type == "terrain_density" and op["minecraftVersion"] != blocks.version:
            errors.append(ValidationError(
                f"{op_path}.minecraftVersion",
                "地形OperationとBlueprintの版が不一致です。", op_type,
            ))
        if op_type in PLACEMENT_TYPES:
            has_block, has_palette = "block" in op, "palette" in op
            if has_block == has_palette:
                errors.append(
                    ValidationError(
                        op_path, "Exactly one of 'block' or 'palette' must be given.", op_type
                    )
                )
            if has_block:
                _check_block(op["block"], f"{op_path}.block", op_type, blocks, errors)
            if has_palette and op["palette"] not in palettes:
                errors.append(
                    ValidationError(
                        f"{op_path}.palette", "Unknown palette name.", op_type, op["palette"]
                    )
                )
        for key in EXTRA_BLOCK_KEYS.get(op_type, ()):
            value = _nested_get(op, key)
            if value is not None:
                _check_block(value, f"{op_path}.{key}", op_type, blocks, errors)
        for key in SPEC_KEYS.get(op_type, ()):
            _check_spec(_nested_get(op, key), f"{op_path}.{key}", op_type, palettes, blocks, errors)
        if op_type in ("join_buildings", "building_junction"):
            if op_type == "building_junction" and depth + 1 > MAX_DEPTH:
                errors.append(ValidationError(op_path, "接合のネストが深すぎます。", op_type))
            else:
                _walk_operations(
                    op["buildings"], f"{op_path}.buildings",
                    depth + int(op_type == "building_junction"), palettes, blocks, errors,
                )
        if op_type == "room":
            _check_room(op, op_path, palettes, blocks, errors)
        if op_type == "replace":
            patterns = op["match"] if isinstance(op["match"], list) else [op["match"]]
            for index, pattern in enumerate(patterns):
                suffix = f"[{index}]" if isinstance(op["match"], list) else ""
                _check_block(pattern, f"{op_path}.match{suffix}", op_type, blocks, errors)
        if op_type in SAME_Y_TYPES and op["from"][1] != op["to"][1]:
            errors.append(
                ValidationError(
                    op_path,
                    "'from' and 'to' must have the same y coordinate.",
                    op_type,
                    f"from.y={op['from'][1]}, to.y={op['to'][1]}",
                )
            )
        if op_type == "component":
            _walk_component(op, op_path, depth, palettes, blocks, errors)
        if op_type in NESTED_TYPES:
            if depth + 1 > MAX_DEPTH:
                errors.append(
                    ValidationError(
                        f"{op_path}.operations",
                        f"Operations are nested deeper than {MAX_DEPTH} levels.",
                        op_type,
                    )
                )
            else:
                _walk_operations(
                    op["operations"], f"{op_path}.operations", depth + 1, palettes, blocks, errors
                )


def _walk_component(
    op: Mapping[str, Any],
    op_path: str,
    depth: int,
    palettes: Mapping[str, Any],
    blocks: blockdata.BlockData,
    errors: list[ValidationError],
) -> None:
    """Validate the referenced component file and walk its operations."""
    name = op["name"]
    try:
        raw = components.load_component(name)
    except BlueprintError as exc:
        errors.append(ValidationError(op_path, f"{exc}.", "component", name))
        return
    prefix = f"{op_path}<{name}>"
    schema_errors = validate_schema(raw, component=True)
    for err in schema_errors:
        path = f"{prefix}.{err.path}" if err.path else prefix
        errors.append(
            ValidationError(path, err.message, err.op_type or "component", err.value, err.kind)
        )
    if schema_errors:
        return
    if depth + 1 > MAX_DEPTH:
        errors.append(
            ValidationError(
                prefix, f"Operations are nested deeper than {MAX_DEPTH} levels.", "component"
            )
        )
        return
    local_palettes = raw.get("palettes", {})
    for pname, entries in local_palettes.items():
        for index, entry in enumerate(entries):
            _check_block(
                entry["block"], f"{prefix}.palettes.{pname}[{index}].block", None, blocks, errors
            )
    merged = {**palettes, **local_palettes}
    with components.loading(name):
        _walk_operations(
            raw["operations"], f"{prefix}.operations", depth + 1, merged, blocks, errors
        )


def _check_spec(
    value: Any,
    path: str,
    op_type: str,
    palettes: Mapping[str, Any],
    blocks: blockdata.BlockData,
    errors: list[ValidationError],
) -> None:
    """A block string, or an object with ``block`` / ``palette`` (and ``trim`` for arches)."""
    if isinstance(value, str):
        _check_block(value, path, op_type, blocks, errors)
    elif isinstance(value, Mapping):
        if isinstance(value.get("block"), str):
            _check_block(value["block"], f"{path}.block", op_type, blocks, errors)
        if "palette" in value and value["palette"] not in palettes:
            errors.append(
                ValidationError(
                    f"{path}.palette", "Unknown palette name.", op_type, value["palette"]
                )
            )
        if isinstance(value.get("trim"), str):
            _check_block(value["trim"], f"{path}.trim", op_type, blocks, errors)


def _check_room(
    op: Mapping[str, Any],
    op_path: str,
    palettes: Mapping[str, Any],
    blocks: blockdata.BlockData,
    errors: list[ValidationError],
) -> None:
    for list_key, block_keys in ROOM_OPENING_KEYS.items():
        for index, item in enumerate(op.get(list_key, [])):
            item_path = f"{op_path}.{list_key}[{index}]"
            for key in block_keys:
                if isinstance(item.get(key), str):
                    _check_block(item[key], f"{item_path}.{key}", "room", blocks, errors)
            _check_spec(item.get("arch"), f"{item_path}.arch", "room", palettes, blocks, errors)


def _nested_get(op: Mapping[str, Any], dotted: str) -> Any:
    value: Any = op
    for part in dotted.split("."):
        if not isinstance(value, Mapping) or part not in value:
            return None
        value = value[part]
    return value


def _check_block(
    text: str,
    path: str,
    op_type: str | None,
    blocks: blockdata.BlockData,
    errors: list[ValidationError],
) -> None:
    try:
        state = BlockState.parse(text)
    except BlueprintError as exc:
        errors.append(ValidationError(path, f"{exc}.", op_type, text))
        return
    message = blocks.check_state(state)
    if message is not None:
        errors.append(ValidationError(path, message, op_type, text))


# --- bounds -------------------------------------------------------------------


def _validate_bounds(
    blueprint: Blueprint, max_dimension: int,
) -> list[ValidationError]:
    try:
        # composite operations expand here (and may fail, e.g. a missing component)
        bounds = blueprint.bounds()
    except BlueprintError as exc:
        return [ValidationError("", f"{exc}.")]

    size = bounds.size
    errors: list[ValidationError] = []
    if max(size.x, size.y, size.z) > max_dimension:
        errors.append(
            ValidationError(
                "operations",
                f"Structure exceeds the maximum dimension of {max_dimension} blocks per axis.",
                None,
                f"{size.x} x {size.y} x {size.z} ({bounds})",
            )
        )
    elif bounds.volume > MAX_VOLUME:
        errors.append(
            ValidationError(
                "operations",
                f"Structure bounding box exceeds {MAX_VOLUME:,} cells.",
                None,
                f"{size.x} x {size.y} x {size.z}",
            )
        )
    limit: Vec3 | None = blueprint.size
    if limit is not None and (size.x > limit.x or size.y > limit.y or size.z > limit.z):
        errors.append(
            ValidationError(
                "size",
                "Structure is larger than the declared size.",
                None,
                f"actual {size.x} x {size.y} x {size.z}, size {limit.x} x {limit.y} x {limit.z}",
            )
        )
    return errors
