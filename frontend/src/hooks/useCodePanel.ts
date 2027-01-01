/** 代码查看器的开合与最大化(开合记住选择,最大化不记)。 */

import { useState } from "react";
import { readFlag, saveFlag } from "../constants";

const OPEN_KEY = "graphcode.code.open";

export function useCodePanel() {
  const [open, setOpen] = useState(() => readFlag(OPEN_KEY, false));
  const [maximized, setMaximized] = useState(false);

  const set = (next: boolean) => {
    saveFlag(OPEN_KEY, next);
    setOpen(next);
    if (!next) setMaximized(false);
  };

  return {
    open,
    maximized,
    toggle: () => set(!open),
    close: () => set(false),
    toggleMaximize: () => setMaximized((value) => !value),
  };
}
