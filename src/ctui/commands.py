"""Implementations of the ctui subcommands."""

from __future__ import annotations

import getpass
import os
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

from questionary import Choice

from . import cron, dream, gitutil, ui, view, weave, wiki
from .config import (
    DEFAULT_TASKS_DIRNAME,
    DEFAULT_WIKI_DIRNAME,
    Config,
    load,
    load_or_none,
    rc_path,
)
from .launcher import (
    LauncherError,
    agent_bin,
    available_agents,
    claude_bin,
    ensure_forkable,
    fork_session,
    launch_session,
    open_shell,
    register_session,
    resolve_conversations,
    resume_session,
)
from .tasks import (
    CLAUDE,
    GEMINI,
    Task,
    TaskError,
    create_task,
    find_tasks_from_cwd,
    hostname,
    load_tasks,
    record_access,
    recent_tasks,
    tasks_for_root,
)


class CommandError(Exception):
    """A user-facing failure; cli.main turns it into an error message + exit 1."""


# =====================================================================
# setup
# =====================================================================

def _prepare_repo(path: Path, remote: str | None, label: str) -> None:
    """Make `path` a git repo, wired to `remote` and synced with it if given."""
    existed = gitutil.is_repo(path)

    if existed:
        ui.step(f"{label} repo already exists at {path}")
    elif remote:
        ui.step(f"cloning {label} from {remote}")
        res = gitutil.clone(remote, path)
        if not res.ok:
            # An empty remote cannot always be cloned into a usable checkout;
            # fall back to init + remote so setup still succeeds.
            ui.warn(f"clone failed ({res.stderr.strip() or 'unknown error'})")
            ui.step(f"initialising empty {label} repo at {path} instead")
            gitutil.init(path)
        else:
            ui.ok(f"cloned {label} into {path}")
    else:
        ui.step(f"initialising {label} repo at {path}")
        gitutil.init(path)

    if not gitutil.is_repo(path):
        raise CommandError(f"Failed to create a git repo at {path}.")

    outer = gitutil.containing_repo(path)
    if outer:
        ui.warn(f"note: this sits inside the git repo at {outer},")
        ui.warn(f"      which will list {path.name}/ as an untracked directory")

    if remote:
        gitutil.set_remote(path, remote)
        ui.ok(f"origin = {remote}")

        # Follow the remote's branch name rather than whatever `git init` chose
        # locally, or we would commit onto a parallel branch that never syncs.
        branch = gitutil.remote_default_branch(path) or gitutil.default_branch(path)
        if not gitutil.has_commits(path) and gitutil.default_branch(path) != branch:
            gitutil.checkout_branch(path, branch)

        res = gitutil.pull(path, branch)
        if res.ok:
            ui.ok(f"synced with origin/{branch}")
        else:
            ui.warn(f"could not pull origin/{branch}: {res.stderr.strip() or res.out}")

    # Give a still-empty repo something to commit so it has a branch to push.
    if not gitutil.has_commits(path):
        readme = path / "README.md"
        if not readme.exists():
            readme.write_text(
                f"# ctui {label} repo\n\nManaged by ctui. Do not hand-edit task metadata.\n"
            )
        _ensure_gitignore(path)
        if gitutil.commit_all(path, f"ctui: initialise {label} repo"):
            ui.ok("created initial commit")
        if remote:
            ui.step("run `ctui --sync` to push it to origin")


def _offer_dream_job() -> None:
    """Offer to install the nightly dream job, on the way out of setup.

    Left until after the config is written so that declining, or a crontab
    failure, cannot cost the user a working setup.
    """
    ui.heading("Nightly dream job")
    if not cron.available():
        ui.warn("no `crontab` on PATH — skipping (install it and run "
                "`ctui --install-dream`)")
        return

    try:
        if cron.installed():
            ui.step(f"already installed: {cron.current_line()}")
            if not ui.ask_confirm("Reinstall it (to change the time)?", default=False):
                return
        else:
            ui.info("`dream` reads each day's claude sessions and distils the "
                    "reusable\nlearnings into the wiki's dated pages.")
            if not ui.ask_confirm("Install the daily dream job?", default=True):
                ui.step("skipped — run `ctui --install-dream` later to add it")
                return

        while True:
            at = ui.ask_text("Time to run it (HH:MM):",
                             default=f"{cron.DEFAULT_HOUR:02d}:{cron.DEFAULT_MINUTE:02d}")
            try:
                hour, minute = cron.parse_time(at)
                break
            except cron.CronError as exc:
                ui.warn(str(exc))

        line = cron.install(_ctui_bin(), _claude_bin_or_none(), hour, minute)
    except cron.CronError as exc:
        ui.warn(f"could not install the dream job: {exc}")
        ui.step("run `ctui --install-dream` once that is sorted")
        return

    ui.ok("installed")
    ui.info(f"    {line}")


def _ensure_gitignore(repo: Path) -> None:
    """Keep OS/editor noise out of the synced repos."""
    gitignore = repo / ".gitignore"
    wanted = [".DS_Store", "*.swp", "__pycache__/"]
    existing = gitignore.read_text().splitlines() if gitignore.exists() else []
    missing = [line for line in wanted if line not in existing]
    if missing:
        body = "\n".join([*existing, *missing]).strip() + "\n"
        gitignore.write_text(body)


def cmd_setup(rc: Path | None = None) -> int:
    target_rc = rc or rc_path()
    ui.heading("ctui setup")

    current = load_or_none(target_rc)
    if current:
        ui.info(f"Found an existing config at {target_rc}.")
        if not ui.ask_confirm("Reconfigure it?", default=False):
            ui.info("Nothing changed.")
            return 0

    ui.info("\nRemotes are optional — leave one blank to keep that repo local-only.")
    tasks_remote = ui.ask_text(
        "Git remote for the tasks repo (optional):",
        default=(current.tasks_remote if current and current.tasks_remote else ""),
        allow_empty=True,
    )
    wiki_remote = ui.ask_text(
        "Git remote for the wiki repo:",
        default=(current.wiki_remote if current and current.wiki_remote else ""),
        allow_empty=True,
    )

    default_base = str(Path.home())
    if current:
        default_base = str(current.tasks_repo.parent)
    base = ui.ask_path(
        "Path to hold the local tasks and wiki checkouts:",
        default=default_base,
    ).resolve()

    tasks_repo = base / DEFAULT_TASKS_DIRNAME
    wiki_repo = base / DEFAULT_WIKI_DIRNAME
    if current:
        # Honour existing checkout locations if the base directory is unchanged.
        if current.tasks_repo.parent.resolve() == base:
            tasks_repo = current.tasks_repo
            if current.wiki_repo:
                wiki_repo = current.wiki_repo

    ui.heading("Tasks repo")
    _prepare_repo(tasks_repo, tasks_remote or None, "tasks")

    ui.heading("Wiki repo")
    _prepare_repo(wiki_repo, wiki_remote or None, "wiki")

    config = Config(
        tasks_repo=tasks_repo,
        wiki_repo=wiki_repo,
        tasks_remote=tasks_remote or None,
        wiki_remote=wiki_remote or None,
    )
    written = config.save(target_rc)

    _offer_dream_job()

    ui.heading("Done")
    ui.ok(f"tasks repo: {tasks_repo}")
    ui.ok(f"wiki repo:  {wiki_repo}")
    ui.ok(f"config:     {written}")
    ui.info(f"\nRun `ctui --init` in a project directory to create your first task.")
    return 0


# =====================================================================
# sync
# =====================================================================

def _sync_repo(path: Path, remote: str | None, label: str) -> bool:
    """Commit, pull, then push one repo. Returns False if anything went wrong."""
    ui.heading(f"{label}: {path}")
    if not gitutil.is_repo(path):
        ui.warn("not a git repo — skipping (re-run `ctui --setup`?)")
        return False

    healthy = True

    if gitutil.is_dirty(path):
        if gitutil.commit_all(path, f"ctui sync from {hostname()}"):
            ui.ok("committed local changes")
    else:
        ui.step("no local changes")

    if not remote:
        ui.step("no remote configured — local only")
        return healthy

    branch = gitutil.default_branch(path)

    res = gitutil.pull(path, branch)
    if res.ok:
        ui.ok(f"pulled origin/{branch}")
    else:
        ui.warn(f"pull failed: {res.stderr.strip() or res.out}")
        ui.warn("skipping push so the conflict can be resolved by hand")
        return False

    res = gitutil.push(path, branch)
    if res.ok:
        ui.ok(f"pushed origin/{branch}")
    else:
        ui.warn(f"push failed: {res.stderr.strip() or res.out}")
        healthy = False

    return healthy


def cmd_sync() -> int:
    config = load()
    all_ok = _sync_repo(config.tasks_repo, config.tasks_remote, "tasks")
    if config.wiki_repo:
        all_ok = _sync_repo(config.wiki_repo, config.wiki_remote, "wiki") and all_ok
    else:
        ui.heading("wiki")
        ui.step("no wiki repo configured")
    return 0 if all_ok else 1


# =====================================================================
# init
# =====================================================================

AGENT_TITLES = {
    CLAUDE: "claude  (Claude Code)",
    GEMINI: "gemini  (Antigravity CLI, agy)",
}


def _choose_agent(requested: str | None, default: str = CLAUDE) -> str:
    if requested:
        return requested
    available = available_agents()
    if len(available) < 2:
        return available[0] if available else CLAUDE
    choices = [Choice(title=AGENT_TITLES[a], value=a) for a in available]
    return ui.ask_select("Which agent should run this session?", choices,
                         default=default if default in available else None,
                         filterable=False)


def cmd_init(name: str | None = None, launch: bool = True,
             extra: list[str] | None = None, replace: bool = True,
             agent: str | None = None) -> int:
    config = load()
    cwd = Path.cwd().resolve()

    same_root = tasks_for_root(config.tasks_repo, cwd)
    if same_root and not name:
        ui.warn(f"{cwd} already has {len(same_root)} task(s):")
        for t in same_root:
            ui.info(f"    {t.task_id}  {t.name}")
        if not ui.ask_confirm("Create another task for this directory?", default=False):
            ui.info("Nothing created. Use `ctui --launch` to start a session in an existing task.")
            return 0

    task_name = name or ui.ask_text("Task name:", default=cwd.name)
    chosen = _choose_agent(agent) if launch else None

    try:
        task = create_task(config.tasks_repo, cwd, task_name)
    except TaskError as exc:
        raise CommandError(str(exc)) from exc

    ui.ok(f"created {task.dir}")
    ui.ok(f"root -> {task.root}")

    if not launch:
        ui.info("\nRun `ctui --launch` here to start a session in this task.")
        return 0

    return _launch(task, extra or [], config.tasks_repo, replace, chosen)


# =====================================================================
# launch
# =====================================================================

def _pick_task(tasks: list[Task], message: str) -> Task:
    if len(tasks) == 1:
        return tasks[0]
    choices = [
        Choice(title=f"{t.task_id}  {t.name}  [{t.host}]", value=t) for t in tasks
    ]
    return ui.ask_select(message, choices)


def _launch(task: Task, extra: list[str], tasks_repo: Path, replace: bool = True,
            agent: str = CLAUDE) -> int:
    try:
        agent_bin(agent)
    except LauncherError as exc:
        raise CommandError(str(exc)) from exc
    session_id = register_session(task, agent=agent)
    record_access(tasks_repo, task)
    ui.heading(f"launching {agent} in {task.root}")
    ui.step(f"session {session_id}")
    if agent == GEMINI:
        ui.step("agy has no system-prompt flag, so ctui's task instructions "
                "go in as the opening message")
    try:
        _, code = launch_session(task, extra, replace=replace, session_id=session_id,
                                 agent=agent)
    except LauncherError as exc:
        raise CommandError(str(exc)) from exc
    # execv replaced the process, so this is only reached in the no-exec path.
    return code


def cmd_launch(extra: list[str] | None = None, replace: bool = True,
               agent: str | None = None) -> int:
    config = load()
    cwd = Path.cwd().resolve()

    tasks = find_tasks_from_cwd(config.tasks_repo, cwd)
    if not tasks:
        raise CommandError(
            f"No ctui task covers {cwd}.\nRun `ctui --init` here to create one."
        )

    task = _pick_task(tasks, "Which task should this session belong to?")
    resolve_conversations(task)
    last = task.sessions[-1].agent if task.sessions else CLAUDE
    chosen = _choose_agent(agent, default=last)
    return _launch(task, extra or [], config.tasks_repo, replace, chosen)


# =====================================================================
# resume
# =====================================================================

SHELL_CHOICE = "__shell__"
BACK_CHOICE = "__back__"

SCOPE_LOCAL = "local"
SCOPE_GLOBAL = "global"
SCOPE_RECENT = "recent"
RECENT_LIMIT = 5


def _task_choices(tasks: list[Task]) -> list[Choice]:
    this_host = hostname()
    choices = []
    for t in tasks:
        n = len(t.sessions)
        bits = [f"{n} session{'s' if n != 1 else ''}"]
        if t.host != this_host:
            bits.append(t.host)
        if not t.root_exists:
            bits.append("root missing")
        choices.append(Choice(
            title=f"{t.task_id}  {t.name}  ({', '.join(bits)})",
            value=t,
        ))
    return choices


def _session_summary(session) -> str:
    text = f"{session.session_id[:8]}  ({session.created_display})"
    if session.agent != CLAUDE:
        text += f"  [{session.agent}]"
    if session.label:
        text += f"  {session.label}"
    if session.forked_from:
        text += f"  ↳ forked from {session.forked_from[:8]}"
    return text


def _session_choices(task: Task) -> list[Choice]:
    choices = [
        Choice(title=f"resume session {_session_summary(s)}", value=s.session_id)
        for s in reversed(task.sessions)
    ]
    choices.append(Choice(title="open a shell in the task root", value=SHELL_CHOICE))
    choices.append(Choice(title="← back to task list", value=BACK_CHOICE))
    return choices


def _fork_choices(task: Task) -> list[Choice]:
    choices = [
        Choice(title=f"fork session {_session_summary(s)}", value=s.session_id)
        for s in reversed(task.sessions)
    ]
    choices.append(Choice(title="← back to task list", value=BACK_CHOICE))
    return choices


def _tilde(path: Path) -> str:
    """Abbreviate the home prefix, to keep prompt labels readable."""
    try:
        return f"~/{path.relative_to(Path.home())}"
    except ValueError:
        return str(path)


def _resume_candidates(config, scope: str) -> tuple[list[Task], str]:
    """Tasks to offer for the given scope, plus a label for the prompt."""
    if scope == SCOPE_RECENT:
        tasks = recent_tasks(config.tasks_repo, RECENT_LIMIT)
        return tasks, f"{RECENT_LIMIT} most recently accessed"
    if scope == SCOPE_GLOBAL:
        return load_tasks(config.tasks_repo), "all tasks"
    cwd = Path.cwd().resolve()
    return find_tasks_from_cwd(config.tasks_repo, cwd), f"rooted at {_tilde(cwd)}"


def _no_candidates_error(config, scope: str) -> CommandError:
    if scope == SCOPE_RECENT:
        return CommandError(
            "No tasks have been opened on this machine yet.\n"
            "Try `ctui --resume --global` to pick from every task."
        )
    if scope == SCOPE_GLOBAL:
        return CommandError(
            f"No tasks found in {config.tasks_repo}.\n"
            "Run `ctui --init` in a project directory to create one."
        )
    return CommandError(
        f"No ctui task covers {Path.cwd().resolve()}.\n"
        "Run `ctui --init` here to create one, or `ctui --resume --global` "
        "to pick from every task."
    )


def cmd_resume(extra: list[str] | None = None, scope: str = SCOPE_LOCAL,
               replace: bool = True) -> int:
    config = load()
    tasks, label = _resume_candidates(config, scope)
    if not tasks:
        raise _no_candidates_error(config, scope)

    while True:
        task = _pick_task_for_resume(tasks, label)
        if not task.root_exists:
            ui.warn(f"task root {task.root} does not exist on this machine ({hostname()}).")
            if not ui.ask_confirm("Pick a different task?", default=True):
                return 1
            continue

        resolve_conversations(task)
        choice = ui.ask_select(
            f"{task.task_id} — {task.name}",
            _session_choices(task),
        )

        if choice == BACK_CHOICE:
            continue

        try:
            record_access(config.tasks_repo, task)
            if choice == SHELL_CHOICE:
                ui.heading(f"opening {os.environ.get('SHELL', 'a shell')} in {task.root}")
                ui.info("(exit the shell to come back)")
                return open_shell(task, replace=replace)
            ui.heading(f"resuming session {choice[:8]} in {task.root}")
            return resume_session(task, choice, extra or [], replace=replace)
        except LauncherError as exc:
            raise CommandError(str(exc)) from exc


def _pick_task_for_resume(tasks: list[Task], label: str) -> Task:
    return ui.ask_select(f"Select a task ({label}):", _task_choices(tasks))


# =====================================================================
# fork
# =====================================================================

def _fork(task: Task, parent_id: str, extra: list[str], tasks_repo: Path,
          replace: bool = True) -> int:
    try:
        ensure_forkable(task, parent_id)
    except LauncherError as exc:
        raise CommandError(str(exc)) from exc
    session_id = register_session(task, forked_from=parent_id)
    record_access(tasks_repo, task)
    ui.heading(f"forking session {parent_id[:8]} in {task.root}")
    ui.step(f"new session {session_id}")
    ui.step(f"{parent_id[:8]} is left untouched")
    try:
        _, code = fork_session(task, parent_id, extra, replace=replace,
                               session_id=session_id)
    except LauncherError as exc:
        raise CommandError(str(exc)) from exc
    return code


def cmd_fork(extra: list[str] | None = None, scope: str = SCOPE_LOCAL,
             replace: bool = True) -> int:
    """Branch a new session off an existing one, keeping the original intact.

    Same task scopes as --resume; the second prompt picks which session to
    branch from rather than which to continue.
    """
    config = load()
    tasks, label = _resume_candidates(config, scope)
    if not tasks:
        raise _no_candidates_error(config, scope)

    while True:
        task = _pick_task_for_resume(tasks, label)
        if not task.root_exists:
            ui.warn(f"task root {task.root} does not exist on this machine ({hostname()}).")
            if not ui.ask_confirm("Pick a different task?", default=True):
                return 1
            continue
        if not task.sessions:
            ui.warn(f"{task.task_id} has no sessions yet — nothing to fork.")
            ui.info("Use `ctui --launch` to start one.")
            if not ui.ask_confirm("Pick a different task?", default=True):
                return 1
            continue

        resolve_conversations(task)
        choice = ui.ask_select(
            f"{task.task_id} — {task.name}: fork which session?",
            _fork_choices(task),
        )
        if choice == BACK_CHOICE:
            continue
        return _fork(task, choice, extra or [], config.tasks_repo, replace)


# =====================================================================
# list (non-interactive convenience)
# =====================================================================

def cmd_list() -> int:
    config = load()
    tasks = load_tasks(config.tasks_repo)
    if not tasks:
        ui.info(f"No tasks in {config.tasks_repo}.")
        return 0
    this_host = hostname()
    for t in tasks:
        marker = " " if t.host == this_host else "*"
        flag = "" if t.root_exists else "  (root missing)"
        ui.info(f"{marker} {t.task_id}  {t.name}")
        ui.info(f"    host={t.host}  sessions={len(t.sessions)}  root={t.root}{flag}")
    if any(t.host != this_host for t in tasks):
        ui.info("\n* = task from another host")
    return 0


# =====================================================================
# view (the artifact browser)
# =====================================================================

def cmd_view(port: int = view.DEFAULT_PORT, serve: bool = True) -> int:
    config = load()
    try:
        server = view.make_server(config, port)
    except OSError as exc:
        raise CommandError(
            f"could not listen on {view.BIND_HOST}:{port} — {exc}\n"
            "Pick another port, or stop whatever is already using this one."
        ) from exc

    bound = server.server_address[1]
    url = f"http://{view.BIND_HOST}:{bound}/"
    ui.heading(f"ctui view — {url}")
    ui.step(f"tasks: {config.tasks_repo}")
    ui.step(f"tunnel: ssh -N -L {bound}:{view.BIND_HOST}:{bound} "
            f"{getpass.getuser()}@{hostname()}")
    ui.info("\nCtrl-C to stop.")

    if not serve:
        server.server_close()
        return 0

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        ui.info("\nStopped.")
    finally:
        server.server_close()
    return 0


# =====================================================================
# dream (the nightly wiki pass)
# =====================================================================

def _require_wiki(config) -> Path:
    if not config.wiki_repo:
        raise CommandError(
            "No wiki repo is configured. Re-run `ctui --setup` to add one."
        )
    if not gitutil.is_repo(config.wiki_repo):
        raise CommandError(
            f"{config.wiki_repo} is not a git repo. Re-run `ctui --setup`."
        )
    return config.wiki_repo


def cmd_dream(day: str | None = None, extra: list[str] | None = None,
              dry_run: bool = False) -> int:
    """Distil one day's sessions into the wiki's dated page.

    Runs unattended from cron, so it reports and moves on rather than aborting:
    one unreadable session must not cost the rest of the day's learnings.
    """
    config = load()
    wiki_repo = _require_wiki(config)

    try:
        target = date.fromisoformat(day) if day else dream.yesterday()
    except ValueError:
        raise CommandError(f"Expected a date like 2026-09-01, got {day!r}.") from None

    host = hostname()
    ui.heading(f"dream: {target.isoformat()} on {host}")

    digests = dream.collect(config.tasks_repo, target)
    if not digests:
        ui.step(f"no sessions were active on {target.isoformat()}")
        return 0

    page = wiki.ensure_page(wiki_repo, target, host)
    already = wiki.folded_sessions(page)
    pending = [d for d in digests if d.session_id not in already]

    ui.step(f"{len(digests)} session(s) active, {len(pending)} not yet distilled")
    if not pending:
        return 0

    staged = dream.stage_digests(target, pending)

    if dry_run:
        for item, path in staged:
            ui.info(f"    {item.task_id} {item.session_id[:8]}  {path}"
                    f"  ({len(item.body)} chars)")
        ui.step(f"would update {page}")
        return 0

    failures = 0
    for index, (item, digest_path) in enumerate(staged, start=1):
        label = f"{item.task_id} {item.session_id[:8]}"
        prompt = dream.dream_prompt(digest_path, page, item, index, len(staged))
        try:
            proc = dream._run_claude(prompt, wiki_repo, digest_path.parent, extra)
        except LauncherError as exc:
            raise CommandError(str(exc)) from exc
        except subprocess.TimeoutExpired:
            ui.warn(f"{label}: timed out after {dream.SESSION_TIMEOUT}s")
            failures += 1
            continue

        if proc.returncode != 0:
            ui.warn(f"{label}: claude exited {proc.returncode}: "
                    f"{(proc.stderr or proc.stdout).strip()[:300]}")
            failures += 1
            continue

        if dream.NOTHING_MARKER in proc.stdout:
            ui.step(f"{label}: nothing generalised")
        else:
            ui.ok(f"{label}: distilled")
        # Recorded even when nothing was written, so a re-run does not pay to
        # re-read a session that had nothing to give.
        wiki.record_folded(page, item.session_id, item.task_id, item.task_name)

    if gitutil.commit_all(wiki_repo, f"ctui dream: {target.isoformat()}"):
        ui.ok(f"committed {page.relative_to(wiki_repo)}")

    return 1 if failures else 0


# =====================================================================
# weave (the weekly topic-page pass)
# =====================================================================

def cmd_weave(week: str | None = None, extra: list[str] | None = None,
              dry_run: bool = False) -> int:
    """Fold a completed week's dated pages into the topic pages.

    Like dream this runs unattended from cron, so one failing topic reports and
    the rest of the week still lands.
    """
    config = load()
    wiki_repo = _require_wiki(config)

    try:
        day = weave.parse_week(week) if week else weave.last_week()
    except weave.WeaveError as exc:
        raise CommandError(str(exc)) from exc

    start, end = weave.week_bounds(day)
    label = weave.week_id(day)
    ui.heading(f"weave: {label} ({start.isoformat()} to {end.isoformat()})")

    topics = weave.collect(wiki_repo, day)
    if not topics:
        ui.step("no dated pages with content in that week")
        return 0

    # Only the path here, never ensure_topic_page: a dry run must not touch the
    # wiki, and folded_weeks reads a missing page as "nothing folded in yet".
    pending = []
    for topic in topics:
        page = wiki.topic_path(wiki_repo, topic.title)
        if label in wiki.folded_weeks(page):
            continue
        pending.append((topic, page))

    ui.step(f"{len(topics)} topic(s) with material, {len(pending)} not yet folded in")
    if not pending:
        return 0

    if dry_run:
        # Stage as a real run would, so the inputs can be inspected — the same
        # bargain `--dream --dry-run` offers.
        for topic, page in pending:
            staged = weave.stage(topic)
            ui.info(f"    {topic.title}: {topic.pages} page(s), {topic.days} day(s)"
                    f", {staged.stat().st_size} chars  {staged}"
                    f" -> {page.relative_to(wiki_repo)}")
        return 0

    failures = 0
    for index, (topic, page) in enumerate(pending, start=1):
        wiki.ensure_topic_page(wiki_repo, topic.title, topic.blurb)
        digest_path = weave.stage(topic)
        prompt = weave.weave_prompt(digest_path, page, topic, index, len(pending))
        try:
            proc = weave._run_claude(prompt, wiki_repo, digest_path.parent, extra)
        except LauncherError as exc:
            raise CommandError(str(exc)) from exc
        except subprocess.TimeoutExpired:
            ui.warn(f"{topic.title}: timed out after {weave.SESSION_TIMEOUT}s")
            failures += 1
            continue

        if proc.returncode != 0:
            ui.warn(f"{topic.title}: claude exited {proc.returncode}: "
                    f"{(proc.stderr or proc.stdout).strip()[:300]}")
            failures += 1
            continue

        report = weave.parse_report(proc.stdout)
        if weave.NOTHING_MARKER in proc.stdout:
            ui.step(f"{topic.title}: nothing new")
        elif report:
            ui.ok(f"{topic.title}: merged {report['merged']}, "
                  f"sharpened {report['sharpened']}, added {report['added']}, "
                  f"dropped {report['dropped']}")
        else:
            ui.ok(f"{topic.title}: woven")
        # Marked even when nothing changed, so a re-run does not pay to
        # re-read a week that had nothing to give this topic.
        wiki.record_folded_week(page, label, topic.days, topic.pages)

    if gitutil.commit_all(wiki_repo, f"ctui weave: {label}"):
        ui.ok(f"committed {wiki.topics_dir(wiki_repo).relative_to(wiki_repo)}/")

    return 1 if failures else 0


def cmd_install_weave(at: str | None = None, weekday: int | None = None) -> int:
    if not cron.available():
        raise CommandError("No `crontab` on PATH; cannot install the weave job.")
    load()
    try:
        hour, minute = (cron.parse_time(at) if at
                        else (cron.DEFAULT_WEAVE_HOUR, cron.DEFAULT_WEAVE_MINUTE))
        line = cron.install(_ctui_bin(), _claude_bin_or_none(), hour, minute,
                            job=cron.WEAVE_JOB,
                            weekday=cron.DEFAULT_WEEKDAY if weekday is None else weekday)
    except cron.CronError as exc:
        raise CommandError(str(exc)) from exc
    ui.ok("installed the weekly weave job")
    ui.info(f"    {line}")
    return 0


def cmd_uninstall_weave() -> int:
    if not cron.available():
        raise CommandError("No `crontab` on PATH.")
    try:
        removed = cron.uninstall(cron.WEAVE_JOB)
    except cron.CronError as exc:
        raise CommandError(str(exc)) from exc
    ui.ok("removed the weave job" if removed else "no weave job was installed")
    return 0


def cmd_install_dream(at: str | None = None) -> int:
    if not cron.available():
        raise CommandError("No `crontab` on PATH; cannot install the dream job.")
    load()  # fail early if ctui is not set up
    try:
        hour, minute = cron.parse_time(at) if at else (cron.DEFAULT_HOUR,
                                                       cron.DEFAULT_MINUTE)
        line = cron.install(_ctui_bin(), _claude_bin_or_none(), hour, minute)
    except cron.CronError as exc:
        raise CommandError(str(exc)) from exc
    ui.ok("installed the daily dream job")
    ui.info(f"    {line}")
    return 0


def cmd_uninstall_dream() -> int:
    if not cron.available():
        raise CommandError("No `crontab` on PATH.")
    try:
        removed = cron.uninstall()
    except cron.CronError as exc:
        raise CommandError(str(exc)) from exc
    ui.ok("removed the dream job" if removed else "no dream job was installed")
    return 0


def _ctui_bin() -> str:
    """Absolute path to this ctui, for the crontab entry."""
    found = shutil.which("ctui")
    if found:
        return str(Path(found).resolve())
    return f"{Path(sys.executable).resolve()} -m ctui"


def _claude_bin_or_none() -> str | None:
    try:
        return claude_bin()
    except LauncherError:
        return None
