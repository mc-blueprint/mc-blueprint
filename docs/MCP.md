# v2 MCP サーバー

公式 Python SDK の FastMCP を使い、同じ 5 ツールをローカルと専有 HTTP で提供する。
通常はクライアントの起動コマンドに `mcblueprint mcp` を指定する。既定の stdio はポートを開かない。

専有 HTTP ではサーバーの環境変数 `MCBLUEPRINT_MCP_TOKEN` にトークンを設定してから起動する。
別の環境変数を使うときは `--bearer-token-env` にその名前を指定する。

```sh
mcblueprint mcp --transport streamable-http --state-dir .mcblueprint/state --export-dir .mcblueprint/exports
```

接続先は既定で `http://127.0.0.1:8000/mcp`。全リクエストに `Authorization: Bearer <token>` が必要で、
本文は 2 MiB まで。外部接続には TLS 終端または保護されたトンネルを用いる。
保存先にはサーバー専用のディレクトリを指定する。トークンを共有するクライアントは同じビルドと出力を扱える。

## 作業例

1. `search_blocks` に `{"text":"stone","limit":3}` を渡す。既定版は 26.4.1。ファンタジー系は既定で除外する。
2. `apply_scene` に次を渡す。更新時は応答の `buildId` と最新の `revision` を `expectedRevision` に使う。

   ```json
   {
     "buildId": "house",
     "expectedRevision": 0,
     "nodes": [
       {"type":"fill","nodeId":"floor","from":[0,0,0],"to":[4,0,4],"block":"minecraft:stone"},
       {"type":"set","nodeId":"rug","position":[1,3,1],"block":"minecraft:red_carpet"}
     ]
   }
   ```

3. `apply_repairs` の `decisions` に、返された違反の `violationGroupId` と選んだ候補の `optionId` を組にして渡す。
   取り消しは `{"removePatchId":"対象の修復ID"}`。更新後に `remainingViolationGroups` を確認する。
4. `inspect_and_render` に `{"buildId":"house","modes":["y_slices","render"],"yLevels":[2],"views":["front"]}` を渡す。
   PNG には [viewer のアセット](VIEWER_BUNDLE.md)、render 追加依存と `mcblueprint render --setup` が必要。
   照明は既定の `inspection` と `vanilla` から選べる。
5. `export_schematic` に `{"buildId":"house","outputName":"house","formats":[".schem",".litematic",".scene.json.gz"]}` を渡す。
   未解決の違反がある場合は既定で拒否する。stdio はファイルパス、HTTP は取得用のリソース URI を返す。

`buildId` と `outputName` は英数字、ハイフン、下線で 1〜96 文字とし、Windows の予約名は使用できない。
現在状態は状態ルートの `builds/<buildId>/state.json` に保存する。競合時は `REVISION_CONFLICT` の現在版と要約を確認する。
差分編集は `apply_scene` に `"mode":"patch"` と `patchOps` 配列を渡す。各要素は `op`（upsert、replace、remove）、
`nodeId`、削除以外では `node` を含む。対象ノードを編集・削除すると関連する修復は失効する。

## 参照リソース

- `blueprint://catalog/versions`、`blueprint://catalog/policies`、`blueprint://catalog/tags` で対応版、物理ポリシー、世界観タグを確認できる。
- `blueprint://catalog/scene-ir` で Scene IR v2 のノード種別、必須・任意キー、`terrain_decl.kind` などの列挙値、5 段合成順（`stage`）と Stage 2 水域合成ガイドを確認できる。
- `blueprint://patterns/styles/japanese` と `blueprint://patterns/idioms/japanese` の末尾は medieval、modern にも変更できる。
  イディオムは window などの部位名でも参照できる。
- イディオムの出典は [mc-blueprint-patterns の idioms](https://github.com/mc-blueprint/mc-blueprint-patterns/tree/fc5b6743238e3457fb25fc9a041ce51a4242cac2/idioms)。
  v1 の patterns と分けて同梱する。Minecraft のアセットは含まない。
