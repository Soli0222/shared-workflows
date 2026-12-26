# shared-workflows

- アプリのリリース、イメージ公開、Helm チャート検証・公開に使う reusable workflow を管理する。公開用は `workflow_call` のみ。このリポジトリ自身の CI は `.github/workflows/test.yaml` に分ける。
- 呼び出し元はタグで固定している。inputs・secrets・outputs、必要な権限、job ID・名前、失敗や skip の挙動を変える前に、既存の呼び出し元との互換性を確認する。契約を変える場合は対応するテストと README の利用例も更新する。公開済みのタグは移動しない。
- `README.md` は利用者向けの仕様・呼び出し例と、[ローカル検証手順](README.md#テスト)の入口。このファイルには作業時の注意点だけを書く。

## ローカル検証

リポジトリのルートで実行する。テストの前提ツールと全コマンドは README を参照。

- chart-guard: `bash tests/chart-guard/extract.sh && bash tests/chart-guard/setup.sh && bash tests/chart-guard/cases.sh`
- その他のケース: 対象の `tests/<suite>/cases.py` を `python3` で実行する。
- workflow とシェルの lint: `lefthook run pre-commit --all-files`（`actionlint`、`shellcheck`）。
