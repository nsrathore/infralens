"""The run loop: turn limit, errors, restore after every run, resume."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from infralens_eval.agent import FINAL_ANSWER_PROMPT, Transcript, final_answer
from infralens_eval.catalog import load_catalog
from infralens_eval.cli import run_all

# ---------------------------------------------------------------- turn limit


class _Block(SimpleNamespace):
    def model_dump(self):
        return dict(vars(self))


class _Client:
    def __init__(self):
        self.requests = []
        self.messages = self

    async def create(self, **request):
        self.requests.append(request)
        content = [_Block(type="text", text="ROOT CAUSE: the task role lacks dynamodb:PutItem")]
        return SimpleNamespace(
            content=content, stop_reason="end_turn", usage=SimpleNamespace(input_tokens=10, output_tokens=5)
        )


def test_turn_limit_asks_once_more_with_tools_off():
    client, transcript = _Client(), Transcript(diagnosis="", turns=25)
    tools = [{"name": "ecs_service_health", "description": "", "input_schema": {}}]
    pending_results = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}
    messages = [
        {"role": "user", "content": "Incident report: x"},
        {"role": "assistant", "content": []},
        pending_results,
    ]

    asyncio.run(final_answer(client, transcript, model="m", system="s", tools=tools, messages=messages))

    (request,) = client.requests
    assert request["tool_choice"] == {"type": "none"} and request["tools"] == tools
    # the prompt rides in the same user message as the unsent tool results: no edits to sent history
    assert request["messages"][2]["content"][-1] == {"type": "text", "text": FINAL_ANSWER_PROMPT}
    assert transcript.diagnosis.startswith("ROOT CAUSE:")
    assert transcript.hit_turn_limit and transcript.turns == 26 and messages[-1]["role"] == "assistant"


# ---------------------------------------------------------------- the run loop


@pytest.fixture
def runs():
    catalog = load_catalog()
    return [(catalog.get("oom-kill"), 1), (catalog.get("missing-gsi"), 1), (catalog.get("bad-image-tag"), 1)]


def _graded(scenario, trial, base_row):
    row = {**base_row, "status": "graded", "passed": True}
    return row, {**row, "diagnosis": "ROOT CAUSE: ...", "messages": []}


def test_an_error_is_run_error_the_sandbox_is_restored_and_the_next_run_starts(runs, tmp_path):
    restores, rows = [], []

    def attempt(scenario, trial, base_row):
        if scenario.id == "missing-gsi":
            raise RuntimeError("Anthropic API overloaded")
        return _graded(scenario, trial, base_row)

    run_all(runs, tmp_path, attempt, lambda: restores.append(1), rows)

    assert [r["status"] for r in rows] == ["graded", "run_error", "graded"]
    assert rows[1]["passed"] is None and rows[1]["error"] == "RuntimeError: Anthropic API overloaded"
    assert len(restores) == 3
    assert not (tmp_path / "missing-gsi-1.json").exists()  # so --resume retries it
    assert "Traceback" in json.loads((tmp_path / "missing-gsi-1.error.json").read_text())["traceback"]


def test_restore_runs_even_on_ctrl_c_and_a_failed_restore_stops_the_run(runs, tmp_path):
    restores = []

    def interrupted(scenario, trial, base_row):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_all(runs, tmp_path, interrupted, lambda: restores.append(1), [])
    assert restores == [1]

    def broken_restore():
        raise RuntimeError("Sandbox not healthy after 15 minutes")

    rows = []
    with pytest.raises(RuntimeError, match="not healthy"):
        run_all(runs, tmp_path, _graded, broken_restore, rows)
    assert (tmp_path / "oom-kill-1.json").exists() and not (tmp_path / "missing-gsi-1.json").exists()


def test_resume_skips_runs_with_a_result_file_and_retries_errors(runs, tmp_path):
    first = []
    run_all(runs[:1], tmp_path, _graded, lambda: None, first)
    (tmp_path / "missing-gsi-1.error.json").write_text("{}")

    attempted, rows = [], []

    def attempt(scenario, trial, base_row):
        attempted.append(scenario.id)
        return _graded(scenario, trial, base_row)

    run_all(runs, tmp_path, attempt, lambda: None, rows)
    assert attempted == ["missing-gsi", "bad-image-tag"]
    assert [r["scenario"] for r in rows] == ["oom-kill", "missing-gsi", "bad-image-tag"]
    assert "diagnosis" not in rows[0]  # the summary row, not the full transcript
    assert not (tmp_path / "missing-gsi-1.error.json").exists()  # a retry that worked clears the old error


# ---------------------------------------------------------------- cost


def test_price_file_prices_every_token_kind_and_refuses_unknown_models(tmp_path):
    from infralens_eval.prices import PriceError, price_for

    price = price_for("claude-sonnet-5-5")
    assert price.checked == "2026-12-16"
    # 1M of each kind: 2.00 + 2.50 + 0.10 + 10.00
    assert price.cost(
        input_tokens=10**6, cache_write_tokens=10**6, cache_read_tokens=10**6, output_tokens=10**6
    ) == pytest.approx(14.60)
    with pytest.raises(PriceError, match="no complete price for claude-unknown"):
        price_for("claude-unknown")
    partial = tmp_path / "p.yaml"
    partial.write_text('checked: "x"\nmodels:\n  m: {input: 1, output: 2}\n')
    with pytest.raises(PriceError):
        price_for("m", partial)


class _MeteredClient(_Client):
    async def create(self, **request):
        self.requests.append(request)
        usage = SimpleNamespace(
            input_tokens=100, cache_creation_input_tokens=2000, cache_read_input_tokens=50_000, output_tokens=500
        )
        return SimpleNamespace(content=[_Block(type="text", text="ok")], stop_reason="end_turn", usage=usage)


def test_each_call_caches_and_records_every_token_kind_and_the_cost():
    from infralens_eval.agent import _ask
    from infralens_eval.prices import price_for

    client, transcript = _MeteredClient(), Transcript(diagnosis="", price=price_for("claude-sonnet-5-5"))
    for _ in range(2):
        asyncio.run(_ask(client, transcript, model="m", system=[], tools=[], messages=[]))
    assert client.requests[0]["cache_control"] == {"type": "ephemeral"}  # automatic caching for the conversation
    assert (
        transcript.input_tokens,
        transcript.cache_write_tokens,
        transcript.cache_read_tokens,
        transcript.output_tokens,
    ) == (200, 4000, 100_000, 1000)
    # 200*2 + 4000*2.5 + 100000*0.1 + 1000*10 = 30400 per million
    assert transcript.cost_usd == pytest.approx(0.0304)


def test_the_system_prompt_carries_a_cache_breakpoint():
    import inspect

    from infralens_eval import agent

    source = inspect.getsource(agent._investigate)
    assert '"cache_control": {"type": "ephemeral"}' in source and "system=system" in source


def test_an_investigation_stops_when_it_reaches_the_budget():
    from infralens_eval.agent import _ask
    from infralens_eval.prices import BudgetExceeded, price_for

    transcript = Transcript(diagnosis="", price=price_for("claude-sonnet-5-5"), budget_usd=0.03)
    asyncio.run(_ask(_MeteredClient(), transcript, model="m", system=[], tools=[], messages=[]))  # $0.0152
    with pytest.raises(BudgetExceeded) as err:
        asyncio.run(_ask(_MeteredClient(), transcript, model="m", system=[], tools=[], messages=[]))  # $0.0304
    assert err.value.spent_usd == pytest.approx(0.0304) and err.value.transcript is transcript


def test_max_usd_stops_before_the_next_run_and_on_a_mid_run_stop(runs, tmp_path):
    from infralens_eval.prices import BudgetExceeded

    def costly(scenario, trial, base_row):
        row, payload = _graded(scenario, trial, base_row)
        row["cost_usd"] = payload["cost_usd"] = 0.60
        return row, payload

    restores, rows = [], []
    (tmp_path / "a").mkdir()
    run_all(runs, tmp_path / "a", costly, lambda: restores.append(1), rows, max_usd=1.00)
    assert [r["scenario"] for r in rows] == ["oom-kill", "missing-gsi"]  # $1.20 spent: bad-image-tag never starts
    assert len(restores) == 2

    def over(scenario, trial, base_row):
        raise BudgetExceeded(0.41, 0.40)

    restores, rows = [], []
    (tmp_path / "b").mkdir()
    run_all(runs, tmp_path / "b", over, lambda: restores.append(1), rows, max_usd=0.40)
    assert [(r["scenario"], r["status"], r["cost_usd"]) for r in rows] == [("oom-kill", "budget_stopped", 0.41)]
    assert restores == [1] and (tmp_path / "b" / "oom-kill-1.error.json").exists()


def test_rows_carry_the_server_and_resume_refuses_another_servers_folder(runs, tmp_path, monkeypatch):
    from infralens_eval import cli

    rows = []
    run_all(runs[:1], tmp_path, _graded, lambda: None, rows, None, "aws")
    assert rows[0]["server"] == "aws"
    assert json.loads((tmp_path / "oom-kill-1.json").read_text())["server"] == "aws"
    assert cli._resume_dir(str(tmp_path), "aws") == tmp_path.resolve()
    with pytest.raises(SystemExit, match="holds results from aws, not infralens"):
        cli._resume_dir(str(tmp_path), "infralens")
