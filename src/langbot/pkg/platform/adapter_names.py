"""Canonical names for built-in Omni adapters and saved pre-release configs."""

OMNI_ADAPTER_NAMES = frozenset(
    {
        'telegram',
        'zalo',
        'discord',
        'qqofficial',
        'lark',
        'dingtalk',
        'slack',
        'kook',
        'wecom',
        'wecombot',
        'wecomcs',
        'officialaccount',
        'line',
        'whatsapp',
    }
)


def canonical_adapter_name(name: str) -> str:
    """Resolve saved built-in IDs while preserving unrelated custom adapter names."""
    if name == 'http-bot-omni':
        return 'http_bot'
    if name in ('aiocqhttp-omni', 'aiocqhttp-eba'):
        return 'onebot-v11'
    if name.endswith('-eba') and name[:-4] in OMNI_ADAPTER_NAMES:
        return f'{name[:-4]}-omni'
    return name
