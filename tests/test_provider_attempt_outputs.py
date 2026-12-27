"""Offline provider results must not impersonate a deliberate manual response."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import storyforge  # noqa: E402


@pytest.fixture
def agent():
    spec = importlib.util.spec_from_file_location("isolated_agent", ROOT / "scripts/runners/agent-runner.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def setup_dispatch(tmp_path):
    story = tmp_path / "story"
    story.mkdir()
    (story / "source.md").write_text("SYNTHETIC OWNED SOURCE", encoding="utf-8")
    run = tmp_path / "run"
    run.mkdir()
    prompt = run / "prompt.md"
    prompt.write_text("SYNTHETIC PROMPT", encoding="utf-8")
    return story, run, prompt


def dispatch(agent, monkeypatch, story, run, prompt, providers):
    argv = ["agent-runner.py", "--story", str(story), "--phase", "1",
            "--prompt", str(prompt), "--run-dir", str(run), "--providers", providers]
    monkeypatch.setattr(sys, "argv", argv)
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        rc = agent.main()
    return rc, json.loads(output.getvalue().strip().splitlines()[-1])


def fake_provider(agent, monkeypatch, provider, *, exit_code=1, text="FAILED AUTOMATIC RESPONSE"):
    real_run = agent.run
    calls = []
    monkeypatch.setattr(agent.shutil, "which", lambda name: "/synthetic/" + name if name == provider else None)

    def run(cmd, **kwargs):
        if cmd[0] == provider:
            calls.append((cmd, kwargs))
            return subprocess.CompletedProcess(cmd, exit_code, text, "synthetic provider result")
        assert Path(cmd[1]).name == "manual-prompt-pack-runner.py", cmd
        return real_run(cmd, **kwargs)  # Only the local, offline manual runner.

    monkeypatch.setattr(agent, "run", run)
    return calls


@pytest.mark.parametrize("provider", ["codex", "claude", "openclaw"])
@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("exit_code,text", [(1, "FAILED AUTOMATIC RESPONSE"), (0, "")])
def test_failed_response_cannot_supply_or_overwrite_manual_input(
        tmp_path, monkeypatch, agent, provider, manual, exit_code, text):
    story, run, prompt = setup_dispatch(tmp_path)
    canonical = run / "phase1.model.out"
    manual_text = "DELIBERATE MANUAL RESPONSE"
    if manual:
        canonical.write_text(manual_text, encoding="utf-8")
    fake_provider(agent, monkeypatch, provider, exit_code=exit_code, text=text)
    rc, data = dispatch(agent, monkeypatch, story, run, prompt, provider + ",manual-prompt-pack")
    assert data["attempts"][0]["status"] == "failed"
    attempt_output = Path(data["attempts"][0]["output_bundle"])
    assert attempt_output.parent.parent == run
    assert attempt_output != canonical
    assert attempt_output.read_text(encoding="utf-8") == text
    started, ended = map(
        json.loads, (run / f"phase1.{provider}.provider.sentinel.log").read_text().splitlines()
    )
    assert started["output_bundle"] == str(attempt_output)
    assert ended["ok"] is False
    if manual:
        assert rc == 0 and data["status"] == "success"
        assert canonical.read_text(encoding="utf-8") == manual_text
        assert data["model_or_command"] == "manual-existing-output"
    else:
        assert rc == 24 and data["status"] == "failed"
        assert not canonical.exists()
        assert (run / "manual-prompt-pack/phase1.todo.md").is_file()


@pytest.mark.parametrize("provider", ["codex", "claude", "openclaw"])
def test_success_returns_its_own_output_without_changing_manual_input(tmp_path, monkeypatch, agent, provider):
    story, run, prompt = setup_dispatch(tmp_path)
    canonical = run / "phase1.model.out"
    canonical.write_text("MANUAL INPUT", encoding="utf-8")
    fake_provider(agent, monkeypatch, provider, exit_code=0, text="FRESH SUCCESS")
    rc, data = dispatch(agent, monkeypatch, story, run, prompt, provider + ",manual-prompt-pack")
    assert rc == 0 and data["provider"] == provider
    assert Path(data["output_bundle"]).read_text(encoding="utf-8") == "FRESH SUCCESS"
    assert canonical.read_text(encoding="utf-8") == "MANUAL INPUT"
    assert len(data["attempts"]) == 1
    started, ended = map(
        json.loads, (run / f"phase1.{provider}.provider.sentinel.log").read_text().splitlines()
    )
    assert started["output_bundle"] == data["output_bundle"]
    assert ended["ok"] is True


def test_repeated_codex_attempt_cannot_reuse_failed_last_message(tmp_path, monkeypatch, agent):
    story, run, prompt = setup_dispatch(tmp_path)
    real_run = agent.run
    destinations = []
    monkeypatch.setattr(agent.shutil, "which", lambda name: "/synthetic/" + name)

    def run_provider(cmd, **kwargs):
        if cmd[0] == "codex":
            output = Path(cmd[cmd.index("--output-last-message") + 1])
            assert not output.exists()
            destinations.append(output)
            if len(destinations) == 1:
                output.write_text("FAILED OLD OUTPUT", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 1, "", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        assert Path(cmd[1]).name == "manual-prompt-pack-runner.py"
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(agent, "run", run_provider)
    rc, data = dispatch(agent, monkeypatch, story, run, prompt, "codex,codex,manual-prompt-pack")
    assert rc == 24
    assert len(set(destinations)) == 2
    assert destinations[0].read_text(encoding="utf-8") == "FAILED OLD OUTPUT"
    assert not destinations[1].exists()
    assert [attempt["status"] for attempt in data["attempts"]] == ["failed"] * 3


def test_denied_source_does_not_create_attempt_or_call_provider(tmp_path, monkeypatch, agent):
    story, run, prompt = setup_dispatch(tmp_path)
    (story / "story.yaml").write_text("source_policy:\n  access: denied\n", encoding="utf-8")
    monkeypatch.setattr(agent, "run", lambda *a, **k: pytest.fail("provider called"))
    rc, data = dispatch(agent, monkeypatch, story, run, prompt, "codex,manual-prompt-pack")
    assert rc == 30 and data["source_access_denied"] is True
    assert not list(run.glob("phase1.codex-*"))


@pytest.mark.parametrize("manual", [False, True])
def test_default_fallback_pipeline_preserves_live_or_publishes_deliberate_manual(
        tmp_path, monkeypatch, agent, manual):
    story = tmp_path / "story"
    story.mkdir()
    (story / "source.md").write_text("SYNTHETIC OWNED SOURCE", encoding="utf-8")
    live = story / "dissection.md"
    live.write_text("PREVIOUS_REVIEWED_DISSECTION", encoding="utf-8")
    fixture = (ROOT / "tests/fixtures/mock-runs/phase1.bundle.txt").read_text(encoding="utf-8")
    # Use the actual default provider chain, with only one simulated provider available.
    for name in ("STORYFORGE_AGENT_PROVIDER_PRIORITY", "STORYFORGE_AGENT_PROVIDER_PHASE_1",
                 "STORYFORGE_AGENT_ROLE_PROVIDER_MAP"):
        monkeypatch.delenv(name, raising=False)
    fake_provider(agent, monkeypatch, "codex", exit_code=1, text=fixture)

    def run_dispatch(cmd, *args, **kwargs):
        output = io.StringIO()
        with monkeypatch.context() as local:
            local.setattr(sys, "argv", cmd[1:])
            with contextlib.redirect_stdout(output):
                rc = agent.main()
        return subprocess.CompletedProcess(cmd, rc, output.getvalue(), ""), {}

    monkeypatch.setattr(storyforge, "run_command_with_heartbeat", run_dispatch)
    args = storyforge.build_parser().parse_args([
        "run", "--story", str(story), "--runner", "agent", "--mode", "v4",
        "--run-id", "probe", "--to-phase", "1", "--max-retries", "0", "--no-human-gates"])
    assert storyforge.run_pipeline(args) != 0
    assert live.read_text(encoding="utf-8") == "PREVIOUS_REVIEWED_DISSECTION"
    canonical = story / "runs/probe/phase1.model.out"
    assert not canonical.exists()
    if manual:
        manual_fixture = fixture.replace("规则压迫后同规则反杀。", "MANUAL_REVIEWED_RESPONSE")
        canonical.write_text(manual_fixture, encoding="utf-8")
        assert storyforge.run_pipeline(args) == 0
        assert "MANUAL_REVIEWED_RESPONSE" in live.read_text(encoding="utf-8")
        assert canonical.read_text(encoding="utf-8") == manual_fixture
    manifest = json.loads((story / "runs/probe/run-manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == ("completed" if manual else "paused")
    attempts = manifest["phase_1_audit"]["attempts"]
    assert [a["provider"] for a in attempts] == ["codex", "openclaw", "claude", "manual-prompt-pack"]
    assert [a["status"] for a in attempts[:3]] == ["failed"] * 3
    assert attempts[-1]["status"] == ("success" if manual else "failed")


@pytest.mark.parametrize("text", ["[]", "null", "42", '"not an envelope"'])
def test_openclaw_non_object_json_falls_back_without_overwriting_manual(
        tmp_path, monkeypatch, agent, text):
    story, run, prompt = setup_dispatch(tmp_path)
    canonical = run / "phase1.model.out"
    canonical.write_text("DELIBERATE MANUAL RESPONSE", encoding="utf-8")
    calls = fake_provider(agent, monkeypatch, "openclaw", exit_code=0, text=text)
    rc, data = dispatch(agent, monkeypatch, story, run, prompt, "openclaw,manual-prompt-pack")
    assert len(calls) == 1
    first = data["attempts"][0]
    assert first["status"] == "failed" and first["exit_code"] != 0
    assert "JSON object" in first["failure_reason"]
    assert Path(first["output_bundle"]).read_text(encoding="utf-8") == text
    assert rc == 0 and data["model_or_command"] == "manual-existing-output"
    assert canonical.read_text(encoding="utf-8") == "DELIBERATE MANUAL RESPONSE"


def test_openclaw_object_json_still_uses_reply(tmp_path, monkeypatch, agent):
    story, run, prompt = setup_dispatch(tmp_path)
    fake_provider(agent, monkeypatch, "openclaw", exit_code=0, text='{"reply": "USABLE REPLY"}')
    rc, data = dispatch(agent, monkeypatch, story, run, prompt, "openclaw,manual-prompt-pack")
    assert rc == 0 and data["provider"] == "openclaw"
    assert Path(data["output_bundle"]).read_text(encoding="utf-8") == "USABLE REPLY"


@pytest.mark.parametrize("followup", [False, True])
def test_openclaw_extracts_final_structured_bundle(tmp_path, monkeypatch, agent, followup):
    story, run, prompt = setup_dispatch(tmp_path)
    bundle = "<<<FILE:chapter.md>>>\nSynthetic chapter.\n<<<END>>>\n"
    envelope = {"payloads": [{"text": bundle}], "meta": {"durationMs": 20}}
    if followup:
        envelope.update(
            payloads=[{"text": "Waiting for delegated work"}],
            meta={"yielded": True},
            followUpPayloads=[{"mediaUrl": None}, {"text": bundle}],
        )
    fake_provider(agent, monkeypatch, "openclaw", exit_code=0, text=json.dumps(envelope))
    rc, data = dispatch(agent, monkeypatch, story, run, prompt, "openclaw,manual-prompt-pack")
    assert rc == 0 and data["provider"] == "openclaw"
    assert Path(data["output_bundle"]).read_text(encoding="utf-8").strip() == bundle.strip()


@pytest.mark.parametrize("envelope", [
    {"payloads": [{"mediaUrl": None}]},
    {"ok": False, "error": {"type": "cli_error"}, "reply": "Not a completed result"},
    {"payloads": [{"text": "Waiting for delegated work"}], "meta": {"yielded": True}},
])
def test_openclaw_missing_final_text_falls_back(tmp_path, monkeypatch, agent, envelope):
    story, run, prompt = setup_dispatch(tmp_path)
    fake_provider(agent, monkeypatch, "openclaw", exit_code=0, text=json.dumps(envelope))
    rc, data = dispatch(agent, monkeypatch, story, run, prompt, "openclaw,manual-prompt-pack")
    assert rc == 24 and data["provider"] == "manual-prompt-pack"
    assert data["attempts"][0]["status"] == "failed"
    assert data["attempts"][0]["exit_code"] != 0


@pytest.mark.parametrize("manual", [False, True])
def test_automatic_timeout_records_failure_and_continues_manual(
        tmp_path, monkeypatch, agent, manual):
    story, run, prompt = setup_dispatch(tmp_path)
    canonical = run / "phase1.model.out"
    if manual:
        canonical.write_text("DELIBERATE MANUAL RESPONSE", encoding="utf-8")
    calls = []
    real_run = agent.run
    monkeypatch.setattr(agent.shutil, "which", lambda name: "/synthetic/" + name if name == "openclaw" else None)

    def run_command(cmd, **kwargs):
        calls.append(cmd[0])
        if cmd[0] == "openclaw":
            raise subprocess.TimeoutExpired(cmd, 1800, output=b"SYNTHETIC PARTIAL OUTPUT")
        assert Path(cmd[1]).name == "manual-prompt-pack-runner.py"
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(agent, "run", run_command)
    rc, data = dispatch(agent, monkeypatch, story, run, prompt, "openclaw,manual-prompt-pack")
    assert calls == ["openclaw", sys.executable]
    timeout, fallback = data["attempts"]
    assert timeout["status"] == "failed" and timeout["exit_code"] == 124
    assert "timed out" in timeout["failure_reason"]
    attempt_output = Path(timeout["output_bundle"])
    assert attempt_output.parent.parent == run and attempt_output != canonical
    assert not attempt_output.exists()
    sentinel = run / "phase1.openclaw.provider.sentinel.log"
    started, ended = map(json.loads, sentinel.read_text(encoding="utf-8").splitlines())
    assert started["status"] == "started" and ended["status"] == "ended"
    assert ended["ok"] is False and ended["exit_code"] == 124
    diagnostics = (
        json.dumps(data) + sentinel.read_text(encoding="utf-8")
        + (run / "phase1.openclaw.provider.log").read_text(encoding="utf-8")
    )
    assert "SYNTHETIC PROMPT" not in diagnostics and "SYNTHETIC PARTIAL OUTPUT" not in diagnostics
    if manual:
        assert rc == 0 and fallback["status"] == "success"
        assert canonical.read_text(encoding="utf-8") == "DELIBERATE MANUAL RESPONSE"
    else:
        assert rc == 24 and fallback["status"] == "failed"
        assert not canonical.exists()
        assert (run / "manual-prompt-pack/phase1.todo.md").is_file()


@pytest.mark.parametrize("provider", ["codex", "openclaw"])
def test_bad_provider_encoding_continues_to_manual(
        tmp_path, monkeypatch, agent, provider):
    story, run, prompt = setup_dispatch(tmp_path)
    manual = run / "phase1.model.out"
    manual.write_text("DELIBERATE MANUAL RESPONSE", encoding="utf-8")
    real_run = agent.run
    monkeypatch.setattr(agent.shutil, "which", lambda name: "/synthetic/" + name)

    def dispatch_process(cmd, **kwargs):
        if cmd[0] == "openclaw":
            return real_run([sys.executable, "-c",
                             "import sys; sys.stdout.buffer.write(b'SYNTHETIC PARTIAL\\xff')"],
                            cwd=kwargs["cwd"])
        if cmd[0] == "codex":
            destination = Path(cmd[cmd.index("--output-last-message") + 1])
            destination.write_bytes(b"SYNTHETIC PARTIAL\xff")
            return subprocess.CompletedProcess(cmd, 0, "not a replacement bundle", "")
        assert Path(cmd[1]).name == "manual-prompt-pack-runner.py"
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(agent, "run", dispatch_process)
    rc, data = dispatch(agent, monkeypatch, story, run, prompt,
                        provider + ",manual-prompt-pack")
    assert rc == 0 and data["model_or_command"] == "manual-existing-output"
    first = data["attempts"][0]
    assert first["status"] == "failed" and first["exit_code"] != 0
    assert "UTF-8" in first["failure_reason"]
    assert "SYNTHETIC PARTIAL" not in (run / f"phase1.{provider}.provider.log").read_text()
    assert not Path(first["output_bundle"]).exists()
    assert manual.read_text(encoding="utf-8") == "DELIBERATE MANUAL RESPONSE"


@pytest.mark.parametrize("provider", ["codex", "claude", "openclaw"])
@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("failure,expected_code", [
    ("missing-interpreter", 127), ("not-executable", 126), ("bad-format", 126),
])
def test_automatic_launch_failure_continues_manual(
        tmp_path, monkeypatch, agent, provider, manual, failure, expected_code):
    story, run, prompt = setup_dispatch(tmp_path)
    canonical = run / "phase1.model.out"
    if manual:
        canonical.write_text("DELIBERATE MANUAL RESPONSE", encoding="utf-8")
    binary = tmp_path / provider
    if failure == "missing-interpreter":
        binary.write_text("#!" + str(tmp_path / "missing-interpreter") + "\n", encoding="utf-8")
    else:
        binary.write_text("SYNTHETIC INVALID EXECUTABLE", encoding="utf-8")
    binary.chmod(0o600 if failure == "not-executable" else 0o700)
    # An earlier availability check can succeed even when execution later fails.
    monkeypatch.setattr(agent.shutil, "which", lambda name: str(binary))
    real_run = agent.run
    calls = []

    def run_command(cmd, **kwargs):
        calls.append(cmd[0])
        if cmd[0] == provider:
            return real_run([str(binary), *cmd[1:]], **kwargs)
        assert Path(cmd[1]).name == "manual-prompt-pack-runner.py"
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(agent, "run", run_command)
    rc, data = dispatch(agent, monkeypatch, story, run, prompt, provider + ",manual-prompt-pack")
    assert calls == [provider, sys.executable]
    failed, fallback = data["attempts"]
    assert failed["status"] == "failed" and failed["exit_code"] == expected_code
    assert "could not be launched" in failed["failure_reason"]
    assert not Path(failed["output_bundle"]).exists()
    sentinel = run / f"phase1.{provider}.provider.sentinel.log"
    started, ended = map(json.loads, sentinel.read_text(encoding="utf-8").splitlines())
    assert started["status"] == "started" and ended["status"] == "ended"
    assert ended["ok"] is False and ended["exit_code"] == expected_code
    diagnostics = json.dumps(data) + (run / f"phase1.{provider}.provider.log").read_text()
    assert "SYNTHETIC PROMPT" not in diagnostics and str(binary) not in diagnostics
    if manual:
        assert rc == 0 and fallback["status"] == "success"
        assert canonical.read_text(encoding="utf-8") == "DELIBERATE MANUAL RESPONSE"
    else:
        assert rc == 24 and fallback["status"] == "failed"
        assert not canonical.exists()
        assert (run / "manual-prompt-pack/phase1.todo.md").is_file()


def test_automatic_artifact_io_error_does_not_fall_back(tmp_path, monkeypatch, agent):
    story, run, prompt = setup_dispatch(tmp_path)
    fake_provider(agent, monkeypatch, "claude", exit_code=0, text="VALID RESPONSE")
    real_write = Path.write_text

    def write_text(path, *args, **kwargs):
        if path.name == "phase1.model.out":
            raise PermissionError(13, "synthetic artifact write failure")
        return real_write(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write_text)
    with pytest.raises(PermissionError):
        dispatch(agent, monkeypatch, story, run, prompt, "claude,manual-prompt-pack")
    assert not (run / "manual-prompt-pack").exists()


@pytest.mark.parametrize("raw", [
    "{", "[]", "null", "42", '"DO_NOT_ECHO"',
    '{"1": false}', '{"1": 42}', '{"1": ["codex"]}', '{"1": {}}',
])
def test_invalid_role_provider_map_blocks_dispatch(tmp_path, monkeypatch, agent, raw):
    story, run, prompt = setup_dispatch(tmp_path)
    monkeypatch.delenv("STORYFORGE_AGENT_PROVIDER_PHASE_1", raising=False)
    monkeypatch.setenv("STORYFORGE_AGENT_ROLE_PROVIDER_MAP", raw)
    monkeypatch.setenv("STORYFORGE_AGENT_PROVIDER_PRIORITY", "codex,manual-prompt-pack")
    monkeypatch.setattr(agent, "run", lambda *a, **kw: pytest.fail("subprocess called"))
    monkeypatch.setattr(agent, "require_source_access", lambda *a, **kw: pytest.fail("provider selected"))
    rc, data = dispatch(agent, monkeypatch, story, run, prompt, "")
    assert rc == 20 and data["status"] == "failed" and data["exit_code"] == 20
    assert data["attempts"] == [] and data["selected_providers"] == []
    assert "provider map" in data["failure_reason"]
    assert "DO_NOT_ECHO" not in json.dumps(data)
    assert list(run.iterdir()) == [prompt]


@pytest.mark.parametrize("providers,phase_override,role_map,priority,expected", [
    ("", "", "", "", "codex,openclaw,claude,manual-prompt-pack"),
    ("", "", "{}", "", "codex,openclaw,claude,manual-prompt-pack"),
    ("", "", '{"2":"claude"}', "", "codex,openclaw,claude,manual-prompt-pack"),
    ("", "", '{"1":null}', "", "codex,openclaw,claude,manual-prompt-pack"),
    ("", "", '{"1":""}', "manual-prompt-pack", "manual-prompt-pack"),
    ("", "", '{"1":"claude, manual-prompt-pack"}', "", "claude,manual-prompt-pack"),
    ("", "openclaw", "[]", "", "openclaw"),
    ("codex", "openclaw", "{", "", "codex"),
    ("manual-prompt-pack", "", "null", "", "manual-prompt-pack"),
    ("  ", "", "[]", "", ""),
])
def test_provider_selection_preserves_compatible_overrides(
        monkeypatch, agent, providers, phase_override, role_map, priority, expected):
    for name, value in [
        ("STORYFORGE_AGENT_PROVIDER_PHASE_1", phase_override),
        ("STORYFORGE_AGENT_ROLE_PROVIDER_MAP", role_map),
        ("STORYFORGE_AGENT_PROVIDER_PRIORITY", priority),
    ]:
        monkeypatch.delenv(name, raising=False)
        if value:
            monkeypatch.setenv(name, value)
    assert agent.provider_list(providers, 1) == (expected.split(",") if expected else [])
