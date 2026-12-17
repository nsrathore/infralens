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
