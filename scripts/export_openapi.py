"""Write the API's OpenAPI document to openapi/openapi.json.

FastAPI builds the document from the code. Committing a copy means that a
change to the API contract shows up as a diff a reviewer can read.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC_PATH = ROOT / "openapi" / "openapi.json"

# Makes "import skerry" work when this file is run directly.
sys.path.insert(0, str(ROOT / "src"))

from skerry.main import app  # noqa: E402


def render() -> str:
    """Return the OpenAPI document as the exact text we commit."""
    return json.dumps(app.openapi(), indent=2, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    SPEC_PATH.parent.mkdir(exist_ok=True)
    SPEC_PATH.write_text(render(), encoding="utf-8", newline="\n")
    print(f"Wrote {SPEC_PATH.relative_to(ROOT).as_posix()}")
