# Findings

A finding is a security problem detected on one asset. You can list and read findings, and update their remediation status. Findings cannot be created or deleted through the API.

## The finding object

| Field | Type | Description |
|---|---|---|
| `id` | string | Identifier, such as `fnd-005` |
| `asset_id` | string | The [asset](assets.md) the finding was detected on |
| `title` | string | Short description of the problem |
| `severity` | string | `low`, `medium`, `high` or `critical` |
| `status` | string | `open`, `in_progress`, `resolved` or `suppressed` |

## List findings

`GET /v1/findings` returns findings as an array. There is no pagination.

**Access:** any authenticated caller.

All query parameters are optional. If you send more than one, a finding must match all of them.

| Parameter | Returns findings |
|---|---|
| `severity` | With this severity |
| `status` | With this status |
| `asset_id` | Detected on this asset |

```http
GET /v1/findings?asset_id=ast-008&status=in_progress
Authorization: Bearer lab-reader-token
```

```http
HTTP/1.1 200 OK

[
  {
    "id": "fnd-015",
    "asset_id": "ast-008",
    "title": "SSH is open to all addresses",
    "severity": "critical",
    "status": "in_progress"
  }
]
```

## Get a finding

`GET /v1/findings/{finding_id}` returns one finding, or a 404 if the ID does not exist.

**Access:** any authenticated caller.

```http
GET /v1/findings/fnd-005
Authorization: Bearer lab-reader-token
```

```http
HTTP/1.1 200 OK

{
  "id": "fnd-005",
  "asset_id": "ast-003",
  "title": "Encryption at rest is disabled",
  "severity": "high",
  "status": "open"
}
```

## Update a finding

`PATCH /v1/findings/{finding_id}` changes the remediation status of a finding and returns the updated finding. `status` is the only field you can send.

**Access:** `SecurityAdmin` only. See [Roles and permissions](../reference/roles-and-permissions.md#permissions-by-role).

```http
PATCH /v1/findings/fnd-005
Authorization: Bearer lab-admin-token
Content-Type: application/json

{"status": "in_progress"}
```

```http
HTTP/1.1 200 OK

{
  "id": "fnd-005",
  "asset_id": "ast-003",
  "title": "Encryption at rest is disabled",
  "severity": "high",
  "status": "in_progress"
}
```

A caller without the required role gets a 403, and the finding is not changed:

```http
PATCH /v1/findings/fnd-005
Authorization: Bearer lab-viewer-token
Content-Type: application/json

{"status": "resolved"}
```

```http
HTTP/1.1 403 Forbidden

{"detail": "Requires role: SecurityAdmin"}
```

An unknown ID returns a 404:

```http
PATCH /v1/findings/fnd-999
Authorization: Bearer lab-admin-token
Content-Type: application/json

{"status": "resolved"}
```

```http
HTTP/1.1 404 Not Found

{"detail": "Finding not found"}
```
