"""A real managed Codex turn can use two Responses creates and reopen the same thread without native auth."""

import json
import os
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path

import httpx
import pytest
import yaml
from click.testing import CliRunner

from forge.cli.main import main
from forge.config.loader import (
    get_proxy_file_path,
    get_user_template_path,
    read_shipped_template,
)
from forge.core.paths import get_forge_home
from forge.core.telemetry.downstream import read_downstream_records
from forge.core.usage.ledger import read_usage_events
from forge.session.store import SessionStore
from tests.fixtures.proxy import allocate_ephemeral_port
from tests.integration.core.test_codex_session_start import (
    _init_git_repo,
    _register_parent,
    _write_planning_transcript,
)
from tests.integration.proxy.conftest import (
    _register_proxy_for_test,
    _start_proxy_subprocess,
)

pytestmark = [pytest.mark.integration, pytest.mark.slow]


_stub = import_module("scripts.experiments.openrouter.helpers.responses_stub")


@pytest.fixture
def start_responses_proxy(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    _init_git_repo(project)
    (project / ".forge").mkdir()
    (project / "fixture.txt").write_text(_stub.MARKER)
    planning = project / "plan.jsonl"
    _write_planning_transcript(planning)
    _register_parent(project, planning)
    monkeypatch.chdir(project)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    for var in ("CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(var, "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,::1")
    codex_home = Path(os.environ["CODEX_HOME"])
    (codex_home / "config.toml").write_text(
        'cli_auth_credentials_store="file"\ncheck_for_update_on_startup=false\n'
        "[analytics]\nenabled=false\n[feedback]\nenabled=false\n"
    )
    port = allocate_ephemeral_port()
    upstream = _stub.ResponsesStub(tmp_path / "capture")
    respond = upstream.respond

    def metered_response(method, url, body):
        status, mime, payload = respond(method, url, body)
        return status, mime, payload.replace(b'"input_tokens":', b'"cost":0.01,"input_tokens":')

    monkeypatch.setattr(upstream, "respond", metered_response)
    with upstream:

        @contextmanager
        def serve(proxy_id, *, settings=None, template="codex-responses-openrouter"):
            path = get_forge_home() / "proxies" / proxy_id / "proxy.yaml"
            if not path.exists():
                _register_proxy_for_test(
                    proxy_id=proxy_id,
                    template=template,
                    port=port,
                    forge_home=get_forge_home(),
                    upstream_base_url=upstream.base_url,
                )
            if settings:
                config = yaml.safe_load(path.read_text())
                config.update(settings)
                path.write_text(yaml.safe_dump(config))
            proc = _start_proxy_subprocess(
                template=template,
                port=port,
                forge_home=get_forge_home(),
                proxy_id=proxy_id,
                cwd=project,
                env={**os.environ, "OPENROUTER_API_KEY": "fixture-loopback", "OPENROUTER_BASE_URL": upstream.base_url},
            )
            try:
                yield
            finally:
                proc.terminate()
                proc.wait(timeout=10)

        yield serve, upstream


@pytest.fixture
def proxy(start_responses_proxy):
    serve, upstream = start_responses_proxy
    with serve(
        "bound", template="openrouter-gemini", settings={"costs": {"caps": {"per_day": 0.03}, "on_cap_hit": "reject"}}
    ):
        yield upstream


def test_proxy_only_managed_start_and_resume(proxy):
    def cli(*args):
        result = CliRunner().invoke(main, ["session", *args])
        assert result.exit_code == 0, (result.output, result.exception)
        return result.output

    def read_turn():
        facts = SessionStore(str(Path.cwd()), "impl").read().confirmed.codex
        assert facts and facts.completed_turn and facts.reconciled_run_id
        assert (facts.auth_method, facts.auth_source, facts.billing_mode) == ("proxy_token", "forge_proxy", "unknown")
        assert facts.completed_turn.requested_model == facts.completed_turn.dispatched_model == "google/gemini-4-carbon"
        return facts.thread_id, facts.reconciled_run_id

    cli(
        "start",
        "impl",
        "--runtime",
        "codex",
        "--proxy",
        "bound",
        "--resume-from",
        "planner",
        "--strategy",
        "structured",
        "--task",
        "Read fixture.txt using the local shell and reply.",
        "--model",
        "gemini-carbon",
    )
    first_thread, first = read_turn()
    assert [r["sent"] for r in proxy.records] == ["tool", "done"]
    events = read_usage_events(root_run_id=first)
    assert len(events) == 1
    event = events[0]
    assert (event.run_id, event.route, event.proxy_id) == (first, "codex_exec", "bound")
    assert (event.input_tokens, event.output_tokens) == (20, 4)
    attempts = read_downstream_records(kind="attempt", forge_root_run_id=first)
    assert len(attempts) == 2
    assert all(r.forge_run_id == first and r.cost_micros == 10000 and r.source_id == "bound" for r in attempts)
    activity = CliRunner().invoke(main, ["telemetry", "activity", "impl", "--period", "all", "--json"])
    assert activity.exit_code == 0, activity.output
    downstream = json.loads(activity.output)["downstream"]
    bridge = next(row for row in downstream["rows"] if row["command"] == "codex-bridge")
    assert (bridge["workers"], bridge["attempts"], bridge["cost_micro_usd"]) == (1, 2, 20000)
    assert bridge["cost_partial"] is False
    assert (bridge["input_tokens"], bridge["output_tokens"]) == (20, 4)
    costs = CliRunner().invoke(main, ["telemetry", "costs", "show", "bound", "--json"])
    assert costs.exit_code == 0, costs.output
    assert json.loads(costs.output)["total_requests"] == 2
    cli("resume", "impl", "--task", "FORGE_FOLLOWUP: Read the value from the last answer.")
    next_thread, second = read_turn()
    assert first_thread == next_thread and first != second
    assert proxy.records[-1]["sent"] == "followup"
    (resumed_event,) = read_usage_events(root_run_id=second)
    assert (resumed_event.input_tokens, resumed_event.output_tokens) == (10, 2)
    binding = SessionStore(str(Path.cwd()), "impl").read().intent.proxy
    assert binding
    with httpx.Client(base_url=binding.base_url, trust_env=False) as client:
        current = client.get("/").json()["metrics"]["costs"]["caps"]["daily"]
        assert current["current_usd"] == current["limit_usd"] == 0.03
        refused = client.post("/v1/responses", json={"model": "google/gemini-4-carbon", "input": "cap check"})
    assert refused.status_code == 429
    assert len(proxy.records) == 3


def test_both_resume_forms_check_bound_listener_and_live_fallback_before_commit(start_responses_proxy):
    from forge.session.routing import read_routing_events

    serve, upstream = start_responses_proxy
    runner = CliRunner()
    requested, fallback = "openai/gpt-6.2-astra", "google/gemini-4-carbon"
    switched = "google/gemini-4-neon"  # catalog alias gemini-neon; distinct from both slugs above
    with serve("bound"):
        result = runner.invoke(
            main,
            [
                "session",
                "start",
                "replay",
                "--runtime",
                "codex",
                "--resume-from",
                "planner",
                "--strategy",
                "structured",
                "--proxy",
                "bound",
                "--task",
                "Read fixture.txt and reply.",
                "--",
                "-m",
                requested,
            ],
        )
        assert result.exit_code == 0, (result.output, result.exception)

    store = SessionStore(str(Path.cwd()), "replay")
    state = store.read()
    assert state.confirmed.codex and state.confirmed.codex.completed_turn
    assert state.confirmed.codex.completed_turn.dispatched_model == requested
    history = read_routing_events(Path.cwd(), state)
    first_requests = len(upstream.records)
    assert first_requests

    def refuses(*diagnostics):
        for options in ([], ["--task", "FORGE_FOLLOWUP: read the last answer"]):
            refusal = runner.invoke(main, ["session", "resume", "replay", *options])
            assert refusal.exit_code == 1, (refusal.output, refusal.exception)
            for phrase in diagnostics:
                assert phrase in refusal.output, refusal.output
            assert len(upstream.records) == first_requests
            assert read_routing_events(Path.cwd(), store.read()) == history

    refuses("unreachable")
    with serve("other"):
        refuses("bound", "other")
    with serve("bound", settings={"zdr_fallbacks": {requested: fallback}}):
        refuses(requested, fallback)
    followup = ["session", "resume", "replay", "--task", "FORGE_FOLLOWUP: read the last answer"]
    with serve("bound", settings={"zdr_fallbacks": {}}):
        result = runner.invoke(main, followup)
        assert result.exit_code == 0, (result.output, result.exception)
        replayed = store.read().confirmed.codex
        assert replayed and replayed.completed_turn
        assert (replayed.completed_turn.requested_model, replayed.completed_turn.dispatched_model) == (
            requested,
            requested,
        )

        result = runner.invoke(main, [*followup, "--model", "gemini-neon"])
        assert result.exit_code == 0, (result.output, result.exception)
    resumed = store.read()
    assert resumed.confirmed.codex and resumed.confirmed.codex.thread_id == state.confirmed.codex.thread_id
    assert resumed.confirmed.codex.completed_turn
    assert resumed.confirmed.codex.completed_turn.requested_model == switched
    assert resumed.confirmed.codex.completed_turn.dispatched_model == switched
    assert len(read_routing_events(Path.cwd(), resumed)) == len(history) + 2
    assert upstream.records[-1]["sent"] == "followup"


def test_resume_recovers_after_foreground_accounting_becomes_visible(start_responses_proxy, monkeypatch):
    from forge.session.routing import read_routing_events

    serve, upstream = start_responses_proxy
    runner = CliRunner()
    project = Path.cwd()
    store = SessionStore(str(project), "delayed")
    model = "google/gemini-4-carbon"
    followup = ["session", "resume", "delayed", "--task", "FORGE_FOLLOWUP: repeat your prior answer."]
    with serve("bound"):
        # The real listener writes normal attempt records. Hide them from Forge's first two evidence reads.
        with monkeypatch.context() as delayed:
            delayed.setattr("forge.core.ops.codex_replay.read_downstream_records", lambda *args, **kwargs: [])
            first = runner.invoke(
                main,
                [
                    "session",
                    "start",
                    "delayed",
                    "--runtime",
                    "codex",
                    "--resume-from",
                    "planner",
                    "--strategy",
                    "structured",
                    "--proxy",
                    "bound",
                    "--task",
                    "Read fixture.txt and reply.",
                    "--",
                    "-m",
                    model,
                ],
            )
            assert first.exit_code == 0, (first.output, first.exception)
            state = store.read()
            assert state.confirmed.codex and state.confirmed.codex.thread_id
            thread = state.confirmed.codex.thread_id
            journal = read_routing_events(project, state)
            requests = len(upstream.records)
            assert requests > 0
            early = runner.invoke(main, followup)
            assert early.exit_code == 1, (early.output, early.exception)
            assert read_routing_events(project, store.read()) == journal
            assert len(upstream.records) == requests

        recovered = runner.invoke(main, followup)
        assert recovered.exit_code == 0, (recovered.output, recovered.exception)
    state = store.read()
    facts = state.confirmed.codex
    assert facts and facts.completed_turn and state.confirmed.route_commit
    assert facts.thread_id == thread and facts.completed_turn.requested_model == model
    assert facts.reconciled_run_id == state.confirmed.route_commit.run_id
    assert len(read_routing_events(project, state)) == len(journal) + 1
    assert upstream.records[-1]["sent"] == "followup"


def test_claude_aliases_resolve_through_the_bound_listeners_model_maps(start_responses_proxy):
    """Claude models have no OpenRouter catalog route, so the listener's pre-ZDR maps supply the slug."""
    serve, upstream = start_responses_proxy
    runner = CliRunner()
    store = SessionStore(str(Path.cwd()), "claude")
    fable, opus = "anthropic/claude-fable-5.2", "anthropic/claude-opus-5.5"

    def turn():
        facts = store.read().confirmed.codex
        assert facts and facts.completed_turn
        return facts.completed_turn.requested_model, facts.completed_turn.dispatched_model

    with serve("claude", template="openrouter-anthropic"):
        start = ["session", "start", "claude", "--runtime", "codex", "--proxy", "claude"]
        task = ["--resume-from", "planner", "--strategy", "structured", "--task", "Read fixture.txt and reply."]
        result = runner.invoke(main, [*start, *task, "--model", "fable"])
        assert result.exit_code == 0, (result.output, result.exception)
        assert turn() == (fable, opus)  # The template's ZDR fallback stays visible.

        followup = ["session", "resume", "claude", "--task", "FORGE_FOLLOWUP: read the last answer"]
        result = runner.invoke(main, [*followup, "--model", "claude-opus"])
        assert result.exit_code == 0, (result.output, result.exception)
        assert turn() == (opus, opus)
    assert {record["shape"]["model"] for record in upstream.records if "shape" in record} == {opus}


def test_direct_recovery_preserves_explicit_model_on_the_wire(start_responses_proxy):
    serve, upstream = start_responses_proxy
    runner = CliRunner()
    model = "anthropic/claude-fable-5.2"
    template = "openrouter-anthropic"
    config = yaml.safe_load(read_shipped_template(template))
    provider = config["proxy"]["openrouter"]
    provider["model_alternatives"]["opus"]["claude-fable-5-2"] = "anthropic/claude-sonnet-5"
    provider["allow_non_zdr"] = True
    path = get_user_template_path(template)
    path.parent.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump(config))

    start = ["session", "start", "impl", "--runtime", "codex", "--model", model]
    with serve("team", template=template):
        refused = runner.invoke(main, start)
        assert refused.exit_code == 1, refused.output
        assert "--proxy team" in refused.output and "Replace" not in refused.output
        task = ["--resume-from", "planner", "--strategy", "structured", "--task", "Read fixture.txt and reply."]
        launched = runner.invoke(main, [*start, "--proxy", "team", *task])
        assert launched.exit_code == 0, (launched.output, launched.exception)
        assert {r["shape"]["model"] for r in upstream.records if "shape" in r} == {model}

        before = len(upstream.records)
        resumed = runner.invoke(
            main,
            ["session", "resume", "impl", "--task", "FORGE_FOLLOWUP: read the last answer", "--model", " glm-5.2 "],
        )
        assert resumed.exit_code == 0, (resumed.output, resumed.exception)
        assert {r["shape"]["model"] for r in upstream.records[before:] if "shape" in r} == {"z-ai/glm-5.2"}
        facts = SessionStore(str(Path.cwd()), "impl").read().confirmed.codex
        assert facts and facts.completed_turn
        assert facts.completed_turn.requested_model == facts.completed_turn.dispatched_model == "z-ai/glm-5.2"


def test_fable_retry_skips_a_remapped_dead_or_replaced_listener(start_responses_proxy):
    serve, upstream = start_responses_proxy
    runner = CliRunner()
    fable = "anthropic/claude-fable-5.2"
    start = ["session", "start", "impl", "--runtime", "codex", "--model", "fable"]

    def check_recovery():
        refused = runner.invoke(main, start)
        assert refused.exit_code == 1, refused.output
        assert "Add --proxy openrouter-anthropic." in refused.output
        assert not upstream.records

    settings = {
        "allow_non_zdr": True,
        "model_alternatives": {"opus": {"claude-fable-5-2": "anthropic/claude-sonnet-5"}},
    }
    with serve("team", settings=settings):
        path = get_proxy_file_path("team")
        saved = yaml.safe_load(path.read_text())
        saved["model_alternatives"]["opus"]["claude-fable-5-2"] = fable
        path.write_text(yaml.safe_dump(saved))

        check_recovery()

    check_recovery()  # The registry still lists team after its process exits.
    with serve("openrouter-anthropic", template="openrouter-anthropic", settings={"allow_non_zdr": True}):
        check_recovery()  # This listener serves Fable at team's old address under a different ID.
        task = ["--resume-from", "planner", "--strategy", "structured", "--task", "Read fixture.txt and reply."]
        launched = runner.invoke(main, [*start, "--proxy", "openrouter-anthropic", *task])
        assert launched.exit_code == 0, (launched.output, launched.exception)
        assert {r["shape"]["model"] for r in upstream.records if "shape" in r} == {fable}
