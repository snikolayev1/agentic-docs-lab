"""In-memory data store. Loaded from seed.json at startup; a restart undoes all changes."""

import json
from pathlib import Path

from skerry.models import Asset, Finding, FindingStatus, Severity

_seed = json.loads((Path(__file__).parent / "data" / "seed.json").read_text(encoding="utf-8"))

assets = {a["id"]: Asset(**a) for a in _seed["assets"]}
findings = {f["id"]: Finding(**f) for f in _seed["findings"]}


def list_findings(
    severity: Severity | None = None,
    status: FindingStatus | None = None,
    asset_id: str | None = None,
) -> list[Finding]:
    return [
        f
        for f in findings.values()
        if (severity is None or f.severity == severity)
        and (status is None or f.status == status)
        and (asset_id is None or f.asset_id == asset_id)
    ]
