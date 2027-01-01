"""显式把一张本地图片展示给用户;模型只拿到文字回执,不读取图片字节。"""

from langchain.tools import tool

from graphcode.common.paths import target_path
from graphcode.common.runtime import image_capture, is_cancelled
from graphcode.settings import CANCELLED_TOOL_RESULT


def display_image(path: str, caption: str = "") -> str:
    capture = image_capture()
    if capture is None:
        return f"当前界面无法显示图片(终端模式),文件在 {target_path(path)}"
    try:
        image = capture.show(target_path(path), caption)
    except (OSError, ValueError) as err:
        return f"error: show_image failed: {err}"
    if image is None:
        return f"这张图片本轮已经显示过: {path}"
    return f"已在对话中显示图片 {image['name']}"


@tool
def show_image(path: str, caption: str = "") -> str:
    """向用户展示一张本地 PNG / JPEG / GIF / WebP 图片。你看不到图片内容。

    本轮命令新生成或改过的图片会自动展示,不用为它们调用本工具。只在需要展示已有的旧图、
    自动收集没发现的图,或要附加说明时调用。

    Args:
        path: 图片路径,相对于当前工作区或绝对路径
        caption: 可选的简短说明,如「首页 · 移动端」
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    return display_image(path, caption)
