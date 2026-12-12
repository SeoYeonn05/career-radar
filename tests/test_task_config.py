"""task_config: strict TOML configuration and the semantic digest. Files only below tmp_path."""

import os
import tomllib
from pathlib import Path

import pytest

from career_radar.bridge import task_config as tc
from career_radar.bridge.tasks import Limits

REPO = "SeoYeonn05/career-radar"

GOOD = """
version = 1

[defaults]
allow = ["src/**", "tests/**"]
protected = [".github/**"]
approval_ttl_seconds = 86400

[defaults.limits]
max_calls_total = 8
max_elapsed_seconds = 3600
max_review_rounds = 2
block_on_unknown_cost = true
estimated_cost_stop_usd = 5.0

[defaults.limits.max_calls_per_kind]
design = 2
review = 3

[repos."SeoYeonn05/Career-Radar"]
allow = ["src/career_radar/**"]

[repos."SeoYeonn05/Career-Radar".limits]
max_calls_total = 4
"""


def parse(text: str) -> tc.Config:
    return tc.parse_config(tomllib.loads(text))


def reason_of(call) -> str:
    with pytest.raises(tc.ConfigError) as info:
        call()
    return info.value.reason


def write_config(base: Path, text: str | bytes, mode: int = 0o600) -> Path:
    path = base / "config.toml"
    path.write_bytes(text.encode() if isinstance(text, str) else text)
    os.chmod(path, mode)
    return path


@pytest.fixture
def base(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir(mode=0o700)
    os.chmod(path, 0o700)
    return path


# --- parsing and merging ----------------------------------------------------------------------------


def test_a_good_config_gives_complete_settings_with_the_repo_override() -> None:
    settings = parse(GOOD).settings_for(REPO)
    assert settings.allow == ("src/career_radar/**",)  # the repository key replaces the default
    assert settings.protected == (".github/**",)  # not overridden: the default stays
    assert settings.approval_ttl_seconds == 86400
    limits = settings.limits
    assert isinstance(limits, Limits)
    assert limits.max_calls_total == 4  # overridden key by key ...
    assert limits.max_elapsed_seconds == 3600  # ... the rest comes from the defaults
    assert dict(limits.max_calls_per_kind) == {"design": 2, "review": 3}
    assert limits.block_on_unknown_cost is True and limits.estimated_cost_stop_usd == 5.0


def test_repository_lookup_is_case_insensitive_and_other_repos_get_the_defaults() -> None:
    config = parse(GOOD)
    assert config.settings_for("seoyeonn05/CAREER-RADAR").allow == ("src/career_radar/**",)
    other = config.settings_for("someone/else")
    assert other.allow == ("src/**", "tests/**") and other.limits.max_calls_total == 8


def test_max_calls_per_kind_is_replaced_as_a_whole() -> None:
    text = GOOD + '\n[repos."SeoYeonn05/Career-Radar".limits.max_calls_per_kind]\ndesign = 1\n'
    assert dict(parse(text).settings_for(REPO).limits.max_calls_per_kind) == {"design": 1}


def test_estimated_cost_stop_is_optional() -> None:
    text = GOOD.replace("estimated_cost_stop_usd = 5.0\n", "")
    assert parse(text).settings_for(REPO).limits.estimated_cost_stop_usd is None


def test_an_empty_config_has_no_defaults_and_refuses_to_produce_settings() -> None:
    assert reason_of(lambda: tc.Config.empty().settings_for(REPO)) == "missing_required"


@pytest.mark.parametrize(
    "removed",
    ["max_calls_total = 8\n", "max_elapsed_seconds = 3600\n", "max_review_rounds = 2\n",
     "block_on_unknown_cost = true\n", 'allow = ["src/**", "tests/**"]\n'],
)
def test_there_are_no_built_in_budgets_so_each_missing_required_value_is_an_error(removed: str) -> None:
    text = GOOD.replace(removed, "").replace('[repos."SeoYeonn05/Career-Radar"]\nallow = ["src/career_radar/**"]\n', "")
    text = text.replace('[repos."SeoYeonn05/Career-Radar".limits]\nmax_calls_total = 4\n', "")
    assert reason_of(lambda: parse(text).settings_for(REPO)) == "missing_required"


NO_TTL = GOOD.replace("approval_ttl_seconds = 86400\n", "")


def test_the_approval_ttl_is_optional_and_is_never_defaulted() -> None:
    assert NO_TTL != GOOD
    settings = parse(NO_TTL).settings_for(REPO)
    assert settings.approval_ttl_seconds is None  # no invented lifetime
    assert settings.limits.max_calls_total == 4 and settings.allow == ("src/career_radar/**",)  # the rest is intact


def test_a_repository_may_set_the_ttl_that_the_defaults_leave_out() -> None:
    text = NO_TTL.replace('allow = ["src/career_radar/**"]\n', 'allow = ["src/career_radar/**"]\napproval_ttl_seconds = 600\n')
    config = parse(text)
    assert config.settings_for(REPO).approval_ttl_seconds == 600
    assert config.settings_for("someone/else").approval_ttl_seconds is None


def test_a_missing_ttl_does_not_hide_other_missing_values() -> None:
    assert reason_of(lambda: parse("version = 1\n").settings_for(REPO)) == "missing_required"
    no_limits = 'version = 1\n[defaults]\nallow = ["src/**"]\n'  # a TTL being absent must not make this look valid
    assert reason_of(lambda: parse(no_limits).settings_for(REPO)) == "missing_required"


def test_an_approval_cannot_be_recorded_without_a_ttl() -> None:
    from datetime import UTC, datetime

    from career_radar.bridge import task_record as tr

    settings = parse(NO_TTL).settings_for(REPO)
    with pytest.raises(tr.TaskRecordError) as info:
        tr.new_approval(
            now=datetime(2026, 12, 11, tzinfo=UTC), design_digest="sha256:" + "a" * 64,
            config_digest=tc.config_digest(settings), limits=settings.limits, allow=list(settings.allow),
            protected=list(settings.protected), ttl_seconds=settings.approval_ttl_seconds,
        )
    assert info.value.reason == "ttl_required"


def test_the_digest_with_and_without_a_ttl_differs_and_is_stable() -> None:
    without = digest_of(NO_TTL)
    assert without == digest_of(NO_TTL) and without != digest_of(GOOD)
    assert digest_of(NO_TTL.replace("max_calls_total = 8", "max_calls_total = 9"), "someone/else") != digest_of(
        NO_TTL, "someone/else"
    )  # the other settings still change the digest when there is no TTL


def test_missing_per_kind_limits_are_an_error_too() -> None:
    text = GOOD.replace("[defaults.limits.max_calls_per_kind]\ndesign = 2\nreview = 3\n", "")
    assert reason_of(lambda: parse(text).settings_for("someone/else")) == "missing_required"


def test_an_empty_allow_list_is_missing() -> None:
    text = GOOD.replace('allow = ["src/**", "tests/**"]', "allow = []").replace(
        '[repos."SeoYeonn05/Career-Radar"]\nallow = ["src/career_radar/**"]\n', ""
    )
    assert reason_of(lambda: parse(text).settings_for(REPO)) == "missing_required"


@pytest.mark.parametrize("version", [None, True, "1", 1.0, 0, -1])
def test_the_version_must_be_the_integer_one(version) -> None:
    data: dict = {} if version is None else {"version": version}
    assert reason_of(lambda: tc.parse_config(data)) in {"bad_version"}


@pytest.mark.parametrize("version", [2, 10, 2**40])
def test_a_future_version_is_refused_with_its_own_reason(version: int) -> None:
    assert reason_of(lambda: tc.parse_config({"version": version, "anything": 1})) == "future_version"


def test_a_config_must_be_a_table() -> None:
    assert reason_of(lambda: tc.parse_config([])) == "bad_value"


@pytest.mark.parametrize(
    "addition",
    [
        "auto_merge = true\n",
        "auto_implement = true\n",
        "auto_test = true\n",
        "auto_publish = true\n",
        "[defaults]\nauto_merge = true\n",
        "[defaults]\nauto_publish = true\n",
        "[defaults.limits]\nauto_merge = true\n",
        "[defaults.limits]\nmax_cost = 5\n",
        "[defaults]\nallwo = ['src/**']\n",
        '[repos."a/b"]\nauto_merge = true\n',
        '[repos."a/b".limits]\nbudget = 1\n',
        "[surprise]\nx = 1\n",
    ],
)
def test_unknown_keys_including_auto_merge_are_rejected_everywhere(addition: str) -> None:
    assert reason_of(lambda: parse("version = 1\n" + addition)) == "unknown_key"


def test_an_unknown_key_is_rejected_even_when_the_rest_is_valid() -> None:
    assert reason_of(lambda: parse(GOOD + "\n[defaults.extra]\nx = 1\n")) == "unknown_key"


@pytest.mark.parametrize(
    "addition",
    [
        "[defaults]\nallow = 'src/**'\n",
        "[defaults]\nallow = [1]\n",
        "[defaults]\nallow = ['']\n",
        "[defaults]\nprotected = 5\n",
        "[defaults]\napproval_ttl_seconds = 0\n",
        "[defaults]\napproval_ttl_seconds = true\n",
        "[defaults]\napproval_ttl_seconds = 1.5\n",
        "[defaults]\napproval_ttl_seconds = '60'\n",
        f"[defaults]\napproval_ttl_seconds = {2**53}\n",
        "[defaults.limits]\nmax_calls_total = true\n",
        "[defaults.limits]\nmax_calls_total = -1\n",
        "[defaults.limits]\nmax_calls_total = 1.0\n",
        "[defaults.limits]\nmax_elapsed_seconds = '5'\n",
        "[defaults.limits]\nblock_on_unknown_cost = 1\n",
        "[defaults.limits]\nblock_on_unknown_cost = 'true'\n",
        "[defaults.limits]\nestimated_cost_stop_usd = true\n",
        "[defaults.limits]\nestimated_cost_stop_usd = 'x'\n",
        "[defaults.limits]\nestimated_cost_stop_usd = 0\n",
        "[defaults.limits]\nestimated_cost_stop_usd = -1.5\n",
        "[defaults.limits]\nestimated_cost_stop_usd = nan\n",
        "[defaults.limits]\nestimated_cost_stop_usd = inf\n",
        "[defaults.limits]\nmax_calls_per_kind = 3\n",
        "[defaults.limits.max_calls_per_kind]\nDesign = 1\n",
        "[defaults.limits.max_calls_per_kind]\n'bad kind' = 1\n",
        "[defaults.limits.max_calls_per_kind]\ndesign = true\n",
        "[defaults.limits.max_calls_per_kind]\ndesign = -1\n",
        "[defaults]\nlimits = 5\n",
        "defaults = 5\n",
        "repos = 5\n",
        '[repos]\n"a/b" = 5\n',
    ],
)
def test_wrong_types_and_ranges_are_rejected(addition: str) -> None:
    assert reason_of(lambda: parse("version = 1\n" + addition)) == "bad_value"


@pytest.mark.parametrize("pattern", ["../escape", "/absolute", "a/../b", "src/***", "a//b", "~/x", "[a]/x", "!x", "**/../x"])
def test_bad_glob_patterns_are_rejected_using_the_scope_rules(pattern: str) -> None:
    for key in ("allow", "protected"):
        data = {"version": 1, "defaults": {key: [pattern]}}
        assert reason_of(lambda data=data: tc.parse_config(data)) == "bad_pattern"


def test_too_many_or_too_long_patterns_are_rejected() -> None:
    too_many = {"version": 1, "defaults": {"allow": [f"d{i}/**" for i in range(101)]}}
    too_long = {"version": 1, "defaults": {"allow": ["a" * 257]}}
    assert reason_of(lambda: tc.parse_config(too_many)) == "bad_value"
    assert reason_of(lambda: tc.parse_config(too_long)) == "bad_value"


@pytest.mark.parametrize("name", ["not-a-repo", "a/b/c", "../x", ""])
def test_bad_repository_names_in_the_file_are_rejected(name: str) -> None:
    assert reason_of(lambda: tc.parse_config({"version": 1, "repos": {name: {}}})) == "bad_repo"


def test_the_same_repository_twice_with_different_case_is_rejected() -> None:
    text = 'version = 1\n[repos."A/B"]\nallow = ["x/**"]\n[repos."a/b"]\nallow = ["y/**"]\n'
    assert reason_of(lambda: parse(text)) == "duplicate_repo"


def test_settings_for_rejects_a_bad_repository_name() -> None:
    assert reason_of(lambda: parse(GOOD).settings_for("nonsense")) == "bad_repo"


# --- loading the file ----------------------------------------------------------------------------------


def test_a_missing_base_or_file_gives_an_empty_config(tmp_path: Path, base: Path) -> None:
    assert tc.load_config(tmp_path / "does-not-exist") == tc.Config.empty()
    assert tc.load_config(base) == tc.Config.empty()


def test_a_good_file_is_loaded(base: Path) -> None:
    write_config(base, GOOD)
    assert tc.load_config(base).settings_for(REPO).limits.max_calls_total == 4


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o660, 0o666, 0o400, 0o700, 0o604])
def test_the_file_mode_must_be_exactly_0600(base: Path, mode: int) -> None:
    write_config(base, GOOD, mode)
    assert reason_of(lambda: tc.load_config(base)) == "bad_mode"


def test_a_file_owned_by_someone_else_is_refused(base: Path) -> None:
    write_config(base, GOOD)
    assert reason_of(lambda: tc.load_config(base, uid=os.geteuid() + 1)) in {"wrong_owner"}


def test_a_symlinked_config_is_refused(base: Path, tmp_path: Path) -> None:
    real = tmp_path / "real.toml"
    real.write_text(GOOD)
    os.chmod(real, 0o600)
    (base / "config.toml").symlink_to(real)
    assert reason_of(lambda: tc.load_config(base)) == "symlink"


def test_a_hard_linked_config_is_refused(base: Path, tmp_path: Path) -> None:
    path = write_config(base, GOOD)
    os.link(path, tmp_path / "alias.toml")
    assert reason_of(lambda: tc.load_config(base)) == "hardlinked"


def test_a_config_over_64_kib_is_refused(base: Path) -> None:
    write_config(base, "# " + "x" * tc.MAX_CONFIG_BYTES + "\nversion = 1\n")
    assert reason_of(lambda: tc.load_config(base)) == "too_large"


def test_invalid_utf8_and_invalid_toml_are_refused(base: Path) -> None:
    write_config(base, b"version = 1\n# \xff\xfe\n")
    assert reason_of(lambda: tc.load_config(base)) == "bad_utf8"
    write_config(base, "version = = 1")
    assert reason_of(lambda: tc.load_config(base)) == "bad_toml"
    write_config(base, "version = 1\nversion = 2\n")  # duplicate keys are a TOML error
    assert reason_of(lambda: tc.load_config(base)) == "bad_toml"


def test_an_unsupported_platform_is_a_config_error_not_a_safe_fs_error(
    base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from career_radar.bridge import safe_fs

    def unsupported() -> None:
        raise safe_fs.SafeFsError("unsupported_platform", "injected")

    monkeypatch.setattr(safe_fs, "check_supported", unsupported)
    assert reason_of(lambda: tc.load_config(base)) == "unsupported_platform"


def test_absurdly_deep_toml_is_refused_without_leaking_recursionerror(base: Path) -> None:
    write_config(base, "version = 1\nx = " + "[" * 20000 + "]" * 20000 + "\n")
    # either the parser gives up (bad_toml) or it copes and the unknown key is refused; never a crash
    assert reason_of(lambda: tc.load_config(base)) in {"bad_toml", "unknown_key"}


def test_a_world_writable_base_directory_is_refused(base: Path) -> None:
    write_config(base, GOOD)
    os.chmod(base, 0o777)
    assert reason_of(lambda: tc.load_config(base)) == "bad_mode"


def test_loading_does_not_modify_the_file_or_create_anything(base: Path) -> None:
    path = write_config(base, GOOD)
    before = (path.read_bytes(), os.stat(path).st_mtime_ns)
    tc.load_config(base)
    assert (path.read_bytes(), os.stat(path).st_mtime_ns) == before
    assert [p.name for p in base.iterdir()] == ["config.toml"]


def test_the_default_location_is_below_the_home_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "fakehome"
    (home / ".career-radar").mkdir(parents=True, mode=0o700)
    os.chmod(home / ".career-radar", 0o700)
    write_config(home / ".career-radar", GOOD)
    monkeypatch.setenv("HOME", str(home))
    assert tc.load_config().settings_for(REPO).approval_ttl_seconds == 86400


# --- the digest ----------------------------------------------------------------------------------------


def digest_of(text: str, repo: str = REPO) -> str:
    return tc.config_digest(parse(text).settings_for(repo))


def test_the_digest_has_the_sha256_form_and_is_stable() -> None:
    value = digest_of(GOOD)
    assert value.startswith("sha256:") and len(value) == len("sha256:") + 64
    assert digest_of(GOOD) == value


def test_formatting_comments_and_pattern_order_do_not_change_the_digest() -> None:
    reordered = (
        "# a comment\nversion=1\n"
        '[defaults]\nprotected=[".github/**"]\nallow=["tests/**","src/**","src/**"]\napproval_ttl_seconds=86400\n'
        "[defaults.limits]\nblock_on_unknown_cost=true\nmax_review_rounds=2\nmax_elapsed_seconds=3600\n"
        "max_calls_total=8\nestimated_cost_stop_usd=5\n"
        "[defaults.limits.max_calls_per_kind]\nreview=3\ndesign=2\n"
    )
    assert digest_of(reordered, "someone/else") == digest_of(GOOD, "someone/else")
    # the repository table's key spelling does not matter either
    one = digest_of(GOOD.replace('"SeoYeonn05/Career-Radar"', '"seoyeonn05/career-radar"'))  # both tables
    assert one == digest_of(GOOD)


def test_where_a_value_was_written_does_not_matter() -> None:
    inherited = parse(GOOD).settings_for(REPO)
    explicit_text = GOOD.replace(
        '[repos."SeoYeonn05/Career-Radar"]\nallow = ["src/career_radar/**"]\n',
        '[repos."SeoYeonn05/Career-Radar"]\nallow = ["src/career_radar/**"]\nprotected = [".github/**"]\napproval_ttl_seconds = 86400\n',
    )
    assert tc.config_digest(inherited) == digest_of(explicit_text)


def test_an_integer_and_a_float_stop_value_are_the_same_setting() -> None:
    assert digest_of(GOOD.replace("estimated_cost_stop_usd = 5.0", "estimated_cost_stop_usd = 5")) == digest_of(GOOD)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("max_calls_total = 8", "max_calls_total = 9"),
        ("max_elapsed_seconds = 3600", "max_elapsed_seconds = 3601"),
        ("max_review_rounds = 2", "max_review_rounds = 1"),
        ("block_on_unknown_cost = true", "block_on_unknown_cost = false"),
        ("estimated_cost_stop_usd = 5.0", "estimated_cost_stop_usd = 5.5"),
        ("design = 2", "design = 1"),
        ("approval_ttl_seconds = 86400", "approval_ttl_seconds = 86401"),
        ('protected = [".github/**"]', 'protected = [".github/**", "docs/**"]'),
        ('allow = ["src/career_radar/**"]', 'allow = ["src/career_radar/**", "docs/**"]'),
    ],
)
def test_every_meaningful_change_changes_the_digest(old: str, new: str) -> None:
    changed = GOOD.replace(old, new)
    assert changed != GOOD
    # a repository-level override of max_calls_total hides the default, so compare a repo without overrides too
    assert digest_of(changed) != digest_of(GOOD) or digest_of(changed, "someone/else") != digest_of(GOOD, "someone/else")


def test_removing_the_optional_stop_value_changes_the_digest() -> None:
    assert digest_of(GOOD.replace("estimated_cost_stop_usd = 5.0\n", "")) != digest_of(GOOD)


def test_the_digest_depends_on_the_repository() -> None:
    config = parse(GOOD)
    assert tc.config_digest(config.settings_for("a/b")) != tc.config_digest(config.settings_for("c/d"))
    assert tc.config_digest(config.settings_for("A/B")) == tc.config_digest(config.settings_for("a/b"))


def test_the_digest_can_be_used_in_an_approval() -> None:
    from datetime import UTC, datetime

    from career_radar.bridge import task_record as tr

    settings = parse(GOOD).settings_for(REPO)
    approval = tr.new_approval(
        now=datetime(2026, 12, 11, tzinfo=UTC), design_digest="sha256:" + "a" * 64,
        config_digest=tc.config_digest(settings), limits=settings.limits, allow=list(settings.allow),
        protected=list(settings.protected), ttl_seconds=settings.approval_ttl_seconds,
    )
    assert approval.config_digest == tc.config_digest(settings)
