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
