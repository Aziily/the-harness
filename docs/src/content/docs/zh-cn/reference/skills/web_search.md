---
title: "web_search"
---

在程序中搜索网页。

- **层**: base (可选，仅在配置启用时可用)
- **所需服务**: search
- **依赖 skill**: –
- **冲突 skill**: –
- **永不移除**: 否
- **Mixin**: `skills.web_search:WebSearch`
- **清单**: `skills/web_search/skill.toml`

<a id="functions"></a>

## 函数

### `search`

```python
def search(query, results=5)
```

按 `query` 搜索网页，返回包含 `title`、`url` 和 `text` 的结果列表。最多返回 `results` 条，取值范围为 1 到 10。

<a id="what-the-model-reads"></a>

## 模型读到的内容

启用核心 skill 后，工作区提示词包中的内容如下。

```text
  search(query, results=5)          search the web: a list of {"title", "url", "text"},
                                    at most results (1 to 10)
```
