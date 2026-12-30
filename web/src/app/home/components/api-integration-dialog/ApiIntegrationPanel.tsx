import * as React from 'react';
import { useState, useEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import {
  Copy,
  Check,
  Download,
  KeyRound,
  Plug,
  SquareTerminal,
  Trash2,
  Plus,
  Webhook as WebhookIcon,
} from 'lucide-react';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
  DialogDescription,
} from '@/components/ui/dialog';
import { Button, buttonVariants } from '@/components/ui/button';
import { popupStyles } from '@/components/ui/control-styles';
import { Input } from '@/components/ui/input';
import { Tabs, TabsContent } from '@/components/ui/tabs';
import { Switch } from '@/components/ui/switch';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogPortal,
  AlertDialogOverlay,
} from '@/components/ui/alert-dialog';
import * as AlertDialogPrimitive from '@radix-ui/react-alert-dialog';
import { backendClient } from '@/app/infra/http';
import { getIntegrationEndpoints } from '@/app/infra/http/backendUrl';
import {
  PanelLoading,
  PanelToolbar,
  SettingRow,
  SettingsEmpty,
  SettingsGroup,
  SettingsTabsList,
} from '../settings-dialog/panel-layout';

import { uiLocale } from '@/i18n/locale';
interface ApiKey {
  id: number;
  uuid: string;
  name: string;
  description: string;
  scopes: string[];
  status: 'active' | 'revoked';
  secret_available: false;
  created_at: string;
}

type CreatedApiKey = Omit<ApiKey, 'secret_available'> & {
  key: string;
  secret_available: true;
};

interface Webhook {
  id: number;
  name: string;
  url: string;
  description: string;
  enabled: boolean;
  created_at: string;
}

// Official LangBot CLI (lbctl) download page on langbot.app (zh / en / ja).
export function getCliDownloadUrl(language: string | undefined): string {
  const lang = (language || '').toLowerCase();
  const locale = lang.startsWith('zh')
    ? 'zh'
    : lang.startsWith('ja')
      ? 'ja'
      : 'en';
  return `https://langbot.app/${locale}/cli`;
}

interface ApiIntegrationPanelProps {
  // True when this panel is the active section and the dialog is open.
  active: boolean;
}

export default function ApiIntegrationPanel({
  active,
}: ApiIntegrationPanelProps) {
  const { t, i18n } = useTranslation();
  const [activeTab, setActiveTab] = useState('apikeys');
  const [apiKeys, setApiKeys] = useState<ApiKey[]>([]);
  const [webhooks, setWebhooks] = useState<Webhook[]>([]);
  const [loading, setLoading] = useState(false);
  const [showCreateDialog, setShowCreateDialog] = useState(false);
  const [newKeyName, setNewKeyName] = useState('');
  const [newKeyDescription, setNewKeyDescription] = useState('');
  const [createdKey, setCreatedKey] = useState<CreatedApiKey | null>(null);
  const [deleteKeyId, setDeleteKeyId] = useState<number | null>(null);

  // Webhook state
  const [showCreateWebhookDialog, setShowCreateWebhookDialog] = useState(false);
  const [newWebhookName, setNewWebhookName] = useState('');
  const [newWebhookUrl, setNewWebhookUrl] = useState('');
  const [newWebhookDescription, setNewWebhookDescription] = useState('');
  const [newWebhookEnabled, setNewWebhookEnabled] = useState(true);
  const [deleteWebhookId, setDeleteWebhookId] = useState<number | null>(null);
  const copiedTimerRef = useRef<ReturnType<typeof setTimeout> | undefined>(
    undefined,
  );
  const [copiedKey, setCopiedKey] = useState<string | null>(null);

  const { mcpEndpoint, cliEndpoint } = getIntegrationEndpoints();
  const cliDownloadUrl = getCliDownloadUrl(i18n.language);
  const cliQuickStart = `export LANGBOT_API_KEY='<your-api-key>'
lbctl --endpoint ${cliEndpoint} whoami
lbctl --endpoint ${cliEndpoint} bot list`;

  // 清理 body 样式，防止嵌套对话框关闭后页面无法交互
  useEffect(() => {
    if (!deleteKeyId && !deleteWebhookId) {
      const cleanup = () => {
        document.body.style.removeProperty('pointer-events');
      };

      cleanup();
      const timer = setTimeout(cleanup, 100);
      return () => clearTimeout(timer);
    }
  }, [deleteKeyId, deleteWebhookId]);

  useEffect(() => {
    if (active) {
      loadApiKeys();
      loadWebhooks();
    }
  }, [active]);

  const loadApiKeys = async () => {
    setLoading(true);
    try {
      const response = (await backendClient.get('/api/v1/apikeys')) as {
        keys: ApiKey[];
      };
      setApiKeys(
        (response.keys || []).filter((key) => key.status !== 'revoked'),
      );
    } catch (error) {
      toast.error(`Failed to load API keys: ${error}`);
    } finally {
      setLoading(false);
    }
  };

  const handleCreateApiKey = async () => {
    if (!newKeyName.trim()) {
      toast.error(t('common.apiKeyNameRequired'));
      return;
    }

    try {
      const response = (await backendClient.post('/api/v1/apikeys', {
        name: newKeyName,
        description: newKeyDescription,
      })) as { key: CreatedApiKey };

      setCreatedKey(response.key);
      toast.success(t('common.apiKeyCreated'));
      setNewKeyName('');
      setNewKeyDescription('');
      setShowCreateDialog(false);
      loadApiKeys();
    } catch (error) {
      toast.error(`Failed to create API key: ${error}`);
    }
  };

  const handleDeleteApiKey = async (keyId: number) => {
    try {
      await backendClient.delete(`/api/v1/apikeys/${keyId}`);
      toast.success(t('common.apiKeyDeleted'));
      loadApiKeys();
      setDeleteKeyId(null);
    } catch (error) {
      toast.error(`Failed to delete API key: ${error}`);
    }
  };

  const copyToClipboard = (text: string) => {
    const el = document.createElement('span');
    el.textContent = text;
    el.style.cssText =
      'position:fixed;opacity:0;pointer-events:none;white-space:pre;';
    document.body.appendChild(el);
    const range = document.createRange();
    range.selectNodeContents(el);
    const sel = window.getSelection();
    sel?.removeAllRanges();
    sel?.addRange(range);
    document.execCommand('copy');
    sel?.removeAllRanges();
    document.body.removeChild(el);
  };

  const handleCopyKey = (key: string) => {
    try {
      copyToClipboard(key);
    } catch {}
    clearTimeout(copiedTimerRef.current);
    setCopiedKey(key);
    copiedTimerRef.current = setTimeout(() => setCopiedKey(null), 2000);
  };

  // Webhook methods
  const loadWebhooks = async () => {
    setLoading(true);
    try {
      const response = (await backendClient.get('/api/v1/webhooks')) as {
        webhooks: Webhook[];
      };
      setWebhooks(response.webhooks || []);
    } catch (error) {
      toast.error(`Failed to load webhooks: ${error}`);
    } finally {
      setLoading(false);
    }
  };

  const handleCreateWebhook = async () => {
    if (!newWebhookName.trim()) {
      toast.error(t('common.webhookNameRequired'));
      return;
    }
    if (!newWebhookUrl.trim()) {
      toast.error(t('common.webhookUrlRequired'));
      return;
    }

    try {
      await backendClient.post('/api/v1/webhooks', {
        name: newWebhookName,
        url: newWebhookUrl,
        description: newWebhookDescription,
        enabled: newWebhookEnabled,
      });

      toast.success(t('common.webhookCreated'));
      setNewWebhookName('');
      setNewWebhookUrl('');
      setNewWebhookDescription('');
      setNewWebhookEnabled(true);
      setShowCreateWebhookDialog(false);
      loadWebhooks();
    } catch (error) {
      toast.error(`Failed to create webhook: ${error}`);
    }
  };

  const handleDeleteWebhook = async (webhookId: number) => {
    try {
      await backendClient.delete(`/api/v1/webhooks/${webhookId}`);
      toast.success(t('common.webhookDeleted'));
      loadWebhooks();
      setDeleteWebhookId(null);
    } catch (error) {
      toast.error(`Failed to delete webhook: ${error}`);
    }
  };

  const handleToggleWebhook = async (webhook: Webhook) => {
    try {
      await backendClient.put(`/api/v1/webhooks/${webhook.id}`, {
        enabled: !webhook.enabled,
      });
      loadWebhooks();
    } catch (error) {
      toast.error(`Failed to update webhook: ${error}`);
    }
  };

  return (
    <>
      <Tabs
        value={activeTab}
        onValueChange={setActiveTab}
        className="flex h-full min-h-0 w-full flex-col overflow-hidden"
      >
        <PanelToolbar className="py-2.5 md:pr-12">
          <SettingsTabsList
            label={t('common.apiIntegration')}
            items={[
              { id: 'apikeys', label: t('common.apiKeys'), icon: <KeyRound /> },
              {
                id: 'webhooks',
                label: t('common.webhooks'),
                icon: <WebhookIcon />,
              },
              { id: 'mcp', label: t('common.mcpTab'), icon: <Plug /> },
            ]}
          />
          {activeTab === 'apikeys' || activeTab === 'mcp' ? (
            <Button
              onClick={() => setShowCreateDialog(true)}
              size="sm"
              className="gap-2"
            >
              <Plus className="h-4 w-4" />
              {t('common.createApiKey')}
            </Button>
          ) : activeTab === 'webhooks' ? (
            <Button
              onClick={() => setShowCreateWebhookDialog(true)}
              size="sm"
              className="gap-2"
            >
              <Plus className="h-4 w-4" />
              {t('common.createWebhook')}
            </Button>
          ) : null}
        </PanelToolbar>

        {/* API Keys Tab */}
        <TabsContent
          value="apikeys"
          className="min-h-0 flex-1 space-y-6 overflow-auto px-3 py-4 sm:px-6 sm:py-5"
        >
          <SettingsGroup
            title={t('common.apiKeys')}
            hint={t('common.apiKeyHint')}
            description={t('common.apiKeyStoredSecurely')}
          >
            {loading ? (
              <PanelLoading />
            ) : apiKeys.length === 0 ? (
              <SettingsEmpty icon={<KeyRound />}>
                {t('common.noApiKeys')}
              </SettingsEmpty>
            ) : (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead className="pl-4">{t('common.name')}</TableHead>
                    <TableHead className="hidden w-40 sm:table-cell">
                      {t('common.createdAt')}
                    </TableHead>
                    <TableHead className="w-14 pr-4" />
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {apiKeys.map((item) => (
                    <TableRow key={item.id}>
                      <TableCell className="pl-4 whitespace-normal">
                        <div className="font-medium">{item.name}</div>
                        {item.description && (
                          <div className="text-xs text-muted-foreground">
                            {item.description}
                          </div>
                        )}
                      </TableCell>
                      <TableCell className="hidden text-xs text-muted-foreground sm:table-cell">
                        {item.created_at
                          ? new Date(item.created_at).toLocaleDateString(
                              uiLocale(),
                            )
                          : '—'}
                      </TableCell>
                      <TableCell className="pr-4 text-right">
                        <Button
                          variant="ghost"
                          size="icon"
                          className="size-8 text-muted-foreground hover:text-destructive"
                          onClick={() => setDeleteKeyId(item.id)}
                          title={t('common.delete')}
                          aria-label={t('common.delete')}
                        >
                          <Trash2 className="size-4" />
                        </Button>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </SettingsGroup>

          <SettingsGroup
            title={t('common.cliTitle')}
            hint={t('common.cliHint')}
            actions={
              <Button variant="outline" size="sm" className="gap-2" asChild>
                <a
                  href={cliDownloadUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  <Download className="size-4" />
                  {t('common.cliDownload')}
                </a>
              </Button>
            }
          >
            <div className="space-y-2 px-4 py-3.5">
              <div className="flex items-center gap-2">
                <SquareTerminal className="size-4 text-muted-foreground" />
                <p className="text-sm font-medium">
                  {t('common.cliQuickStartTitle')}
                </p>
              </div>
              <p className="text-xs text-muted-foreground">
                {t('common.cliQuickStartDesc')}
              </p>
              <div className="relative">
                <pre className="whitespace-pre-wrap [overflow-wrap:anywhere] rounded-md bg-muted py-2 pl-3 pr-11 text-xs">
                  {cliQuickStart}
                </pre>
                <Button
                  variant="ghost"
                  size="icon"
                  className="absolute right-1 top-1 size-7"
                  type="button"
                  onClick={() => handleCopyKey(cliQuickStart)}
                  title={t('common.copy')}
                  aria-label={t('common.copy')}
                >
                  {copiedKey === cliQuickStart ? (
                    <Check className="size-3.5 text-green-600" />
                  ) : (
                    <Copy className="size-3.5" />
                  )}
                </Button>
              </div>
            </div>
          </SettingsGroup>
        </TabsContent>

        {/* Webhooks Tab */}
        <TabsContent
          value="webhooks"
          className="min-h-0 flex-1 space-y-6 overflow-auto px-3 py-4 sm:px-6 sm:py-5"
        >
          <SettingsGroup
            title={t('common.webhooks')}
            hint={t('common.webhookHint')}
          >
            {loading ? (
              <PanelLoading />
            ) : webhooks.length === 0 ? (
              <SettingsEmpty icon={<WebhookIcon />}>
                {t('common.noWebhooks')}
              </SettingsEmpty>
            ) : (
              <Table className="w-full table-fixed">
                <TableHeader>
                  <TableRow>
                    <TableHead className="pl-4">{t('common.name')}</TableHead>
                    <TableHead className="w-20">
                      {t('common.webhookEnabled')}
                    </TableHead>
                    <TableHead className="w-14 pr-4" />
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {webhooks.map((webhook) => (
                    <TableRow key={webhook.id}>
                      <TableCell className="pl-4">
                        <div
                          className="truncate font-medium"
                          title={webhook.name}
                        >
                          {webhook.name}
                        </div>
                        <code
                          className="block truncate text-xs text-muted-foreground"
                          title={webhook.url}
                        >
                          {webhook.url}
                        </code>
                        {webhook.description && (
                          <div
                            className="truncate text-xs text-muted-foreground"
                            title={webhook.description}
                          >
                            {webhook.description}
                          </div>
                        )}
                      </TableCell>
                      <TableCell>
                        <Switch
                          checked={webhook.enabled}
                          onCheckedChange={() => handleToggleWebhook(webhook)}
                          aria-label={t('common.webhookEnabled')}
                        />
                      </TableCell>
                      <TableCell className="pr-4 text-right">
                        <Button
                          variant="ghost"
                          size="icon"
                          className="size-8 text-muted-foreground hover:text-destructive"
                          onClick={() => setDeleteWebhookId(webhook.id)}
                          title={t('common.delete')}
                          aria-label={t('common.delete')}
                        >
                          <Trash2 className="size-4" />
                        </Button>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </SettingsGroup>
        </TabsContent>

        {/* MCP Tab */}
        <TabsContent
          value="mcp"
          className="min-h-0 flex-1 space-y-6 overflow-auto px-3 py-4 sm:px-6 sm:py-5"
        >
          <SettingsGroup title="MCP" hint={t('common.mcpHint')}>
            <SettingRow label={t('common.mcpEndpoint')}>
              <code className="min-w-0 truncate rounded bg-muted px-2 py-1 text-xs">
                {mcpEndpoint}
              </code>
              <Button
                variant="outline"
                size="icon"
                className="size-8"
                type="button"
                onClick={() => handleCopyKey(mcpEndpoint)}
                title={t('common.copy')}
                aria-label={t('common.copy')}
              >
                {copiedKey === mcpEndpoint ? (
                  <Check className="size-4 text-green-600" />
                ) : (
                  <Copy className="size-4" />
                )}
              </Button>
            </SettingRow>
            <div className="space-y-2 px-4 py-3.5">
              <p className="text-sm font-medium">{t('common.mcpAuthTitle')}</p>
              <p className="text-xs text-muted-foreground">
                {t('common.mcpAuthDesc')}
              </p>
              <pre className="whitespace-pre-wrap [overflow-wrap:anywhere] rounded-md bg-muted px-3 py-2 text-xs">
                {`X-API-Key: <your-api-key>
# or
Authorization: Bearer <your-api-key>`}
              </pre>
              <p className="text-xs text-muted-foreground">
                {t('common.mcpGlobalKeyNote')}
              </p>
            </div>
            <div className="space-y-2 px-4 py-3.5">
              <p className="text-sm font-medium">
                {t('common.mcpClientConfigTitle')}
              </p>
              <pre className="whitespace-pre-wrap [overflow-wrap:anywhere] rounded-md bg-muted px-3 py-2 text-xs">
                {`{
  "mcpServers": {
    "langbot": {
      "url": "${mcpEndpoint}",
      "headers": { "X-API-Key": "<your-api-key>" }
    }
  }
}`}
              </pre>
            </div>
          </SettingsGroup>
        </TabsContent>
      </Tabs>

      {/* Create API Key Dialog */}
      <Dialog open={showCreateDialog} onOpenChange={setShowCreateDialog}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{t('common.createApiKey')}</DialogTitle>
          </DialogHeader>
          <div className="space-y-4">
            <div>
              <label className="text-sm font-medium">{t('common.name')}</label>
              <Input
                value={newKeyName}
                onChange={(e) => setNewKeyName(e.target.value)}
                placeholder={t('common.name')}
                className="mt-1"
              />
            </div>
            <div>
              <label className="text-sm font-medium">
                {t('common.description')}
              </label>
              <Input
                value={newKeyDescription}
                onChange={(e) => setNewKeyDescription(e.target.value)}
                placeholder={t('common.description')}
                className="mt-1"
              />
            </div>
          </div>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => setShowCreateDialog(false)}
            >
              {t('common.cancel')}
            </Button>
            <Button onClick={handleCreateApiKey}>{t('common.create')}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Show Created Key Dialog */}
      <Dialog open={!!createdKey} onOpenChange={() => setCreatedKey(null)}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{t('common.apiKeyCreated')}</DialogTitle>
            <DialogDescription>
              {t('common.apiKeyCreatedMessage')}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4">
            <div>
              <label className="text-sm font-medium">
                {t('common.apiKeyValue')}
              </label>
              <div className="flex gap-2 mt-1">
                <Input value={createdKey?.key || ''} readOnly />
                <Button
                  aria-label={t('common.copy')}
                  onClick={() => createdKey && handleCopyKey(createdKey.key)}
                  variant="outline"
                  size="icon"
                >
                  {copiedKey === createdKey?.key ? (
                    <Check className="h-4 w-4 text-green-600" />
                  ) : (
                    <Copy className="h-4 w-4" />
                  )}
                </Button>
              </div>
            </div>
            <p className="text-xs text-muted-foreground">
              {t('common.cliCreatedKeyHint')}{' '}
              <a
                href={cliDownloadUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="font-medium text-primary underline-offset-4 hover:underline"
              >
                {t('common.cliDownload')}
              </a>
            </p>
          </div>
          <DialogFooter>
            <Button onClick={() => setCreatedKey(null)}>
              {t('common.close')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Create Webhook Dialog */}
      <Dialog
        open={showCreateWebhookDialog}
        onOpenChange={setShowCreateWebhookDialog}
      >
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{t('common.createWebhook')}</DialogTitle>
          </DialogHeader>
          <div className="space-y-4">
            <div>
              <label className="text-sm font-medium">{t('common.name')}</label>
              <Input
                value={newWebhookName}
                onChange={(e) => setNewWebhookName(e.target.value)}
                placeholder={t('common.webhookName')}
                className="mt-1"
              />
            </div>
            <div>
              <label className="text-sm font-medium">
                {t('common.webhookUrl')}
              </label>
              <Input
                value={newWebhookUrl}
                onChange={(e) => setNewWebhookUrl(e.target.value)}
                placeholder="https://example.com/webhook"
                className="mt-1"
              />
            </div>
            <div>
              <label className="text-sm font-medium">
                {t('common.description')}
              </label>
              <Input
                value={newWebhookDescription}
                onChange={(e) => setNewWebhookDescription(e.target.value)}
                placeholder={t('common.description')}
                className="mt-1"
              />
            </div>
            <div className="flex items-center gap-2">
              <Switch
                checked={newWebhookEnabled}
                onCheckedChange={setNewWebhookEnabled}
              />
              <label className="text-sm font-medium">
                {t('common.webhookEnabled')}
              </label>
            </div>
          </div>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => setShowCreateWebhookDialog(false)}
            >
              {t('common.cancel')}
            </Button>
            <Button onClick={handleCreateWebhook}>{t('common.create')}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Delete Confirmation Dialog */}
      <AlertDialog open={!!deleteKeyId}>
        <AlertDialogPortal>
          <AlertDialogOverlay
            className="z-[60]"
            onClick={() => setDeleteKeyId(null)}
          />
          <AlertDialogPrimitive.Content
            className={`${popupStyles} fixed left-1/2 top-1/2 z-[60] grid w-[calc(100%-2rem)] max-w-lg -translate-x-1/2 -translate-y-1/2 gap-4 p-6 duration-200 data-[state=open]:animate-in data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0 data-[state=closed]:zoom-out-95 data-[state=open]:zoom-in-95`}
            onEscapeKeyDown={() => setDeleteKeyId(null)}
          >
            <AlertDialogHeader>
              <AlertDialogTitle>{t('common.confirmDelete')}</AlertDialogTitle>
              <AlertDialogDescription>
                {t('common.apiKeyDeleteConfirm')}
              </AlertDialogDescription>
            </AlertDialogHeader>
            <AlertDialogFooter>
              <AlertDialogCancel onClick={() => setDeleteKeyId(null)}>
                {t('common.cancel')}
              </AlertDialogCancel>
              <AlertDialogAction
                className={buttonVariants({ variant: 'destructive' })}
                onClick={() => deleteKeyId && handleDeleteApiKey(deleteKeyId)}
              >
                {t('common.delete')}
              </AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogPrimitive.Content>
        </AlertDialogPortal>
      </AlertDialog>

      {/* Delete Webhook Confirmation Dialog */}
      <AlertDialog open={!!deleteWebhookId}>
        <AlertDialogPortal>
          <AlertDialogOverlay
            className="z-[60]"
            onClick={() => setDeleteWebhookId(null)}
          />
          <AlertDialogPrimitive.Content
            className={`${popupStyles} fixed left-1/2 top-1/2 z-[60] grid w-[calc(100%-2rem)] max-w-lg -translate-x-1/2 -translate-y-1/2 gap-4 p-6 duration-200 data-[state=open]:animate-in data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0 data-[state=closed]:zoom-out-95 data-[state=open]:zoom-in-95`}
            onEscapeKeyDown={() => setDeleteWebhookId(null)}
          >
            <AlertDialogHeader>
              <AlertDialogTitle>{t('common.confirmDelete')}</AlertDialogTitle>
              <AlertDialogDescription>
                {t('common.webhookDeleteConfirm')}
              </AlertDialogDescription>
            </AlertDialogHeader>
            <AlertDialogFooter>
              <AlertDialogCancel onClick={() => setDeleteWebhookId(null)}>
                {t('common.cancel')}
              </AlertDialogCancel>
              <AlertDialogAction
                className={buttonVariants({ variant: 'destructive' })}
                onClick={() =>
                  deleteWebhookId && handleDeleteWebhook(deleteWebhookId)
                }
              >
                {t('common.delete')}
              </AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogPrimitive.Content>
        </AlertDialogPortal>
      </AlertDialog>
    </>
  );
}
