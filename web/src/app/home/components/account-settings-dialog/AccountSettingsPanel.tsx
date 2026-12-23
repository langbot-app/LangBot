import { spaceLink } from '@/lib/space-link';
import { useState, useEffect } from 'react';
import { toast } from 'sonner';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import {
  Item,
  ItemMedia,
  ItemContent,
  ItemTitle,
  ItemDescription,
  ItemActions,
} from '@/components/ui/item';
import { httpClient } from '@/app/infra/http/HttpClient';
import { systemInfo } from '@/app/infra/http';
import {
  Loader2,
  ExternalLink,
  KeyRound,
  Layers,
  Fingerprint,
  Plus,
  Trash2,
  Pencil,
  ShieldCheck,
  ShieldOff,
} from 'lucide-react';
import { startRegistration } from '@simplewebauthn/browser';
import PasswordChangeDialog from '../password-change-dialog/PasswordChangeDialog';
import TotpEnrollDialog, { type TotpDialogMode } from './TotpEnrollDialog';
import TotpAdminResetDialog from './TotpAdminResetDialog';
import { Badge } from '@/components/ui/badge';
import {
  PanelBody,
  PanelLoading,
  SETTINGS_ITEM_CLASS,
  SettingRow,
  SettingsEmpty,
  SettingsGroup,
} from '../settings-dialog/panel-layout';

import { uiLocale } from '@/i18n/locale';
interface AccountSettingsPanelProps {
  // True when this panel is the active section and the dialog is open.
  active: boolean;
  onEmailResolved?: (email: string) => void;
}

interface TotpAccountRow {
  account_uuid: string;
  user: string;
  status?: string;
  enabled: boolean;
  last_used_at?: string | null;
  recovery_codes_remaining: number;
}

interface PasskeyItem {
  uuid: string;
  name: string;
  aaguid?: string;
  transports?: string;
  backed_up?: boolean;
  created_at?: string;
  last_used_at?: string;
}

export default function AccountSettingsPanel({
  active,
  onEmailResolved,
}: AccountSettingsPanelProps) {
  const { t } = useTranslation();
  const [accountType, setAccountType] = useState<'local' | 'space'>('local');
  const [hasPassword, setHasPassword] = useState(false);
  const [userEmail, setUserEmail] = useState('');
  const [loading, setLoading] = useState(true);
  const [spaceBindLoading, setSpaceBindLoading] = useState(false);
  const [passwordDialogOpen, setPasswordDialogOpen] = useState(false);
  const [passkeys, setPasskeys] = useState<PasskeyItem[]>([]);
  // Passkeys are OSS-only. The core reports explicit false on cloud deployments,
  // so an absent flag must not be read as "enabled".
  const [passkeySupported, setPasskeySupported] = useState(false);
  const [passkeyLoading, setPasskeyLoading] = useState(false);
  const [registeringPasskey, setRegisteringPasskey] = useState(false);
  const [totpDialogOpen, setTotpDialogOpen] = useState(false);
  // Latched when the dialog opens so a status refresh cannot swap the flow.
  const [totpDialogMode, setTotpDialogMode] =
    useState<TotpDialogMode>('enroll');
  // Owner/admin re-binding flow: the target Account is latched on open.
  const [adminResetOpen, setAdminResetOpen] = useState(false);
  const [adminResetTarget, setAdminResetTarget] =
    useState<TotpAccountRow | null>(null);
  const [totpRows, setTotpRows] = useState<TotpAccountRow[]>([]);
  const [isManager, setIsManager] = useState(false);
  const [accountUuid, setAccountUuid] = useState('');
  const [totpStatus, setTotpStatus] = useState<{
    enabled: boolean;
    pending: boolean;
    recovery_codes_remaining: number;
    last_used_at?: string | null;
  } | null>(null);

  useEffect(() => {
    if (active) {
      loadUserInfo();
      loadPasskeyCapability();
    }
  }, [active]);

  // Depends on `accountUuid`: the self row is keyed by it, so it must load after
  // the Account is resolved rather than in the same pass.
  useEffect(() => {
    if (active && accountUuid) {
      void loadTotpStatus();
      void loadTotpAccounts();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active, accountUuid]);

  async function loadTotpStatus() {
    try {
      const own = await httpClient.getTotpStatus();
      setTotpStatus(own);
      setTotpRows((prev) => {
        const rest = prev.filter((row) => row.account_uuid !== accountUuid);
        return [
          {
            account_uuid: accountUuid,
            user: userEmail,
            enabled: own.enabled,
            last_used_at: own.last_used_at ?? null,
            recovery_codes_remaining: own.recovery_codes_remaining,
          },
          ...rest,
        ];
      });
    } catch {
      // A disabled or unavailable second factor must not break the panel.
      setTotpStatus(null);
    }
  }

  // Owners and admins may see and manage every Account's second factor.
  async function loadTotpAccounts() {
    try {
      const res = await httpClient.getTotpAccounts();
      // The role rule lives in the API: owners and admins receive the Workspace
      // list, everyone else receives 403. Deriving manager state from the list
      // length would hide oversight in a single-member Workspace.
      setIsManager(true);
      setTotpRows(res.accounts || []);
    } catch {
      // A non-manager receives 403 here; the panel keeps working on own state.
      setIsManager(false);
    }
  }

  // Owners/admins re-bind the Account by walking them through a fresh QR scan
  // rather than silently revoking, so the Account is never left locked out.
  function handleRevokeTotp(row: TotpAccountRow) {
    setAdminResetTarget(row);
    setAdminResetOpen(true);
  }

  async function loadUserInfo() {
    setLoading(true);
    try {
      const info = await httpClient.getUserInfo();
      setAccountType(info.account_type);
      setHasPassword(info.has_password);
      setUserEmail(info.user);
      setAccountUuid(info.account_uuid);
      onEmailResolved?.(info.user);
    } catch {
      toast.error(t('common.error'));
    } finally {
      setLoading(false);
    }
  }

  async function loadPasskeyCapability() {
    try {
      const res = await httpClient.getAccountInfo();
      const supported =
        res.passkey_login_enabled === true || res.passkey_supported === true;
      setPasskeySupported(supported);
      if (supported) {
        await loadPasskeys();
      }
    } catch {
      // Treat an unreadable capability response as "not supported": the passkey
      // routes refuse on cloud anyway, and this avoids a spurious error toast.
      setPasskeySupported(false);
    }
  }

  async function loadPasskeys() {
    setPasskeyLoading(true);
    try {
      const list = await httpClient.getPasskeys();
      setPasskeys(list);
    } catch {
      // ignore
    } finally {
      setPasskeyLoading(false);
    }
  }

  const handleAddPasskey = async () => {
    setRegisteringPasskey(true);
    try {
      const { options, challenge_token } =
        await httpClient.getPasskeyRegisterOptions();
      const regResp = await startRegistration({ optionsJSON: options });
      const defaultName =
        prompt(t('account.passkeyNamePlaceholder')) || undefined;
      await httpClient.verifyPasskeyRegister(
        challenge_token,
        regResp,
        defaultName,
      );
      toast.success(t('account.passkeyAddedSuccess'));
      await loadPasskeys();
    } catch (error: any) {
      if (error?.name === 'NotAllowedError') {
        // User cancelled
      } else {
        toast.error(error?.message || t('common.error'));
      }
    } finally {
      setRegisteringPasskey(false);
    }
  };

  const handleDeletePasskey = async (uuid: string) => {
    if (!confirm(t('account.deletePasskeyConfirm'))) return;
    try {
      await httpClient.deletePasskey(uuid);
      toast.success(t('account.passkeyDeleteSuccess'));
      await loadPasskeys();
    } catch (error: any) {
      toast.error(error?.message || t('common.error'));
    }
  };

  const handleRenamePasskey = async (uuid: string, currentName: string) => {
    const newName = prompt(t('account.passkeyName'), currentName);
    if (!newName || !newName.trim() || newName === currentName) return;
    try {
      await httpClient.renamePasskey(uuid, newName.trim());
      toast.success(t('account.passkeyRenameSuccess'));
      await loadPasskeys();
    } catch (error: any) {
      toast.error(error?.message || t('common.error'));
    }
  };

  const handleBindSpace = async () => {
    setSpaceBindLoading(true);
    try {
      const currentOrigin = window.location.origin;
      const redirectUri = `${currentOrigin}/auth/space/callback?mode=bind`;
      const response = await httpClient.getSpaceBindAuthorizeUrl(redirectUri);
      window.location.href = spaceLink(
        response.authorize_url,
        'account_settings',
      );
    } catch {
      toast.error(t('common.spaceLoginFailed'));
      setSpaceBindLoading(false);
    }
  };

  const handlePasswordDialogClose = (dialogOpen: boolean) => {
    setPasswordDialogOpen(dialogOpen);
    if (!dialogOpen) {
      // Reload user info to update password status
      loadUserInfo();
    }
  };

  const name = userEmail || t('account.settings');
  return (
    <PanelBody className="space-y-6">
      {loading ? (
        <PanelLoading />
      ) : (
        <>
          <SettingsGroup data-testid="account-identity">
            <div className="flex items-center gap-3 px-4 py-4">
              <div
                aria-hidden="true"
                className="flex size-10 shrink-0 items-center justify-center rounded-full bg-primary/10 text-base font-semibold uppercase text-primary"
              >
                {name.trim().charAt(0)}
              </div>
              <div className="min-w-0 space-y-0.5">
                <p className="truncate text-sm font-semibold">{name}</p>
                <Badge variant="secondary" className="text-[11px] font-normal">
                  {accountType === 'space'
                    ? t('account.typeSpace')
                    : t('account.typeLocal')}
                </Badge>
              </div>
            </div>
          </SettingsGroup>

          <SettingsGroup title={t('account.signInTitle')}>
            <SettingRow
              label={
                <span className="flex items-center gap-2">
                  <KeyRound className="size-4 text-muted-foreground" />
                  {t('account.passwordStatus')}
                </span>
              }
              description={
                hasPassword
                  ? t('account.passwordSetDescription')
                  : t('account.setPasswordHint')
              }
            >
              <Button
                variant="outline"
                size="sm"
                onClick={() => setPasswordDialogOpen(true)}
                disabled={!systemInfo.allow_modify_login_info}
              >
                {hasPassword
                  ? t('common.changePassword')
                  : t('account.setPassword')}
              </Button>
            </SettingRow>
            <SettingRow
              label={
                <span className="flex items-center gap-2">
                  <Layers className="size-4 text-muted-foreground" />
                  {t('account.spaceStatus')}
                </span>
              }
              description={
                accountType === 'space'
                  ? t('account.spaceBoundDescription')
                  : t('account.bindSpaceDescription')
              }
            >
              {accountType === 'local' ? (
                <Button
                  variant="outline"
                  size="sm"
                  onClick={handleBindSpace}
                  disabled={
                    spaceBindLoading || !systemInfo.allow_modify_login_info
                  }
                >
                  {spaceBindLoading ? (
                    <Loader2 className="size-4 animate-spin" />
                  ) : (
                    <ExternalLink className="size-4" />
                  )}
                  {t('account.bindSpaceButton')}
                </Button>
              ) : (
                <Badge variant="secondary" className="font-normal">
                  {t('account.bound')}
                </Badge>
              )}
            </SettingRow>
          </SettingsGroup>

          {/* Passkeys are OSS-only, so the group is not rendered on cloud. */}
          {passkeySupported && (
            <SettingsGroup
              title={t('account.passkeySectionTitle')}
              description={t('account.passkeySectionDesc')}
              actions={
                <Button
                  variant="outline"
                  size="sm"
                  onClick={handleAddPasskey}
                  disabled={
                    registeringPasskey || !systemInfo.allow_modify_login_info
                  }
                >
                  {registeringPasskey ? (
                    <Loader2 className="size-4 animate-spin" />
                  ) : (
                    <Plus className="size-4" />
                  )}
                  {t('account.addPasskey')}
                </Button>
              }
            >
              {passkeyLoading ? (
                <PanelLoading />
              ) : passkeys.length === 0 ? (
                <SettingsEmpty icon={<Fingerprint />}>
                  {t('account.noPasskeys')}
                </SettingsEmpty>
              ) : (
                passkeys.map((pk) => (
                  <Item key={pk.uuid} size="sm" className={SETTINGS_ITEM_CLASS}>
                    <ItemMedia variant="icon">
                      <Fingerprint className="size-4" />
                    </ItemMedia>
                    <ItemContent>
                      <ItemTitle>{pk.name}</ItemTitle>
                      <ItemDescription>
                        {[
                          pk.created_at &&
                            t('account.passkeyCreated', {
                              date: new Date(pk.created_at).toLocaleDateString(
                                uiLocale(),
                              ),
                            }),
                          pk.last_used_at &&
                            t('account.passkeyLastUsed', {
                              date: new Date(
                                pk.last_used_at,
                              ).toLocaleDateString(uiLocale()),
                            }),
                        ]
                          .filter(Boolean)
                          .join(' · ')}
                      </ItemDescription>
                    </ItemContent>
                    <ItemActions>
                      <Button
                        variant="ghost"
                        size="icon"
                        className="size-8 text-muted-foreground"
                        aria-label={t('account.renamePasskey')}
                        onClick={() => handleRenamePasskey(pk.uuid, pk.name)}
                        disabled={!systemInfo.allow_modify_login_info}
                      >
                        <Pencil className="size-3.5" />
                      </Button>
                      <Button
                        variant="ghost"
                        size="icon"
                        className="size-8 text-muted-foreground hover:text-destructive"
                        aria-label={t('account.deletePasskey')}
                        onClick={() => handleDeletePasskey(pk.uuid)}
                        disabled={!systemInfo.allow_modify_login_info}
                      >
                        <Trash2 className="size-3.5" />
                      </Button>
                    </ItemActions>
                  </Item>
                ))
              )}
            </SettingsGroup>
          )}

          {/* TOTP second factor. Changing one's own factor happens from the
              action on the Account's own row. */}
          <SettingsGroup
            title={t('account.totpSectionTitle')}
            description={
              isManager
                ? t('account.totpManagerSectionDesc')
                : totpStatus?.enabled
                  ? t('account.totpEnabledDesc', {
                      count: totpStatus.recovery_codes_remaining,
                    })
                  : t('account.totpSectionDesc')
            }
          >
            {totpRows.length === 0 ? (
              <SettingsEmpty icon={<ShieldCheck />}>
                {t('account.noAccounts')}
              </SettingsEmpty>
            ) : (
              totpRows.map((row) => {
                // Managers re-bind someone else's factor through a dialog that
                // shows a server-rendered QR code: the Account scans it and
                // reads the code back, so the secret still only reaches their
                // authenticator.
                const isSelf = row.account_uuid === accountUuid;
                return (
                  <Item
                    key={row.account_uuid}
                    size="sm"
                    className={SETTINGS_ITEM_CLASS}
                  >
                    <ItemMedia variant="icon">
                      {row.enabled ? (
                        <ShieldCheck className="size-4 text-emerald-600" />
                      ) : (
                        <ShieldOff className="size-4" />
                      )}
                    </ItemMedia>
                    <ItemContent className="min-w-0">
                      <ItemTitle className="break-all">
                        {row.user}
                        {isSelf && (
                          <Badge variant="outline" className="font-normal">
                            {t('account.you')}
                          </Badge>
                        )}
                      </ItemTitle>
                      <ItemDescription>
                        {[
                          row.enabled
                            ? `${t('account.totpStatusEnabled')} · ${t(
                                'account.totpCodesRemaining',
                                { count: row.recovery_codes_remaining },
                              )}`
                            : t('account.totpStatusDisabled'),
                          row.last_used_at &&
                            t('account.totpLastUsed', {
                              date: new Date(
                                row.last_used_at,
                              ).toLocaleDateString(uiLocale()),
                            }),
                        ]
                          .filter(Boolean)
                          .join(' · ')}
                      </ItemDescription>
                    </ItemContent>
                    <ItemActions>
                      {isSelf ? (
                        <Button
                          variant={row.enabled ? 'outline' : 'default'}
                          size="sm"
                          onClick={() => {
                            setTotpDialogMode(
                              row.enabled ? 'manage' : 'enroll',
                            );
                            setTotpDialogOpen(true);
                          }}
                          disabled={!systemInfo.allow_modify_login_info}
                        >
                          {row.enabled
                            ? t('account.manageTotp')
                            : t('account.enableTotp')}
                        </Button>
                      ) : (
                        isManager && (
                          // Managers can both re-bind an enabled Account and
                          // force-enable one that never had a second factor.
                          <Button
                            variant={row.enabled ? 'ghost' : 'outline'}
                            size="sm"
                            className={
                              row.enabled
                                ? 'text-destructive hover:text-destructive'
                                : undefined
                            }
                            onClick={() => handleRevokeTotp(row)}
                            disabled={!systemInfo.allow_modify_login_info}
                          >
                            {row.enabled ? (
                              <>
                                <Trash2 className="size-3.5" />
                                {t('account.revokeTotp')}
                              </>
                            ) : (
                              t('account.enableTotp')
                            )}
                          </Button>
                        )
                      )}
                    </ItemActions>
                  </Item>
                );
              })
            )}
          </SettingsGroup>
        </>
      )}

      <PasswordChangeDialog
        open={passwordDialogOpen}
        onOpenChange={handlePasswordDialogClose}
        hasPassword={hasPassword}
      />

      <TotpEnrollDialog
        open={totpDialogOpen}
        onOpenChange={setTotpDialogOpen}
        onChanged={() => {
          void loadTotpStatus();
          void loadTotpAccounts();
        }}
        mode={totpDialogMode}
      />

      <TotpAdminResetDialog
        open={adminResetOpen}
        onOpenChange={setAdminResetOpen}
        accountUuid={adminResetTarget?.account_uuid ?? ''}
        accountUser={adminResetTarget?.user ?? ''}
        onChanged={() => {
          void loadTotpStatus();
          void loadTotpAccounts();
        }}
      />
    </PanelBody>
  );
}
