# Authentication

Every endpoint under `/v1` requires a bearer token in the `Authorization` header. `GET /health` does not.

Authentication is simulated. The tokens are fixed strings that ship with the project and protect nothing.

## Tokens

| Token | Role |
|---|---|
| `lab-viewer-token` | Viewer |
| `lab-reader-token` | SecurityReader |
| `lab-admin-token` | SecurityAdmin |

What each role may do is listed in [Roles and permissions](reference/roles-and-permissions.md).

## Send a token

Put the token after the word `Bearer`:

```http
GET /v1/assets/ast-001
Authorization: Bearer lab-viewer-token
```

```http
HTTP/1.1 200 OK

{
  "id": "ast-001",
  "name": "billing-exports",
  "type": "storage_bucket",
  "region": "north-1"
}
```

## Missing or invalid token: 401

A request with no token, or with a token the API does not know, gets a 401. The `WWW-Authenticate` header names the scheme to use.

```http
GET /v1/assets/ast-001
```

```http
HTTP/1.1 401 Unauthorized
WWW-Authenticate: Bearer

{"detail": "Missing or invalid bearer token"}
```

There is one exception. If a request declares `Content-Type: application/json` and its body is not valid JSON, the API returns a 422 before it checks the token.

```http
PATCH /v1/findings/fnd-001
Content-Type: application/json

{not json
```

```http
HTTP/1.1 422 Unprocessable Content
```

## Valid token, wrong role: 403

A 403 means the API knows who you are and your role is not allowed to perform the operation. Retrying with the same token will not help. For an example, see [Update a finding](api/findings.md#update-a-finding).
