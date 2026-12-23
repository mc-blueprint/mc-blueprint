"""v1実配布物の由来、支持範囲とヘッドレス再生成の統合確認。"""

import hashlib
import json
from itertools import product
from pathlib import Path

import pytest
import yaml

from mcblueprint.blockdata import load_block_data, supported_versions
from mcblueprint.cli import main
from mcblueprint.colorpack import load_colorpack
from mcblueprint.importers import read_schematic
from mcblueprint.pipeline import make

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "src/mcblueprint/data"
RELEASE = ROOT / "benchmarks/colorpack-v1"


def test_release_matches_snapshot_and_notices():
    pack = load_colorpack().pack
    provenance = pack.provenance
    lock = json.loads((DATA / "lock.json").read_bytes())["colorpack"]
    report = json.loads((RELEASE / "support-report.json").read_bytes())
    notice = (DATA / "colorpack/DATA_LICENSE").read_text(encoding="utf-8")
    assert provenance["generator"] == report["generator"] == {
        key: lock[key] for key in ("repository", "commit")}
    snapshot = report["snapshot_id"]
    assert provenance["snapshot"] == {"id": snapshot, "sha256": snapshot}
    assert snapshot in notice and lock["commit"] in notice
    assert provenance["dataLicense"] == "MIT" and "MIT License" in notice
    assert provenance["licenses"] == report["licenses"] == {
        "cc-by-2.0": 1199, "cc-by-4.0": 0, "pdm": 358}
    assert sum(report["licenses"].values()) == provenance["inputs"] == report["inputs"]
    assert provenance["subjects"] == report["subjects"] == 1492
    assert len(provenance["attributions"]) == report["attributions_count"] == 1202
    for item in provenance["attributions"]:
        assert item["url"] in notice and item["author"] in notice
    adopted = report["adopted"]
    assert len(pack.palette_prior) == len(pack.material_prior) == 1
    assert pack.palette_prior[0]["when"] == pack.material_prior[0]["when"] == {}
    assert sorted(pack.palette_prior[0]["roles"]) == adopted["palette_roles"]
    assert sorted(pack.material_prior[0]["roles"]) == adopted["material_roles"]
    for role, weights in pack.material_prior[0]["roles"].items():
        for material, weight in weights.items():
            support = adopted["role_materials"][f"{role}:{material}"]
            assert min(support["subjects"], support["nEff"]) >= 10
            assert weight == support["ratio"]
    assert ["->".join(r["pair"]) for r in pack.relation_rule] == adopted["relation_pairs"]
    assert len(pack.accent_rule) == adopted["accent_rules"] == 0


def test_release_report_covers_fixed_series():
    report = json.loads((RELEASE / "results.json").read_bytes())
    plan = json.loads((RELEASE / "plan.json").read_bytes())
    assert report["completed"] and not report["synthetic"]
    assert report["plan"] == plan
    assert report["planSha256"] == hashlib.sha256((RELEASE / "plan.json").read_bytes()).hexdigest()
    assert report["pack"]["sha256"] == load_colorpack().pack_sha256
    assert report["blockdata"] == json.loads((DATA / "lock.json").read_bytes())["blockdata"]
    series = product(supported_versions(), plan["conditions"], plan["mix"], plan["weatherAge"])
    for row, (version, case, mix, age) in zip(report["results"], series, strict=True):
        assert (row["version"], row["condition"], row["mix"], row["weatherAge"]) == (
            version, case, mix, age)
        assert row["sampleCount"] == 256 and row["deterministic"] and row["formatMatches"]
        assert not row["missing"]
        assert not row["accentViolations"]
        assert all(rate["passed"] for role in row["roles"].values()
                   for rate in role["materialRates"].values())
        if row["relations"]["denominator"]:
            assert row["relations"]["rate"] >= report["gates"]["relationRate"]
        if any(not role["passed"] for role in row["roles"].values()):
            assert not row["passed"]


@pytest.mark.parametrize("version", supported_versions())
@pytest.mark.parametrize("kind", ["house", "tower"])
def test_real_pack_roundtrip(tmp_path, monkeypatch, version, kind):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    data = load_block_data(version)

    def cells(path):
        volume = dict(read_schematic(path).volume)
        filled = {tuple(pos): data.complete(state) for pos, state in volume.items()
                  if state.id != "minecraft:air"}
        x, y, z = map(min, zip(*filled, strict=True))
        return {(a - x, b - y, c - z): state for (a, b, c), state in filled.items()}

    source = tmp_path / "spec.yaml"
    source.write_text(yaml.safe_dump({
        "minecraftVersion": version, "archetype": kind, "style": "medieval",
        "scale": "tiny", "seed": 0, "site": {"biome": "plains"},
        "config": {"preview": {"enabled": False}},
    }), encoding="utf-8")
    expected = None
    for fmt in ("schem", "litematic"):
        options = [f"output.format={fmt}", "palette.materials={}", "palette.accent=1",
                   "assets.download=false"]
        result = make(source, output=tmp_path / f"{fmt}.{fmt}", overrides=options,
                      emit=["blueprint"])
        record = json.loads(result.record.read_bytes())
        assert result.code == 0, record["diagnostics"]
        pack = record["colorpack"]
        assert pack["packSha256"] == load_colorpack().pack_sha256
        for role in ("wall_main", "floor"):
            for axis in ("color", "material"):
                assert pack["selectionSources"][role][axis] == {"source": "pack", "when": {}}
        assert record["metrics"]["palette_relation"]["pack"]["denominator"] >= 2
        if expected is None:
            expected = cells(result.output)
        assert expected and cells(result.output) == expected
        checkpoint = tmp_path / f"{fmt}.blueprint.json"
        resumed = make(source, output=tmp_path / f"resume.{fmt}", overrides=options,
                       resume=checkpoint)
        assert resumed.code == 0 and cells(resumed.output) == expected
        assert json.loads(resumed.record.read_bytes())["colorpack"] == pack
        rebuilt = tmp_path / f"rebuilt.{fmt}"
        assert main(["build", str(checkpoint), "--format", fmt, "-o", str(rebuilt)]) == 0
        assert cells(rebuilt) == expected
