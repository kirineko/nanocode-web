import { useState } from "react";

/** 思考过程(deepseek-flash 在思考模式下输出的思维链),可折叠,默认折叠 */
export function ReasoningBlock({ text, live }: { text: string; live: boolean }) {
  // 默认折叠:不打扰正文阅读,想看再点开;点开/收起后以用户的选择为准
  const [open, setOpen] = useState(false);

  return (
    <details
      className="reasoning"
      open={open}
      onToggle={(e) => setOpen(e.currentTarget.open)}
    >
      <summary>
        思考过程
        {live ? (
          <span className="reasoning-live">思考中…</span>
        ) : (
          <span className="reasoning-size">{text.length} 字</span>
        )}
      </summary>
      <pre className="reasoning-body">{text}</pre>
    </details>
  );
}
