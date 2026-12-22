# Issue #244 NFR2/NFR3 基準端末性能測定記録

G 確定配色パック v1.0.0（`packSha256: 0da3e4e10397...`）・語彙・lock と H 確定 patterns を固定した commit `46b5e6f`（`mc-blueprint 0.1.0`）について、D68 / NFR1 想定端末相当の Linux VM 上で他の負荷と競合しない完全直列実行で NFR2・NFR3 を測定した。

生値・全試行の 4 種 hash（配置・指標・構造化診断・展開 scene）・段開始時刻と RSS・分離 cProfile は [nfr-244-gce.json](nfr-244-gce.json) に保存した。

## 測定環境（NFR1 相当基準端末）

| 項目 | 値 |
| --- | --- |
| OS / Kernel | Ubuntu 24.04.5 LTS / Linux 7.0.0-1021-gcp (x86_64) |
| CPU | AMD EPYC 7B13（4 物理コア / 8 論理 CPU） |
| 物理メモリ | 8,317,513,728 bytes（約 7.75 GiB、Swap 0 B） |
| GPU | なし（ヘッドレス計算 VM、3D viewer 表示は未評価） |
| Python / 依存 | Python 3.12.3 (CPython)、numpy 2.5.5、pyfastnoiselite 0.0.7、nbtlib 2.0.4、jsonschema 4.26.0、PyYAML 6.0.5 |
| 実装 / 配色 | `commit: 46b5e6f0d3366643d0e62bc92735708a28d1d444`、`colorpack: 1.0.0`、`lockHash: b9bea5e66c81...`、`dataHash: 1097f97b2a64...` |

## 計測境界と合否基準

- 対象：`evaluation/cases/large-scale.json` の全 12 ケース × medium（`64×48×64`）/ huge（`256×128×256`）の 24 条件（seed 42、1.21.11、schem）と、H01 対照の `house` / `tower` × medium / large の 4 条件（計 28 条件）。
- 実行方式：各条件を独立した Python 子プロセスで 3 回直列実行（計 84 試行）。他ジョブ・ビルド・テストと並行させない。
- 時間境界：親プロセスから子プロセス起動〜`make` 完了（成果物・scene・run 確定）〜worker JSON 出力までの壁時計時間。4 種 hash 照合と出力セル数確認は計時外。
- メモリ境界：Linux `/proc/self/status` の `VmHWM` による子プロセス全体のピーク RSS（段開始時の瞬間値は `VmRSS`）。
- 要件（緩和なし）：
  - **NFR2**：`medium <= 10.0 秒`、`huge <= 120.0 秒`（3 試行中央値、および全試行で品質合格 `code=0`・4 種 hash 一致）
  - **NFR3**：プロセス全体ピーク RSS `<= 2 GiB`（2,147,483,648 bytes。10 進 2 GB = 2,000,000,000 bytes も併記）

## 総合判定（D68 に基づく厳密判定）

| 項目 | 判定 | 根拠 |
| --- | --- | --- |
| 品質合格・決定性（全 28 条件×3 反復） | **合格** | 全 84 試行が終了コード 0（`status=passed`）、全 28 条件で反復間の 4 種 hash が完全一致 |
| **NFR3**（ピーク RSS <= 2 GiB） | **合格** | H12 最大 `town-medieval-huge` 176.6 MiB（上限の 8.6%）、対照含む最大 `tower-large` 252.1 MiB（12.3%）。10 進 2 GB 基準でも全件合格 |
| **NFR2 huge**（<= 120.0 秒） | **合格** | H12 全 12 条件すべて達成（58.158 秒 〜 93.725 秒、全 36 試行とも 120 秒以下） |
| **NFR2 medium**（<= 10.0 秒） | **未達** | H12 12 条件中 10 条件合格・**2 条件未達**（`castle-medieval-medium` 14.959 秒、`town-medieval-medium` 16.266 秒）。H01 対照 `tower-medium` 18.070 秒も未達 |
| **H マイルストーン NFR 総合** | **未達（H 未完了）** | D68 に従い、NFR2 medium に未達が残るため要件を緩和せず未達・H 未完了として記録する |

## 全 28 条件の実測値（3 反復中央値・最大ピーク RSS）

### H12 固定大規模ケース（24 条件）

| ケース | 規模 | 中央値（秒） | 最小〜最大（秒） | 最大ピーク RSS（MiB） | NFR2 判定 | NFR3 判定 |
| --- | --- | ---: | ---: | ---: | --- | --- |
| `castle-medieval` | medium | 14.959 | 14.917–15.100 | 126.6 | **未達（+4.959s）** | 合格 |
| `castle-medieval` | huge | 82.731 | 82.436–82.919 | 164.0 | 合格 | 合格 |
| `terrain-mountain-flat-no-erosion` | medium | 2.478 | 2.464–2.480 | 88.1 | 合格 | 合格 |
| `terrain-mountain-flat-no-erosion` | huge | 74.568 | 74.194–75.134 | 113.4 | 合格 | 合格 |
| `terrain-mountain-flat-eroded` | medium | 2.482 | 2.474–2.497 | 88.0 | 合格 | 合格 |
| `terrain-mountain-flat-eroded` | huge | 74.764 | 74.203–74.875 | 113.3 | 合格 | 合格 |
| `terrain-mountain-relief-no-erosion` | medium | 2.492 | 2.484–2.507 | 88.1 | 合格 | 合格 |
| `terrain-mountain-relief-no-erosion` | huge | 77.705 | 77.515–77.710 | 113.3 | 合格 | 合格 |
| `terrain-mountain-relief-eroded` | medium | 4.915 | 4.897–4.917 | 88.2 | 合格 | 合格 |
| `terrain-mountain-relief-eroded` | huge | 81.057 | 80.823–81.282 | 113.2 | 合格 | 合格 |
| `terrain-island-flat-no-erosion` | medium | 2.198 | 2.187–2.213 | 87.9 | 合格 | 合格 |
| `terrain-island-flat-no-erosion` | huge | 67.613 | 67.590–67.714 | 113.4 | 合格 | 合格 |
| `terrain-island-flat-eroded` | medium | 2.199 | 2.195–2.204 | 88.0 | 合格 | 合格 |
| `terrain-island-flat-eroded` | huge | 67.561 | 67.442–67.925 | 113.4 | 合格 | 合格 |
| `terrain-island-relief-no-erosion` | medium | 2.423 | 2.416–2.433 | 88.1 | 合格 | 合格 |
| `terrain-island-relief-no-erosion` | huge | 77.472 | 77.141–77.487 | 113.3 | 合格 | 合格 |
| `terrain-island-relief-eroded` | medium | 4.724 | 4.706–4.758 | 88.1 | 合格 | 合格 |
| `terrain-island-relief-eroded` | huge | 79.389 | 79.149–80.412 | 113.4 | 合格 | 合格 |
| `town-medieval` | medium | 16.266 | 16.240–16.316 | 124.0 | **未達（+6.266s）** | 合格 |
| `town-medieval` | huge | 93.725 | 93.686–95.725 | 176.6 | 合格 | 合格 |
| `cave` | medium | 2.158 | 2.123–2.210 | 90.5 | 合格 | 合格 |
| `cave` | huge | 58.158 | 57.996–58.349 | 110.7 | 合格 | 合格 |
| `underground-city-medieval` | medium | 8.036 | 8.032–8.081 | 111.1 | 合格 | 合格 |
| `underground-city-medieval` | huge | 66.384 | 66.235–66.406 | 127.6 | 合格 | 合格 |

### H01 対照系列（4 条件）

`large`（`128×96×128`）は H01 対照の参考系列であり、NFR2 の medium/huge 閾値は適用しない。

| ケース | 規模 | 中央値（秒） | 最小〜最大（秒） | 最大ピーク RSS（MiB） | NFR2 判定 | NFR3 判定 |
| --- | --- | ---: | ---: | ---: | --- | --- |
| `house-medium` | medium | 4.707 | 4.700–4.711 | 90.3 | 合格 | 合格 |
| `house-large` | large | 14.198 | 14.196–14.244 | 104.6 | 参考系列 | 合格 |
| `tower-medium` | medium | 18.070 | 17.997–18.101 | 119.0 | **未達（+8.070s）** | 合格 |
| `tower-large` | large | 140.393 | 139.807–140.432 | 252.1 | 参考系列 | 合格 |

## 段別時間（3 試行中央値、秒）

`Materialize` 区間は `materialize_plan` に続き `Generate` 開始前の `validate_and_load`（Blueprint スキーマ検証・意味検証）と `_working_budget` を含む。`Generate` は地域生成・Weather・Critic 逐次 consume・出典退避・spool 書込を含む。

| ケース | Resolve | Site/Massing/Detail | Materialize・検証 | Generate | Critic | Export |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `castle-medieval-medium` | 1.775 | 1.681 | **7.211** | 2.908 | 0.820 | 0.211 |
| `town-medieval-medium` | 1.208 | 1.105 | **10.169** | 2.397 | 0.823 | 0.210 |
| `tower-medium` | 0.096 | 2.021 | **7.624** | 3.511 | **4.213** | 0.249 |
| `underground-city-medieval-medium` | 1.004 | 0.885 | 3.198 | 1.697 | 0.665 | 0.220 |
| `castle-medieval-huge` | 2.105 | 2.004 | 10.317 | **43.633** | 18.795 | 5.448 |
| `town-medieval-huge` | 2.290 | 2.170 | 19.660 | **44.641** | 19.466 | 5.301 |
| `underground-city-medieval-huge` | 1.215 | 1.083 | 3.462 | **35.713** | 19.332 | 5.184 |
| `cave-huge` | 0.313 | 0.179 | 0.561 | **32.315** | 19.265 | 5.201 |
| `terrain-mountain-relief-eroded-huge` | 1.528 | 1.431 | 0.344 | **53.441** | 18.459 | 5.480 |

## 分離 cProfile による未達原因と改善余地

通常計時とは別実行で取得した cProfile 値（プロファイラのオーバーヘッドを含むため通常秒数へそのまま換算しない）。

| ケース | cProfile 総計（秒） | 主な支配関数（累積秒 / 呼出回数） |
| --- | ---: | --- |
| `castle-medieval-medium` | 34.51 | `validator.py:validate_schema` 15.400s (1)、`planning.py:plan_buildspec` 6.497s (20)、`materialize.py:materialize_plan` 3.243s (1)、`scene.py:_source_descriptor` 2.230s (1,870)、`pipeline.py:_working_budget` 1.504s (1) |
| `town-medieval-medium` | 41.88 | `validator.py:validate_schema` 24.710s (1)、`planning.py:plan_buildspec` 5.896s (18)、`materialize.py:materialize_plan` 3.065s (1)、`scene.py:_source_descriptor` 2.074s (2,611)、`pipeline.py:_working_budget` 1.504s (1) |
| `tower-medium` | 41.12 | `validator.py:validate_schema` 17.009s (1)、`traversal.py:route` 9.190s (9)、`planning.py:plan_buildspec` 4.780s (1)、`scene.py:_source_descriptor` 3.748s (4,891)、`materialize.py:materialize_plan` 2.676s (1) |
| `castle-medieval-huge` | 159.37 | `critic.py:consume` 52.530s (16)、`support.py:check_support` 51.381s (512)、`generator.py:generate_regions` 24.743s (17)、`validator.py:validate_schema` 22.294s (1)、`scene.py:write_scene` 9.062s (1) |
| `town-medieval-huge` | 194.84 | `critic.py:consume` 51.128s (16)、`support.py:check_support` 50.814s (512)、`validator.py:validate_schema` 47.627s (1)、`generator.py:generate_regions` 25.270s (17)、`scene.py:write_scene` 9.080s (1) |

### 未達の原因と改善余地

1. **最優先ボトルネック：`validator.py:validate_schema`（medium 未達 3 条件すべての最大要因）**
   - 複数棟（城 10 要素・街並み 9 要素）や高層塔（8 階）が生成する多数の Operation 配列に対して、`jsonschema` の汎用 `oneOf` / `if-then` 分岐を全件走査している。
   - `town-medieval-medium` では `Materialize・検証` 区間だけで 10.169 秒（NFR2 上限 10 秒を単独で超過）、cProfile でも `validate_schema` が 59.0% を占める。`castle-medieval-medium` でも 44.6%（区間 7.211 秒）。
   - **改善余地**：Operation の `type` 値ごとに検証対象サブスキーマを直接選択する型別ディスパッチ（エラー内容・順序は完全維持）を導入すれば、スキーマ検証コストを大幅に削減でき、`castle-medieval-medium`（現在 14.959 秒）と `town-medieval-medium`（現在 16.266 秒）の 10 秒以下達成が最も現実的に見込める。
2. **第 2 ボトルネック：`traversal.py:route` と `scene.py:_source_descriptor`（`tower-medium` の残差）**
   - `tower-medium`（18.070 秒）では `Materialize・検証` 7.624 秒に加え、8 階分の階段経路探索を行う `Critic` 区間が 4.213 秒（cProfile `traversal.py:route` 9.190 秒）を占める。
   - **改善余地**：`_SpoolWindow` 経由の立位判定・経路探索の探索枝刈りおよびブロック種別キャッシュ、ならびに `scene.py:_source_descriptor` のキー正規化キャッシュ。
3. **第 3 ボトルネック（huge の余裕拡大・`tower-large` 参考系列）**
   - H12 の `huge` 12 条件はすでに全件 120 秒以下を達成しているが、`critic.py:consume`（約 51–53 秒）と `support.py:check_support`（約 51 秒）が支配的である。
   - **改善余地**：`support.py` でのパレット単位の落下ブロック分類キャッシュ、`critic.py:consume` での役割候補セルの一括抽出。

## 再実行コマンド

```bash
python -X utf8 scripts/evaluate_nfr_244.py --suite nfr --repetitions 3 \
  --record evaluation/records/nfr-244-gce.json \
  --work benchmarks/.tmp/issue-244-nfr
python -X utf8 scripts/evaluate_nfr_244.py --suite profile \
  --case castle-medieval-medium --case town-medieval-medium --case tower-medium \
  --case castle-medieval-huge --case town-medieval-huge \
  --record evaluation/records/nfr-244-gce.json \
  --work benchmarks/.tmp/issue-244-nfr
```
