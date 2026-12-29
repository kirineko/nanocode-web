/** 待发送的图片附件:选择/粘贴/拖拽添加、前端压缩、移除。 */

import { useRef, useState } from "react";
import type { ClipboardEvent, DragEvent } from "react";
import { MAX_ATTACHMENTS } from "../constants";

/** 一张待发送的图片 */
export type PendingImage = {
  id: string;
  /** data URL */
  url: string;
  name: string;
};

// 前端先按这个上限压缩图片,避免把几十 MB 的原图塞进请求体和 checkpoint
const MAX_IMAGE_EDGE = 1600; // 最长边像素
const MAX_IMAGE_BYTES = 1_500_000; // 超过这个体积就重新编码

export type Attachments = {
  images: PendingImage[];
  setImages: (updater: (cur: PendingImage[]) => PendingImage[]) => void;
  clearImages: () => void;
  removeImage: (id: string) => void;
  onPaste: (e: ClipboardEvent<HTMLTextAreaElement>) => void;
  onDrop: (e: DragEvent<HTMLElement>) => void;
  /** 隐藏的 <input type="file"> 的 ref(点 📎 时触发它) */
  fileInputRef: { current: HTMLInputElement | null };
  onPickFiles: (fileList: FileList | null) => void;
};

export function useAttachments(setBanner: (text: string | null) => void): Attachments {
  const [images, setImages] = useState<PendingImage[]>([]);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  /** 把选中的图片文件加入待发送列表(前端先压缩,限制张数) */
  const addFiles = async (files: File[]) => {
    const room = MAX_ATTACHMENTS - images.length;
    if (room <= 0) {
      setBanner(`一条消息最多带 ${MAX_ATTACHMENTS} 张图片`);
      return;
    }
    const picked = files.slice(0, room);
    if (files.length > room) {
      setBanner(`一条消息最多带 ${MAX_ATTACHMENTS} 张图片,多余的已忽略`);
    }
    for (const file of picked) {
      try {
        const url = await prepareImage(file);
        setImages((cur) =>
          cur.length >= MAX_ATTACHMENTS
            ? cur
            : [...cur, { id: imageId(), url, name: file.name }],
        );
      } catch (err) {
        setBanner(`添加图片失败: ${(err as Error).message}`);
      }
    }
  };

  const removeImage = (id: string) => {
    setImages((cur) => cur.filter((image) => image.id !== id));
  };

  const addImageFiles = (files: File[]) => {
    if (files.length === 0) return;
    void addFiles(files);
  };

  /** 粘贴图片(Ctrl/Cmd+V)直接变成附件 */
  const onPaste = (e: ClipboardEvent<HTMLTextAreaElement>) => {
    const files = Array.from(e.clipboardData.files).filter((f) => f.type.startsWith("image/"));
    if (files.length === 0) return;
    e.preventDefault();
    addImageFiles(files);
  };

  /** 拖拽图片到输入区 */
  const onDrop = (e: DragEvent<HTMLElement>) => {
    const files = Array.from(e.dataTransfer.files).filter((f) => f.type.startsWith("image/"));
    if (files.length === 0) return;
    e.preventDefault();
    addImageFiles(files);
  };

  const onPickFiles = (fileList: FileList | null) => {
    addImageFiles(Array.from(fileList ?? []));
  };

  return {
    images,
    setImages,
    clearImages: () => setImages(() => []),
    removeImage,
    onPaste,
    onDrop,
    fileInputRef,
    onPickFiles,
  };
}

/** 给新加的附件生成一个本地 id */
function imageId(): string {
  return `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
}

/** 读文件为 data URL */
function readAsDataUrl(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(new Error("读取图片失败"));
    reader.readAsDataURL(file);
  });
}

/** 把图片压到最长边 MAX_IMAGE_EDGE、JPEG 质量 0.85(体积大或尺寸超限时才做) */
function compressImage(dataUrl: string): Promise<string> {
  return new Promise((resolve) => {
    const img = new Image();
    img.onload = () => {
      const scale = Math.min(1, MAX_IMAGE_EDGE / Math.max(img.width, img.height));
      const width = Math.max(1, Math.round(img.width * scale));
      const height = Math.max(1, Math.round(img.height * scale));
      const canvas = document.createElement("canvas");
      canvas.width = width;
      canvas.height = height;
      const ctx = canvas.getContext("2d");
      if (!ctx) {
        resolve(dataUrl);
        return;
      }
      // 透明 PNG 转 JPEG 会发黑,先铺一层白底
      ctx.fillStyle = "#fff";
      ctx.fillRect(0, 0, width, height);
      ctx.drawImage(img, 0, 0, width, height);
      resolve(canvas.toDataURL("image/jpeg", 0.85));
    };
    img.onerror = () => resolve(dataUrl);
    img.src = dataUrl;
  });
}

/** 把用户选的图片文件变成可以直接发给后端的 data URL */
async function prepareImage(file: File): Promise<string> {
  if (!file.type.startsWith("image/")) {
    throw new Error("只能添加图片文件");
  }
  const dataUrl = await readAsDataUrl(file);
  if (file.size <= MAX_IMAGE_BYTES) return dataUrl;
  return compressImage(dataUrl);
}
