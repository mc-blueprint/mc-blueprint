"""Issue #244 の NFR2/NFR3 基準端末記録と測定スクリプトの整合性テスト。"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
import shutil
import sys
from pathlib import Path

import pytest
import yaml

from mcblueprint import colorpack, pipeline
from mcblueprint.edits import apply_edits_file
from mcblueprint.errors import BlueprintError

ROOT = Path(__file__).resolve().parents[1]
RECORD = ROOT / "evaluation/records/nfr-244-gce.json"
PLAN = ROOT / "evaluation/cases/large-scale.json"
SHA256 = re.compile(r"^[0-9a-f]{64}$")


def load_nfr_script():
    scripts = str(ROOT / "scripts")
    sys.path.insert(0, scripts)
    try:
        import evaluate_nfr_244
    finally:
        sys.path.remove(scripts)
    return evaluate_nfr_244


def test_nfr_244_record_is_pii_free_and_complete() -> None:
    raw = RECORD.read_text(encoding="utf-8")
    for forbidden in (
        "ryu" + "ma",
        "ryu" + "man",
        "mc-blueprint-bench",
        "us-central1",
        "mcb-244-nfr1",
        "/ho" + "me/",
    ):
        assert forbidden not in raw.lower(), forbidden
    assert not re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", raw)
    assert not re.search(r"(?<![A-Za-z0-9])[A-Za-z]:[/\\]", raw)

    data = json.loads(raw)
    assert data["schemaVersion"] == 1
    assert data["recordType"] == "nfr2-nfr3-reference-terminal"
    assert data["issue"] == 244

    machine = data["machineProfile"]
    assert machine["physical_cores"] == 4
    assert machine["logical_cpus"] == 8
    assert 7 * 1024**3 <= machine["memory_total_bytes"] <= 9 * 1024**3

    prov = data["provenance"]
    assert prov["plan_sha256"] == hashlib.sha256(PLAN.read_bytes()).hexdigest()
    assert prov["script_sha256"] == hashlib.sha256(
        (ROOT / "scripts/evaluate_nfr_244.py").read_bytes()
    ).hexdigest()
    pack = prov["implementation"]["colorpack"]
    lock = json.loads((ROOT / "src/mcblueprint/data/lock.json").read_bytes())["colorpack"]
    assert pack["packVersion"] == lock["packVersion"] == "1.0.0"
    assert pack["packSha256"] == lock["sha256"]["pack"]
    assert pack["licenseSha256"] == lock["sha256"]["license"]
    assert pack["vocabularySha256"] == lock["sha256"]["vocabulary"]

    plan = json.loads(PLAN.read_bytes())
    expected_large = {f"{c['id']}-{s}" for c in plan["cases"] for s in ("medium", "huge")}
    expected_controls = {"house-medium", "house-large", "tower-medium", "tower-large"}
    assert set(data["results"]) == expected_large | expected_controls

    for name, entry in data["results"].items():
        assert entry["repetitions"] == len(entry["samples"]) == 3
        assert entry["all_passed"] is True
        assert entry["reproducible"] is True
        assert entry["nfr3_passed_gib"] is True
        assert entry["nfr3_passed_decimal_gb"] is True
        assert entry["process_peak_rss_bytes_max"] <= 2 * 1024**3
        for sample in entry["samples"]:
            assert sample["code"] == 0
            assert sample["run_status"] == "passed"
            assert sample["seconds"] >= sample["make_runtime_seconds"] > 0
            assert sample["process_peak_rss_bytes"] > 0
            assert sample["colorpack_identity"]["packVersion"] == "1.0.0"
            assert sample["colorpack_identity"]["packSha256"] == lock["sha256"]["pack"]
            assert all(SHA256.fullmatch(v) for v in sample["signature"].values())
        if entry["nfr2_limit_seconds"] is not None:
            expected_nfr2 = entry["seconds_median"] <= entry["nfr2_limit_seconds"]
            assert entry["nfr2_passed"] is expected_nfr2, name

    summary = data["summary"]
    assert summary["totalCases"] == 28
    assert summary["largeScaleCases"] == 24
    assert summary["controlCases"] == 4
    assert summary["allQualityPassed"] is True
    assert summary["allReproducible"] is True
    assert summary["nfr2HugePassed"] == 12
    assert summary["nfr2HugeFailedCases"] == []
    assert summary["nfr3OverallPassed"] is True
    assert summary["nfr2OverallPassed"] is False
    assert set(summary["nfr2MediumFailedCases"]) == {
        "castle-medieval-medium",
        "town-medieval-medium",
    }
    assert summary["nfr2ControlMediumFailedCases"] == ["tower-medium"]

    assert {
        "castle-medieval-medium",
        "castle-medieval-huge",
        "town-medieval-medium",
        "town-medieval-huge",
        "tower-medium",
    } <= set(data["profiles"])


def test_evaluate_nfr_244_stage_durations_and_summary() -> None:
    module = load_nfr_script()
    durations = module.stage_durations(
        [
            {"stage": "Resolve", "elapsed_seconds": 0.1},
            {"stage": "Materialize", "elapsed_seconds": 1.6},
            {"stage": "Export", "elapsed_seconds": 4.0},
        ],
        total_runtime=4.5,
    )
    assert durations == {"Resolve": 1.5, "Materialize": 2.4, "Export": 0.5}


def test_colorpack_v1_failure_preservation_and_generation_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """実配色パックv1.0.0環境で世代競合と破損パック拒否が既存成果物を保全する。"""
    source = tmp_path / "cave-medium.yaml"
    spec = {
        "formatVersion": 1,
        "minecraftVersion": "1.21.11",
        "archetype": "cave",
        "scale": "medium",
        "size": [64, 48, 64],
        "seed": 42,
        "site": {"terrain": "cave", "biome": "plains"},
        "features": {"entrances": 1},
        "config": {"preview": {"enabled": False}, "output": {"format": "schem"}},
    }
    source.write_text(yaml.safe_dump(spec, allow_unicode=True), encoding="utf-8", newline="\n")
    output = tmp_path / "cave.schem"
    result = pipeline.make(source, output=output, emit=["blueprint"])
    assert result.code == 0

    scene_path = output.with_name("cave.scene.json.gz")
    scene_meta = scene_path.with_suffix(scene_path.suffix + ".meta.json")
    artifacts = (output, result.record, scene_path, scene_meta)
    before = {path: path.read_bytes() for path in artifacts}
    checkpoint = output.with_name("cave.blueprint.json")

    # 1. 入力変更後の resume（世代不一致）は拒否され、既存完成成果物が保全される
    original_spec = source.read_bytes()
    source.write_bytes(original_spec + b"\n# modified\n")
    with pytest.raises(pipeline.PipelineError) as exc_resume:
        pipeline.make(source, output=output, resume=checkpoint)
    assert exc_resume.value.stage == "Resume"
    assert {path: path.read_bytes() for path in artifacts} == before

    # 2. 入力変更後の apply_edits_file（世代不一致）は拒否され、既存入力が保全される
    scene_bytes = gzip.decompress(scene_path.read_bytes())
    scene_data = json.loads(scene_bytes)
    element = next(item["element"] for item in scene_data["sources"] if item.get("element"))
    edits_path = tmp_path / "edits.json"
    edits_path.write_text(
        json.dumps(
            {
                "formatVersion": 1,
                "scene": hashlib.sha256(scene_bytes).hexdigest(),
                "edits": [{"id": "n1", "kind": "note", "element": element, "text": "確認"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(BlueprintError, match="scene生成後に入力が変更されています"):
        apply_edits_file(scene_path, edits_path, source, source)
    assert {path: path.read_bytes() for path in artifacts} == before

    # 3. scene hash 不一致の edits も拒否される
    source.write_bytes(original_spec)
    stale_edits = tmp_path / "stale-edits.json"
    stale_edits.write_text(
        json.dumps(
            {
                "formatVersion": 1,
                "scene": "0" * 64,
                "edits": [{"id": "n1", "kind": "note", "element": element, "text": "確認"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(BlueprintError, match="scene hashが一致しません"):
        apply_edits_file(scene_path, stale_edits, source, source)
    assert source.read_bytes() == original_spec

    # 4. 配色パックのハッシュ不整合（破損パック）は生成前に拒否され、既存完成成果物が保全される
    broken_data = tmp_path / "broken-data"
    shutil.copytree(ROOT / "src/mcblueprint/data/colorpack", broken_data / "colorpack")
    shutil.copy2(
        ROOT / "src/mcblueprint/data/colorpack-vocabulary.json",
        broken_data / "colorpack-vocabulary.json",
    )
    shutil.copy2(ROOT / "src/mcblueprint/data/lock.json", broken_data / "lock.json")
    (broken_data / "colorpack/colorpack.json").write_bytes(b"{}\n")
    monkeypatch.setattr(colorpack, "_data_root", lambda: broken_data)
    with pytest.raises(pipeline.PipelineError, match="SHA-256"):
        pipeline.make(source, output=output)
    assert {path: path.read_bytes() for path in artifacts} == before
