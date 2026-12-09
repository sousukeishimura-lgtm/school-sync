# school-sync

Classi・ロイロノートから課題・行事・お知らせを巡回し、Google カレンダーへ冪等に同期するツールです（Muse VM / macOS 両対応）。

## 構成
- `fetch_school.js`: Playwright による 0 トークン巡回（`data/raw_scrape.json`, `data/school_raw.txt` を出力）
- `sync_planner.py`: 統一ウィンドウ・安定 ID・ドリフト検知・曖昧一致マージによる差分プラン生成
- `prompt.md`: `agy -p` 用の最小権限・省トークン同期指示
- `run_daily.sh`: `fetch_school.js` → 変更判定（未変更時は `agy` を呼ばず 0 トークン終了）→ `agy -p` → 3 行サマリー出力

## セットアップ手順
1. `.env` を設定する（`.env.example` を参照）：
   ```bash
   cp -n .env.example .env
   chmod 600 .env
   ```
   `CLASSI_ID` / `CLASSI_PASS`（および独自ログインを使う場合は `LOILO_SCHOOL_ID` / `LOILO_ID` / `LOILO_PASS`）を設定します。
2. ロイロノートが Google / Microsoft SSO の場合は永続セッションを保存する：
   ```bash
   npm run login:loilo
   ```
3. 疎通スモークテスト・手動同期：
   ```bash
   npm run smoke
   ./run_daily.sh --force
   ```
4. macOS の定期巡回（毎日 06:00 / 21:30 JST）を有効化する場合：
   ```bash
   launchctl bootout "gui/$(id -u)/com.sousuke.school-calendar-sync" 2>/dev/null || true
   cp launchd/com.sousuke.school-sync.plist ~/Library/LaunchAgents/
   plutil -lint ~/Library/LaunchAgents/com.sousuke.school-sync.plist
   launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.sousuke.school-sync.plist
   launchctl enable "gui/$(id -u)/com.sousuke.school-sync"
   ```

## テスト
```bash
npm test
```
