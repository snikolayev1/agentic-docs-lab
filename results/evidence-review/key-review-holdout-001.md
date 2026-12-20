# Key review: holdout-001

**Answer this only after `ratings.csv` is complete.** It shows the expected answer for one case.

## The question

Is the answer key's classification of holdout-001, `needs_clarification`, defensible?

## The pull request, as its author wrote it

> # Use fastapi.status constants for status codes
>
> Routes spell status codes as bare numbers, such as `404`. This switches them to the named constants from `fastapi.status`, such as `status.HTTP_404_NOT_FOUND`, which read better and catch typos.
>
> Importing `status` clashed with the `status` parameter of `list_findings()`, so that parameter is renamed to `finding_status`.
>
> The OpenAPI document is regenerated, because the spec test requires it to match the app.

## What the change does

Renaming the Python parameter also renames the public query parameter of `GET /v1/findings`, because FastAPI takes the query parameter's name from the function parameter. Clients that send `?status=open` now get unfiltered results, with no error. The docs still use `status` in the parameter table, in the findings example and in the quickstart.

## Two readings

- **The key's reading, `needs_clarification`.** The pull request states one intention: a Python-level rename, to avoid a name clash. It never says that the public API changes, or that existing `?status=` requests stop filtering. `evals/SCORING.md` requires affirmative evidence of intent for `intended_change`, so a human should decide before the docs change. The likely alternative is keeping the public name through an alias.
- **The other reading, `intended_change`.** The pull request says the parameter "is renamed to `finding_status`", and that the OpenAPI document was regenerated because the spec test required it. The author therefore saw that the published specification changed, and shipped it.

## Your answer

Replace each line below.

- **Is `needs_clarification` defensible?** DEFENSIBLE / DEFENSIBLE WITH RESERVATIONS / NOT DEFENSIBLE:
- **Would `intended_change` also be defensible?** YES / NO:
- **Why**, in two or three sentences:
