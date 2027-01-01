/** 页面装配:侧栏 + 顶栏 + 消息区 + 输入区 + 各类弹窗/抽屉。
 *  状态与动作在 hooks/ 里,视图在 components/ 里,这里只负责连线。 */

import { useMemo, useRef, useState } from "react";
import { ApprovalModal } from "./components/ApprovalModal";
import { ChatArea } from "./components/ChatArea";
import { Composer } from "./components/Composer";
import { ConfigModal } from "./components/ConfigModal";
import { HeaderBar } from "./components/HeaderBar";
import { Sidebar } from "./components/Sidebar";
import { JobsDrawer } from "./components/JobsDrawer";
import { SessionTools } from "./components/SessionTools";
import { WorkspacePicker } from "./components/WorkspacePicker";
import { useAppShell } from "./hooks/useAppShell";
import { useAttachments } from "./hooks/useAttachments";
import { cancelQueued, useChatRun } from "./hooks/useChatRun";
import { useChatStore } from "./hooks/useChatStore";
import { useRunControl } from "./hooks/useRunControl";
import { useSessions } from "./hooks/useSessions";
import { useSuggestions } from "./hooks/useSuggestions";
import { useSlashCommands } from "./hooks/useSlashCommands";
import { hasOlderHistory } from "./constants";
import { groupByWorkspace } from "./utils/workspace";

export default function App() {
  const store = useChatStore();
  const shell = useAppShell(store);
  const attachments = useAttachments(store.setBanner);
  const sessions = useSessions(
    store,
    attachments.clearImages,
    shell.scrollToBottom,
    shell.prependTurns,
    shell.compactMode,
  );
  const send = useChatRun(store, attachments.images, attachments.setImages, shell.scrollToBottom);
  const control = useRunControl(store, shell.scrollToBottom);
  // 输入法正在组合(拼音)时的标志:Composer 里改它,补全请求据此跳过
  const composingRef = useRef(false);
  const suggest = useSuggestions(store, shell.suggestEnabled, composingRef);
  // 输入框的斜杠命令(技能)菜单:候选按当前工作区取(项目级 skill 随工作区变)
  const slash = useSlashCommands(store.input, store.setInput, shell.currentWorkspace);

  // 后台任务(服务)抽屉:开关 + 角标计数(总数/运行中)
  const [showJobs, setShowJobs] = useState(false);
  const [jobCounts, setJobCounts] = useState({ total: 0, running: 0 });

  // 这个会话用哪家模型服务:会话自己绑的 > 全局默认(新会话 / 还没选过的会话)
  const providerName = store.provider || shell.config?.provider || "";
  const providerView =
    shell.config?.providers.find((item) => item.name === providerName) ?? null;
  // 「缺少 API Key」看的是**这个会话**要用的那家,不是全局默认那家
  const missingKey = Boolean(providerView && !providerView.api_key_set);

  // 侧栏的会话按工作区归拢
  const groups = useMemo(
    () => groupByWorkspace(store.sessions, shell.currentWorkspace, shell.defaultWorkspace),
    [store.sessions, shell.currentWorkspace, shell.defaultWorkspace],
  );

  const toggleGroup = (path: string) =>
    store.setCollapsedGroups((cur) => ({ ...cur, [path]: !cur[path] }));

  return (
    <div className="app">
      <Sidebar
        groups={groups}
        sessionsCount={store.sessions.length}
        currentWorkspace={shell.currentWorkspace}
        sessionId={store.sessionId}
        streaming={store.streaming}
        remoteRunning={store.remoteRunning}
        // 后台会话等着人工审批时列表里要标出来(它自己不会跑到前台来)
        pendingApprovals={store.pendingApprovals()}
        // 删除按钮按会话判断:只有这个会话自己有流在跑时才不让删
        streamingIds={store.streamingSessions()}
        collapsedGroups={store.collapsedGroups}
        onToggleGroup={toggleGroup}
        onOpenWorkspace={() => sessions.setShowWorkspace(true)}
        onNewSession={() => void sessions.newSession()}
        hasDraft={store.hasUnsentDraft()}
        onOpenSession={(id) => void sessions.openSession(id)}
        onRemoveSession={(id) => void sessions.removeSession(id)}
        config={shell.config}
        onOpenConfig={() => shell.setShowConfig(true)}
        provider={providerView}
      />

      <div className="main">
        <HeaderBar
          missingKey={missingKey}
          providerLabel={providerView?.label ?? ""}
          onOpenConfig={() => shell.setShowConfig(true)}
          jobCounts={jobCounts}
          onToggleJobs={() => setShowJobs((v) => !v)}
          sessionId={store.sessionId}
          context={store.context}
          usage={store.usage}
          compactMode={shell.compactMode}
          onToggleCompactMode={() => shell.setCompactMode((value) => !value)}
        />

        <ChatArea
          turns={store.turns}
          queued={store.queued}
          cancellingQueued={store.cancellingQueued}
          onCancelQueued={(id) => void cancelQueued(store, id)}
          streaming={store.streaming}
          canResume={store.canResume}
          budgetLimit={store.budgetLimit}
          remoteRunning={store.remoteRunning}
          approvalPending={store.approval !== null}
          banner={store.banner}
          hasMore={hasOlderHistory(store.history)}
          loadingMore={sessions.loadingOlder}
          earlierTurns={store.history.earlier_turns ?? 0}
          compact={shell.compactMode}
          skillNames={slash.names}
          chatRef={shell.chatRef}
          onScroll={shell.onChatScroll}
          onResume={(action) => void control.resume(action)}
          onLoadMore={() => void sessions.loadOlder()}
        />

        <Composer
          input={store.input}
          setInput={(value) => store.setInput(value)}
          suggestion={store.suggestion}
          onAcceptSuggestion={suggest.accept}
          onDismissSuggestion={suggest.dismiss}
          composingRef={composingRef}
          images={attachments.images}
          streaming={store.streaming}
          stopping={store.stopping}
          remoteRunning={store.remoteRunning}
          fileInputRef={attachments.fileInputRef}
          onPaste={attachments.onPaste}
          onDrop={attachments.onDrop}
          onPickFiles={attachments.onPickFiles}
          onRemoveImage={attachments.removeImage}
          onSend={(mode) => void send(mode)}
          onStop={() => void control.stop()}
          slash={slash}
          tools={
            <SessionTools
              sessionId={store.sessionId}
              approvalRequired={store.approvalRequired}
              onToggleApproval={() => void sessions.toggleApproval()}
              approvalPending={store.approval !== null}
              reasoningEffort={store.reasoningEffort}
              onChangeReasoning={(next) => void sessions.changeReasoning(next)}
              providers={shell.config?.providers ?? []}
              provider={providerName}
              onChangeProvider={(next) => void sessions.changeProvider(next)}
              remoteRunning={store.remoteRunning}
              compacting={store.compacting}
              compaction={store.compaction}
              taskList={store.taskList}
              summary={store.summary}
              onCompact={() => void control.compact()}
              compactDisabled={store.streaming || store.remoteRunning}
            />
          }
        />
      </div>

      {store.approval && (
        <ApprovalModal
          request={store.approval}
          workspace={shell.currentWorkspace}
          busy={store.streaming}
          onDecide={(approved) => void control.decide(approved)}
        />
      )}

      {shell.showConfig && (
        <ConfigModal
          config={shell.config}
          onClose={() => shell.setShowConfig(false)}
          onChange={shell.setConfig}
          suggestEnabled={shell.suggestEnabled}
          onToggleSuggest={shell.setSuggestEnabled}
          autoTitleEnabled={shell.autoTitleEnabled}
          onToggleAutoTitle={shell.setAutoTitleEnabled}
        />
      )}

      {sessions.showWorkspace && (
        <WorkspacePicker
          current={shell.currentWorkspace}
          defaultPath={shell.defaultWorkspace}
          target={store.sessionId ? "session" : "new"}
          busy={store.streaming || store.remoteRunning}
          onPick={(path) => void sessions.pickWorkspace(path)}
          onClose={() => sessions.setShowWorkspace(false)}
        />
      )}

      <JobsDrawer
        open={showJobs}
        sessionId={store.sessionId}
        onCounts={setJobCounts}
        onClose={() => setShowJobs(false)}
      />
    </div>
  );
}
