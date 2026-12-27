# ModelBudget

A [LangBot](https://github.com/langbot-app/LangBot) command that estimates what a model would cost for a number of tokens. It reads a public price list, so it makes no LLM call and needs no API key.

## Usage

```
!modelbudget <model> <input tokens> <output tokens>
```

For example, `!modelbudget gpt-4o-mini 1000000 200000` replies in this form (prices change):

```
gpt-4o-mini: $0.07300947
1,000,000 input tokens at $0.04056082 per million
200,000 output tokens at $0.16224325 per million
Source: DropRouter list of current prices. Caching, fallback routes and tools can change the bill.
```

Token counts are whole numbers without separators. If the model ID is unknown, the reply suggests similar IDs.

## Configuration

| Setting | Values | Default |
| --- | --- | --- |
| Price source | `DropRouter`, `OpenRouter` | `DropRouter` |

Model IDs differ between sources: `gpt-4o-mini` on DropRouter is `openai/gpt-4o-mini` on OpenRouter.

## What the estimate covers

The estimate uses the listed input and output prices for text. It leaves out cached input, fallback routes, tools and higher prices for long inputs. When DropRouter lists a long-input price for a model, the reply says from how many tokens it applies.

## Privacy

The plugin downloads the whole price list from the selected source and keeps it in memory for five minutes. It does not send the model ID, the token counts or any chat content. It stores nothing.

## Disclosure

This plugin was contributed by the operator of DropRouter, which is the default price source.
