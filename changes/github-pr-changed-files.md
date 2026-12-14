---
github: minor
---
`github.notification` events for pull requests in watched repositories now carry `files`, the changed paths (the first 100, with `files_truncated` when there are more), so Behavior Tree conditions and the `affinity_reservoir` skill can relate pull requests that touch the same code. Each pull request update it reports costs one `pulls/<n>/files` call, at most 10 a poll; past that, or when the call fails, the event arrives without `files`.
<!-- zh -->
所关注仓库中 Pull Request 的 `github.notification` 事件现在带有 `files`，即改动的文件路径（最多 100 个，超出时带 `files_truncated`），行为树条件和 `affinity_reservoir` 技能可据此关联改动同一处代码的 Pull Request。每条 Pull Request 更新事件调用一次 `pulls/<n>/files`，每轮轮询最多 10 次；超出上限或调用失败时，事件照常送达，只是不带 `files`。
