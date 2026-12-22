"""人間作品とのブラインド比較用匿名パッケージと対応表を生成する。"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import struct
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_TEXT_CHUNKS = frozenset({b"tEXt", b"zTXt", b"iTXt"})
GENERIC_NAMES = frozenset({
    "iso", "front", "top", "horizontal-section", "a", "b", "png", "image", "images",
})
FORBIDDEN_WORDS = (
    "blinding-key",
    "generated",
    "human",
    "mc-blueprint",
    "mcblueprint",
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def strip_png_text_metadata(raw: bytes) -> bytes:
    """PNGのテキストメタデータチャンク(tEXt/zTXt/iTXt)を除去する。"""
    if not raw.startswith(PNG_SIGNATURE):
        raise ValueError("有効なPNGファイルではありません")
    out = bytearray(PNG_SIGNATURE)
    pos = len(PNG_SIGNATURE)
    total = len(raw)
    while pos < total:
        if pos + 12 > total:
            raise ValueError("PNGチャンクが途中で終了しています")
        length = struct.unpack(">I", raw[pos:pos + 4])[0]
        chunk_type = raw[pos + 4:pos + 8]
        end = pos + 12 + length
        if end > total:
            raise ValueError("PNGチャンク長が不正です")
        if chunk_type not in PNG_TEXT_CHUNKS:
            out.extend(raw[pos:end])
        pos = end
        if chunk_type == b"IEND":
            break
    return bytes(out)


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _load_cases_index(cases_path: Path) -> tuple[dict[str, dict[str, Any]], str]:
    raw = cases_path.read_bytes()
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict) or not isinstance(doc.get("cases"), list):
        raise ValueError("casesFile の形式が不正です")
    index = {}
    for entry in doc["cases"]:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            index[entry["id"]] = entry
    return index, sha256_bytes(raw)


def _collect_forbidden_tokens(pairs: list[dict[str, Any]], case_ids: set[str]) -> list[str]:
    tokens: set[str] = set()
    for pair in pairs:
        for side in ("generated", "human"):
            entry = pair[side]
            source_path = entry.get("sourcePath")
            if isinstance(source_path, str) and source_path.strip():
                p = Path(source_path)
                for candidate in (source_path, p.name, p.stem):
                    if candidate.lower() not in GENERIC_NAMES and candidate not in case_ids:
                        tokens.add(candidate)
            for img_path in entry["images"].values():
                p = Path(img_path)
                for candidate in (str(img_path), p.name, p.stem):
                    if candidate.lower() not in GENERIC_NAMES and candidate not in case_ids:
                        tokens.add(candidate)
            attribution = entry.get("attribution")
            if isinstance(attribution, dict):
                for key in ("author", "url"):
                    val = attribution.get(key)
                    if isinstance(val, str) and val.strip():
                        tokens.add(val.strip())
    return sorted(t for t in tokens if len(t) >= 2)


def _verify_no_leakage(out_dir: Path, forbidden_tokens: list[str]) -> None:
    for path in sorted(out_dir.rglob("*")):
        rel = path.relative_to(out_dir).as_posix()
        rel_lower = rel.lower()
        for word in FORBIDDEN_WORDS:
            if word in rel_lower:
                raise ValueError(f"匿名配布物のパスに識別語が混入しています: {rel}")
        if path.is_file() and path.suffix.lower() in (".json", ".md", ".txt"):
            text = path.read_text(encoding="utf-8")
            text_lower = text.lower()
            for word in FORBIDDEN_WORDS:
                if re.search(rf"\b{re.escape(word)}\b", text_lower):
                    raise ValueError(f"匿名配布物に識別語 '{word}' が混入しています: {rel}")
            for token in forbidden_tokens:
                if token in text or token.lower() in text_lower:
                    raise ValueError(f"匿名配布物に元識別情報 '{token}' が混入しています: {rel}")


def _render_markdown_sheet(package_id: str, cases: list[dict[str, Any]]) -> str:
    lines = [
        f"# ブラインド比較 採点シート ({package_id})",
        "",
        "## 採点手順",
        "",
        "- 各課題について候補 A と候補 B の画像を比較し、"
        "`score-sheet.json` に採点を記入してください。",
        "- 優劣 (`preference`): `A` / `B` / `tie`（同等）のいずれかを選択してください。",
        "- 外観 (`appearance`)・内部 (`interior`): 各 1〜5 点"
        "（1: 大きな問題あり、3: 概ね満たす、5: 一貫して細部まで明瞭）。",
        "- 必須条件 (`requirementsMet`): 各条件について "
        "`pass` / `fail` / `unknown` を記録してください。",
        "",
    ]
    for idx, case in enumerate(cases, start=1):
        lines.append(f"## {idx}. {case['caseId']}")
        lines.append("")
        lines.append(f"- 課題: {case['task']}")
        lines.append("- 必須条件:")
        for req in case["requirements"]:
            lines.append(f"  - {req}")
        lines.append("")
        lines.append("| 視点 | 候補 A | 候補 B |")
        lines.append("| --- | --- | --- |")
        views = sorted(case["images"]["A"].keys())
        for view in views:
            rel_a = case["images"]["A"][view]
            rel_b = case["images"]["B"][view]
            lines.append(f"| {view} | ![A-{view}]({rel_a}) | ![B-{view}]({rel_b}) |")
        lines.append("")
    return "\n".join(lines)


def prepare_package(
    manifest_path: Path,
    out_dir: Path,
    key_out: Path,
    *,
    seed: int = 42,
    repo_root: Path = REPO_ROOT,
) -> dict[str, Any]:
    out_resolved = out_dir.resolve()
    key_resolved = key_out.resolve()
    if _is_within(out_resolved, repo_root):
        raise ValueError(
            "NFR9違反: ブラインド比較の匿名画像パッケージはリポジトリ外へ出力してください"
        )
    if _is_within(key_resolved, out_resolved):
        raise ValueError("対応表(blinding-key.json)は配布パッケージ外へ分離保存してください")

    manifest_raw = manifest_path.read_bytes()
    manifest = json.loads(manifest_raw.decode("utf-8"))
    if not isinstance(manifest, dict) or manifest.get("schemaVersion") != 1:
        raise ValueError("manifest は schemaVersion=1 のJSONオブジェクトが必要です")
    package_id = manifest.get("packageId")
    if not isinstance(package_id, str) or not package_id.strip():
        raise ValueError("manifest.packageId が必要です")
    pairs = manifest.get("pairs")
    if not isinstance(pairs, list) or not pairs:
        raise ValueError("manifest.pairs は1件以上の配列が必要です")

    cases_index: dict[str, dict[str, Any]] = {}
    cases_file_info: dict[str, str] | None = None
    if manifest.get("casesFile"):
        cases_path = Path(manifest["casesFile"])
        if not cases_path.is_absolute():
            candidate = (manifest_path.parent / cases_path).resolve()
            cases_path = candidate if candidate.is_file() else (repo_root / cases_path).resolve()
        cases_index, cases_sha = _load_cases_index(cases_path)
        cases_file_info = {"path": str(manifest["casesFile"]), "sha256": cases_sha}

    rng = random.Random(seed)
    out_resolved.mkdir(parents=True, exist_ok=True)
    images_root = out_resolved / "images"
    images_root.mkdir(parents=True, exist_ok=True)

    seen_cases: set[str] = set()
    ballot_cases: list[dict[str, Any]] = []
    key_pairs: list[dict[str, Any]] = []

    for index, pair in enumerate(pairs):
        if not isinstance(pair, dict):
            raise ValueError(f"pairs[{index}] はオブジェクトが必要です")
        case_id = pair.get("caseId")
        if not isinstance(case_id, str) or not case_id or case_id in seen_cases:
            raise ValueError(f"pairs[{index}].caseId は重複しない文字列が必要です")
        seen_cases.add(case_id)

        ref = cases_index.get(case_id, {})
        task = pair.get("task") or ref.get("task")
        requirements = pair.get("requirements") or ref.get("requirements")
        if not isinstance(task, str) or not task.strip():
            raise ValueError(f"{case_id}: task が必要です")
        if not isinstance(requirements, list) or not requirements:
            raise ValueError(f"{case_id}: requirements が必要です")

        gen = pair.get("generated")
        hum = pair.get("human")
        if not isinstance(gen, dict) or not isinstance(hum, dict):
            raise ValueError(f"{case_id}: generated と human が必要です")
        gen_images = gen.get("images")
        hum_images = hum.get("images")
        if not isinstance(gen_images, dict) or not isinstance(hum_images, dict) or not gen_images:
            raise ValueError(f"{case_id}: 両側の images が必要です")
        if set(gen_images.keys()) != set(hum_images.keys()):
            raise ValueError(f"{case_id}: 生成側と人間側で視点一覧が一致しません")

        slots = ["generated", "human"]
        rng.shuffle(slots)
        mapping = {"A": slots[0], "B": slots[1]}
        side_to_slot = {slots[0]: "A", slots[1]: "B"}

        case_img_dir = images_root / case_id
        case_img_dir.mkdir(parents=True, exist_ok=True)
        anon_images: dict[str, dict[str, str]] = {"A": {}, "B": {}}
        side_image_hashes: dict[str, dict[str, dict[str, str]]] = {"generated": {}, "human": {}}

        for side_name, side_data in (("generated", gen), ("human", hum)):
            slot = side_to_slot[side_name]
            for view in sorted(side_data["images"].keys()):
                src_path = Path(side_data["images"][view])
                if not src_path.is_absolute():
                    src_path = (manifest_path.parent / src_path).resolve()
                if not src_path.is_file():
                    raise ValueError(f"{case_id}: 画像ファイルが見つかりません: {src_path}")
                cleaned = strip_png_text_metadata(src_path.read_bytes())
                dest_rel = f"images/{case_id}/{slot}-{view}.png"
                dest_path = out_resolved / dest_rel
                dest_path.write_bytes(cleaned)
                anon_images[slot][view] = dest_rel
                side_image_hashes[side_name][view] = {
                    "anonymousPath": dest_rel,
                    "sha256": sha256_bytes(cleaned),
                }

        ballot_cases.append({
            "caseId": case_id,
            "task": task,
            "requirements": list(requirements),
            "images": anon_images,
            "preference": None,
            "appearance": {"A": None, "B": None},
            "interior": {"A": None, "B": None},
            "requirementsMet": {
                "A": {req: "unknown" for req in requirements},
                "B": {req: "unknown" for req in requirements},
            },
            "rationale": "",
        })

        key_pairs.append({
            "caseId": case_id,
            "scale": pair.get("scale"),
            "seed": pair.get("seed"),
            "mapping": mapping,
            "display": pair.get("display") or ref.get("display"),
            "generated": {
                "sourcePath": gen.get("sourcePath"),
                "sourceSha256": gen.get("sourceSha256"),
                "images": side_image_hashes["generated"],
            },
            "human": {
                "sourcePath": hum.get("sourcePath"),
                "sourceSha256": hum.get("sourceSha256"),
                "attribution": hum.get("attribution"),
                "images": side_image_hashes["human"],
            },
        })

    key_doc: dict[str, Any] = {
        "schemaVersion": 1,
        "recordType": "blind-comparison-key",
        "packageId": package_id,
        "blindingSeed": seed,
        "casesFile": cases_file_info,
        "pairs": key_pairs,
    }
    key_bytes = (json.dumps(key_doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    key_resolved.parent.mkdir(parents=True, exist_ok=True)
    key_resolved.write_bytes(key_bytes)
    key_sha = sha256_bytes(key_bytes)

    sha_path = key_resolved.with_suffix(key_resolved.suffix + ".sha256")
    sha_path.write_text(f"{key_sha}  {key_resolved.name}\n", encoding="utf-8", newline="\n")

    score_sheet = {
        "schemaVersion": 1,
        "recordType": "blind-comparison-ballot",
        "packageId": package_id,
        "blindingKeySha256": key_sha,
        "evaluator": {
            "evaluatorId": "",
            "group": "experienced",
            "experienceBasis": "",
        },
        "cases": ballot_cases,
    }
    (out_resolved / "score-sheet.json").write_text(
        json.dumps(score_sheet, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (out_resolved / "score-sheet.md").write_text(
        _render_markdown_sheet(package_id, ballot_cases),
        encoding="utf-8",
        newline="\n",
    )

    forbidden_tokens = _collect_forbidden_tokens(pairs, seen_cases)
    _verify_no_leakage(out_resolved, forbidden_tokens)

    return {
        "packageId": package_id,
        "outDir": str(out_resolved),
        "keyPath": str(key_resolved),
        "keySha256Path": str(sha_path),
        "keySha256": key_sha,
        "pairCount": len(key_pairs),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="ブラインド比較用の匿名画像パッケージと分離対応表を生成する。"
    )
    parser.add_argument("manifest", type=Path, help="比較ペアを定義したmanifest JSON")
    parser.add_argument(
        "--out-dir", type=Path, required=True, help="匿名パッケージ出力先（リポジトリ外）",
    )
    parser.add_argument(
        "--key-out", type=Path, required=True, help="対応表(blinding-key.json)の保存先",
    )
    parser.add_argument("--seed", type=int, default=42, help="A/B割当の乱数シード（既定: 42）")
    args = parser.parse_args(argv)
    try:
        result = prepare_package(args.manifest, args.out_dir, args.key_out, seed=args.seed)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
