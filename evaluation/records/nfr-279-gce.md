# Issue #279 NFR2/NFR3 基準端末性能測定記録

Issue #244 の基準端末測定で未達だった NFR2 medium 3 条件（`castle-medieval-medium`、`town-medieval-medium`、`tower-medium`）に対し、スキーマ検証の静的展開・型別ディスパッチ、BFS 経路探索の枝刈り・遅延診断と `_SpoolWindow` キャッシュ改善、出典棟解決と初回計画の再利用を適用した実装（起点 commit `3ad20e5` + Issue #279 最適化、`mc-blueprint 0.1.0`）を、D68 / NFR1 想定端末相当の Linux VM 上で他の負荷と競合しない完全直列実行で再測定した。

生値・全試行の 4 種 hash（配置・指標・構造化診断・展開 scene）・段開始時刻と RSS は [nfr-279-gce.json](nfr-279-gce.json) に保存した。既存の [nfr-244-gce.json](nfr-244-gce.json) / [nfr-244-gce.md](nfr-244-gce.md) は変更せず保全している。

## 測定環境（NFR1 相当基準端末）

| 項目 | 値 |
| --- | --- |
| OS / Kernel | Ubuntu 24.04.5 LTS / Linux 7.0.0-1021-gcp (x86_64) |
| CPU | AMD EPYC 7B13（4 物理コア / 8 論理 CPU） |
| 物理メモリ | 8,317,501,440 bytes（約 7.75 GiB、Swap 0 B） |
| GPU | なし（ヘッドレス計算 VM、3D viewer 表示は未評価） |
| Python / 依存 | Python 3.12.3 (CPython)、numpy 2.5.5、pyfastnoiselite 0.0.7、nbtlib 2.0.4、jsonschema 4.26.0、PyYAML 6.0.5 |
| 実装 / 配色 | `commit: 3ad20e5f5b1af4c19b07f7ffcf7dce41d6abd9a8`（+ Issue #279 差分、`engine_sha256: 7b1f162d5942...`）、`colorpack: 1.0.0`（`packSha256: 0da3e4e10397...`）、`lockHash: b9bea5e66c81...` |

## 総合判定（D68 に基づく厳密判定）

| 項目 | 判定 | 根拠 |
| --- | --- | --- |
| 品質合格・決定性（全 28 条件×3 反復） | **合格** | 全 84 試行が終了コード 0（`status=passed`）、全 28 条件で反復間の 4 種 hash が完全一致 |
| 出力同一性（vs `nfr-244-gce.json`） | **一致** | 全 28 条件で `placement_sha256`・`metrics_sha256` が完全一致（28/28）。`structured_diagnostics_sha256`・`scene_json_sha256` は入力 `spec.yaml` の絶対パス（`--work benchmarks/.tmp/issue-279-nfr`）を含む仕様上ハッシュ値が異なるが、同一パスでの前後比較（代表 3 ケース）で 4 種すべて完全一致を確認済み |
| **NFR3**（ピーク RSS <= 2 GiB） | **合格** | H12 最大 `town-medieval-huge` 173.8 MiB（上限の 8.5%）、対照含む最大 `tower-large` 248.5 MiB（12.1%）。10 進 2 GB 基準でも全件合格 |
| **NFR2 huge**（<= 120.0 秒） | **合格** | H12 全 12 条件すべて達成（58.397 秒 〜 82.850 秒、全 36 試行とも 120 秒以下） |
| **NFR2 medium**（<= 10.0 秒） | **合格** | H12 全 12 条件（最大 `castle-medieval-medium` **7.535 秒**）および H01 対照 2 条件（`house-medium` 3.456 秒、`tower-medium` **8.209 秒**）のすべてが 10.0 秒以下（全試行とも 10.0 秒以下） |
| **H マイルストーン NFR 総合** | **達成** | NFR2（medium / huge）・NFR3 の全基準を緩和なしで達成 |

## 全 28 条件の実測値と Issue #244 との比較（3 反復中央値・最大ピーク RSS）

### H12 固定大規模ケース（24 条件）

| ケース | 規模 | #244 中央値（秒） | #279 中央値（秒） | 変化 | #279 最小〜最大（秒） | 最大ピーク RSS（MiB） | NFR2 判定 | NFR3 判定 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- | --- |
| `castle-medieval` | medium | 14.959 | **7.535** | -49.6% | 7.424–7.567 | 124.4 | **合格** | 合格 |
| `castle-medieval` | huge | 82.731 | 74.305 | -10.2% | 73.886–74.512 | 157.7 | 合格 | 合格 |
| `terrain-mountain-flat-no-erosion` | medium | 2.478 | 2.740 | +10.6% | 2.735–2.937 | 85.1 | 合格 | 合格 |
| `terrain-mountain-flat-no-erosion` | huge | 74.568 | 77.353 | +3.7% | 76.079–77.408 | 109.9 | 合格 | 合格 |
| `terrain-mountain-flat-eroded` | medium | 2.482 | 2.789 | +12.4% | 2.752–2.795 | 85.1 | 合格 | 合格 |
| `terrain-mountain-flat-eroded` | huge | 74.764 | 77.905 | +4.2% | 77.781–78.151 | 109.9 | 合格 | 合格 |
| `terrain-mountain-relief-no-erosion` | medium | 2.492 | 2.874 | +15.3% | 2.706–2.954 | 85.2 | 合格 | 合格 |
| `terrain-mountain-relief-no-erosion` | huge | 77.705 | 81.426 | +4.8% | 81.001–82.773 | 110.3 | 合格 | 合格 |
| `terrain-mountain-relief-eroded` | medium | 4.915 | 4.083 | -16.9% | 4.070–4.083 | 85.1 | 合格 | 合格 |
| `terrain-mountain-relief-eroded` | huge | 81.057 | 82.850 | +2.2% | 82.070–83.186 | 109.2 | 合格 | 合格 |
| `terrain-island-flat-no-erosion` | medium | 2.198 | 2.405 | +9.4% | 2.387–2.440 | 85.2 | 合格 | 合格 |
| `terrain-island-flat-no-erosion` | huge | 67.613 | 71.668 | +6.0% | 69.637–72.906 | 110.7 | 合格 | 合格 |
| `terrain-island-flat-eroded` | medium | 2.199 | 2.479 | +12.7% | 2.452–2.536 | 85.0 | 合格 | 合格 |
| `terrain-island-flat-eroded` | huge | 67.561 | 69.140 | +2.3% | 68.668–69.322 | 110.6 | 合格 | 合格 |
| `terrain-island-relief-no-erosion` | medium | 2.423 | 2.703 | +11.5% | 2.688–2.704 | 85.3 | 合格 | 合格 |
| `terrain-island-relief-no-erosion` | huge | 77.472 | 79.136 | +2.1% | 79.100–80.001 | 110.9 | 合格 | 合格 |
| `terrain-island-relief-eroded` | medium | 4.724 | 3.824 | -19.1% | 3.797–3.936 | 85.1 | 合格 | 合格 |
| `terrain-island-relief-eroded` | huge | 79.389 | 80.405 | +1.3% | 79.941–81.572 | 110.9 | 合格 | 合格 |
| `town-medieval` | medium | 16.266 | **6.392** | -60.7% | 6.362–6.485 | 120.9 | **合格** | 合格 |
| `town-medieval` | huge | 93.725 | 74.133 | -20.9% | 74.127–74.391 | 173.8 | 合格 | 合格 |
| `cave` | medium | 2.158 | 2.357 | +9.2% | 2.234–2.578 | 87.4 | 合格 | 合格 |
| `cave` | huge | 58.158 | 58.397 | +0.4% | 57.906–58.466 | 111.2 | 合格 | 合格 |
| `underground-city-medieval` | medium | 8.036 | 4.979 | -38.0% | 4.892–4.980 | 108.8 | 合格 | 合格 |
| `underground-city-medieval` | huge | 66.384 | 63.755 | -4.0% | 63.111–63.840 | 125.4 | 合格 | 合格 |

### H01 対照系列（4 条件）

| ケース | 規模 | #244 中央値（秒） | #279 中央値（秒） | 変化 | #279 最小〜最大（秒） | 最大ピーク RSS（MiB） | NFR2 判定 | NFR3 判定 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- | --- |
| `house-medium` | medium | 4.707 | 3.456 | -26.6% | 3.426–3.478 | 87.3 | 合格 | 合格 |
| `house-large` | large | 14.198 | 11.422 | -19.6% | 11.413–11.589 | 101.4 | 参考系列 | 合格 |
| `tower-medium` | medium | 18.070 | **8.209** | -54.6% | 8.191–8.264 | 115.5 | **合格** | 合格 |
| `tower-large` | large | 140.393 | 52.979 | -62.3% | 52.382–52.987 | 248.5 | 参考系列 | 合格 |

## 段別時間（3 試行中央値、秒）

| ケース | Resolve | Site/Massing/Detail | Materialize・検証 | Generate | Critic | Export |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `castle-medieval-medium` | 1.905 | **0.000** | **2.072** | 2.358 | 0.492 | 0.229 |
| `town-medieval-medium` | 1.324 | **0.000** | **1.900** | 1.913 | 0.478 | 0.221 |
| `tower-medium` | 0.103 | 2.276 | **1.747** | 2.708 | **0.662** | 0.271 |
| `underground-city-medieval-medium` | 1.073 | 0.000 | 1.061 | 1.600 | 0.469 | 0.238 |
| `castle-medieval-huge` | 2.299 | 0.000 | 2.718 | 45.364 | 17.578 | 5.705 |
| `town-medieval-huge` | 2.466 | 0.000 | 4.088 | 44.010 | 17.534 | 5.475 |
| `terrain-mountain-relief-eroded-huge` | 1.613 | 0.000 | 0.470 | 57.005 | 17.636 | 5.713 |
