"""Run the HTTP examples in the docs against the real app.

An example is two consecutive ```http blocks: a request, then the response the
docs promise. The status code is always compared. Response headers and the JSON
body are compared if the docs show them.

Each page starts from the seed data. Examples on one page run in order, so an
update in one example is visible to the next.
"""

import json
import sys
from pathlib import Path

from markdown_docs import DOCS_DIR, ROOT, CodeBlock, label, pages, report, split

# Makes "import skerry" work when this file is run directly.
sys.path.insert(0, str(ROOT / "src"))

from fastapi.testclient import TestClient  # noqa: E402

from skerry import store  # noqa: E402
from skerry.main import app  # noqa: E402


def parse_message(text: str) -> tuple[str, dict[str, str], str]:
    """Split an HTTP message into (first line, headers, body)."""
    head, _, body = text.partition("\n\n")
    first, *header_lines = head.splitlines() or [""]
    headers = {}
    for line in header_lines:
        key, _, value = line.partition(":")
        headers[key.strip()] = value.strip()
    return first, headers, body.strip()


def check_example(client: TestClient, request: CodeBlock, response: CodeBlock) -> list[str]:
    request_line, request_headers, request_body = parse_message(request.text)
    status_line, expected_headers, expected_body = parse_message(response.text)
    method, path = request_line.split()

    actual = client.request(method, path, headers=request_headers, content=request_body or None)

    problems = []
    expected_status = int(status_line.split()[1])
    if actual.status_code != expected_status:
        problems.append(f"status: docs say {expected_status}, API returned {actual.status_code}")
    for key, value in expected_headers.items():
        if actual.headers.get(key) != value:
            problems.append(f"header {key}: docs say {value!r}, API returned {actual.headers.get(key)!r}")
    if expected_body and actual.json() != json.loads(expected_body):
        problems.append(
            "body differs\n"
            f"    docs say:     {json.dumps(json.loads(expected_body))}\n"
            f"    API returned: {json.dumps(actual.json())}"
        )
    return [f"{request_line}\n  {problem}" for problem in problems]


def check(docs_dir: Path) -> list[str]:
    errors = []
    client = TestClient(app)
    original = store.findings
    try:
        for page in pages(docs_dir):
            store.findings = {id_: f.model_copy() for id_, f in original.items()}
            _, blocks = split(page.read_text(encoding="utf-8"))
            request = None
            for block in blocks:
                is_http = block.language == "http"
                is_response = is_http and block.text.startswith("HTTP/")
                if request is not None:
                    where = f"{label(page, docs_dir)}:{request.line}"
                    if is_response:
                        found = check_example(client, request, block)
                        errors += [f"{where}: {problem}" for problem in found]
                        request = None
                        continue
                    errors.append(f"{where}: request has no response block after it")
                    request = None
                if is_response:
                    errors.append(f"{label(page, docs_dir)}:{block.line}: response has no request block before it")
                elif is_http:
                    request = block
            if request is not None:
                errors.append(f"{label(page, docs_dir)}:{request.line}: request has no response block after it")
    finally:
        store.findings = original
    return errors


if __name__ == "__main__":
    sys.exit(report("examples", check(DOCS_DIR)))
