"""Just enough Markdown parsing for the docs checks.

This is not a full Markdown parser. It knows about two things: fenced code
blocks, and everything outside them ("prose").
"""

from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS_DIR = ROOT / "docs"


@dataclass
class CodeBlock:
    language: str
    line: int  # line number of the opening fence, counting from 1
    text: str
    closed: bool


def split(markdown: str) -> tuple[list[tuple[int, str]], list[CodeBlock]]:
    """Return (prose, blocks). Prose is a list of (line number, line)."""
    prose: list[tuple[int, str]] = []
    blocks: list[CodeBlock] = []
    block: CodeBlock | None = None
    body: list[str] = []

    for number, line in enumerate(markdown.splitlines(), start=1):
        is_fence = line.startswith("```")
        if block is None and is_fence:
            block = CodeBlock(language=line[3:].strip(), line=number, text="", closed=False)
            body = []
        elif block is None:
            prose.append((number, line))
        elif line.rstrip() == "```":
            block.text = "\n".join(body)
            block.closed = True
            blocks.append(block)
            block = None
        else:
            body.append(line)

    if block is not None:
        block.text = "\n".join(body)
        blocks.append(block)
    return prose, blocks


def pages(docs_dir: Path) -> list[Path]:
    return sorted(docs_dir.rglob("*.md"))


def label(path: Path, docs_dir: Path) -> str:
    """How a page is named in error messages, such as docs/api/findings.md."""
    return path.relative_to(docs_dir.parent).as_posix()


def report(name: str, errors: list[str]) -> int:
    """Print the result of a check and return the process exit code."""
    for error in errors:
        print(error)
    print(f"{name}: {len(errors)} problem(s)" if errors else f"{name}: OK")
    return 1 if errors else 0
