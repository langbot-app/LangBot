"""Ownership of a private onboarding pipeline, shared by setup and route selection."""


def personal_owner(config: dict | None) -> str | None:
    marker = (config or {}).get('onboarding')
    # Any owner-only scenario marks its processor with the bot it belongs to.
    if isinstance(marker, dict) and marker.get('owner_bot_uuid'):
        return marker['owner_bot_uuid']
    return None


def requires_personal_copy(pipeline: dict, bot_uuid: str, shared: bool) -> bool:
    return bool(pipeline.get('is_default') or shared or personal_owner(pipeline.get('config')) != bot_uuid)
