import React from 'react';
import { useTranslation } from 'react-i18next';
import { Progress } from '@/components/ui/progress';
import {
  Download,
  Package,
  Rocket,
  CheckCircle2,
  XCircle,
  Loader2,
  X,
  ListTodo,
  Puzzle,
  Server,
  Sparkles,
  RefreshCcw,
  ShieldCheck,
  ShieldAlert,
  RotateCcw,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';
import { Badge } from '@/components/ui/badge';
import {
  usePluginInstallTasks,
  InstallStage,
  PluginInstallTask,
  RESTORE_ALL_PLUGIN_NAME,
} from './PluginInstallTaskContext';
import { cn } from '@/lib/utils';
import { useSidebarData } from '@/app/home/components/home-sidebar/SidebarDataContext';

const STAGE_ICONS: Record<string, React.ElementType> = {
  [InstallStage.CHECKING]: RefreshCcw,
  [InstallStage.DOWNLOADING]: Download,
  [InstallStage.VALIDATING]: ShieldCheck,
  [InstallStage.INSTALLING_DEPS]: Package,
  [InstallStage.INITIALIZING]: Rocket,
  [InstallStage.LAUNCHING]: Rocket,
  [InstallStage.DONE]: CheckCircle2,
  [InstallStage.ERROR]: XCircle,
};

const EXTENSION_TYPE_ICONS: Record<string, React.ElementType> = {
  plugin: Puzzle,
  mcp: Server,
  skill: Sparkles,
};

function TaskQueueItem({
  task,
  onClick,
  onRemove,
}: {
  task: PluginInstallTask;
  onClick: () => void;
  onRemove: () => void;
}) {
  const { t } = useTranslation();
  const isDone = task.stage === InstallStage.DONE;
  const isError = task.stage === InstallStage.ERROR;
  const isRunning = !isDone && !isError;
  const { plugins } = useSidebarData();
  const awaitingPermission =
    isDone &&
    task.extensionType === 'plugin' &&
    task.operation !== 'restore' &&
    (plugins.find((plugin) => plugin.id === task.pluginName)
      ?.pendingConfirmation ??
      task.pendingConfirmation);
  const StageIcon = awaitingPermission
    ? ShieldAlert
    : task.operation === 'restore' && isRunning
      ? RotateCcw
      : STAGE_ICONS[task.stage] || Download;
  const TypeIcon = EXTENSION_TYPE_ICONS[task.extensionType] || Puzzle;

  const getTypeBadgeClass = () => {
    switch (task.extensionType) {
      case 'mcp':
        return 'border-0 bg-sky-500/10 text-sky-700 dark:text-sky-300';
      case 'skill':
        return 'border-0 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300';
      default:
        return 'border-0 bg-violet-500/10 text-violet-700 dark:text-violet-300';
    }
  };

  const getTypeLabel = () => {
    switch (task.extensionType) {
      case 'mcp':
        return 'MCP';
      case 'skill':
        return t('common.skill');
      default:
        return t('market.typePlugin');
    }
  };

  const getInstallCompleteMessage = () => {
    if (task.operation === 'upgrade') {
      return t('plugins.installProgress.updateComplete');
    }
    if (task.operation === 'restore') {
      return t('pluginTombstone.restoreComplete');
    }
    switch (task.extensionType) {
      case 'mcp':
        return t('plugins.installProgress.installCompleteMCP');
      case 'skill':
        return t('plugins.installProgress.installCompleteSkill');
      default:
        return t('plugins.installProgress.installCompletePlugin');
    }
  };

  const stageLabel = (() => {
    switch (task.stage) {
      case InstallStage.CHECKING:
        return t('plugins.installProgress.checkingUpdate');
      case InstallStage.DOWNLOADING:
        return t('plugins.installProgress.downloading');
      case InstallStage.VALIDATING:
        return t('plugins.installProgress.validating');
      case InstallStage.INSTALLING_DEPS:
        return task.operation === 'upgrade'
          ? t('plugins.installProgress.applyingUpdate')
          : task.operation === 'restore'
            ? t('pluginTombstone.restoringStage')
            : t('plugins.installProgress.installingDeps');
      case InstallStage.INITIALIZING:
      case InstallStage.LAUNCHING:
        return t('plugins.installProgress.activating');
      case InstallStage.DONE:
        return awaitingPermission
          ? t('pluginPermissions.statusPending')
          : getInstallCompleteMessage();
      case InstallStage.ERROR:
        return t('plugins.installProgress.failed');
      default:
        return '';
    }
  })();

  return (
    <div className="relative flex items-center gap-2.5 px-2 py-2 rounded-xl hover:bg-muted transition-colors focus-within:bg-muted">
      <div
        className={cn(
          'flex items-center justify-center w-7 h-7 rounded-full shrink-0',
          awaitingPermission &&
            'bg-amber-500/10 text-amber-700 dark:text-amber-300',
          isDone &&
            !awaitingPermission &&
            'bg-emerald-500/10 text-emerald-700 dark:text-emerald-300',
          isError &&
            'bg-red-100 dark:bg-red-900/30 text-red-600 dark:text-red-400',
          isRunning && 'bg-(--lb-selection) text-(--lb-link)',
        )}
      >
        {isRunning ? (
          <Loader2 className="w-3.5 h-3.5 animate-spin" />
        ) : (
          <StageIcon className="w-3.5 h-3.5" />
        )}
      </div>

      <div className="flex-1 min-w-0">
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={onClick}
            aria-description={stageLabel}
            title={task.pluginName}
            className="line-clamp-2 cursor-pointer text-left text-sm font-medium wrap-anywhere outline-none after:absolute after:inset-0 after:rounded-xl focus-visible:after:ring-2 focus-visible:after:ring-ring"
          >
            {task.operation === 'restore' &&
            task.pluginName === RESTORE_ALL_PLUGIN_NAME
              ? t('pluginTombstone.allPlugins')
              : task.pluginName}
          </button>
          <Badge
            variant="outline"
            className={cn(
              'text-[11px] px-1.5 py-0.5 flex-shrink-0',
              getTypeBadgeClass(),
            )}
          >
            <TypeIcon className="w-3 h-3 mr-0.5" />
            {getTypeLabel()}
          </Badge>
        </div>
        <div className="flex items-center gap-2">
          <span className="text-xs text-muted-foreground">{stageLabel}</span>
          {isRunning && (
            <span className="text-xs text-muted-foreground">
              {task.overallProgress}%
            </span>
          )}
        </div>
        {isRunning && (
          <Progress value={task.overallProgress} className="h-1 mt-1" />
        )}
      </div>

      {(isDone || isError) && (
        <Button
          variant="ghost"
          size="icon"
          className="relative size-8 shrink-0 text-muted-foreground"
          aria-label={t('common.clear') + ' · ' + task.pluginName}
          onClick={(e) => {
            e.stopPropagation();
            onRemove();
          }}
        >
          <X className="w-3 h-3" />
        </Button>
      )}
    </div>
  );
}

export default function PluginInstallTaskQueue() {
  const { t } = useTranslation();
  const { tasks, setSelectedTaskId, removeTask, clearCompletedTasks } =
    usePluginInstallTasks();

  const runningCount = tasks.filter(
    (t) => t.stage !== InstallStage.DONE && t.stage !== InstallStage.ERROR,
  ).length;
  const hasCompleted = tasks.some(
    (t) => t.stage === InstallStage.DONE || t.stage === InstallStage.ERROR,
  );

  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button
          variant="outline"
          className="relative size-10 has-[>svg]:px-0 @[52rem]:w-auto @[52rem]:has-[>svg]:px-3"
          title={t('plugins.installProgress.taskQueue')}
        >
          <ListTodo className="size-4" />
          <span className="sr-only @[52rem]:not-sr-only">
            {t('plugins.installProgress.taskQueue')}
          </span>
          {runningCount > 0 && (
            <Badge
              variant="default"
              className="absolute -top-1.5 -right-1.5 h-4 min-w-4 px-1 text-[10px] @[52rem]:static @[52rem]:h-5 @[52rem]:min-w-5 @[52rem]:text-xs"
            >
              {runningCount}
            </Badge>
          )}
        </Button>
      </PopoverTrigger>
      <PopoverContent
        className="w-[340px] max-w-[calc(100vw-2rem)] max-h-[var(--radix-popover-content-available-height)] overflow-auto p-2"
        align="end"
      >
        <div className="flex flex-wrap items-center justify-between gap-1 px-2 py-1.5 mb-1">
          <span className="text-sm font-semibold">
            {t('plugins.installProgress.taskQueue')}
          </span>
          {hasCompleted && (
            <Button
              variant="ghost"
              size="sm"
              className="min-h-8 text-xs px-2"
              onClick={clearCompletedTasks}
            >
              {t('plugins.installProgress.clearCompleted')}
            </Button>
          )}
        </div>
        <div className="max-h-[300px] overflow-y-auto space-y-0.5">
          {tasks.length === 0 ? (
            <div className="py-6 text-center text-sm text-muted-foreground">
              {t('plugins.installProgress.noTasks')}
            </div>
          ) : (
            tasks.map((task) => (
              <TaskQueueItem
                key={task.id}
                task={task}
                onClick={() => setSelectedTaskId(task.id)}
                onRemove={() => removeTask(task.id)}
              />
            ))
          )}
        </div>
      </PopoverContent>
    </Popover>
  );
}
