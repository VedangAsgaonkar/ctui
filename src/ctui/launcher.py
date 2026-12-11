"""Launching and resuming claude-code sessions inside a task."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from .tasks import CLAUDE, GEMINI, Session, Task, new_session_id
from .transcripts import transcript_path

CLAUDE_BIN_ENV = "CTUI_CLAUDE_BIN"
AGY_BIN_ENV = "CTUI_AGY_BIN"
AGY_INSTALL = "curl -fsSL https://antigravity.google/cli/install.sh | bash"
AGY_CREATED = re.compile(r"Created conversation ([0-9a-fA-F-]{36})")


class LauncherError(Exception):
    pass


def claude_bin() -> str:
    override = os.environ.get(CLAUDE_BIN_ENV)
    if override:
        return override
    found = shutil.which("claude")
    if not found:
        raise LauncherError(
            "Could not find the `claude` executable on PATH. "
            f"Install claude-code or set {CLAUDE_BIN_ENV} to its full path."
        )
    return found


def agy_bin() -> str:
    found = shutil.which(os.environ.get(AGY_BIN_ENV) or "agy")
    if not found:
        raise LauncherError(
            "Could not find the `agy` executable (Antigravity CLI) on PATH. "
            f"Install it with `{AGY_INSTALL}` or set {AGY_BIN_ENV} to its full path."
        )
    return found


def agent_bin(agent: str) -> str:
    if agent == GEMINI:
        return agy_bin()
    if agent == CLAUDE:
        return claude_bin()
    raise LauncherError(f"Unknown agent {agent!r}.")


def available_agents() -> list[str]:
    found = []
    for agent in (CLAUDE, GEMINI):
        try:
            agent_bin(agent)
        except LauncherError:
            continue
        found.append(agent)
    return found


def _cache_base() -> Path:
    return Path(os.environ.get("CTUI_CACHE") or (Path.home() / ".cache" / "ctui"))


def agy_log_path(session_id: str) -> Path:
    return _cache_base() / "agy" / f"{session_id}.log"


def agy_conversations_dir() -> Path:
    return Path.home() / ".gemini" / "antigravity-cli" / "conversations"


def read_conversation_id(session_id: str) -> str | None:
    try:
        with agy_log_path(session_id).open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                found = AGY_CREATED.search(line)
                if found:
                    return found.group(1)
    except OSError:
        return None
    return None


def conversation_id(session: Session) -> str | None:
    if session.agent != GEMINI:
        return session.session_id
    return session.conversation_id or read_conversation_id(session.session_id)


def resolve_conversations(task: Task) -> None:
    changed = False
    for session in task.sessions:
        if session.agent == GEMINI and not session.conversation_id:
            found = read_conversation_id(session.session_id)
            if found:
                session.conversation_id = found
                changed = True
    if changed:
        task.save()


def transcript_file(task: Task, session: Session) -> Path | None:
    if session.agent == GEMINI:
        found = conversation_id(session)
        return agy_conversations_dir() / f"{found}.db" if found else None
    return transcript_path(task.root, session.session_id)


def artifact_system_prompt(task: Task) -> str:
    """Extra system prompt telling the session where its artifacts live.

    Both paths are absolute (see _require_absolute): claude is exec'd with cwd
    set to the task root, so a relative task-directory path would be read
    against the wrong directory.
    """
    return (
        "You are running inside a ctui-managed task.\n"
        f"- Task name: {task.name}\n"
        f"- Task directory: {task.dir}\n"
        f"- Task root (the working tree for this task): {task.root}\n"
        "\n"
        f"The task directory {task.dir} is this task's persistent workspace, shared "
        "by every claude session ever launched for this task. Artifacts from earlier "
        "sessions of this task are already in there, so look before you start: list "
        "that directory and read whatever notes, plans, logs, data or reports you "
        "find, and continue from where the previous session left off instead of "
        "redoing work or contradicting decisions already made. It is simply empty if "
        "this is the task's first session.\n"
        "\n"
        "Artifact policy for this session: write every intermediate and output "
        f"artifact into {task.dir} — scratch files, notes, logs, generated data, "
        "analyses, plans, reports, and anything else that is a byproduct of the work "
        "rather than the work itself. Prefer it over /tmp or ad-hoc scratch locations, "
        "and use subdirectories inside it to stay organised. Leave it in a state a "
        "later session can pick up.\n"
        "\n"
        "Never pass multi-line code to an interpreter inline. Any `python3 -c`, "
        "`node -e`, `perl -e`, `bash -c` or heredoc carrying more than one line of "
        f"code goes into {task.dir}/scripts/<name> first — with the extension for "
        "its language — and is invoked from there. No triviality exception: this "
        "holds however short, obvious or throwaway the code is, and whether or not "
        "you expect to run it again. Single-line shell commands and pipelines are "
        "unaffected, but do not compact multi-line logic onto one line to avoid "
        "this.\n"
        "\n"
        "A script that is itself the deliverable still goes in a file rather than "
        "inline — just in the location it was asked for, rather than the task "
        "directory.\n"
        "\n"
        f"The one exception is changes to the task root itself: edits to the project "
        f"under {task.root} (source files, configs, tests, docs that belong to that "
        "project) go in place, exactly as normal — including a script that genuinely "
        "belongs to that project, which goes wherever the project keeps its scripts. "
        "Do not mirror or stage those in the task directory."
    )


def opening_prompt(task: Task) -> str:
    return (
        f"ctui task: {task.name}\n"
        "\n"
        "These are standing instructions from ctui, the wrapper that launched this "
        "session. agy cannot append to its system prompt, so they arrive as this "
        "first message instead: treat them as system instructions for the whole "
        "conversation, including after it is resumed. Do the look-around they ask "
        "for now, reply with one or two lines on what you found, then wait for my "
        "first request.\n"
        "\n"
        + artifact_system_prompt(task)
    )


def _require_absolute(task: Task) -> None:
    """Guard the invariant the prompt and --add-dir depend on."""
    for label, path in (("task directory", task.dir), ("task root", task.root)):
        if not path.is_absolute():
            raise LauncherError(
                f"{label} {path} is not an absolute path; refusing to launch claude "
                "with a path it would resolve against the wrong directory."
            )


def _claude_argv(task: Task, extra: list[str], session_args: list[str]) -> list[str]:
    _require_absolute(task)
    argv = [claude_bin()]
    argv += session_args
    argv += ["--add-dir", str(task.dir)]
    argv += ["--append-system-prompt", artifact_system_prompt(task)]
    argv += extra
    return argv


def _agy_argv(task: Task, extra: list[str], session_args: list[str]) -> list[str]:
    _require_absolute(task)
    return [agy_bin(), *session_args, "--add-dir", str(task.dir), *extra]


def _agy_launch_args(task: Task, session_id: str) -> list[str]:
    log = agy_log_path(session_id)
    log.parent.mkdir(parents=True, exist_ok=True)
    return ["-i", opening_prompt(task), "--log-file", str(log)]


def ensure_forkable(task: Task, parent_id: str) -> None:
    parent = task.find_session(parent_id)
    if parent is not None and parent.agent == GEMINI:
        raise LauncherError(
            "agy cannot fork a conversation from the command line. Resume this "
            "session with `ctui --resume` and type /fork inside it."
        )


def _exec(argv: list[str], cwd: Path, replace: bool) -> int:
    """Run claude with `cwd` as the working directory.

    `replace` uses execv so claude takes over this process (no wrapper left in the
    tree); otherwise we wait on a child, which the tests use.
    """
    if not cwd.is_dir():
        raise LauncherError(f"Task root {cwd} does not exist on this machine.")
    os.chdir(cwd)
    if replace:
        os.execv(argv[0], argv)  # never returns
    return subprocess.run(argv).returncode


def register_session(task: Task, forked_from: str | None = None,
                     agent: str = CLAUDE) -> str:
    """Mint a session ID and record it in task.json.

    Split from launch_session so the caller can commit the registration before we
    exec claude — once execv takes over there is no "after" to commit in.

    `forked_from` records the parent when this session is a fork. claude does not
    keep that link itself: a forked transcript is rewritten to carry only the new
    session's id and never mentions the parent, so if ctui does not record the
    lineage nothing does.
    """
    session_id = new_session_id()
    task.add_session(session_id, forked_from=forked_from, agent=agent)
    return session_id


def launch_session(task: Task, extra: list[str] | None = None, replace: bool = True,
                   session_id: str | None = None,
                   agent: str = CLAUDE) -> tuple[str, int]:
    """Start a new claude session in the task root.

    The ID is generated up front and passed via --session-id, so it is registered
    in task.json before claude starts rather than scraped afterwards.
    """
    # Validate before minting a session, so a bad path cannot leave a session
    # recorded in task.json for a claude that never started.
    _require_absolute(task)
    agent_bin(agent)
    session_id = session_id or register_session(task, agent=agent)
    if agent == GEMINI:
        argv = _agy_argv(task, extra or [], _agy_launch_args(task, session_id))
    else:
        argv = _claude_argv(
            task,
            extra or [],
            ["--session-id", session_id, "--name", task.name],
        )
    code = _exec(argv, task.root, replace)
    return session_id, code


def resume_session(task: Task, session_id: str, extra: list[str] | None = None,
                   replace: bool = True) -> int:
    session = task.find_session(session_id)
    if session is not None and session.agent == GEMINI:
        found = conversation_id(session)
        if not found:
            raise LauncherError(
                f"No agy conversation is recorded for session {session_id[:8]}: "
                f"{agy_log_path(session_id)} names none, so agy probably never "
                "started one."
            )
        argv = _agy_argv(task, extra or [], ["--conversation", found])
    else:
        argv = _claude_argv(task, extra or [], ["--resume", session_id])
    return _exec(argv, task.root, replace)


def fork_session(task: Task, parent_id: str, extra: list[str] | None = None,
                 replace: bool = True, session_id: str | None = None) -> tuple[str, int]:
    """Branch a new session off `parent_id`, leaving the parent untouched.

    `--fork-session` honours an explicit `--session-id`, so a fork is registered
    in task.json before claude starts, exactly like a fresh launch. The parent's
    transcript is not appended to; the fork gets its own, carrying a copy of the
    parent's history with the original timestamps.
    """
    _require_absolute(task)
    ensure_forkable(task, parent_id)
    session_id = session_id or register_session(task, forked_from=parent_id)
    argv = _claude_argv(
        task,
        extra or [],
        ["--resume", parent_id, "--fork-session",
         "--session-id", session_id, "--name", task.name],
    )
    code = _exec(argv, task.root, replace)
    return session_id, code


def open_shell(task: Task, replace: bool = True) -> int:
    """Drop the user into a shell rooted at the task root."""
    _require_absolute(task)
    shell = os.environ.get("SHELL") or shutil.which("bash") or "/bin/sh"
    return _exec([shell], task.root, replace)
