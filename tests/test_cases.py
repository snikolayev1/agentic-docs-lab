"""Checks that evaluation cases build reproducibly and expose only what they should."""

import json
import subprocess

import build_case
import pytest

CASE_IDS = sorted(path.name for path in build_case.CASES_DIR.iterdir() if path.is_dir())


@pytest.fixture(scope="module")
def bundle(tmp_path_factory):
    destination = tmp_path_factory.mktemp("cases") / "case-001"
    build_case.build("case-001", destination)
    return destination


def snapshot(folder):
    """Every file under `folder`, with its contents."""
    return {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file()
    }


def test_bundle_contains_only_the_agreed_inputs(bundle):
    assert {path.name for path in bundle.iterdir()} == {
        "pr.md", "change.diff", "before", "after", "test-results.json",
    }
    for tree in ("before", "after"):
        assert {path.name for path in (bundle / tree).iterdir()} == set(build_case.VISIBLE)


@pytest.mark.parametrize("name", ["IMPLEMENTATION_LOG.md", "CLAUDE.md", ".git", "evals"])
def test_bundle_hides(bundle, name):
    assert not list(bundle.rglob(name))


def test_patch_is_applied_to_after_and_not_to_before(bundle):
    route = "require_roles(Role.SECURITY_READER, Role.SECURITY_ADMIN)"
    assert route in (bundle / "after/src/skerry/main.py").read_text(encoding="utf-8")
    assert route not in (bundle / "before/src/skerry/main.py").read_text(encoding="utf-8")


def test_results_come_from_running_the_changed_code(bundle):
    results = json.loads((bundle / "test-results.json").read_text(encoding="utf-8"))
    failed = [result["test"] for result in results if result["outcome"] != "passed"]
    assert len(results) == 68
    assert failed == ["tests.test_docs::test_docs[examples]"]


def test_failure_messages_are_not_truncated(bundle):
    results = json.loads((bundle / "test-results.json").read_text(encoding="utf-8"))
    message = next(result["message"] for result in results if result["outcome"] == "failed")
    # This is the last line of the failure, the first thing truncation drops.
    assert 'API returned: {"detail": "Requires role: SecurityReader or SecurityAdmin"}' in message
    assert "more line" not in message


# Case 4 is a controlled experiment: the same change as case 1, described
# vaguely. If anything besides the description differed, we could not say that
# the description is why the right classification is different.
def test_case_004_differs_from_case_001_only_in_the_pr_description(tmp_path, bundle):
    other = tmp_path / "case-004"
    build_case.build("case-004", other)
    first, second = snapshot(bundle), snapshot(other)
    assert first.keys() == second.keys()
    assert [path for path in first if first[path] != second[path]] == ["pr.md"]


@pytest.mark.parametrize("case_id", CASE_IDS)
def test_building_twice_gives_identical_bundles(tmp_path, case_id):
    first, second = tmp_path / "first", tmp_path / "second"
    build_case.build(case_id, first)
    build_case.build(case_id, second)
    assert snapshot(first) == snapshot(second)


def numstat(arguments, cwd):
    """Run a git command that prints `added <tab> removed <tab> path` per file."""
    result = subprocess.run(
        ["git", "-c", "core.autocrlf=false", *arguments], cwd=cwd, capture_output=True, text=True
    )
    # `git diff --no-index` exits with 1 when the files differ.
    assert result.returncode in (0, 1), result.stderr
    return [line.split("\t") for line in result.stdout.splitlines()]


# A patch can apply correctly and still be a bad description of the change. If
# line endings change while a patch is generated, it deletes and re-adds every
# line of a file, and the real change is buried in the diff a detector reads.
# Assumes that cases modify existing files and do not add or delete files.
@pytest.mark.parametrize("case_id", CASE_IDS)
def test_change_diff_contains_only_the_real_change(tmp_path, case_id):
    bundle = tmp_path / "bundle"
    build_case.build(case_id, bundle)

    stated = numstat(["apply", "--numstat", "change.diff"], cwd=bundle)
    assert stated, "change.diff does not touch any files"

    for added, removed, path in stated:
        fresh = numstat(["diff", "--no-index", "--numstat", f"before/{path}", f"after/{path}"], bundle)
        real = fresh[0][:2] if fresh else ["0", "0"]
        assert [added, removed] == real, (
            f"{path}: change.diff adds {added} and removes {removed} lines, "
            f"but the file really changed by +{real[0]} -{real[1]}"
        )


@pytest.mark.parametrize("case_id", ["case-999", "../case-001", ""])
def test_unknown_or_unsafe_case_ids_are_rejected(tmp_path, case_id):
    with pytest.raises(build_case.CaseError, match="no case called"):
        build_case.build(case_id, tmp_path / "out")


# --- 4.5a: one pinned product baseline, and a time limit on test runs ------------------------------------


def test_every_case_starts_from_the_pinned_product_commit():
    for case_id in CASE_IDS:
        case = json.loads((build_case.CASES_DIR / case_id / "case.json").read_text(encoding="utf-8"))
        assert case["base_commit"] == build_case.PRODUCT_BASE, case_id


@pytest.mark.parametrize("commit", ["f14534f", "HEAD", "a8e8c8b0000000000000000000000000000000000"],
                         ids=["abbreviated", "symbolic", "other"])
def test_a_case_on_any_other_base_commit_is_refused_before_anything_is_exported(tmp_path, commit, monkeypatch):
    # Review B3: a later commit would put this project's own tooling in the bundle's scripts/ and tests/.
    case = tmp_path / "cases" / "case-001"
    case.mkdir(parents=True)
    (case / "case.json").write_text(json.dumps({"base_commit": commit}), encoding="utf-8")
    exported = []
    monkeypatch.setattr(build_case, "export_commit", lambda *a: exported.append(a))
    with pytest.raises(build_case.CaseError, match="pinned product commit"):
        build_case.build("case-001", tmp_path / "out", tmp_path / "cases")
    assert exported == [] and not (tmp_path / "out").exists()


def test_a_test_run_that_does_not_finish_in_time_is_an_error(tmp_path, monkeypatch):
    # Review B9: a hanging test in a case would otherwise stop the build forever.
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "test_slow.py").write_text("import time\n\n\ndef test_slow():\n    time.sleep(60)\n", encoding="utf-8")
    monkeypatch.setattr(build_case, "COMMAND_SECONDS", 3)
    with pytest.raises(build_case.CaseError, match="did not finish within 3 seconds"):
        build_case.run_tests(tree, tmp_path)
