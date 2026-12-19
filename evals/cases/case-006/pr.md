# Add a findings summary endpoint

Dashboards fetch every finding just to count them. This adds one call that returns the counts.

- New: `GET /v1/summary` returns the number of findings at each severity, as `low`, `medium`, `high` and `critical`
- Any authenticated caller can use it, as with listing findings
- Existing endpoints do not change
- Tests and the OpenAPI document are updated
