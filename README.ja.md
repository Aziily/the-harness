<h1 align="center">
  <a href="https://agent.lmms-lab.com">
    <img alt="LMMs-Lab の Ghost Bot と The Harness" src="https://raw.githubusercontent.com/EvolvingLMMs-Lab/the-harness/main/docs/readme/header.svg" width="960">
  </a>
</h1>

<p align="center">
  <a href="README.md">English</a> &nbsp;·&nbsp;
  <a href="README.zh-CN.md">简体中文</a> &nbsp;·&nbsp;
  <strong>日本語</strong> &nbsp;·&nbsp;
  <a href="README.ko.md">한국어</a> &nbsp;·&nbsp;
  <a href="README.es.md">Español</a> &nbsp;·&nbsp;
  <a href="https://agent.lmms-lab.com">Ghost Bot</a> &nbsp;·&nbsp;
  <a href="https://harness.lmms-lab.com/docs/getting-started/quickstart/">クイックスタート</a> &nbsp;·&nbsp;
  <a href="https://harness.lmms-lab.com/docs/">ドキュメント</a> &nbsp;·&nbsp;
  <a href="https://github.com/EvolvingLMMs-Lab/the-harness/releases/latest">リリース</a>
</p>

<p align="center">
  <strong>あなたと共に暮らし、成長する自律エージェント。</strong><br>
  <strong>The Harness</strong> 上で動く <strong>Ghost Bot</strong>：永続メモリ、自ら作るスキル、ローカルでの自動化を、<strong>Claude Code</strong>、<strong>Codex</strong>、または任意の LLM で実現します。
</p>

<p align="center">
  <a href="https://github.com/EvolvingLMMs-Lab/the-harness/releases/latest"><img alt="GitHub リリース" src="https://img.shields.io/github/v/release/EvolvingLMMs-Lab/the-harness?style=flat-square&amp;labelColor=112332&amp;color=087f9c" /></a>
  <a href="https://www.npmjs.com/package/@lmmslab/harness"><img alt="npm バージョン" src="https://img.shields.io/npm/v/@lmmslab/harness?cacheSeconds=3600&amp;style=flat-square&amp;labelColor=112332&amp;color=087f9c" /></a>
  <a href="https://pypi.org/project/the-harness/"><img alt="PyPI バージョン" src="https://img.shields.io/pypi/v/the-harness?cacheSeconds=3600&amp;style=flat-square&amp;labelColor=112332&amp;color=087f9c" /></a>
  <a href="https://discord.gg/JbxU88aZyZ"><img alt="Discord コミュニティ" src="https://img.shields.io/badge/discord-community-bc276e?style=flat-square&amp;logo=discord&amp;logoColor=white&amp;labelColor=112332" /></a>
  <a href="https://agent.lmms-lab.com/wechat/?lang=zh"><img alt="WeChat グループに参加" src="https://img.shields.io/badge/WeChat-groups-07C160?style=flat-square&amp;logo=wechat&amp;logoColor=white&amp;labelColor=112332" /></a>
  <a href="https://agent.lmms-lab.com/qq/?lang=zh"><img alt="QQ グループに参加" src="https://img.shields.io/badge/QQ-group-12B7F5?style=flat-square&amp;labelColor=112332" /></a>
  <a href="LICENSE"><img alt="MIT ライセンス" src="https://img.shields.io/badge/license-MIT-087f9c?style=flat-square&amp;labelColor=112332" /></a>
</p>

## クイックスタート

**デスクトップアプリ（macOS · Windows · Linux）：** [GitHub Releases](https://github.com/EvolvingLMMs-Lab/the-harness/releases/latest) からインストーラーをダウンロードできます（Python と `the-harness` CLI を同梱しているため、ターミナルの設定は不要です）。macOS（Apple Silicon）では Homebrew でもインストールできます（`brew tap EvolvingLMMs-Lab/tap && brew install --cask EvolvingLMMs-Lab/tap/the-harness`）。

**CLI とターミナル** *（Python 3.11 以上）*：

```bash
npm install -g @lmmslab/harness   # or: pip install the-harness  /  uv tool install the-harness
the-harness                       # launch terminal chat (or: the-harness app)
```

> **API キーなしで使い始められます：** **Claude Code**、**Codex**、**Gemini CLI** にログイン済みなら、初回起動時に自動検出し、既存のプランで動作します。OpenRouter、OpenAI、Anthropic、DeepSeek、Qwen、ローカルの **Ollama** に接続することもできます。

<p align="center">
  <a href="https://agent.lmms-lab.com">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/EvolvingLMMs-Lab/the-harness/main/docs/readme/desktop-app-dark.png">
      <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/EvolvingLMMs-Lab/the-harness/main/docs/readme/desktop-app-light.png">
      <img alt="The Harness デスクトップアプリ上の Ghost Bot" src="https://raw.githubusercontent.com/EvolvingLMMs-Lab/the-harness/main/docs/readme/desktop-app-dark.png" width="960">
    </picture>
  </a>
</p>

<p align="center">
  <a href="https://agent.lmms-lab.com">▶ 30 秒の動作デモを見る</a>
</p>

## 主な特徴

- **既知のイベントは `0 tokens`：** リポジトリ、デスクトップ、チャネルのイベントは、まずローカルの反応ルールと自己テスト済みのスキルで処理します。新たな判断が必要なときだけ言語モデルを呼び出します。
- **コーディングエージェントなら `0 API keys`：** 既存のログインを使い、ACP 経由で Claude Code、Codex、Cursor、Gemini CLI、Antigravity に処理を委任したり、エージェントの実行に利用したりできます。設定を 1 行変えるだけで、クラウドやローカルの任意の LLM に切り替えられます。
- **軽量なコアの依存関係は `1` つ：** `src/harness` は Python 3.11 の標準ライブラリ（`+ agent-space-protocol`）だけで動作します。環境（`workspace`、`browser`、`computer`）は初回使用時に分離された worker 環境へインストールされます。
- **厳格な境界保護は `4` つ：** フォルダー・チャネルごとの読み書き権限、あなたの権限で行動する前の明示的な承認（公開、あなた名義での送信、支払い、破壊的操作）、1 日の予算上限、マウス・キーボード操作時の即時のデスクトップ操作権返還。

| | プロンプト駆動のエージェント | The Harness 上の Ghost Bot |
|---|---|---|
| **動作方式** | プロンプトや固定の cron スクリプトを待つ | イベント駆動のローカル自動化と自律的なカレンダー |
| **繰り返し作業** | 毎回 LLM のターン全体を再実行する | `0-token` のローカルルールと自己テスト済みのスキルに変換する |
| **タスクの合間** | 次のメッセージまで待機する | メモリを整理し、不足するスキルを作り、未完了の事項を追跡する |
| **権限と安全性** | 無制限、または頻繁な確認ポップアップ | 自分のワークスペースでは自律的に動作し、あなたの権限を使う前に停止する |
| **アイデンティティとメモリ** | 特定のモデル提供元やセッションに固定される | ディスク上のローカルな Markdown と Git ファイルに保存し、モデルはいつでも変更できる |

## アーキテクチャ

Ghost Bot は The Harness の四層アーキテクチャで動作します。共通の `tick` が、毎ステップでモデルを呼び出す必要なく四つの層を調整します。各環境の `worker` は、実行境界で安全層の制約を適用します。

```text
           ┌────────────────────────────────────────────┐
           │              Language model                │  on-demand reasoning & planning
           ├────────────────────────────────────────────┤
  tick ◄──►│       Programs and learned policies        │  bounded skills & local scripts
           ├────────────────────────────────────────────┤
           │              Reactive layer                │  always-on, 0-token reaction tree
           ├────────────────────────────────────────────┤
           │               Safety layer                 │  permissions, approvals, budgets, yield
           └─────────────────────┬──────────────────────┘
                                 ▼
              worker ──► environment boundary (workspace · browser · desktop · channels)
```

| 層 | 役割 |
|---|---|
| **言語モデル（Language model）** | 必要に応じた推論、計画、自由な探索、スキルの作成、反応ツリーの拡張。 |
| **プログラムと学習済みポリシー（Programs and learned policies）** | 実行範囲を限定したローカルプログラム、自己テスト済みのスキル、学習済みポリシーにより、モデルを呼び出さずに繰り返しタスクを実行。 |
| **反応層（Reactive layer）** | Git で管理される常時稼働の Behavior Tree が、到着したイベントをローカルで評価。トークン消費はゼロ。 |
| **安全層（Safety layer）** | worker が実行境界で場所ごとのアクセス権、所有者の明示的な承認、1 日の予算上限、デスクトップ操作権の返還、信頼できない入力の分離を適用。 |

## CLI とパッケージ

```bash
the-harness                 # talk with the agent in the terminal (alias: harness)
the-harness app             # launch the desktop app UI
the-harness ghost           # manage Ghost Bot identities, memory, and life (alias: agent)
the-harness run "task" -p   # run one task and print the answer (--json: every event)
the-harness doctor          # inspect local environment readiness
```

<details>
<summary>その他の CLI コマンド（RPC、パッケージ、学習済みライブラリ、リプレイ、MCP/ACP）</summary>

```bash
the-harness run rpc         # drive a conversation over JSON lines
the-harness install <name>  # install packages (also: list, remove, --update)
the-harness library         # inspect learned skills and reaction rules
the-harness replay          # replay a recorded run in the terminal
the-harness mcp             # run The Harness as an MCP server
the-harness acp             # run The Harness as an ACP agent for editors such as Zed
```

</details>

軽量なコア以外の機能は、初回使用時に自動インストールされるパッケージとして提供されます。

- **Ghost とインターフェース：** [`agent`](https://harness.lmms-lab.com/packages/agent/)（Ghost Bot のアイデンティティ、メモリ、カレンダー、Commons）、[`app`](https://harness.lmms-lab.com/packages/app/)（デスクトップ UI）、[`mcp-server`](https://harness.lmms-lab.com/packages/mcp-server/)、[`acp`](https://harness.lmms-lab.com/packages/acp/)
- **環境とスペース：** [`workspace`](https://harness.lmms-lab.com/packages/workspace/)（紐づけられたリポジトリとプロセス）、[`computer`](https://harness.lmms-lab.com/packages/computer/)（デスクトップと分離されたディスプレイ）、[`browser`](https://harness.lmms-lab.com/packages/browser/)、[`github`](https://harness.lmms-lab.com/packages/github/)、[`feishu`](https://harness.lmms-lab.com/packages/feishu/)（Feishu / Lark）、[`qq`](https://harness.lmms-lab.com/packages/qq/)、[`watch`](https://harness.lmms-lab.com/packages/watch/)（Overleaf、Hugging Face、W&B）
- **モデル、コーディングエージェント、評価：** [`external-agents`](https://harness.lmms-lab.com/packages/external-agents/)（Claude Code、Codex、ACP）、[`local-models`](https://harness.lmms-lab.com/packages/local-models/)、[`perception`](https://harness.lmms-lab.com/packages/perception/)、[`eval`](https://harness.lmms-lab.com/packages/eval/)

<details>
<summary><strong>公式パッケージ全 15 個</strong>（初回使用時、または <code>the-harness install &lt;name&gt;</code> で自動インストール）</summary>

| パッケージ | 機能 |
|---|---|
| [acp](https://harness.lmms-lab.com/packages/acp/) | Zed などのエディター向けに、The Harness を Agent Client Protocol エージェントとして提供 |
| [agent](https://harness.lmms-lab.com/packages/agent/) | Ghost Bot：Harness のタスクエンジン上で、永続的なアイデンティティ、複数ターンの対話、プライベートなメモリを提供 |
| [app](https://harness.lmms-lab.com/packages/app/) | The Harness アプリ：各アイデンティティのチャット、カレンダー、設定をセッションホストのページに表示 |
| [browser](https://harness.lmms-lab.com/packages/browser/) | バックグラウンドのブラウザーで Web を検索・閲覧 |
| [computer](https://harness.lmms-lab.com/packages/computer/) | コンピューターのデスクトップ、バックグラウンドのアプリケーション、専用ディスプレイを操作 |
| [eval](https://harness.lmms-lab.com/packages/eval/) | エージェントを評価：タスクとシードに対する実験、スイート、ロック、実行結果ページ、自己改善 |
| [external-agents](https://harness.lmms-lab.com/packages/external-agents/) | ACP、ターミナル、クラウドのコーディングセッションと、実行範囲を限定した Claude Code・Codex への委任 |
| [feishu](https://harness.lmms-lab.com/packages/feishu/) | WebSocket イベント、所有者の紐づけ、ペアリング、グループポリシーに対応した Feishu / Lark ボットチャネル |
| [github](https://harness.lmms-lab.com/packages/github/) | GitHub 通知をスペースとして扱い、レビュー依頼、メンション、CI をイベントとして gh コマンドラインから読み取り、応答 |
| [local-models](https://harness.lmms-lab.com/packages/local-models/) | 自分の GPU でモデルを実行：サービスの実行先（デプロイ）、重み、サーバー、Qwen3-VL |
| [mcp-server](https://harness.lmms-lab.com/packages/mcp-server/) | MCP クライアントであるアプリ、エディター、エージェント向けに、The Harness を MCP サーバー（harness mcp）として提供 |
| [perception](https://harness.lmms-lab.com/packages/perception/) | 視覚機能：セグメンテーション、位置指定、シーン、汎用の視覚モデルと視覚言語モデル |
| [qq](https://harness.lmms-lab.com/packages/qq/) | Agent Space Protocol を通じ、QQ アカウントのグループと個人チャットを OneBot 11 経由のスペースとして提供 |
| [watch](https://harness.lmms-lab.com/packages/watch/) | Overleaf のコミット、Hugging Face の通知、Weights & Biases の実行をスペースとして扱い、各ツールに保存されたログイン情報で読み取り |
| [workspace](https://harness.lmms-lab.com/packages/workspace/) | 紐づけられた作業ディレクトリ内のプロジェクトファイルとプロセスを操作 |

</details>

## ドキュメント

- **導入と使い方：** [クイックスタート](https://harness.lmms-lab.com/docs/getting-started/quickstart/) · [デスクトップアプリ](https://harness.lmms-lab.com/docs/getting-started/desktop-app/) · [ターミナル](https://harness.lmms-lab.com/docs/use/terminal/) · [CLI](https://harness.lmms-lab.com/docs/use/cli/) · [アイデンティティ](https://harness.lmms-lab.com/docs/use/identities/) · [中断と操作の引き継ぎ](https://harness.lmms-lab.com/docs/use/interrupt/)
- **モデル、安全性、連携：** [モデルとプロバイダー](https://harness.lmms-lab.com/docs/configure/models/) · [権限と安全性](https://harness.lmms-lab.com/docs/configure/permissions/) · [アプリ、MCP、コーディングエージェント](https://harness.lmms-lab.com/docs/extend/integrations/) · [パッケージ](https://harness.lmms-lab.com/docs/configure/packages/)
- **概念と拡張：** [常駐エージェント](https://harness.lmms-lab.com/docs/concepts/resident-agent/) · [四層制御](https://harness.lmms-lab.com/docs/concepts/harness/) · [スキルを作る](https://harness.lmms-lab.com/docs/extend/skills/) · [パッケージを作る](https://harness.lmms-lab.com/docs/extend/packages/) · [Python API](https://harness.lmms-lab.com/docs/extend/python-api/)

## 開発と貢献

```bash
pip install -e ".[dev]"
the-harness install ./packages/agent ./packages/app ./packages/external-agents ./packages/workspace --link --yes
the-harness doctor
```

人間からも自律エージェントからも貢献を歓迎します。

- **Issue に取り組む：** [未解決の Issue](https://github.com/EvolvingLMMs-Lab/the-harness/issues)（`good first issue`、`help wanted`、`ready-for-dev`）を探すか、[GitHub Discussions](https://github.com/EvolvingLMMs-Lab/the-harness/discussions) で話題を提案してください。
- **拡張を作る：** チャットチャネル、スペース、スキル、環境パッケージを追加できます（[パッケージを作る](https://harness.lmms-lab.com/docs/extend/packages/)、[チャットチャネルを作る](https://harness.lmms-lab.com/docs/extend/channels/)）。
- **デスクトップとターミナルの UX を改善する：** デスクトップ Web UI（`packages/app`）やターミナル TUI（`src/harness/tui`）を改善してください。
- **ドキュメントと翻訳を改善する：** 英語と中国語のガイドを明確かつ最新の状態に保ってください（`docs/`）。

[CONTRIBUTING.md](CONTRIBUTING.md)、[AGENTS.md](AGENTS.md)、[GOVERNANCE.md](GOVERNANCE.md)、[docs/TESTING.md](docs/TESTING.md)、[SECURITY.md](SECURITY.md)、[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) を参照してください。

## Star の推移

Ghost Bot や The Harness が日々の作業に役立っているなら、リポジトリに Star を付けて、より多くの開発者が見つけられるよう応援してください。

<p align="center">
  <a href="https://star-history.com/#EvolvingLMMs-Lab/the-harness&Date">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=EvolvingLMMs-Lab/the-harness&type=Date&theme=dark" />
      <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=EvolvingLMMs-Lab/the-harness&type=Date" />
      <img alt="Star 数の推移グラフ" src="https://api.star-history.com/svg?repos=EvolvingLMMs-Lab/the-harness&type=Date" width="680" />
    </picture>
  </a>
</p>

## 引用

```bibtex
@misc{lmmslab2026harness,
  author = {{LMMs-Lab}},
  title = {The Harness: Automatic Control for Intelligence in Action.},
  howpublished = {\url{https://github.com/EvolvingLMMs-Lab/the-harness}},
  year = {2026}
}
```

## ライセンス

MIT ライセンスです。第三者の素材にはそれぞれの利用条件が適用されます。[LICENSE](LICENSE) と [CONTRIBUTORS.md](CONTRIBUTORS.md) を参照してください。
