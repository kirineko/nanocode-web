"""Agent Skills(agentskills.io 标准)加载器:把 skill 的「名字 + 描述」列进系统提示词。

一个 skill 就是一个目录,里面必须有 `SKILL.md`:YAML frontmatter(`name` + `description`)+
markdown 正文(这件事怎么干、踩过什么坑、配套脚本在哪)。

**渐进披露(progressive disclosure)**:system 提示词里只放 name 和 description,正文一个
字都不放 —— 正文动辄几千字,全塞进去等于每轮都为没用上的 skill 付 token。模型看到描述
觉得对得上,自己用 `read` 去读那个 SKILL.md(路径就写在条目下面),要读配套脚本就按
SKILL.md 所在目录拼相对路径再 read。所以装 50 个 skill 也只多几 KB 提示词。

扫描四个来源(顺序即优先级,后者覆盖前者,同名 skill 以优先级高的为准):

    ~/.agents/skills/            用户级,跨客户端约定
    ~/.graphcode/skills/         用户级,graphcode 原生
    <工作区>/.agents/skills/     项目级,跨客户端约定
    <工作区>/.graphcode/skills/  项目级,graphcode 原生

为什么同时认两种目录:`.agents/skills/` 是 Agent Skills 规范里的事实约定(规范只管
SKILL.md 里面长什么样,不管放哪),别的客户端装的 skill 放那儿我们自动就看得见;
`.graphcode/skills/` 是本项目自己的位置(跟 `~/.graphcode/AGENTS.md` 一个路子)。

容错(照规范给的宽松建议):name 不合规(不匹配目录名、超长、有非法字符)只告警仍然加载;
description 缺失或为空就跳过 —— 描述是触发 skill 的**唯一**依据,没有它模型永远用不上。
frontmatter 最流行的坏法是值里有冒号(`description: Use this skill when: ...`,YAML 会当
成嵌套映射报错),解析失败时给含冒号的值补引号再试一次。

缓存按 `(路径, mtime_ns, size)`:改完 SKILL.md 立刻生效,不用重启服务。一个 skill 都没有时
**一个字都不加** —— 这段属于 system 提示词前缀,多一个字都会让整个会话的 DeepSeek 前缀
缓存冷掉(跟 instructions.py 同一个纪律)。

另一条入口是**斜杠命令**:用户打 `/web-research 帮我调研 …`,`expand_command()` 把这份
SKILL.md 的正文展开进这一条消息(前端输入框里有 `/` 菜单,见 `api/routes_skills.py` 与
`frontend/src/utils/slashCommands.ts`)。这条路上正文照样只出现一次、只进这一条消息 ——
是用户明说要用的,就别再让模型多花一次 read 调用。
"""

from __future__ import annotations

import logging
import os
import re
import threading
from dataclasses import dataclass

import yaml

from graphcode import config
from graphcode.common.runtime import workspace
from graphcode.settings import (
    SKILL_BODY_MAX_CHARS,
    SKILL_DESCRIPTION_MAX,
    SKILL_FILE,
    SKILL_FILE_MAX_BYTES,
    SKILL_NAME_MAX,
    SKILLS_DIR,
    SKILLS_MAX_CHARS,
    SKILLS_NATIVE_ROOT,
    SKILLS_STANDARD_ROOT,
)

logger = logging.getLogger(__name__)

# 文件**开头**的 YAML frontmatter:`---` 包起来的一段。用 \A 而不是 ^:规范要求它就在
# 第一行(前面有正文的 SKILL.md 不符合规范,当没有 frontmatter 处理)。
_FRONTMATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)

# frontmatter 里的顶层 `key: value` 行。只在补救解析时用(见 _quote_colon_values)。
_TOP_LEVEL = re.compile(r"^([A-Za-z0-9_-]+:[ \t]+)(.+)$")

# 规范允许的 name:小写字母/数字/单个连字符(首尾不能是连字符,不能有 `--`)。
_SPEC_NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

# 消息开头的斜杠命令:`/name` + (可选)后面的正文。命令名不允许带空白,正文可以换行。
_COMMAND = re.compile(r"\A\s*/(\S+)(?:\s+(.*))?\Z", re.DOTALL)


@dataclass(frozen=True)
class Skill:
    """一个已发现的 skill。只有元数据 —— 正文留给模型自己 `read`。"""

    name: str
    description: str
    path: str
    # 可选 graphcode 扩展:声明此技能需要哪组可选工具;未声明保持旧行为。
    tools: tuple[str, ...] = ()
    source: str = ""  # 来源目录(同名覆盖时能看出来谁赢了)


# (路径, mtime_ns, size) → 解析结果(None = 这个文件不合格,同样缓存下来,免得每轮重读)
_CACHE: dict[tuple[str, int, int], Skill | None] = {}
_LOCK = threading.Lock()


# ---------------------------------------------------------------- 解析
def _quote_colon_values(frontmatter: str) -> object:
    """给顶层 `key: value` 里含冒号的值补引号再解析(YAML 解析失败后的补救)。

    跨客户端最常见的坏 frontmatter 是 `description: Use this skill when: the user ...`
    —— 值里的「冒号 + 空格」让 YAML 当成了嵌套映射。规范建议的 fallback 就是把这种
    值包成字符串。只处理顶层的单行 key: value,别的坏法照样失败(然后跳过这个 skill)。
    """
    lines: list[str] = []
    for line in frontmatter.splitlines():
        match = _TOP_LEVEL.match(line)
        if match is None:
            lines.append(line)
            continue
        key, value = match.group(1), match.group(2).strip()
        # 已经是引号 / 块标量(| >)/ 流式集合({ [)开头的,本来就是合法 YAML,别动
        if ": " in value and not value.startswith(('"', "'", "|", ">", "{", "[")):
            escaped = value.replace("\\", "\\\\").replace('"', '\\"')
            value = f'"{escaped}"'
        lines.append(key + value)
    try:
        return yaml.safe_load("\n".join(lines))
    except yaml.YAMLError:
        return None


def _parse_frontmatter(text: str) -> dict | None:
    """取出 SKILL.md 开头那段 YAML 并解析成 dict;不是 dict / 解析不了返回 None。"""
    match = _FRONTMATTER.match(text)
    if match is None:
        return None
    block = match.group(1)
    try:
        data: object = yaml.safe_load(block)
    except yaml.YAMLError:
        data = _quote_colon_values(block)
    return data if isinstance(data, dict) else None


def _one_line(text: str) -> str:
    """多行的 description 压成一行:列表项里换行会破坏缩进。"""
    return " ".join(text.split())


def _skill_from_text(text: str, path: str, directory_name: str, source: str) -> Skill | None:
    """把一份 SKILL.md 的文本解析成 Skill;缺 name/description 就返回 None。"""
    data = _parse_frontmatter(text)
    if data is None:
        logger.warning("跳过 %s:没有可解析的 YAML frontmatter", path)
        return None

    name = str(data.get("name") or "").strip()
    description = _one_line(str(data.get("description") or ""))
    if not name or not description:
        logger.warning("跳过 %s:frontmatter 缺必需的 name 或 description", path)
        return None

    if not _SPEC_NAME.match(name) or len(name) > SKILL_NAME_MAX:
        logger.warning("skill %s 的 name 不符合规范(只能小写字母/数字/连字符,<=%d)", path, SKILL_NAME_MAX)
    elif name != directory_name:
        logger.warning("skill %s 的 name '%s' 与目录名 '%s' 不一致", path, name, directory_name)

    if len(description) > SKILL_DESCRIPTION_MAX:
        logger.warning(
            "skill %s 的 description 有 %d 字符,超过规范的 %d,后面那截模型看不到",
            path,
            len(description),
            SKILL_DESCRIPTION_MAX,
        )
        description = description[:SKILL_DESCRIPTION_MAX]

    return Skill(
        name=name,
        description=description,
        path=path,
        tools=_declared_tools(data),
        source=source,
    )


def _declared_tools(metadata: dict) -> tuple[str, ...]:
    """读取可选 `tools` 列表;坏声明当作未声明,不能让整个 skill 失效。

    这是 graphcode 扩展,不要求标准 Agent Skills 都写。工具组是否有效由
    agent/tools/__init__.py 校验,skill 文件不能凭空注册或执行任意工具。
    """
    value = metadata.get("tools")
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return ()
    return tuple(dict.fromkeys(item.strip() for item in value if isinstance(item, str) and item.strip()))


def _load_one(path: str, directory_name: str, source: str) -> Skill | None:
    """读并解析一个 SKILL.md(按 mtime 缓存);读不了或不合格返回 None。"""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    if stat.st_size > SKILL_FILE_MAX_BYTES:
        logger.warning("跳过 %s:文件太大(%d 字节)", path, stat.st_size)
        return None
    key = (path, stat.st_mtime_ns, stat.st_size)
    with _LOCK:
        if key in _CACHE:
            return _CACHE[key]
    try:
        with open(path, encoding="utf-8", errors="replace") as file:
            text = file.read()
    except OSError:
        return None
    skill = _skill_from_text(text, path, directory_name, source)
    with _LOCK:
        # 同一个文件的新版本进来了就丢掉旧的(不然缓存会随编辑次数无限增长)
        for stale in [k for k in _CACHE if k[0] == path and k != key]:
            _CACHE.pop(stale, None)
        _CACHE[key] = skill
    return skill


# ---------------------------------------------------------------- 发现
def candidate_sources(workspace_dir: str | None = None) -> list[str]:
    """按优先级**从低到高**列出要扫描的 skills 目录(绝对路径)。

    用户级 < 项目级(项目里的更具体);同一级里标准目录 < graphcode 原生目录
    (原生意指「专门给这个客户端写的」,该它说话)。

    workspace_dir 默认取运行期的 ContextVar(`runtime.workspace()`);接口层问「这个工作区
    有什么 skill」时直接传路径 —— 请求线程里没有那个 ContextVar。
    """
    home = os.path.expanduser("~")
    project = workspace_dir or workspace()
    candidates = [
        os.path.join(home, SKILLS_STANDARD_ROOT, SKILLS_DIR),
        os.path.join(config.DATA_DIR, SKILLS_DIR),
        os.path.join(project, SKILLS_STANDARD_ROOT, SKILLS_DIR),
        os.path.join(project, SKILLS_NATIVE_ROOT, SKILLS_DIR),
    ]
    sources: list[str] = []
    seen: set[str] = set()
    for path in candidates:
        resolved = os.path.abspath(path)
        if resolved in seen:
            continue  # 工作区恰好是 ~ 时用户级和项目级会重合,去掉重复
        seen.add(resolved)
        sources.append(resolved)
    return sources


def _discover(source: str) -> list[Skill]:
    """扫描一个 skills 目录:每个含 SKILL.md 的子目录是一个 skill。

    目录本身直接放着 SKILL.md 时,把整个源目录当成一个 skill(Agent Skills 规范里
    也允许 skill 就是源目录本身);不认 README.md 这类散文件。
    """
    try:
        entries = sorted(os.scandir(source), key=lambda entry: entry.name)
    except OSError:
        return []  # 目录不存在(大多数情况)或读不了:当没有 skill

    found: list[Skill] = []
    direct = os.path.join(source, SKILL_FILE)
    if os.path.isfile(direct):
        skill = _load_one(direct, os.path.basename(source.rstrip(os.sep)), source)
        if skill is not None:
            found.append(skill)
    for entry in entries:
        if not entry.is_dir():
            continue
        skill_path = os.path.join(entry.path, SKILL_FILE)
        if not os.path.isfile(skill_path):
            continue
        skill = _load_one(skill_path, entry.name, source)
        if skill is not None:
            found.append(skill)
    return found


def load_skills(workspace_dir: str | None = None) -> list[Skill]:
    """扫描所有来源,返回去重后的 skill 列表(同名以优先级高的为准,按 name 排序)。

    按 name 排序是为了**输出稳定**:顺序一变,这段 system 提示词就变了,整个会话的
    DeepSeek 前缀缓存全冷掉。
    """
    by_name: dict[str, Skill] = {}
    for source in candidate_sources(workspace_dir):
        for skill in _discover(source):
            by_name[skill.name] = skill  # 来源按优先级从低到高扫,后来者覆盖
    return sorted(by_name.values(), key=lambda skill: skill.name)


def find_skill(name: str, workspace_dir: str | None = None) -> Skill | None:
    """按名字找 skill(找不到返回 None)。名字比较不分大小写、`_` 当 `-`。"""
    wanted = _normalize(name)
    for skill in load_skills(workspace_dir):
        if _normalize(skill.name) == wanted:
            return skill
    return None


def _normalize(name: str) -> str:
    """比较用:小写、下划线当连字符(用户敲 `/web_research` 也应该命中 `web-research`)。"""
    return name.strip().lower().replace("_", "-")


# ---------------------------------------------------------------- 斜杠命令
def skill_body(skill: Skill) -> str:
    """SKILL.md 去掉 YAML frontmatter 的正文;读不了返回空串。

    用户打 `/name` 时把这段展开进消息里 —— 他明说了要用这个 skill,就别再让模型多花
    一次 read 工具调用(渐进披露是「不确定要不要用」时的省法,不是缺了它不行)。
    """
    try:
        with open(skill.path, encoding="utf-8", errors="replace") as file:
            text = file.read()
    except OSError:
        return ""
    match = _FRONTMATTER.match(text)
    body = (text[match.end() :] if match else text).strip()
    if len(body) > SKILL_BODY_MAX_CHARS:
        omitted = len(body) - SKILL_BODY_MAX_CHARS
        body = (
            body[:SKILL_BODY_MAX_CHARS].rstrip()
            + f"\n\n... [SKILL.md truncated: {omitted} chars omitted, "
            f"read the rest at {skill.path}]"
        )
    return body


def split_command(text: str) -> tuple[str, str] | None:
    """把消息开头的 `/name 其余` 拆成 (name, 其余);不以 `/` 开头返回 None。"""
    match = _COMMAND.match(text)
    if match is None:
        return None
    return match.group(1), (match.group(2) or "").strip()


def expand_command(text: str, workspace_dir: str | None = None) -> tuple[str, Skill | None]:
    """把用户消息开头的 `/skill-name` 展开成「skill 正文 + 用户剩下的话」。

    返回 (给模型的内容, 命中的 skill 或 None);不是命令、或名字对不上任何 skill 时
    原样返回 —— `不认识的 /xxx` 不能当命令(`/usr/bin/python 报错了` 是条普通消息)。
    """
    parts = split_command(text)
    if parts is None:
        return text, None
    name, rest = parts
    skill = find_skill(name, workspace_dir)
    if skill is None:
        return text, None
    body = skill_body(skill)
    if not body:
        return text, None
    block = f'<skill name="{skill.name}" path="{skill.path}">\n{body}\n</skill>'
    return (f"{block}\n\n{rest}" if rest else block), skill


def strip_command(text: str, workspace_dir: str | None = None) -> str:
    """去掉开头的 `/skill-name`,留下用户真正想说的话(给会话标题用)。

    只有命令没有正文时返回 skill 名;不是命令(或名字对不上)就返回原文。
    """
    parts = split_command(text)
    if parts is None:
        return text
    name, rest = parts
    skill = find_skill(name, workspace_dir)
    if skill is None:
        return text
    return rest or skill.name


# ---------------------------------------------------------------- 渲染
def skills_prompt() -> str:
    """把找到的 skill 渲染成 system 提示词的一段;一个都没有就返回空串。

    只列 name + description + SKILL.md 路径,正文交给模型自己 read(渐进披露)。
    整段超过 SKILLS_MAX_CHARS 就截断并说明(别悄悄少一半)。
    """
    skills = load_skills()
    if not skills:
        return ""
    lines = [
        "## Skills",
        "",
        "Specialized capabilities you can load on demand. Only the name and description",
        "of each skill are listed here; the full instructions are in its `SKILL.md` —",
        "read that file with `read` before you use the skill.",
        "",
    ]
    for skill in skills:
        lines.append(f"- **{skill.name}**: {skill.description}")
        if skill.tools:
            lines.append(f"  -> Declared tool groups: {', '.join(skill.tools)}")
        lines.append(f"  -> Read `{skill.path}` for the full instructions")
    lines += [
        "",
        "How to use a skill:",
        "1. When the task matches a skill's description, `read` its `SKILL.md` first.",
        "2. Follow the instructions in it. Relative paths inside a skill are relative to",
        "   the directory holding its `SKILL.md` (helper scripts, reference docs).",
        "3. If the user's message starts with `/<name>`, its text is already in the message"
        " inside a",
        "   `<skill>` block — follow that directly, no need to read the file again.",
    ]
    text = "\n".join(lines)
    if len(text) > SKILLS_MAX_CHARS:
        suffix = (
            f"\n... [skills list truncated: {len(text)} chars total, "
            f"{len(text) - SKILLS_MAX_CHARS} omitted]"
        )
        text = text[: SKILLS_MAX_CHARS - len(suffix)].rstrip() + suffix
    return text
