import React from 'react';
import { useTranslation } from 'react-i18next';
import { ThumbsUp, ThumbsDown, Heart } from 'lucide-react';
import { FeedbackRecord } from '../types/monitoring';
import { RecordDisclosure } from './record-rows';
import { TabState } from './TabState';

interface FeedbackListProps {
  feedback: FeedbackRecord[];
  loading?: boolean;
  onViewMessage?: (messageId: string) => void;
}

export function FeedbackList({
  feedback,
  loading,
  onViewMessage,
}: FeedbackListProps) {
  const { t } = useTranslation();
  const [expandedId, setExpandedId] = React.useState<string | null>(null);

  const toggleExpand = (id: string) => {
    setExpandedId(expandedId === id ? null : id);
  };

  if (loading) {
    return <TabState loading rows={6} />;
  }

  if (!feedback || feedback.length === 0) {
    return (
      <TabState
        icon={<Heart className="w-16 h-16 text-muted-foreground/50" />}
        title={t('monitoring.feedback.noFeedback')}
        hint={t('monitoring.feedback.noFeedbackDescription')}
      />
    );
  }

  return (
    <ul className="divide-y divide-border/70">
      {feedback.map((item) => {
        const positive = item.feedbackType === 'like';
        const Icon = positive ? ThumbsUp : ThumbsDown;
        const stream = item.streamId;
        return (
          <RecordDisclosure
            key={item.id}
            expanded={expandedId === item.id}
            toggle={() => toggleExpand(item.id)}
            open={
              stream && onViewMessage ? () => onViewMessage(stream) : undefined
            }
            title={
              <>
                <span
                  className={
                    'inline-flex items-center gap-1.5 font-medium ' +
                    (positive
                      ? 'text-emerald-700 dark:text-emerald-400'
                      : 'text-destructive')
                  }
                >
                  <Icon className="size-4" />
                  {t(
                    positive
                      ? 'monitoring.feedback.like'
                      : 'monitoring.feedback.dislike',
                  )}
                </span>
                {item.inaccurateReasons?.map((reason, index) => (
                  <span
                    key={index}
                    className="rounded-lg bg-destructive/5 px-2 py-0.5 text-xs text-destructive"
                  >
                    {reason}
                  </span>
                ))}
              </>
            }
            timestamp={item.timestamp}
            context={[item.botName, item.pipelineName, item.platform]
              .filter(Boolean)
              .join(' · ')}
            preview={item.feedbackContent}
            fields={[
              [t('monitoring.messageList.bot'), item.botName],
              [t('monitoring.filters.processor'), item.pipelineName],
              [t('monitoring.sessions.sessionId'), item.sessionId],
              [t('monitoring.feedback.userId'), item.userId],
              [t('monitoring.feedback.messageId'), item.messageId],
              [t('monitoring.feedback.streamId'), item.streamId],
            ]}
          />
        );
      })}
    </ul>
  );
}
