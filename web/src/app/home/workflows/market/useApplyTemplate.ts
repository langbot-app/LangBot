import { useCallback } from 'react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { backendClient } from '@/app/infra/http';
import type { LibraryWorkflow } from '@/app/infra/entities/space-share';
import { useEditor } from '../editor/EditorContext';
import { normalize } from '../lib/layout';
import { bindTemplate, pickLocale } from '../lib/market';
import { templateModels } from './useTemplateModels';

/** Put a template-market workflow on the canvas; saving keeps it. */
export function useApplyTemplate() {
  const { t, i18n } = useTranslation();
  const { setGraph, select, resources, refit } = useEditor();
  return useCallback(
    async (item: LibraryWorkflow) => {
      const detail = item.graph
        ? item
        : (await backendClient.getLibraryWorkflow(item.author, item.name))
            .workflow;
      if (!detail.graph) return;
      const { graph, unfilled } = bindTemplate(
        detail.graph,
        templateModels(resources),
        resources.runners,
      );
      setGraph(() => normalize(graph));
      select(unfilled[0] ?? null);
      // The template is usually larger than the canvas showed before.
      setTimeout(() => refit?.(), 50);
      void backendClient
        .trackLibraryWorkflowUse(item.author, item.name, unfilled.length > 0)
        .catch(() => {});
      toast.success(
        t('workflows.market.applied', {
          name: pickLocale(detail.label, i18n.language) || detail.name,
        }),
        unfilled.length > 0
          ? {
              description: t('workflows.market.unfilled', {
                count: unfilled.length,
              }),
            }
          : undefined,
      );
    },
    [resources, setGraph, select, refit, t, i18n.language],
  );
}
