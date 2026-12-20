<h1 align="center">
  <a href="https://agent.lmms-lab.com">
    <img alt="Ghost Bot y The Harness de LMMs-Lab" src="https://raw.githubusercontent.com/EvolvingLMMs-Lab/the-harness/main/docs/readme/header.svg" width="960">
  </a>
</h1>

<p align="center">
  <a href="README.md">English</a> &nbsp;·&nbsp;
  <a href="README.zh-CN.md">简体中文</a> &nbsp;·&nbsp;
  <a href="README.ja.md">日本語</a> &nbsp;·&nbsp;
  <a href="README.ko.md">한국어</a> &nbsp;·&nbsp;
  <strong>Español</strong> &nbsp;·&nbsp;
  <a href="https://agent.lmms-lab.com">Ghost Bot</a> &nbsp;·&nbsp;
  <a href="https://harness.lmms-lab.com/docs/getting-started/quickstart/">Inicio rápido</a> &nbsp;·&nbsp;
  <a href="https://harness.lmms-lab.com/docs/">Documentación</a> &nbsp;·&nbsp;
  <a href="https://github.com/EvolvingLMMs-Lab/the-harness/releases/latest">Versiones</a>
</p>

<p align="center">
  <strong>Un agente autónomo que vive y crece contigo.</strong><br>
  <strong>Ghost Bot</strong> sobre <strong>The Harness</strong>: memoria persistente, habilidades creadas por el propio agente y automatización local con <strong>Claude Code</strong>, <strong>Codex</strong> o cualquier LLM.
</p>

<p align="center">
  <a href="https://github.com/EvolvingLMMs-Lab/the-harness/releases/latest"><img alt="Versiones en GitHub" src="https://img.shields.io/github/v/release/EvolvingLMMs-Lab/the-harness?style=flat-square&amp;labelColor=112332&amp;color=087f9c" /></a>
  <a href="https://www.npmjs.com/package/@lmmslab/harness"><img alt="Versión en npm" src="https://img.shields.io/npm/v/@lmmslab/harness?cacheSeconds=3600&amp;style=flat-square&amp;labelColor=112332&amp;color=087f9c" /></a>
  <a href="https://pypi.org/project/the-harness/"><img alt="Versión en PyPI" src="https://img.shields.io/pypi/v/the-harness?cacheSeconds=3600&amp;style=flat-square&amp;labelColor=112332&amp;color=087f9c" /></a>
  <a href="https://discord.gg/JbxU88aZyZ"><img alt="Comunidad de Discord" src="https://img.shields.io/badge/discord-community-bc276e?style=flat-square&amp;logo=discord&amp;logoColor=white&amp;labelColor=112332" /></a>
  <a href="https://agent.lmms-lab.com/wechat/?lang=zh"><img alt="Únete a un grupo de WeChat" src="https://img.shields.io/badge/WeChat-groups-07C160?style=flat-square&amp;logo=wechat&amp;logoColor=white&amp;labelColor=112332" /></a>
  <a href="https://agent.lmms-lab.com/qq/?lang=zh"><img alt="Únete al grupo de QQ" src="https://img.shields.io/badge/QQ-group-12B7F5?style=flat-square&amp;labelColor=112332" /></a>
  <a href="LICENSE"><img alt="Licencia MIT" src="https://img.shields.io/badge/license-MIT-087f9c?style=flat-square&amp;labelColor=112332" /></a>
</p>

## Inicio rápido

**Aplicación de escritorio (macOS · Windows · Linux):** Descarga el instalador de [GitHub Releases](https://github.com/EvolvingLMMs-Lab/the-harness/releases/latest) (incluye Python y la CLI `the-harness`, sin necesidad de configurar la terminal), o instala en macOS (Apple Silicon) mediante Homebrew (`brew tap EvolvingLMMs-Lab/tap && brew install --cask EvolvingLMMs-Lab/tap/the-harness`).

**CLI y terminal** *(Python 3.11+)*:

```bash
npm install -g @lmmslab/harness   # or: pip install the-harness  /  uv tool install the-harness
the-harness                       # launch terminal chat (or: the-harness app)
```

> **No necesitas una clave de API para empezar:** ¿Ya has iniciado sesión en **Claude Code**, **Codex** o **Gemini CLI**? Al iniciarse por primera vez, los detecta automáticamente y usa tu plan actual. También puedes conectar OpenRouter, OpenAI, Anthropic, DeepSeek, Qwen o **Ollama** local.

<p align="center">
  <a href="https://agent.lmms-lab.com">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/EvolvingLMMs-Lab/the-harness/main/docs/readme/desktop-app-dark.png">
      <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/EvolvingLMMs-Lab/the-harness/main/docs/readme/desktop-app-light.png">
      <img alt="Ghost Bot en la aplicación de escritorio de The Harness" src="https://raw.githubusercontent.com/EvolvingLMMs-Lab/the-harness/main/docs/readme/desktop-app-dark.png" width="960">
    </picture>
  </a>
</p>

<p align="center">
  <a href="https://agent.lmms-lab.com">▶ Mira la demostración en vivo de 30 segundos</a>
</p>

## De un vistazo

- **`0 tokens` para eventos conocidos:** Los eventos del repositorio, el escritorio y los canales pasan primero por reflejos locales y habilidades autoverificadas; el modelo de lenguaje solo se activa cuando hace falta un nuevo juicio.
- **`0 API keys` con agentes de programación:** Delega en Claude Code, Codex, Cursor, Gemini CLI o Antigravity, o ejecútalo con ellos mediante ACP usando sus sesiones existentes; también puedes cambiar a cualquier LLM en la nube o local con una línea de configuración.
- **`1` dependencia ligera en el núcleo:** `src/harness` usa la biblioteca estándar de Python 3.11 (`+ agent-space-protocol`); los entornos (`workspace`, `browser`, `computer`) se instalan en entornos aislados de los workers al usarlos por primera vez.
- **`4` controles estrictos en los límites:** Permisos de lectura y escritura por carpeta y canal, aprobación explícita antes de actuar con tu autoridad (publicar, enviar en tu nombre, pagar o realizar acciones destructivas), límites de presupuesto diario y cesión inmediata del escritorio al usar el ratón o el teclado.

| | Agente dirigido por prompts | Ghost Bot sobre The Harness |
|---|---|---|
| **Modelo de funcionamiento** | Espera prompts o scripts cron fijos | Automatización local basada en eventos y calendario autónomo |
| **Trabajo repetitivo** | Repite turnos completos del LLM cada vez | Lo compila en reglas locales de `0-token` y habilidades autoverificadas |
| **Entre tareas** | Permanece inactivo hasta tu siguiente mensaje | Consolida la memoria, escribe las habilidades que faltan y da seguimiento a asuntos pendientes |
| **Autoridad y seguridad** | Sin restricciones o con ventanas de confirmación constantes | Autónomo en su propio espacio de trabajo; se detiene antes de usar tu autoridad |
| **Identidad y memoria** | Vinculado a un proveedor de modelos o a una sesión | Archivos locales de Markdown y Git en disco; cambia de modelo cuando quieras |

## Arquitectura

Ghost Bot funciona sobre la arquitectura de cuatro capas de The Harness. Un `tick` compartido coordina las cuatro capas sin llamar al modelo en cada paso; el `worker` de cada entorno aplica la capa de seguridad en el límite de ejecución.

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

| Capa | Función |
|---|---|
| **Modelo de lenguaje (Language model)** | Razonamiento y planificación bajo demanda, exploración abierta, creación de habilidades y ampliación del árbol de reacción. |
| **Programas y políticas aprendidas (Programs and learned policies)** | Programas locales acotados, habilidades autoverificadas y políticas aprendidas que ejecutan tareas recurrentes sin llamar al modelo. |
| **Capa reactiva (Reactive layer)** | Árbol de comportamiento siempre activo y respaldado por Git que evalúa localmente los eventos entrantes sin consumir tokens. |
| **Capa de seguridad (Safety layer)** | Controles de límites aplicados por el worker: permisos por espacio, aprobaciones explícitas del propietario, límites de presupuesto diario, cesión del control del escritorio y aislamiento de entradas no confiables. |

## CLI y paquetes

```bash
the-harness                 # talk with the agent in the terminal (alias: harness)
the-harness app             # launch the desktop app UI
the-harness ghost           # manage Ghost Bot identities, memory, and life (alias: agent)
the-harness run "task" -p   # run one task and print the answer (--json: every event)
the-harness doctor          # inspect local environment readiness
```

<details>
<summary>Más comandos de la CLI (RPC, paquetes, biblioteca de habilidades aprendidas, reproducción, MCP/ACP)</summary>

```bash
the-harness run rpc         # drive a conversation over JSON lines
the-harness install <name>  # install packages (also: list, remove, --update)
the-harness library         # inspect learned skills and reaction rules
the-harness replay          # replay a recorded run in the terminal
the-harness mcp             # run The Harness as an MCP server
the-harness acp             # run The Harness as an ACP agent for editors such as Zed
```

</details>

Las capacidades que no forman parte del núcleo ligero se distribuyen como paquetes que se instalan automáticamente al usarlos por primera vez:

- **Ghost e interfaces:** [`agent`](https://harness.lmms-lab.com/packages/agent/) (identidad, memoria, calendario y Commons de Ghost Bot), [`app`](https://harness.lmms-lab.com/packages/app/) (interfaz de escritorio), [`mcp-server`](https://harness.lmms-lab.com/packages/mcp-server/), [`acp`](https://harness.lmms-lab.com/packages/acp/)
- **Entornos y espacios:** [`workspace`](https://harness.lmms-lab.com/packages/workspace/) (repositorios y procesos vinculados), [`computer`](https://harness.lmms-lab.com/packages/computer/) (escritorio y pantallas aisladas), [`browser`](https://harness.lmms-lab.com/packages/browser/), [`github`](https://harness.lmms-lab.com/packages/github/), [`feishu`](https://harness.lmms-lab.com/packages/feishu/) (Feishu / Lark), [`qq`](https://harness.lmms-lab.com/packages/qq/), [`watch`](https://harness.lmms-lab.com/packages/watch/) (Overleaf, Hugging Face, W&B)
- **Modelos, agentes de programación y evaluación:** [`external-agents`](https://harness.lmms-lab.com/packages/external-agents/) (Claude Code, Codex, ACP), [`local-models`](https://harness.lmms-lab.com/packages/local-models/), [`perception`](https://harness.lmms-lab.com/packages/perception/), [`eval`](https://harness.lmms-lab.com/packages/eval/)

<details>
<summary><strong>Los 15 paquetes oficiales</strong> (se instalan automáticamente al usarlos por primera vez o mediante <code>the-harness install &lt;name&gt;</code>)</summary>

| Paquete | Función |
|---|---|
| [acp](https://harness.lmms-lab.com/packages/acp/) | The Harness como agente de Agent Client Protocol para editores como Zed |
| [agent](https://harness.lmms-lab.com/packages/agent/) | Ghost Bot: identidad persistente, diálogo de varios turnos y memoria privada sobre el motor de tareas de The Harness |
| [app](https://harness.lmms-lab.com/packages/app/) | La aplicación de The Harness: chats, calendario y ajustes de cada identidad en una página del host de la sesión |
| [browser](https://harness.lmms-lab.com/packages/browser/) | Búsqueda y navegación web con un navegador en segundo plano |
| [computer](https://harness.lmms-lab.com/packages/computer/) | Control de un ordenador: su escritorio, sus aplicaciones en segundo plano y pantallas propias |
| [eval](https://harness.lmms-lab.com/packages/eval/) | Evaluación del agente: experimentos con tareas y semillas, sus conjuntos de pruebas, archivos de bloqueo, páginas de ejecución y mejora autónoma |
| [external-agents](https://harness.lmms-lab.com/packages/external-agents/) | Sesiones de programación mediante ACP, terminal y nube, y delegados de Claude Code y Codex con alcance limitado |
| [feishu](https://harness.lmms-lab.com/packages/feishu/) | Canal de bot de Feishu / Lark con eventos WebSocket, vinculación al propietario, emparejamiento y políticas de grupo |
| [github](https://harness.lmms-lab.com/packages/github/) | Notificaciones de GitHub como espacio: solicitudes de revisión, menciones y CI como eventos que se leen y responden mediante la línea de comandos gh |
| [local-models](https://harness.lmms-lab.com/packages/local-models/) | Modelos en tus propias GPU: dónde se ejecutan los servicios (despliegues), sus pesos y servidores, Qwen3-VL |
| [mcp-server](https://harness.lmms-lab.com/packages/mcp-server/) | The Harness como servidor MCP (harness mcp) para aplicaciones, editores y agentes que son clientes MCP |
| [perception](https://harness.lmms-lab.com/packages/perception/) | Visión: segmentación, señalamiento, escenas, visión general y modelos de visión y lenguaje |
| [qq](https://harness.lmms-lab.com/packages/qq/) | Una cuenta de QQ como espacio: sus grupos y chats privados mediante OneBot 11, a través de Agent Space Protocol |
| [watch](https://harness.lmms-lab.com/packages/watch/) | Commits de Overleaf, notificaciones de Hugging Face y ejecuciones de Weights & Biases como espacios, consultados con las sesiones que guardan sus propias herramientas |
| [workspace](https://harness.lmms-lab.com/packages/workspace/) | Gestión de archivos y procesos del proyecto en un directorio de trabajo vinculado |

</details>

## Documentación

- **Primeros pasos y uso:** [Inicio rápido](https://harness.lmms-lab.com/docs/getting-started/quickstart/) · [Aplicación de escritorio](https://harness.lmms-lab.com/docs/getting-started/desktop-app/) · [Terminal](https://harness.lmms-lab.com/docs/use/terminal/) · [CLI](https://harness.lmms-lab.com/docs/use/cli/) · [Identidades](https://harness.lmms-lab.com/docs/use/identities/) · [Interrumpir y tomar el control](https://harness.lmms-lab.com/docs/use/interrupt/)
- **Modelos, seguridad e integraciones:** [Modelos y proveedores](https://harness.lmms-lab.com/docs/configure/models/) · [Permisos y seguridad](https://harness.lmms-lab.com/docs/configure/permissions/) · [Aplicaciones, MCP y agentes de programación](https://harness.lmms-lab.com/docs/extend/integrations/) · [Paquetes](https://harness.lmms-lab.com/docs/configure/packages/)
- **Conceptos y extensiones:** [Agente residente](https://harness.lmms-lab.com/docs/concepts/resident-agent/) · [Control de cuatro capas](https://harness.lmms-lab.com/docs/concepts/harness/) · [Escribir una habilidad](https://harness.lmms-lab.com/docs/extend/skills/) · [Escribir un paquete](https://harness.lmms-lab.com/docs/extend/packages/) · [API de Python](https://harness.lmms-lab.com/docs/extend/python-api/)

## Desarrollo y contribuciones

```bash
pip install -e ".[dev]"
the-harness install ./packages/agent ./packages/app ./packages/external-agents ./packages/workspace --link --yes
the-harness doctor
```

Las contribuciones de personas y agentes autónomos son bienvenidas:

- **Elige un issue**: Consulta los [issues abiertos](https://github.com/EvolvingLMMs-Lab/the-harness/issues) (`good first issue`, `help wanted`, `ready-for-dev`) o abre un tema en [GitHub Discussions](https://github.com/EvolvingLMMs-Lab/the-harness/discussions).
- **Crea una extensión**: Añade un canal de chat, un espacio, una habilidad o un paquete de entorno ([escribir un paquete](https://harness.lmms-lab.com/docs/extend/packages/), [escribir un canal de chat](https://harness.lmms-lab.com/docs/extend/channels/)).
- **Mejora la experiencia de escritorio y terminal**: Trabaja en la interfaz web de escritorio (`packages/app`) o en la TUI de terminal (`src/harness/tui`).
- **Mejora la documentación y las traducciones**: Mantén las guías en inglés y chino claras y actualizadas (`docs/`).

Consulta [CONTRIBUTING.md](CONTRIBUTING.md), [AGENTS.md](AGENTS.md), [GOVERNANCE.md](GOVERNANCE.md), [docs/TESTING.md](docs/TESTING.md), [SECURITY.md](SECURITY.md) y [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

## Historial de estrellas

Si Ghost Bot o The Harness te resulta útil en tu trabajo, considera darle una estrella al repositorio para que más desarrolladores lo descubran.

<p align="center">
  <a href="https://star-history.com/#EvolvingLMMs-Lab/the-harness&Date">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=EvolvingLMMs-Lab/the-harness&type=Date&theme=dark" />
      <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=EvolvingLMMs-Lab/the-harness&type=Date" />
      <img alt="Gráfico del historial de estrellas" src="https://api.star-history.com/svg?repos=EvolvingLMMs-Lab/the-harness&type=Date" width="680" />
    </picture>
  </a>
</p>

## Cita

```bibtex
@misc{lmmslab2026harness,
  author = {{LMMs-Lab}},
  title = {The Harness: Automatic Control for Intelligence in Action.},
  howpublished = {\url{https://github.com/EvolvingLMMs-Lab/the-harness}},
  year = {2026}
}
```

## Licencia

MIT; el material de terceros conserva sus propias condiciones. Consulta [LICENSE](LICENSE) y [CONTRIBUTORS.md](CONTRIBUTORS.md).
