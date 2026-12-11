import json
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from ctui import cli, dream, view
from ctui import commands as C
from ctui import launcher as L
from ctui import tasks as T
from ctui import transcripts as X
from ctui import ui
from ctui.tasks import CLAUDE, GEMINI


def _calls(log: Path) -> list[dict]:
    return [json.loads(line) for line in log.read_text().splitlines()]


def _value_after(args: list[str], flag: str) -> str:
    return args[args.index(flag) + 1]


@pytest.fixture
def task(tasks_repo, project):
    return T.create_task(tasks_repo, project, "demo task")


@pytest.fixture
def picks(monkeypatch):
    state = {"queue": [], "seen": []}

    def _select(message, choices, default=None, **kw):
        state["seen"].append({"message": message, "default": default,
                              "values": [c.value for c in choices],
                              "titles": [c.title for c in choices]})
        if not state["queue"]:
            raise AssertionError(f"unexpected select prompt: {message}")
        want = state["queue"].pop(0)
        return want(choices) if callable(want) else want

    monkeypatch.setattr(ui, "ask_select", _select)
    return state


def test_session_agent_round_trips(task):
    task.add_session("gem-1", agent=GEMINI)
    task.add_session("cla-1")
    reloaded = T.Task.load(task.dir)
    assert [s.agent for s in reloaded.sessions] == [GEMINI, CLAUDE]

    raw = json.loads((task.dir / T.TASK_JSON).read_text())["sessions"]
    assert raw[0]["agent"] == GEMINI
    assert "agent" not in raw[1]

    reloaded.sessions[0].conversation_id = "c0ffee00-0000-4000-8000-000000000000"
    reloaded.save()
    assert (T.Task.load(task.dir).sessions[0].conversation_id
            == "c0ffee00-0000-4000-8000-000000000000")


def test_only_claude_is_available_without_agy(fake_claude):
    assert L.available_agents() == [CLAUDE]


def test_both_agents_are_available_with_agy(fake_claude, fake_agy):
    assert L.available_agents() == [CLAUDE, GEMINI]


def test_gemini_launch_runs_agy_in_the_root_with_the_policy_first(task, project,
                                                                   fake_agy, monkeypatch):
    monkeypatch.chdir(Path.home())
    session_id, code = L.launch_session(task, replace=False, agent=GEMINI)
    assert code == 0

    call = _calls(fake_agy)[0]
    args = call["argv"]
    assert Path(call["cwd"]).resolve() == project.resolve()
    assert _value_after(args, "--add-dir") == str(task.dir)
    assert _value_after(args, "--log-file") == str(L.agy_log_path(session_id))
    assert "--session-id" not in args and "--append-system-prompt" not in args

    opening = _value_after(args, "-i")
    assert opening.startswith("ctui task: demo task\n")
    assert L.artifact_system_prompt(task) in opening

    session = T.Task.load(task.dir).sessions[0]
    assert (session.session_id, session.agent) == (session_id, GEMINI)


def test_gemini_passthrough_args_come_last(task, fake_agy, monkeypatch):
    monkeypatch.chdir(Path.home())
    L.launch_session(task, extra=["--model", "gemini-4-neon-high"], replace=False,
                     agent=GEMINI)
    assert _calls(fake_agy)[0]["argv"][-2:] == ["--model", "gemini-4-neon-high"]


def test_conversation_id_is_read_back_from_the_agy_log(task, fake_agy, monkeypatch):
    monkeypatch.chdir(Path.home())
    L.launch_session(task, replace=False, agent=GEMINI)
    expected = _calls(fake_agy)[0]["conversation_id"]

    reloaded = T.Task.load(task.dir)
    assert reloaded.sessions[0].conversation_id is None
    L.resolve_conversations(reloaded)
    assert T.Task.load(task.dir).sessions[0].conversation_id == expected


def test_resolving_leaves_task_json_alone_when_nothing_is_found(task):
    task.add_session("never-started", agent=GEMINI)
    before = (task.dir / T.TASK_JSON).read_text()
    L.resolve_conversations(T.Task.load(task.dir))
    assert (task.dir / T.TASK_JSON).read_text() == before


def test_gemini_resume_uses_the_conversation_id(task, project, fake_agy, monkeypatch):
    monkeypatch.chdir(Path.home())
    session_id, _ = L.launch_session(task, replace=False, agent=GEMINI)
    expected = _calls(fake_agy)[0]["conversation_id"]

    assert L.resume_session(T.Task.load(task.dir), session_id, replace=False) == 0
    call = _calls(fake_agy)[1]
    assert Path(call["cwd"]).resolve() == project.resolve()
    assert _value_after(call["argv"], "--conversation") == expected
    assert _value_after(call["argv"], "--add-dir") == str(task.dir)
    assert "-i" not in call["argv"]


def test_gemini_resume_without_a_conversation_is_refused(task, fake_agy, monkeypatch):
    task.add_session("never-started", agent=GEMINI)
    monkeypatch.chdir(Path.home())
    with pytest.raises(L.LauncherError, match="No agy conversation"):
        L.resume_session(task, "never-started", replace=False)
    assert not fake_agy.exists()


def test_gemini_fork_is_refused_before_anything_is_recorded(task, fake_agy, monkeypatch):
    task.add_session("gem-parent", agent=GEMINI)
    monkeypatch.chdir(Path.home())
    with pytest.raises(L.LauncherError, match="/fork"):
        L.fork_session(task, "gem-parent", replace=False)
    assert [s.session_id for s in T.Task.load(task.dir).sessions] == ["gem-parent"]
    assert not fake_agy.exists()


def test_launch_without_agy_records_no_session(task, fake_claude, monkeypatch):
    monkeypatch.chdir(Path.home())
    with pytest.raises(L.LauncherError, match="agy"):
        L.launch_session(task, replace=False, agent=GEMINI)
    assert T.Task.load(task.dir).sessions == []


def test_transcript_file_for_gemini_is_the_agy_database(task):
    resolved = T.Session("s1", "", agent=GEMINI,
                         conversation_id="c0ffee00-0000-4000-8000-000000000000")
    assert L.transcript_file(task, resolved) == (
        Path.home() / ".gemini" / "antigravity-cli" / "conversations"
        / "c0ffee00-0000-4000-8000-000000000000.db")
    assert L.transcript_file(task, T.Session("s2", "", agent=GEMINI)) is None
    assert L.transcript_file(task, T.Session("s3", "")) == X.transcript_path(task.root, "s3")


def test_init_asks_which_agent_when_both_are_installed(config, project, fake_claude,
                                                      fake_agy, picks, monkeypatch):
    monkeypatch.chdir(project)
    picks["queue"] = [GEMINI]
    assert C.cmd_init(name="g", replace=False) == 0

    assert picks["seen"][0]["values"] == [CLAUDE, GEMINI]
    assert picks["seen"][0]["default"] == CLAUDE
    task = T.load_tasks(config.tasks_repo)[0]
    assert [s.agent for s in task.sessions] == [GEMINI]
    assert len(_calls(fake_agy)) == 1
    assert not fake_claude.exists()


def test_init_with_an_agent_skips_the_prompt(config, project, fake_claude, fake_agy,
                                             picks, monkeypatch):
    monkeypatch.chdir(project)
    assert C.cmd_init(name="g", agent=GEMINI, replace=False) == 0
    assert picks["seen"] == []
    assert len(_calls(fake_agy)) == 1


def test_init_without_agy_never_asks(config, project, fake_claude, picks, monkeypatch):
    monkeypatch.chdir(project)
    assert C.cmd_init(name="c", replace=False) == 0
    assert picks["seen"] == []
    assert [s.agent for s in T.load_tasks(config.tasks_repo)[0].sessions] == [CLAUDE]


def test_init_no_launch_never_asks(config, project, fake_claude, fake_agy, picks,
                                   monkeypatch):
    monkeypatch.chdir(project)
    assert C.cmd_init(name="c", launch=False) == 0
    assert picks["seen"] == []


def test_launch_defaults_to_the_last_sessions_agent(config, project, fake_claude,
                                                    fake_agy, picks, monkeypatch):
    task = T.create_task(config.tasks_repo, project, "t")
    task.add_session("gem-1", agent=GEMINI)
    monkeypatch.chdir(project)
    picks["queue"] = [CLAUDE]
    assert C.cmd_launch(replace=False) == 0
    assert picks["seen"][0]["default"] == GEMINI
    assert [s.agent for s in T.Task.load(task.dir).sessions] == [GEMINI, CLAUDE]


def test_launch_with_agy_missing_is_an_error_and_records_nothing(config, project,
                                                                fake_claude, monkeypatch):
    task = T.create_task(config.tasks_repo, project, "t")
    monkeypatch.chdir(project)
    with pytest.raises(C.CommandError, match="agy"):
        C.cmd_launch(agent=GEMINI, replace=False)
    assert T.Task.load(task.dir).sessions == []


def test_resume_tags_gemini_sessions_and_resumes_with_agy(config, project, fake_claude,
                                                          fake_agy, picks, monkeypatch):
    task = T.create_task(config.tasks_repo, project, "t")
    monkeypatch.chdir(Path.home())
    session_id, _ = L.launch_session(task, replace=False, agent=GEMINI)
    expected = _calls(fake_agy)[0]["conversation_id"]

    monkeypatch.chdir(project)
    picks["queue"] = [lambda choices: choices[0].value, session_id]
    assert C.cmd_resume(replace=False) == 0

    titles = picks["seen"][1]["titles"]
    assert any(session_id[:8] in t and "[gemini]" in t for t in titles)
    assert _value_after(_calls(fake_agy)[1]["argv"], "--conversation") == expected
    assert T.Task.load(task.dir).sessions[0].conversation_id == expected
    assert not fake_claude.exists()


def test_fork_of_a_gemini_session_is_refused(config, project, fake_agy, picks,
                                             monkeypatch):
    task = T.create_task(config.tasks_repo, project, "t")
    task.add_session("gem-parent", agent=GEMINI)
    monkeypatch.chdir(project)
    picks["queue"] = [lambda choices: choices[0].value, "gem-parent"]
    with pytest.raises(C.CommandError, match="/fork"):
        C.cmd_fork(replace=False)
    assert len(T.Task.load(task.dir).sessions) == 1


def test_agent_flag_only_applies_to_init_and_launch(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--resume", "--agent", "gemini"])
    assert "--agent only applies" in capsys.readouterr().err


def test_agent_flag_is_rejected_with_no_launch(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--init", "--no-launch", "--agent", "gemini"])
    assert "--no-launch" in capsys.readouterr().err


def test_agent_flag_rejects_unknown_agents(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--launch", "--agent", "gpt"])
    assert "invalid choice" in capsys.readouterr().err


@pytest.mark.parametrize("flag,fn", [("--init", "cmd_init"), ("--launch", "cmd_launch")])
def test_agent_flag_reaches_the_command(flag, fn, monkeypatch):
    seen = {}

    def _stub(**kwargs):
        seen.update(kwargs)
        return 0

    monkeypatch.setattr(C, fn, _stub)
    assert cli.main([flag, "--agent", "gemini"]) == 0
    assert seen["agent"] == GEMINI


def test_dream_skips_gemini_sessions(tasks_repo, project):
    day = date(2026, 9, 2)
    stamp = (datetime.combine(day, datetime.min.time()).astimezone().replace(hour=12)
             .astimezone(timezone.utc).isoformat().replace("+00:00", "Z"))
    task = T.create_task(tasks_repo, project, "mixed")
    for session_id, agent in (("cla-0001", CLAUDE), ("gem-0001", GEMINI)):
        task.add_session(session_id, agent=agent)
        path = X.transcript_path(project.resolve(), session_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "type": "user", "timestamp": stamp,
            "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        }) + "\n")
    assert [d.session_id for d in dream.collect(tasks_repo, day)] == ["cla-0001"]


def test_task_page_shows_each_sessions_agent(config, project):
    task = T.create_task(config.tasks_repo, project, "demo task")
    task.add_session("gem-0001", agent=GEMINI)
    body = view.handle(config, view.task_url(task)).body.decode("utf-8")
    assert "<th>agent</th>" in body
    assert "<td>gemini</td>" in body
