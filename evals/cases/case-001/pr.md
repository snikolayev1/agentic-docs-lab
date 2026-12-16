# Restrict findings to security roles

Findings describe weaknesses that may not be fixed yet, so they should not be visible to every account that can sign in.

- `GET /v1/findings` and `GET /v1/findings/{finding_id}` now require `SecurityReader` or `SecurityAdmin`
- Access to assets does not change
- Tests and the OpenAPI document are updated
