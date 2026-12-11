/** A chat a workspace bot has talked in (``GET /monitoring/session-candidates``). */
export type SessionType = 'person' | 'group';

export interface SessionCandidate {
  bot_uuid: string;
  bot_name: string | null;
  platform: string | null;
  session: string;
  type: SessionType;
  id: string;
  display_name: string | null;
  last_sender_name: string | null;
  last_active: string | null;
  message_count: number;
}

/** A Feishu-compatible push link bound to one bot conversation. */
export interface SessionPushWebhook {
  uuid: string;
  name: string;
  bot_uuid: string;
  session_id: string | null;
  target_type: 'person' | 'group';
  target_id: string;
  /** Null when the caller lacks resource.manage. */
  url: string | null;
  /** Null when signing is off or the caller lacks resource.manage. */
  secret: string | null;
  credentials_visible: boolean;
  keywords: string[];
  enabled: boolean;
  last_used_at: string | null;
  last_error: string | null;
  created_at: string;
}
