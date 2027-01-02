/** 输入框的幽灵补全:打字停顿后向后端要一段续写,下一个动作(继续打字/发送/切会话)就作废。
 *
 *  几个刻意的取舍:
 *    - **防抖**:`SUGGEST_DEBOUNCE_MS` 内没再敲字才发请求 —— 一直在打字时一个请求都不发;
 *    - **草稿太短不补**(`SUGGEST_MIN_DRAFT`):一两个字猜不准,还白发一次请求;
 *    - **切走/发送/开始生成都作废**:请求发出去到回来这段时间里用户可能已经改了草稿
 *      (所以回来时拿 `slice.input === draft` 校验一遍,不是就丢掉);
 *    - **钉住会话**:`store.slice()` 在发请求那一刻取出,响应写回那个会话的桶,不会串台;
 *    - **Esc 关掉的草稿不再问**:同一个草稿被忽略后,只有用户继续改它才会重新请求。
 */

import { useEffect, useRef } from "react";
import { fetchSuggestion } from "../api";
import { SUGGEST_DEBOUNCE_MS, SUGGEST_MIN_DRAFT } from "../constants";
import { mentionAt } from "../utils/mentions";
import { commandQuery } from "../utils/slashCommands";
import type { MutableRefObject } from "react";
import type { ChatStore } from "./useChatStore";

export type Suggestions = {
  /** 接受补全(Tab / →):把灰字变成真正的输入 */
  accept: () => void;
  /** 忽略这次补全(Esc):这个草稿不再问 */
  dismiss: () => void;
};

export function useSuggestions(
  store: ChatStore,
  enabled: boolean,
  /** 输入法正在组合时的标志(组合中的拼音不该拿去问模型,见 Composer) */
  composingRef: MutableRefObject<boolean>,
): Suggestions {
  const timerRef = useRef<number | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const dismissedRef = useRef("");

  const draft = store.input;
  const sessionId = store.sessionId;
  // 用哪家模型补全(会话绑定的那家;草稿会话是空串,后端按它自己那套回落)
  const provider = store.provider;
  const busy = store.streaming || store.remoteRunning;

  useEffect(() => {
    const slice = store.slice(); // 钉住这个会话:响应回来时可能已经切到别的会话了
    // 草稿变了/切了会话/开始生成:上一次的补全立刻作废
    if (slice.suggestion) slice.setSuggestion("");
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    timerRef.current = null;
    abortRef.current?.abort();
    abortRef.current = null;

    if (!enabled || busy || !sessionId) return;
    // 正在打斜杠命令或 `@` 引用:输入框此时弹的是菜单,续写没有意义,还白发一次请求
    if (commandQuery(draft) !== null || mentionAt(draft, draft.length)) return;
    if (draft.trim().length < SUGGEST_MIN_DRAFT) return;
    if (draft === dismissedRef.current) return; // 这个草稿被 Esc 忽略过

    timerRef.current = window.setTimeout(() => {
      timerRef.current = null;
      if (composingRef.current) return; // 输入法组合中:等组合结束(草稿会变)再问
      const abort = new AbortController();
      abortRef.current = abort;
      fetchSuggestion(sessionId, draft, provider, abort.signal)
        .then((text) => {
          if (abort.signal.aborted || !text) return;
          // 这期间用户又打了字 / 切走 / 发送了:这份补全已经过时
          if (slice.sessionId !== sessionId || slice.input !== draft) return;
          if (slice.streaming || slice.remoteRunning) return;
          slice.setSuggestion(text);
        })
        .catch(() => {}); // 失败就当没有补全
    }, SUGGEST_DEBOUNCE_MS);

    return () => {
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
      timerRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [enabled, draft, sessionId, provider, busy]);

  const accept = () => {
    const slice = store.slice();
    if (!slice.suggestion) return;
    const next = slice.input + slice.suggestion;
    // 接受之后先别再弹:把「这个草稿」记成忽略过的,等用户继续打字再问
    dismissedRef.current = next;
    slice.setSuggestion("");
    slice.setInput(next);
  };

  const dismiss = () => {
    const slice = store.slice();
    dismissedRef.current = slice.input;
    slice.setSuggestion("");
  };

  return { accept, dismiss };
}
