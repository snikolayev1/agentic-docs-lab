# Report the API version in the health check

Deploy scripts poll `GET /health` to see when the API is up, but they cannot tell which build answered.

- `GET /health` now returns `version` next to `status`, for example `{"status": "ok", "version": "0.1.0"}`
- `version` is the same value as `info.version` in the OpenAPI document
- The endpoint stays public
- Tests and the OpenAPI document are updated
