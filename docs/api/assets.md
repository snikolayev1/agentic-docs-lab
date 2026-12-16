# Assets

An asset is a cloud resource that findings are reported against. Assets are read-only.

Any authenticated caller can list and read assets.

## The asset object

| Field | Type | Description |
|---|---|---|
| `id` | string | Identifier, such as `ast-003` |
| `name` | string | Name of the resource |
| `type` | string | Kind of resource, such as `database` |
| `region` | string | Region the resource runs in |

## List assets

`GET /v1/assets` returns all assets as an array. There is no pagination.

## Get an asset

`GET /v1/assets/{asset_id}` returns one asset.

```http
GET /v1/assets/ast-003
Authorization: Bearer lab-viewer-token
```

```http
HTTP/1.1 200 OK

{
  "id": "ast-003",
  "name": "orders-db",
  "type": "database",
  "region": "north-1"
}
```

An unknown ID returns a 404:

```http
GET /v1/assets/ast-999
Authorization: Bearer lab-viewer-token
```

```http
HTTP/1.1 404 Not Found

{"detail": "Asset not found"}
```
