import os
import subprocess
from pathlib import Path

import pytest

from ctui import gitutil
from ctui.config import Config


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """Keep every test off the real $HOME, git identity and hostname."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CTUI_RC", str(home / ".ctuirc"))
    monkeypatch.setenv("CTUI_HOSTNAME", "testhost")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "ctui test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "ctui test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.invalid")
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("[init]\n\tdefaultBranch = main\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(tmp_path / "gitconfig-system"))
    monkeypatch.setenv("CTUI_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("CTUI_CLAUDE_PROJECTS", str(tmp_path / "claude-projects"))
    monkeypatch.setenv("CTUI_AGY_BIN", str(tmp_path / "no-agy"))

    # A fake `crontab` backed by a file, so no test can reach the real one even
    # by accident. Tests that care install the real-shaped fake via `fake_cron`.
    forbidden = tmp_path / "no-crontab"
    forbidden.write_text("#!/bin/sh\necho 'refusing to touch the real crontab' >&2\nexit 1\n")
    forbidden.chmod(0o755)
    monkeypatch.setenv("CTUI_CRONTAB_BIN", str(forbidden))
    return home


@pytest.fixture
def fake_cron(tmp_path, monkeypatch):
    """A working `crontab` stand-in over a plain file.

    Emulates the real thing closely enough to matter: `-l` on an empty crontab
    exits non-zero with "no crontab for ...", which is the case ctui has to
    treat as empty rather than as a failure.
    """
    store = tmp_path / "crontab.txt"
    script = tmp_path / "fake-crontab"
    script.write_text(f"""#!/usr/bin/env python3
import sys, pathlib
store = pathlib.Path({str(store)!r})
if sys.argv[1:] == ["-l"]:
    if not store.exists():
        sys.stderr.write("no crontab for tester\\n")
        sys.exit(1)
    sys.stdout.write(store.read_text())
elif sys.argv[1:] == ["-r"]:
    store.unlink(missing_ok=True)
elif sys.argv[1:] == ["-"]:
    store.write_text(sys.stdin.read())
else:
    sys.stderr.write(f"unexpected args: {{sys.argv[1:]}}\\n")
    sys.exit(2)
""")
    script.chmod(0o755)
    monkeypatch.setenv("CTUI_CRONTAB_BIN", str(script))
    return store


@pytest.fixture
def tasks_repo(tmp_path):
    repo = tmp_path / "tasks"
    gitutil.init(repo)
    (repo / "README.md").write_text("tasks\n")
    gitutil.commit_all(repo, "init")
    return repo


@pytest.fixture
def config(tasks_repo, tmp_path, monkeypatch):
    wiki = tmp_path / "wiki"
    gitutil.init(wiki)
    cfg = Config(tasks_repo=tasks_repo, wiki_repo=wiki)
    cfg.save(Path(os.environ["CTUI_RC"]))
    return cfg


@pytest.fixture
def project(tmp_path):
    """A stand-in for a user's project directory."""
    p = tmp_path / "proj"
    (p / "sub" / "deep").mkdir(parents=True)
    return p


@pytest.fixture
def bare_remote(tmp_path):
    """An empty bare repo usable as an `origin`."""
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(remote)],
                   check=True, capture_output=True)
    return remote


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    """A fake `claude` that records its cwd and argv as JSON instead of running.

    JSON rather than one-arg-per-line because --append-system-prompt is multi-line.
    """
    log = tmp_path / "claude-invocations.jsonl"
    script = tmp_path / "fake-claude"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        f"with open({str(log)!r}, 'a') as fh:\n"
        "    fh.write(json.dumps({'cwd': os.getcwd(), 'argv': sys.argv[1:]}) + '\\n')\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("CTUI_CLAUDE_BIN", str(script))
    return log


@pytest.fixture
def fake_agy(tmp_path, monkeypatch):
    log = tmp_path / "agy-invocations.jsonl"
    script = tmp_path / "fake-agy"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys, uuid\n"
        "argv = sys.argv[1:]\n"
        "cid = str(uuid.uuid4())\n"
        "if '--log-file' in argv:\n"
        "    with open(argv[argv.index('--log-file') + 1], 'a') as fh:\n"
        "        fh.write('I1210 16:30:27.770314 1 server.go:336] Creating CLI server backend\\n')\n"
        "        fh.write(f'I1210 16:30:29.035856 709 server.go:1373] Created conversation {cid} (backend=BACKEND_TYPE_UNSPECIFIED)\\n')\n"
        f"with open({str(log)!r}, 'a') as fh:\n"
        "    fh.write(json.dumps({'cwd': os.getcwd(), 'argv': argv, 'conversation_id': cid}) + '\\n')\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("CTUI_AGY_BIN", str(script))
    return log
