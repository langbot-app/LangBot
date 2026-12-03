import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { Badge } from '@/components/ui/badge';
import { backendClient } from '@/app/infra/http';
import type { Workflow } from '@/app/infra/entities/api';
import type {
  ShareFinding,
  WorkflowSharePreview,
} from '@/app/infra/entities/space-share';
import ShareToSpaceDialog, {
  slugifyShareName,
} from '../../components/space-share/ShareToSpaceDialog';
import ReadonlyFlow from './ReadonlyFlow';

/** Share a saved workflow to the LangBot Space template market (LANG-816). */
export default function ShareWorkflowDialog({
  open,
  onOpenChange,
  workflow,
  dirty,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  workflow: Workflow;
  /** Unsaved edits are not shared: the server shares what is stored. */
  dirty: boolean;
}) {
  const { t, i18n } = useTranslation();
  const [preview, setPreview] = useState<WorkflowSharePreview | null>(null);
  const [findings, setFindings] = useState<ShareFinding[]>([]);
  const [error, setError] = useState('');
  const language = (i18n.language || 'en_US').replace('-', '_');

  useEffect(() => {
    if (!open) return;
    setError('');
    setPreview(null);
    backendClient
      .previewWorkflowShare(workflow.uuid, language)
      .then((res) => {
        setPreview(res);
        setFindings(res.findings || []);
      })
      .catch((e) => {
        setFindings([]);
        setError((e as { msg?: string })?.msg || String(e));
      });
  }, [open, workflow.uuid, language]);

  const steps = preview?.payload.graph.nodes.filter(
    (node) => node.type !== 'start',
  ).length;

  return (
    <ShareToSpaceDialog
      open={open}
      onOpenChange={onOpenChange}
      title={t('spaceShare.workflowTitle')}
      itemType="workflow"
      description={t('spaceShare.workflowDescription')}
      defaultName={slugifyShareName(workflow.name) || ''}
      defaultLabel={workflow.name}
      defaultDescription={workflow.description ?? ''}
      findings={findings}
      canSubmit={!error && !dirty && preview !== null}
      showChangelog
      onSubmit={(meta, ack) =>
        backendClient.shareWorkflow(workflow.uuid, {
          ...meta,
          language,
          acknowledge_warnings: ack,
        })
      }
    >
      {dirty && (
        <Alert>
          <AlertDescription>
            {t('spaceShare.workflowSaveFirst')}
          </AlertDescription>
        </Alert>
      )}
      {error && <div className="text-sm text-destructive">{error}</div>}
      {preview && (
        <div className="space-y-2" data-testid="workflow-share-preview">
          <ReadonlyFlow graph={preview.payload.graph} className="h-56" />
          <div className="flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
            <Badge variant="secondary" className="font-normal">
              {t('spaceShare.workflowSteps', { count: steps ?? 0 })}
            </Badge>
            {preview.cleared.length > 0 && (
              <span>
                {t('spaceShare.workflowCleared', {
                  count: preview.cleared.length,
                })}
              </span>
            )}
          </div>
        </div>
      )}
    </ShareToSpaceDialog>
  );
}
