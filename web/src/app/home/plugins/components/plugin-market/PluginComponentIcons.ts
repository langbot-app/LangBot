import {
  AppWindow,
  AudioWaveform,
  Bot,
  Book,
  Hash,
  Wrench,
  type LucideIcon,
} from 'lucide-react';

export const pluginComponentIconMap: Record<string, LucideIcon> = {
  Tool: Wrench,
  EventListener: AudioWaveform,
  Command: Hash,
  KnowledgeEngine: Book,
  Page: AppWindow,
  Runner: Bot,
};
