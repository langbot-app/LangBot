# ModelBudget 模型费用估算

一个 [LangBot](https://github.com/langbot-app/LangBot) 命令插件，按 token 数量估算模型费用。它读取公开价格表，不调用大模型，也不需要 API Key。

## 用法

```
!modelbudget <模型> <输入 token 数> <输出 token 数>
```

例如：`!modelbudget gpt-4o-mini 1000000 200000`。token 数为不带分隔符的整数。如果模型 ID 不存在，回复会给出相近的 ID。

## 配置

| 设置 | 可选值 | 默认值 |
| --- | --- | --- |
| 价格来源 | `DropRouter`、`OpenRouter` | `DropRouter` |

不同来源的模型 ID 不同：DropRouter 的 `gpt-4o-mini` 在 OpenRouter 上是 `openai/gpt-4o-mini`。

## 估算范围

估算使用价格表中的文本输入和输出价格，不包含缓存输入、备用线路、工具调用以及长输入的更高价格。如果 DropRouter 为某个模型列出了长输入价格，回复会说明从多少 token 开始适用。

## 隐私

插件从所选来源下载完整价格表，并在内存中保留五分钟。它不会发送模型 ID、token 数或任何聊天内容，也不保存任何数据。

## 说明

本插件由 DropRouter 的运营者贡献，DropRouter 是默认价格来源。
