export type ListName =
  'allowed_senders' | 'allowed_chats' | 'input_files' | 'reply_files';

export const entries = (text: string) =>
  text.replace(/\r\n/g, '\n').split('\n').filter(Boolean);

function fixedValue(value: string) {
  return (
    value.length > 0 &&
    [...value].length <= 255 &&
    value.trim() === value &&
    !/[\p{C}\p{Z}]/u.test(value.replaceAll(' ', '')) &&
    !/\{[{#%]/.test(value)
  );
}

export function chatRows(value: string) {
  const rows = entries(value);
  // Split only once. Platform IDs can contain colons.
  return (rows.length ? rows : ['group:']).map((row) => {
    const i = row.indexOf(':');
    return { kind: i < 0 ? '' : row.slice(0, i), id: row.slice(i + 1) };
  });
}

export function validList(name: ListName, text: string) {
  const items = entries(text);
  const files = name.endsWith('_files');
  if (!items.length) return files;
  if (items.length > (files ? 20 : 256) || new Set(items).size !== items.length)
    return false;
  return items.every(
    (item) =>
      fixedValue(item) &&
      !/[*?]/.test(item) &&
      (!files || (!/[/\\]/.test(item) && item !== '.' && item !== '..')) &&
      (name !== 'allowed_chats' || /^(group|person):\S/.test(item)),
  );
}

/** Keep the platform ID intact, including embedded underscores and colons. */
export function chatSelections(chats: string) {
  return entries(chats).map((line) => line.replace(':', '_'));
}

export function scopeAfterChatSelection(
  chats: string,
  senders: string,
  picked: string[],
) {
  const nextChats = picked.map((line) => line.replace('_', ':')).join('\n');
  // A private chat identifies its one participant. A group name or last speaker
  // cannot grant permission to a group member.
  const prev = entries(chats);
  const ids = entries(senders);
  const onlyPrivate = picked.length === 1 && picked[0].startsWith('person_');
  if (!prev.length && !ids.length && onlyPrivate)
    return [nextChats, picked[0].slice('person_'.length)] as const;
  if (
    prev.length === 1 &&
    ids.length === 1 &&
    prev[0] === 'person:' + ids[0] &&
    prev[0] !== nextChats
  ) {
    return [nextChats, ''] as const;
  }
  return [nextChats, senders] as const;
}

export function canSelectCandidate(
  item: { bot_uuid: string; session: string; type: string; id: string },
  bot: string,
  peopleOnly: boolean,
) {
  return (
    !!bot &&
    item.bot_uuid === bot &&
    (item.type === 'person' || (!peopleOnly && item.type === 'group')) &&
    typeof item.id === 'string' &&
    fixedValue(item.id) &&
    !/[*?]/.test(item.id) &&
    item.session === item.type + '_' + item.id &&
    (peopleOnly || fixedValue(item.type + ':' + item.id))
  );
}
