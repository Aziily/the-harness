---
title: "web"
---

在程序中读取网页。

- **层**: base (可选，仅在配置启用时可用)
- **所需服务**: –
- **依赖 skill**: –
- **冲突 skill**: –
- **永不移除**: 否
- **Mixin**: `skills.web:Web`
- **清单**: `skills/web/skill.toml`

<a id="functions"></a>

## 函数

### `fetch`

```python
def fetch(url, start=0)
```

读取 HTTP 或 HTTPS 地址。HTML 页面返回正文和链接地址，其他内容原样返回。从第 `start` 个字符开始，最多返回 100000 个字符，并说明如何继续读取。

<a id="what-the-model-reads"></a>

## 模型读到的内容

启用核心 skill 后，工作区提示词包中的内容如下。

```text
  fetch(url, start=0)               the text of a page (http, https): an HTML page as
                                    its text with the addresses of its links, anything
                                    else as it is; at most 100000 characters from
                                    character start, then how to read on
```
