<h1 align="center">
  <a href="https://agent.lmms-lab.com">
    <img alt="LMMs-Lab의 Ghost Bot & The Harness" src="https://raw.githubusercontent.com/EvolvingLMMs-Lab/the-harness/main/docs/readme/header.svg" width="960">
  </a>
</h1>

<p align="center">
  <a href="README.md">English</a> &nbsp;·&nbsp;
  <a href="README.zh-CN.md">简体中文</a> &nbsp;·&nbsp;
  <a href="README.ja.md">日本語</a> &nbsp;·&nbsp;
  <strong>한국어</strong> &nbsp;·&nbsp;
  <a href="README.es.md">Español</a> &nbsp;·&nbsp;
  <a href="https://agent.lmms-lab.com">Ghost Bot</a> &nbsp;·&nbsp;
  <a href="https://harness.lmms-lab.com/docs/getting-started/quickstart/">빠른 시작</a> &nbsp;·&nbsp;
  <a href="https://harness.lmms-lab.com/docs/">문서</a> &nbsp;·&nbsp;
  <a href="https://github.com/EvolvingLMMs-Lab/the-harness/releases/latest">릴리스</a>
</p>

<p align="center">
  <strong>함께 생활하며 성장하는 자율 에이전트.</strong><br>
  <strong>The Harness</strong> 위에서 실행되는 <strong>Ghost Bot</strong>: 지속적인 메모리, 스스로 만드는 스킬, 로컬 자동화를 <strong>Claude Code</strong>, <strong>Codex</strong> 또는 원하는 LLM과 함께 사용하세요.
</p>

<p align="center">
  <a href="https://github.com/EvolvingLMMs-Lab/the-harness/releases/latest"><img alt="GitHub 릴리스" src="https://img.shields.io/github/v/release/EvolvingLMMs-Lab/the-harness?style=flat-square&amp;labelColor=112332&amp;color=087f9c" /></a>
  <a href="https://www.npmjs.com/package/@lmmslab/harness"><img alt="npm 버전" src="https://img.shields.io/npm/v/@lmmslab/harness?cacheSeconds=3600&amp;style=flat-square&amp;labelColor=112332&amp;color=087f9c" /></a>
  <a href="https://pypi.org/project/the-harness/"><img alt="PyPI 버전" src="https://img.shields.io/pypi/v/the-harness?cacheSeconds=3600&amp;style=flat-square&amp;labelColor=112332&amp;color=087f9c" /></a>
  <a href="https://discord.gg/JbxU88aZyZ"><img alt="Discord 커뮤니티" src="https://img.shields.io/badge/discord-community-bc276e?style=flat-square&amp;logo=discord&amp;logoColor=white&amp;labelColor=112332" /></a>
  <a href="https://agent.lmms-lab.com/wechat/?lang=zh"><img alt="WeChat 그룹 참여" src="https://img.shields.io/badge/WeChat-groups-07C160?style=flat-square&amp;logo=wechat&amp;logoColor=white&amp;labelColor=112332" /></a>
  <a href="https://agent.lmms-lab.com/qq/?lang=zh"><img alt="QQ 그룹 참여" src="https://img.shields.io/badge/QQ-group-12B7F5?style=flat-square&amp;labelColor=112332" /></a>
  <a href="LICENSE"><img alt="MIT 라이선스" src="https://img.shields.io/badge/license-MIT-087f9c?style=flat-square&amp;labelColor=112332" /></a>
</p>

## 빠른 시작

**데스크톱 앱(macOS · Windows · Linux):** [GitHub Releases](https://github.com/EvolvingLMMs-Lab/the-harness/releases/latest)에서 설치 파일을 다운로드하세요. Python과 `the-harness` CLI가 포함되어 있어 터미널 설정 없이 바로 사용할 수 있습니다. macOS(Apple Silicon)에서는 Homebrew로 설치할 수도 있습니다(`brew tap EvolvingLMMs-Lab/tap && brew install --cask EvolvingLMMs-Lab/tap/the-harness`).

**CLI 및 터미널** *(Python 3.11 이상)*:

```bash
npm install -g @lmmslab/harness   # or: pip install the-harness  /  uv tool install the-harness
the-harness                       # launch terminal chat (or: the-harness app)
```

> **API 키 없이 시작하세요:** **Claude Code**, **Codex** 또는 **Gemini CLI**에 이미 로그인되어 있나요? 처음 실행할 때 자동으로 감지하여 기존 요금제로 실행합니다. OpenRouter, OpenAI, Anthropic, DeepSeek, Qwen 또는 로컬 **Ollama**를 연결할 수도 있습니다.

<p align="center">
  <a href="https://agent.lmms-lab.com">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/EvolvingLMMs-Lab/the-harness/main/docs/readme/desktop-app-dark.png">
      <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/EvolvingLMMs-Lab/the-harness/main/docs/readme/desktop-app-light.png">
      <img alt="The Harness 데스크톱 앱에서 실행 중인 Ghost Bot" src="https://raw.githubusercontent.com/EvolvingLMMs-Lab/the-harness/main/docs/readme/desktop-app-dark.png" width="960">
    </picture>
  </a>
</p>

<p align="center">
  <a href="https://agent.lmms-lab.com">▶ 30초 실제 사용 데모 보기</a>
</p>

## 한눈에 보기

- **알려진 이벤트에는 `0 tokens`:** 저장소, 데스크톱, 채널 이벤트는 먼저 로컬 반응 규칙과 자체 검증된 스킬로 처리합니다. 새로운 판단이 필요할 때만 언어 모델을 호출합니다.
- **코딩 에이전트 사용 시 `0 API keys`:** 기존 로그인으로 ACP를 통해 Claude Code, Codex, Cursor, Gemini CLI 또는 Antigravity에 작업을 위임하거나 해당 에이전트로 실행하세요. 설정 한 줄로 원하는 클라우드 또는 로컬 LLM으로 전환할 수도 있습니다.
- **가벼운 코어 의존성 `1`개:** `src/harness`는 Python 3.11 표준 라이브러리(`+ agent-space-protocol`)만 사용합니다. 환경(`workspace`, `browser`, `computer`)은 처음 사용할 때 격리된 worker 환경에 설치됩니다.
- **엄격한 경계 보호 장치 `4`가지:** 폴더·채널별 읽기 및 쓰기 권한, 사용자 권한으로 작업하기 전의 명시적 승인(게시, 사용자 명의로 전송, 결제, 파괴적 작업), 일일 예산 한도, 마우스·키보드 입력 시 즉시 데스크톱 제어권 반환을 제공합니다.

| | 프롬프트 기반 에이전트 | The Harness 위의 Ghost Bot |
|---|---|---|
| **동작 방식** | 프롬프트나 고정된 cron 스크립트를 기다림 | 이벤트 기반 로컬 자동화와 자율 일정 관리 |
| **반복 작업** | 매번 전체 LLM 턴을 다시 실행 | `0-token` 로컬 규칙과 자체 검증된 스킬로 변환 |
| **작업 사이** | 다음 메시지가 올 때까지 대기 | 메모리를 정리하고, 필요한 스킬을 작성하고, 진행 중인 일을 이어 감 |
| **권한과 안전** | 무제한 권한 또는 끊임없는 팝업 | 자체 작업 공간에서는 자율적으로 동작하고, 사용자 권한을 사용하기 전에 멈춤 |
| **아이덴티티와 메모리** | 특정 모델 제공업체나 세션에 종속 | 로컬 디스크의 Markdown 및 Git 파일에 저장하고 언제든 모델 전환 |

## 아키텍처

Ghost Bot은 The Harness의 4계층 아키텍처 위에서 실행됩니다. 공통 `tick`이 매 단계마다 모델을 호출하지 않고 네 계층을 조율하며, 각 환경의 `worker`가 실행 경계에서 안전 계층을 적용합니다.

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

| 계층 | 역할 |
|---|---|
| **언어 모델(Language model)** | 필요에 따른 추론, 계획, 개방형 탐색, 스킬 작성, 반응 트리 확장. |
| **프로그램 및 학습된 정책(Programs and learned policies)** | 모델을 호출하지 않고 반복 작업을 실행하는 제한된 범위의 로컬 프로그램, 자체 검증된 스킬, 학습된 정책. |
| **반응 계층(Reactive layer)** | 상시 실행되며 Git으로 관리되는 Behavior Tree로, 들어오는 이벤트를 토큰 비용 없이 로컬에서 평가. |
| **안전 계층(Safety layer)** | worker가 실행하는 경계 검사: 공간별 권한, 소유자의 명시적 승인, 일일 예산 한도, 데스크톱 제어권 반환, 신뢰할 수 없는 입력 격리. |

## CLI 및 패키지

```bash
the-harness                 # talk with the agent in the terminal (alias: harness)
the-harness app             # launch the desktop app UI
the-harness ghost           # manage Ghost Bot identities, memory, and life (alias: agent)
the-harness run "task" -p   # run one task and print the answer (--json: every event)
the-harness doctor          # inspect local environment readiness
```

<details>
<summary>더 많은 CLI 명령(RPC, 패키지, 학습 라이브러리, 재생, MCP/ACP)</summary>

```bash
the-harness run rpc         # drive a conversation over JSON lines
the-harness install <name>  # install packages (also: list, remove, --update)
the-harness library         # inspect learned skills and reaction rules
the-harness replay          # replay a recorded run in the terminal
the-harness mcp             # run The Harness as an MCP server
the-harness acp             # run The Harness as an ACP agent for editors such as Zed
```

</details>

가벼운 코어에 포함되지 않는 기능은 처음 사용할 때 자동으로 설치되는 패키지로 제공됩니다:

- **Ghost 및 인터페이스:** [`agent`](https://harness.lmms-lab.com/packages/agent/)(Ghost Bot 아이덴티티, 메모리, 캘린더, Commons), [`app`](https://harness.lmms-lab.com/packages/app/)(데스크톱 UI), [`mcp-server`](https://harness.lmms-lab.com/packages/mcp-server/), [`acp`](https://harness.lmms-lab.com/packages/acp/)
- **환경 및 공간:** [`workspace`](https://harness.lmms-lab.com/packages/workspace/)(연결된 저장소 및 프로세스), [`computer`](https://harness.lmms-lab.com/packages/computer/)(데스크톱 및 격리된 디스플레이), [`browser`](https://harness.lmms-lab.com/packages/browser/), [`github`](https://harness.lmms-lab.com/packages/github/), [`feishu`](https://harness.lmms-lab.com/packages/feishu/)(Feishu / Lark), [`qq`](https://harness.lmms-lab.com/packages/qq/), [`watch`](https://harness.lmms-lab.com/packages/watch/)(Overleaf, Hugging Face, W&B)
- **모델, 코딩 에이전트 및 평가:** [`external-agents`](https://harness.lmms-lab.com/packages/external-agents/)(Claude Code, Codex, ACP), [`local-models`](https://harness.lmms-lab.com/packages/local-models/), [`perception`](https://harness.lmms-lab.com/packages/perception/), [`eval`](https://harness.lmms-lab.com/packages/eval/)

<details>
<summary><strong>공식 패키지 15개 전체</strong>(처음 사용할 때 또는 <code>the-harness install &lt;name&gt;</code>로 자동 설치)</summary>

| 패키지 | 기능 |
|---|---|
| [acp](https://harness.lmms-lab.com/packages/acp/) | Zed 등의 편집기에서 The Harness를 Agent Client Protocol 에이전트로 사용 |
| [agent](https://harness.lmms-lab.com/packages/agent/) | Ghost Bot: The Harness 작업 엔진 위에서 지속적인 아이덴티티, 다중 턴 대화, 비공개 메모리 제공 |
| [app](https://harness.lmms-lab.com/packages/app/) | The Harness 앱: 세션 호스트의 한 페이지에서 각 아이덴티티의 대화, 캘린더, 설정 제공 |
| [browser](https://harness.lmms-lab.com/packages/browser/) | 백그라운드 브라우저에서 웹 검색 및 탐색 |
| [computer](https://harness.lmms-lab.com/packages/computer/) | 컴퓨터 제어: 데스크톱, 백그라운드의 애플리케이션, 에이전트 전용 디스플레이 |
| [eval](https://harness.lmms-lab.com/packages/eval/) | 에이전트 평가: 작업·시드별 실험, 실험 모음, 잠금, 실행 페이지, 자기 개선 |
| [external-agents](https://harness.lmms-lab.com/packages/external-agents/) | ACP·터미널·클라우드 코딩 세션과 제한된 범위의 Claude Code 및 Codex 작업 위임 |
| [feishu](https://harness.lmms-lab.com/packages/feishu/) | WebSocket 이벤트, 소유자 연결, 페어링, 그룹 정책을 지원하는 Feishu / Lark 봇 채널 |
| [github](https://harness.lmms-lab.com/packages/github/) | GitHub 알림을 공간으로 사용: 리뷰 요청, 멘션, CI를 이벤트로 받아 gh 명령줄로 읽고 응답 |
| [local-models](https://harness.lmms-lab.com/packages/local-models/) | 자체 GPU에서 실행하는 모델: 서비스 실행 위치(배포), 가중치와 서버, Qwen3-VL |
| [mcp-server](https://harness.lmms-lab.com/packages/mcp-server/) | MCP 클라이언트인 앱, 편집기, 에이전트를 위해 The Harness를 MCP 서버(harness mcp)로 실행 |
| [perception](https://harness.lmms-lab.com/packages/perception/) | 시각 인식: 분할, 위치 지정, 장면, 범용 비전 및 비전 언어 모델 |
| [qq](https://harness.lmms-lab.com/packages/qq/) | QQ 계정을 공간으로 사용: 그룹 및 비공개 채팅을 OneBot 11과 Agent Space Protocol을 통해 이용 |
| [watch](https://harness.lmms-lab.com/packages/watch/) | 각 도구에 저장된 로그인으로 읽는 Overleaf 커밋, Hugging Face 알림, Weights & Biases 실행 공간 |
| [workspace](https://harness.lmms-lab.com/packages/workspace/) | 연결된 작업 디렉터리의 프로젝트 파일 및 프로세스 조작 |

</details>

## 문서

- **시작 및 사용:** [빠른 시작](https://harness.lmms-lab.com/docs/getting-started/quickstart/) · [데스크톱 앱](https://harness.lmms-lab.com/docs/getting-started/desktop-app/) · [터미널](https://harness.lmms-lab.com/docs/use/terminal/) · [CLI](https://harness.lmms-lab.com/docs/use/cli/) · [아이덴티티](https://harness.lmms-lab.com/docs/use/identities/) · [중단 및 제어권 인계](https://harness.lmms-lab.com/docs/use/interrupt/)
- **모델, 안전 및 통합:** [모델 및 제공업체](https://harness.lmms-lab.com/docs/configure/models/) · [권한 및 안전](https://harness.lmms-lab.com/docs/configure/permissions/) · [앱, MCP 및 코딩 에이전트](https://harness.lmms-lab.com/docs/extend/integrations/) · [패키지](https://harness.lmms-lab.com/docs/configure/packages/)
- **개념 및 확장:** [상주 에이전트](https://harness.lmms-lab.com/docs/concepts/resident-agent/) · [4계층 제어](https://harness.lmms-lab.com/docs/concepts/harness/) · [스킬 작성](https://harness.lmms-lab.com/docs/extend/skills/) · [패키지 작성](https://harness.lmms-lab.com/docs/extend/packages/) · [Python API](https://harness.lmms-lab.com/docs/extend/python-api/)

## 개발 및 기여

```bash
pip install -e ".[dev]"
the-harness install ./packages/agent ./packages/app ./packages/external-agents ./packages/workspace --link --yes
the-harness doctor
```

사람과 자율 에이전트 모두의 기여를 환영합니다:

- **이슈 선택**: [열린 이슈](https://github.com/EvolvingLMMs-Lab/the-harness/issues)(`good first issue`, `help wanted`, `ready-for-dev`)를 살펴보거나 [GitHub Discussions](https://github.com/EvolvingLMMs-Lab/the-harness/discussions)에서 새 주제를 시작하세요.
- **확장 기능 개발**: 채팅 채널, 공간, 스킬 또는 환경 패키지를 추가하세요([패키지 작성](https://harness.lmms-lab.com/docs/extend/packages/), [채팅 채널 작성](https://harness.lmms-lab.com/docs/extend/channels/)).
- **데스크톱 및 터미널 UX 개선**: 데스크톱 웹 UI(`packages/app`) 또는 터미널 TUI(`src/harness/tui`)를 개선하세요.
- **문서 및 번역 개선**: 영어 및 중국어 가이드를 명확하고 최신 상태로 유지하세요(`docs/`).

[CONTRIBUTING.md](CONTRIBUTING.md), [AGENTS.md](AGENTS.md), [GOVERNANCE.md](GOVERNANCE.md), [docs/TESTING.md](docs/TESTING.md), [SECURITY.md](SECURITY.md), [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)를 참고하세요.

## Star 추이

Ghost Bot이나 The Harness가 작업에 도움이 된다면 저장소에 Star를 남겨 더 많은 개발자가 프로젝트를 찾을 수 있도록 도와주세요.

<p align="center">
  <a href="https://star-history.com/#EvolvingLMMs-Lab/the-harness&Date">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=EvolvingLMMs-Lab/the-harness&type=Date&theme=dark" />
      <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=EvolvingLMMs-Lab/the-harness&type=Date" />
      <img alt="Star 추이 차트" src="https://api.star-history.com/svg?repos=EvolvingLMMs-Lab/the-harness&type=Date" width="680" />
    </picture>
  </a>
</p>

## 인용

```bibtex
@misc{lmmslab2026harness,
  author = {{LMMs-Lab}},
  title = {The Harness: Automatic Control for Intelligence in Action.},
  howpublished = {\url{https://github.com/EvolvingLMMs-Lab/the-harness}},
  year = {2026}
}
```

## 라이선스

MIT 라이선스를 적용합니다. 타사 자료에는 각 자료의 이용 조건이 적용됩니다. [LICENSE](LICENSE)와 [CONTRIBUTORS.md](CONTRIBUTORS.md)를 참고하세요.
