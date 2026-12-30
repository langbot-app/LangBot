const campaignKeys = [
  'utm_source',
  'utm_medium',
  'utm_campaign',
  'utm_content',
  'utm_term',
  'ref',
];

// React Router replaces / with /login. Keep only the initial campaign in
// memory across that navigation, never OAuth state, user codes or fragments.
const cloud =
  typeof window !== 'undefined' &&
  window.location.hostname === 'cloud.langbot.app';
const invite =
  typeof window !== 'undefined' &&
  window.location.pathname === '/invitations/accept';
const website =
  cloud && /^https:\/\/(www\.)?langbot\.app\//.test(document.referrer);
const incoming = new URLSearchParams();
if (cloud) {
  const query = new URLSearchParams(window.location.search);
  for (const key of campaignKeys) {
    const value = query.get(key)?.trim();
    if (value) incoming.set(key, value.slice(0, 128));
  }
}

export function spaceLink(href: string, entry: string): string {
  if (!href.startsWith('https://space.langbot.app/')) return href;
  const url = new URL(href);
  if (campaignKeys.some((key) => url.searchParams.has(key))) return href;

  const params = new URLSearchParams(incoming);
  if (!params.has('utm_source') && !params.has('ref')) {
    params.set(
      'utm_source',
      website ? 'langbot_site' : cloud ? 'cloud' : 'local_webui',
    );
    if (!params.has('utm_medium')) {
      params.set(
        'utm_medium',
        invite ? 'invitation' : website ? 'referral' : 'app',
      );
    }
    if (!params.has('utm_campaign')) params.set('utm_campaign', 'signup');
    if (!params.has('utm_content'))
      params.set('utm_content', invite ? 'workspace_invite' : entry);
  }
  for (const [key, value] of params) url.searchParams.set(key, value);
  return url.href;
}
