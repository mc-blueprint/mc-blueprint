# v2 同一親モデル比較評価レポート: issue-303-v2-comparison-gemini4

- 生成日時 (UTC): `2026-12-24T03:41:40Z`
- 親モデル: `gemini-4-neon`
- effort: `default`
- 総合判定: **未達 (failed)**
- 備考: GCP Vertex AI (gemini-4-neon, effort=default) 実測比較実験。ユーザー目視評価反映済み（建築 3 課題通過・山岳地形不通過）。

## 消費実績サマリ

- 総 API 呼出数: `52`
- 総入力トークン: `978231`
- 総出力トークン（思考含む）: `382091`（うち思考トークン: `222812`）
- 総キャッシュ入力トークン: `638272`
- 総画像トークン: `0`
- 総推定費用: `$7.704332 USD (estimated)`
- 実使用 modelVersion: `gemini-4-neon`

## 成功基準判定（requirements.md §4）

| 基準 | 判定 | 内容 |
| --- | --- | --- |
| 世界観不整合ブロック混入 0 件 | 達成 (passed) | 全 4 課題で世界観不整合ブロック混入 0 件を確認。 |
| 反復ずれ 0 件 | 未達 (failed) | 反復ずれが検出されました: {'medieval_tower': 1489} |
| 対象 PhysicsPolicy 物理違反 0 件 | 未達 (failed) | 物理違反が検出されました: {'mountain_terrain': 1} |
| 宣言サイズと実寸の整合 | 達成 (passed) | 全 4 課題で宣言サイズ整合を確認。 |
| 直接 Blueprint JSON 比での出力トークン大幅削減 | 未確定 (pending) | 実測トークン未取得の課題があるため未確定です: ['medieval_tower'] |
| 目視品質優位（v1 make 優位・直接 JSON 同等以上） | 未達 (failed) | 目視品質基準を満たさない課題があります: ['mountain_terrain'] |

## 課題別・経路別メトリクス

| 課題 | 経路 | 成功 | 世界観不整合(セル) | 物理違反(G/セル) | 反復ずれ | サイズ不整合 | 出力ブロック数 | 入力/出力(思考)トークン | 往復 | 所要(ms) | 推定費用(USD) | 計測区分 |
| --- | --- | --- | ---: | ---: | ---: | --- | ---: | --- | ---: | ---: | ---: | --- |
| `japanese_house` | `v1_make` | NG | - | - | - | - | - | 11708 / 23558(10472) | 2 | 207406.0 | 0.3885 | `measured` |
| `japanese_house` | `v1_direct_json` | OK | 0 | 0/0 | 0 | OK | 1195 | 778 / 39901(31401) | 1 | 361031.0 | 0.6008 | `measured` |
| `japanese_house` | `v2_mcp` | OK | 0 | 0/0 | 0 | OK | 989 | 220980 / 27755(16733) | 8 | 286594.0 | 0.7028 | `measured` |
| `medieval_tower` | `v1_make` | NG | - | - | - | - | - | 7678 / 10253(8782) | 2 | 117782.0 | 0.1768 | `measured` |
| `medieval_tower` | `v1_direct_json` | NG | - | - | - | - | - | 35373 / 41806(30198) | 2 | 382265.0 | 0.7332 | `measured` |
| `medieval_tower` | `v2_mcp` | OK | 0 | 0/0 | 1489 | OK | 2112 | 251728 / 42974(24312) | 8 | 402906.0 | 0.9803 | `measured` |
| `mountain_terrain` | `v1_make` | NG | - | - | - | - | - | 8948 / 10488(9151) | 2 | 101203.0 | 0.1842 | `measured` |
| `mountain_terrain` | `v1_direct_json` | OK | 0 | 0/0 | 0 | OK | 29695 | 39142 / 56205(30248) | 2 | 486109.0 | 0.9605 | `measured` |
| `mountain_terrain` | `v2_mcp` | OK | 0 | 1/1 | 0 | OK | 26546 | 103265 / 18900(10499) | 8 | 201532.0 | 0.4211 | `measured` |
| `medieval_castle` | `v1_make` | NG | - | - | - | - | - | 12759 / 14028(11076) | 2 | 144781.0 | 0.2487 | `measured` |
| `medieval_castle` | `v1_direct_json` | OK | 0 | 3/178 | 2241 | OK | 21140 | 756 / 46045(29692) | 1 | 410969.0 | 0.6929 | `measured` |
| `medieval_castle` | `v2_mcp` | OK | 0 | 0/0 | 0 | OK | 20523 | 285116 / 50178(10248) | 8 | 444812.0 | 1.1400 | `measured` |

## ユーザー目視評価

| 課題 | 状態 | vs v1 make | vs 直接 Blueprint JSON | 評価者 | メモ |
| --- | --- | --- | --- | --- | --- |
| `japanese_house` | `v2_superior` | `v2_superior` | `v2_superior` | user | ユーザー目視通過 |
| `medieval_tower` | `v2_superior` | `v2_superior` | `v2_superior` | user | ユーザー目視通過（v1 両経路は生成失敗） |
| `mountain_terrain` | `failed` | `tie` | `v1_direct_json_superior` | user | 山岳地形はドーム状になるため不通過 |
| `medieval_castle` | `v2_superior` | `v2_superior` | `v2_superior` | user | ユーザー目視通過（v1 は物理違反 178 セル・反復ずれ 2,241 セル） |
