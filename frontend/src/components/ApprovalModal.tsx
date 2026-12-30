/** 人工审批弹窗:bash / write / edit / delete / job_start 必须批准后才能执行。
 *
 *  弹窗内容完全由「工具名 + args」决定,所以有两个坑要挡住:
 *   1. 以前只写了 bash / write / edit 三个分支,`job_start` 掉进 edit 的分支,
 *      渲染出一个空路径 + 空 diff —— 一整块空白弹窗(它每次都是空的);
 *   2. args 的键名不一定对得上工具签名:实测本库 1244 次 bash 调用里有 549 次
 *      (44%)传的是 `command` 而不是 `cmd`,只按 "cmd" 取值就又是空白。
 *  现在:主参数找不到会退回同义键名,再找不到就明说「参数对不上,批准后这次调用会报错」,
 *  未知工具一律把 args 原样列出来(宁可难看,也不能让用户对着空白弹窗点批准)。
 *
 *  另外 `rule === "path"` 表示这次是**路径级守卫**拦下来的(目标在工作区之外,与会话开关
 *  无关),弹窗顶部要写清楚原因 + 外面的那个绝对路径 —— 否则用户不知道为什么突然弹窗。
 */

import { FALLBACK_TOOL_ICON, TOOL_ICONS } from "../constants";
import type { ApprovalRequest } from "../types";

/** 每个工具真正需要的参数(与 graphcode/agent/tools 里的函数签名一致) */
const REQUIRED_ARGS: Record<string, string[]> = {
  bash: ["cmd"],
  write: ["path", "content"],
  edit: ["path", "old_text", "new_text"],
  delete: ["path"],
  job_start: ["cmd"],
};

/** 同一个参数的常见别名(模型写错键名时也尽量把内容认出来) */
const ARG_ALIASES: Record<string, string[]> = {
  cmd: ["command", "script"],
  path: ["file_path", "file", "filename"],
  content: ["text", "contents"],
  old_text: ["old_str", "old"],
  new_text: ["new_str", "new"],
};

/** 长文本只保留头尾，避免把整份文件塞进弹窗 */
function preview(text: string, limit = 4000): string {
  if (text.length <= limit) return text;
  const head = text.slice(0, limit / 2);
  const tail = text.slice(-limit / 2);
  return `${head}\n… [已省略 ${text.length - limit} 字符] …\n${tail}`;
}

function asText(value: unknown): string {
  if (value === undefined || value === null) return "";
  return typeof value === "string" ? value : String(value);
}

/** 按参数名取值:先取标准名,取不到再试别名;都没有返回空串 */
function argText(args: Record<string, unknown>, key: string): string {
  for (const name of [key, ...(ARG_ALIASES[key] ?? [])]) {
    if (name in args) return asText(args[name]);
  }
  return "";
}

/** 这个工具要求的参数里,有哪些在 args 里找不到(键名对不上或压根没有) */
function missingArgs(name: string, args: Record<string, unknown>): string[] {
  const required = REQUIRED_ARGS[name];
  if (!required) return [];
  return required.filter(
    (key) => !(key in args) && !(ARG_ALIASES[key] ?? []).some((alias) => alias in args),
  );
}

/** 一段待展示的参数值:空值也要说清楚是「空」,不能只留一片空白让人以为渲染坏了 */
function Value(props: { value: string; className?: string; prefix?: string }) {
  const { value, className, prefix = "" } = props;
  return (
    <pre className={className}>
      {prefix}
      {value ? preview(value) : "（空）"}
    </pre>
  );
}

/** 人工审批弹窗：bash / write / edit / delete / job_start 必须批准后才能执行 */
export function ApprovalModal({
  request,
  busy,
  onDecide,
}: {
  request: ApprovalRequest;
  busy: boolean;
  onDecide: (approved: boolean) => void;
}) {
  const args = request.args ?? {};
  const icon = TOOL_ICONS[request.name] ?? FALLBACK_TOOL_ICON;
  const path = argText(args, "path");
  const missing = missingArgs(request.name, args);
  const given = Object.keys(args);
  const outside = request.rule === "path";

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
          {outside && (
            <div className="approval-warning">
              目标在工作区之外（不受本次会话的工作目录约束）：
              <code>{request.target || path || "（未知路径）"}</code>
              <br />
              这条是路径级守卫,与会话的「人工审批」开关无关 —— 写工作区外的文件始终要你点头。
            </div>
          )}
          {missing.length > 0 && (
            <div className="approval-warning">
              这次调用的参数对不上工具要求:缺少 <code>{missing.join("、")}</code>
              {given.length > 0 && (
                <>
                  （模型给的是 <code>{given.join("、")}</code>）
                </>
              )}
              ，批准后工具会直接报错。
            </div>
          )}

          {request.name === "bash" ? (
            <Value className="approval-cmd" value={argText(args, "cmd")} />
          ) : request.name === "write" ? (
            <>
              <div className="approval-path">{path || "（未指定路径）"}</div>
              <Value className="approval-content" value={argText(args, "content")} />
            </>
          ) : request.name === "edit" ? (
            <>
              <div className="approval-path">{path || "（未指定路径）"}</div>
              <Value className="approval-old" value={argText(args, "old_text")} prefix="- " />
              <Value className="approval-new" value={argText(args, "new_text")} prefix="+ " />
              {args.replace_all === true && (
                <div className="approval-note">替换所有匹配项</div>
              )}
            </>
          ) : request.name === "delete" ? (
            <>
              <div className="approval-path">{path || "（未指定路径）"}</div>
              <div className="approval-note">
                删除后无法恢复（目录会连同里面的内容一起删除）
              </div>
            </>
          ) : (
            // job_start 以及以后新增的任何工具:参数原样列出来,不做「猜字段」的渲染
            <ArgList args={args} />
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

/** 未知工具的通用渲染:键 + 值一行一个(长值折叠头尾) */
function ArgList({ args }: { args: Record<string, unknown> }) {
  const entries = Object.entries(args);
  if (entries.length === 0) {
    return <div className="approval-empty">这次调用没有任何参数</div>;
  }
  return (
    <dl className="approval-args">
      {entries.map(([key, value]) => (
        <div className="approval-arg" key={key}>
          <dt>{key}</dt>
          <dd>
            {typeof value === "string" ? (
              <pre>{value ? preview(value) : "（空）"}</pre>
            ) : (
              <pre>{JSON.stringify(value, null, 2)}</pre>
            )}
          </dd>
        </div>
      ))}
    </dl>
  );
}
