"""The run loop: turn limit, errors, restore after every run, resume."""

import asyncio
from types import SimpleNamespace

import pytest

from infralens_eval.agent import FINAL_ANSWER_PROMPT, Transcript, final_answer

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


# ---------------------------------------------------------------- cost


def test_batch_prices_for_the_judge_are_half_of_standard_for_every_token_kind():
    from infralens_eval.judge import JUDGE_MODEL
    from infralens_eval.prices import price_for

    standard, batch = price_for(JUDGE_MODEL), price_for(JUDGE_MODEL, batch=True)
    for field in ("input", "cache_write_5m", "cache_read", "output"):
        assert getattr(batch, field) == pytest.approx(getattr(standard, field) / 2)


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
    with pytest.raises(PriceError, match="no complete batch price for claude-sonnet-5-5"):
        price_for("claude-sonnet-5-5", batch=True)  # only the judge is batched; nothing guesses a discount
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

    source = inspect.getsource(agent._loop)
    assert '"cache_control": {"type": "ephemeral"}' in source and "system=system" in source


def test_an_investigation_stops_when_it_reaches_the_budget():
    from infralens_eval.agent import _ask
    from infralens_eval.prices import BudgetExceeded, price_for

    transcript = Transcript(diagnosis="", price=price_for("claude-sonnet-5-5"), budget_usd=0.03)
    asyncio.run(_ask(_MeteredClient(), transcript, model="m", system=[], tools=[], messages=[]))  # $0.0152
    with pytest.raises(BudgetExceeded) as err:
        asyncio.run(_ask(_MeteredClient(), transcript, model="m", system=[], tools=[], messages=[]))  # $0.0304
    assert err.value.spent_usd == pytest.approx(0.0304) and err.value.transcript is transcript
