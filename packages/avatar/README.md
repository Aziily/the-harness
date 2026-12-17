# avatar

Standalone Character & Embodiment Protocol (`v0.1`), `.charpack` asset bundle schema, and cross-target body-language runtime for The Harness, Ghost Bot, and OpenAgentWorld.

## Layout

| Path | Purpose |
| --- | --- |
| `package.toml` | Package manifest (`harness >=0.92.0,<2`, zero runtime dependencies). |
| `SPEC.md` | Character & Embodiment Protocol v0.1 specification (resident invariants + developer protocol). |
| `schemas/character.manifest.schema.json` | JSON Schema (Draft 2020-12) for the 4-layer `.charpack` manifest. |
| `schemas/body.protocol.schema.json` | JSON Schema (Draft 2020-12) for runtime body state, gestures, neutral events, proprioception, and compiled frames. |
| `harness_avatar/` | Pure Python 3.11 standard-library bundle loader, verifier, slot mutator, fallback resolver, and cross-target compilers. |
| `runtime/body_runtime.js` | Zero-dependency native ES Module runtime with numerical and fallback parity across Node and browsers. |
| `tests/` | Python protocol/contract tests and Node ESM runtime tests. |

## Quick start

### Python (`harness_avatar`)

```python
from pathlib import Path
from harness_avatar import BodyGesture, BodyState, compile_frame, load_charpack, proprioception_summary

pack = load_charpack(Path("neon.charpack"))
state = BodyState(mood="curious", intensity=0.6, energy=0.8, activity="thinking", context_mode="talk", gaze=(0.2, 0.1))
frame = compile_frame(pack.manifest, state, gesture=BodyGesture(kind="tilt", duration_ms=450, intensity=0.5))
summary = proprioception_summary(pack.manifest, state, active_target=frame.target)
print(frame.target, summary.to_prompt_line())
```

### Browser / Node ESM (`runtime/body_runtime.js`)

```js
import { createBodyRuntime } from "./runtime/body_runtime.js";

const runtime = createBodyRuntime(manifest, {
  supportedTargets: ["live2d", "avatar_25d", "anchor_image", "monogram"],
  onEvent: (event) => console.log("neutral event:", event),
});

const frame = runtime.setState({ mood: "focused", activity: "working", context_mode: "work" });
console.log(frame.target, frame.params);
```

## Verification

```bash
python tools/check.py avatar
python -m unittest -v packages/avatar/tests/test_avatar_protocol.py
node --test packages/avatar/tests/body_runtime.test.mjs
```
