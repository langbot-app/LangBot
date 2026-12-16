import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { CloudUpload } from 'lucide-react';
import mime from 'mime';
import { Card, CardContent } from '@/components/ui/card';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { Button } from '@/components/ui/button';
import { httpClient } from '@/app/infra/http/HttpClient';
import { toast } from 'sonner';
import { useTranslation } from 'react-i18next';
import { KnowledgeEngineInfo, ParserInfo } from '@/app/infra/entities/api';
import { CustomApiError } from '@/app/infra/entities/common';
import { extractI18nObject } from '@/i18n/I18nProvider';

const builtinExtensions = [
  '.pdf',
  '.doc',
  '.docx',
  '.txt',
  '.md',
  '.html',
  '.zip',
];

function fileExtension(file: File) {
  return file.name.toLowerCase().match(/\.[^.]+$/)?.[0] ?? '';
}

async function isPlainText(file: File) {
  // Browsers can report a CSV as an Excel workbook or omit its MIME type.
  const type =
    mime.getType(fileExtension(file)) ||
    (file.type === 'application/octet-stream' ? '' : file.type);
  if (type && !type.startsWith('text/')) return false;

  try {
    const bytes = new Uint8Array(await file.arrayBuffer());
    const encoding =
      bytes[0] === 0xff && bytes[1] === 0xfe
        ? 'utf-16le'
        : bytes[0] === 0xfe && bytes[1] === 0xff
          ? 'utf-16be'
          : 'utf-8';
    const text = new TextDecoder(encoding, { fatal: true }).decode(bytes);
    return !/\p{Cc}/u.test(text.replace(/[\t\r\n]/g, ''));
  } catch {
    return false;
  }
}

interface FileUploadZoneProps {
  kbId: string;
  engine?: KnowledgeEngineInfo;
  onUploadSuccess: () => void;
  onUploadError: (error: string) => void;
}

export default function FileUploadZone({
  kbId,
  engine,
  onUploadSuccess,
  onUploadError,
}: FileUploadZoneProps) {
  const { t } = useTranslation();
  const [isDragOver, setIsDragOver] = useState(false);
  const [isUploading, setIsUploading] = useState(false);

  // Parser selection state
  const [pendingFile, setPendingFile] = useState<File | null>(null);
  const [installedParsers, setInstalledParsers] = useState<ParserInfo[]>([]);
  const [availableParsers, setAvailableParsers] = useState<ParserInfo[]>([]);
  const [selectedParser, setSelectedParser] = useState<string>('builtin');
  const [loadingParsers, setLoadingParsers] = useState(false);
  const lookupFile = useRef<File | null>(null);

  const ragEngineCanParse =
    engine?.capabilities?.includes('doc_parsing') ?? false;
  const hasLangRagTextFallback =
    ragEngineCanParse && engine?.plugin_id === 'langbot-team/LangRAG';
  const builtinAvailable =
    ragEngineCanParse &&
    pendingFile &&
    builtinExtensions.includes(fileExtension(pendingFile));

  // The picker includes formats declared by parsers installed in this workspace.
  useEffect(() => {
    let active = true;
    setInstalledParsers([]);
    setLoadingParsers(false);
    setPendingFile(null);
    httpClient
      .listParsers()
      .then(
        (resp) => resp.parsers,
        () => [],
      )
      .then((parsers) => {
        if (active) setInstalledParsers(parsers);
      });
    return () => {
      active = false;
      lookupFile.current = null;
    };
  }, [kbId]);

  const pluginTypes = new Set(
    installedParsers.flatMap((parser) => parser.supported_mime_types),
  );
  const formats = new Set(ragEngineCanParse ? builtinExtensions : []);
  if (hasLangRagTextFallback) formats.add('.csv');
  const accepted = new Set(formats);
  if (hasLangRagTextFallback) accepted.add('text/*');
  for (const type of pluginTypes) {
    const primary = mime.getExtension(type);
    formats.add(primary ? `.${primary}` : type);
    accepted.add(type);
    for (const ext of mime.getAllExtensions(type) ?? [])
      accepted.add(`.${ext}`);
  }

  const doUpload = useCallback(
    async (file: File, parserPluginId?: string) => {
      setIsUploading(true);
      const toastId = toast.loading(t('knowledge.documentsTab.uploadingFile'));

      try {
        // Step 1: Upload file to server
        const uploadResult = await httpClient.uploadDocumentFile(file);

        // Step 2: Associate file with knowledge base (with optional parser)
        await httpClient.uploadKnowledgeBaseFile(
          kbId,
          uploadResult.file_id,
          parserPluginId,
        );

        toast.success(t('knowledge.documentsTab.uploadSuccess'), {
          id: toastId,
        });
        onUploadSuccess();
      } catch (error) {
        console.error('File upload failed:', error);
        const errorMessage =
          t('knowledge.documentsTab.uploadError') +
          (error as CustomApiError).msg;
        toast.error(errorMessage, { id: toastId });
        onUploadError(errorMessage);
      } finally {
        setIsUploading(false);
        setPendingFile(null);
        setAvailableParsers([]);
        setSelectedParser('builtin');
      }
    },
    [kbId, onUploadSuccess, onUploadError, t],
  );

  const handleFileSelected = useCallback(
    async (file: File) => {
      if (isUploading || loadingParsers) return;

      // Check file size (10MB limit)
      const MAX_FILE_SIZE = 10 * 1024 * 1024; // 10MB
      if (file.size > MAX_FILE_SIZE) {
        toast.error(t('knowledge.documentsTab.fileSizeExceeded'));
        return;
      }

      const extension = fileExtension(file);
      const builtin =
        ragEngineCanParse && builtinExtensions.includes(extension);
      const fileType =
        !file.type ||
        file.type === 'application/octet-stream' ||
        (extension === '.csv' && file.type === 'application/vnd.ms-excel')
          ? mime.getType(extension) || file.type
          : file.type;
      lookupFile.current = file;
      setLoadingParsers(true);
      const parsers = fileType
        ? await httpClient
            .listParsers(fileType)
            .then((resp) => resp.parsers)
            .catch(() => [])
        : [];
      const nativeOnly =
        parsers.length === 0 &&
        (builtin || (hasLangRagTextFallback && (await isPlainText(file))));
      if (lookupFile.current !== file) return;
      lookupFile.current = null;
      setLoadingParsers(false);
      if (nativeOnly) {
        await doUpload(file);
        return;
      }
      setAvailableParsers(parsers);
      setSelectedParser(builtin ? 'builtin' : (parsers[0]?.plugin_id ?? ''));
      setPendingFile(file);
    },
    [
      isUploading,
      loadingParsers,
      ragEngineCanParse,
      hasLangRagTextFallback,
      doUpload,
      t,
    ],
  );

  const handleConfirmUpload = useCallback(() => {
    if (!pendingFile) return;
    const parserPluginId =
      selectedParser === 'builtin' ? undefined : selectedParser;
    doUpload(pendingFile, parserPluginId);
  }, [pendingFile, selectedParser, doUpload]);

  const handleCancelUpload = useCallback(() => {
    setPendingFile(null);
    setAvailableParsers([]);
    setSelectedParser('builtin');
  }, []);

  const handleDragOver = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    setIsDragOver(true);
  }, []);

  const handleDragLeave = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    setIsDragOver(false);
  }, []);

  const handleDrop = useCallback(
    (e: React.DragEvent) => {
      e.preventDefault();
      setIsDragOver(false);

      const files = Array.from(e.dataTransfer.files);
      if (files.length > 0) {
        handleFileSelected(files[0]);
      }
    },
    [handleFileSelected],
  );

  const handleFileSelect = useCallback(
    (e: React.ChangeEvent<HTMLInputElement>) => {
      const files = e.target.files;
      if (files && files.length > 0) {
        handleFileSelected(files[0]);
      }
      // Reset the input so the same file can be selected again
      e.target.value = '';
    },
    [handleFileSelected],
  );

  const noParserAvailable = !builtinAvailable && availableParsers.length === 0;

  return (
    <Card className="mb-4">
      <CardContent className="p-4">
        {pendingFile ? (
          <div className="space-y-3">
            <p className="text-sm font-medium text-gray-900 dark:text-gray-100">
              {pendingFile.name}
            </p>
            {noParserAvailable ? (
              <div className="rounded-md bg-yellow-50 dark:bg-yellow-900/20 border border-yellow-200 dark:border-yellow-800 p-3">
                <p className="text-sm text-yellow-800 dark:text-yellow-200">
                  {t('knowledge.documentsTab.noParserAvailable')}
                </p>
                <Link
                  to="/home/add-extension"
                  className="text-sm text-primary hover:underline mt-1 inline-block"
                >
                  {t('knowledge.documentsTab.installParserHint')}
                </Link>
              </div>
            ) : (
              <div className="space-y-2">
                <label className="text-sm text-gray-600 dark:text-gray-400">
                  {t('knowledge.documentsTab.selectParser')}
                </label>
                <Select
                  value={selectedParser}
                  onValueChange={setSelectedParser}
                >
                  <SelectTrigger className="w-full">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {builtinAvailable && (
                      <SelectItem value="builtin">
                        {engine?.name
                          ? extractI18nObject(engine.name)
                          : t('knowledge.documentsTab.builtInParser')}
                      </SelectItem>
                    )}
                    {availableParsers.map((parser) => (
                      <SelectItem
                        key={parser.plugin_id}
                        value={parser.plugin_id}
                      >
                        {extractI18nObject(parser.name)}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            )}
            <div className="flex justify-end gap-2">
              <Button variant="outline" size="sm" onClick={handleCancelUpload}>
                {t('knowledge.documentsTab.cancelUpload')}
              </Button>
              {!noParserAvailable && (
                <Button size="sm" onClick={handleConfirmUpload}>
                  {t('knowledge.documentsTab.confirmUpload')}
                </Button>
              )}
            </div>
          </div>
        ) : (
          <div
            className={`
              relative border-2 border-dashed rounded-lg p-4 text-center transition-colors
              ${
                isDragOver
                  ? 'border-blue-500 bg-blue-50'
                  : 'border-gray-300 hover:border-gray-400'
              }
              ${isUploading || loadingParsers ? 'opacity-50 pointer-events-none' : ''}
            `}
            onDragOver={handleDragOver}
            onDragLeave={handleDragLeave}
            onDrop={handleDrop}
          >
            <input
              type="file"
              id="file-upload"
              accept={Array.from(accepted).join(',')}
              className="hidden"
              onChange={handleFileSelect}
              disabled={isUploading || loadingParsers}
            />

            <label htmlFor="file-upload" className="cursor-pointer block">
              <div className="space-y-2">
                <div className="mx-auto w-10 h-10 bg-gray-100 rounded-full flex items-center justify-center">
                  <CloudUpload className="w-5 h-5 text-gray-400" />
                </div>

                <div>
                  <p className="text-base font-medium text-gray-900 dark:text-gray-100">
                    {isUploading
                      ? t('knowledge.documentsTab.uploading')
                      : t('knowledge.documentsTab.dragAndDrop')}
                  </p>
                  <p className="text-xs text-gray-500 mt-1 dark:text-gray-400">
                    {formats.size > 0 &&
                      t('knowledge.documentsTab.supportedFormats', {
                        formats: Array.from(formats).join(', '),
                      })}
                  </p>
                </div>
              </div>
            </label>
          </div>
        )}
      </CardContent>
    </Card>
  );
}
