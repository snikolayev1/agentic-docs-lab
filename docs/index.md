# Skerry Findings API

Skerry is a fictional API for tracking security findings on cloud assets. An **asset** is something you run, such as a database or a storage bucket. A **finding** is a security problem detected on one asset, such as disabled encryption.

This is a learning project. All data is synthetic, authentication is simulated, and the API is meant to run only on your own machine.

## Where to start

- [Quickstart](quickstart.md): run the API and make your first requests.
- [Authentication](authentication.md): send a token and understand a 401 or 403.
- [Roles and permissions](reference/roles-and-permissions.md): check what each role can do.

## API reference

- [Assets](api/assets.md): list and read assets.
- [Findings](api/findings.md): list and read findings, and update their remediation status.

The machine-readable contract is in [openapi.json](../openapi/openapi.json). It describes paths, schemas and status codes. It does not say which role an operation requires. For that, see [Roles and permissions](reference/roles-and-permissions.md).
