/** 本轮图片的画廊,以及它和用户附图共用的灯箱。历史只保存图片引用,不保存图片字节。 */

import { createContext, useContext, useEffect, useRef, useState } from "react";
import { fetchSessionImage } from "../api";
import type { ComponentProps, PointerEvent as ReactPointerEvent, ReactNode } from "react";
import type { TranscriptImage } from "../types";
import { Modal } from "./Modal";

const MIN_ZOOM = 0.25;
/** 按钮和快捷键的放大上限;「原始尺寸」不受它限制,超大截图要能看清像素 */
const MAX_ZOOM = 6;

type Viewer = { images: TranscriptImage[]; index: number };

const LightboxContext = createContext<(viewer: Viewer) => void>(() => undefined);

/** 灯箱状态放在消息区一层:运行结束同步历史时回合会重挂载,挂在缩略图上的灯箱会被顺带关掉。 */
export function LightboxProvider({ children }: { children: ReactNode }) {
  const [viewer, setViewer] = useState<Viewer | null>(null);
  return (
    <LightboxContext.Provider value={setViewer}>
      {children}
      {viewer && (
        <ImageLightbox
          images={viewer.images}
          index={viewer.index}
          onNavigate={(index) => setViewer({ ...viewer, index })}
          onClose={() => setViewer(null)}
        />
      )}
    </LightboxContext.Provider>
  );
}

/** 用户附图沿用 data URL,查看器与本轮产生的图片一致。 */
export function UserImage({ url }: { url: string }) {
  const openViewer = useContext(LightboxContext);
  const image = { id: url, src: url, name: "用户图片", caption: "", width: 0, height: 0 };
  return (
    <button
      type="button"
      className="user-image-button"
      onClick={() => openViewer({ images: [image], index: 0 })}
      aria-label="放大查看用户图片"
    >
      <img className="user-image" src={url} alt="附图" />
    </button>
  );
}

/** 缩略图进入视口才加载,避免翻历史时同时下载几十张大图。用户上传的 data URL 原样显示。 */
function SessionImage({
  src, ref, onFailure, ...props
}: Omit<ComponentProps<"img">, "ref" | "src"> & {
  src: string;
  ref?: React.RefObject<HTMLImageElement | null>;
  onFailure: () => void;
}) {
  const localRef = useRef<HTMLImageElement>(null);
  const element = ref ?? localRef;
  const failure = useRef(onFailure);
  useEffect(() => { failure.current = onFailure; }, [onFailure]);
  const [objectUrl, setObjectUrl] = useState<string>();
  const sessionImage = src.startsWith("/api/sessions/");
  const lazy = props.loading === "lazy";

  useEffect(() => {
    if (!sessionImage || !element.current) return;
    const controller = new AbortController();
    let url: string | undefined;
    const load = async () => {
      try {
        const blob = await fetchSessionImage(src, controller.signal);
        if (controller.signal.aborted) return;
        url = URL.createObjectURL(blob);
        setObjectUrl(url);
      } catch {
        if (!controller.signal.aborted) failure.current();
      }
    };
    let observer: IntersectionObserver | undefined;
    if (lazy && typeof IntersectionObserver !== "undefined") {
      observer = new IntersectionObserver(([entry]) => {
        if (!entry.isIntersecting || controller.signal.aborted) return;
        observer?.disconnect();
        void load();
      });
      observer.observe(element.current);
    } else {
      void load();
    }
    return () => {
      observer?.disconnect();
      controller.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [src, element, sessionImage, lazy]);

  return <img {...props} ref={element} src={sessionImage ? objectUrl : src} onError={onFailure} />;
}

export function ImageGallery({ images, skipped }: { images: TranscriptImage[]; skipped: number }) {
  const openViewer = useContext(LightboxContext);
  const [failed, setFailed] = useState<Set<string>>(new Set());
  if (images.length === 0 && skipped === 0) return null;
  return (
    <div className="image-gallery">
      {images.map((image, index) => {
        const title = image.caption || image.name;
        return (
          <figure className="image-item" key={image.id}>
            <button
              type="button"
              className="image-preview"
              aria-label={`放大查看 ${title}`}
              disabled={failed.has(image.id)}
              onClick={() => openViewer({ images, index })}
            >
              {failed.has(image.id) ? (
                <span>图片不可用</span>
              ) : (
                <SessionImage
                  src={image.src}
                  alt={title}
                  loading="lazy"
                  onFailure={() => setFailed((current) => new Set(current).add(image.id))}
                />
              )}
            </button>
            <figcaption title={title}>
              <span>{title}</span>
              <small>
                {image.width} × {image.height}
              </small>
            </figcaption>
          </figure>
        );
      })}
      {skipped > 0 && (
        <p className="image-skipped">还有 {skipped} 张图片超出数量或大小上限，未显示</p>
      )}
    </div>
  );
}

function ImageLightbox({
  images,
  index,
  onNavigate,
  onClose,
}: {
  images: TranscriptImage[];
  index: number;
  onNavigate: (index: number) => void;
  onClose: () => void;
}) {
  const image = images[index];
  const imageRef = useRef<HTMLImageElement>(null);
  const drag = useRef<{ x: number; y: number; left: number; top: number } | null>(null);
  const [zoom, setZoom] = useState(1);
  const [offset, setOffset] = useState({ x: 0, y: 0 });
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    setZoom(1);
    setOffset({ x: 0, y: 0 });
    setFailed(false);
    drag.current = null;
  }, [image.id]);

  // 缩回适应窗口后没有可拖的余量,保留旧偏移会让图片停在视口外。
  useEffect(() => {
    if (zoom <= 1) setOffset({ x: 0, y: 0 });
  }, [zoom]);

  const zoomBy = (step: number) =>
    setZoom((value) => Math.max(MIN_ZOOM, Math.min(Math.max(MAX_ZOOM, value), value + step)));

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      // ⌘+ / ⌘- / ⌘0 是浏览器自己的页面缩放
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      if (event.key === "ArrowLeft" && index > 0) onNavigate(index - 1);
      if (event.key === "ArrowRight" && index + 1 < images.length) onNavigate(index + 1);
      if (event.key === "+" || event.key === "=") zoomBy(0.25);
      if (event.key === "-") zoomBy(-0.25);
      if (event.key === "0") {
        setZoom(1);
        setOffset({ x: 0, y: 0 });
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [index, images.length, onNavigate]);

  const title = image.caption || image.name;
  const fit = () => {
    setZoom(1);
    setOffset({ x: 0, y: 0 });
  };
  const actualSize = () => {
    const element = imageRef.current;
    if (!element?.naturalWidth) return;
    // offsetWidth 不含 transform,正是「适应窗口」时的 CSS 宽度。
    if (element.offsetWidth > 0) setZoom(element.naturalWidth / element.offsetWidth);
    setOffset({ x: 0, y: 0 });
  };
  const startDrag = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (zoom <= 1 || failed) return;
    event.currentTarget.setPointerCapture(event.pointerId);
    drag.current = { x: event.clientX, y: event.clientY, left: offset.x, top: offset.y };
  };

  return (
    <Modal className="image-lightbox" label={`查看图片 ${title}`} onClose={onClose}>
      <header className="image-lightbox-header">
        <div className="image-lightbox-title">
          <strong title={title}>{title}</strong>
          <span>
            {image.width > 0 ? `${image.width} × ${image.height}` : "用户上传图片"}
            {images.length > 1 ? ` · ${index + 1} / ${images.length}` : ""}
          </span>
        </div>
        <button type="button" className="image-lightbox-close" aria-label="关闭图片" onClick={onClose}>×</button>
      </header>
      <div className="image-lightbox-toolbar" aria-label="图片查看工具">
        <button type="button" aria-label="缩小图片" disabled={zoom <= MIN_ZOOM} onClick={() => zoomBy(-0.25)}>−</button>
        <span className="image-lightbox-zoom" aria-live="polite">{Math.round(zoom * 100)}%</span>
        <button type="button" aria-label="放大图片" disabled={zoom >= MAX_ZOOM} onClick={() => zoomBy(0.25)}>＋</button>
        <button type="button" onClick={fit}>适应窗口</button>
        <button type="button" onClick={actualSize}>原始尺寸</button>
        <span className="image-lightbox-toolbar-spacer" />
        {images.length > 1 && (
          <>
            <button type="button" aria-label="上一张图片" disabled={index === 0} onClick={() => onNavigate(index - 1)}>‹ 上一张</button>
            <button type="button" aria-label="下一张图片" disabled={index + 1 >= images.length} onClick={() => onNavigate(index + 1)}>下一张 ›</button>
          </>
        )}
      </div>
      <div
        className={`image-lightbox-viewport${zoom > 1 ? " zoomed" : ""}`}
        onPointerDown={startDrag}
        onPointerMove={(event) => {
          if (!drag.current) return;
          setOffset({
            x: drag.current.left + event.clientX - drag.current.x,
            y: drag.current.top + event.clientY - drag.current.y,
          });
        }}
        onPointerUp={() => { drag.current = null; }}
        onPointerCancel={() => { drag.current = null; }}
      >
        {failed ? (
          <div className="image-lightbox-error" role="status">图片文件已不可用，请重新生成或检查会话产物。</div>
        ) : (
          <SessionImage
            key={image.src}
            ref={imageRef}
            src={image.src}
            alt={title}
            draggable={false}
            onFailure={() => setFailed(true)}
            style={{ transform: `translate(${offset.x}px, ${offset.y}px) scale(${zoom})` }}
          />
        )}
      </div>
      <footer className="image-lightbox-footer">＋ / − 缩放；放大后拖动查看，0 适应窗口，Esc 关闭</footer>
    </Modal>
  );
}
