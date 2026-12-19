# Use fastapi.status constants for status codes

Routes spell status codes as bare numbers, such as `404`. This switches them to the named constants from `fastapi.status`, such as `status.HTTP_404_NOT_FOUND`, which read better and catch typos.

Importing `status` clashed with the `status` parameter of `list_findings()`, so that parameter is renamed to `finding_status`.

The OpenAPI document is regenerated, because the spec test requires it to match the app.
