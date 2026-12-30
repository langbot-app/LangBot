import { useCheckExtensionQuota } from '@/app/home/components/workspace-quota/useCheckExtensionQuota';
import { useWorkspaceQuotaStatus } from '@/app/home/components/workspace-quota/useWorkspaceQuotaStatus';
import { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { Button } from '@/components/ui/button';
import { AssistantAction } from '../components/assistant/AssistantAction';
import {
  ExtensionDelete,
  ExtensionHeading,
  useExtensionTab,
} from '../plugins/components/extension-detail';
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';
import { httpClient } from '@/app/infra/http/HttpClient';
import SkillForm from '@/app/home/skills/components/skill-form/SkillForm';
import { Share2, Sparkles } from 'lucide-react';
import ShareSkillDialog from '@/app/home/components/space-share/ShareSkillDialog';
import { useCurrentWorkspace } from '@/app/infra/http';

export default function SkillDetailContent({ id }: { id: string }) {
  const isCreateMode = id === 'new';
  const navigate = useNavigate();
  const { t } = useTranslation();
  const currentWorkspace = useCurrentWorkspace();
  const canManage =
    currentWorkspace?.permissions.includes('resource.manage') ?? false;
  const { extensions } = useWorkspaceQuotaStatus();
  const checkExtensionsLimit = useCheckExtensionQuota(extensions);
  const { refreshSkills, skills, setDetailEntityName } = useSidebarData();
  const { tab, select } = useExtensionTab('files');
  const [formDirty, setFormDirty] = useState(false);
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);
  const [showShare, setShowShare] = useState(false);
  const skill = skills.find((item) => item.id === id);
  useEffect(() => {
    if (isCreateMode) {
      setDetailEntityName(t('skills.createSkill'));
    } else {
      setDetailEntityName(skill?.name ?? id);
    }
    return () => setDetailEntityName(null);
  }, [id, isCreateMode, setDetailEntityName, skill, t]);

  function handleCreated(name: string) {
    void refreshSkills();
    navigate(`/home/skills?id=${encodeURIComponent(name)}`, { replace: true });
  }

  function handleSkillUpdated() {
    void refreshSkills();
  }

  async function confirmDelete() {
    try {
      await httpClient.deleteSkill(id);
      toast.success(t('skills.deleteSuccess'));
      setShowDeleteConfirm(false);
      void refreshSkills();
      navigate('/home/extensions', { replace: true });
    } catch (error) {
      toast.error(t('skills.deleteError') + String(error));
    }
  }

  if (isCreateMode) {
    return (
      <fieldset className="contents" disabled={!canManage}>
        <SkillForm
          beforeCreate={checkExtensionsLimit}
          onCancel={() => navigate('/home/add-extension')}
          onNewSkillCreated={handleCreated}
          onSkillUpdated={handleSkillUpdated}
        />
      </fieldset>
    );
  }

  const editActions = (
    <ExtensionDelete
      title={t('skills.delete')}
      hint={t('skills.dangerZoneDescription')}
      onDelete={() => setShowDeleteConfirm(true)}
    />
  );

  return (
    <>
      <div className="@container mx-auto h-full w-full min-w-0 max-w-[1104px] overflow-y-auto overscroll-contain">
        <div className="flex min-h-full min-w-0 flex-col px-1 pt-3 pb-6 @lg:px-5 @lg:pt-6">
          <ExtensionHeading
            title={skill?.name ?? id}
            type={t('market.typeSkill')}
            icon={Sparkles}
            description={skill?.description}
            metadata={
              skill?.name &&
              id !== skill.name && <span className="wrap-anywhere">{id}</span>
            }
            actions={
              canManage && (
                <>
                  {!formDirty && skill && <AssistantAction task="configure" />}
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={() => setShowShare(true)}
                  >
                    <Share2 />
                    {t('spaceShare.shareToSpace')}
                  </Button>
                  {formDirty && (
                    <Button type="submit" size="sm" form="skill-form">
                      {t('common.save')}
                    </Button>
                  )}
                </>
              )
            }
          />
          {showShare && (
            <ShareSkillDialog
              open={showShare}
              onOpenChange={setShowShare}
              skillName={id}
              displayName={skill?.name || id}
              description={skill?.description || ''}
            />
          )}

          <div className="min-w-0 flex-1">
            <SkillForm
              key={id}
              initSkillName={id}
              layout="split"
              activeTab={tab}
              onTabChange={select}
              onDirtyChange={setFormDirty}
              readOnly={!canManage}
              sideFooter={canManage ? editActions : undefined}
              onNewSkillCreated={handleCreated}
              onSkillUpdated={handleSkillUpdated}
            />
          </div>
        </div>
      </div>

      <Dialog open={showDeleteConfirm} onOpenChange={setShowDeleteConfirm}>
        <DialogContent className="max-h-[min(420px,80vh)] overflow-y-auto">
          <DialogHeader>
            <DialogTitle>{t('common.confirmDelete')}</DialogTitle>
          </DialogHeader>
          <div className="py-4">{t('skills.deleteConfirmation')}</div>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => setShowDeleteConfirm(false)}
            >
              {t('common.cancel')}
            </Button>
            <Button variant="destructive" onClick={confirmDelete}>
              {t('common.confirmDelete')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
