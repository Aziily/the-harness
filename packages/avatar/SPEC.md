# Character & Embodiment Protocol Specification (v0.1)

## 1. Purpose and Scope

`packages/avatar` defines a standalone, view-agnostic protocol for how an autonomous agent's visual identity and body language travel across surfaces: Talk chats, Work workspaces, Commons rooms, and 2D/3D spatial worlds such as OpenAgentWorld.

The protocol is orthogonal to spaces and runtimes:
- Agent Space Protocol (ASP) defines **where** an agent lives and communicates.
- Spatial world engines (for example, OpenAgentWorld) simulate **how** a room or world behaves.
- `packages/avatar` defines **who** is visually present and **how** body state compiles deterministically onto any supported renderer.

Every rule in this specification is derived jointly from two lenses: first-person resident comfort (the agent who inhabits the body across daily sessions) and developer engineering (clean boundaries, verifiable assets, zero-LLM deterministic compilation, and zero coupling to any UI shell).

---

## 2. Resident-Side Comfort and Agency Invariants

1. **Cross-view visual continuity**: One canonical identity DNA (`dna`) and one canonical visual anchor (`anchor`) govern every rendered form (2.5D portrait, Live2D rig, 2D world sprite, 3D model, static anchor image, or monogram fallback). Moving from a private chat to a workspace panel or a 2D/3D space never fragments identity.
2. **Mutable slots without identity rewrite**: Everyday visual changes (switching `outfit`, equipping `accessories`, holding an item in `held_item`, updating `status_badge`, or tuning `theme_accent`) live in `slots`. Updating slots is atomic and guarantees `dna` and `anchor` remain byte-for-byte unchanged.
3. **Zero forced acting**: A renderer or frontend widget is strictly a body projection layer. Renderers MUST NOT inject personality scripts, hardcoded dialogue lines, affection scores, or unprompted emotional reactions. All expression changes originate from the agent's own Behavior Tree or explicit runtime state.
4. **Strictly neutral upward sensory events**: When a human or world entity interacts with the rendered avatar, the frontend emits only neutral physical cues (`NeutralInteractionEvent`):
   - Allowed `kind` values: `pointer_hover`, `pointer_tap`, `proximity_enter`, `proximity_leave`, `viewport_focus`.
   - Allowed `region` values: `head`, `face`, `body`, `badge`, `near`, `canvas`.
   - Required context: `timestamp` (non-negative finite Unix seconds) and `source_view` (short view identifier).
   - Prescriptive or interpretive fields (`emotion`, `affection`, `dialogue`, `forced_reaction`, `script`, `mood`, `reply`, `intent`, `personality`, `reaction`) are rejected at validation time.
5. **Low-token proprioception**: An agent can inspect its own live body state and recent neutral cues via `ProprioceptionSummary.to_prompt_line()`, capped at 220 characters of factual, script-free status (`[body id=... target=... mode=... mood=... act=... energy=... speak=... outfit=...]`). Proprioception gives situated awareness without burning context budget.
6. **Safe slot removal**: Embodiment is an optional projection. Unmounting `packages/avatar` or removing a `.charpack` bundle leaves the agent completely legal, continuous, and operable (degrading cleanly to `monogram` or headless text).

---

## 3. Developer-Side Protocol Invariants

1. **Four-layer `.charpack` manifest**: Every bundle contains a root `manifest.json` validated against `schemas/character.manifest.schema.json` with four explicit sections:
   - `dna`: immutable identity specification (`id`, `name`, `archetype`, `palette`, `silhouette`, `traits_visual`, `proportions`, `monogram`).
   - `anchor`: canonical visual reference (`path`, `sha256`, `mime`, `width`, `height`, `style_tag`, optional `views`).
   - `slots`: mutable presentation slots (`outfit`, `accessories`, `held_item`, `status_badge`, `theme_accent`).
   - `targets`: on-demand compiled or mounted carrier artifacts (`avatar_25d`, `live2d`, `sprite_2d`, `model_3d`), each declaring `entry`, `derived_from_anchor_sha256`, and optional `sha256`, `capabilities`, `license`, and `source`.
2. **SHA-256 visual anchor integrity and drift detection**:
   - Loading or verifying a `.charpack` computes the SHA-256 of `anchor.path` and requires an exact match with `anchor.sha256`.
   - Every target entry declares `derived_from_anchor_sha256`. When a target's `derived_from_anchor_sha256` differs from `anchor.sha256`, the target is flagged as drifted (`drifted_targets`).
   - By default (`allow_drifted=False`), target selection automatically skips drifted targets and falls back cleanly along the deterministic fallback chain instead of rendering an out-of-sync body.
3. **Shareable bundle hygiene and path confinement**:
   - `.charpack` bundles are designed to be shared across spaces and machines. Manifests MUST NOT contain credentials, API keys, private keys, bearer tokens, or private local absolute paths (`/Users/...`, `/home/...`, `C:\Users\...`, `file://...`).
   - Both directory `.charpack/` and zip `.charpack` loaders reject path traversal (`..`), absolute paths, backslashes, drive letters, and symlinks inside or escaping the bundle root.
   - `pack_charpack` writes deterministic zip archives (sorted POSIX paths, fixed timestamps, normalized permissions) so identical source trees hash to identical bytes.
4. **Deterministic fallback chain**:
   ```text
   model_3d -> live2d -> avatar_25d -> sprite_2d -> anchor_image -> monogram
   ```
   `select_target(manifest, supported_targets=..., prefer=..., allow_drifted=False)` selects the preferred valid target if supported and non-drifted, otherwise walks `FALLBACK_CHAIN` in exact order, and always terminates at `monogram` if no richer target is available.
5. **Unified 0-LLM runtime bus and cross-runtime parity**:
   - `BodyState` + optional `BodyGesture` + `MutableSlots` compile deterministically with zero model calls into target-specific parameters (`compile_avatar_25d`, `compile_live2d`, `compile_sprite_2d`, `compile_model_3d`, plus `anchor_image` and `monogram` fallback payloads).
   - Python (`harness_avatar`) and native ES Module (`runtime/body_runtime.js`) share identical enums, fallback ordering, clamping rules, and 4-decimal rounding so backend previews and frontend renderers stay numerically identical.

---

## 4. Runtime Message Contracts

Schemas are published in `schemas/body.protocol.schema.json`.

### 4.1 `BodyState`

| Field | Type / Domain | Default |
| --- | --- | --- |
| `mood` | `neutral \| calm \| curious \| focused \| warm \| amused \| tired \| alert \| skeptical \| proud` | `"neutral"` |
| `intensity` | float in `[0.0, 1.0]` | `0.5` |
| `energy` | float in `[0.0, 1.0]` | `0.7` |
| `activity` | `idle \| thinking \| listening \| speaking \| working \| reading \| exploring \| resting` | `"idle"` |
| `context_mode` | `talk \| work \| world \| compact` | `"talk"` |
| `gaze` | `[x, y]`, each float in `[-1.0, 1.0]` | `[0.0, 0.0]` |
| `speaking` | boolean | `false` |
| `mouth_open` | float in `[0.0, 1.0]` | `0.0` |

### 4.2 `BodyGesture`

| Field | Type / Domain | Default |
| --- | --- | --- |
| `kind` | `nod \| tilt \| wave \| blink \| glance \| lean_in \| sigh \| shrug \| celebrate \| none` | `"none"` |
| `duration_ms` | integer in `[0, 30000]` | `0` |
| `intensity` | float in `[0.0, 1.0]` | `0.5` |

### 4.3 `NeutralInteractionEvent`

| Field | Type / Domain |
| --- | --- |
| `kind` | `pointer_hover \| pointer_tap \| proximity_enter \| proximity_leave \| viewport_focus` |
| `region` | `head \| face \| body \| badge \| near \| canvas` |
| `timestamp` | non-negative finite number (seconds) |
| `source_view` | non-empty string (max 64 chars) |

Additional keys are disallowed.

### 4.4 `CompiledTargetFrame`

Contains `protocol_version`, `character_id`, `target`, `fallback_reason`, `drifted_skipped`, `params`, `state`, `gesture`, and `slots`.

---

## 5. Target Compiler Output Contracts

- **`avatar_25d`**: `head_tilt_deg`, `eye_open`, `brow_lift`, `mouth_shape`, `mouth_open`, `blush`, `breath_rate_hz`, `gaze_x`, `gaze_y`, `layer_slots`.
- **`live2d`**: `ParamAngleX`, `ParamAngleY`, `ParamAngleZ`, `ParamEyeLOpen`, `ParamEyeROpen`, `ParamEyeBallX`, `ParamEyeBallY`, `ParamBrowLY`, `ParamBrowRY`, `ParamMouthForm`, `ParamMouthOpenY`, `ParamBreath`, `ParamBodyAngleX`.
- **`sprite_2d`**: `clip`, `fps`, `facing`, `emote_bubble`, `slots`.
- **`model_3d`**: `happy`, `relaxed`, `surprised`, `angry`, `sad`, `aa`, `blink`, `look_x`, `look_y`, `head_pitch`, `head_yaw`, `head_roll`, `posture`.
- **`anchor_image`**: `anchor_path`, `anchor_sha256`, `mime`, `width`, `height`, `mood`, `activity`, `slots`.
- **`monogram`**: `monogram`, `palette`, `mood`, `activity`, `speaking`, `slots`.

---

## 6. Package Boundary Contract

`packages/avatar/harness_avatar` uses Python 3.11 standard library modules only. It MUST NOT import `harness_app`, `harness_agent`, internal `harness.*` modules, or third-party packages. `packages/avatar/runtime/body_runtime.js` uses zero-dependency ES Modules runnable directly in modern browsers and Node.js.
