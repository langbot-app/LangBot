import {
  createContext,
  type ReactNode,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { ImageOff, Image as ImageIcon, ExternalLink } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { httpClient } from '@/app/infra/http/HttpClient';
import {
  Dialog,
  DialogContent,
  DialogTitle,
  DialogTrigger,
} from '@/components/ui/dialog';

const MAX_BYTES = 10 * 1024 * 1024;
const MAX_PIXELS = 25_000_000;
const prefix = 'kb-image:';

export function isKnowledgeImage(src: string) {
  return /^kb-image:art_[0-9a-f]{32}$/.test(src);
}

export function isDocumentImage(src: string) {
  return (
    isKnowledgeImage(src) ||
    (src.length <= Math.ceil(MAX_BYTES / 3) * 4 + 32 &&
      /^data:image\/(?:png|jpeg|webp);base64,[a-z0-9+/]+={0,2}$/i.test(src))
  );
}

type ImageScope = { kbId: string; fileId?: string; workspaceUuid: string };

// A repeated illustration shares one authenticated request and one decoded
// resource. Never share the object URL across documents or workspaces.
function createImages({ kbId, fileId, workspaceUuid }: ImageScope) {
  const cache = new Map<
    string,
    { url: Promise<string>; controller: AbortController; readers: number }
  >();
  // A page of small placeholders can intersect all at once before layout settles.
  const slots = Array.from({ length: 3 }, () => Promise.resolve());
  return (src: string) => {
    let current = cache.get(src);
    if (!current) {
      const controller = new AbortController();
      const url = slots.shift()!.then(() => {
        controller.signal.throwIfAborted();
        return isKnowledgeImage(src)
          ? httpClient
              .getKnowledgeImage(kbId, src.slice(prefix.length), fileId, {
                workspaceUuid,
                signal: controller.signal,
              })
              .then((blob) => {
                if (
                  !blob.size ||
                  blob.size > MAX_BYTES ||
                  !/^image\/(png|jpeg|webp|gif)$/i.test(blob.type)
                )
                  throw new Error('Invalid image');
                return URL.createObjectURL(blob);
              })
          : loadUntrustedImage(src, controller.signal);
      });
      slots.push(
        url.then(
          () => {},
          () => {},
        ),
      );
      current = { url, controller, readers: 0 };
      cache.set(src, current);
    }
    const shared = current;
    shared.readers++;
    return {
      url: shared.url,
      release: () => {
        if (--shared.readers) return;
        cache.delete(src);
        shared.controller.abort();
        void shared.url.then(
          (url) => URL.revokeObjectURL(url),
          () => {},
        );
      },
    };
  };
}

const Images = createContext<ReturnType<typeof createImages> | null>(null);

export function KnowledgeImageProvider({
  kbId,
  fileId,
  workspaceUuid,
  children,
}: ImageScope & { children: ReactNode }) {
  const images = useMemo(
    () => createImages({ kbId, fileId, workspaceUuid }),
    [kbId, fileId, workspaceUuid],
  );
  return <Images.Provider value={images}>{children}</Images.Provider>;
}

// Check external and legacy embedded images before allocating a decoder.
function checkedMimeType(data: DataView) {
  const signature = (at: number, s: string) =>
    [...s].every(
      (char, index) => data.getUint8(at + index) === char.charCodeAt(0),
    );
  const dimensions = (type: string, w: number, h: number) => {
    if (!w || !h || w * h > MAX_PIXELS || Math.max(w, h) > 32768)
      throw new Error('Invalid dimensions');
    return type;
  };
  if (signature(0, '\x89PNG\r\n\x1a\n') && signature(12, 'IHDR')) {
    for (let i = 8; i + 12 <= data.byteLength; i += data.getUint32(i) + 12) {
      if (signature(i + 4, 'acTL')) throw new Error('Animated PNG');
      if (signature(i + 4, 'IDAT'))
        return dimensions('image/png', data.getUint32(16), data.getUint32(20));
    }
  }
  if (data.getUint16(0) === 0xffd8) {
    for (let i = 2; i + 9 <= data.byteLength && data.getUint8(i) === 255;) {
      const marker = data.getUint8(i + 1);
      if (marker >= 0xc0 && marker <= 0xc2)
        return dimensions(
          'image/jpeg',
          data.getUint16(i + 7),
          data.getUint16(i + 5),
        );
      const size = data.getUint16(i + 2);
      if (size < 2 || marker === 0xda) break;
      i += size + 2;
    }
  }
  if (signature(0, 'RIFF') && signature(8, 'WEBP')) {
    if (signature(12, 'VP8 ') && signature(23, '\x9d\x01\x2a'))
      return dimensions(
        'image/webp',
        data.getUint16(26, true) & 0x3fff,
        data.getUint16(28, true) & 0x3fff,
      );
    if (signature(12, 'VP8L') && data.getUint8(20) === 0x2f) {
      const size = data.getUint32(21, true);
      return dimensions(
        'image/webp',
        1 + (size & 0x3fff),
        1 + ((size >>> 14) & 0x3fff),
      );
    }
  }
  throw new Error('Unsupported image');
}

async function loadUntrustedImage(src: string, signal: AbortSignal) {
  const response = await fetch(src, {
    signal: AbortSignal.any([signal, AbortSignal.timeout(30000)]),
    credentials: 'omit',
    referrerPolicy: 'no-referrer',
    redirect: 'error',
  });
  if (
    !response.ok ||
    !response.body ||
    Number(response.headers.get('content-length')) > MAX_BYTES
  ) {
    await response.body?.cancel();
    throw new Error('Image unavailable');
  }
  const reader = response.body.getReader();
  const chunks: BlobPart[] = [];
  let size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > MAX_BYTES) {
      await reader.cancel();
      throw new Error('Image too large');
    }
    chunks.push(value.slice());
  }
  const bytes = await new Blob(chunks).arrayBuffer();
  return URL.createObjectURL(
    new Blob([bytes], { type: checkedMimeType(new DataView(bytes)) }),
  );
}

function Picture({
  src,
  alt,
  images,
  external,
}: {
  src: string;
  alt: string;
  images: ReturnType<typeof createImages>;
  external: boolean;
}) {
  const { t } = useTranslation();
  const anchor = useRef<HTMLSpanElement>(null);
  const [requested, setRequested] = useState(false);
  const [url, setUrl] = useState<string>();
  const [failed, setFailed] = useState(false);
  const [originalSize, setOriginalSize] = useState(false);
  const [tall, setTall] = useState(false);

  useEffect(() => {
    if (external || url || failed) return;
    const observer = new IntersectionObserver(
      (entries) => setRequested(entries[entries.length - 1].isIntersecting),
      { rootMargin: '240px' },
    );
    observer.observe(anchor.current!);
    return () => observer.disconnect();
  }, [external, url, failed]);

  useEffect(() => {
    if (!requested) return;
    let active = true;
    const shared = images(src);
    shared.url.then(
      (value) => {
        if (active) setUrl(value);
      },
      () => {
        if (active) setFailed(true);
      },
    );
    return () => {
      active = false;
      shared.release();
    };
  }, [images, src, requested]);

  const imageLabel = alt || t('knowledge.documentsTab.image');
  return (
    <span
      ref={anchor}
      className="kb-image"
      contentEditable={false}
      onClick={(event) => event.stopPropagation()}
    >
      {failed ? (
        external ? (
          <a
            href={src}
            target="_blank"
            rel="noreferrer noopener"
            referrerPolicy="no-referrer"
          >
            {t('knowledge.documentsTab.openExternalImage')} · {imageLabel}
            <ExternalLink className="ms-1 inline size-3" />
          </a>
        ) : (
          <Unavailable alt={alt} />
        )
      ) : url ? (
        <Dialog onOpenChange={() => setOriginalSize(false)}>
          <DialogTrigger asChild>
            <button
              type="button"
              className="cursor-zoom-in rounded-lg focus-visible:ring-2 focus-visible:ring-ring"
              aria-label={t('knowledge.documentsTab.enlargeImage', {
                name: imageLabel,
              })}
            >
              <img
                src={url}
                alt={imageLabel}
                loading="lazy"
                decoding="async"
                draggable={false}
                onLoad={({ currentTarget: image }) =>
                  setTall(image.naturalHeight > image.naturalWidth * 3)
                }
                onError={() => setFailed(true)}
              />
            </button>
          </DialogTrigger>
          <DialogContent
            aria-describedby={undefined}
            className="w-max max-w-[96vw] grid-cols-[minmax(0,1fr)] gap-2 p-3 sm:max-w-[94vw]"
          >
            <DialogTitle className="truncate ps-1 pe-9 py-1 text-sm font-medium">
              {imageLabel}
            </DialogTitle>
            <div className="max-h-[78dvh] overflow-auto overscroll-contain rounded-md">
              <button
                type="button"
                className={
                  originalSize
                    ? 'block cursor-zoom-out'
                    : 'block cursor-zoom-in'
                }
                aria-label={t(
                  originalSize
                    ? 'knowledge.documentsTab.fitImage'
                    : 'knowledge.documentsTab.fullImage',
                )}
                onClick={() => setOriginalSize((value) => !value)}
              >
                <img
                  src={url}
                  alt={imageLabel}
                  className={
                    originalSize
                      ? 'max-w-none'
                      : tall
                        ? 'max-w-[calc(94vw-2rem)]'
                        : 'max-h-[78dvh] max-w-[calc(94vw-2rem)] object-contain'
                  }
                />
              </button>
            </div>
          </DialogContent>
        </Dialog>
      ) : external && !requested ? (
        <button
          type="button"
          className="cursor-pointer rounded-md bg-muted px-2 py-1 text-sm text-muted-foreground hover:text-foreground"
          onClick={() => setRequested(true)}
        >
          <ImageIcon className="me-1.5 inline size-4" />
          {t('knowledge.documentsTab.loadImage')} · {imageLabel}
        </button>
      ) : (
        <span
          className="inline-flex max-w-full items-center gap-2 rounded-md bg-muted px-2 py-1 text-sm text-muted-foreground"
          aria-busy="true"
        >
          <ImageIcon className="size-4 shrink-0" />
          <span className="truncate">{imageLabel}</span>
        </span>
      )}
    </span>
  );
}

function Unavailable({ alt }: { alt: string }) {
  const { t } = useTranslation();
  return (
    <span className="inline-flex max-w-full items-center gap-1.5 text-sm text-muted-foreground">
      <ImageOff className="size-4 shrink-0" />
      <span className="truncate">
        {t('knowledge.documentsTab.imageUnavailable')}
        {alt && ' · ' + alt}
      </span>
    </span>
  );
}

export default function KnowledgeImage({
  src,
  alt,
}: {
  src: string;
  alt: string;
}) {
  const images = useContext(Images);
  if (!images) return alt || null;
  const external = /^https?:\/\//i.test(src);
  if (!external && !isDocumentImage(src)) return <Unavailable alt={alt} />;
  return (
    <Picture
      key={src}
      images={images}
      src={src}
      alt={alt}
      external={external}
    />
  );
}
