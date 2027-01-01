/** 把文本写进剪贴板:先用 Clipboard API,失败就退回隐藏 textarea + execCommand。
 *
 *  (非 https、权限被拒、页面没焦点时 writeText 会抛,退回的这条路基本都能成。)
 *  从 SummaryPanel 里提出来:摘要面板、消息气泡、代码块都要复制,一处实现一处修。 */
export async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.top = "-1000px";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch {
      ok = false;
    }
    area.remove();
    return ok;
  }
}
