import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Plus, Table2, Trash2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Switch } from '@/components/ui/switch';
import { backendClient } from '@/app/infra/http';
import type { DataTable, DataTableFilter } from '@/app/infra/entities/api';
import DataTablesDialog from '../tables/DataTablesDialog';
import { Field, OptionSelect, useFieldError } from './fields';
import { rowsOf, str, type FormProps } from './forms';
import TemplateField from './TemplateField';

const num = (value: unknown, fallback = '') =>
  typeof value === 'number' ? String(value) : fallback;

export function LoopForm({ step, config, set }: FormProps) {
  const { t } = useTranslation();
  const error = useFieldError(step.id);
  return (
    <>
      <Field
        label={t('workflows.loop.items')}
        hint={t('workflows.loop.itemsHint')}
        error={error('items')}
      >
        <TemplateField
          stepId={step.id}
          value={typeof config.items === 'string' ? config.items : ''}
          invalid={Boolean(error('items'))}
          placeholder={t('workflows.loop.itemsPlaceholder')}
          onChange={(value) => set({ items: value })}
        />
      </Field>
      <Field
        label={t('workflows.loop.limit')}
        hint={t('workflows.loop.limitHint')}
      >
        <Input
          type="number"
          min={1}
          max={500}
          value={num(config.limit, '100')}
          onChange={(event) =>
            set({
              limit: Math.min(
                500,
                Math.max(1, Number(event.target.value) || 100),
              ),
            })
          }
        />
      </Field>
      <p className="rounded-md bg-muted/60 px-3 py-2 text-xs leading-relaxed text-muted-foreground">
        {t('workflows.loop.explain')}
      </p>
    </>
  );
}

const UNITS = ['seconds', 'minutes', 'hours'] as const;

export function DelayForm({ step, config, set }: FormProps) {
  const { t } = useTranslation();
  const error = useFieldError(step.id);
  return (
    <>
      <div className="grid grid-cols-2 gap-3">
        <Field label={t('workflows.delay.amount')} error={error('amount')}>
          <Input
            type="number"
            min={1}
            value={num(config.amount)}
            aria-invalid={Boolean(error('amount'))}
            onChange={(event) =>
              set({
                amount:
                  event.target.value === ''
                    ? undefined
                    : Math.max(0, Number(event.target.value)),
              })
            }
          />
        </Field>
        <Field label={t('workflows.delay.unit')} error={error('unit')}>
          <OptionSelect
            value={str(config.unit) || 'minutes'}
            ariaLabel={t('workflows.delay.unit')}
            onChange={(value) => set({ unit: value })}
            options={UNITS.map((value) => ({
              value,
              label: t(`workflows.delay.units.${value}`),
            }))}
          />
        </Field>
      </div>
      <p className="text-xs leading-relaxed text-muted-foreground">
        {t('workflows.delay.hint')}
      </p>
    </>
  );
}

const ACTIONS = ['find', 'insert', 'update', 'delete', 'count'] as const;
const OPS: DataTableFilter['op'][] = [
  'equals',
  'not_equals',
  'contains',
  'not_contains',
  'gt',
  'gte',
  'lt',
  'lte',
  'is_empty',
  'not_empty',
];

/** The data tables of the Workspace, loaded again after they are managed. */
function useDataTables() {
  const [tables, setTables] = useState<DataTable[] | null>(null);
  const load = useCallback(() => {
    backendClient
      .getDataTables()
      .then((result) => setTables(result.tables))
      .catch(() => setTables([]));
  }, []);
  useEffect(load, [load]);
  return { tables, reload: load };
}

export function TableForm({ step, config, set }: FormProps) {
  const { t } = useTranslation();
  const error = useFieldError(step.id);
  const { tables, reload } = useDataTables();
  const [managing, setManaging] = useState(false);
  const table = tables?.find((item) => item.uuid === config.table);
  const action = str(config.action) || 'find';
  const values = (config.values as Record<string, string> | undefined) ?? {};
  const filters = rowsOf(config.filters) as unknown as DataTableFilter[];
  const columns = table?.columns ?? [];
  const columnOptions = [
    ...columns.map((column) => ({
      value: column.key,
      label: column.label || column.key,
    })),
    { value: 'id', label: t('workflows.table.rowId') },
  ];

  const setFilter = (index: number, patch: Partial<DataTableFilter>) =>
    set({
      filters: filters.map((row, at) =>
        at === index ? { ...row, ...patch } : row,
      ),
    });

  return (
    <>
      <Field
        label={t('workflows.table.table')}
        error={error('table')}
        action={
          <Button
            type="button"
            variant="link"
            size="sm"
            className="h-auto p-0 text-xs"
            onClick={() => setManaging(true)}
          >
            {t('workflows.table.manage')}
          </Button>
        }
      >
        {tables && !tables.length ? (
          <div className="flex items-center justify-between gap-2 rounded-(--lb-radius-button) bg-muted/70 px-3 py-2 text-sm text-muted-foreground">
            <span>{t('workflows.table.none')}</span>
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => setManaging(true)}
            >
              <Table2 />
              {t('workflows.table.create')}
            </Button>
          </div>
        ) : (
          <OptionSelect
            value={str(config.table)}
            placeholder={t('workflows.table.choose')}
            ariaLabel={t('workflows.table.table')}
            onChange={(value) =>
              set({
                table: value,
                values: {},
                filters: [],
                // Later steps list the columns of a found row.
                columns:
                  tables
                    ?.find((item) => item.uuid === value)
                    ?.columns.map((column) => column.key) ?? [],
              })
            }
            options={(tables ?? []).map((item) => ({
              value: item.uuid,
              label: item.name,
            }))}
          />
        )}
      </Field>
      <Field label={t('workflows.table.action')} error={error('action')}>
        <OptionSelect
          value={action}
          ariaLabel={t('workflows.table.action')}
          onChange={(value) => set({ action: value })}
          options={ACTIONS.map((value) => ({
            value,
            label: t(`workflows.table.actions.${value}`),
          }))}
        />
      </Field>
      {table && (action === 'insert' || action === 'update') && (
        <Field
          label={t('workflows.table.values')}
          hint={
            action === 'update'
              ? t('workflows.table.valuesUpdateHint')
              : undefined
          }
        >
          <div className="space-y-2">
            {columns.map((column) => (
              <div
                key={column.key}
                className="grid grid-cols-[minmax(0,7rem)_1fr] items-center gap-2"
              >
                <span
                  className="truncate text-sm text-muted-foreground"
                  title={column.key}
                >
                  {column.label || column.key}
                </span>
                <TemplateField
                  stepId={step.id}
                  ariaLabel={column.label || column.key}
                  value={values[column.key] ?? ''}
                  placeholder={t(`workflows.table.types.${column.type}`)}
                  onChange={(value) => {
                    const next = { ...values, [column.key]: value };
                    if (value === '') delete next[column.key];
                    set({ values: next });
                  }}
                />
              </div>
            ))}
          </div>
        </Field>
      )}
      {table && action !== 'insert' && (
        <Field
          label={t('workflows.table.filters')}
          hint={t(
            action === 'update' || action === 'delete'
              ? 'workflows.table.filtersRequired'
              : 'workflows.table.filtersHint',
          )}
          error={error('filters')}
        >
          <div className="space-y-2">
            {filters.map((filter, index) => (
              <div
                key={index}
                className="space-y-2 rounded-(--lb-radius-button) bg-card p-3"
              >
                <div className="flex items-center gap-2">
                  <OptionSelect
                    className="min-w-0 flex-1"
                    value={filter.column ?? ''}
                    ariaLabel={t('workflows.table.column')}
                    placeholder={t('workflows.table.column')}
                    onChange={(value) => setFilter(index, { column: value })}
                    options={columnOptions}
                  />
                  <OptionSelect
                    className="min-w-0 flex-1"
                    value={filter.op ?? 'equals'}
                    ariaLabel={t('workflows.table.op')}
                    onChange={(value) =>
                      setFilter(index, { op: value as DataTableFilter['op'] })
                    }
                    options={OPS.map((value) => ({
                      value,
                      label: t(`workflows.table.ops.${value}`),
                    }))}
                  />
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    className="shrink-0"
                    aria-label={t('common.delete')}
                    onClick={() =>
                      set({ filters: filters.filter((_, at) => at !== index) })
                    }
                  >
                    <Trash2 />
                  </Button>
                </div>
                {!['is_empty', 'not_empty'].includes(filter.op ?? '') && (
                  <TemplateField
                    stepId={step.id}
                    ariaLabel={t('workflows.table.value')}
                    placeholder={t('workflows.table.value')}
                    value={
                      typeof filter.value === 'string'
                        ? filter.value
                        : String(filter.value ?? '')
                    }
                    onChange={(value) => setFilter(index, { value })}
                  />
                )}
              </div>
            ))}
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() =>
                set({
                  filters: [
                    ...filters,
                    {
                      column: columns[0]?.key ?? 'id',
                      op: 'equals',
                      value: '',
                    },
                  ],
                })
              }
            >
              <Plus />
              {t('workflows.table.addFilter')}
            </Button>
          </div>
        </Field>
      )}
      {table && action === 'find' && (
        <>
          <div className="grid grid-cols-2 gap-3">
            <Field label={t('workflows.table.orderBy')}>
              <OptionSelect
                value={str(config.order_by) || 'created_at'}
                ariaLabel={t('workflows.table.orderBy')}
                onChange={(value) =>
                  set({ order_by: value === 'created_at' ? undefined : value })
                }
                options={[
                  {
                    value: 'created_at',
                    label: t('workflows.table.createdAt'),
                  },
                  ...columns.map((column) => ({
                    value: column.key,
                    label: column.label || column.key,
                  })),
                ]}
              />
            </Field>
            <Field label={t('workflows.table.limit')}>
              <Input
                type="number"
                min={1}
                max={200}
                value={num(config.limit, '20')}
                onChange={(event) =>
                  set({
                    limit: Math.min(
                      200,
                      Math.max(1, Number(event.target.value) || 20),
                    ),
                  })
                }
              />
            </Field>
          </div>
          <label className="flex items-center justify-between gap-3 text-sm">
            {t('workflows.table.descending')}
            <Switch
              checked={config.descending === true}
              onCheckedChange={(checked) =>
                set({ descending: checked || undefined })
              }
            />
          </label>
        </>
      )}
      <p className="text-xs leading-relaxed text-muted-foreground">
        {t(`workflows.table.explain.${action}`)}
      </p>
      <DataTablesDialog
        open={managing}
        onOpenChange={(open) => {
          setManaging(open);
          if (!open) reload();
        }}
        initialTable={str(config.table) || undefined}
      />
    </>
  );
}
