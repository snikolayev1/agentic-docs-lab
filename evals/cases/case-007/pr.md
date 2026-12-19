# Name the ID in not-found errors

A 404 from a read now says which ID was not found, which helps when a script looks up many IDs.

- `GET /v1/assets/{asset_id}`: `No asset with ID ast-999` instead of `Asset not found`
- `GET /v1/findings/{finding_id}`: `No finding with ID fnd-999` instead of `Finding not found`
- `PATCH` errors do not change
- Tests and the OpenAPI document are updated
