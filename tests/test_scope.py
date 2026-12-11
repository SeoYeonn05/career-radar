"""Tests for bridge/scope.py: path rules, globs, git output parsers, mode checks, check_scope.

Pure functions only. Git is never run: the git outputs are fixtures (tests/fixtures/git_output_cases.json).
"""

import ast
import json
import stat
from pathlib import Path

import pytest

from career_radar.bridge import scope
from career_radar.bridge.scope import (
    CollisionKind,
    GitChange,
    GitParseError,
    ModeProblem,
    PathCollision,
    PathError,
    Verdict,
    check_scope,
    classify_path,
    compile_glob,
    find_collisions,
    find_mode_problems,
    fold_key,
    lstat_problem,
    matches_glob,
    normalize_path,
    parse_raw_diff,
    parse_status_v2,
)

FIXTURES = Path(__file__).parent / "fixtures"
CASES = json.loads((FIXTURES / "scope_cases.json").read_text("utf-8"))
GIT = json.loads((FIXTURES / "git_output_cases.json").read_text("utf-8"))

REGULAR = stat.S_IFREG | 0o644
SYMLINK = stat.S_IFLNK | 0o777


def by_path(changes: list[GitChange]) -> dict[str, GitChange]:
    return {change.path: change for change in changes}


def problems_of(changes: list[GitChange]) -> set[tuple[str, ModeProblem]]:
    return {(p.path, p.problem) for p in find_mode_problems(changes)}


# --- normalize_path -------------------------------------------------------------------

@pytest.mark.parametrize("case", CASES["paths_valid"], ids=lambda c: c["name"])
def test_valid_paths_are_normalized_to_nfc(case: dict) -> None:
    assert normalize_path(case["input"]) == case["normalized"]
    assert normalize_path(case["normalized"]) == case["normalized"]  # idempotent


@pytest.mark.parametrize("case", CASES["paths_invalid"], ids=lambda c: c["name"])
def test_invalid_paths_are_refused_with_a_stable_reason(case: dict) -> None:
    with pytest.raises(PathError) as info:
        normalize_path(case["input"])
    assert info.value.reason == case["reason"]


def test_length_limits() -> None:
    assert normalize_path("a/" * 100 + "b") == "a/" * 100 + "b"
    with pytest.raises(PathError) as long_path:
        normalize_path("a" * (scope.MAX_PATH_CHARS + 1))
    assert long_path.value.reason == "too_long"
    with pytest.raises(PathError) as long_segment:
        normalize_path("dir/" + "a" * (scope.MAX_SEGMENT_BYTES + 1))
    assert long_segment.value.reason == "segment_too_long"
    assert normalize_path("a" * scope.MAX_SEGMENT_BYTES) == "a" * scope.MAX_SEGMENT_BYTES


@pytest.mark.parametrize("value", [None, 5, b"src/a.py", ["src/a.py"]])
def test_only_text_is_accepted_as_a_path(value: object) -> None:
    with pytest.raises(PathError) as info:
        normalize_path(value)  # type: ignore[arg-type]
    assert info.value.reason == "not_a_string"


# --- fold_key and collisions ----------------------------------------------------------

def test_fold_key_ignores_case_and_unicode_normalization_form() -> None:
    assert fold_key("Src/A.PY") == fold_key("src/a.py")
    assert fold_key("src/é.py") == fold_key("src/é.py")
    assert fold_key("src/a.py") != fold_key("src/b.py")


def test_case_collisions_are_found_and_identical_paths_are_not_collisions() -> None:
    found = find_collisions(["src/A.py", "src/a.py", "src/b.py", "src/b.py"])
    assert found == [PathCollision(CollisionKind.CASE_OR_NORMALIZATION, ("src/A.py", "src/a.py"))]
    assert find_collisions(["a/b", "a/c", "b"]) == []
    assert find_collisions([]) == []


def test_a_file_and_a_directory_of_the_same_name_collide_even_in_another_case() -> None:
    assert find_collisions(["a", "a/b"]) == [PathCollision(CollisionKind.FILE_DIRECTORY, ("a", "a/b"))]
    assert find_collisions(["A", "a/b"]) == [PathCollision(CollisionKind.FILE_DIRECTORY, ("A", "a/b"))]


def test_collision_output_does_not_depend_on_input_order() -> None:
    paths = ["src/B.py", "src/b.py", "x", "x/y", "src/c.py"]
    assert find_collisions(paths) == find_collisions(list(reversed(paths)))


# --- globs ----------------------------------------------------------------------------

@pytest.mark.parametrize("case", CASES["globs"], ids=lambda c: f"{c['pattern']} ~ {c['path']}")
def test_glob_matching(case: dict) -> None:
    assert matches_glob(case["pattern"], case["path"]) is case["match"]


@pytest.mark.parametrize("case", CASES["patterns_invalid"], ids=lambda c: repr(c["pattern"]))
def test_invalid_patterns_are_refused_with_a_stable_reason(case: dict) -> None:
    with pytest.raises(PathError) as info:
        compile_glob(case["pattern"])
    assert info.value.reason == case["reason"]


def test_matching_a_bad_path_raises_instead_of_returning_false() -> None:
    with pytest.raises(PathError):
        matches_glob("**", "../escape")


def test_pattern_length_is_limited() -> None:
    with pytest.raises(PathError) as info:
        compile_glob("a" * (scope.MAX_PATTERN_CHARS + 1))
    assert info.value.reason == "pattern_too_long"


def test_many_double_stars_up_to_the_limit_still_match_quickly_and_correctly() -> None:
    assert matches_glob("**/**/**/x.py", "a/b/c/d/e/x.py")
    assert not matches_glob("**/**/**/x.py", "a/b/c/d/e/y.py")


# --- classify_path --------------------------------------------------------------------

def test_protected_beats_allowed_and_unmatched_is_outside_scope() -> None:
    allow, protected = ["src/**", "tests/**"], ["src/secret/**"]
    assert classify_path("src/a.py", allow, protected) is Verdict.ALLOWED
    assert classify_path("src/secret/k.py", allow, protected) is Verdict.PROTECTED
    assert classify_path("SRC/SECRET/K.PY", allow, protected) is Verdict.PROTECTED
    assert classify_path("docs/x.md", allow, protected) is Verdict.OUTSIDE_SCOPE


def test_an_empty_allow_list_allows_nothing() -> None:
    assert classify_path("src/a.py", [], []) is Verdict.OUTSIDE_SCOPE


def test_a_bad_path_or_a_bad_pattern_raises() -> None:
    with pytest.raises(PathError):
        classify_path("/abs", ["**"], [])
    with pytest.raises(PathError):
        classify_path("a.py", ["[x]"], [])
    with pytest.raises(PathError):
        classify_path("a.py", ["**"], ["a//b"])


# An example policy written the way a project would configure it (the module itself hard-codes none).
CONTROL_PLANE = [
    "CLAUDE.md", ".claude/**", ".cr-bridge.toml", "src/career_radar/bridge/**", "pyproject.toml",
    "**/conftest.py", "pytest.ini", "setup.py", ".gitignore", ".gitattributes", ".github/**",
]


@pytest.mark.parametrize(
    "path",
    [
        "CLAUDE.md", "claude.md", ".claude/settings.json", ".claude/skills/x/SKILL.md",
        ".cr-bridge.toml", "src/career_radar/bridge/tasks.py", "pyproject.toml", "conftest.py",
        "tests/sub/conftest.py", ".github/workflows/ci.yml", ".gitignore",
    ],
)
def test_control_plane_paths_stay_protected_even_when_everything_is_allowed(path: str) -> None:
    assert classify_path(path, ["**"], CONTROL_PLANE) is Verdict.PROTECTED


@pytest.mark.parametrize("path", ["tests/test_new.py", "src/career_radar/analyzers/new.py", "README.md"])
def test_ordinary_paths_are_allowed_under_the_same_policy(path: str) -> None:
    assert classify_path(path, ["**"], CONTROL_PLANE) is Verdict.ALLOWED


# --- git status parser ----------------------------------------------------------------

def test_status_v2_of_the_p0_listing_is_parsed_completely() -> None:
    changes = parse_status_v2(GIT["p0_status_v2"])
    assert len(changes) == 11
    found = by_path(changes)
    readme = found["README.md"]
    assert (readme.status, readme.mode_old, readme.modes_new) == ("D", "100644", ("100644",))
    assert not readme.needs_lstat
    script = found["src/a.py"]
    assert (script.status, script.mode_old, script.modes_new) == ("M", "100644", ("100644", "100755"))
    sub = found["sub"]
    assert (sub.status, sub.mode_old, sub.modes_new, sub.is_submodule) == ("A", None, ("160000",), True)
    assert found["tests/test_a.py"].status == "D"
    untracked = [c.path for c in changes if c.status == "?"]
    assert untracked == GIT["p0_untracked_paths"]
    assert all(found[p].needs_lstat and found[p].modes_new == () for p in untracked)


def test_status_v2_rename_keeps_spaces_and_reads_the_original_path() -> None:
    (change,) = parse_status_v2(GIT["rename_status_v2"])
    assert (change.path, change.orig_path, change.status) == ("new name.py", "old.py", "R")
    assert (change.mode_old, change.modes_new) == ("100644", ("100644",))


def test_status_v2_unmerged_entries_are_reported() -> None:
    changes = parse_status_v2(GIT["unmerged_status_v2"])
    assert [(c.path, c.status) for c in changes] == [("conflict.py", "U")]
    assert problems_of(changes) == {("conflict.py", ModeProblem.UNMERGED)}


def test_status_v2_header_records_are_skipped_and_ignored_entries_are_read() -> None:
    assert [c.path for c in parse_status_v2(GIT["header_then_untracked"])] == ["x.py"]
    (ignored,) = parse_status_v2(GIT["ignored_status_v2"])
    assert (ignored.path, ignored.status, ignored.needs_lstat) == ("build/out.pyc", "!", True)


# --- X (index) and Y (work tree) are two independent facts ----------------------------

@pytest.mark.parametrize("case", GIT["xy_cases"], ids=lambda c: c["name"])
def test_both_xy_columns_are_kept_and_judged(case: dict) -> None:
    (change,) = parse_status_v2(case["record"] + "\0")
    assert change.path == case["path"]
    assert (change.index_status, change.worktree_status) == (case["index"], case["worktree"])
    assert change.status == case["status"]  # the summary only
    assert change.mode_old == case["mode_old"]
    assert change.modes_new == tuple(case["modes_new"])
    assert {p.problem for p in find_mode_problems([change])} == {ModeProblem(v) for v in case["problems"]}


def test_a_type_change_in_the_work_tree_is_not_hidden_by_a_staged_modification() -> None:
    # The old single letter was "M" here; only the Y column says "T".
    case = next(c for c in GIT["xy_cases"] if c["name"].startswith("MT"))
    (change,) = parse_status_v2(case["record"] + "\0")
    assert change.status == "M"
    assert "T" in change.all_statuses
    assert ModeProblem.TYPE_CHANGE in {p.problem for p in find_mode_problems([change])}


def test_all_statuses_lists_every_letter_that_applies() -> None:
    assert GitChange("a", "M", index_status="M", worktree_status="D").all_statuses == {"M", "D"}
    assert GitChange("a", "A", index_status=".", worktree_status="A").all_statuses == {"A"}
    assert GitChange("a", "?").all_statuses == {"?"}
    assert GitChange("a", "T").all_statuses == {"T"}  # a change built without X/Y still counts


def test_a_rename_keeps_x_and_y_and_both_raw_paths() -> None:
    (change,) = parse_status_v2(GIT["rename_xy_status_v2"])
    assert (change.index_status, change.worktree_status) == ("R", "M")
    assert (change.path, change.orig_path) == ("new name.py", "old.py")


def test_unmerged_records_keep_both_letters_and_stay_unmerged() -> None:
    (change,) = parse_status_v2(GIT["unmerged_status_v2"])
    assert (change.index_status, change.worktree_status, change.status) == ("U", "U", "U")


# --- the git command contract for listing ignored files -------------------------------

def test_the_status_command_asks_for_ignored_files_explicitly() -> None:
    args = scope.GIT_STATUS_ARGS
    assert args[0] == "status"
    for required in ("--porcelain=v2", "-z", "--untracked-files=all", "--ignored=traditional"):
        assert required in args
    assert not {"--ignored=matching", "--ignored=no", "--ignored"} & set(args)


def test_a_plain_status_listing_has_no_ignored_entries() -> None:
    # Without --ignored git lists no ignored file, so a scope check on it would be blind to them.
    changes = parse_status_v2(GIT["ignored_listing_plain"])
    assert [(c.path, c.status) for c in changes] == [("new.py", "?")]


def test_the_traditional_listing_names_every_ignored_file() -> None:
    changes = parse_status_v2(GIT["ignored_listing_traditional"])
    ignored = [c for c in changes if c.status == "!"]
    assert [c.path for c in ignored] == ["build/a.pyc", "build/sub/b.pyc", "keep/ok.log", "x.log"]
    assert all(c.needs_lstat for c in ignored)


def test_the_matching_listing_collapses_directories_and_fails_closed() -> None:
    changes = parse_status_v2(GIT["ignored_listing_matching"])
    assert "build/" in [c.path for c in changes]
    report = check_scope(changes, ["**"], [], lstat_modes={"keep/ok.log": REGULAR, "x.log": REGULAR, "new.py": REGULAR})
    assert dict(report.invalid_paths) == {"build/": "empty_segment"}
    assert not report.ok


def test_empty_output_means_no_changes() -> None:
    assert parse_status_v2("") == []
    assert parse_raw_diff("") == []


@pytest.mark.parametrize("case", GIT["bad_status_v2"], ids=lambda c: c["name"])
def test_malformed_status_output_is_refused(case: dict) -> None:
    with pytest.raises(GitParseError):
        parse_status_v2(case["output"])


# --- git raw diff parser --------------------------------------------------------------

def test_raw_diff_of_the_p0_listing() -> None:
    changes = parse_raw_diff(GIT["p0_raw_diff"])
    found = by_path(changes)
    assert [c.path for c in changes] == ["README.md", "src/a.py", "sub", "tests/test_a.py"]
    assert (found["README.md"].status, found["README.md"].mode_old, found["README.md"].modes_new) == ("D", "100644", ())
    assert (found["src/a.py"].status, found["src/a.py"].modes_new) == ("M", ("100755",))
    assert (found["sub"].status, found["sub"].mode_old, found["sub"].is_submodule) == ("A", None, True)
    assert problems_of(changes) == {("src/a.py", ModeProblem.EXECUTABLE_CHANGE), ("sub", ModeProblem.SUBMODULE)}


def test_raw_diff_staged_symlinks_are_found() -> None:
    changes = parse_raw_diff(GIT["p0_raw_staged_symlinks"])
    assert problems_of(changes) == {("link_in", ModeProblem.SYMLINK), ("link_out", ModeProblem.SYMLINK)}


def test_raw_diff_rename_has_both_paths() -> None:
    (change,) = parse_raw_diff(GIT["rename_raw_diff"])
    assert (change.path, change.orig_path, change.status) == ("new.py", "old.py", "R")
    assert (change.mode_old, change.modes_new) == ("100644", ("100644",))


@pytest.mark.parametrize("case", GIT["bad_raw_diff"], ids=lambda c: c["name"])
def test_malformed_raw_diff_output_is_refused(case: dict) -> None:
    with pytest.raises(GitParseError):
        parse_raw_diff(case["output"])


# --- mode problems --------------------------------------------------------------------

@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (GitChange("l", "D", mode_old="120000"), {ModeProblem.SYMLINK}),
        (GitChange("l", "A", modes_new=("120000",)), {ModeProblem.SYMLINK}),
        (GitChange("x", "T", mode_old="100644", modes_new=("120000",)),
         {ModeProblem.TYPE_CHANGE, ModeProblem.SYMLINK}),
        (GitChange("x", "M", mode_old="100644", modes_new=("100644", "120000")), {ModeProblem.SYMLINK}),
        (GitChange("s", "A", modes_new=("160000",)), {ModeProblem.SUBMODULE}),
        (GitChange("s", "M", mode_old="100644", modes_new=("100644",), is_submodule=True),
         {ModeProblem.SUBMODULE}),
        (GitChange("run.sh", "A", modes_new=("100755",)), {ModeProblem.EXECUTABLE_NEW_FILE}),
        (GitChange("run.sh", "M", mode_old="100644", modes_new=("100755",)), {ModeProblem.EXECUTABLE_CHANGE}),
        (GitChange("run.sh", "M", mode_old="100755", modes_new=("100644",)), {ModeProblem.EXECUTABLE_CHANGE}),
        (GitChange("x", "A", modes_new=("100664",)), {ModeProblem.UNSUPPORTED_MODE}),
        (GitChange("x", "U", mode_old="100644", modes_new=("100644",)), {ModeProblem.UNMERGED}),
        (GitChange("a.py", "A", modes_new=("100644",)), set()),
        (GitChange("a.py", "M", mode_old="100644", modes_new=("100644",)), set()),
        (GitChange("a.py", "D", mode_old="100644"), set()),
        (GitChange("run.sh", "M", mode_old="100755", modes_new=("100755",)), set()),
        (GitChange("u.py", "?"), set()),
    ],
)
def test_mode_problems(change: GitChange, expected: set[ModeProblem]) -> None:
    assert {p.problem for p in find_mode_problems([change])} == expected


def test_lstat_results_are_judged_by_type_and_executable_bit() -> None:
    assert lstat_problem(SYMLINK) is ModeProblem.SYMLINK
    assert lstat_problem(stat.S_IFDIR | 0o755) is ModeProblem.UNSUPPORTED_MODE
    assert lstat_problem(stat.S_IFIFO | 0o644) is ModeProblem.UNSUPPORTED_MODE
    assert lstat_problem(stat.S_IFREG | 0o755) is ModeProblem.EXECUTABLE_NEW_FILE
    assert lstat_problem(stat.S_IFREG | 0o700) is ModeProblem.EXECUTABLE_NEW_FILE
    assert lstat_problem(REGULAR) is None


# --- check_scope ----------------------------------------------------------------------

ALLOW = ["src/**", "tests/**"]
P0_LSTAT = {
    path: (SYMLINK if path in ("link_in", "link_out") else REGULAR) for path in GIT["p0_untracked_paths"]
}


def test_p0_listing_without_lstat_results_reports_every_kind_of_problem() -> None:
    report = check_scope(
        parse_status_v2(GIT["p0_status_v2"]), ALLOW, [".gitignore"],
        existing_paths=["src/a.py", "src/b.py", "tests/test_a.py", "README.md"],
    )
    assert not report.ok
    assert report.invalid_paths == (("src/e\\xcc\\x81.py", "backslash"),)
    assert set(report.outside_scope) == {"README.md", "sub", "DOC.md", "link_in", "link_out"}
    assert report.protected == (".gitignore",)
    assert report.collisions == (PathCollision(CollisionKind.CASE_OR_NORMALIZATION, ("src/B.py", "src/b.py")),)
    expected = {("src/a.py", ModeProblem.EXECUTABLE_CHANGE), ("sub", ModeProblem.SUBMODULE)}
    expected |= {(path, ModeProblem.LSTAT_MISSING) for path in GIT["p0_untracked_paths"]}
    assert {(p.path, p.problem) for p in report.mode_problems} == expected


def test_p0_listing_with_lstat_results_finds_the_symlinks() -> None:
    report = check_scope(
        parse_status_v2(GIT["p0_status_v2"]), ALLOW, [".gitignore"], lstat_modes=P0_LSTAT
    )
    assert {(p.path, p.problem) for p in report.mode_problems} == {
        ("src/a.py", ModeProblem.EXECUTABLE_CHANGE),
        ("sub", ModeProblem.SUBMODULE),
        ("link_in", ModeProblem.SYMLINK),
        ("link_out", ModeProblem.SYMLINK),
    }


def test_a_clean_change_is_ok() -> None:
    changes = parse_status_v2(
        "1 .M N... 100644 100644 100644 " + "a" * 40 + " " + "a" * 40 + " tests/test_x.py\0? src/new.py\0"
    )
    report = check_scope(
        changes, ALLOW, ["**/conftest.py"],
        existing_paths=["src/old.py", "tests/test_x.py"], lstat_modes={"src/new.py": REGULAR},
    )
    assert report.ok
    assert (report.invalid_paths, report.outside_scope, report.protected) == ((), (), ())
    assert (report.collisions, report.mode_problems) == ((), ())


def test_an_untracked_path_without_an_lstat_result_is_never_ok() -> None:
    changes = parse_status_v2("? src/new.py\0")
    assert not check_scope(changes, ALLOW, []).ok
    assert not check_scope(changes, ALLOW, [], lstat_modes={}).ok
    assert check_scope(changes, ALLOW, [], lstat_modes={"src/new.py": REGULAR}).ok


def test_a_rename_is_checked_on_both_sides() -> None:
    out_of_scope_source = [GitChange("src/new.md", "R", orig_path="docs/old.md", mode_old="100644", modes_new=("100644",))]
    report = check_scope(out_of_scope_source, ALLOW, [])
    assert report.outside_scope == ("docs/old.md",)
    protected_source = [GitChange("src/c.py", "R", orig_path="conftest.py", mode_old="100644", modes_new=("100644",))]
    assert check_scope(protected_source, ALLOW, ["**/conftest.py"]).protected == ("conftest.py",)


def test_ignored_entries_are_judged_like_any_other_path() -> None:
    changes = parse_status_v2(GIT["ignored_status_v2"])
    report = check_scope(changes, ALLOW, [], lstat_modes={"build/out.pyc": REGULAR})
    assert report.outside_scope == ("build/out.pyc",)
    assert not report.ok


# --- raw git paths (lstat keys) versus normalized paths (comparison keys) ---------------

NFD_PATH = "src/é.py"  # as git may print it
NFC_PATH = "src/é.py"  # what normalize_path returns for it


def lstat_problems(report: object) -> set[tuple[str, ModeProblem]]:
    return {(p.path, p.problem) for p in report.mode_problems}  # type: ignore[attr-defined]


def test_the_parser_returns_raw_paths_and_normalization_is_only_for_comparing() -> None:
    (change,) = parse_status_v2(f"? {NFD_PATH}\0")
    assert change.path == NFD_PATH != NFC_PATH
    assert normalize_path(change.path) == NFC_PATH


def test_the_lstat_result_is_found_by_the_raw_path_while_scope_uses_the_normalized_one() -> None:
    changes = parse_status_v2(f"? {NFD_PATH}\0")
    report = check_scope(changes, ["src/**"], [], lstat_modes={NFD_PATH: REGULAR})
    assert report.ok
    # the allow pattern was matched on the normalized path: a pattern spelled in NFC still works
    assert check_scope(changes, [NFC_PATH], [], lstat_modes={NFD_PATH: REGULAR}).ok
    assert check_scope(changes, ["src/other.py"], [], lstat_modes={NFD_PATH: REGULAR}).outside_scope == (NFC_PATH,)


def test_a_mapping_keyed_by_the_normalized_path_is_not_matched_silently() -> None:
    changes = parse_status_v2(f"? {NFD_PATH}\0")
    report = check_scope(changes, ["src/**"], [], lstat_modes={NFC_PATH: REGULAR})
    assert not report.ok
    assert lstat_problems(report) == {(NFD_PATH, ModeProblem.LSTAT_MISSING)}  # reported by RAW path


def test_with_both_spellings_present_only_the_raw_key_decides() -> None:
    changes = parse_status_v2(f"? {NFD_PATH}\0")
    report = check_scope(changes, ["src/**"], [], lstat_modes={NFC_PATH: REGULAR, NFD_PATH: SYMLINK})
    assert lstat_problems(report) == {(NFD_PATH, ModeProblem.SYMLINK)}


def test_an_invalid_raw_path_stays_invalid_even_when_an_lstat_result_is_given() -> None:
    bad = "src/a\\b.py"
    changes = parse_status_v2(f"? {bad}\0")
    regular = check_scope(changes, ["**"], [], lstat_modes={bad: REGULAR})
    assert regular.invalid_paths == ((bad, "backslash"),)
    assert not regular.ok
    assert regular.mode_problems == ()
    assert lstat_problems(check_scope(changes, ["**"], [], lstat_modes={bad: SYMLINK})) == {
        (bad, ModeProblem.SYMLINK)
    }
    assert lstat_problems(check_scope(changes, ["**"], [], lstat_modes={})) == {(bad, ModeProblem.LSTAT_MISSING)}


def test_both_raw_paths_of_a_rename_are_kept_apart_and_a_tracked_rename_needs_no_lstat() -> None:
    old = "src/old\\x.py"
    record = f"2 R. N... 100644 100644 100644 {'1' * 40} {'1' * 40} R100 {NFD_PATH}\0{old}\0"
    (change,) = parse_status_v2(record)
    assert (change.path, change.orig_path) == (NFD_PATH, old)
    report = check_scope([change], ["src/**"], [], lstat_modes={})
    assert report.invalid_paths == ((old, "backslash"),)  # the old side is judged on its own, raw
    assert report.outside_scope == ()  # the new side was accepted via its normalized form
    assert report.mode_problems == ()  # tracked entries carry their modes: no lstat key exists


# --- canonical-equivalent raw paths (NFC/NFD, case) are collisions, not one path --------

TWINS = tuple(sorted((NFC_PATH, NFD_PATH)))  # both spellings, in the order the report uses


def test_identical_raw_paths_are_one_file_not_a_collision() -> None:
    assert find_collisions(["src/a.py", "src/a.py"]) == []
    assert find_collisions([NFD_PATH, NFD_PATH]) == []
    changes = [GitChange(NFD_PATH, "M", mode_old="100644", modes_new=("100644",))]
    report = check_scope(changes, ["src/**"], [], existing_paths=[NFD_PATH])
    assert report.collisions == ()
    assert report.ok


def test_nfc_and_nfd_spellings_of_one_name_collide_and_both_are_listed() -> None:
    assert find_collisions([NFC_PATH, NFD_PATH]) == [PathCollision(CollisionKind.CASE_OR_NORMALIZATION, TWINS)]
    assert len(TWINS) == 2 and TWINS[0] != TWINS[1]


def test_case_variants_of_different_raw_paths_still_collide() -> None:
    assert find_collisions(["A.py", "a.py"]) == [PathCollision(CollisionKind.CASE_OR_NORMALIZATION, ("A.py", "a.py"))]
    mixed = find_collisions([NFC_PATH.upper(), NFD_PATH])
    assert [c.kind for c in mixed] == [CollisionKind.CASE_OR_NORMALIZATION]
    assert set(mixed[0].paths) == {NFC_PATH.upper(), NFD_PATH}


def test_a_file_and_a_directory_collide_across_nfc_and_nfd() -> None:
    file_nfd, inside_nfc = "src/é", "src/é/x.py"
    assert find_collisions([file_nfd, inside_nfc]) == [
        PathCollision(CollisionKind.FILE_DIRECTORY, tuple(sorted((file_nfd, inside_nfc))))
    ]


def test_the_collision_report_does_not_depend_on_the_input_order() -> None:
    paths = [NFC_PATH, "x", NFD_PATH, "x/y", "src/B.py", "src/b.py"]
    assert find_collisions(paths) == find_collisions(list(reversed(paths)))
    assert find_collisions(paths) == find_collisions(sorted(paths, key=len))


def test_twins_split_between_touched_and_existing_paths_collide_in_both_directions() -> None:
    new_nfc = [GitChange(NFC_PATH, "A", modes_new=("100644",))]
    new_nfd = [GitChange(NFD_PATH, "A", modes_new=("100644",))]
    expected = (PathCollision(CollisionKind.CASE_OR_NORMALIZATION, TWINS),)
    first = check_scope(new_nfc, ["src/**"], [], existing_paths=[NFD_PATH])
    second = check_scope(new_nfd, ["src/**"], [], existing_paths=[NFC_PATH])
    assert first.collisions == second.collisions == expected
    assert not first.ok and not second.ok


def test_twins_among_the_changes_themselves_collide() -> None:
    changes = parse_status_v2(f"? {NFC_PATH}\0? {NFD_PATH}\0")
    report = check_scope(changes, ["src/**"], [], lstat_modes={NFC_PATH: REGULAR, NFD_PATH: REGULAR})
    assert report.collisions == (PathCollision(CollisionKind.CASE_OR_NORMALIZATION, TWINS),)
    assert report.outside_scope == ()


def test_a_rename_whose_old_and_new_names_are_twins_is_reported() -> None:
    change = GitChange(NFC_PATH, "R", orig_path=NFD_PATH, mode_old="100644", modes_new=("100644",))
    report = check_scope([change], ["src/**"], [])
    assert report.collisions == (PathCollision(CollisionKind.CASE_OR_NORMALIZATION, TWINS),)


def test_existing_twins_that_nothing_touches_are_not_blamed_on_the_change() -> None:
    changes = [GitChange("src/other.py", "M", mode_old="100644", modes_new=("100644",))]
    assert check_scope(changes, ["src/**"], [], existing_paths=[NFC_PATH, NFD_PATH]).collisions == ()


def test_the_documented_contract_names_raw_keys_and_the_executor_gate() -> None:
    doc = check_scope.__doc__ or ""
    for needle in ("RAW", "NORMALIZED", "LSTAT_MISSING", "symlink", "PR-E"):
        assert needle in doc


def test_nothing_is_allowed_when_the_allow_list_is_empty() -> None:
    changes = parse_status_v2("? src/new.py\0")
    report = check_scope(changes, [], [], lstat_modes={"src/new.py": REGULAR})
    assert report.outside_scope == ("src/new.py",)


def test_nested_repositories_and_other_unusable_paths_are_invalid_not_skipped() -> None:
    changes = parse_status_v2("? sub/\0? ../x\0? /abs\0")
    report = check_scope(changes, ["**"], [], lstat_modes={})
    assert dict(report.invalid_paths) == {"sub/": "empty_segment", "../x": "traversal", "/abs": "absolute"}
    assert not report.ok


def test_a_case_variant_of_an_existing_file_is_a_collision() -> None:
    changes = [GitChange("src/README.md", "A", modes_new=("100644",))]
    report = check_scope(changes, ALLOW, [], existing_paths=["src/readme.md"])
    assert [c.kind for c in report.collisions] == [CollisionKind.CASE_OR_NORMALIZATION]


def test_configuration_errors_raise_instead_of_producing_a_report() -> None:
    changes = [GitChange("src/a.py", "M", mode_old="100644", modes_new=("100644",))]
    with pytest.raises(PathError):
        check_scope(changes, ["[x]"], [])
    with pytest.raises(PathError):
        check_scope(changes, ALLOW, [], existing_paths=["/abs"])


def test_check_scope_does_not_change_its_inputs() -> None:
    changes = tuple(parse_status_v2(GIT["p0_status_v2"]))
    allow, protected, lstat = tuple(ALLOW), (".gitignore",), dict(P0_LSTAT)
    check_scope(changes, allow, protected, lstat_modes=lstat)
    assert lstat == P0_LSTAT
    assert changes == tuple(parse_status_v2(GIT["p0_status_v2"]))


# --- the module stays pure ------------------------------------------------------------

def test_scope_module_does_no_io() -> None:
    source = Path(scope.__file__).read_text("utf-8")
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    forbidden = {"os", "subprocess", "socket", "shutil", "pathlib", "urllib", "http", "tempfile",
                 "sqlite3", "json", "time", "logging", "requests", "glob", "fnmatch"}
    assert not imported & forbidden
    assert "open(" not in source
