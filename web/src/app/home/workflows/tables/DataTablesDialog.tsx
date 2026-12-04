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
import { Button } from '@/components/ui/button';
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

  const load = useCallback(async () => {
    try {
      const result = await backendClient.getDataTables();
      setTables(result.tables);
      setSelected((current) =>
        current && result.tables.some((item) => item.uuid === current)
          ? current
          : result.tables[0]?.uuid,
      );
    } catch (error) {
      setTables([]);
      failed(error, t('common.loadFailed'));
    }
  }, [t]);

  useEffect(() => {
    if (open) {
      setSelected(initialTable);
      void load();
    }
  }, [open, initialTable, load]);

  const table = tables?.find((item) => item.uuid === selected);

  return (
    <>
      <Dialog open={open} onOpenChange={onOpenChange}>
        <DialogContent className="flex h-[min(44rem,90vh)] w-[calc(100vw-2rem)] max-w-5xl flex-col gap-0 p-0 sm:max-w-5xl">
          <DialogHeader className="border-b px-5 py-4">
            <DialogTitle>{t('workflows.tables.title')}</DialogTitle>
            <DialogDescription>
              {t('workflows.tables.description')}
            </DialogDescription>
          </DialogHeader>
          <div className="flex min-h-0 flex-1 flex-col md:flex-row">
            <aside className="flex shrink-0 flex-col gap-2 border-b p-3 md:w-56 md:border-r md:border-b-0">
              <Button
                size="sm"
                className="w-full"
                onClick={() => setEditing('new')}
              >
                <Plus />
                {t('workflows.tables.new')}
              </Button>
              {/* Phones pick a table from a list; wider screens show it alongside. */}
              <div className="md:hidden">
                {!!tables?.length && (
                  <Select value={selected ?? ''} onValueChange={setSelected}>
                    <SelectTrigger
                      className="w-full"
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
              <ScrollArea className="hidden min-h-0 flex-1 md:block">
                <div className="space-y-1">
                  {tables?.map((item) => (
                    <Button
                      key={item.uuid}
                      variant="ghost"
                      className={cn(
                        'h-auto w-full justify-start gap-2 px-2 py-1.5 font-normal',
                        item.uuid === selected &&
                          'bg-accent text-accent-foreground',
                      )}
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
              {tables === null ? null : table ? (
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
          <AlertDialogFooter>
            <AlertDialogCancel>{t('common.cancel')}</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-white hover:bg-destructive/90"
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

  const load = useCallback(
    async (at: number) => {
      try {
        const result = await backendClient.queryDataTableRows(table.uuid, {
          offset: at,
          limit: PAGE,
          descending: true,
        });
        setRows(result.rows);
        setTotal(result.total);
      } catch (error) {
        setRows([]);
        failed(error, t('common.loadFailed'));
      }
    },
    [table.uuid, t],
  );

  useEffect(() => {
    void load(offset);
  }, [load, offset]);

  const remove = async (row: DataTableRow) => {
    try {
      await backendClient.deleteDataTableRow(table.uuid, row.id);
      await load(offset);
      onCountChange();
    } catch (error) {
      failed(error, t('common.operationFailed'));
    }
  };

  return (
    <>
      <div className="flex flex-wrap items-center gap-2 border-b px-4 py-3">
        <div className="min-w-0 flex-1">
          <h3 className="truncate font-medium">{table.name}</h3>
          <p className="truncate text-xs text-muted-foreground">
            {table.description ||
              t('workflows.tables.rowCount', { count: total })}
          </p>
        </div>
        <Button size="sm" onClick={() => setEditing('new')}>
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
          onClick={onDelete}
        >
          <Trash2 />
        </Button>
      </div>
      <div className="min-h-0 flex-1 overflow-auto">
        {rows && !rows.length ? (
          <p className="p-6 text-center text-sm text-muted-foreground">
            {t('workflows.tables.noRows')}
          </p>
        ) : (
          <Table>
            <TableHeader>
              <TableRow>
                {table.columns.map((column) => (
                  <TableHead key={column.key} className="whitespace-nowrap">
                    {column.label || column.key}
                  </TableHead>
                ))}
                <TableHead className="w-20" />
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows?.map((row) => (
                <TableRow key={row.id}>
                  {table.columns.map((column) => (
                    <TableCell key={column.key} className="max-w-64 truncate">
                      {shown(row.values[column.key], column, t)}
                    </TableCell>
                  ))}
                  <TableCell className="text-right whitespace-nowrap">
                    <Button
                      size="icon"
                      variant="ghost"
                      className="size-7"
                      aria-label={t('common.edit')}
                      onClick={() => setEditing(row)}
                    >
                      <Pencil />
                    </Button>
                    <Button
                      size="icon"
                      variant="ghost"
                      className="size-7"
                      aria-label={t('common.delete')}
                      onClick={() => void remove(row)}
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
        <div className="flex items-center justify-end gap-2 border-t px-4 py-2 text-xs text-muted-foreground">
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
      <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-md">
        <DialogHeader>
          <DialogTitle>
            {t(
              row === 'new'
                ? 'workflows.tables.addRow'
                : 'workflows.tables.editRow',
            )}
          </DialogTitle>
        </DialogHeader>
        <div className="space-y-3">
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
                    type={
                      column.type === 'number'
                        ? 'number'
                        : column.type === 'date'
                          ? 'datetime-local'
                          : 'text'
                    }
                    value={
                      column.type === 'date' && typeof value === 'string'
                        ? value.slice(0, 16)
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
        <DialogFooter>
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
      <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>
            {t(
              table === 'new'
                ? 'workflows.tables.new'
                : 'workflows.tables.editTable',
            )}
          </DialogTitle>
          <DialogDescription>
            {t('workflows.tables.columnsHint')}
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-4">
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
            {columns.map((column, index) => (
              <div
                key={index}
                className="grid grid-cols-[1fr_1fr_7rem_auto] items-center gap-2"
              >
                <Input
                  aria-label={t('workflows.tables.columnKey')}
                  placeholder={t('workflows.tables.columnKey')}
                  value={column.key}
                  aria-invalid={!!column.key && !validKey(column.key)}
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
        <DialogFooter>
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
