"""Check a few structural rules in the docs.

- Every page has exactly one H1.
- Heading levels do not skip, such as an H2 followed by an H4.
- Every code block is closed and names its language.
"""

import re
import sys
from pathlib import Path

from markdown_docs import DOCS_DIR, label, pages, report, split

HEADING = re.compile(r"^(#{1,6})\s")


def check(docs_dir: Path) -> list[str]:
    errors = []
    for page in pages(docs_dir):
        name = label(page, docs_dir)
        prose, blocks = split(page.read_text(encoding="utf-8"))

        h1_count = 0
        previous = 0
        for number, line in prose:
            match = HEADING.match(line)
            if not match:
                continue
            level = len(match[1])
            h1_count += level == 1
            if previous and level > previous + 1:
                errors.append(f"{name}:{number}: heading level jumps from H{previous} to H{level}")
            previous = level
        if h1_count != 1:
            errors.append(f"{name}:1: expected exactly one H1, found {h1_count}")

        for block in blocks:
            if not block.closed:
                errors.append(f"{name}:{block.line}: code block is never closed")
            if not block.language:
                errors.append(f"{name}:{block.line}: code block has no language")
    return errors


if __name__ == "__main__":
    sys.exit(report("lint", check(DOCS_DIR)))
