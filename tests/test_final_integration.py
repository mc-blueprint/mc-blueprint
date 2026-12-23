"""Issue #282: 全4版×両出力形式×両入力経路の最終統合検証記録の整合テスト。"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from mcblueprint import blockdata

ROOT = Path(__file__).resolve().parents[1]
RECORD_PATH = ROOT / "evaluation/records/final-integration-matrix.json"
FINAL_CASES_PATH = ROOT / "evaluation/cases/final-evaluation.json"
TERRAIN_LARGE_PATH = ROOT / "evaluation/records/terrain-large-colorpack-v1.json"
NFR_279_PATH = ROOT / "evaluation/records/nfr-279-gce.json"
EXAMPLES_DIR = ROOT / "examples"
SHA256 = re.compile(r"^[0-9a-f]{64}$")
VERSIONS = tuple(blockdata.supported_versions())
FORMATS = ("schem", "litematic")


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_final_integration_record_format_and_no_absolute_paths() -> None:
    raw = RECORD_PATH.read_bytes()
    assert b"\r" not in raw, "final-integration-matrix.json は LF 固定である必要がある"
    text = raw.decode("utf-8")
    assert not re.search(r"(?<![A-Za-z0-9])[A-Za-z]:[/\\]", text)
    record = json.loads(text)

    def _walk(value: object, key: str | None = None) -> None:
        if isinstance(value, str):
            assert not re.search(r"(?<![A-Za-z0-9])[A-Za-z]:[/\\]", value)
            if key in ("path", "recordPath", "sourceRecord", "example"):
                assert not value.startswith("/")
        elif isinstance(value, list):
            for item in value:
                _walk(item, key)
        elif isinstance(value, dict):
            for name, item in value.items():
                _walk(item, name)

    _walk(record)

    assert record["schemaVersion"] == 1
    assert record["recordType"] == "final-integration-matrix"
    assert record["issue"] == 282
    assert record["caseSet"] == "I02"
    assert tuple(record["versions"]) == VERSIONS
    assert tuple(record["formats"]) == FORMATS
    assert record["completionPassed"] is True

    refs = {ref["path"]: ref for ref in record["sourceReferences"]}
    expected_refs = {
        "evaluation/cases/final-evaluation.json",
        "evaluation/records/terrain-large-colorpack-v1.json",
        "evaluation/records/nfr-279-gce.json",
    }
    assert set(refs) == expected_refs
    for rel_path, ref in refs.items():
        assert SHA256.fullmatch(ref["sha256"])
        assert _sha256(ROOT / rel_path) == ref["sha256"]


def test_final_integration_legacy_blueprint_matrix_covers_all_examples() -> None:
    record = _read_json(RECORD_PATH)
    legacy = record["legacyBlueprintMatrix"]
    examples = sorted(EXAMPLES_DIR.glob("*.json"))
    assert len(examples) == 11

    expected_keys = {
        (path.relative_to(ROOT).as_posix(), version, fmt)
        for path in examples
        for version in VERSIONS
        for fmt in FORMATS
    }
    results = legacy["results"]
    actual_keys = [(row["example"], row["version"], row["format"]) for row in results]
    assert len(actual_keys) == len(set(actual_keys)) == len(expected_keys) == 88
    assert set(actual_keys) == expected_keys

    summary = legacy["summary"]
    assert summary["examplesCount"] == len(examples)
    assert summary["versionsCount"] == len(VERSIONS)
    assert summary["formatsCount"] == len(FORMATS)
    assert summary["totalCount"] == 88
    assert summary["passedCount"] == 88
    assert summary["allPassed"] is True

    example_hashes = {path.relative_to(ROOT).as_posix(): _sha256(path) for path in examples}
    for row in results:
        assert row["exampleSha256"] == example_hashes[row["example"]]
        assert row["dataVersion"] == blockdata.data_version(row["version"])
        assert row["readDataVersion"] == row["dataVersion"]
        assert row["validateStrictCode"] == 0
        assert row["buildCode"] == 0
        assert row["cellCount"] > 0
        assert SHA256.fullmatch(row["placementSha256"])
        assert row["readBackMatches"] is True
        assert row["passed"] is True


def test_final_integration_buildspec_matrix_matches_fixed_cases_and_references() -> None:
    record = _read_json(RECORD_PATH)
    final_cases = _read_json(FINAL_CASES_PATH)
    terrain_large = _read_json(TERRAIN_LARGE_PATH)
    nfr_279 = _read_json(NFR_279_PATH)

    frozen_by_key = {
        (item["caseId"], item["scale"], item["seed"]): item["sha256"]
        for item in final_cases["inputs"]
    }
    tl_by_key = {
        (row["case"], row["scale"], row["seed"], row["version"], row["format"]): row
        for row in terrain_large["results"]
    }

    bs = record["buildSpecMatrix"]
    results = bs["results"]
    expected_keys = {
        (case_id, scale, seed, version, fmt)
        for (case_id, scale, seed) in frozen_by_key
        for version in VERSIONS
        for fmt in FORMATS
    }
    actual_keys = [
        (row["case"], row["scale"], row["seed"], row["version"], row["format"])
        for row in results
    ]
    assert len(actual_keys) == len(set(actual_keys)) == len(expected_keys) == 288
    assert set(actual_keys) == expected_keys

    summary = bs["summary"]
    assert summary["totalCount"] == 288
    assert summary["passedCount"] == 288
    assert summary["allPassed"] is True
    assert summary["reusedFromTerrainLargeCount"] == 192
    assert summary["measuredSupplementalCount"] == 96
    assert summary["representativeCurrentHeadCount"] == 4
    assert summary["representativeAllPassed"] is True
    assert summary["resumeEditsVerifiedCount"] == 196

    reused = 0
    supplemental = 0
    for row in results:
        key3 = (row["case"], row["scale"], row["seed"])
        key5 = (*key3, row["version"], row["format"])
        assert row["frozenInputSha256"] == frozen_by_key[key3]
        assert row["makeCode"] == 0
        assert row["runStatus"] == "passed"
        assert row["buildCode"] == 0
        assert row["buildMatches"] is True
        assert row["passed"] is True
        sig = row["signature"]
        assert all(
            SHA256.fullmatch(sig[field])
            for field in (
                "placement_sha256",
                "metrics_sha256",
                "structured_diagnostics_sha256",
                "scene_json_sha256",
            )
        )
        if row["source"] == "terrain-large-colorpack-v1":
            reused += 1
            ref_row = tl_by_key[key5]
            assert row["sourceRecord"] == "evaluation/records/terrain-large-colorpack-v1.json"
            assert row["frozenInputSha256"] == ref_row["frozenInputSha256"]
            assert row["signature"] == ref_row["signature"]
            assert row["resumePassed"] is True
            assert row["editsPassed"] is True
        else:
            supplemental += 1
            assert row["source"] == "local-supplemental"
            assert row["sourceRecord"] is None
            if row["seed"] == 42 and row["version"] == "1.21.11" and row["format"] == "schem":
                assert row["resumePassed"] is True
                assert row["editsPassed"] is True

    assert reused == 192
    assert supplemental == 96

    rep_checks = bs["representativeChecks"]
    assert {row["case"] for row in rep_checks} == {
        "castle-medieval",
        "town-medieval",
        "terrain-mountain-relief-eroded",
        "underground-city-medieval",
    }
    for rep in rep_checks:
        assert rep["scale"] == "medium"
        assert rep["seed"] == 42
        assert rep["version"] == "1.21.11"
        assert rep["format"] == "schem"
        assert rep["passed"] is True
        assert rep["buildMatches"] is True
        assert rep["matchesTerrainLargeMetrics"] is True
        assert rep["matchesNfr279Metrics"] is True
        assert rep["terrainLargeMatchesNfr279PlacementAndMetrics"] is True
        nfr_sig = nfr_279["results"][f"{rep['case']}-medium"]["samples"][0]["signature"]
        assert rep["signature"]["metrics_sha256"] == nfr_sig["metrics_sha256"]
        if rep["matchesNfr279Placement"]:
            assert rep["signature"]["placement_sha256"] == nfr_sig["placement_sha256"]
        else:
            assert rep["note"]


def test_final_integration_nfr_audit_matches_nfr_279_record() -> None:
    record = _read_json(RECORD_PATH)
    final_cases = _read_json(FINAL_CASES_PATH)
    nfr_279 = _read_json(NFR_279_PATH)

    audit = record["nfrAudit"]
    assert audit["referenceRecord"]["path"] == "evaluation/records/nfr-279-gce.json"
    assert audit["referenceRecord"]["sha256"] == _sha256(NFR_279_PATH)
    assert audit["engineMatchesCurrentHead"] is True

    summary = audit["summary"]
    assert summary["finalCaseScaleCount"] == 12
    assert summary["directMeasuredCount"] == 8
    assert summary["controlEquivalentCount"] == 2
    assert summary["unmeasuredInNfr279Count"] == 2
    assert summary["directAllPassed"] is True
    assert summary["controlEquivalentAllPassed"] is True
    assert summary["allMeasuredPassed"] is True

    expected_pairs = {
        (case["id"], scale)
        for case in final_cases["cases"]
        for scale in case["scales"]
    }
    entries = audit["entries"]
    assert {(e["caseId"], e["scale"]) for e in entries} == expected_pairs

    frozen_seed42 = {
        (item["caseId"], item["scale"]): item["sha256"]
        for item in final_cases["inputs"]
        if item["seed"] == 42
    }
    for entry in entries:
        assert entry["frozenInputSha256"] == frozen_seed42[(entry["caseId"], entry["scale"])]
        status = entry["coverageStatus"]
        if status in ("direct", "control-equivalent"):
            ref = nfr_279["results"][entry["nfrRecordKey"]]
            assert entry["secondsMedian"] == ref["seconds_median"]
            assert entry["processPeakRssMibMax"] == ref["process_peak_rss_mib_max"]
            assert entry["nfr2Passed"] is True
            assert entry["nfr3PassedGib"] is True
            assert entry["nfr3PassedDecimalGb"] is True
            assert entry["allPassed"] is True
            assert entry["reproducible"] is True
            if status == "direct":
                assert entry["frozenInputHashMatches"] is True
                assert ref["frozen_input_sha256"] == entry["frozenInputSha256"]
            else:
                assert entry["frozenInputHashMatches"] is False
        else:
            assert status == "unmeasured"
            assert entry["scale"] == "tiny"
            assert entry["nfrRecordKey"] is None
            assert entry["note"]
