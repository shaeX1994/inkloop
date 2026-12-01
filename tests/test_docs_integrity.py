"""文档完整性：经验库与决策记录的格式约定写成测试，而不是靠记忆。"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BRAIN = ROOT / "brain"


def test_brain_index_links_resolve() -> None:
    index = (BRAIN / "index.md").read_text(encoding="utf-8")
    assert "[[" not in index, "用 Markdown 相对链接，GitHub 不渲染 [[wikilink]]"
    for target in re.findall(r"\]\(([^)#]+\.md)\)", index):
        assert (BRAIN / target).is_file(), f"索引链接指向不存在的文件：{target}"


def test_every_learning_is_indexed() -> None:
    index = (BRAIN / "index.md").read_text(encoding="utf-8")
    for path in (BRAIN / "review-learnings").glob("*.md"):
        assert f"review-learnings/{path.name}" in index, f"{path.name} 没有加入 brain/index.md"


def test_learning_files_have_required_sections() -> None:
    for path in (BRAIN / "review-learnings").glob("*.md"):
        text = path.read_text(encoding="utf-8")
        assert "**来源**" in text, f"{path.name} 缺少来源"


def test_every_decision_records_alternatives() -> None:
    text = (ROOT / "docs" / "decisions.md").read_text(encoding="utf-8")
    entries = re.split(r"(?m)^## ", text)[1:]
    assert entries, "decisions.md 里没有决策条目"
    for entry in entries:
        title = entry.splitlines()[0]
        assert "- 原因" in entry, f"{title} 缺少原因"
        assert "- 放弃" in entry, f"{title} 缺少放弃的方案（没有备选也要写明）"
