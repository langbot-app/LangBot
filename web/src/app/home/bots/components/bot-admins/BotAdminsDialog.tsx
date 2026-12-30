import { useState, useEffect, useCallback } from 'react';
import { useTranslation } from 'react-i18next';
import { backendClient } from '@/app/infra/http';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
} from '@/components/ui/dialog';
import { Trash2, Plus, ShieldCheck } from 'lucide-react';
import { toast } from 'sonner';
import {
  SessionPicker,
  useSessionLookup,
} from '@/app/home/components/session-select/SessionSelect';
import { splitSession } from '@/app/home/components/session-select/session-value';

export interface BotAdmin {
  id: number;
  launcher_type: string;
  launcher_id: string;
}

interface BotAdminsDialogProps {
  botId: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  admins: BotAdmin[];
  onAdminsChange: () => void;
}

export default function BotAdminsDialog({
  botId,
  open,
  onOpenChange,
  admins,
  onAdminsChange,
}: BotAdminsDialogProps) {
  const { t } = useTranslation();
  const [adding, setAdding] = useState(false);
  const lookup = useSessionLookup([botId], ['person'], open);

  async function handleAdd(value: string) {
    const target = splitSession(value);
    if (!target || target.type !== 'person') return;
    if (admins.some((admin) => admin.launcher_id === target.id)) return;
    setAdding(true);
    try {
      await backendClient.addBotAdmin(botId, 'person', target.id);
      toast.success(t('bots.admins.addSuccess'));
      onAdminsChange();
    } catch (e: unknown) {
      const err = e as { msg?: string; message?: string };
      toast.error(t('bots.admins.addError') + (err?.msg ?? err?.message ?? ''));
    } finally {
      setAdding(false);
    }
  }

  async function handleDelete(id: number) {
    try {
      await backendClient.deleteBotAdmin(botId, id);
      toast.success(t('bots.admins.deleteSuccess'));
      onAdminsChange();
    } catch (e: unknown) {
      const err = e as { msg?: string; message?: string };
      toast.error(
        t('bots.admins.deleteError') + (err?.msg ?? err?.message ?? ''),
      );
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[calc(100dvh-2rem)] overflow-y-auto max-sm:p-4">
        <DialogHeader className="text-left">
          <DialogTitle className="flex items-center gap-2">
            <ShieldCheck className="size-4 shrink-0" />
            {t('bots.admins.title')}
          </DialogTitle>
          <DialogDescription>{t('bots.admins.description')}</DialogDescription>
        </DialogHeader>

        <div className="min-w-0 space-y-4">
          {/* Add row */}
          <SessionPicker
            botUuids={[botId]}
            types={['person']}
            selected={admins.map((admin) => `person_${admin.launcher_id}`)}
            onPick={handleAdd}
            disabled={adding}
          >
            <Button
              size="sm"
              className="max-sm:h-10 max-sm:w-full"
              disabled={adding}
            >
              <Plus className="size-4" />
              {t('bots.admins.addAdmin')}
            </Button>
          </SessionPicker>

          {/* List */}
          {admins.length === 0 ? (
            <div className="text-sm text-muted-foreground py-2 text-center">
              {t('bots.admins.noAdmins')}
            </div>
          ) : (
            <div className="max-h-64 overflow-y-auto overscroll-contain rounded-xl">
              <table className="w-full table-fixed text-sm">
                <thead className="sticky top-0 bg-muted">
                  <tr>
                    <th className="text-left px-3 py-2 font-medium text-muted-foreground">
                      {t('bots.admins.launcherId')}
                    </th>
                    <th className="w-12" />
                  </tr>
                </thead>
                <tbody>
                  {admins.map((admin) => (
                    <tr
                      key={admin.id}
                      className="border-b last:border-0 hover:bg-muted/30"
                    >
                      <td className="px-3 py-2 wrap-anywhere">
                        {
                          lookup.get(`person_${admin.launcher_id}`)
                            ?.display_name
                        }
                        <span className="block font-mono text-xs text-muted-foreground">
                          {`person_${admin.launcher_id}`}
                        </span>
                      </td>
                      <td className="px-1 py-1">
                        <Button
                          type="button"
                          size="icon"
                          variant="ghost"
                          aria-label={
                            t('bots.admins.removeAdminTitle') +
                            ' · ' +
                            admin.launcher_id
                          }
                          className="text-muted-foreground hover:text-destructive"
                          onClick={() => handleDelete(admin.id)}
                        >
                          <Trash2 className="size-4" />
                        </Button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}

// Shared hook so the session monitor and the dialog stay in sync.
export function useBotAdmins(botId: string) {
  const [admins, setAdmins] = useState<BotAdmin[]>([]);

  const reload = useCallback(async () => {
    try {
      const res = await backendClient.getBotAdmins(botId);
      setAdmins(res.admins ?? []);
    } catch (error) {
      console.error('Failed to load bot admins:', error);
    }
  }, [botId]);

  useEffect(() => {
    reload();
  }, [reload]);

  return { admins, reload };
}
