"""Check that relative links in the docs point at files and headings that exist.

External links are skipped: checking them needs the network, and they can fail
for reasons that have nothing to do with our change.
"""

import re
import sys
from pathlib import Path

from markdown_docs import DOCS_DIR, label, pages, report, split

LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
INLINE_CODE = re.compile(r"`[^`]*`")
HEADING = re.compile(r"^#{1,6}\s+(.*)$")


def anchor_for(heading: str) -> str:
    """The anchor GitHub generates for a heading (simplified)."""
    text = re.sub(r"[^\w\- ]", "", heading.strip().lower())
    return text.replace(" ", "-")


def anchors_in(path: Path) -> set[str]:
    prose, _ = split(path.read_text(encoding="utf-8"))
    matches = (HEADING.match(line) for _, line in prose)
    return {anchor_for(match[1]) for match in matches if match}


def check(docs_dir: Path) -> list[str]:
    errors = []
    for page in pages(docs_dir):
        prose, _ = split(page.read_text(encoding="utf-8"))
        for number, line in prose:
            for link in LINK.findall(INLINE_CODE.sub("", line)):
                if link.startswith(("http://", "https://", "mailto:")):
                    continue
                file_part, _, anchor = link.partition("#")
                target = (page.parent / file_part).resolve() if file_part else page
                where = f"{label(page, docs_dir)}:{number}"
                if not target.is_file():
                    errors.append(f"{where}: link to a file that does not exist: {link}")
                elif anchor and target.suffix == ".md":
                    found = anchors_in(target)
                    if anchor not in found:
                        available = ", ".join(f"#{a}" for a in sorted(found))
                        errors.append(
                            f"{where}: link to a heading that does not exist: {link}\n"
                            f"    headings in {target.name}: {available}"
                        )
    return errors


if __name__ == "__main__":
    sys.exit(report("links", check(DOCS_DIR)))
