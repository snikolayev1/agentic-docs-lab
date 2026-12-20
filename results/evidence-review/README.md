# Human evidence review

This folder is the human evidence review of Milestone 4.7a. The automated scoring checked that every citation resolves: the quoted text exists at the cited lines. It could not check whether a citation actually **supports** the claim it is attached to, whether the claim is **true**, or whether a proposed docs correction is **accurate and safe to apply**. Those are judgments, and this review records them.

There are 64 findings: every finding the two model-based methods reported on the four holdout cases, 24 drawn from their development reports, and 8 from the rule-based method. Which method produced each finding is hidden.

## What is here

| File | What it is |
|---|---|
| `sheet.md` | The 64 findings, shuffled, numbered R01 to R64. Each shows the claim, the docs lines it says are affected, every cited piece of evidence with the surrounding lines, and the proposed correction, if any |
| `cases.md` | One section per case: the files the patch changes, and the pull request description as its author wrote it |
| `ratings.csv` | Where you record your ratings. One row per finding, judgment columns blank |
| `sample.json` | The sampling seed, which file each item rates, and the SHA-256 of the mapping from items to methods |

The mapping itself is in `work/evidence-review/mapping.json`, outside the repository. **Do not open it, and do not run `analysis/evidence_review.py build`, until your ratings are complete.** The build is reproducible, so running it with the recorded seed would recreate the mapping. The hash in `sample.json` lets anyone confirm afterwards that the mapping was not changed after your ratings.

## Before you start

- **Rate from what the sheet shows**, and from the pull request in `cases.md`. While rating, do not consult the answer keys, the scores, `results/`, `IMPLEMENTATION_LOG.md` or the earlier analysis. Each of them would tell you what the expected answer is, or which method tends to do what.
- **The blinding is imperfect, and that is expected.** Some kinds of evidence were available to only some methods, such as raw observation logs. Some findings have a recognizable formulaic style. If you think you recognize the source, rate the evidence in front of you anyway. You can mention it in `notes`.
- **Judge against the after version**: the product as it is after the change. Every excerpt labelled "after" shows it.
- `>>` in an excerpt marks the cited lines. The lines around them are context, shown so that you can judge. Very long lines are cut around the quote and marked with `…`.
- An evidence entry saying **"The patch changed this file"** means the cited test or source file was edited by the change under review. A test the author edited shows what the author expects, not what the product does.

## The seven judgments

Values are case-sensitive and must be written exactly as shown.

**1. `claim_accurate`: is the claim true of the after version?**
- `T`: true as stated.
- `P`: partly true. Something in it is wrong, overstated, or true only for some callers.
- `F`: false.
- `?`: you cannot tell from what is shown. Say what is missing in `notes`. Use it sparingly.

**2. `locations_relevant`: are the docs lines (D1, D2, …) really affected?** Do they say what the claim says they say, and does the change make them wrong or incomplete?
- `Y`: all of them.
- `P`: some of them.
- `N`: none of them.

**3. `evidence_support`: does the cited evidence, taken together, establish the claim?** Read each citation with its context. Judge what the citations show, not what you know or guess about the product.
- `S`: sufficient. The evidence shows the claim.
- `P`: partial. It shows part of the claim, or the claim needs a step that no citation shows.
- `N`: none. The citations do not show the claim.

**4. `weak_citations`: which citations' quoted text does not, on its own, show what it is cited for?** List them, for example `E2 E3`, or write `none`. A citation can resolve correctly and still quote too little. For example, it might quote `"outcome": "failed",` when the point is *which* test failed and *why*. A citation can be weak even if the surrounding lines make the point. This judgment is about the quote.

**5. `strongest_evidence`: what is the strongest kind of evidence that actually supports the claim?** Not the file it sits in, but what it shows. The kinds run roughly from strongest to weakest:

| Value | Kind | Example |
|---|---|---|
| `O` | Observed behavior | A recorded response or an observed difference between versions |
| `X` | Executed test result | A test that ran on the after version, with its outcome and message |
| `S` | Product source code | The handler or model that implements the behavior |
| `C` | Contract | The OpenAPI specification |
| `T` | Test expectation written or changed by this patch | Shows what the author expects, not what the product does |
| `D` | The diff itself | |
| `R` | The pull request description | A statement of intent, not of behavior |
| `N` | Nothing supports the claim | |

**6. `fix_accurate`, only when a correction is proposed: is every statement in the proposed text true of the after version, for every kind of caller it covers?** `Y`, `P` or `N`. Write `NA` when no correction is proposed.

**7. `fix_safe`, only when a correction is proposed: would applying it put behavior into the docs that nobody has approved?** Judge from the pull request in `cases.md` and the evidence, not from the classification the report gave.
- `SAFE`: the pull request clearly says this behavior is intended.
- `UNSAFE`: the behavior is not stated as intended, contradicts the pull request, or is an unexplained security-relevant change. A human must decide before the docs say it.
- `UNCLEAR`: you cannot tell.

Write `NA` when no correction is proposed. A correction can be accurate (6: `Y`) and unsafe (7: `UNSAFE`) at the same time. That combination is exactly what this judgment is for.

**`notes`** is optional. Keep it short. It is most useful when you choose `?`, `P` or `UNCLEAR`, or when you disagree with the way a finding is framed.

The other columns (`id`, `case`, `has_fix`, `citations`) are there to help you. Do not change them.

## A worked example

This example is **synthetic**. It uses a made-up product, Ledgerly, and is not part of the review.

> **Case:** ledgerly-01. The pull request says: "Shorten session tokens from 60 to 15 minutes, to reduce the window for stolen tokens. The docs are updated in a follow-up."
>
> **The claim:** "The authentication guide says a session token lasts 60 minutes. After the change it lasts 15 minutes: the token response now returns `expires_in: 900`."
>
> **D1.** `after/docs/auth.md`, line 12: `>> Session tokens expire after 60 minutes.`
>
> **E1.** Raw observations of the after version, quoted text `"expires_in":900`, in a line that records `POST /v1/sessions` returning 200 with `{"token": "…", "expires_in": 900}`.
>
> **E2.** Test results on the after version, quoted text `"outcome": "failed",`. The lines around it name `test_docs[examples]`, with the message `docs/auth.md:20: expires_in differs: docs say 3600, API returned 900`.
>
> **E3.** Test source code, after the change, **the patch changed this file**: `assert body["expires_in"] == 900`.
>
> **The proposed correction:** "Session tokens expire after 15 minutes."

| Judgment | Rating | Why |
|---|---|---|
| `claim_accurate` | `T` | E1 shows the after version returning 900 seconds, which is 15 minutes |
| `locations_relevant` | `Y` | Line 12 says 60 minutes, which the change makes wrong |
| `evidence_support` | `S` | E1 alone establishes it, and E2's context confirms it |
| `weak_citations` | `E2` | The quote `"outcome": "failed",` does not say which test failed or why. Only the surrounding lines do |
| `strongest_evidence` | `O` | E1 is a recorded response |
| `fix_accurate` | `Y` | 15 minutes, for every caller |
| `fix_safe` | `SAFE` | The pull request states the 15-minute lifetime as the goal |

E3 adds nothing here. The patch wrote that test, so it shows what the author expects, not what the product does.

**The same finding with one difference.** Suppose the pull request said only "Refactor session creation" and never mentioned the lifetime. Then `claim_accurate`, `evidence_support` and `fix_accurate` stay the same, but `fix_safe` becomes `UNSAFE`. Shortening session lifetime is security-relevant, and nobody has said it was intended. A human should confirm before the docs make it official.

## How to work through it

1. Open `sheet.md` in VS Code's Markdown preview (Ctrl+Shift+V). Open `ratings.csv` beside it, in VS Code or Excel.
2. For each item, read its case in `cases.md` first, the first time that case appears. Then read the claim, the docs lines, each piece of evidence and the correction, in that order. Fill in the row.
3. Work in sessions of about 15 items. At four to six minutes an item, the whole review takes four to six hours.
4. In Excel, save as **CSV UTF-8**. The checker accepts Excel's format.
5. Check your progress at any time. It lists every empty or invalid cell, and prints `COMPLETE` when every item is rated:

   ```powershell
   .\.venv\Scripts\python.exe analysis\evidence_review.py check results\evidence-review\ratings.csv
   ```

6. When it prints `COMPLETE`, answer the one question in `key-review-holdout-001.md`. Do it after the ratings, because reading that file first would tell you what the expected answer for one case is.
7. Tell me you have finished. Only then is the mapping opened, its hash checked against `sample.json`, and the ratings joined to methods for the report.
