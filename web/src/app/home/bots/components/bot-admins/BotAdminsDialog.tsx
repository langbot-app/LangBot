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
import { ScrollArea } from '@/components/ui/scroll-area';
import { Trash2, Plus, ShieldCheck } from 'lucide-react';
import { toast } from 'sonner';
import {
  SessionLabel,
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
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <ShieldCheck className="size-4" />
            {t('bots.admins.title')}
          </DialogTitle>
          <DialogDescription>{t('bots.admins.description')}</DialogDescription>
        </DialogHeader>

        <div className="space-y-4">
          {/* Add row */}
          <SessionPicker
            botUuids={[botId]}
            types={['person']}
            selected={admins.map((admin) => `person_${admin.launcher_id}`)}
            onPick={handleAdd}
            disabled={adding}
          >
            <Button size="sm" disabled={adding}>
              <Plus className="size-4 mr-1" />
              {t('bots.admins.addAdmin')}
            </Button>
          </SessionPicker>

          {/* List */}
          {admins.length === 0 ? (
            <div className="text-sm text-muted-foreground py-6 text-center">
              {t('bots.admins.noAdmins')}
            </div>
          ) : (
            <ScrollArea className="max-h-64">
              <div className="border rounded-md overflow-hidden">
                <table className="w-full text-sm">
                  <thead>
                    <tr className="border-b bg-muted/40">
                      <th className="text-left px-3 py-2 font-medium text-muted-foreground">
                        {t('bots.admins.launcherId')}
                      </th>
                      <th className="w-10" />
                    </tr>
                  </thead>
                  <tbody>
                    {admins.map((admin) => (
                      <tr
                        key={admin.id}
                        className="border-b last:border-0 hover:bg-muted/30"
                      >
                        <td className="px-3 py-2">
                          <SessionLabel
                            value={`person_${admin.launcher_id}`}
                            candidate={lookup.get(
                              `person_${admin.launcher_id}`,
                            )}
                            showBot={false}
                          />
                        </td>
                        <td className="px-2 py-2">
                          <button
                            type="button"
                            className="text-muted-foreground hover:text-destructive transition-colors"
                            onClick={() => handleDelete(admin.id)}
                          >
                            <Trash2 className="size-4" />
                          </button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </ScrollArea>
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
