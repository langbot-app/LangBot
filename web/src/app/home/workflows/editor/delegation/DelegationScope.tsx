import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { useCurrentWorkspace } from '@/app/infra/http';
import { SessionMultiSelector } from '@/app/home/components/session-select/SessionSelect';
import DelegationList from './DelegationList';
import {
  canSelectCandidate,
  chatSelections,
  entries,
  scopeAfterChatSelection,
  validList,
} from './delegation-fields';

type Props = {
  botId: string;
  chats: string;
  senders: string;
  onChange: (chats: string, senders: string) => void;
  invalid?: boolean;
};

export default function DelegationScope({
  botId,
  chats,
  senders,
  onChange,
  invalid = false,
}: Props) {
  const { t } = useTranslation();
  const workspace = useCurrentWorkspace();
  const canRead = Boolean(workspace?.permissions.includes('resource.view'));
  const [manual, setManual] = useState(false);
  const chatIds = chatSelections(chats);
  const senderIds = entries(senders);
  const privateOnly =
    chatIds.length === 1 &&
    senderIds.length === 1 &&
    chatIds[0] === 'person_' + senderIds[0];
  const chatValid = validList('allowed_chats', chats);
  const senderValid = validList('allowed_senders', senders);
  // Unrecognized stored values stay editable without silently rewriting them.
  const malformed = Boolean((chats && !chatValid) || (senders && !senderValid));
  const editIds = manual || malformed || !canRead;
  const lookup = botId && canRead && !editIds;
  const hint = t('workflows.delegation.emptyHint');
  return (
    <div className="min-w-0 space-y-3" data-testid="workflow-scope">
      {botId && canRead && (
        <div className="flex justify-end">
          <Button
            type="button"
            size="sm"
            variant="ghost"
            className="h-7 px-1 text-xs"
            data-testid="workflow-scope-manual"
            disabled={malformed}
            onClick={() => setManual(!editIds)}
          >
            {t('workflows.delegation.' + (editIds ? 'recent' : 'manualIds'))}
          </Button>
        </div>
      )}
      {!botId && !editIds && (
        <p className="text-sm text-muted-foreground">
          {t('workflows.delegation.chooseBot')}
        </p>
      )}
      {editIds && (
        <>
          <DelegationList
            name="allowed_chats"
            value={chats}
            onChange={(value) => onChange(value, senders)}
            invalid={invalid && !chatValid}
          />
          <DelegationList
            name="allowed_senders"
            value={senders}
            onChange={(value) => onChange(chats, value)}
            invalid={invalid && !senderValid}
          />
        </>
      )}
      {lookup && (
        <div className="space-y-4" key={botId}>
          <div className="space-y-1.5">
            <h4 className="text-sm font-medium">
              {t('workflows.delegation.allowed_chats')}
            </h4>
            <SessionMultiSelector
              botUuids={[botId]}
              candidateFilter={(item) => canSelectCandidate(item, botId, false)}
              emptyHint={hint}
              value={chatIds}
              onChange={(values) =>
                onChange(...scopeAfterChatSelection(chats, senders, values))
              }
              addLabel={t('workflows.delegation.recentChats')}
              addTestId="workflow-chats-add"
            />
          </div>
          <div className="space-y-1.5">
            <h4 className="text-sm font-medium">
              {t('workflows.delegation.allowed_senders')}
            </h4>
            <SessionMultiSelector
              botUuids={[botId]}
              types={['person']}
              candidateFilter={(item) => canSelectCandidate(item, botId, true)}
              emptyHint={hint}
              value={senderIds.map((id) => 'person_' + id)}
              onChange={(values) =>
                onChange(
                  chats,
                  values
                    .map((value) => value.slice('person_'.length))
                    .join('\n'),
                )
              }
              addLabel={t('workflows.delegation.choosePeople')}
              addTestId="workflow-senders-add"
            />
            <p className="text-xs text-muted-foreground">
              {t(
                'workflows.delegation.' +
                  (privateOnly ? 'privateOnly' : 'membersHint'),
              )}
            </p>
          </div>
          {invalid && (!chatValid || !senderValid) && (
            <p className="text-sm text-destructive">
              {t('workflows.issues.required_missing')}
            </p>
          )}
        </div>
      )}
    </div>
  );
}
