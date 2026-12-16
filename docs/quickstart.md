# Quickstart

Run the API locally and list the critical findings that are still open. The commands are for Windows PowerShell.

## Before you begin

From the project root, install the dependencies into the project's virtual environment:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
```

## 1. Start the API

```powershell
.\.venv\Scripts\python.exe -m uvicorn skerry.main:app --app-dir src
```

The API listens on `http://127.0.0.1:8000`. Leave it running and open a second terminal for the next steps.

## 2. Check that it is running

The health check needs no token.

```http
GET /health
```

```http
HTTP/1.1 200 OK

{"status": "ok"}
```

To send it yourself:

```powershell
curl.exe http://127.0.0.1:8000/health
```

## 3. List critical open findings

Reading findings needs a token. Use the Viewer token, the least privileged of the three [built-in tokens](authentication.md#tokens).

```http
GET /v1/findings?severity=critical&status=open
Authorization: Bearer lab-viewer-token
```

```http
HTTP/1.1 200 OK

[
  {
    "id": "fnd-001",
    "asset_id": "ast-001",
    "title": "Bucket allows public read access",
    "severity": "critical",
    "status": "open"
  },
  {
    "id": "fnd-009",
    "asset_id": "ast-005",
    "title": "Function role grants wildcard permissions",
    "severity": "critical",
    "status": "open"
  }
]
```

To send it yourself:

```powershell
curl.exe -H "Authorization: Bearer lab-viewer-token" "http://127.0.0.1:8000/v1/findings?severity=critical&status=open"
```

## Next steps

- See every operation on findings in the [Findings reference](api/findings.md).
- Try requests in the browser at `http://127.0.0.1:8000/docs`.
