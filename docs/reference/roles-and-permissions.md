# Roles and permissions

The API has three roles. A token has exactly one role. To find the token for each role, see [Authentication](../authentication.md#tokens).

## Permissions by role

| Operation | Viewer | SecurityReader | SecurityAdmin |
|---|---|---|---|
| List and read assets | Yes | Yes | Yes |
| List and read findings | Yes | Yes | Yes |
| Update the status of a finding | No | No | Yes |

`GET /health` is public and needs no role.

## When a role is not allowed

The API returns a 403 and names the role the operation requires. It checks the role before it looks up the resource, so a caller who is not allowed to update findings gets the same 403 for an ID that exists and an ID that does not.
