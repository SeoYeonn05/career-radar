"""Pure path-scope helpers for checking what an automated change touched. No I/O.

This module never runs git, never reads the file system and never stats a file. The caller runs
the (fixed) git commands and the ``lstat`` calls, then hands the TEXT and the numbers to the
functions here. That keeps every rule below testable without a repository.

Contents
- normalize_path / fold_key / find_collisions: the path rules (NFC, case- and normalization-
  insensitive collision keys as on the default APFS, no absolute paths, no traversal).
- compile_glob / matches_glob / classify_path: explicit allow and protected glob patterns.
- parse_status_v2 / parse_raw_diff: parsers for
  the output of ``git`` + GIT_STATUS_ARGS (status with --ignored=traditional, see there) and of
  ``git diff --raw -z``.
- find_mode_problems / lstat_problem: symlinks, submodules, executable bits, odd modes.
- check_scope: everything together into one ScopeReport (``ok`` only when nothing is wrong).

Fail-closed everywhere: an unreadable path, an unknown mode, a missing ``lstat`` result or an empty
allow list is a problem, never a pass. Only path text is judged here; whether a path IS allowed is
decided by the patterns the caller passes in (project configuration), so no project path is
hard-coded in this module.
"""

import re
import stat
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

MAX_PATH_CHARS = 1024
MAX_SEGMENT_BYTES = 255
MAX_PATTERN_CHARS = 256
MAX_DOUBLE_STARS = 3  # more than this would make matching slow for no real use

# --- paths ------------------------------------------------------------------------------


class PathError(ValueError):
    """A path or pattern is not acceptable. ``reason`` is a stable code, ``value`` the input."""

    def __init__(self, reason: str, value: object) -> None:
        super().__init__(f"{reason}: {value!r}")
        self.reason = reason
        self.value = value


_DRIVE_RE = re.compile(r"[A-Za-z]:")
_FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs"})  # control, format (bidi, zero-width), surrogate


def fold_key(text: str) -> str:
    """Key under which two names are the same file on a case- and normalization-insensitive
    filesystem (the macOS default). Canonical caseless matching: NFD(casefold(NFD(text))).

    Deliberately conservative: it may call two different names equal (for example "ß" and "ss"),
    which is reported as a collision rather than risked.
    """
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", text).casefold())


def _checked_text(raw: object) -> str:
    if not isinstance(raw, str):
        raise PathError("not_a_string", raw)
    if not raw:
        raise PathError("empty", raw)
    if any(unicodedata.category(ch) in _FORBIDDEN_CATEGORIES for ch in raw):
        raise PathError("control_character", raw)
    if "\\" in raw:
        raise PathError("backslash", raw)
    return raw


def normalize_path(raw: str) -> str:
    """Return the NFC form of a repository-relative path, or raise PathError.

    Rejected (``reason``): not_a_string, empty, control_character (control, format or surrogate
    characters, including NUL), backslash, too_long, absolute (leading "/" or a drive letter such
    as "C:"), home_relative (leading "~"), empty_segment ("a//b" or a trailing "/", which also
    catches nested repositories reported as "dir/"), traversal ("." or ".." segment),
    segment_too_long, git_internal (a ".git" segment in any case). Case is preserved; use fold_key
    to compare names.
    """
    text = _checked_text(raw)
    if len(text) > MAX_PATH_CHARS:
        raise PathError("too_long", raw[:80])
    path = unicodedata.normalize("NFC", text)
    if path.startswith("/") or _DRIVE_RE.match(path):
        raise PathError("absolute", raw)
    if path.startswith("~"):
        raise PathError("home_relative", raw)
    for segment in path.split("/"):
        if segment == "":
            raise PathError("empty_segment", raw)
        if segment in (".", ".."):
            raise PathError("traversal", raw)
        if len(segment.encode("utf-8")) > MAX_SEGMENT_BYTES:
            raise PathError("segment_too_long", raw)
        if fold_key(segment) == ".git":
            raise PathError("git_internal", raw)
    return path


class CollisionKind(StrEnum):
    CASE_OR_NORMALIZATION = "case_or_normalization"  # same name after folding, different spelling
    FILE_DIRECTORY = "file_directory"  # one path is a file, another lives under that name


@dataclass(frozen=True)
class PathCollision:
    kind: CollisionKind
    paths: tuple[str, ...]  # sorted


def find_collisions(paths: Iterable[str]) -> list[PathCollision]:
    """Group paths that would clash on a case/normalization-insensitive disk.

    Pass the RAW spellings (each already accepted by normalize_path), not their normalized form:
    two raw paths that differ only in NFC/NFD or in case have the same fold_key and are reported,
    with every raw spelling kept in ``paths``; normalizing first would merge them and hide the
    clash. Only exactly identical strings are the same file (the duplicates are dropped first).
    Conservative on purpose: replacing a file by a directory of the same name is reported as
    FILE_DIRECTORY too. The result does not depend on the input order.
    """
    groups: dict[str, list[str]] = {}
    for path in sorted(set(paths)):
        groups.setdefault(fold_key(path), []).append(path)
    found = [
        PathCollision(CollisionKind.CASE_OR_NORMALIZATION, tuple(members))
        for _, members in sorted(groups.items())
        if len(members) > 1
    ]
    for key, members in sorted(groups.items()):
        parts = key.split("/")
        for depth in range(1, len(parts)):
            ancestor = "/".join(parts[:depth])
            if ancestor in groups:
                clashing = sorted(set(groups[ancestor]) | set(members))
                found.append(PathCollision(CollisionKind.FILE_DIRECTORY, tuple(clashing)))
    return found


# --- glob patterns ----------------------------------------------------------------------
#
# Syntax (anything else is rejected, so a pattern means exactly one thing):
#   *   any characters inside one path segment      ?   exactly one character inside a segment
#   **  a whole segment: zero or more segments (at the end: one or more)
# No character classes, braces, negation or escapes. Matching is on fold_key of both sides.


def _pattern_segments(pattern: str) -> list[str]:
    text = _checked_text(pattern)
    if len(text) > MAX_PATTERN_CHARS:
        raise PathError("pattern_too_long", pattern[:80])
    if any(ch in text for ch in "[]{}!"):
        raise PathError("unsupported_glob_syntax", pattern)
    text = unicodedata.normalize("NFC", text)
    if text.startswith("/"):
        raise PathError("absolute", pattern)
    if text.startswith("~"):
        raise PathError("home_relative", pattern)
    segments = text.split("/")
    double_stars = 0
    for segment in segments:
        if segment == "":
            raise PathError("empty_segment", pattern)
        if segment in (".", ".."):
            raise PathError("traversal", pattern)
        if "**" in segment:
            if segment != "**":
                raise PathError("double_star_must_be_a_whole_segment", pattern)
            double_stars += 1
    if double_stars > MAX_DOUBLE_STARS:
        raise PathError("too_many_double_stars", pattern)
    return segments


def compile_glob(pattern: str) -> re.Pattern[str]:
    """Compile a pattern to a regex to be used with ``fullmatch`` on ``fold_key(path)``.

    Examples: "src/**" (everything under src), "**/conftest.py" (at any depth, also at the root),
    "tests/test_*.py", "CLAUDE.md". Raises PathError for an invalid pattern.
    """
    segments = [fold_key(segment) for segment in _pattern_segments(pattern)]
    last = len(segments) - 1
    parts: list[str] = []
    for index, segment in enumerate(segments):
        if segment == "**":
            parts.append(".+" if index == last else "(?:[^/]+/)*")
            continue
        body = "".join(
            "[^/]*" if ch == "*" else "[^/]" if ch == "?" else re.escape(ch) for ch in segment
        )
        parts.append(body if index == last else body + "/")
    return re.compile("".join(parts))


def matches_glob(pattern: str, path: str) -> bool:
    """True if the path (normalized here; may raise PathError) matches the pattern."""
    return compile_glob(pattern).fullmatch(fold_key(normalize_path(path))) is not None


class Verdict(StrEnum):
    ALLOWED = "allowed"
    PROTECTED = "protected"  # matches a protected pattern; wins over an allow match
    OUTSIDE_SCOPE = "outside_scope"  # matches no allow pattern (also when allow is empty)


def _verdict(key: str, allow: Sequence[re.Pattern[str]], protected: Sequence[re.Pattern[str]]) -> Verdict:
    if any(regex.fullmatch(key) for regex in protected):
        return Verdict.PROTECTED
    if any(regex.fullmatch(key) for regex in allow):
        return Verdict.ALLOWED
    return Verdict.OUTSIDE_SCOPE


def classify_path(path: str, allow: Sequence[str], protected: Sequence[str]) -> Verdict:
    """Protected beats allowed; no allow match means outside scope. Raises PathError for a bad
    path or a bad pattern (a bad pattern is a configuration error and must not be swallowed)."""
    key = fold_key(normalize_path(path))
    return _verdict(key, [compile_glob(p) for p in allow], [compile_glob(p) for p in protected])


# --- git output ---------------------------------------------------------------------------


class GitParseError(ValueError):
    """Git output does not have the documented shape; never guess."""


# The status command whose output parse_status_v2 is meant for (arguments after "git"). The
# executor must use exactly these, run inside the work tree, because:
# - without --ignored git lists NO ignored files, so a check built on plain ``git status`` would
#   skip them silently (verified with git 2.39.2: plain output has only the untracked entries);
# - --ignored=traditional together with --untracked-files=all lists every ignored FILE ("! path");
# - --ignored=matching collapses an ignored directory into one "! dir/" entry and is not used: such
#   an entry is refused by normalize_path (empty_segment), so it fails closed instead of hiding files;
# - -z gives NUL-separated, unquoted paths.
GIT_STATUS_ARGS: tuple[str, ...] = (
    "status", "--porcelain=v2", "-z", "--untracked-files=all", "--ignored=traditional",
)


@dataclass(frozen=True)
class GitChange:
    path: str  # RAW: exactly as git printed it, never normalized (the key for lstat results)
    status: str  # summary only: "M" "A" "D" "R" "C" "T" "U", "?" untracked, "!" ignored
    orig_path: str | None = None  # RAW source of a rename or copy
    mode_old: str | None = None  # mode in HEAD; None if absent
    modes_new: tuple[str, ...] = ()  # distinct modes in index and work tree (or the new raw mode)
    is_submodule: bool = False
    # The two independent columns of a porcelain v2 XY pair ("." = unchanged). Empty when the
    # source has no such pair (untracked, ignored, raw diff). Judgements use both, never ``status``.
    index_status: str = ""  # X
    worktree_status: str = ""  # Y

    @property
    def all_statuses(self) -> frozenset[str]:
        """Every status letter that applies: summary, X and Y (without "." and empty values)."""
        return frozenset({self.status, self.index_status, self.worktree_status} - {"", "."})

    @property
    def needs_lstat(self) -> bool:
        """Untracked and ignored entries come without a mode; the caller must lstat them."""
        return self.status in ("?", "!")


_MODE_RE = re.compile(r"[0-7]{6}")
_XY_RE = re.compile(r"[.MADRCTU]{2}")
_SUB_RE = re.compile(r"N\.\.\.|S[C.][M.][U.]")
_RAW_META_RE = re.compile(r":([0-7]{6}) ([0-7]{6}) ([0-9a-f]{7,64}) ([0-9a-f]{7,64}) ([ACDMRTUXB])([0-9]{0,3})")
_ZERO_MODE = "000000"


def _mode(value: str, what: str) -> str | None:
    if not _MODE_RE.fullmatch(value):
        raise GitParseError(f"bad {what} mode {value!r}")
    return None if value == _ZERO_MODE else value


def _distinct(*modes: str | None) -> tuple[str, ...]:
    seen: list[str] = []
    for mode in modes:
        if mode is not None and mode not in seen:
            seen.append(mode)
    return tuple(seen)


def _tokens(output: str) -> list[str]:
    """Split NUL-terminated output; refuse output that was cut off."""
    if output == "":
        return []
    tokens = output.split("\0")
    if tokens.pop() != "":
        raise GitParseError("output is not NUL-terminated (was -z used?)")
    return tokens


def _non_empty(path: str) -> str:
    if not path:
        raise GitParseError("record without a path")
    return path


def parse_status_v2(output: str) -> list[GitChange]:
    """Parse the output of ``git`` + GIT_STATUS_ARGS (``status --porcelain=v2 -z
    --untracked-files=all --ignored=traditional``).

    Ignored entries ("! path") exist in the output ONLY if the command had --ignored; this parser
    cannot tell from the text whether the option was used, so the caller must use GIT_STATUS_ARGS.

    Handles ordinary ("1"), rename/copy ("2", the original path follows as the next NUL field),
    unmerged ("u"), untracked ("?") and ignored ("!") records; "# ..." header records are skipped.
    For a tracked or unmerged record ``index_status`` (X) and ``worktree_status`` (Y) are both kept
    ("." = unchanged), so AM, MM, AD, MD or a T in either column are never reduced to one letter;
    ``status`` is only a summary (X, or Y if X is "."). ``modes_new`` holds the distinct non-zero
    modes of index and work tree, so a staged symlink or a work-tree symlink is visible either way.
    Paths are returned RAW, exactly as git printed them (see check_scope).
    Raises GitParseError for anything else.
    """
    tokens = _tokens(output)
    changes: list[GitChange] = []
    index = 0
    while index < len(tokens):
        record = tokens[index]
        index += 1
        if record.startswith("# "):
            continue
        tag = record[:2]
        if tag in ("? ", "! "):
            changes.append(GitChange(path=_non_empty(record[2:]), status=record[0]))
        elif tag == "1 ":
            fields = record.split(" ", 8)
            if len(fields) != 9:
                raise GitParseError(f"malformed ordinary record {record[:60]!r}")
            changes.append(_tracked_change(fields[1], fields[2], fields[3:6], fields[8], None))
        elif tag == "2 ":
            fields = record.split(" ", 9)
            if len(fields) != 10 or index >= len(tokens):
                raise GitParseError(f"malformed rename record {record[:60]!r}")
            original = _non_empty(tokens[index])
            index += 1
            changes.append(_tracked_change(fields[1], fields[2], fields[3:6], fields[9], original))
        elif tag == "u ":
            fields = record.split(" ", 10)
            if len(fields) != 11:
                raise GitParseError(f"malformed unmerged record {record[:60]!r}")
            if not _XY_RE.fullmatch(fields[1]):
                raise GitParseError(f"bad status code {fields[1]!r}")
            sub = fields[2]
            if not _SUB_RE.fullmatch(sub):
                raise GitParseError(f"bad submodule field {sub!r}")
            stage_modes = [_mode(fields[3], "stage 1"), _mode(fields[4], "stage 2"),
                           _mode(fields[5], "stage 3"), _mode(fields[6], "work tree")]
            changes.append(
                GitChange(
                    path=_non_empty(fields[10]), status="U", mode_old=stage_modes[0],
                    modes_new=_distinct(*stage_modes[1:]), is_submodule=sub.startswith("S"),
                    index_status=fields[1][0], worktree_status=fields[1][1],
                )
            )
        else:
            raise GitParseError(f"unknown record {record[:60]!r}")
    return changes


def _tracked_change(
    xy: str, sub: str, modes: list[str], path: str, original: str | None
) -> GitChange:
    if not _XY_RE.fullmatch(xy):
        raise GitParseError(f"bad status code {xy!r}")
    if not _SUB_RE.fullmatch(sub):
        raise GitParseError(f"bad submodule field {sub!r}")
    head, index_mode, tree_mode = (
        _mode(modes[0], "HEAD"), _mode(modes[1], "index"), _mode(modes[2], "work tree")
    )
    summary = xy[0] if xy[0] != "." else xy[1]  # display only; X and Y are kept separately
    return GitChange(
        path=_non_empty(path), status=summary, orig_path=original, mode_old=head,
        modes_new=_distinct(index_mode, tree_mode), is_submodule=sub.startswith("S"),
        index_status=xy[0], worktree_status=xy[1],
    )


def parse_raw_diff(output: str) -> list[GitChange]:
    """Parse ``git diff --raw -z [--no-renames] [--cached] [<tree>]`` output.

    Each record is ``:<old mode> <new mode> <old sha> <new sha> <status>[score]`` then the path
    (two paths, old then new, for R and C). Combined-diff records ("::") and other shapes raise
    GitParseError. A mode of 000000 means "absent" (None / empty).
    """
    tokens = _tokens(output)
    changes: list[GitChange] = []
    index = 0
    while index < len(tokens):
        meta = _RAW_META_RE.fullmatch(tokens[index])
        index += 1
        if meta is None:
            raise GitParseError(f"unknown raw record {tokens[index - 1][:60]!r}")
        old_mode, new_mode = _mode(meta.group(1), "old"), _mode(meta.group(2), "new")
        status = meta.group(5)
        paths_needed = 2 if status in ("R", "C") else 1
        if index + paths_needed > len(tokens):
            raise GitParseError("raw record is missing its path")
        paths = [_non_empty(tokens[index + n]) for n in range(paths_needed)]
        index += paths_needed
        changes.append(
            GitChange(
                path=paths[-1], status=status, orig_path=paths[0] if paths_needed == 2 else None,
                mode_old=old_mode, modes_new=_distinct(new_mode),
                is_submodule="160000" in (old_mode, new_mode),
            )
        )
    return changes


# --- modes -------------------------------------------------------------------------------


class ModeProblem(StrEnum):
    SYMLINK = "symlink"
    SUBMODULE = "submodule"
    EXECUTABLE_CHANGE = "executable_change"  # 100644 <-> 100755 on an existing file
    EXECUTABLE_NEW_FILE = "executable_new_file"
    TYPE_CHANGE = "type_change"
    UNMERGED = "unmerged"
    UNSUPPORTED_MODE = "unsupported_mode"  # not a regular file, symlink or submodule
    LSTAT_MISSING = "lstat_missing"  # an untracked/ignored path with no lstat result


@dataclass(frozen=True)
class ChangeProblem:
    path: str
    problem: ModeProblem


_REGULAR_MODES = frozenset({"100644", "100755"})
_SYMLINK_MODE = "120000"
_SUBMODULE_MODE = "160000"


def find_mode_problems(changes: Iterable[GitChange]) -> list[ChangeProblem]:
    """Problems visible from git's own modes. Untracked/ignored entries are not judged here
    (they carry no mode); see lstat_problem and check_scope.

    Any symlink or submodule on either side of a change is a problem, including deleting one.
    """
    problems: list[ChangeProblem] = []
    for change in changes:
        found: set[ModeProblem] = set()
        modes = [m for m in (change.mode_old, *change.modes_new) if m is not None]
        if change.is_submodule or _SUBMODULE_MODE in modes:
            found.add(ModeProblem.SUBMODULE)
        if _SYMLINK_MODE in modes:
            found.add(ModeProblem.SYMLINK)
        if "T" in change.all_statuses:  # X or Y (or the summary), not only the first letter
            found.add(ModeProblem.TYPE_CHANGE)
        if "U" in change.all_statuses:
            found.add(ModeProblem.UNMERGED)
        if any(m not in _REGULAR_MODES and m not in (_SYMLINK_MODE, _SUBMODULE_MODE) for m in modes):
            found.add(ModeProblem.UNSUPPORTED_MODE)
        regular_new = [m for m in change.modes_new if m in _REGULAR_MODES]
        if change.mode_old in _REGULAR_MODES:
            if any(m != change.mode_old for m in regular_new):
                found.add(ModeProblem.EXECUTABLE_CHANGE)
        elif change.mode_old is None and "100755" in regular_new:
            found.add(ModeProblem.EXECUTABLE_NEW_FILE)
        problems.extend(ChangeProblem(change.path, problem) for problem in sorted(found))
    return problems


def lstat_problem(st_mode: int) -> ModeProblem | None:
    """Judge an ``os.lstat(...).st_mode`` of an untracked or ignored path (pure: only bit tests)."""
    if stat.S_ISLNK(st_mode):
        return ModeProblem.SYMLINK
    if not stat.S_ISREG(st_mode):
        return ModeProblem.UNSUPPORTED_MODE
    if st_mode & 0o111:
        return ModeProblem.EXECUTABLE_NEW_FILE
    return None


# --- everything together ------------------------------------------------------------------


@dataclass(frozen=True)
class ScopeReport:
    invalid_paths: tuple[tuple[str, str], ...]  # (raw path, PathError.reason)
    outside_scope: tuple[str, ...]
    protected: tuple[str, ...]
    collisions: tuple[PathCollision, ...]
    mode_problems: tuple[ChangeProblem, ...]

    @property
    def ok(self) -> bool:
        return not (
            self.invalid_paths or self.outside_scope or self.protected
            or self.collisions or self.mode_problems
        )


def check_scope(
    changes: Iterable[GitChange],
    allow: Sequence[str],
    protected: Sequence[str],
    *,
    existing_paths: Iterable[str] = (),
    lstat_modes: Mapping[str, int] | None = None,
) -> ScopeReport:
    """Judge a list of changes against explicit patterns. ``ok`` only if nothing is wrong.

    - Both ``path`` and ``orig_path`` of a rename are checked (a rename is a delete plus an add).
    - ``existing_paths`` (for example ``git ls-files``) lets a new path be compared with files
      already in the tree for case/normalization collisions; invalid ones raise PathError.
      Collisions are computed on the RAW spellings of both sides (identical strings are one file;
      different strings with the same fold_key, such as an NFC and an NFD spelling, collide, and
      the report lists every raw spelling), so an NFD name on one side and an NFC name on the
      other is found too.
    - Two kinds of path, never mixed: the RAW path (``GitChange.path`` / ``orig_path``, exactly as
      git printed it) and the NORMALIZED path (NFC, then fold_key). Raw paths are used for the
      duplicate and NFC/NFD/case collision checks (grouped by fold_key), as the key of
      ``lstat_modes`` and in ``invalid_paths``. Normalized paths are used only for the
      allow/protected glob match and the outside-scope verdict. A raw path is never replaced by
      its normalized form.
    - ``lstat_modes`` maps each untracked/ignored RAW path to its ``os.lstat`` ``st_mode``. The
      lookup is an exact string match, so a mapping keyed by normalized paths does not match a
      raw path that differs from its normalized form: that path is LSTAT_MISSING, never matched
      silently. A path without an entry (or ``None``) is LSTAT_MISSING: a caller that did not
      look is never told everything is fine.
    - A path that normalize_path refuses stays in ``invalid_paths`` (so ``ok`` is False) even if
      ``lstat_modes`` has a value for it; the lstat result is judged in addition.
    - Executor contract (not checked here, because this module does no I/O): lstat the RAW path
      without following the last component, and also check that no parent component is a
      symlink. lstat follows symlinks in parents, so a result for ``a/b`` says nothing about an
      escape through ``a``. That no-follow component walk is a required gate of the executor
      (PR-E); this module does not provide it.
    - Ignored entries are treated like any other changed path (scope, protection, lstat).
    - An invalid allow/protected pattern raises PathError (configuration error, not a verdict).
    """
    change_list = list(changes)
    allow_regexes = [compile_glob(pattern) for pattern in allow]
    protected_regexes = [compile_glob(pattern) for pattern in protected]
    invalid: list[tuple[str, str]] = []
    outside: set[str] = set()
    blocked: set[str] = set()
    touched: set[str] = set()
    for change in change_list:
        for raw in (change.path, change.orig_path):
            if raw is None:
                continue
            try:
                path = normalize_path(raw)
            except PathError as exc:
                invalid.append((raw, exc.reason))
                continue
            touched.add(raw)  # RAW spelling: collisions must still see NFC/NFD twins as two paths
            verdict = _verdict(fold_key(path), allow_regexes, protected_regexes)
            if verdict is Verdict.PROTECTED:
                blocked.add(path)
            elif verdict is Verdict.OUTSIDE_SCOPE:
                outside.add(path)
    known = set(existing_paths)
    for path in known:
        normalize_path(path)  # validation only (PathError = configuration error); spelling is kept
    collisions = [
        collision
        for collision in find_collisions(touched | known)
        if any(path in touched for path in collision.paths)
    ]
    problems = find_mode_problems(change_list)
    for change in change_list:
        if not change.needs_lstat:
            continue
        mode = None if lstat_modes is None else lstat_modes.get(change.path)
        problem = ModeProblem.LSTAT_MISSING if mode is None else lstat_problem(mode)
        if problem is not None:
            problems.append(ChangeProblem(change.path, problem))
    return ScopeReport(
        invalid_paths=tuple(invalid),
        outside_scope=tuple(sorted(outside)),
        protected=tuple(sorted(blocked)),
        collisions=tuple(collisions),
        mode_problems=tuple(problems),
    )
