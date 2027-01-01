/** 聊天页的状态容器:每个会话一份「状态桶」,动作 hook 通过它读写。
 *
 *  为什么按会话分桶(同屏多路流):一次可以有好几个会话同时在跑。切走时**不断开**流,
 *  事件继续写进它自己的桶里,切回来立刻是最新内容 —— 以前只有一份全局 state,切走只能
 *  掐断流、回来再靠 `/status` 轮询补齐(慢一步,还可能漏掉切换那一瞬间的 token)。
 *
 *  桶的两种取法:
 *    - `store.xxx`  —— 当前激活那个桶的值/方法(界面读它);
 *    - `store.slice(key)` / `store.slice()` —— 指定某个桶 / 当前激活桶的**固定句柄**。
 *      流式事件处理函数拿的是这个:不管用户怎么切,事件都写回它自己的会话。
 *
 *  状态放在 ref 里的普通对象上,改完 `force()` 触发重渲染 —— 桶的数量是动态的,没法用
 *  固定数量的 useState;流式 token 每秒几十次,走 reducer 也绕不出这个结构。
 */

import { useEffect, useReducer, useRef, useState } from "react";
import type { Dispatch, SetStateAction } from "react";
import { fetchSession, fetchSessions } from "../api";
import {
  EMPTY_HISTORY,
  NEW_SESSION_APPROVAL,
  NEW_SESSION_CODE_MODE,
  NEW_SESSION_EFFORT,
  readCollapsedGroups,
  saveCollapsedGroups,
} from "../constants";
import { markAwaitingTurns, mergeIncrement } from "../utils/turns";
import type {
  ApprovalRequest,
  BudgetLimit,
  CompactionInfo,
  ContextUsage,
  HistoryWindow,
  ReasoningEffort,
  SessionDetail,
  SessionMeta,
  SessionUsage,
  TaskList,
  TaskProgress,
  ToolResultUpdate,
  QueuedInput,
  Turn,
} from "../types";

/** 草稿会话(还没发过消息、后端还没给 id)的 key 前缀。
 *
 *  为什么要区分草稿 key 和真实 session_id:草稿一旦发出消息,后端会回一个真实 id
 *  (`meta` 事件),桶要搬过去(`rebind`)。如果所有草稿都用空串当 key,那「上一个草稿的
 *  流还没收到 meta 就点了新会话」会让两个桶撞在同一个 key 上。所以每次新会话发一个新的
 *  草稿 key;`sessionId` 对外仍然报空串(接口层靠它判断"新会话")。
 */
const DRAFT_PREFIX = "draft#";

/** 这个 key 是不是还没建库的草稿会话 */
export const isDraftKey = (key: string) => key.startsWith(DRAFT_PREFIX);

const isDraft = isDraftKey;

/** 只读的 ref(给消费方沿用 `xxxRef.current` 的老写法) */
export type ReadRef<T> = { readonly current: T };

/** 一个会话的状态桶 */
export type SessionState = {
  turns: Turn[];
  /** 已加载的历史窗口(seq 范围)+ 会话消息总数 */
  history: HistoryWindow;
  streaming: boolean;
  stopping: boolean;
  canResume: boolean;
  budgetLimit: BudgetLimit | null;
  taskProgress: TaskProgress | null;
  maxSegments: number;
  remoteRunning: boolean;
  approval: ApprovalRequest | null;
  banner: string | null;
  /** 上下文占用 / 本会话累计用量(缓存命中率) */
  context: ContextUsage | null;
  usage: SessionUsage | null;
  summary: string;
  compaction: CompactionInfo | null;
  taskList: TaskList;
  compacting: boolean;
  /** 输入框草稿:切走再切回来不会丢 */
  input: string;
  /** 输入框的幽灵补全(紧接在草稿后面显示的那段灰字);空串 = 没有 */
  suggestion: string;
  /** 运行中发出的、还在后端队列里的消息(界面画「排队中」占位气泡,消费后自动消失) */
  queued: QueuedInput[];
  cancellingQueued: Set<string>;
  // 会话级设置(后端 sessions 表里也是按会话存的,所以也进桶)
  approvalRequired: boolean;
  codeMode: boolean;
  reasoningEffort: ReasoningEffort;
  workspace: string;
  /** 会话绑定的模型服务名(空串 = 还没选过,界面按全局默认显示) */
  provider: string;
};

const emptyState = (): SessionState => ({
  turns: [],
  history: EMPTY_HISTORY,
  streaming: false,
  stopping: false,
  canResume: false,
  budgetLimit: null,
  taskProgress: null,
  maxSegments: 1,
  remoteRunning: false,
  approval: null,
  banner: null,
  context: null,
  usage: null,
  summary: "",
  compaction: null,
  taskList: { items: [], done: 0, total: 0 },
  compacting: false,
  input: "",
  suggestion: "",
  queued: [],
  cancellingQueued: new Set<string>(),
  approvalRequired: NEW_SESSION_APPROVAL,
  codeMode: NEW_SESSION_CODE_MODE,
  reasoningEffort: NEW_SESSION_EFFORT,
  workspace: "",
  provider: "",
});

/** 一个桶上的读写接口:读的是桶里的当前值,`setX` 直接写回这个桶 */
export type ChatSlice = {
  /** 这个桶现在挂的 key(真实 session_id 或草稿 key) */
  readonly id: string;
  /** 这个桶对应的会话 id(草稿是空串 —— 接口层靠它判断"新会话") */
  readonly sessionId: string;
  turns: Turn[];
  turnsRef: ReadRef<Turn[]>;
  history: HistoryWindow;
  historyRef: ReadRef<HistoryWindow>;
  setHistory: Dispatch<SetStateAction<HistoryWindow>>;
  streaming: boolean;
  setStreaming: Dispatch<SetStateAction<boolean>>;
  stopping: boolean;
  setStopping: Dispatch<SetStateAction<boolean>>;
  canResume: boolean;
  setCanResume: Dispatch<SetStateAction<boolean>>;
  budgetLimit: BudgetLimit | null;
  taskProgress: TaskProgress | null;
  maxSegments: number;
  setTaskProgress: Dispatch<SetStateAction<TaskProgress | null>>;
  setMaxSegments: Dispatch<SetStateAction<number>>;
  setBudgetLimit: Dispatch<SetStateAction<BudgetLimit | null>>;
  remoteRunning: boolean;
  setRemoteRunning: Dispatch<SetStateAction<boolean>>;
  approval: ApprovalRequest | null;
  setApproval: Dispatch<SetStateAction<ApprovalRequest | null>>;
  banner: string | null;
  setBanner: Dispatch<SetStateAction<string | null>>;
  context: ContextUsage | null;
  setContext: Dispatch<SetStateAction<ContextUsage | null>>;
  usage: SessionUsage | null;
  setUsage: Dispatch<SetStateAction<SessionUsage | null>>;
  summary: string;
  setSummary: Dispatch<SetStateAction<string>>;
  compaction: CompactionInfo | null;
  setCompaction: Dispatch<SetStateAction<CompactionInfo | null>>;
  taskList: TaskList;
  setTaskList: Dispatch<SetStateAction<TaskList>>;
  compacting: boolean;
  setCompacting: Dispatch<SetStateAction<boolean>>;
  input: string;
  setInput: Dispatch<SetStateAction<string>>;
  /** 输入框的幽灵补全(灰字,紧接在草稿后面) */
  suggestion: string;
  setSuggestion: Dispatch<SetStateAction<string>>;
  /** 运行中发出、还在后端队列里的消息(占位气泡;进入历史流水后自动清掉) */
  queued: QueuedInput[];
  setQueued: Dispatch<SetStateAction<QueuedInput[]>>;
  /** 等待消息撤销中:按 id 禁用按钮,不阻塞其他消息的撤销 */
  cancellingQueued: Set<string>;
  setCancellingQueued: Dispatch<SetStateAction<Set<string>>>;
  approvalRequired: boolean;
  setApprovalRequired: Dispatch<SetStateAction<boolean>>;
  codeMode: boolean;
  setCodeMode: Dispatch<SetStateAction<boolean>>;
  reasoningEffort: ReasoningEffort;
  setReasoning: Dispatch<SetStateAction<ReasoningEffort>>;
  workspace: string;
  setWorkspacePath: Dispatch<SetStateAction<string>>;
  provider: string;
  setProvider: Dispatch<SetStateAction<string>>;
  /** 这一轮流的中断句柄(切走不断流,所以它跟着桶走) */
  abortRef: { current: AbortController | null };
  /** 用后端返回的整页历史替换本桶的窗口 */
  applyTurns: (next: Turn[]) => void;
  /** 在窗口前面插入更早的回合(「加载更早的消息」) */
  prependTurns: (older: Turn[]) => void;
  /** 合并一轮增量(新回合 + 回填到已有卡片的工具结果);没有变化就不动 state */
  applyIncrement: (increment: { turns?: Turn[]; tool_results?: ToolResultUpdate[] }) => void;
  /** 把某个工具卡片标成待审批(同一次挂起重复调用不会触发重渲染) */
  markAwaiting: (toolCallId: string) => void;
  /** 用会话详情里的上下文/摘要/压缩记录/开关刷新本桶 */
  applyDetail: (detail: SessionDetail) => void;
  /** 轮询返回的状态里和上下文相关的那部分(不含历史与设置) */
  applyStatus: (status: {
    queued_messages: QueuedInput[];
    context: ContextUsage;
    summary: string;
    compaction: CompactionInfo | null;
    task_list: TaskList;
    usage?: SessionUsage;
    pending_budget_limit?: BudgetLimit | null;
    task_progress?: TaskProgress | null;
  }) => void;
  /** 流结束后用后端流水对齐本桶已加载的窗口(从窗口第一条开始取,不重传没加载的部分) */
  syncFromServer: () => Promise<void>;
  /** 草稿桶拿到真实 session_id 之后:把桶搬过去(调用方是流式事件里的 `meta`) */
  rebind: (newId: string) => void;
};

export type ChatStore = ChatSlice & {
  /** 真实会话 id(草稿/未建库时是空串 —— 接口层就靠它判断"新会话") */
  sessionId: string;
  sessionIdRef: ReadRef<string>;
  /** 当前激活桶的 key(草稿也是具体 key),切会话时用 */
  activeKey: string;
  /** 切到某个会话(真实 id 或草稿 key):只换激活的桶,不碰任何流 */
  setActive: (key: string) => void;
  /** 切到空草稿(优先复用没发出去的那个,打过的字不丢),返回它的 key。
   *  不传工作区 = 沿用当前会话的 */
  newDraft: (workspace?: string) => string;
  /** 当前没看着的草稿里是否有打了一半的字(「新会话」按钮上标出来) */
  hasUnsentDraft: () => boolean;
  /** 取一个桶的句柄:不传 key = 取当前激活那个(固定在调用这一刻) */
  slice: (key?: string) => ChatSlice;
  /** 有工具调用在等待人工审批的会话 id(后台会话卡住时侧栏要看得见) */
  pendingApprovals: () => string[];
  /** 本地正有一条流在跑的桶 key(真实会话 id 或草稿 key)。
   *  侧栏的删除按钮用它按会话判断,而不是拿当前激活会话的 streaming 一刀切。 */
  streamingSessions: () => string[];
  // 全局(不属于某个会话)
  collapsedGroups: Record<string, boolean>;
  setCollapsedGroups: Dispatch<SetStateAction<Record<string, boolean>>>;
  sessions: SessionMeta[];
  setSessions: Dispatch<SetStateAction<SessionMeta[]>>;
  refreshSessions: () => Promise<void>;
};

/** 建出聊天页的状态容器(组件顶层调用一次) */
export function useChatStore(): ChatStore {
  // 桶存在 ref 上、改完 force():桶数量是动态的,没法用固定数量的 useState
  const dataRef = useRef<Record<string, SessionState>>({});
  const abortsRef = useRef<Record<string, AbortController | null>>({});
  const draftSeqRef = useRef(0);
  const activeKeyRef = useRef(`${DRAFT_PREFIX}0`);
  const [, force] = useReducer((n: number) => n + 1, 0);

  const [sessions, setSessions] = useState<SessionMeta[]>([]);
  const [collapsedGroups, setCollapsedGroups] = useState(readCollapsedGroups);
  useEffect(() => saveCollapsedGroups(collapsedGroups), [collapsedGroups]);

  /** 读桶(没有就建一个空的) */
  const read = (key: string): SessionState => {
    const cur = dataRef.current[key];
    if (cur) return cur;
    const fresh = emptyState();
    dataRef.current[key] = fresh;
    return fresh;
  };

  const write = (key: string, patch: Partial<SessionState>) => {
    dataRef.current[key] = { ...read(key), ...patch };
    force();
  };

  /** 造一个字段 setter:`key` 用函数是因为草稿桶的 key 在 `rebind` 后会变 */
  const field =
    <K extends keyof SessionState>(key: () => string, name: K) =>
    (value: SetStateAction<SessionState[K]>) => {
      const k = key();
      const prev = read(k)[name];
      const next =
        typeof value === "function"
          ? (value as (cur: SessionState[K]) => SessionState[K])(prev)
          : value;
      write(k, { [name]: next } as Partial<SessionState>);
    };

  /** 造一个桶的句柄。`keyBox.key` 可变:`rebind` 之后同一个句柄改写新 key */
  const makeSlice = (keyBox: { key: string }): ChatSlice => {
    const k = () => keyBox.key;

    const applyTurns = (next: Turn[]) => write(k(), { turns: next });

    const slice: ChatSlice = {
      get id() {
        return k();
      },
      get sessionId() {
        const key = k();
        return isDraft(key) ? "" : key;
      },
      get turns() {
        return read(k()).turns;
      },
      get turnsRef() {
        return {
          get current() {
            return read(k()).turns;
          },
        };
      },
      get history() {
        return read(k()).history;
      },
      get historyRef() {
        return {
          get current() {
            return read(k()).history;
          },
        };
      },
      setHistory: field(k, "history"),
      get streaming() {
        return read(k()).streaming;
      },
      setStreaming: field(k, "streaming"),
      get stopping() {
        return read(k()).stopping;
      },
      setStopping: field(k, "stopping"),
      get canResume() {
        return read(k()).canResume;
      },
      setCanResume: field(k, "canResume"),
      get taskProgress() { return read(k()).taskProgress; },
      setTaskProgress: field(k, "taskProgress"),
      get maxSegments() { return read(k()).maxSegments; },
      setMaxSegments: field(k, "maxSegments"),
      get budgetLimit() {
        return read(k()).budgetLimit;
      },
      setBudgetLimit: field(k, "budgetLimit"),
      get remoteRunning() {
        return read(k()).remoteRunning;
      },
      setRemoteRunning: field(k, "remoteRunning"),
      get approval() {
        return read(k()).approval;
      },
      setApproval: field(k, "approval"),
      get banner() {
        return read(k()).banner;
      },
      setBanner: field(k, "banner"),
      get context() {
        return read(k()).context;
      },
      setContext: field(k, "context"),
      get usage() {
        return read(k()).usage;
      },
      setUsage: field(k, "usage"),
      get summary() {
        return read(k()).summary;
      },
      setSummary: field(k, "summary"),
      get compaction() {
        return read(k()).compaction;
      },
      setCompaction: field(k, "compaction"),
      get taskList() {
        return read(k()).taskList;
      },
      setTaskList: field(k, "taskList"),
      get compacting() {
        return read(k()).compacting;
      },
      setCompacting: field(k, "compacting"),
      get input() {
        return read(k()).input;
      },
      setInput: field(k, "input"),
      get suggestion() {
        return read(k()).suggestion;
      },
      setSuggestion: field(k, "suggestion"),
      get queued() {
        return read(k()).queued;
      },
      setQueued: field(k, "queued"),
      get cancellingQueued() {
        return read(k()).cancellingQueued;
      },
      setCancellingQueued: field(k, "cancellingQueued"),
      get approvalRequired() {
        return read(k()).approvalRequired;
      },
      setApprovalRequired: field(k, "approvalRequired"),
      get codeMode() {
        return read(k()).codeMode;
      },
      setCodeMode: field(k, "codeMode"),
      get reasoningEffort() {
        return read(k()).reasoningEffort;
      },
      setReasoning: field(k, "reasoningEffort"),
      get workspace() {
        return read(k()).workspace;
      },
      setWorkspacePath: field(k, "workspace"),
      get provider() {
        return read(k()).provider;
      },
      setProvider: field(k, "provider"),
      abortRef: {
        get current() {
          return abortsRef.current[k()] ?? null;
        },
        set current(value) {
          abortsRef.current[k()] = value;
        },
      },
      applyTurns,
      prependTurns: (older) => {
        if (older.length === 0) return;
        // 用桶里的最新值拼(不是渲染时闭包里的那份):流式 token 随时在改它
        applyTurns([...older, ...read(k()).turns]);
      },
      applyIncrement: (increment) => {
        const next = mergeIncrement(read(k()).turns, increment);
        if (next !== null) applyTurns(next);
      },
      markAwaiting: (toolCallId) => {
        const cur = read(k()).turns;
        const next = markAwaitingTurns(cur, toolCallId);
        if (next !== cur) applyTurns(next);
      },
      applyDetail: (detail) => {
        write(k(), {
          queued: detail.queued_messages,
          budgetLimit: detail.pending_budget_limit ?? null,
          taskProgress: detail.task_progress ?? null,
          context: detail.context ?? null,
          usage: detail.usage ?? null,
          summary: detail.summary ?? "",
          compaction: detail.compaction ?? null,
          taskList: detail.task_list ?? { items: [], done: 0, total: 0 },
          approvalRequired: Boolean(detail.approval_required),
          codeMode: Boolean(detail.code_mode),
          ...(detail.reasoning_effort ? { reasoningEffort: detail.reasoning_effort } : {}),
          ...(detail.provider ? { provider: detail.provider } : {}),
          // 只在后端没给这个字段(= undefined)时跳过,不能用真值判断:
          // 后端把会话的工作区回落到默认工作区,真值判断会把「空串」这种情况漏掉,
          // 本地就一直留着旧值
          ...(detail.workspace !== undefined ? { workspace: detail.workspace } : {}),
        });
      },
      applyStatus: (status) => {
        write(k(), {
          queued: status.queued_messages,
          budgetLimit: status.pending_budget_limit ?? null,
          taskProgress: status.task_progress ?? null,
          context: status.context ?? null,
          summary: status.summary ?? "",
          compaction: status.compaction ?? null,
          taskList: status.task_list ?? { items: [], done: 0, total: 0 },
          ...(status.usage ? { usage: status.usage } : {}),
        });
      },
      syncFromServer: async () => {
        const id = k();
        if (isDraft(id)) return; // 还没建库,没有可对齐的流水
        try {
          const firstSeq = read(id).history.first_seq;
          const detail = await fetchSession(id, firstSeq > 0 ? { fromSeq: firstSeq } : {});
          // 等接口的这段时间桶可能已经变了(rebind):别再写回去
          if (k() !== id) return;
          write(id, {
            turns: detail.turns,
            history: {
              ...read(id).history,
              total: detail.history.total,
              first_seq: detail.history.first_seq || read(id).history.first_seq,
              last_seq: detail.history.last_seq || read(id).history.last_seq,
            },
            canResume: detail.can_resume,
            approval: detail.pending_approval ?? null,
            remoteRunning: detail.status === "running",
          });
          slice.applyDetail(detail);
        } catch {
          // 会话可能已被删除或网络异常,保留当前界面内容
        }
      },
      rebind: (newId) => {
        const old = k();
        if (old === newId) return;
        const moved = dataRef.current[old];
        if (moved) {
          // 草稿桶的内容整体搬过去(正常是新会话,目标 key 上是空的);万一同一个 id
          // 上已经有东西,以搬过来的这一份为准 —— 它才是用户正在看的实时内容
          dataRef.current[newId] = { ...(dataRef.current[newId] ?? emptyState()), ...moved };
          delete dataRef.current[old];
        }
        if (old in abortsRef.current) {
          abortsRef.current[newId] = abortsRef.current[old];
          delete abortsRef.current[old];
        }
        keyBox.key = newId;
        // 用户此刻正看着这个草稿:激活的桶也跟到真实 id 上
        if (activeKeyRef.current === old) activeKeyRef.current = newId;
        force();
      },
    };
    return slice;
  };


  /** 当前激活桶的句柄:key 每次现取 activeKeyRef,所以它"跟着激活会话走" */
  const active = makeSlice({
    get key() {
      return activeKeyRef.current;
    },
    set key(_value: string) {
      // 激活桶的 key 只能由 setActive / newDraft / rebind 改
    },
  });

  const refreshSessions = async () => {
    await fetchSessions().then(setSessions).catch(() => {});
  };

  const setActive = (key: string) => {
    if (activeKeyRef.current === key) return;
    activeKeyRef.current = key;
    read(key);
    force();
  };

  /** 还没发过任何消息的草稿(发过但失败的有回合,不算) */
  const blankDrafts = () =>
    Object.entries(dataRef.current).filter(
      ([key, state]) => isDraft(key) && state.turns.length === 0 && !state.streaming,
    );

  const newDraft = (target?: string) => {
    // 新会话沿用当前工作区(在"工作区 A"里点新会话,新会话就在 A 里);
    // **模型服务不跟着走**:新会话用配置面板里设的「新会话默认」那家(provider 留空 =
    // 后端按全局默认解析,发完第一条消息后 meta 事件会把实际用的那家写回桶里)
    const workspace = target ?? read(activeKeyRef.current).workspace;
    let key = blankDrafts().pop()?.[0];
    if (!key) {
      draftSeqRef.current += 1;
      key = `${DRAFT_PREFIX}${draftSeqRef.current}`;
    }
    dataRef.current[key] = { ...(dataRef.current[key] ?? emptyState()), workspace };
    activeKeyRef.current = key;
    force();
    return key;
  };

  const hasUnsentDraft = () =>
    blankDrafts().some(
      ([key, state]) => key !== activeKeyRef.current && state.input.trim() !== "",
    );

  const slice = (key?: string): ChatSlice => makeSlice({ key: key ?? activeKeyRef.current });

  const pendingApprovals = () =>
    Object.entries(dataRef.current)
      .filter(([key, state]) => !isDraft(key) && state.approval !== null)
      .map(([key]) => key);

  const sessionIdOf = (key: string) => (isDraft(key) ? "" : key);

  const streamingSessions = () =>
    Object.entries(dataRef.current)
      .filter(([, state]) => state.streaming)
      .map(([key]) => key);

  // 值必须写成 getter:要是把 active 展开({...active})就把当前值冻住了
  return {
    get id() {
      return active.id;
    },
    get sessionId() {
      return active.sessionId;
    },
    get turns() {
      return active.turns;
    },
    get turnsRef() {
      return active.turnsRef;
    },
    get history() {
      return active.history;
    },
    get historyRef() {
      return active.historyRef;
    },
    get streaming() {
      return active.streaming;
    },
    get stopping() {
      return active.stopping;
    },
    get canResume() {
      return active.canResume;
    },
    get taskProgress() { return active.taskProgress; },
    setTaskProgress: active.setTaskProgress,
    get maxSegments() { return active.maxSegments; },
    setMaxSegments: active.setMaxSegments,
    get budgetLimit() {
      return active.budgetLimit;
    },
    get remoteRunning() {
      return active.remoteRunning;
    },
    get approval() {
      return active.approval;
    },
    get banner() {
      return active.banner;
    },
    get context() {
      return active.context;
    },
    get usage() {
      return active.usage;
    },
    get summary() {
      return active.summary;
    },
    get compaction() {
      return active.compaction;
    },
    get taskList() {
      return active.taskList;
    },
    get compacting() {
      return active.compacting;
    },
    get input() {
      return active.input;
    },
    get suggestion() {
      return active.suggestion;
    },
    get queued() {
      return active.queued;
    },
    get codeMode() {
      return active.codeMode;
    },
    setCodeMode: active.setCodeMode,
    get approvalRequired() {
      return active.approvalRequired;
    },
    get reasoningEffort() {
      return active.reasoningEffort;
    },
    get workspace() {
      return active.workspace;
    },
    get provider() {
      return active.provider;
    },
    // 方法本身就是闭包(每次读写都现取激活 key),直接转发即可
    setHistory: active.setHistory,
    setStreaming: active.setStreaming,
    setStopping: active.setStopping,
    setCanResume: active.setCanResume,
    setBudgetLimit: active.setBudgetLimit,
    setRemoteRunning: active.setRemoteRunning,
    setApproval: active.setApproval,
    setBanner: active.setBanner,
    setContext: active.setContext,
    setUsage: active.setUsage,
    setSummary: active.setSummary,
    setCompaction: active.setCompaction,
    setTaskList: active.setTaskList,
    setCompacting: active.setCompacting,
    setInput: active.setInput,
    setSuggestion: active.setSuggestion,
    setQueued: active.setQueued,
    setCancellingQueued: active.setCancellingQueued,
    cancellingQueued: active.cancellingQueued,
    setApprovalRequired: active.setApprovalRequired,
    setReasoning: active.setReasoning,
    setWorkspacePath: active.setWorkspacePath,
    setProvider: active.setProvider,
    abortRef: {
      get current() {
        return active.abortRef.current;
      },
      set current(value) {
        active.abortRef.current = value;
      },
    },
    applyTurns: active.applyTurns,
    prependTurns: active.prependTurns,
    applyIncrement: active.applyIncrement,
    markAwaiting: active.markAwaiting,
    applyDetail: active.applyDetail,
    applyStatus: active.applyStatus,
    syncFromServer: active.syncFromServer,
    rebind: active.rebind,
    sessionIdRef: {
      get current() {
        return sessionIdOf(activeKeyRef.current);
      },
    },
    get activeKey() {
      return activeKeyRef.current;
    },
    setActive,
    newDraft,
    hasUnsentDraft,
    slice,
    pendingApprovals,
    streamingSessions,
    collapsedGroups,
    setCollapsedGroups,
    sessions,
    setSessions,
    refreshSessions,
  };
}
