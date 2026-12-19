"""文档健康检查：无 git 冲突标记，引用的源码/测试路径与测试名必须存在。"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC_FILES = [
    ROOT / "AGENTS.md",
    ROOT / "CLAUDE.md",
    ROOT / "README.md",
    *sorted((ROOT / "docs").glob("*.md")),
]

_CONFLICT_RE = re.compile(r"^(<<<<<<<|=======|>>>>>>>)", re.MULTILINE)
_PATH_REF_RE = re.compile(r"`((?:src/yafip|tests)/[A-Za-z0-9_./-]+)`")
_TEST_TOKEN_RE = re.compile(r"\btest_[a-z0-9_]+\b")
_TEST_DEF_RE = re.compile(r"^def\s+(test_[a-z0-9_]+)\s*\(", re.MULTILINE)


def _known_test_refs() -> set[str]:
    known: set[str] = set()
    for path in (ROOT / "tests").glob("test_*.py"):
        known.add(path.stem)
        known.update(_TEST_DEF_RE.findall(path.read_text(encoding="utf-8")))
    return known


def test_docs_have_no_conflict_markers():
    offenders = []
    for path in DOC_FILES:
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _CONFLICT_RE.match(line):
                offenders.append(f"{path.relative_to(ROOT)}:{lineno}: {line}")
    assert not offenders, "文档含未解决冲突标记：\n" + "\n".join(offenders)


def test_docs_referenced_paths_exist():
    missing = []
    for path in DOC_FILES:
        text = path.read_text(encoding="utf-8")
        for ref in _PATH_REF_RE.findall(text):
            if not (ROOT / ref.rstrip("/")).exists():
                missing.append(f"{path.relative_to(ROOT)} -> {ref}")
    assert not missing, "文档引用了不存在的路径：\n" + "\n".join(missing)


def test_docs_test_references_exist():
    known = _known_test_refs()
    missing = []
    for path in DOC_FILES:
        text = path.read_text(encoding="utf-8")
        for token in sorted(set(_TEST_TOKEN_RE.findall(text))):
            if token not in known:
                missing.append(f"{path.relative_to(ROOT)} -> {token}")
    assert not missing, "文档引用了不存在的测试：\n" + "\n".join(missing)
