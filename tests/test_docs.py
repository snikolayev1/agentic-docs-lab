"""Runs the docs checks, and checks the checkers.

A checker with a bug that finds nothing looks exactly like clean docs, so each
one is also run against a small page that is wrong on purpose.
"""

import check_doc_examples
import check_doc_lint
import check_links
import pytest
from markdown_docs import DOCS_DIR


@pytest.mark.parametrize(
    "checker",
    [check_links, check_doc_lint, check_doc_examples],
    ids=["links", "lint", "examples"],
)
def test_docs(checker):
    errors = checker.check(DOCS_DIR)
    if errors:
        pytest.fail("\n".join(errors), pytrace=False)


def example(request: str, response: str) -> str:
    return f"# Page\n\n```http\n{request}\n```\n\n```http\n{response}\n```\n"


@pytest.mark.parametrize(
    ("checker", "page", "expected_error"),
    [
        (check_links, "[x](missing.md)", "file that does not exist"),
        (check_links, "# Page\n\n[x](#nowhere)", "heading that does not exist"),
        (check_doc_lint, "No heading here", "expected exactly one H1, found 0"),
        (check_doc_lint, "# Page\n\n### Too deep", "jumps from H1 to H3"),
        (check_doc_lint, "# Page\n\n```\ncode\n```", "has no language"),
        (check_doc_lint, "# Page\n\n```text\ncode", "never closed"),
        (
            check_doc_examples,
            example("GET /health", "HTTP/1.1 404 Not Found"),
            "docs say 404, API returned 200",
        ),
        (
            check_doc_examples,
            example("GET /health", 'HTTP/1.1 200 OK\n\n{"status": "fine"}'),
            "body differs",
        ),
        (
            check_doc_examples,
            example("GET /v1/assets", "HTTP/1.1 401 Unauthorized\nWWW-Authenticate: Basic"),
            "header WWW-Authenticate",
        ),
        (check_doc_examples, "```http\nGET /health\n```", "request has no response"),
        (check_doc_examples, "```http\nHTTP/1.1 200 OK\n```", "response has no request"),
    ],
    ids=[
        "link-missing-file",
        "link-missing-heading",
        "lint-no-h1",
        "lint-skipped-level",
        "lint-no-language",
        "lint-unclosed-block",
        "example-wrong-status",
        "example-wrong-body",
        "example-wrong-header",
        "example-no-response",
        "example-no-request",
    ],
)
def test_checker_catches(tmp_path, checker, page, expected_error):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "page.md").write_text(page, encoding="utf-8")

    errors = checker.check(docs)

    assert len(errors) == 1
    assert expected_error in errors[0]
