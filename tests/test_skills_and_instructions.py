"""AGENTS.md 注入(instructions)与 Agent Skills 加载/斜杠命令。"""

import os
from pathlib import Path

from graphcode.common import instructions, skills
from graphcode.settings import AGENTS_MAX_CHARS, SKILLS_MAX_CHARS


def write_skill(root: Path, name: str, description: str | None = "做点什么", *,
                body: str = "正文", extra: str = "") -> Path:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"name: {name}"]
    if description is not None:
        lines.append(f"description: {description}")
    if extra:
        lines.append(extra)
    lines += ["---", "", body]
    path = directory / "SKILL.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# ---------------------------------------------------------------- frontmatter 解析
def test_parse_frontmatter_handles_colon_in_value():
    # 最流行的坏法:description 的值里有冒号,YAML 会当成嵌套映射 —— 补引号再试一次
    text = "---\nname: web-research\ndescription: Use this skill when: 用户要查资料\n---\n\n正文\n"
    data = skills._parse_frontmatter(text)
    assert data is not None
    assert data["name"] == "web-research"
    assert "Use this skill when" in data["description"]


def test_parse_frontmatter_without_block_returns_none():
    assert skills._parse_frontmatter("no frontmatter here") is None


def test_skill_without_description_is_skipped(tmp_path):
    root = tmp_path / "skills"
    write_skill(root, "no-desc", description=None)
    assert skills._discover(str(root)) == []


def test_skill_description_multiline_collapsed(tmp_path):
    root = tmp_path / "skills"
    write_skill(root, "multi", description=None, extra="description: >-\n  line one\n  line two")
    found = skills._discover(str(root))
    assert len(found) == 1
    assert "\n" not in found[0].description
    assert found[0].description == "line one line two"


def test_declared_tools_parsed_and_deduped(tmp_path):
    root = tmp_path / "skills"
    write_skill(root, "with-tools", extra="tools: [web, jobs, web]")
    found = skills._discover(str(root))
    assert found[0].tools == ("web", "jobs")


def test_declared_tools_invalid_declaration_is_empty(tmp_path):
    root = tmp_path / "skills"
    write_skill(root, "bad-tools", extra="tools: 123")
    assert skills._discover(str(root))[0].tools == ()


# ---------------------------------------------------------------- 发现与优先级
def test_load_skills_scans_workspace_dirs(isolated):
    ws = isolated["workspace"]
    write_skill(ws / ".agents" / "skills", "alpha", "来自 .agents")
    write_skill(ws / ".graphcode" / "skills", "beta", "来自 .graphcode")
    found = skills.load_skills(str(ws))
    assert [s.name for s in found] == ["alpha", "beta"]
    assert Path(found[0].source).as_posix().endswith(".agents/skills")
    assert Path(found[1].source).as_posix().endswith(".graphcode/skills")


def test_same_name_project_overrides_user(isolated):
    home = isolated["home"]
    ws = isolated["workspace"]
    write_skill(home / ".agents" / "skills", "dup", "用户级")
    write_skill(ws / ".agents" / "skills", "dup", "项目级")
    found = skills.load_skills(str(ws))
    assert len(found) == 1
    assert found[0].description == "项目级"


def test_load_skills_returns_empty_when_nothing_installed(isolated):
    assert skills.load_skills(str(isolated["workspace"])) == []


def test_skill_directory_itself_as_source(tmp_path):
    # 规范允许 skill 就是源目录本身(源目录里直接放 SKILL.md)
    root = tmp_path / "solo"
    root.mkdir()
    (root / "SKILL.md").write_text("---\nname: solo\ndescription: 单独的 skill\n---\n\n正文\n", encoding="utf-8")
    found = skills._discover(str(root))
    assert [s.name for s in found] == ["solo"]


def test_find_skill_normalizes_name(isolated):
    ws = isolated["workspace"]
    write_skill(ws / ".agents" / "skills", "web-research", "查资料")
    assert skills.find_skill("Web_Research", str(ws)) is not None
    assert skills.find_skill("nope", str(ws)) is None


def test_candidate_sources_dedupes_when_workspace_is_home(isolated):
    home = str(isolated["home"])
    sources = skills.candidate_sources(home)
    assert len(sources) == len(set(sources))


# ---------------------------------------------------------------- 斜杠命令
def test_split_command_parses_name_and_rest():
    assert skills.split_command("/web-research 帮我查一下") == ("web-research", "帮我查一下")
    assert skills.split_command("/web-research") == ("web-research", "")
    assert skills.split_command("普通消息") is None
    # `/usr/bin/python 报错了` 也以 / 开头,但名字对不上任何 skill —— 由 expand_command 原样放行
    assert skills.split_command("/usr/bin/python 报错了") == ("usr/bin/python", "报错了")
    assert skills.expand_command("/usr/bin/python 报错了", None)[0] == "/usr/bin/python 报错了"


def test_expand_command_inlines_skill_body(isolated):
    ws = isolated["workspace"]
    write_skill(ws / ".agents" / "skills", "helper", "帮忙", body="## 步骤\n1. 先读代码")
    content, skill = skills.expand_command("/helper 修一下这个 bug", str(ws))
    assert skill is not None and skill.name == "helper"
    assert '<skill name="helper"' in content
    assert "## 步骤" in content
    assert content.endswith("修一下这个 bug")


def test_expand_command_without_body_returns_text(isolated):
    ws = isolated["workspace"]
    write_skill(ws / ".agents" / "skills", "emptybody", "空正文", body="   ")
    text = "/emptybody hi"
    content, skill = skills.expand_command(text, str(ws))
    assert content == text and skill is None


def test_expand_command_unknown_skill_leaves_text(isolated):
    text = "/nope 保留原样"
    assert skills.expand_command(text, str(isolated["workspace"])) == (text, None)


def test_strip_command_returns_rest_or_name(isolated):
    ws = isolated["workspace"]
    write_skill(ws / ".agents" / "skills", "helper", "帮忙")
    assert skills.strip_command("/helper 我要说的话", str(ws)) == "我要说的话"
    assert skills.strip_command("/helper", str(ws)) == "helper"
    assert skills.strip_command("普通消息", str(ws)) == "普通消息"


# ---------------------------------------------------------------- 提示词渲染
def test_skills_prompt_empty_without_skills(isolated):
    assert skills.skills_prompt() == ""


def test_skills_prompt_lists_name_description_and_path(isolated):
    ws = isolated["workspace"]
    path = write_skill(ws / ".agents" / "skills", "helper", "帮忙的")
    text = skills.skills_prompt()
    assert "## Skills" in text
    assert "- **helper**: 帮忙的" in text
    assert str(path) in text
    assert "正文" not in text  # 渐进披露:正文不进提示词


def test_skills_prompt_mentions_declared_tools(isolated):
    ws = isolated["workspace"]
    write_skill(ws / ".agents" / "skills", "webby", "查资料", extra="tools: [web]")
    assert "Declared tool groups: web" in skills.skills_prompt()


def test_skills_prompt_truncates_when_too_long(isolated):
    ws = isolated["workspace"]
    for i in range(60):
        write_skill(ws / ".agents" / "skills", f"skill-{i:02d}", "描述" * 100)
    text = skills.skills_prompt()
    assert len(text) <= SKILLS_MAX_CHARS + 200
    assert "truncated" in text


# ---------------------------------------------------------------- AGENTS.md
def test_strip_comments_keeps_code_fences_and_inline_code():
    text = (
        "说明 <!-- 这是给自己看的备注 -->\n"
        "行内 `<!-- 别动 -->` 保留\n"
        "```html\n"
        "<!-- 代码块里的保留 -->\n"
        "```\n"
        "末尾 <!-- 跨\n行注释 --> 结束\n"
    )
    out = instructions.strip_comments(text)
    assert "这是给自己看的备注" not in out
    assert "`<!-- 别动 -->`" in out
    assert "<!-- 代码块里的保留 -->" in out
    assert "末尾" in out and "结束" in out


def test_candidate_paths_global_before_project(isolated):
    paths = instructions.candidate_paths()
    assert paths[0] == str(Path(isolated["data"]) / "AGENTS.md")
    assert paths[1] == str(isolated["workspace"] / "AGENTS.md")


def test_load_instructions_empty_when_no_files(isolated):
    assert instructions.load_instructions() == ""


def test_load_instructions_reads_global_and_project(isolated):
    (isolated["data"] / "AGENTS.md").write_text("全局说明", encoding="utf-8")
    (isolated["workspace"] / "AGENTS.md").write_text("项目说明", encoding="utf-8")
    text = instructions.load_instructions()
    assert text.index("全局说明") < text.index("项目说明")
    assert "### " in text


def test_load_instructions_strips_comment_only_file(isolated):
    (isolated["workspace"] / "AGENTS.md").write_text("<!-- 只有备注 -->", encoding="utf-8")
    assert instructions.load_instructions() == ""


def test_load_instructions_clips_too_long(isolated):
    (isolated["workspace"] / "AGENTS.md").write_text("x" * (AGENTS_MAX_CHARS + 100), encoding="utf-8")
    text = instructions.load_instructions()
    assert "truncated" in text
    assert len(text) < AGENTS_MAX_CHARS + 200


def test_instructions_sees_same_size_updates(isolated):
    path = isolated["workspace"] / "AGENTS.md"
    path.write_text("第一版", encoding="utf-8")
    assert "第一版" in instructions.load_instructions()
    stat = path.stat()
    path.write_text("第二版", encoding="utf-8")
    # 强制复现 Windows 上两次快速写入拿到相同时间戳的情况。
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert "第二版" in instructions.load_instructions()
