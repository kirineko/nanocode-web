import type { ApprovalRequest } from "../types";

const TOOL_ICONS: Record<string, string> = {
  bash: "$",
  write: "✏️",
  edit: "✂️",
};

/** 长文本只保留头尾，避免把整份文件塞进弹窗 */
function preview(text: string, limit = 4000): string {
  if (text.length <= limit) return text;
  const head = text.slice(0, limit / 2);
  const tail = text.slice(-limit / 2);
  return `${head}\n… [已省略 ${text.length - limit} 字符] …\n${tail}`;
}

function argText(args: Record<string, unknown>, key: string): string {
  const value = args[key];
  return typeof value === "string" ? value : value === undefined ? "" : String(value);
}

/** 人工审批弹窗：bash / write / edit 必须批准后才能执行 */
export function ApprovalModal({
  request,
  busy,
  onDecide,
}: {
  request: ApprovalRequest;
  busy: boolean;
  onDecide: (approved: boolean) => void;
}) {
  const icon = TOOL_ICONS[request.name] ?? "⚙️";
  const path = argText(request.args, "path");

  return (
    <div className="approval-mask">
      <div className="approval-modal" role="dialog" aria-modal="true">
        <div className="approval-header">
          <span className="approval-icon">{icon}</span>
          <span className="approval-title">需要人工审批</span>
          <span className="approval-tool">{request.name}</span>
          <span className="approval-id" title={`tool_call_id: ${request.id}`}>
            {request.id}
          </span>
        </div>

        <div className="approval-body">
          {request.name === "bash" ? (
            <pre className="approval-cmd">{argText(request.args, "cmd")}</pre>
          ) : (
            <>
              <div className="approval-path">{path}</div>
              {request.name === "write" ? (
                <pre className="approval-content">
                  {preview(argText(request.args, "content"))}
                </pre>
              ) : (
                <>
                  <pre className="approval-old">
                    {"- "}
                    {preview(argText(request.args, "old_text"))}
                  </pre>
                  <pre className="approval-new">
                    {"+ "}
                    {preview(argText(request.args, "new_text"))}
                  </pre>
                  {request.args.replace_all === true && (
                    <div className="approval-note">替换所有匹配项</div>
                  )}
                </>
              )}
            </>
          )}
        </div>

        <div className="approval-footer">
          <span className="approval-hint">
            未批准前该工具不会执行（批准后仍可点「停止」中断）
          </span>
          <button
            className="approval-btn reject"
            onClick={() => onDecide(false)}
            disabled={busy}
          >
            拒绝
          </button>
          <button
            className="approval-btn approve"
            onClick={() => onDecide(true)}
            disabled={busy}
          >
            批准执行
          </button>
        </div>
      </div>
    </div>
  );
}
