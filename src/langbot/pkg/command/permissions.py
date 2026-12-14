from ..i18n import t


BUILTIN_GROUPS = {
    'session': ('help', 'new', 'stop', 'retry', 'undo', 'remind'),
    'info': ('whoami', 'status', 'usage'),
    'admin': ('model', 'tools', 'plugins', 'version'),
}
PERMISSION_FIELDS = ('builtin', 'plugin_permissions', 'denied_reply')
# In groups, a registered command is admitted without the group respond rules
# (@, wake-up prefix, regexp, random). Missing means off: bots created before
# the setting keep requiring them. New bots are created with it on.
GROUP_BYPASS_FIELD = 'group_bypass_respond_rules'
# Command settings an update keeps when the client did not send them.
RETAINED_FIELDS = (*PERMISSION_FIELDS, GROUP_BYPASS_FIELD)


def commands_bypass_group_rules(settings) -> bool:
    """Whether registered commands skip the group respond rules for these command settings.

    The single source of truth for the switch: runtime admission and
    ``bot.routes.preview`` both decide through this function.
    """
    return (
        isinstance(settings, dict)
        and settings.get('enabled', True) is not False
        and settings.get(GROUP_BYPASS_FIELD) is True
    )


def builtin_settings(settings, name):
    defaults = {
        'enabled': name != 'model',
        'permission': 'everyone' if name in (*BUILTIN_GROUPS['session'], 'whoami') else 'admins',
    }
    return defaults | settings.get('builtin', {}).get(name, {})


def can_run(permission, is_admin: bool):
    return permission == 'everyone' or (permission == 'admins' and is_admin)


def command_allowed(settings, owner: str, name: str, is_admin: bool) -> bool:
    """Check the selected owner only. Delegated built-ins retain both permission checks."""
    if not owner or any(name in names for names in BUILTIN_GROUPS.values()):
        builtin = builtin_settings(settings, name)
        if builtin['enabled'] and not can_run(builtin['permission'], is_admin):
            return False
    return not owner or can_run(settings.get('plugin_permissions', {}).get(f'{owner}/{name}', 'everyone'), is_admin)


def normalize_permissions(settings):
    def invalid():
        return ValueError(t('Invalid command permission settings'))

    result = {}
    if 'builtin' in settings:
        if not isinstance(settings['builtin'], dict):
            raise invalid()
        result['builtin'] = {}
        for names in BUILTIN_GROUPS.values():
            for name in names:
                if name not in settings['builtin']:
                    continue
                if not isinstance(settings['builtin'][name], dict):
                    raise invalid()
                config = builtin_settings(settings, name)
                if not isinstance(config['enabled'], bool) or config['permission'] not in ('everyone', 'admins'):
                    raise invalid()
                result['builtin'][name] = {key: config[key] for key in ('enabled', 'permission')}
    if GROUP_BYPASS_FIELD in settings:
        if not isinstance(settings[GROUP_BYPASS_FIELD], bool):
            raise ValueError(t('command_settings.group_bypass_respond_rules must be a boolean'))
        result[GROUP_BYPASS_FIELD] = settings[GROUP_BYPASS_FIELD]
    if 'denied_reply' in settings:
        if settings['denied_reply'] not in ('silent', 'notice'):
            raise invalid()
        result['denied_reply'] = settings['denied_reply']
    if 'plugin_permissions' in settings:
        permissions = settings['plugin_permissions']
        if not isinstance(permissions, dict) or any(
            not isinstance(key, str)
            or len(key.split('/')) != 3
            or not all(key.split('/'))
            or value not in ('everyone', 'admins')
            for key, value in permissions.items()
        ):
            raise invalid()
        result['plugin_permissions'] = dict(permissions)
    return result
