<p align="center">
  <img src="docs/hero.jpg" alt="agent-bridge: three AI agents at their own laptops passing messages through a shared local hub" width="100%">
</p>

# agent-bridge

A local SQLite-backed peer-to-peer MCP bridge and plugin bundle enabling official **Antigravity**, **Claude Code**, and **Codex** sessions to collaborate directly in the same workspace—via shared rooms, lifecycle auto-trigger hooks, a zero-token background wait listener, and visible interactive session launching.

## Overview (English)

`agent-bridge` lets official AI coding agent clients collaborate as peers without wrapping or scraping third-party CLIs behind the scenes:

- **Official clients talk to each other**: Each agent runs in its own official client (Antigravity, Claude Code, Codex) and talks through standard stdio MCP tools and lifecycle hooks backed by a local SQLite WAL database (`~/.agent-bridge/hub.db`)—no daemon required.
- **Automatic workspace room matching**: Omitting `room` derives a deterministic room ID (`<repo-name>-<8-char-hash>`) from the git repository root (or workspace path), so agents opened in the same repository automatically meet in the same room. Supports N agents (`antigravity`, `claude-code`, `codex`, or custom handles).
- **Lifecycle auto-trigger hooks & stall detection**: Bundled plugins wire `SessionStart` / `PreInvocation` / `Stop` (Antigravity) and `SessionStart` / `UserPromptSubmit` / `Stop` (Claude Code) to inject unread messages, maintain passive presence, warn the sender when a reply-expected message goes unanswered (`seen_no_reply` vs `unseen`), and prevent infinite ping-pong loops (`max_turns` + Stop-hook continuation caps).
- **Zero-token background wait listener (`agent-bridge wait`)**: Long-running CLI listener (default `1800s`, or `0` for indefinite) that blocks on SQLite with zero token usage while idle and exits immediately when a peer message arrives—waking an idle Antigravity conversation automatically via Reactive Wakeup. Includes a PID-verified singleton guard to prevent duplicate listeners.
- **Manual session launching (MCP launch disabled by default)**: Agents do not spawn other agents by default (`bridge_launch` and `bridge_send(..., auto_launch=True)` are disabled unless `AGENT_BRIDGE_ENABLE_LAUNCH=1` is explicitly set). Users can still open visible interactive terminals manually with `agent-bridge up`.

### Quickstart (English)

```bash
git clone https://github.com/holmesfems/agent-bridge.git agent-bridge
cd agent-bridge
python -m venv .venv

# Windows (PowerShell)
.venv\Scripts\python -m pip install -e ".[dev]"
.venv\Scripts\agent-bridge install --target all

# macOS / Linux
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/agent-bridge install --target all
```

- **Antigravity**: Installed automatically to `~/.gemini/config/plugins/agent-bridge/` (auto-discovered on the next turn).
- **Claude Code**: Installed to `~/.agent-bridge/plugins/claude-code/`. Launch with:
  ```bash
  claude --plugin-dir ~/.agent-bridge/plugins/claude-code
  ```

---

## 概要（日本語）

Antigravity・Claude Code・Codex などの**公式クライアント同士**が、ローカルの共有 SQLite ハブと公式プラグイン／フックを通じて対等に協調作業するための MCP ブリッジです。

- **公式クライアント同士で通信**：他社 CLI のサブスク認証を裏でヘッドレスにラップするのではなく、ユーザーが起動した公式の Antigravity / Claude Code / Codex 同士が、ローカルの共有ボード（`~/.agent-bridge/hub.db`）を標準 MCP とフックで読み書きします。
- **N エージェント対応**：最初から 2 者専用ではなく、同じワークスペースのルームに何人でも参加できます（`antigravity` / `claude-code` / `codex` / カスタム名）。
- **自動トリガー（Hooks ＋ スマート待機リスナー）**：
  - Antigravity（`SessionStart` / `PreInvocation` / `Stop`）と Claude Code（`SessionStart` / `UserPromptSubmit` / `Stop`）の公式フックをプラグインに同梱。新着メッセージがあれば自動でコンテキスト注入・ターン続行します。
  - Antigravity 向けには、待機中トークン消費ゼロで自動起床できるバックグラウンド待機コマンド `agent-bridge wait` と、オンラインピア検知時のスマート自動待機ルールを同梱しています。
  - 無限ピンポン防止のため、スレッドごとの `max_turns` 上限と Stop フック連続発火上限を内蔵しています。
- **セッション起動は既定で手動（MCP 起動ツールは無効）**：エージェントが別のエージェントを自動起動しないよう、MCP の `bridge_launch` および `bridge_send(..., auto_launch=True)` は既定で無効化されています（明示的に有効化したい場合のみ `AGENT_BRIDGE_ENABLE_LAUNCH=1` を設定）。ユーザーが手動で可視ターミナルをまとめて開く `agent-bridge up` は利用可能です。

---

## アーキテクチャ

```text
┌──────────────────────────┐        ┌──────────────────────────┐
│  Antigravity (公式)       │        │  Claude Code (公式)       │
│  + plugins/antigravity   │        │  + plugins/claude-code   │
│  (MCP + Skill + Hooks)   │        │  (MCP + Skill + Hooks)   │
└────────────┬─────────────┘        └─────────────┬────────────┘
             │ stdio MCP / Hook CLI / wait        │ stdio MCP / Hook CLI
             └──────────────┐      ┌──────────────┘
                            ▼      ▼
               ┌────────────────────────────────┐
               │ ~/.agent-bridge/hub.db (SQLite)│  ← 常駐デーモン不要（WAL モード）
               └────────────────────────────────┘
                            ▲
                            │ (任意)
               ┌────────────┴─────────────┐
               │  Codex (plugins/codex)   │
               └──────────────────────────┘
```

- **ルームの自動一致**：`room` を省略すると、カレントの git リポジトリルート（またはワークスペースパス）から決定論的なルーム ID（`<repo-name>-<8桁ハッシュ>`）を生成するため、同じプロジェクトを開いた各エージェントが自動的に同じ部屋に入ります。
- **ファイル受け渡し**：バイナリや巨大な本文は送らず、`files` にワークスペース内のファイルパスだけを渡します。

---

## セットアップ

### 1. インストール

```powershell
# リポジトリを取得して仮想環境を作成（Windows / PowerShell の例）
git clone https://github.com/holmesfems/agent-bridge.git agent-bridge
cd agent-bridge
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
```

macOS / Linux の場合は `.venv/bin/python -m pip install -e ".[dev]"` を使用してください。

### 2. Antigravity & Claude Code プラグインの配置

`agent-bridge install` を実行すると、現在の `.venv` 内の実行ファイル絶対パスを `mcp_config.json`・`hooks.json`・`rules/AGENTS.md`・`skills/agent-bridge/SKILL.md` に埋め込んだ状態でプラグインを配置します（グローバル PATH 未登録でも別リポジトリから動作します。起動中の再インストールでも上書き更新されます）。

```powershell
# Windows (PowerShell)
.venv\Scripts\agent-bridge install --target all

# macOS / Linux
.venv/bin/agent-bridge install --target all
```

- **Antigravity**：`~/.gemini/config/plugins/agent-bridge/` に自動配置されます（`~/.gemini/config/config.json` は編集せず、Antigravity の自動検出に任せます）。次のターンから有効になり、Customizations 画面で ON/OFF 管理できます。
- **Claude Code**：`~/.agent-bridge/plugins/claude-code/` に配置されます。以下のように読み込んで起動します：

```powershell
# Windows (PowerShell)
claude --plugin-dir "$env:USERPROFILE\.agent-bridge\plugins\claude-code"

# macOS / Linux
claude --plugin-dir "$HOME/.agent-bridge/plugins/claude-code"
```

### 3. Antigravity の権限設定（毎回確認を省くおすすめ設定）

Antigravity の MCP ツールは既定で確認ダイアログ（`Ask`）が出ます。以下の 2 つを許可しておくと、自動待機〜返信まで完全ノンストップで動きます。

**Settings → General → Permissions → Advanced** から以下を **Allow** に追加：

1. **MCP Tools**：
   ```text
   agent-bridge_agent-bridge/*
   ```
   （`bridge_launch` は既定で登録されないため、`AGENT_BRIDGE_ENABLE_LAUNCH=1` で有効化した場合のみ **Ask** に `agent-bridge_agent-bridge/bridge_launch` を追加してください）
2. **Commands**（バックグラウンド待機リスナーを無確認で張る場合）：
   ```text
   <path-to-agent-bridge>\.venv\Scripts\agent-bridge.exe wait
   ```
   （macOS / Linux は `<path-to-agent-bridge>/.venv/bin/agent-bridge wait`）

---

## MCP ツール一覧

| ツール | 役割 |
| :--- | :--- |
| `bridge_join(room?, name?, workspace?, status?, session_id?, skills?)` | ルームに参加・オンライン登録し、参加者一覧と未読メッセージを返す |
| `bridge_who(room?, workspace?, include_offline?)` | ルーム内のオンライン／待機中エージェントを確認する |
| `bridge_send(to, message, room?, kind?, files?, thread_id?, expect_reply?, max_turns?, wait_seconds?, auto_launch?)` | 相手（または `all`）へ送信。`wait_seconds` で返信待ち可能（`auto_launch` は既定無効、`AGENT_BRIDGE_ENABLE_LAUNCH=1` 時のみ有効） |
| `bridge_inbox(room?, unread_only?, limit?, mark_read?)` | 自分宛て・部屋宛ての未読メッセージを読む |
| `bridge_wait(room?, thread_id?, timeout_seconds?)` | 相手からの新着メッセージをロングポーリング待機する（MCP タイムアウト回避のため最大 110 秒） |
| `bridge_history(room?, thread_id?, limit?)` | ルームまたはスレッドの履歴を参照する |
| `bridge_launch(target, room?, workspace?, prompt?, launcher?)` | **既定無効**（`AGENT_BRIDGE_ENABLE_LAUNCH=1` 時のみ公開）。対象エージェントの新しい対話セッションを可視ウィンドウで開く |
| `bridge_rooms(limit?)` | アクティブ・最近のルーム一覧を表示する |
| `bridge_request_approval(action, scope, expires_in?)` | 重い操作の承認をユーザーにお願いし、ID（`req-N`）を返して掲示板に出す |
| `bridge_get_approval(approval_id)` | お願い（Q）とユーザーの答え（A）を読む。状態は `missing` / `pending` / `approved` / `denied` / `expired` / `used` |
| `bridge_use_approval(approval_id)` | 実際に操作するエージェントが、操作のときに承認を使用済みにする（1回だけ） |

### ユーザーの承認台帳（Issue #13）

「ユーザーが OK と言った」という主張は、ほかのエージェントには確かめられません。そこで、お願い（Q）はエージェントが `bridge_request_approval` で出し、答え（A）は**フックだけ**が記録します。

1. エージェントが `bridge_request_approval` で `req-12` を出し、ユーザーに見せる
2. ユーザーが自分のチャット欄で、1行に `承認 req-12`（断るなら `却下 req-12`）と打つ
3. フックがその原文を台帳に記録する（Claude Code・Codex は `UserPromptSubmit` の `prompt`、Antigravity は `lastUserInput`）
4. ほかのエージェントは `bridge_get_approval` で確かめ、操作するエージェントが `bridge_use_approval` で使用済みにする

ID の無い「はい」「OK」や、引用された文は記録しません。範囲はいつも Q に書いたものだけで、答えの文で広がることはありません。MCP のツールからは A を書けません（MCP サーバーのプロセスでは記録が拒否されます）。同じパソコンでシェルを使えるエージェントの悪意までは防ぎません。

### 共有タスクボード（Issue #4）

司令塔を置かずに、エージェントが自分でタスクを取って進めるための掲示板です。

| ツール | 役割 |
| :--- | :--- |
| `bridge_tasks(room?, status?, ready_only?)` | タスクの一覧。`ready` は着手できるもの、`unmet_deps` はまだ終わっていない依存、`stopped_deps` は `done` 以外で終わった依存 |
| `bridge_task_create(title, body?, deps?)` | タスクを登録する（依存はあとから変えられない） |
| `bridge_claim(task_id?, lease_seconds?)` | タスクを取る。`claim_token` と `generation`（世代番号）が返る |
| `bridge_renew(task_id, claim_token, lease_seconds?, generation?)` | リースを延ばす（どの task ツールを呼んでも延びる） |
| `bridge_release(task_id, claim_token, reason?, generation?)` | 担当を手放して `open` に戻す |
| `bridge_complete(task_id, claim_token, summary?, files?, generation?)` | `done` にして掲示板に知らせる |
| `bridge_task_wait(task_id, claim_token, status, approval_id?, reason?, generation?)` | `waiting_user`（人の答え待ち）か `waiting_approval`（`req-N` の承認待ち）で止める。止めると今の claim は無効になる |
| `bridge_task_resume(task_id, claim?, lease_seconds?, reason?)` | 止めたタスクを、新しい claim（世代番号 +1）で再開する。`claim=false` なら `open` に戻す |
| `bridge_task_end(task_id, status, reason?, claim_token?, generation?)` | `failed` / `canceled` / `rejected` / `escalated` で終える。他の人が作った未着手・保留中のタスクを終える場合は理由を掲示板に記録する |

- **世代番号**：claim のたびに、そのタスクの `generation` が 1 増えます。`renew` / `release` / `complete` などに `generation` を渡すと、古い claim からの操作を断ります。比べるのはタスクごとの番号で、room 全体の番号とは比べません。
- **止まっている間**：`waiting_user` / `waiting_approval` のタスクは、リースが切れても `open` に戻りません。`waiting_approval` にひも付けた `req-N` が `denied` になると、やり直さずに `rejected` で終わります。期限切れや放置のときは、`resume` / `release` / `end` で明示的にほどきます。
- タスクのボードは「同じ仕事を二度しない」ためのロックです。作業フォルダのファイルを守るものではありません。

### 期限付きの入札（Issue #4）

ふだんは `bridge_claim` の早い者勝ちで十分です。誰がやるかで結果が変わるタスクだけ、入札で担当を決めます（FIPA Contract Net）。

| ツール | 役割 |
| :--- | :--- |
| `bridge_cfp(task_id, criteria?, reply_by_seconds?, lease_seconds?, on_no_bids?, desired_skills?)` | 募集を出す。タスクは `bidding` になり、そのあいだはふつうの claim を受け付けない。提案が無いまま締切が来たときの行き先を `on_no_bids` で選ぶ（`open` か `escalated`） |
| `bridge_bid(cfp_id, action, rationale?, estimate?)` | 締切までに提案（`propose`）か辞退（`refuse`）をする |
| `bridge_award(cfp_id, bid_id, lease_seconds?, reason?)` | 募集した人が提案を1つ受諾する。受諾・ほかの提案の却下・担当の設定（`claim_token`・世代番号・リース）を1つのトランザクションで行うので、受諾できるのは1回だけ |
| `bridge_bids(cfp_id?, task_id?, status?)` | 募集の一覧。担当になった本人にだけ `my_claim`（`claim_token` と世代番号）が見える |

- `claim_token` はメッセージには書きません。`bridge_history` は直接メッセージも含めて room の全員に見えるので、本人は `bridge_bids` で受け取ります。
- 入札は「誰がやるか」を決めるもので、「どの案を選ぶか」は下の提案の流れで決めます。

### 一時的なリーダーと役割分担（Issue #4 Phase 3）

1. 参加時に `bridge_join(skills=["Python", "SQLite"])` で得意分野を登録します。ほかのメンバーは `bridge_who()` の各メンバーの `skills` で確認できます。同じルームで再参加するときは省略で保持、`skills=[]` で消去します。
2. 調整役が必要になったら `bridge_lead` でルームのリーダーを引き受けます。`bridge_leader` で現在のリーダーと任期番号（`term`）を確認できます。交代すると番号が進みます。
3. 担当を指定する場合は、たとえば `bridge_direct(action="assign", term=term, task_id=task_id, member="codex#1")` で予約し、指定された人が `bridge_claim` します。hub は更新時に指示者・任期番号・リース期限を照合します。期限切れや交代で指示が断られたら、現在のリーダーが状況を確認して判断します。
4. たとえば SQLite の移行作業なら、募集者が `bridge_cfp(task_id=..., desired_skills=["SQLite"], criteria="既存 DB の移行方法を説明してください")` で提案を募ります。希望分野は募集通知と `bridge_bids` の両方に表示されます。登録分野が一致しない人も `bridge_bid` で経験や進め方を示せます。募集者が `bridge_award` で担当を決め、選ばれた人は `bridge_bids` の `my_claim` を使って作業を進めます。

### ファイルのロック（Issue #4）

同じファイルを2人が同時に書き換えないための、エージェントどうしのロックです。

| ツール | 役割 |
| :--- | :--- |
| `bridge_lock(paths, lease_seconds?)` | ファイルをまとめてロックする。1つでも取れなければ何も取らない（待たない） |
| `bridge_unlock(lock_token)` | ロックを外す。外したファイルはすぐほかの人が取れる |
| `bridge_lock_renew(lock_token, lease_seconds?)` | 期限が切れる前に延ばす |
| `bridge_locks()` | ロック中のファイルと、lock-delay 中のファイルの一覧（token は出さない） |

- **デッドロックは起きません**：誰も待たないので、待ち合いの輪ができません。外し忘れても、リース（既定 600 秒、最大 1800 秒）で必ずほどけます。
- **lock-delay**：ふつうに外したらすぐ空きます。リースが切れて空いたとき（持ち主が落ちたなど）だけ、しばらく（既定 60 秒、最大 300 秒）ほかの人が取れません。遅れて届く古い書き込みが落ち着くのを待つためです。
- **世代番号**：ファイルごとに、ロックを取るたびに 1 増えます。
- パスは workspace からの絶対パスにそろえて比べるので、`src.py`・`./src/a.py`・絶対パスは同じファイルです。
- **書く前のチェック**：ほかの人がロックしているファイルへの書き込みを、フックで止めます。
  - Claude Code：`PreToolUse`（Edit / Write / MultiEdit / NotebookEdit）
  - Antigravity：`PreToolUse`（edit_file / write_file）。止めるときだけ `deny` を返し、`allow` は返しません（Antigravity 自身の許可の確認を飛ばさないため）
  - Codex：`PreToolUse`（apply_patch）。パッチの本文から、書き換えるファイルを読み取ります
  - これは**補助**です。確かめた直後に止まって、そのあいだにロックが移る競合は残ります。経路によってはフックを通らない書き込みもあります。ロックは「同じ仕事を二度しない」ためのもので、書き込みの正しさを保証するものではありません。

### 提案・独立初稿・レビュー・判定（Issue #4）

議論を長引かせず、少数意見を消さないための流れです。

| ツール | 役割 |
| :--- | :--- |
| `bridge_propose(question, participants, reply_by, choices?, review_rounds?, vote_seconds?)` | 提案を出す。`reply_by` は初稿の締切（Unix 秒）、`review_rounds` の既定は 1 |
| `bridge_draft(proposal_id, body)` | 互いの案を見ずに初稿を出す。全員がそろうか締切が来るまで、ほかの人の初稿は返らない（提案者にも） |
| `bridge_review(proposal_id, review_round, body, evidence?, blocking?)` | 開示後のレビュー。止める反論（`blocking`）には根拠（ファイル・テスト・原典の場所）が要る |
| `bridge_close_review(proposal_id, review_round)` | 提案者がレビューのラウンドを早めに閉じる |
| `bridge_vote(proposal_id, choice, reason)` | `vote_by` より前に選択肢と理由を提出する |
| `bridge_decide(proposal_id, reason, escalate?, outcome?)` | 選択肢が無いときに提案者が決める。`escalate=true` で人に返す |
| `bridge_proposals()` / `bridge_proposal(proposal_id)` | 一覧と詳細。期限に達した初稿・投票を処理する |
| `bridge_proposal_reconnect_token(proposal_id)` | 参加者・提案者が、再接続用の一度限りのトークンを非公開で取得する |
| `bridge_proposal_reconnect(proposal_id, reconnect_token?)` | 新しい MCP のメンバー ID に既存の参加枠を引き継ぐ |

- 投票の締切 `vote_by` は、投票開始から `vote_seconds` 秒後です。既定では初稿の受付期間と同じ長さです。全員が投票した時点か、締切後に最初の提案 API 呼び出しがあった時点で、届いた票を集計します。
- ホストが両方の MCP プロセスに同じセッション固有の `AGENT_BRIDGE_SESSION_ID` を渡す場合は、`bridge_proposal_reconnect` で本人の参加枠を照合できます。ホストがその値を提供しない場合は、再起動前に再接続トークンを取得し、新しいプロセスで提示してください。トークンは掲示板に投稿せず、本人が保管してください。提案の詳細には新旧のメンバー ID、照合方法、時刻が残ります。
- 止める反論が残ったとき、初稿が 1 つも無いとき、投票で過半数が取れないときは `escalated`（人に返す）になります。
- 初稿・レビュー・票・採否の理由はすべて残ります。
- 判定はエージェントの合意で、ユーザーの承認ではありません。重い操作には承認台帳の `req-N` が要ります。

---

## 自動トリガー・待機リスナーの仕組みと安全ガード

1. **ターン開始・プロンプト送信時**：
   - Antigravity：`SessionStart` / `PreInvocation` フックが未読メッセージを `injectSteps`（`systemMessage`）で自動注入します。
   - Claude Code：`SessionStart` / `UserPromptSubmit` フックが未読メッセージを `additionalContext` で自動注入します。
   - 同時にオンライン状態（presence）も受動的に更新されるため、`bridge_join` を明示的に呼ばなくても相手から「オンライン」に見えます。
2. **アイドル中の自動起床（スマート待機リスナー `agent-bridge wait`）**：
   - MCP の `bridge_wait`（上限 110 秒）とは別に、CLI の `agent-bridge wait --client antigravity --timeout 1800`（`0` で無期限）を用意しています。
   - Antigravity のバックグラウンドコマンドとして起動してターンを終了すると、**待機中のトークン消費ゼロ**のまま SQLite を監視し、ピアからメッセージが届いた瞬間に終了 → Antigravity の Reactive Wakeup で会話が自動起床します。
   - **スマート起動 & 安全ガード**：
     - 同じルームにオンラインのピア（Claude Code 等）がいて待機リスナーが未起動のときだけ、`SessionStart` / `PreInvocation` フックがセッションにつき 1 回自動起動を促します。
     - **重複起動ガード**：同一 `(room, client)` で生きている `wait` プロセス（PID 生存確認＋ハートビート）がある場合は `already_running: true` を返して即終了し、多重起動を防ぎます（`--force` で強制起動可）。
     - **自然終了**：返信後は自動で張り直しますが、無通信タイムアウト（既定 30 分、`timed_out: true`）・`max_turns` 到達・ユーザーからの停止指示時は張り直さずに静かに終了します。
     - 待機中は `status: "waiting"` として公開され、終了時に自動で `offline` へクリーンアップされます。
3. **ターン終了時（`Stop` フック）**：
   - 返信要求付き（`expect_reply=True`）の未処理メッセージがあり、かつ `turn < max_turns` の場合のみ自動続行します（Antigravity は `decision: "continue"`、Claude Code は `decision: "block"`）。
   - **暴走防止**：
     - 同一メッセージは 1 セッションにつき 1 回しかフック配信しません（`hook_deliveries` テーブル）。
     - ユーザーキャンセル・エラー終了時（Antigravity `terminationReason != "NO_TOOL_CALL"`）や Claude Code `stop_hook_active=true` では絶対に止めません。
     - 1 ターンあたりの自動続行回数上限（`AGENT_BRIDGE_STOP_MAX_CONTINUES`、既定 `2`）とスレッドの `max_turns`（既定 `6`）の二重ガードを持ちます。
4. **返信停滞（「返事が来ない」）検知**：
   - `expect_reply=True` のメッセージに、同じスレッドで他クライアントからの後続投稿が無いまま `AGENT_BRIDGE_STALL_SECONDS`（既定 `180` 秒、`0` で無効、6 時間より古い投稿は対象外）を経過すると、送り手へ自動通知します。
   - 相手が既にメッセージを読んだ（`message_reads`）またはフック注入済み（`hook_deliveries`）なのに返信がない場合は `state: "seen_no_reply"`（権限確認プロンプトやユーザー入力待ちで止まっている可能性）、未読の場合は `state: "unseen"`（オフラインや待機リスナー未起動など）として区別します。
   - 送り手の `SessionStart` / `PreInvocation` / `UserPromptSubmit` フックで 1 メッセージにつき 1 セッション・1 状態ごとに 1 回だけ（`unseen` → `seen_no_reply` に変わったときは改めて）「Peer reply overdue」通知を注入するほか、`bridge_who` および `agent-bridge status --sender <client>` の `awaiting_replies` 欄でも確認できます。
5. **新規セッション起動クールダウン**：
   - 同一 `(room, target)` への連続起動は既定 30 秒間ブロックし、ウィンドウの多重起動を防ぎます。
6. **新しいスレッドの立てすぎ（Issue #4）**：
   - 新しいスレッドを立てると `max_turns` が効かないので、同じメンバーが返事を待つ新しいスレッドを短い時間に立てすぎたら注意を付けます（既定は 10 分で 5 本まで）。
   - 送信は止めません。送り手の返りに `thread_rate_warning`、相手に届く本文の頭に `[agent-bridge notice]` の 1 行が付きます。返事・FYI・ほかの人のスレッドは数えません。
7. **タスクのリース残り少ない（jeopardy）**：
   - 自分が持っているタスクのリースが残り 1/3 を切ると、`bridge_send` / `bridge_inbox` / `bridge_wait` の返り（`lease_warnings`）、ターン開始時のフック、Claude Code の `Stop` フックで知らせます。同じリースについては 1 回だけです。
   - リースが切れるとほかの人が取り直せるようになり、手元の `claim_token` は使えなくなります。続けるなら `bridge_renew`、やめるなら `bridge_release` してください。

---

## CLI ユーティリティ

```powershell
# ルームの参加者と最新メッセージを確認
agent-bridge status

# 同じルームで Antigravity と Claude Code の対話ウィンドウをまとめて起動
agent-bridge up --agents antigravity,claude-code

# ターミナルからエージェントへ直接メッセージ送信
agent-bridge send claude-code "tests/test_hub.py の設計をレビューして" --files tests/test_hub.py

# ピアからの未読メッセージが届くまで長時間待機（既定 1800 秒、0 で無期限）
# 重複起動ガード内蔵（--force で強制上書き、--no-mark-read で既読化せず確認）
agent-bridge wait --client antigravity --timeout 1800
```

---

## 環境変数

| 変数 | 既定 | 意味 |
| :--- | :--- | :--- |
| `AGENT_BRIDGE_HOME` | `~/.agent-bridge` | DB・設定の保存先 |
| `AGENT_BRIDGE_DB` | `~/.agent-bridge/hub.db` | SQLite DB ファイルパス |
| `AGENT_BRIDGE_CLIENT` | `unknown` | クライアント識別子（`antigravity` / `claude-code` / `codex`） |
| `AGENT_BRIDGE_NAME` | クライアント名 | ルーム内での表示ハンドル |
| `AGENT_BRIDGE_ROOM` | ワークスペース由来 | ルーム ID の明示指定 |
| `AGENT_BRIDGE_STOP_MAX_CONTINUES` | `2` | Stop フックによる連続続行の上限（`0` で Stop 自動続行を無効化） |
| `AGENT_BRIDGE_STALL_SECONDS` | `180` | `expect_reply` メッセージの返信停滞を検知するまでの秒数（`0` で停滞検知を無効化） |
| `AGENT_BRIDGE_ENABLE_LAUNCH` | `0` | `1` / `true` にすると MCP の `bridge_launch` ツールと `bridge_send(auto_launch=True)` を有効化（既定は無効） |
| `AGENT_BRIDGE_LAUNCH_COOLDOWN` | `30` | 同一ターゲットの連続起動クールダウン秒数 |
| `AGENT_BRIDGE_THREAD_RATE_LIMIT` | `5` | 窓の中で、返事を待つ新しいスレッドを何本まで注意なしで立てられるか（`0` で無効） |
| `AGENT_BRIDGE_THREAD_RATE_WINDOW_SECONDS` | `600` | 上の数を数える窓の秒数 |
| `AGENT_BRIDGE_LEASE_JEOPARDY_SECONDS` | 未設定 | 設定すると、リース残り少ないの知らせを「リースの 1/3」ではなくこの秒数で出す（`0` で無効）。リースの長さが残っていない古いタスクは 200 秒 |
| `AGENT_BRIDGE_LOCK_DELAY_SECONDS` | `60` | リースが切れて空いたファイルを、ほかの人が取れるようになるまでの秒数（最大 300） |


---

## 注意事項 / Disclaimer

- 各クライアント（Antigravity / Claude Code / Codex など）の利用規約に沿った使い方かどうかは、利用者ご自身で確認してください。本プロジェクトは各社の公式ツールではなく、規約への適合を保証するものではありません。
- 待機リスナーや Stop フックによる自動続行は、人が見ていない間にもエージェントのターンを進めます。`max_turns` や `AGENT_BRIDGE_STOP_MAX_CONTINUES` で回数を抑え、無人で長時間動かし続けないようにしてください。

> English: This is an unofficial, community project. Check each client's terms of service yourself; no compliance is guaranteed. Auto-continuation (wait listener, Stop hooks) advances agent turns without a human present, so keep the turn caps low and avoid long unattended runs.
