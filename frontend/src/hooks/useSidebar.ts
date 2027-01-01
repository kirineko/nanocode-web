/** 侧栏的开合:宽屏是可收起的固定栏(记住选择),窄屏是盖在对话上的抽屉(默认收起)。 */

import { useEffect, useState } from "react";
import { readFlag, saveFlag, SIDEBAR_HIDDEN_KEY } from "../constants";

// 样式只认 .app.narrow 这个 class,断点改这里一处即可。
// 720px 以下固定 260px 的侧栏会把对话区挤到 460px 以内(390px 手机上只剩 130px)
const NARROW_QUERY = "(max-width: 720px)";

export function useSidebar() {
  const [narrow, setNarrow] = useState(() => window.matchMedia(NARROW_QUERY).matches);
  const [hidden, setHidden] = useState(() => readFlag(SIDEBAR_HIDDEN_KEY, false));
  const [drawer, setDrawer] = useState(false);

  useEffect(() => {
    const query = window.matchMedia(NARROW_QUERY);
    const onChange = () => {
      setNarrow(query.matches);
      setDrawer(false);
    };
    query.addEventListener("change", onChange);
    return () => query.removeEventListener("change", onChange);
  }, []);

  const drawerOpen = narrow && drawer;

  useEffect(() => {
    if (!drawerOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !e.isComposing) setDrawer(false);
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      // 抽屉怎么关的都一样:焦点还留在里面就会掉到 body 上,还给开关。
      // 放在清理里是因为此时主区域已经解除 inert,focus() 才生效
      const active = document.activeElement;
      if (!active || active === document.body || active.closest(".sidebar")) {
        document.querySelector<HTMLButtonElement>(".sidebar-toggle")?.focus();
      }
    };
  }, [drawerOpen]);

  const toggle = () => {
    if (narrow) {
      setDrawer((open) => !open);
      return;
    }
    saveFlag(SIDEBAR_HIDDEN_KEY, !hidden);
    setHidden(!hidden);
  };

  return {
    narrow,
    open: narrow ? drawer : !hidden,
    drawerOpen,
    toggle,
    closeDrawer: () => setDrawer(false),
  };
}
