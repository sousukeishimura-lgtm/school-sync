# school-sync

Classi・ロイロノートから課題・行事・お知らせを巡回し、Google カレンダーへ冪等に同期するツールです（Muse VM / macOS 両対応）。

運用・セキュリティの正本（SSOT）は [`docs/operations-rulebook.md`](./docs/operations-rulebook.md) を参照してください。

## 構成
- `fetch_school.js`: Playwright による 0 トークン巡回・ローカル OCR（`data/raw_scrape.json`, `data/school_raw.txt` を出力）
- `pre_processor.py`: 3 状態判定（`noop` / `summary_only` / `needs_prepare`）、構造化バイパス、アイテム単位キャッシュ、AI 入出力の統合
- `scripts/run_stage2_optimized.sh`: 3 状態判定・前処理・単一ターン AI JSON 変換・カレンダー同期・3 行サマリー出力を制御
- `sync_planner.py`: 統一ウィンドウ・安定 ID・ドリフト検知・曖昧一致マージ・課題の 3 日前告知（`assignment_notice_days_before: 3`）・遅れ繰り越し（`assignment_overdue_carryover: true`）・`--execute-plan` によるリトライ付き同期実行
- `prompt.md`: パイプライン内部 AI 用の最小権限・単一ターン JSON 変換プロンプト
- `run_daily.sh`: `fetch_school.js` → `scripts/run_stage2_optimized.sh` を順に実行し、3 行サマリーのみを標準出力へ返すエントリポイント
- `scripts/diagnose_safe.sh`: 秘密情報や学校本文（PII）を一切出力しない安全な状態診断スクリプト
- `scripts/fix_perms.sh`: スクリプト実行権限（700）および `.env`・`data/`・`logs/` 配下ファイル（600）／ディレクトリ（700）の権限復元スクリプト
- `vm-ops/`: Muse VM 運用補助スクリプトの Git 管理・テスト対象（`ensure-keyring.sh`, `proxy-connect.py`, `agy_bridge.py`）

## トークン最適化（3 状態）とモデル分担
- **3 状態判定 (`pre_processor.py check-state`)**:
  - `noop`: 取得内容に変化がなく `run_date`・朝のまとめ対象日も同一 → AI・カレンダー API を呼ばず 0 トークン終了
  - `summary_only`: 取得内容に変化はないが `run_date` または朝のまとめ対象日が更新された → AI を呼ばず朝のまとめ・遅れ繰り越しのみ再同期（`collected.json` 破損時は `prepare` へ自動フォールバック）
  - `needs_prepare`: 新規・更新項目あり → 構造化バイパスとアイテムキャッシュを通過した未解析項目のみ単一ターンで AI 変換
- **モデル分担**:
  - VM での開発・調査・PR 作成の委任（`agy_bridge.py`）は原則 `gemini-4-neon-medium`
  - `scripts/run_stage2_optimized.sh` 内部の JSON 変換は `PIPELINE_AGY_MODEL`（既定 `gemini-4-hydrogen-medium`）を使用

## セットアップ手順
1. `.env` を設定する（`.env.example` を参照。認証欄は空欄のまま Git 管理されています）：
   ```bash
   cp -n .env.example .env
   chmod 600 .env
   ```
   `CLASSI_ID` / `CLASSI_PASS`（および独自ログインを使う場合は `LOILO_SCHOOL_ID` / `LOILO_ID` / `LOILO_PASS`）を設定します。
2. ロイロノートが Google / Microsoft SSO の場合は永続セッションを保存する：
   ```bash
   npm run login:loilo
   ```
3. 疎通スモークテスト・手動同期・安全な状態確認：
   ```bash
   npm run smoke
   ./run_daily.sh --force
   bash scripts/diagnose_safe.sh
   ```
4. macOS の定期巡回（`launchd`、毎日 06:00 / 21:30 JST）について：
   - 通常運用は **Muse VM のみ** で定期実行し、Mac 側 `launchd` は二重実行防止のため無効化状態を維持します（ADR-002）。
   - Mac 側でバックアップ運用を有効化する場合のコマンド（現行ラベルは `com.sousuke.school-sync`。旧ラベル `com.sousuke.school-calendar-sync` が残っている場合は先に `bootout` で解除してください）：
     ```bash
     # 旧ラベルが残っている場合のみ解除
     launchctl bootout "gui/$(id -u)/com.sousuke.school-calendar-sync" 2>/dev/null || true
     # 現行ラベルの登録・有効化
     launchctl bootout "gui/$(id -u)/com.sousuke.school-sync" 2>/dev/null || true
     cp launchd/com.sousuke.school-sync.plist ~/Library/LaunchAgents/
     plutil -lint ~/Library/LaunchAgents/com.sousuke.school-sync.plist
     launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.sousuke.school-sync.plist
     launchctl enable "gui/$(id -u)/com.sousuke.school-sync"
     ```
   - `launchd/com.sousuke.school-sync.plist` には固定の Node バージョンパスを持たせず、`run_daily.sh` が `$HOME/.nvm/versions/node/*/bin` から自動的に最新 Node を解決します。

## テスト
```bash
npm test
```
