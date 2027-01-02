/** 图片预览:Monaco 只认文本,图片标签页由它盖在编辑器上面。 */

import { useEffect, useRef, useState } from "react";
import { fetchCodeImage } from "../../api";
import { baseName } from "./FileIcon";

export type ImageInfo = { width: number; height: number; bytes: number };

export function isImagePath(path: string): boolean {
  return /\.(png|jpe?g|gif|webp|svg)$/i.test(path);
}

// SVG 不能用 blob: 地址:它继承本应用的源,右键「在新标签页打开」时里面的脚本就能执行
const svgUrl = (text: string) => `data:image/svg+xml;charset=utf-8,${encodeURIComponent(text)}`;

type Props = {
  workspace: string;
  path: string;
  /** 变一次就重读一次磁盘(内容没变时服务端不回传) */
  revision: number;
  /** SVG 有未保存的修改时,预览编辑器里的内容而不是磁盘上的 */
  draft?: string;
  actualSize: boolean;
  onInfo: (info: ImageInfo | null) => void;
};

export function ImageView({ workspace, path, revision, draft, actualSize, onInfo }: Props) {
  const [image, setImage] = useState<{ url: string; bytes: number }>();
  const [error, setError] = useState("");
  const [broken, setBroken] = useState("");
  const refreshRef = useRef<(() => void) | null>(null);

  useEffect(() => {
    if (draft !== undefined) {
      setError("");
      setImage({ url: svgUrl(draft), bytes: new Blob([draft]).size });
      return;
    }
    const controller = new AbortController();
    let version = "";
    const load = async () => {
      const result = await fetchCodeImage(workspace, path, version, controller.signal);
      if (controller.signal.aborted) return;
      if (result.kind === "error") {
        version = "";
        setError(result.error);
        // 删掉的文件保留最后一眼,别的错误(超限、不是图片)旧图已经不代表磁盘内容
        if (!result.missing) {
          setImage(undefined);
          onInfo(null);
        }
        return;
      }
      setError("");
      if (result.kind === "same") return;
      const text = result.blob.type === "image/svg+xml" ? await result.blob.text() : null;
      if (controller.signal.aborted) return;
      version = result.version;
      const url = text === null ? URL.createObjectURL(result.blob) : svgUrl(text);
      setImage({ url, bytes: result.blob.size });
    };
    // 慢请求可能跨过多个刷新周期。保留进行中的下载,结束后最多补查一次最新版本。
    let loading = false;
    let pending = false;
    const refresh = async () => {
      if (loading) {
        pending = true;
        return;
      }
      loading = true;
      do {
        pending = false;
        try {
          await load();
        } catch (reason) {
          if (!controller.signal.aborted) setError(String(reason));
        }
      } while (pending && !controller.signal.aborted);
      loading = false;
    };
    refreshRef.current = refresh;
    return () => {
      refreshRef.current = null;
      controller.abort();
    };
  }, [workspace, path, draft, onInfo]);

  useEffect(() => {
    refreshRef.current?.();
  }, [workspace, path, draft, onInfo, revision]);

  useEffect(() => {
    if (!image?.url.startsWith("blob:")) return;
    return () => URL.revokeObjectURL(image.url);
  }, [image]);

  const usable = image && image.url !== broken;
  return (
    <div className="code-image">
      {error && usable && (
        <div className="code-banner" role="status">
          {error},下面是旧内容
        </div>
      )}
      <div
        className={`code-image-stage ${actualSize ? "actual" : "fit"} ${/\.svg$/i.test(path) ? "vector" : ""}`}
      >
        {usable ? (
          <img
            src={image.url}
            alt={baseName(path)}
            onLoad={(event) => {
              const { naturalWidth, naturalHeight } = event.currentTarget;
              onInfo({ width: naturalWidth, height: naturalHeight, bytes: image.bytes });
            }}
            onError={() => {
              setBroken(image.url);
              onInfo(null);
            }}
          />
        ) : (
          <p role="status">{error || (image ? "无法显示这张图片" : "载入中…")}</p>
        )}
      </div>
    </div>
  );
}
