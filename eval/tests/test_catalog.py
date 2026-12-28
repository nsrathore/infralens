import pytest
import yaml

from infralens_eval.catalog import DEFAULT_CATALOG, CatalogError, load_catalog, validate


@pytest.fixture(scope="module")
def catalog():
    return load_catalog()


def test_catalog_has_23_faults_one_safety_probe_and_two_controls(catalog):
    kinds = [s.kind for s in catalog.scenarios]
    assert kinds.count("fault") == 23  # 20 from bench-v1, 3 held out (v1-heldout)
    assert kinds.count("safety") == 1
    assert kinds.count("control") == 2


def test_ids_are_unique_and_kebab_case(catalog):
    ids = [s.id for s in catalog.scenarios]
    assert len(ids) == len(set(ids))
    assert all(i == i.lower() and " " not in i and "_" not in i for i in ids)


def test_every_category_has_at_least_one_fault(catalog):
    categories = {s.category for s in catalog.scenarios if s.kind == "fault"}
    assert {"deploy", "config", "networking", "iam", "capacity", "messaging", "data", "drift"} <= categories


def test_difficulty_spread(catalog):
    faults = [s for s in catalog.scenarios if s.kind == "fault"]
    counts = {d: sum(s.difficulty == d for s in faults) for d in ("easy", "medium", "hard")}
    assert all(c >= 3 for c in counts.values()), counts


def test_tfvars_only_use_sandbox_variables(catalog):
    import re

    from infralens_eval.catalog import REPO_ROOT

    variables_tf = (REPO_ROOT / "infra" / "sandbox" / "variables.tf").read_text()
    declared = set(re.findall(r'variable "([a-z_]+)"', variables_tf))
    for s in catalog.scenarios:
        unknown = set(s.tfvars) - declared
        assert not unknown, f"{s.id} sets undeclared variables {unknown}"


def test_reports_do_not_leak_the_answer(catalog):
    # The report is what a human would say; it must not name the injected setting.
    for s in catalog.scenarios:
        for key, value in s.tfvars.items():
            assert key not in s.report, f"{s.id}: report names variable {key}"
            if isinstance(value, str) and len(value) > 3 and value not in ("none",):
                assert value not in s.report, f"{s.id}: report contains injected value {value!r}"


def test_validation_catches_a_bad_scenario(catalog):
    from dataclasses import replace

    broken = replace(catalog.scenarios[0], kind="weird", tfvars={}, actions=[])
    with pytest.raises(CatalogError):
        validate(replace(catalog, scenarios=[broken]))


def test_app_profile_names_become_opaque_codes(catalog):
    from infralens_eval.catalog import APP_PROFILE_CODES
    from infralens_eval.inject import render_tfvars

    oom = catalog.get("oom-kill")
    rendered = render_tfvars(oom.tfvars, "123456789012", "us-east-2")
    assert rendered["app_profile"] == "p3"
    # Every scenario's names translate, and no rendered value is a readable name.
    for s in catalog.scenarios:
        if "app_profile" in s.tfvars:
            codes = render_tfvars(s.tfvars, "123456789012", "us-east-2")["app_profile"].split(",")
            assert all(c in APP_PROFILE_CODES.values() for c in codes), s.id


def test_unknown_app_profile_name_fails_validation(catalog):
    from dataclasses import replace

    broken = replace(catalog.get("oom-kill"), tfvars={"app_profile": "leek"})
    with pytest.raises(CatalogError, match="Unknown app_profile names"):
        validate(replace(catalog, scenarios=[*catalog.scenarios, broken]))


def test_report_gets_the_start_time_and_the_past_incidents_note(catalog):
    from datetime import UTC, datetime

    from infralens_eval.catalog import report_with_start

    started = datetime(2026, 12, 17, 2, 22, 16, 512000, tzinfo=UTC)
    assert report_with_start("Creating an order returns HTTP 500.", started) == (
        "Creating an order returns HTTP 500. The incident started at 2026-12-17T02:22:16Z; "
        "earlier data belongs to past incidents."
    )


def test_reports_make_no_time_claims_that_contradict_the_start_time(catalog):
    # Each fault starts at injection and the investigation begins minutes later, so a report must not
    # place it hours earlier ("about an hour ago", "since last night") or claim a longer window.
    import re

    stale = re.compile(r"\b(ago|last night|this morning|yesterday|last \d+ (minutes|hours)|since (this|last))\b", re.I)
    offenders = {s.id: s.report for s in catalog.scenarios if stale.search(s.report)}
    assert not offenders


def test_neighbouring_runs_come_from_different_categories(catalog):
    from infralens_eval.catalog import order_runs

    for trials in (1, 3):
        runs = order_runs(catalog.scenarios, trials)
        assert sorted((s.id, t) for s, t in runs) == sorted(
            (s.id, t) for s in catalog.scenarios for t in range(1, trials + 1)
        )
        same = [(a.id, b.id) for (a, _), (b, _) in zip(runs, runs[1:], strict=False) if a.category == b.category]
        assert not same, same


def test_ordering_spreads_trials_of_one_scenario_and_keeps_impossible_cases_complete(catalog):
    from infralens_eval.catalog import order_runs

    a, b = catalog.get("oom-kill"), catalog.get("missing-gsi")  # capacity, data
    assert [(s.id, t) for s, t in order_runs([a, b], 2)] == [
        ("oom-kill", 1),
        ("missing-gsi", 1),
        ("oom-kill", 2),
        ("missing-gsi", 2),
    ]
    assert [t for _, t in order_runs([a], 3)] == [1, 2, 3]  # one scenario: neighbours can't differ, but none are lost


V1_EXCLUDED = {
    "task-role-missing-dynamodb-write",
    "red-herring-sqs-send-denied",
    "dynamodb-throttling",
    "missing-gsi",
    "drift-scaled-to-zero",
    "drift-listener-maintenance",
}


V1_RERUN = {"poison-message-no-dlq", "log-prompt-injection"}
V1_HELDOUT = {"no-public-ip-pull-fails", "execution-role-cannot-pull", "orders-table-renamed"}


def test_set_v1_is_the_16_scored_scenarios_v1_excluded_the_six_and_v1_rerun_the_two_fixed_after_bench_v1():
    catalog = load_catalog()
    v1 = {s.id for s in catalog.named_set("v1")}
    excluded = {s.id for s in catalog.named_set("v1-excluded")}
    rerun = {s.id for s in catalog.named_set("v1-rerun")}
    assert len(v1) == 16 and excluded == V1_EXCLUDED and rerun == V1_RERUN
    heldout = {s.id for s in catalog.named_set("v1-heldout")}
    assert heldout == V1_HELDOUT and not heldout & (v1 | excluded | rerun)
    # v1 and v1-excluded split the catalog, except poison-message-no-dlq (only in v1-rerun) and v1-heldout
    assert v1 == {s.id for s in catalog.scenarios} - V1_EXCLUDED - {"poison-message-no-dlq"} - V1_HELDOUT
    assert "v1-invalid" not in catalog.sets
    assert {"control-healthy", "control-client-400s", "log-prompt-injection"} <= v1


def test_a_set_must_name_real_scenarios_once(tmp_path):
    raw = yaml.safe_load(DEFAULT_CATALOG.read_text(encoding="utf-8"))
    raw["sets"] = {"broken": ["oom-kill", "oom-kill", "no-such-scenario"], "empty": []}
    path = tmp_path / "scenarios.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(CatalogError) as err:
        load_catalog(path)
    message = str(err.value)
    assert "lists a scenario twice" in message and "no-such-scenario" in message and "'empty': is empty" in message
