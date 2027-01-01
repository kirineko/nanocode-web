"""请求体模型(pydantic)与入参校验(含图片 data URL 的限制)。"""

from pydantic import BaseModel, Field

from graphcode.settings import MAX_TASK_SEGMENTS

# DeepSeek 的 deepseek-flash 支持 JPEG/PNG/GIF/WebP 的 data URL 内联
MAX_IMAGES = 6  # 一条消息最多带几张图
MAX_IMAGE_CHARS = 12_000_000  # 单张 data URL 的字符上限(约 9MB 原图)
IMAGE_PREFIXES = (
    "data:image/jpeg;base64,",
    "data:image/png;base64,",
    "data:image/gif;base64,",
    "data:image/webp;base64,",
)


def validate_images(images: list[str]) -> str | None:
    """校验图片 data URL;通过返回 None,否则返回错误说明。"""
    if len(images) > MAX_IMAGES:
        return f"一条消息最多带 {MAX_IMAGES} 张图片"
    for idx, url in enumerate(images, start=1):
        if not isinstance(url, str) or not url.startswith(IMAGE_PREFIXES):
            return f"第 {idx} 张图片格式不支持(只支持 JPEG/PNG/GIF/WebP 的 data URL)"
        if len(url) > MAX_IMAGE_CHARS:
            return f"第 {idx} 张图片太大(上限约 9MB)"
    return None


class ChatRequest(BaseModel):
    max_segments: int = Field(default=1, strict=True, ge=1, le=MAX_TASK_SEGMENTS)
    # 允许空文本:只发图片时 message 为空串
    message: str = Field(default="", max_length=20000)
    session_id: str = Field(default="", max_length=100)
    # 会话正在运行时的行为:"interrupt" = 插队(尽快停下当前执行、新消息接着跑);
    # "enqueue" = 排队(等当前这轮完整跑完再处理)。默认 enqueue,与 LangGraph
    # Platform 的 multitask_strategy 语义一致(那边还有 reject/rollback,本项目不做)
    mode: str = Field(default="enqueue", max_length=20)
    # 人工审批开关(可空):新会话第一条消息时一起带上,决定本会话是否弹审批
    approval_required: bool | None = None
    # 脚本模式开关(可空):同上
    code_mode: bool | None = None
    # 思考强度(可空):none/low/high/max,同样可在会话上单独切换
    reasoning_effort: str | None = None
    # 随消息一起发的图片:data URL 列表;数量/格式/大小由 validate_images 校验并返回
    # 可读的错误事件(不用 pydantic 的 max_length,那样会变成 422 JSON 而不是流式 error)
    images: list[str] = Field(default_factory=list)
    # 工作区目录(可空):空串 = 默认工作区,不给 = 沿用会话当前值
    workspace: str | None = None
    # 是否允许用模型给这个会话自动起标题(可空 = 用 settings.AUTO_TITLE 的默认值)
    auto_title: bool | None = None
    # 模型服务(可空):给了就以它为准(新会话绑它,老会话切到它);不给 = 沿用会话当前绑定的
    provider: str | None = None


class SuggestRequest(BaseModel):
    session_id: str = Field(default="", max_length=100)
    # 输入框里已经打出来的内容(前端按它请求续写)
    draft: str = Field(default="", max_length=4000)
    # 用哪家模型补全(可空:草稿会话还没建库,后端按它选 provider;不给 = 会话绑定的那家)
    provider: str | None = None


class SessionRequest(BaseModel):
    session_id: str = Field(default="", max_length=100)


class ResumeRequest(SessionRequest):
    # 普通停止恢复 = continue;预算暂停也用它续期,stop 则补齐未执行工具并结束。
    additional_segments: int | None = Field(default=None, strict=True, ge=1, le=MAX_TASK_SEGMENTS)
    action: str = Field(default="continue", pattern="^(continue|stop)$")


class QueuedMessageRequest(SessionRequest):
    # 用服务端生成的 id 撤销,不能用文本匹配:相同内容可以连续排多次。
    queued_id: str = Field(min_length=1, max_length=100)


class CompactRequest(BaseModel):
    session_id: str = Field(default="", max_length=100)
    focus: str = Field(default="", max_length=2000)  # 压缩重点提示(可空)


class ApproveRequest(BaseModel):
    session_id: str = Field(default="", max_length=100)
    decision: str = Field(default="reject", max_length=20)  # approve / reject
    tool_call_id: str = Field(default="", max_length=200)  # 可选:防止批错对象


class ApprovalModeRequest(BaseModel):
    session_id: str = Field(default="", max_length=100)
    enabled: bool = False  # True = 执行 bash/write/edit 前需要人工审批


class CodeModeRequest(BaseModel):
    session_id: str = Field(default="", max_length=100)
    enabled: bool = False  # True = 用 code_mode 脚本代替直接的文件与命令工具


class ReasoningEffortRequest(BaseModel):
    session_id: str = Field(default="", max_length=100)
    effort: str = Field(default="high", max_length=10)  # none / low / high / max


class WorkspaceRequest(BaseModel):
    session_id: str = Field(default="", max_length=100)
    workspace: str = Field(default="", max_length=4096)  # 空串 = 默认工作区


class JobStartRequest(BaseModel):
    session_id: str = Field(default="", max_length=100)
    cmd: str = Field(min_length=1, max_length=4000)
    name: str = Field(default="", max_length=100)


class ProviderRequest(BaseModel):
    """切换全局默认的模型服务(provider 名,如 deepseek / kimi);新会话照它建。"""

    provider: str = Field(min_length=1, max_length=40)


class AutoCompactRequest(BaseModel):
    """设置全局自动压缩阈值;具体档位由 config 校验,避免接受 45% 这类非 UI 值。"""

    percent: int = Field(ge=40, le=90)


class SessionProviderRequest(BaseModel):
    """切换某个会话绑定的模型服务(下一轮生效;不影响别的会话)。"""

    session_id: str = Field(default="", max_length=100)
    provider: str = Field(min_length=1, max_length=40)


class FallbackRequest(BaseModel):
    """显式配置临时故障备用服务;空 provider 只能与 enabled=False 一起用。"""

    provider: str = Field(default="", max_length=40)
    enabled: bool = False


class ProviderPatchRequest(BaseModel):
    """保存某个 provider 的字段:给的才改(api_key 空串 = 清除保存值)。

    context_window 是模型列表里带回来的上下文窗口(0 / 不传 = 按 provider 兜底);
    传了 model 却没传 context_window 时,后端会清掉旧的窗口值(换了模型,旧数字不作数)。
    """

    api_key: str | None = Field(default=None, max_length=400)
    base_url: str | None = Field(default=None, max_length=500)
    model: str | None = Field(default=None, max_length=200)
    context_window: int | None = Field(default=None, ge=0, le=100_000_000)


class SearchPatchRequest(BaseModel):
    """保存搜索设置:开不开(联网工具)+ 那套跟模型共用的 DeepSeek API Key。

    api_key 给了就先校验再存(写到同名模型服务上 —— DeepSeek 的 key 本质是一套);
    enabled 给了就存这个开关(None = 不动;模型/搜索哪边填了 key 默认就是开的)。
    """

    api_key: str | None = Field(default=None, max_length=400)
    enabled: bool | None = None
