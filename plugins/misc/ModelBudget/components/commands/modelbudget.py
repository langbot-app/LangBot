from __future__ import annotations

import difflib
from decimal import Decimal
from typing import AsyncGenerator

from langbot_plugin.api.definition.components.command.command import Command
from langbot_plugin.api.entities.builtin.command.context import CommandReturn, ExecuteContext

from pricing import SOURCES, CatalogError, estimate

USAGE = 'modelbudget <model> <input tokens> <output tokens>'
HELP = f'Usage: {USAGE}\nExample: modelbudget gpt-4o-mini 1000000 200000'
MAX_DIGITS = 15


def parse_count(value: str) -> int | None:
    if value.isascii() and value.isdigit() and len(value) <= MAX_DIGITS:
        return int(value)
    return None


def format_usd(amount: Decimal) -> str:
    """At least two decimals, and up to eight when the amount needs them."""
    if 0 < amount < Decimal('0.00000001'):
        return 'less than $0.00000001'
    whole, _, fraction = f'{amount:,.8f}'.partition('.')
    return f'${whole}.{fraction.rstrip("0").ljust(2, "0")}'


class ModelBudgetCommand(Command):
    def __init__(self) -> None:
        super().__init__()

        @self.subcommand(name='', help='Show how to use this command', usage='modelbudget')
        async def usage(self: ModelBudgetCommand, context: ExecuteContext) -> AsyncGenerator[CommandReturn, None]:
            yield CommandReturn(text=HELP)

        @self.subcommand(name='*', help='Estimate the cost of a model in USD', usage=USAGE)
        async def quote(self: ModelBudgetCommand, context: ExecuteContext) -> AsyncGenerator[CommandReturn, None]:
            yield CommandReturn(text=await self.quote(context.crt_params))

    async def quote(self, params: list[str]) -> str:
        if len(params) != 3:
            return HELP
        model, *raw_counts = params
        counts = [parse_count(value) for value in raw_counts]
        if None in counts:
            return f'Token counts must be whole numbers of 0 or more, without separators.\n{HELP}'

        name = self.plugin.get_source()
        source = SOURCES[name]
        try:
            rates = await self.plugin.catalog.rates(name)
        except CatalogError:
            return f'{source.label} prices are not available right now. Try again later.'

        rate = rates.get(model)
        if rate is None:
            similar = difflib.get_close_matches(model, rates, n=3)
            hint = f'\nSimilar: {", ".join(similar)}' if similar else ''
            return f'Unknown text model for {source.label}.{hint}\nAll models: {source.models_page}'

        input_tokens, output_tokens = counts
        lines = [
            f'{model}: {format_usd(estimate(rate, input_tokens, output_tokens))}',
            f'{input_tokens:,} input tokens at {format_usd(rate.input)} per million',
            f'{output_tokens:,} output tokens at {format_usd(rate.output)} per million',
            f'Source: {source.label} list of current prices. Caching, fallback routes and tools can change the bill.',
        ]
        if rate.long_from is not None:
            lines.append(f'Single requests from {rate.long_from:,} input tokens cost more; this is not included.')
        return '\n'.join(lines)
