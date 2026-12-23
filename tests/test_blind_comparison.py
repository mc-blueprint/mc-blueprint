"""ブラインド比較パッケージ生成・集計・水平断面撮影の単体テスト。"""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import struct
import zlib
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from mcblueprint import render as render_module
from mcblueprint.errors import BlueprintError
from mcblueprint.exporters import EXPORTERS
from mcblueprint.generator import generate
from mcblueprint.viewer_input import _validated, prepare_input

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str):
    path = REPO_ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


prepare_mod = _load_script("prepare_blind_comparison")
aggregate_mod = _load_script("aggregate_blind_comparison")


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _make_png(*, text_meta: dict[str, str] | None = None) -> bytes:
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\xff\x00\x00")
    parts = [b"\x89PNG\r\n\x1a\n", _png_chunk(b"IHDR", ihdr)]
    for key, value in (text_meta or {}).items():
        parts.append(_png_chunk(b"tEXt", key.encode("latin1") + b"\x00" + value.encode("latin1")))
    parts.append(_png_chunk(b"IDAT", idat))
    parts.append(_png_chunk(b"IEND", b""))
    return b"".join(parts)


def _setup_package(tmp_path: Path, cases: list[str] | None = None):
    cases = cases or ["castle-medieval", "underground-city-medieval"]
    src_dir = tmp_path / "sources"
    src_dir.mkdir(parents=True, exist_ok=True)
    pairs = []
    for case_id in cases:
        views = ["iso", "front", "top"]
        if case_id == "underground-city-medieval":
            views.append("horizontal-section")
        gen_imgs = {}
        hum_imgs = {}
        for view in views:
            gp = src_dir / f"mcblueprint_generated_{case_id}_{view}.png"
            hp = src_dir / f"PlanetMC_AuthorAlice_{case_id}_{view}.png"
            gp.write_bytes(_make_png(text_meta={"Author": "mc-blueprint", "Source": gp.name}))
            hp.write_bytes(_make_png(text_meta={"Author": "AliceBuilder", "URL": "https://example.invalid/alice"}))
            gen_imgs[view] = str(gp)
            hum_imgs[view] = str(hp)
        pairs.append({
            "caseId": case_id,
            "scale": "medium",
            "seed": 42,
            "generated": {
                "sourcePath": f"output/generated/{case_id}_seed42.schem",
                "sourceSha256": "1" * 64,
                "images": gen_imgs,
            },
            "human": {
                "sourcePath": f"external/AliceBuilder_{case_id}.litematic",
                "sourceSha256": "2" * 64,
                "attribution": {
                    "url": "https://example.invalid/alice/build",
                    "author": "AliceBuilder",
                    "license": "CC-BY-4.0",
                    "fetchedAt": "2026-12-23",
                },
                "images": hum_imgs,
            },
        })
    manifest = {
        "schemaVersion": 1,
        "packageId": "blind-test-01",
        "casesFile": str(REPO_ROOT / "evaluation" / "cases" / "final-evaluation.json"),
        "pairs": pairs,
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    out_dir = tmp_path / "blind_package"
    key_path = tmp_path / "secret" / "blinding-key.json"
    result = prepare_mod.prepare_package(manifest_path, out_dir, key_path, seed=42)
    return result, out_dir, key_path, manifest_path


def _write_ballot(
    ballots_dir: Path,
    evaluator_id: str,
    group: str,
    key_doc: dict,
    key_sha: str,
    choices: dict[str, str | None],
    *,
    scores: dict[str, tuple[int, int]] | None = None,
) -> Path:
    """choices (caseId -> generated|human|tie|None) を対応表で A/B へ変換して保存する。"""
    cases = []
    for pair in key_doc["pairs"]:
        cid = pair["caseId"]
        mapping = pair["mapping"]
        side_to_slot = {v: k for k, v in mapping.items()}
        choice = choices[cid]
        if choice is None:
            pref = None
        elif choice == "tie":
            pref = "tie"
        else:
            pref = side_to_slot[choice]
        app_a = app_b = int_a = int_b = None
        if scores and cid in scores:
            gen_s, hum_s = scores[cid]
            app_a = gen_s if mapping["A"] == "generated" else hum_s
            app_b = gen_s if mapping["B"] == "generated" else hum_s
            int_a, int_b = app_a, app_b
        cases.append({
            "caseId": cid,
            "preference": pref,
            "appearance": {"A": app_a, "B": app_b},
            "interior": {"A": int_a, "B": int_b},
            "requirementsMet": {"A": {}, "B": {}},
            "rationale": "評価メモ",
        })
    ballot = {
        "schemaVersion": 1,
        "recordType": "blind-comparison-ballot",
        "packageId": key_doc["packageId"],
        "blindingKeySha256": key_sha,
        "evaluator": {
            "evaluatorId": evaluator_id,
            "group": group,
            "experienceBasis": "建築歴5年" if group == "experienced" else "",
        },
        "cases": cases,
    }
    ballots_dir.mkdir(parents=True, exist_ok=True)
    path = ballots_dir / f"{evaluator_id}.json"
    path.write_text(json.dumps(ballot, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def test_prepare_blind_comparison_zero_leakage_and_nfr9_guard(tmp_path):
    result, out_dir, key_path, manifest_path = _setup_package(tmp_path)
    assert result["pairCount"] == 2
    assert key_path.is_file()
    assert Path(result["keySha256Path"]).is_file()
    assert (out_dir / "score-sheet.json").is_file()
    assert (out_dir / "score-sheet.md").is_file()

    # 配布物内の全ファイル名・テキスト・PNGバイトに識別情報が一切漏洩していないことを確認
    forbidden = [
        "AliceBuilder",
        "PlanetMC",
        "example.invalid",
        "mcblueprint_generated",
        "blinding-key",
        "generated",
        "human",
    ]
    for path in out_dir.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(out_dir).as_posix()
        for word in forbidden:
            assert word.lower() not in rel.lower(), f"path leakage: {rel}"
        raw = path.read_bytes()
        if path.suffix == ".png":
            assert b"tEXt" not in raw
            assert b"AliceBuilder" not in raw
            assert b"mc-blueprint" not in raw
        else:
            text = raw.decode("utf-8")
            for word in forbidden:
                assert word.lower() not in text.lower(), f"text leakage ({word}) in {rel}"

    # NFR9: リポジトリ内への出力を拒否
    with pytest.raises(ValueError, match="NFR9"):
        prepare_mod.prepare_package(
            manifest_path,
            REPO_ROOT / "output" / "forbidden-blind-pkg",
            tmp_path / "key2.json",
        )
    # 対応表が配布ディレクトリ内にある場合を拒否
    with pytest.raises(ValueError, match="分離保存"):
        prepare_mod.prepare_package(
            manifest_path,
            tmp_path / "pkg2",
            tmp_path / "pkg2" / "blinding-key.json",
        )


def test_aggregate_detects_key_tampering(tmp_path):
    result, _, key_path, _ = _setup_package(tmp_path, cases=["castle-medieval"])
    key_doc = json.loads(key_path.read_text(encoding="utf-8"))
    key_sha = result["keySha256"]
    ballots_dir = tmp_path / "ballots"
    for i in range(3):
        _write_ballot(ballots_dir, f"exp-{i}", "experienced", key_doc, key_sha,
                      {"castle-medieval": "generated"})

    # 正常時は通る
    summary = aggregate_mod.aggregate(key_path, [ballots_dir], expected_key_sha256=key_sha)
    assert summary["overallStatus"] == "pass"

    # 対応表を1文字改ざん（A/Bの割当を入れ替え）
    tampered = json.loads(key_path.read_text(encoding="utf-8"))
    m = tampered["pairs"][0]["mapping"]
    m["A"], m["B"] = m["B"], m["A"]
    key_path.write_text(json.dumps(tampered, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 1. 明示 --key-sha256 で検出
    with pytest.raises(ValueError, match="SHA-256"):
        aggregate_mod.aggregate(key_path, [ballots_dir], expected_key_sha256=key_sha)
    # 2. sidecar .sha256 で検出
    with pytest.raises(ValueError, match="SHA-256"):
        aggregate_mod.aggregate(key_path, [ballots_dir])
    # 3. sidecar 削除後でも採点票の blindingKeySha256 で検出
    Path(result["keySha256Path"]).unlink()
    with pytest.raises(ValueError, match="blindingKeySha256"):
        aggregate_mod.aggregate(key_path, [ballots_dir])
    # CLI も終了コード 2 で拒否
    assert aggregate_mod.main(["--key", str(key_path), str(ballots_dir)]) == 2


def test_aggregate_section_5_1_rules(tmp_path):
    result, _, key_path, _ = _setup_package(tmp_path, cases=["castle-medieval", "town-medieval"])
    key_doc = json.loads(key_path.read_text(encoding="utf-8"))
    key_sha = result["keySha256"]

    # Case 1: 熟練3名、castle=(生成1+同等1+人間1 -> 2/3合格), town=(生成2+人間1 -> 2/3合格)
    b1 = tmp_path / "b_pass"
    _write_ballot(b1, "e1", "experienced", key_doc, key_sha,
                  {"castle-medieval": "generated", "town-medieval": "generated"},
                  scores={"castle-medieval": (4, 3), "town-medieval": (5, 3)})
    _write_ballot(b1, "e2", "experienced", key_doc, key_sha,
                  {"castle-medieval": "tie", "town-medieval": "generated"},
                  scores={"castle-medieval": (4, 4), "town-medieval": (4, 3)})
    _write_ballot(b1, "e3", "experienced", key_doc, key_sha,
                  {"castle-medieval": "human", "town-medieval": "human"},
                  scores={"castle-medieval": (3, 4), "town-medieval": (3, 4)})
    s1 = aggregate_mod.aggregate(key_path, [b1], expected_key_sha256=key_sha)
    assert s1["overallStatus"] == "pass"
    assert [c["status"] for c in s1["cases"]] == ["pass", "pass"]
    assert s1["cases"][0]["generatedOrTieVotes"] == 2
    mean_app = s1["cases"][0]["scores"]["generated"]["appearance"]["mean"]
    assert mean_app == pytest.approx(3.6667, rel=1e-3)

    # Case 2: 熟練4名で同票（2対2）は不合格
    b2 = tmp_path / "b_tie"
    for idx, choice in enumerate(["generated", "tie", "human", "human"]):
        _write_ballot(b2, f"e{idx}", "experienced", key_doc, key_sha,
                      {"castle-medieval": choice, "town-medieval": "generated"})
    s2 = aggregate_mod.aggregate(key_path, [b2], expected_key_sha256=key_sha)
    assert s2["overallStatus"] == "fail"
    assert s2["cases"][0]["status"] == "fail"
    assert s2["cases"][0]["reason"] == "tie_vote"
    assert s2["cases"][1]["status"] == "pass"

    # Case 3: 未評価を含む（熟練3名中1名未評価 -> 有効回答2名で不合格）
    b3 = tmp_path / "b_uneval"
    for idx, choice in enumerate(["generated", "generated", None]):
        _write_ballot(b3, f"e{idx}", "experienced", key_doc, key_sha,
                      {"castle-medieval": choice, "town-medieval": "generated"})
    s3 = aggregate_mod.aggregate(key_path, [b3], expected_key_sha256=key_sha)
    assert s3["overallStatus"] == "fail"
    assert s3["cases"][0]["status"] == "fail"
    assert s3["cases"][0]["reason"] == "insufficient_evaluators"
    assert s3["cases"][0]["notEvaluated"] == 1

    # Case 4: 熟練2名＋一般2名（一般を混ぜないため熟練不足で不合格）
    b4 = tmp_path / "b_mixed"
    for idx in range(2):
        _write_ballot(b4, f"exp{idx}", "experienced", key_doc, key_sha,
                      {"castle-medieval": "generated", "town-medieval": "generated"})
        _write_ballot(b4, f"gen{idx}", "general", key_doc, key_sha,
                      {"castle-medieval": "generated", "town-medieval": "generated"})
    s4 = aggregate_mod.aggregate(key_path, [b4], expected_key_sha256=key_sha)
    assert s4["experiencedEvaluatorCount"] == 2
    assert s4["generalEvaluatorCount"] == 2
    assert s4["overallStatus"] == "fail"
    assert all(c["reason"] == "insufficient_evaluators" for c in s4["cases"])


def test_horizontal_section_computation_and_playwright_mock(monkeypatch, tmp_path):
    # 地下空洞（床 y=2、空間 y=3..7、天井 y=8..9）を持つ Blueprint から .schem / .litematic を作成
    bp_data = {
        "formatVersion": 1,
        "minecraftVersion": "1.21.11",
        "name": "cave_test",
        "operations": [
            {"type": "fill", "from": [0, 0, 0], "to": [7, 9, 7], "block": "minecraft:stone"},
            {"type": "fill", "from": [1, 3, 1], "to": [6, 7, 6], "block": "minecraft:air"},
        ],
    }
    bp_path = tmp_path / "cave.json"
    bp_path.write_text(json.dumps(bp_data), encoding="utf-8")
    model = _validated(bp_data, tmp_path)

    schem_path = tmp_path / "cave.schem"
    lite_path = tmp_path / "cave.litematic"
    EXPORTERS["schem"]().export(generate(model), model, schem_path)
    EXPORTERS["litematic"]().export(generate(model), model, lite_path)

    prep_schem = prepare_input(schem_path, output=tmp_path / "view_s")
    prep_lite = prepare_input(lite_path, output=tmp_path / "view_l")

    max_y_s = render_module.compute_horizontal_section_max_y(prep_schem.scene)
    max_y_l = render_module.compute_horizontal_section_max_y(prep_lite.scene)
    # 主床面 y=2 + headroom 4 = 6
    assert max_y_s == 6
    assert max_y_l == max_y_s

    # Playwright モックで #section(maxY) 適用と horizontal-section PNG 出力を検証
    canvas = SimpleNamespace(screenshot=AsyncMock(return_value=b"png-bytes"))
    alerts = SimpleNamespace(all_text_contents=AsyncMock(return_value=[]))
    page = SimpleNamespace(
        evaluate=AsyncMock(side_effect=["ANGLE (SwiftShader)", None]),
        goto=AsyncMock(),
        wait_for_function=AsyncMock(),
        locator=lambda sel: alerts if sel == '[role="alert"]' else canvas,
    )
    context = SimpleNamespace(route=AsyncMock(), new_page=AsyncMock(return_value=page),
                              close=AsyncMock())
    browser = SimpleNamespace(new_context=AsyncMock(return_value=context), close=AsyncMock(),
                              version="mock-chromium")
    playwright = SimpleNamespace(chromium=SimpleNamespace(launch=AsyncMock(return_value=browser)))

    server = SimpleNamespace(origin="http://127.0.0.1:4321", token="tok")
    images = asyncio.run(
        render_module._capture(
            playwright, server, ("iso",), "vanilla", True, io.StringIO(),
            section_max_y=max_y_s,
        )
    )
    assert set(images.keys()) == {"iso", render_module.SECTION_VIEW}
    assert page.goto.await_count == 2
    assert "?still=top&preset=vanilla#token=tok" in page.goto.call_args_list[1].args[0]
    assert page.evaluate.call_args_list[1].args == (render_module.APPLY_SECTION, 6)

    # render() 経由でファイル出力・範囲外拒否も検証
    @asynccontextmanager
    async def mock_driver():
        yield playwright

    mock_server = SimpleNamespace(start=Mock(), close=Mock(), origin="http://127.0.0.1:4321",
                                  token="tok")
    monkeypatch.setattr(render_module, "ViewerServer", lambda *args: mock_server)
    monkeypatch.setattr(render_module, "_playwright", lambda: mock_driver)
    page.evaluate.side_effect = ["ANGLE (SwiftShader)", None]

    out_paths = render_module.render(
        prep_lite, tmp_path, tmp_path / "renders", views=("iso",), section_max_y=max_y_l,
    )
    assert [p.name for p in out_paths] == ["cave-iso.png", "cave-horizontal-section.png"]
    assert all(p.read_bytes() == b"png-bytes" for p in out_paths)

    with pytest.raises(BlueprintError, match="section_max_y"):
        render_module.render(prep_lite, tmp_path, tmp_path / "renders", section_max_y=999)
