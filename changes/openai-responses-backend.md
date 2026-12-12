---
core: minor
agent: patch
---
Added the opt-in `openai_responses` backend for the OpenAI Responses API / Open Responses (`/v1/responses`) protocol, including a shared URL resolver with L4 network isolation, stateless `store: false` request/tool/reasoning mapping with prefix-mutation invalidation, full indexed SSE streaming with non-streaming parity, and strict `incomplete` and 404/405 error handling.
<!-- zh -->
新增可选启用的 `openai_responses` 后端以支持 OpenAI Responses API / Open Responses（`/v1/responses`）协议，包括与 L4 网络隔离共享的统一 URL 解析器、无状态 `store: false` 请求/工具/推理项映射与前缀变更自动失效、完整的索引式 SSE 流式状态机与非流式输出一致性，以及严格的 `incomplete` 与 404/405 诊断错误处理。
