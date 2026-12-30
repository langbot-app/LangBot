import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { Pencil, Plus, Table2, Trash2 } from 'lucide-react';
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog';
import { Button, buttonVariants } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { ScrollArea } from '@/components/ui/scroll-area';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { Switch } from '@/components/ui/switch';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { backendClient } from '@/app/infra/http';
import type {
  DataTable,
  DataTableColumn,
  DataTableColumnType,
  DataTableRow,
  DataTableValue,
} from '@/app/infra/entities/api';
import { cn } from '@/lib/utils';

const PAGE = 50;
const TYPES: DataTableColumnType[] = ['text', 'number', 'boolean', 'date'];

const failed = (error: unknown, fallback: string) =>
  toast.error(
    (error as { msg?: string; message?: string })?.msg ||
      (error as Error)?.message ||
      fallback,
  );

/** Data tables of the Workspace: their columns and rows, for workflows to read and write. */
export default function DataTablesDialog({
  open,
  onOpenChange,
  initialTable,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  initialTable?: string;
}) {
  const { t } = useTranslation();
  const [tables, setTables] = useState<DataTable[] | null>(null);
  const [selected, setSelected] = useState<string | undefined>(initialTable);
  const [editing, setEditing] = useState<DataTable | 'new' | null>(null);
  const [deleting, setDeleting] = useState<DataTable | null>(null);

  const [failedLoad, setFailedLoad] = useState(false);
  const load = useCallback(async () => {
    setFailedLoad(false);
    try {
      const result = await backendClient.getDataTables();
      setTables(result.tables);
      setSelected((current) =>
        current && result.tables.some((item) => item.uuid === current)
          ? current
          : result.tables[0]?.uuid,
      );
    } catch {
      setFailedLoad(true);
    }
  }, []);

  useEffect(() => {
    if (open) {
      setTables(null);
      setSelected(initialTable);
      void load();
    }
  }, [open, initialTable, load]);

  const table = tables?.find((item) => item.uuid === selected);

  return (
    <>
      <Dialog open={open} onOpenChange={onOpenChange}>
        <DialogContent className="flex h-[min(44rem,92dvh)] w-[calc(100vw-1.25rem)] max-w-none flex-col gap-0 overflow-hidden p-0 sm:max-w-5xl sm:w-[calc(100vw-2rem)]">
          <DialogHeader className="gap-1 px-4 py-4 text-left sm:px-5">
            <DialogTitle>{t('workflows.tables.title')}</DialogTitle>
            <DialogDescription className="max-md:hidden">
              {t('workflows.tables.description')}
            </DialogDescription>
          </DialogHeader>
          <div className="flex min-h-0 flex-1 flex-col md:flex-row">
            <aside className="flex min-w-0 shrink-0 items-center gap-2 bg-muted/60 p-3 md:w-56 md:flex-col md:items-stretch">
              <Button
                size="sm"
                variant={tables?.length ? 'outline' : 'default'}
                className="shrink-0 max-md:order-last md:w-full"
                onClick={() => setEditing('new')}
              >
                <Plus />
                {t('workflows.tables.new')}
              </Button>
              {/* Phones pick a table from a list; wider screens show it alongside. */}
              <div className="min-w-0 flex-1 md:hidden">
                {!!tables?.length && (
                  <Select value={selected ?? ''} onValueChange={setSelected}>
                    <SelectTrigger
                      className="w-full min-w-0 bg-card"
                      aria-label={t('workflows.tables.title')}
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {tables.map((item) => (
                        <SelectItem key={item.uuid} value={item.uuid}>
                          {item.name}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                )}
              </div>
              <ScrollArea className="hidden min-h-0 flex-1 md:block [&_[data-slot=scroll-area-viewport]>div]:!block">
                <div className="space-y-1">
                  {tables?.map((item) => (
                    <Button
                      key={item.uuid}
                      variant="ghost"
                      className={cn(
                        'h-auto w-full justify-start gap-2 px-2.5 py-2.5 font-normal',
                        item.uuid === selected &&
                          'bg-(--lb-selection) text-(--lb-link) hover:bg-(--lb-selection) hover:text-(--lb-link)',
                      )}
                      aria-pressed={item.uuid === selected}
                      onClick={() => setSelected(item.uuid)}
                    >
                      <Table2 className="text-muted-foreground" />
                      <span className="min-w-0 flex-1 truncate text-left">
                        {item.name}
                      </span>
                      <span className="text-xs text-muted-foreground tabular-nums">
                        {item.row_count ?? 0}
                      </span>
                    </Button>
                  ))}
                </div>
              </ScrollArea>
            </aside>
            <section className="flex min-h-0 min-w-0 flex-1 flex-col">
              {failedLoad ? (
                <LoadNotice retry={() => void load()} />
              ) : tables === null ? (
                <LoadNotice />
              ) : table ? (
                <TableRows
                  key={table.uuid}
                  table={table}
                  onEdit={() => setEditing(table)}
                  onDelete={() => setDeleting(table)}
                  onCountChange={() => void load()}
                />
              ) : (
                <div className="flex flex-1 flex-col items-center justify-center gap-3 p-6 text-center">
                  <Table2 className="size-8 text-muted-foreground" />
                  <p className="max-w-sm text-sm text-muted-foreground">
                    {t('workflows.tables.empty')}
                  </p>
                </div>
              )}
            </section>
          </div>
        </DialogContent>
      </Dialog>
      <TableEditor
        table={editing}
        onClose={() => setEditing(null)}
        onSaved={(saved) => {
          setEditing(null);
          setSelected(saved.uuid);
          void load();
        }}
      />
      <AlertDialog
        open={!!deleting}
        onOpenChange={(value) => !value && setDeleting(null)}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              {t('workflows.tables.deleteTitle', { name: deleting?.name })}
            </AlertDialogTitle>
            <AlertDialogDescription>
              {t('workflows.tables.deleteHint')}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter className="max-sm:gap-2">
            <AlertDialogCancel>{t('common.cancel')}</AlertDialogCancel>
            <AlertDialogAction
              className={buttonVariants({ variant: 'destructive' })}
              onClick={async () => {
                if (!deleting) return;
                try {
                  await backendClient.deleteDataTable(deleting.uuid);
                  setSelected(undefined);
                  await load();
                } catch (error) {
                  failed(error, t('common.operationFailed'));
                }
              }}
            >
              {t('common.delete')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}

function LoadNotice({ retry }: { retry?: () => void }) {
  const { t } = useTranslation();
  return (
    <div
      className="flex min-h-0 flex-1 flex-col items-center justify-center gap-3 px-4 text-center text-sm text-muted-foreground"
      role={retry ? 'alert' : 'status'}
    >
      {t(retry ? 'common.loadFailedTitle' : 'common.loading')}
      {retry && (
        <Button variant="outline" size="sm" onClick={retry}>
          {t('common.retry')}
        </Button>
      )}
    </div>
  );
}

function shown(
  value: DataTableValue,
  column: DataTableColumn,
  t: (key: string) => string,
) {
  if (value === null || value === undefined || value === '') return '—';
  if (column.type === 'boolean')
    return t(value ? 'workflows.types.yes' : 'workflows.types.no');
  if (column.type === 'date')
    return String(value).replace('T00:00:00', '').replace('T', ' ');
  return String(value);
}

function TableRows({
  table,
  onEdit,
  onDelete,
  onCountChange,
}: {
  table: DataTable;
  onEdit: () => void;
  onDelete: () => void;
  onCountChange: () => void;
}) {
  const { t } = useTranslation();
  const [rows, setRows] = useState<DataTableRow[] | null>(null);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [editing, setEditing] = useState<DataTableRow | 'new' | null>(null);
  const [deleting, setDeleting] = useState<DataTableRow | null>(null);
  const [failedLoad, setFailedLoad] = useState(false);

  const load = useCallback(
    async (at: number) => {
      setRows(null);
      setFailedLoad(false);
      try {
        const result = await backendClient.queryDataTableRows(table.uuid, {
          offset: at,
          limit: PAGE,
          descending: true,
        });
        setRows(result.rows);
        setTotal(result.total);
      } catch {
        setFailedLoad(true);
      }
    },
    [table.uuid],
  );

  useEffect(() => {
    void load(offset);
  }, [load, offset]);

  const remove = async (row: DataTableRow) => {
    try {
      await backendClient.deleteDataTableRow(table.uuid, row.id);
      if (offset && rows?.length === 1) setOffset(offset - PAGE);
      else await load(offset);
      onCountChange();
    } catch (error) {
      failed(error, t('common.operationFailed'));
    }
  };

  return (
    <>
      <div className="flex flex-wrap items-center gap-2 px-3 py-3 sm:px-4">
        <div className="min-w-0 flex-1 max-sm:hidden">
          <h3 className="truncate text-sm font-semibold">{table.name}</h3>
          <p className="mt-1 truncate text-xs text-muted-foreground">
            {table.description ||
              t('workflows.tables.rowCount', { count: total })}
          </p>
        </div>
        <Button
          size="sm"
          className="max-sm:mr-auto"
          onClick={() => setEditing('new')}
        >
          <Plus />
          {t('workflows.tables.addRow')}
        </Button>
        <Button size="sm" variant="outline" onClick={onEdit}>
          <Pencil />
          {t('workflows.tables.columns')}
        </Button>
        <Button
          size="icon"
          variant="ghost"
          aria-label={t('common.delete')}
          className="size-8 text-muted-foreground hover:text-destructive"
          onClick={onDelete}
        >
          <Trash2 />
        </Button>
      </div>
      <div className="flex min-h-0 flex-1 flex-col overflow-hidden px-3 pb-3 sm:px-4 sm:pb-4">
        {failedLoad ? (
          <LoadNotice retry={() => void load(offset)} />
        ) : !rows ? (
          <LoadNotice />
        ) : !rows.length ? (
          <p className="p-6 text-center text-sm text-muted-foreground">
            {t('workflows.tables.noRows')}
          </p>
        ) : (
          <Table
            className="max-sm:text-xs"
            containerClassName="overflow-auto rounded-(--lb-radius-button) border border-border/80"
          >
            <TableHeader className="sticky top-0 z-10 bg-muted text-xs">
              <TableRow>
                {table.columns.map((column) => (
                  <TableHead
                    key={column.key}
                    className="px-1 whitespace-nowrap sm:px-3"
                  >
                    {column.label || column.key}
                  </TableHead>
                ))}
                <TableHead className="sticky right-0 w-16 bg-muted sm:w-20" />
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows?.map((row) => (
                <TableRow key={row.id}>
                  {table.columns.map((column) => (
                    <TableCell
                      key={column.key}
                      className="max-w-64 truncate px-1 py-2 sm:px-3"
                      title={shown(row.values[column.key], column, t)}
                    >
                      {shown(row.values[column.key], column, t)}
                    </TableCell>
                  ))}
                  <TableCell className="sticky right-0 bg-card px-0 py-1.5 text-right whitespace-nowrap sm:px-2">
                    <Button
                      size="icon"
                      variant="ghost"
                      className="size-8 text-muted-foreground"
                      aria-label={t('common.edit')}
                      onClick={() => setEditing(row)}
                    >
                      <Pencil />
                    </Button>
                    <Button
                      size="icon"
                      variant="ghost"
                      className="size-8 text-muted-foreground hover:text-destructive"
                      aria-label={t('common.delete')}
                      onClick={() => setDeleting(row)}
                    >
                      <Trash2 />
                    </Button>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </div>
      {total > PAGE && (
        <div className="flex items-center justify-end gap-2 px-4 py-3 text-xs text-muted-foreground">
          {offset + 1}–{Math.min(total, offset + PAGE)} / {total}
          <Button
            size="sm"
            variant="outline"
            disabled={offset === 0}
            onClick={() => setOffset(Math.max(0, offset - PAGE))}
          >
            {t('common.previous')}
          </Button>
          <Button
            size="sm"
            variant="outline"
            disabled={offset + PAGE >= total}
            onClick={() => setOffset(offset + PAGE)}
          >
            {t('common.next')}
          </Button>
        </div>
      )}
      <AlertDialog
        open={!!deleting}
        onOpenChange={(value) => !value && setDeleting(null)}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              {t('workflows.tables.deleteRowTitle')}
            </AlertDialogTitle>
            <AlertDialogDescription className="break-words">
              <span className="block max-h-[40dvh] overflow-y-auto rounded-(--lb-radius-button) bg-muted p-3 text-left [overflow-wrap:anywhere]">
                <span className="mb-1 block font-medium text-foreground">
                  {table.name}
                </span>
                {deleting &&
                  table.columns
                    .slice(0, 3)
                    .map((c) => shown(deleting.values[c.key], c, t))
                    .join(' · ')}
              </span>
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter className="max-sm:gap-2">
            <AlertDialogCancel>{t('common.cancel')}</AlertDialogCancel>
            <AlertDialogAction
              className={buttonVariants({ variant: 'destructive' })}
              onClick={() => deleting && void remove(deleting)}
            >
              {t('common.delete')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      <RowEditor
        table={table}
        row={editing}
        onClose={() => setEditing(null)}
        onSaved={() => {
          setEditing(null);
          void load(offset);
          onCountChange();
        }}
      />
    </>
  );
}

function RowEditor({
  table,
  row,
  onClose,
  onSaved,
}: {
  table: DataTable;
  row: DataTableRow | 'new' | null;
  onClose: () => void;
  onSaved: () => void;
}) {
  const { t } = useTranslation();
  const [values, setValues] = useState<Record<string, DataTableValue>>({});
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (row) setValues(row === 'new' ? {} : { ...row.values });
  }, [row]);

  const save = async () => {
    setSaving(true);
    // Empty fields are stored as empty; dates keep only their day when no time was given.
    const cleaned = Object.fromEntries(
      table.columns.map((column) => {
        const value = values[column.key];
        return [column.key, value === '' || value === undefined ? null : value];
      }),
    );
    try {
      if (row === 'new')
        await backendClient.addDataTableRow(table.uuid, cleaned);
      else if (row)
        await backendClient.updateDataTableRow(table.uuid, row.id, cleaned);
      onSaved();
    } catch (error) {
      failed(error, t('common.operationFailed'));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog open={!!row} onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="flex max-h-[92dvh] flex-col overflow-hidden p-4 sm:max-w-md sm:p-6">
        <DialogHeader>
          <DialogTitle>
            {t(
              row === 'new'
                ? 'workflows.tables.addRow'
                : 'workflows.tables.editRow',
            )}
          </DialogTitle>
        </DialogHeader>
        <div className="-mx-1 min-h-0 space-y-4 overflow-y-auto px-1 py-1">
          {table.columns.map((column) => {
            const value = values[column.key];
            const id = `row-${column.key}`;
            return (
              <div key={column.key} className="space-y-1.5">
                <Label htmlFor={id}>{column.label || column.key}</Label>
                {column.type === 'boolean' ? (
                  <div className="flex h-9 items-center">
                    <Switch
                      id={id}
                      checked={value === true}
                      onCheckedChange={(checked) =>
                        setValues({ ...values, [column.key]: checked })
                      }
                    />
                  </div>
                ) : (
                  <Input
                    id={id}
                    className="dark:scheme-dark"
                    type={
                      column.type === 'number'
                        ? 'number'
                        : column.type === 'date'
                          ? 'datetime-local'
                          : 'text'
                    }
                    value={
                      column.type === 'date' && typeof value === 'string'
                        ? value.length === 10
                          ? value + 'T00:00'
                          : value.slice(0, 16)
                        : value === null || value === undefined
                          ? ''
                          : String(value)
                    }
                    onChange={(event) =>
                      setValues({ ...values, [column.key]: event.target.value })
                    }
                  />
                )}
              </div>
            );
          })}
        </div>
        <DialogFooter className="flex-row justify-end">
          <Button variant="outline" onClick={onClose}>
            {t('common.cancel')}
          </Button>
          <Button disabled={saving} onClick={() => void save()}>
            {t('common.save')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function TableEditor({
  table,
  onClose,
  onSaved,
}: {
  table: DataTable | 'new' | null;
  onClose: () => void;
  onSaved: (table: DataTable) => void;
}) {
  const { t } = useTranslation();
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [columns, setColumns] = useState<DataTableColumn[]>([]);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (!table) return;
    setName(table === 'new' ? '' : table.name);
    setDescription(table === 'new' ? '' : table.description);
    setColumns(
      table === 'new'
        ? [{ key: 'name', label: '', type: 'text' }]
        : table.columns,
    );
  }, [table]);

  const setColumn = (index: number, patch: Partial<DataTableColumn>) =>
    setColumns(
      columns.map((column, at) =>
        at === index ? { ...column, ...patch } : column,
      ),
    );
  const validKey = (key: string) =>
    /^[A-Za-z_][A-Za-z0-9_]*$/.test(key) && key !== 'id';
  const keys = columns.map((column) => column.key);
  const valid =
    name.trim() &&
    columns.length > 0 &&
    columns.every((column) => validKey(column.key)) &&
    new Set(keys).size === keys.length;

  const save = async () => {
    setSaving(true);
    try {
      const body = { name: name.trim(), description, columns };
      const result =
        table === 'new'
          ? await backendClient.createDataTable(body)
          : await backendClient.updateDataTable(
              (table as DataTable).uuid,
              body,
            );
      onSaved(result.table);
    } catch (error) {
      failed(error, t('common.operationFailed'));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog open={!!table} onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="flex max-h-[92dvh] flex-col overflow-hidden p-4 sm:max-w-xl sm:p-6">
        <DialogHeader>
          <DialogTitle>
            {t(
              table === 'new'
                ? 'workflows.tables.new'
                : 'workflows.tables.editTable',
            )}
          </DialogTitle>
        </DialogHeader>
        <div className="-mx-1 min-h-0 space-y-4 overflow-y-auto px-1 py-1">
          <div className="space-y-1.5">
            <Label htmlFor="table-name">{t('workflows.tables.name')}</Label>
            <Input
              id="table-name"
              value={name}
              onChange={(event) => setName(event.target.value)}
            />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="table-description">
              {t('workflows.tables.descriptionLabel')}
            </Label>
            <Input
              id="table-description"
              value={description}
              onChange={(event) => setDescription(event.target.value)}
            />
          </div>
          <div className="space-y-2">
            <Label>{t('workflows.tables.columns')}</Label>
            <DialogDescription className="text-xs leading-relaxed">
              {t('workflows.tables.columnsHint')}
            </DialogDescription>
            <div className="hidden grid-cols-[minmax(0,1fr)_minmax(0,1fr)_7rem_2rem] gap-2 px-1 text-xs text-muted-foreground sm:grid">
              <span>{t('workflows.tables.columnKey')}</span>
              <span>{t('workflows.tables.columnLabel')}</span>
              <span>{t('workflows.tables.columnType')}</span>
            </div>
            {columns.map((column, index) => (
              <div
                key={index}
                className="grid grid-cols-2 items-center gap-2 max-sm:rounded-(--lb-radius-button) max-sm:bg-muted/60 max-sm:p-2 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_7rem_2rem]"
              >
                <Input
                  aria-label={t('workflows.tables.columnKey')}
                  placeholder={t('workflows.tables.columnKey')}
                  value={column.key}
                  aria-invalid={
                    !!column.key &&
                    (!validKey(column.key) ||
                      keys.indexOf(column.key) !== index)
                  }
                  onChange={(event) =>
                    setColumn(index, { key: event.target.value.trim() })
                  }
                />
                <Input
                  aria-label={t('workflows.tables.columnLabel')}
                  placeholder={t('workflows.tables.columnLabel')}
                  value={column.label}
                  onChange={(event) =>
                    setColumn(index, { label: event.target.value })
                  }
                />
                <Select
                  value={column.type}
                  onValueChange={(value) =>
                    setColumn(index, { type: value as DataTableColumnType })
                  }
                >
                  <SelectTrigger
                    className="w-full"
                    aria-label={t('workflows.tables.columnType')}
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {TYPES.map((type) => (
                      <SelectItem key={type} value={type}>
                        {t(`workflows.table.types.${type}`)}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                <Button
                  size="icon"
                  variant="ghost"
                  aria-label={t('common.delete')}
                  className="size-8 justify-self-end text-muted-foreground hover:text-destructive"
                  disabled={columns.length === 1}
                  onClick={() =>
                    setColumns(columns.filter((_, at) => at !== index))
                  }
                >
                  <Trash2 />
                </Button>
              </div>
            ))}
            <Button
              size="sm"
              variant="outline"
              disabled={columns.length >= 50}
              onClick={() =>
                setColumns([...columns, { key: '', label: '', type: 'text' }])
              }
            >
              <Plus />
              {t('workflows.tables.addColumn')}
            </Button>
          </div>
        </div>
        <DialogFooter className="flex-row justify-end">
          <Button variant="outline" onClick={onClose}>
            {t('common.cancel')}
          </Button>
          <Button disabled={!valid || saving} onClick={() => void save()}>
            {t('common.save')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
