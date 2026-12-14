"""Map GWPad directory responses to public LangBot entities."""

from langbot_plugin.api.entities.builtin.platform import entities


def identifier(value: str | int, *, group: bool = False) -> str:
    uid = str(value).strip()
    if not uid or ',' in uid or any(c.isspace() for c in uid) or uid.endswith('@chatroom') != group:
        raise ValueError('Invalid GWPad group or user ID')
    return uid


def field(row: dict, *keys: str) -> str:
    for key in keys:
        value = row.get(key)
        if isinstance(value, dict):
            value = value.get('string')
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ''


def user(row: dict) -> entities.User:
    uid = field(row, 'UserName', 'user_name', 'wxid')
    return entities.User(
        id=uid,
        nickname=field(row, 'NickName', 'nick_name', 'nickname') or uid,
        remark=field(row, 'Remark', 'remark') or None,
        avatar_url=field(row, 'BigHeadImgUrl', 'SmallHeadImgUrl', 'avatar_url') or None,
    )


def group(row: dict, chat: str) -> entities.UserGroup:
    gid = field(row, 'ChatroomUserName', 'id', 'group_id') or chat
    if gid != chat:
        raise ValueError('GWPad returned a different group')
    count = row.get('MemberCount', row.get('member_count'))
    return entities.UserGroup(
        id=chat,
        name=field(row, 'NickName', 'name', 'DisplayName', 'display_name', 'group_name') or chat,
        description=field(row, 'Announcement') or None,
        member_count=count if isinstance(count, int) and count > 0 else None,
        avatar_url=field(row, 'AvatarUrl', 'avatar_url') or None,
        owner_id=field(row, 'ChatRoomOwner', 'owner_id') or None,
    )


def members(data: dict, chat: str) -> dict[str, entities.UserGroupMember]:
    if field(data, 'ChatroomUserName', 'chatroom_user_name') not in ('', chat):
        raise ValueError('GWPad returned members of a different group')
    room = data.get('NewChatroomData') or data.get('member_data')
    rows = room.get('ChatRoomMember', room.get('chatroom_member_list')) if isinstance(room, dict) else None
    if not isinstance(rows, list):
        raise ValueError('GWPad did not return group members')
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        person = user(row)
        uid = str(person.id)
        if not uid or uid.endswith('@chatroom'):
            continue
        name = field(row, 'DisplayName', 'display_name')
        if not name or name == uid:
            name = person.nickname
        result[uid] = entities.UserGroupMember(group_id=chat, user=person, display_name=' '.join(name.split()))
    count = room.get('MemberCount', room.get('member_count'))
    if len(result) != len(rows) or (count is not None and count != len(result)):
        raise ValueError('Incomplete GWPad group roster')
    return result
