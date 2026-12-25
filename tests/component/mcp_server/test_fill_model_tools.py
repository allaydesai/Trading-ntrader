"""``fill_model`` through ``submit_backtest``, ``validate_config`` and ``create_study``."""

import pytest
from mcp import Client

from src.mcp_server.server import build_server
from src.mcp_server.studies import lifecycle
from tests.component.mcp_server.test_job_tools import REQUEST, _call, ctx  # noqa: F401  # fixture

pytestmark = pytest.mark.component

STUDY = {
    "slug": "s",
    "title": "t",
    "hypothesis": "h",
    "strategy": "sma",
    "symbols": ["AAPL"],
    "in_sample_start": "2018-01-01",
    "in_sample_end": "2019-12-31",
    "out_of_sample_start": "2020-01-01",
    "out_of_sample_end": "2020-12-31",
}


async def test_the_tools_advertise_it_and_say_what_it_does(ctx):  # noqa: F811
    async with Client(build_server(ctx)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    for name in ("submit_backtest", "validate_config", "create_study"):
        assert "fill_model" in tools[name].input_schema["properties"], name
        assert "gap_aware" in tools[name].description, name


async def test_a_gap_aware_run_stores_and_resolves_it(ctx):  # noqa: F811
    request = {**REQUEST, "fill_model": "gap_aware"}
    async with Client(build_server(ctx)) as client:
        checked = await _call(client, "validate_config", request)
        submitted = await _call(client, "submit_backtest", request)
    assert checked["ok"] is True and submitted["ok"] is True, (checked, submitted)
    assert submitted["resolved"]["fill_model"] == "gap_aware"
    assert submitted["resolved"]["config_hash"] == checked["resolved"]["config_hash"]
    spec = ctx.runner.store.request(submitted["job_id"])["spec"]
    assert spec["fill_model"] == "gap_aware"


async def test_omitted_is_the_default_run(ctx):  # noqa: F811
    async with Client(build_server(ctx)) as client:
        plain = await _call(client, "submit_backtest", REQUEST)
        explicit = await _call(client, "validate_config", {**REQUEST, "fill_model": "default"})
    assert "fill_model" not in plain["resolved"]
    assert plain["resolved"]["config_hash"] == explicit["resolved"]["config_hash"]
    assert ctx.runner.store.request(plain["job_id"])["spec"]["fill_model"] == "default"


@pytest.mark.parametrize("extra", [{}, {"study": "no-such-study"}])
@pytest.mark.parametrize("bad", ["next_open", "GAP_AWARE", ""])
async def test_an_unknown_model_queues_nothing(ctx, bad, extra):  # noqa: F811
    async with Client(build_server(ctx)) as client:
        result = await _call(client, "submit_backtest", {**REQUEST, "fill_model": bad, **extra})
        assert result["ok"] is False
        assert result["error"]["code"] == "invalid_request"
        assert "fill_model" in result["error"]["message"]
        assert (await _call(client, "list_jobs"))["jobs"] == []


async def test_validate_config_refuses_an_unknown_model(ctx):  # noqa: F811
    async with Client(build_server(ctx)) as client:
        result = await _call(client, "validate_config", {**REQUEST, "fill_model": "next_open"})
    assert result["ok"] is False and result["error"]["code"] == "invalid_request"


async def test_create_study_passes_it_and_refuses_an_unknown_one(ctx, monkeypatch):  # noqa: F811
    seen = []
    monkeypatch.setattr(
        lifecycle, "create_study", lambda settings, spec: seen.append(spec.fill_model) or {}
    )
    async with Client(build_server(ctx)) as client:
        assert (await _call(client, "create_study", STUDY))["ok"] is True
        assert (await _call(client, "create_study", {**STUDY, "fill_model": "gap_aware"}))["ok"]
        refused = await _call(client, "create_study", {**STUDY, "fill_model": "next_open"})
    assert seen == ["default", "gap_aware"]
    assert refused["ok"] is False and refused["error"]["code"] == "invalid_study"
