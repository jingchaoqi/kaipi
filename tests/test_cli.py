from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from kaipi import cli, core, graph, i18n, ledger, views
from kaipi.model import Message, ReferenceEdge, Usage
from kaipi.providers import Reply
from kaipi.store import list_sessions
from tests.conftest import Builder


class Echo:
    model = "fake"

    def complete(self, system: str, messages: list[Message], cache_points: list[int]) -> Reply:
        last = messages[-1]["content"][-1]["text"]
        return Reply(
            content=[{"type": "text", "text": f"echo:{last}"}],
            stop_reason="end_turn",
            usage=Usage(input_uncached=len(str(messages)) // 4, output=5),
        )

    def count_tokens(self, text: str) -> int:
        return len(text) // 4


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(core.Session, "_build", lambda self, model: Echo())
    # a configured machine: the onboarding gate is about a fresh install, not about these
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("KAIPI_MODEL", "claude-opus-5")
    (tmp_path / "AGENTS.md").write_text("Run tests with pytest.")
    return tmp_path


@pytest.fixture
def distinct_node_suffixes(monkeypatch: pytest.MonkeyPatch) -> None:
    # Random six-character suffixes can be parsed as node numbers (346894 or N12345).
    ids = iter(("node-ROOT01", "node-MAIN02", "node-SIDE03", "node-JOIN04"))
    monkeypatch.setattr("kaipi.agent.new_id", ids.__next__)


@pytest.mark.usefixtures("distinct_node_suffixes")
def test_cli_end_to_end(repo: Path) -> None:
    r = CliRunner()
    out = r.invoke(cli.app, ["-c"], input="first task\n/tree\n/quit\n")
    assert out.exit_code == 0, out.output
    assert "echo:first task" in out.output and "[" in out.output
    s = core.Session(repo)
    assert "AGENTS.md" in s.log.state.system_prompt and s.leaf is not None
    root = s.leaf
    # a second trunk turn (pinned, so an equally deep sibling cannot steal the trunk),
    # then go back to root and open an exploration
    assert r.invoke(cli.app, ["-c"], input="second\n/quit\n").exit_code == 0
    second = core.Session(repo).leaf or ""
    assert r.invoke(cli.app, ["trunk", "pin", second[-6:]]).exit_code == 0
    assert r.invoke(cli.app, ["go", root[-6:]]).exit_code == 0
    out = r.invoke(cli.app, ["-c"], input="explore\n/quit\n")
    assert "探索" in out.output
    s = core.Session(repo)
    side = s.leaf or ""
    assert side != root
    out = r.invoke(cli.app, ["tree"])
    assert out.exit_code == 0 and "explore" in out.output and "主干上下文" in out.output
    # graft the exploration leaf onto the trunk leaf
    assert "固定：" + s.name(second) in r.invoke(cli.app, ["trunk"]).output
    assert r.invoke(cli.app, ["go", second[-6:]]).exit_code == 0
    out = r.invoke(cli.app, ["graft", side[-6:], "--depth", "leaf"])
    assert out.exit_code == 0 and "leaf:" in out.output and "主干上下文" in out.output
    out = r.invoke(cli.app, ["-c"], input="merge\n/quit\n")
    assert out.exit_code == 0
    s = core.Session(repo)
    assert s.log.state.edges and s.log.state.edges[-1].src_id == side
    assert "<kaipi:graft" in str(s.log.state.nodes[s.leaf or ""].payload[0])
    # archive the exploration, then restore it
    out = r.invoke(cli.app, ["archive", side[-6:]])
    assert out.exit_code == 0 and "1 个节点" in out.output and "仅追加" in out.output
    out = r.invoke(cli.app, ["ledger"])
    assert out.exit_code == 0 and "探索分支" in out.output and "已归档" in out.output
    assert r.invoke(cli.app, ["restore", side[-6:]]).exit_code == 0
    out = r.invoke(cli.app, ["trunk", "pin", side[-6:]])
    assert out.exit_code == 0 and "主干已固定" in out.output
    assert "当前位置已移到" in out.output and core.Session(repo).leaf == side
    assert "固定：" + s.name(side) in r.invoke(cli.app, ["trunk"]).output
    assert r.invoke(cli.app, ["sessions"]).output.count("轮") == 1


@pytest.mark.parametrize(
    "args",
    [
        "N2 --depth",
        "--depth leaf",
        "--with-tool t1",
        "N2 --with-tool",
        "N2 --depth bad",
        "N2 --unknown",
        "N2 --depth leaf --depth branch",
        "N2 --remove --depth leaf",
        "N2 --with-tool t1 --remove",
        "N2 extra",
    ],
)
def test_invalid_graft_leaves_session_usable(repo: Path, args: str) -> None:
    result = CliRunner().invoke(
        cli.app, [], input=f"root\nside\n/go N1\n/graft {args}\nnext\n/quit\n"
    )
    assert result.exit_code == 0, result.exception
    assert "/graft" in result.output and "echo:next" in result.output
    assert not core.Session(repo).log.state.edges


def test_graft_accepts_tool_ids_before_depth(repo: Path) -> None:
    from tests.test_agent import FakeProvider, call, text

    s = core.Session(repo, new=True)
    s.rename("graft")
    s._provider = FakeProvider(
        [text("ok"), call("t1", "echo one"), call("t2", "echo two"), text("ok")]
    )
    core.run_input(s, "root")
    core.run_input(s, "side")
    result = CliRunner().invoke(
        cli.app, ["-c"], input="/go N1\n/graft N2 --with-tool t1 t2 --depth branch\n/quit\n"
    )
    assert result.exit_code == 0
    s = core.Session(repo)
    (edge,) = s.pending
    assert edge.depth == "branch" and edge.include_tool_outputs == ["t1", "t2"]
    graft = s.inspect_context("next").grafts[0].text
    assert "one" in graft and "two" in graft


def test_bad_node_ref(repo: Path) -> None:
    r = CliRunner()
    r.invoke(cli.app, ["-c"], input="x\n/quit\n")
    out = r.invoke(cli.app, ["go", "zzzzzz"])
    assert out.exit_code != 0


def test_retired_commands_leave_the_terminal_usable(repo: Path) -> None:
    runner = CliRunner()
    assert runner.invoke(cli.app, ["canvas"]).exit_code == 2
    result = runner.invoke(cli.app, ["-c"], input="/canvas\n/cli\nhello\n/quit\n")
    assert result.exit_code == 0, result.output
    assert "未知命令 /canvas" in result.output and "未知命令 /cli" in result.output
    assert "echo:hello" in result.output and len(core.Session(repo).log.state.nodes) == 1
    assert not (repo / ".kaipi" / "lock.json").exists()


def test_cli_continues_a_session_created_by_another_client(repo: Path) -> None:
    session = core.Session(repo, new=True)
    question = core.input_text("notes [file1]", [{"name": "notes.txt", "data": "YWJj"}])
    root, _ = core.run_input(session, question)
    before = session.log.path.read_bytes()
    result = CliRunner().invoke(cli.app, ["-r", session.log.path.stem], input="next\n/quit\n")
    assert result.exit_code == 0, result.output
    assert "notes [file1]" in result.output and "echo:next" in result.output
    resumed = core.Session(repo)
    assert resumed.log.path.read_bytes().startswith(before)
    assert resumed.leaf and resumed.log.state.nodes[resumed.leaf].parent_id == root
    assert resumed.state()["nodes"][0]["attachments"]


def test_refuses_when_open_elsewhere(repo: Path) -> None:
    import json
    import os

    (repo / ".kaipi").mkdir(exist_ok=True)
    (repo / ".kaipi" / "lock.json").write_text(
        json.dumps({"pid": os.getppid(), "surface": "canvas", "url": "http://127.0.0.1:9/"})
    )
    try:
        out = CliRunner().invoke(cli.app, ["go", "x"])
        assert out.exit_code == 1 and f"进程 {os.getppid()}" in out.output
        assert CliRunner().invoke(cli.app, ["tree"]).exit_code == 0  # read-only still fine
    finally:
        core.release_lock(repo)


def test_explore_from_trunk_leaf(repo: Path) -> None:
    r = CliRunner()
    out = r.invoke(cli.app, ["-c"], input="one\n/explore look around\n/tree\n/quit\n")
    assert out.exit_code == 0, out.output
    s = core.Session(repo)
    root = [n for n in s.log.state.nodes.values() if n.parent_id is None][0].id
    assert s.log.state.trunk_pin == root and s.leaf != root
    assert "探索" in out.output


def test_exploration_warns_once_without_prompting_or_cleaning(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.test_agent import FakeProvider, call, text

    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    s = core.Session(repo, new=True)
    root = Builder(s.log).node(None, "root")
    s.go(root)
    draft = repo / "draft.txt"
    draft.write_text("manual edits")
    s._provider = FakeProvider([call("t1", "touch trial"), call("t2", "touch trial2"), text("ok")])
    cli.cli_turn(s, "look", explore=True)
    assert capsys.readouterr().out.count("git status") == 1
    assert s.dirty and graph.trunk(s.log.state) == root
    assert draft.read_text() == "manual edits" and (repo / "trial").exists()
    s.go(root)
    s.pin(root)
    assert (repo / "trial2").exists()


def test_removed_rewind_cannot_change_files_or_cursor(repo: Path) -> None:
    r = CliRunner()
    r.invoke(cli.app, ["-c"], input="one\ntwo\n/quit\n")
    s = core.Session(repo)
    assert "rewind" not in r.invoke(cli.app, ["--help"]).output
    assert "/rewind" not in "\n".join(views.cmd_help(s))
    assert r.invoke(cli.app, ["rewind", "N1"]).exit_code != 0
    out = r.invoke(cli.app, ["-c"], input="/rewind N1 both\n/go\n\n/quit\n")
    assert out.exit_code == 0 and "未知命令 /rewind" in out.output
    assert "目标节点（回车取消）" in out.output
    assert core.Session(repo).leaf == s.leaf
    assert (repo / "AGENTS.md").read_text() == "Run tests with pytest."


@pytest.mark.parametrize(
    ("keys", "target"),
    [
        ("\r", "N3"),
        ("\x03", None),
        ("\x1b[A\r", "N2"),
        ("\x1b[D\r", "N1"),
        ("\x1b[D\x1b[C\r", "N3"),  # return to the child just left
        ("\x1b[A\x1b[A\x1b[C\r", "N2"),  # prefer the trunk child
        ("\x1b[B\x1b[C\r", "N3"),  # end/leaf boundaries do not wrap
        ("\x1b[A\x1b[A\x1b[A\x1b[D\r", "N1"),
        ("\x1b[D\x1b", None),
    ],
)
def test_tree_navigator_directions_and_cancel(
    repo: Path, monkeypatch: pytest.MonkeyPatch, keys: str, target: str | None
) -> None:
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from kaipi import tui

    CliRunner().invoke(cli.app, ["-c"], input="one\ntwo\n/go N1\nside\n/quit\n")
    s = core.Session(repo)
    before = s.log.path.read_text()
    leaf = s.leaf
    monkeypatch.setenv("TERM", "xterm-256color")
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text(keys)
        picked = tui.pick_node(s)
    assert (s.name(picked) if picked else None) == target
    assert s.leaf == leaf and s.log.path.read_text() == before
    assert [line for _, line in views.tree_rows(s)] == views.cmd_tree(s)[:-1]
    compact = "\n".join(line for _, line in views.tree_rows(s, compact=True))
    assert "├─" in compact and "└─" in compact
    assert "当前" in compact and "主干" in compact
    assert "$" not in compact and "tokens" not in compact


@pytest.mark.parametrize("command", ["tree", "go"])
def test_tree_and_go_share_navigator(
    repo: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    CliRunner().invoke(cli.app, ["-c"], input="one\ntwo\n/quit\n")
    s = core.Session(repo)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("KAIPI_PLAIN", raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text("\x1b[D\r")
        assert cli.slash(s, views.parse_slash(f"/{command}"))
    assert s.name(s.leaf) == "N1"
    assert s.name(graph.trunk(s.log.state)) == "N2", "jumping preserves the trunk"


def test_tree_navigator_scrolls_to_current_node(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from prompt_toolkit.application import Application, create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from kaipi import tui

    CliRunner().invoke(cli.app, ["-c"], input="question\n" * 18 + "/quit\n")
    session = core.Session(repo)
    monkeypatch.setenv("TERM", "xterm-256color")
    original_run = Application.run
    visible: list[list[int]] = []

    def run(app: Application[str | None]) -> str | None:
        def rendered(app: Application[str | None]) -> None:
            info = app.layout.current_window.render_info
            if info:
                visible.append(info.displayed_lines)

        app.after_render += rendered
        return original_run(app)

    monkeypatch.setattr(Application, "run", run)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text("\r")
        assert tui.pick_node(session) == session.leaf
    assert visible and 17 in visible[0]
    assert all(len(lines) <= 10 for lines in visible)


def test_navigator_filters_archived_nodes_but_static_tree_keeps_them(repo: Path) -> None:
    CliRunner().invoke(cli.app, ["-c"], input="one\ntwo\n/go N1\nside\n/quit\n")
    s = core.Session(repo)
    views.cmd_archive(s, "N2")
    live = [s.name(nid) for nid, _ in views.tree_rows(s, compact=True, live_only=True)]
    assert live == ["N1", "N3"]
    assert "N2" in "\n".join(views.cmd_tree(s))


@pytest.mark.parametrize("length", [40, 1100])
def test_deep_tree_keeps_node_numbers_and_questions(repo: Path, length: int) -> None:
    from kaipi import tui

    s = core.Session(repo)
    first = Builder(s.log).node(None, "问题")
    nodes = s.log.state.nodes
    s.leaf = first
    for i in range(2, length + 1):
        nid = f"node{i}"
        nodes[nid] = nodes[first].model_copy(update={"id": nid, "parent_id": s.leaf, "seq": i})
        s.leaf = nid
    for compact, width in [(True, 37), (True, 77), (False, 77)]:
        rows = views.tree_rows(s, compact=compact, live_only=compact, width=width)
        assert [nid for nid, _ in rows] == list(nodes)
        for i, (_, row) in enumerate(rows, 1):
            shown = tui.short_line(views.plain(row), width, collapse=False)
            assert f"N{i}" in shown and "问题" in shown


def test_stale_pin_still_protects_the_trunk(repo: Path) -> None:
    from kaipi import graph

    r = CliRunner()
    r.invoke(cli.app, ["-c"], input="one\ntwo\n/quit\n")
    s = core.Session(repo)
    root = [n for n in s.log.state.nodes.values() if n.parent_id is None][0].id
    two = s.leaf or ""
    r.invoke(cli.app, ["trunk", "pin", two])
    r.invoke(cli.app, ["-c"], input="three\n/quit\n")  # extends the pinned leaf: pin follows
    three = core.Session(repo).leaf or ""
    r.invoke(cli.app, ["archive", three])  # pin now points at an archived node
    st = core.Session(repo).log.state
    assert st.trunk_pin == three and graph.trunk(st) == two  # stale pin, heuristic trunk
    r.invoke(cli.app, ["go", root])  # leaving the heuristic trunk leaf must re-pin it
    st = core.Session(repo).log.state
    assert st.trunk_pin == graph.trunk(st) == two


def test_kaipi_dir_ignores_itself(repo: Path) -> None:
    """Session state lives in the user's repo, so it has to stay out of their git status."""
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    CliRunner().invoke(cli.app, ["-c"], input="one\n/quit\n")
    assert (repo / ".kaipi" / ".gitignore").read_text() == "*\n"
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout
    assert ".kaipi" not in status, f"kaipi dirtied the user's working tree: {status}"


def test_read_only_commands_do_not_create_a_session(repo: Path) -> None:
    r = CliRunner()
    for cmd in (["tree"], ["ledger"], ["trunk"]):
        out = r.invoke(cli.app, cmd)
        assert out.exit_code == 0 and "这个目录还没有会话" in out.output
    assert not (repo / ".kaipi" / "sessions").exists()
    assert r.invoke(cli.app, ["sessions"]).output == ""
    r.invoke(cli.app, ["-c"], input="one\n/quit\n")  # now there is one
    assert "主干上下文" in r.invoke(cli.app, ["tree"]).output


def test_session_leaves_git_history_and_legacy_refs_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(core.Session, "_build", lambda self, model: Echo())
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "a.py").write_text("x = 1\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=tmp_path,
        check=True,
    )

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=tmp_path, capture_output=True, text=True, check=False
        ).stdout

    def files() -> list[str]:
        return sorted(
            str(p.relative_to(tmp_path))
            for p in tmp_path.rglob("*")
            if ".git/" not in str(p.relative_to(tmp_path)) + "/"
        )

    git("update-ref", "refs/kaipi/old/n1", "HEAD")
    refs = git("for-each-ref", "refs/kaipi")
    assert refs
    before = files()
    s = core.Session(tmp_path, new=True)
    for text in ("one", "two"):
        cli.run_input(s, text, lambda k, t: None)
    s.save()
    assert not (tmp_path / ".kaipi" / "index").exists()
    assert git("for-each-ref", "refs/kaipi") == refs
    shutil.rmtree(tmp_path / ".kaipi")
    assert files() == before
    assert not git("fsck")
    assert "init" in git("log", "--oneline"), "history intact"
    assert not git("status", "--porcelain"), "working tree clean"


def test_switching_the_model_takes_effect_on_the_next_turn(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`/model` is not a new-session affair: the next turn of this session runs on the
    model it names, the status bar says so, and the session's starting model is only a
    record."""
    built: list[str] = []

    def build(self: core.Session, spec: str) -> Echo:
        built.append(spec)
        return Echo()

    monkeypatch.setattr(core.Session, "_build", build)
    r = CliRunner()
    assert r.invoke(cli.app, ["-c"], input="first\n/quit\n").exit_code == 0
    assert built == ["claude-opus-5", "claude-haiku-4-5"]  # independent opening title

    monkeypatch.setenv("KAIPI_MODEL", "kimi-anthropic-cn/kimi-k2.7-code")
    out = r.invoke(cli.app, ["-c"], input="second\n/quit\n")
    assert out.exit_code == 0, out.output
    bar = next(line for line in out.output.splitlines() if line.startswith("kaipi  "))
    assert "kimi-anthropic-cn/kimi-k2.7-code" in bar
    assert built[-1] == "kimi-anthropic-cn/kimi-k2.7-code"
    assert core.Session(repo).log.state.model == "claude-opus-5", "the start is a record"


@pytest.mark.skipif(not hasattr(__import__("os"), "openpty"), reason="needs a pty")
def test_the_tty_surface_keeps_input_and_status_at_the_bottom(repo: Path) -> None:
    """On a real terminal the loop is prompt_toolkit's: a prompt with the status bar under
    it. Drive it through a pty: a query opens temporarily, Esc restores the prompt, and
    /quit ends it. The child is a real process that cannot see this test's fake provider."""
    import fcntl
    import os
    import select
    import struct
    import termios
    import time

    master, slave = os.openpty()
    # a fresh pty is 0x0; the toolbar needs rows to be drawn in
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
    child = subprocess.Popen(
        [sys.executable, "-c", "from kaipi.cli import app; app()"],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
        env={**os.environ, "TERM": "xterm-256color"},
    )
    os.close(slave)

    def read_until(marker: str, timeout: float = 20.0) -> str:
        buf, end = b"", time.time() + timeout
        while marker.encode() not in buf and time.time() < end:
            if select.select([master], [], [], 0.2)[0]:
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    break
                buf += chunk
                if b"\x1b[6n" in chunk:
                    # the bar is drawn only once the cursor row is known; a real terminal
                    # answers this cursor-position request, so the test terminal does too
                    os.write(master, b"\x1b[5;1R")
        return buf.decode(errors="replace")

    try:
        first = read_until("累计")  # the bar is drawn after the prompt line
        assert "root>" in first and "上下文" in first, "input above, status bar below"
        os.write(master, b"/trunk\r")
        panel = read_until("Esc", timeout=10)
        assert "主干" in panel and "\x1b[?1049h" in panel
        os.write(master, b"\x1b")
        restored = read_until("累计", timeout=10)
        assert "\x1b[?1049l" in restored and "root>" in restored
        assert "主干" not in restored.split("\x1b[?1049l")[-1]
        previous = list_sessions(repo)
        os.write(master, b"/new\r")
        fresh = read_until("累计", timeout=10)
        assert "\x1b[3J" in fresh and "已开始新会话" in fresh and "root>" in fresh
        assert len(list_sessions(repo)) == 1 and list_sessions(repo) != previous
        os.write(master, b"/quit\r")
        read_until("\x00", timeout=5)  # drain until the child closes the pty
    finally:
        child.kill()
        child.wait()
        os.close(master)


def test_help_lists_every_command(repo: Path) -> None:
    out = CliRunner().invoke(cli.app, ["-c"], input="/help\n/quit\n")
    assert out.exit_code == 0
    assert "/continue" not in out.output
    for name, cmd in views.COMMANDS.items():
        assert f"/{name}" in out.output and i18n.tr(cmd.description) in out.output


def test_status_reports_cursor_context_and_selected_model_without_mutating_or_calling_api(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KAIPI_MODEL", "deepseek-anthropic/custom")
    s = core.Session(repo)
    s.pricing.models["custom"] = ledger.Price(provider="deepseek", context=10_000)
    s.pricing.models["fake"] = ledger.Price(input=1, output=2)
    b = Builder(s.log)
    main = b.node(None, "main", tokens=1200)
    side = b.node(None, "side", tokens=300)
    views.cmd_trunk(s, main)
    views.cmd_go(s, side)
    s.pending = [ReferenceEdge(src_id=main, dst_id="")]
    s.save()
    log, cursor = s.log.path.read_bytes(), s.cursor_path.read_bytes()

    def no_api(*args: object) -> None:
        pytest.fail("status must not construct a model client")

    monkeypatch.setattr(core.Session, "_build", no_api)
    lines = views.verb(s, views.parse_slash("/status")) or []
    fields = dict(re.findall(r"^  (\S+) {2,}(.+)$", "\n".join(lines), re.MULTILINE))
    assert fields["模型"] == "deepseek-anthropic/custom"
    assert fields["提供商"] == "deepseek-anthropic"
    assert fields["位置"] == "N2 · 探索（只读） · 主干 N1"
    assert "300 tokens" in fields["上下文"] and "3.0%" in fields["上下文"]
    assert "1,200" not in fields["上下文"] and "待嫁接内容未计入" in "\n".join(lines)
    assert fields["待嫁接"] == "1 个节点"
    assert "输入 1,500" in fields["累计用量"]
    assert fields["会话费用"] == f"${ledger.total_cost(s.log.state, s.pricing):.4f} (价格表估算)"
    assert s.log.path.read_bytes() == log and s.cursor_path.read_bytes() == cursor


def test_status_handles_empty_sessions_and_unknown_limits(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KAIPI_MODEL", "unlisted")
    s = core.Session(repo)
    text = "\n".join(views.cmd_status(s))
    assert "尚无请求记录" in text and "窗口 未知" in text and "主干续写" in text
    assert "未指定" in text and "未命名" in text and s.log.state.session_id in text
    assert "%" not in text
    s.leaf = Builder(s.log).node(None, "unknown model", tokens=125)
    text = "\n".join(views.cmd_status(s))
    assert "125 tokens" in text and "部分模型未计价" in text and "%" in text  # cache ratio


def test_status_is_available_in_cli_slash_commands_and_completion(repo: Path) -> None:
    from prompt_toolkit.completion import CompleteEvent
    from prompt_toolkit.document import Document

    from kaipi import tui

    core.Session(repo).save()
    runner = CliRunner()
    out = runner.invoke(cli.app, ["status"])
    assert out.exit_code == 0 and "会话费用" in out.output and "上下文" in out.output
    out = runner.invoke(cli.app, ["-c"], input="/status\n/quit\n")
    assert out.exit_code == 0 and "会话费用" in out.output
    completions = tui.SlashCompleter(core.Session(repo)).get_completions(
        Document("/st"), CompleteEvent()
    )
    assert [c.text for c in completions] == ["/status", "/statusline"]


def test_slash_completion_offers_commands_then_node_ids(repo: Path) -> None:
    from prompt_toolkit.completion import CompleteEvent
    from prompt_toolkit.document import Document

    from kaipi import tui

    CliRunner().invoke(cli.app, ["-c"], input="first question\n/quit\n")
    s = core.Session(repo)
    c = tui.SlashCompleter(s)

    def offers(text: str) -> list[tuple[str, str]]:
        return [
            (str(x.display_text), str(x.display_meta_text))
            for x in c.get_completions(Document(text), CompleteEvent())
        ]

    assert offers("hello") == []
    all_names = [d.split()[0] for d, _ in offers("/")]
    assert all_names == ["/help"] + [f"/{n}" for n in views.COMMANDS if n != "help"] + ["/continue"]
    assert offers("/canvas") == offers("/cli") == offers("/rewind") == []
    assert offers("//") == [] and offers("/ ") == []
    names = [d.split()[0] for d, _ in offers("/r")]
    assert names == ["/raw", "/restore", "/resume", "/rename", "/retry"]
    assert offers("/gr")[0][0].startswith("/graft [节点id]")
    ids = offers("/go ")
    assert ids and ids[0][0] == s.name(s.leaf) == "N1" and "first question" in ids[0][1]
    assert offers("/tree ") == [], "tree takes no node"


@pytest.mark.parametrize(
    ("keys", "expected"),
    [
        ("/tr\r", "/tree"),
        ("/tr\t\t\r", "/trunk"),
        ("/tr\x1b[B\r", "/trunk"),
        ("/tr\x1b[B\x1b[B\r", "/trunk"),
        ("/tr\t\x1b[B\r", "/trunk"),
        ("/r\x1b[B\x1b[B\r", "/resume"),
        ("/r\x1b[B\x1b[B\x1b[B\r", "/rename"),
        ("/r\x1b[B\x1b[A\r", "/raw"),
        ("/trx\x7f\r", "/tree"),
        ("/trx\x7f\x1b[B\r", "/trunk"),
        ("/re\x7f\x1b[B\r", "/restore"),
        ("/trx\x7f\x7f\x7f\r", "/help"),
        ("/go\r", "/go"),
        ("/go N\r", "/go N"),
        ("/gr\r", "/graft"),
        ("/exit\r", "/exit"),
        ("/\r", "/help"),
        ("/\x1b[B\r", "/tree"),
        ("/\x1b[B\x1b[B\r", "/raw"),
        ("/\x1b[B\x1b[A\r", "/help"),
        ("/\t\r", "/help"),
        ("/trx\x7f\x7f\x7f\x1b[B\r", "/tree"),
        ("/nope\r", "/nope"),
        ("hello\r", "hello"),
    ],
)
def test_enter_submits_slash_candidate(
    repo: Path, monkeypatch: pytest.MonkeyPatch, keys: str, expected: str
) -> None:
    import asyncio

    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from kaipi import tui

    monkeypatch.setenv("TERM", "xterm-256color")
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        terminal = tui.Terminal(core.Session(repo))

        async def submit() -> str:
            async def type_keys() -> None:
                # Let the asynchronous completion menu appear between keystrokes.
                for key in re.findall(r"\x1b\[[AB]|.", keys):
                    pipe.send_text(key)
                    await asyncio.sleep(0.02)
                    if terminal.session.default_buffer.text == "/":
                        state = terminal.session.default_buffer.complete_state
                        assert state and state.current_completion
                        if key in ("/", "\x7f"):
                            assert state.current_completion.text == "/help"

            typing = asyncio.create_task(type_keys())
            result = await terminal.session.prompt_async()
            await typing
            return result.strip()

        assert asyncio.run(submit()) == expected


@pytest.mark.parametrize(
    ("keys", "expected"),
    [
        ("/go \r", "/go N2"),
        ("/go \x1b[B\r", "/go N1"),
        ("/go \x1b[B\x1b[A\r", "/go N2"),
        ("/go N\x1b[B\r", "/go N1"),
        ("/go N1\r", "/go N1"),
        ("/go \t\x1b[B\r", "/go N1"),
        ("/go Nx\x7f\r", "/go N2"),
    ],
)
def test_enter_accepts_node_candidate_and_goes_to_selected_node(
    repo: Path, monkeypatch: pytest.MonkeyPatch, keys: str, expected: str
) -> None:
    import asyncio

    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from kaipi import tui

    monkeypatch.setenv("TERM", "xterm-256color")
    CliRunner().invoke(cli.app, ["-c"], input="first question\nsecond question\n/quit\n")
    session = core.Session(repo)
    assert len(session.log.state.nodes) == 2
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        terminal = tui.Terminal(session)

        async def submit() -> str:
            async def type_keys() -> None:
                for key in re.findall(r"\x1b\[[AB]|.", keys):
                    pipe.send_text(key)
                    await asyncio.sleep(0.02)

            typing = asyncio.create_task(type_keys())
            result = await terminal.session.prompt_async()
            await typing
            return result.strip()

        command = asyncio.run(submit())
        assert command == expected
        assert cli.slash(session, views.parse_slash(command))
        assert session.name(session.leaf) == expected.split()[1]


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [("ok", "已完成"), ("queued", "已完成"), ("stop", "已停止"), ("fail", "未完成")],
)
def test_turn_animates_while_waiting_without_polling_at_rest(
    repo: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, expected: str
) -> None:
    import time

    from prompt_toolkit.application import Application, create_app_session
    from prompt_toolkit.formatted_text import fragment_list_to_text, to_formatted_text
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from kaipi import tui

    class SlowEcho(Echo):
        def complete(self, system: str, messages: list[Message], points: list[int]) -> Reply:
            time.sleep(0.25)
            if outcome == "stop":
                raise KeyboardInterrupt
            if outcome == "fail":
                raise RuntimeError("test provider failure")
            return super().complete(system, messages, points)

    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(core.Session, "_build", lambda self, model: SlowEcho())
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        terminal = tui.Terminal(core.Session(repo))
        frames: set[str] = set()
        draft_sent = False
        accepted = False
        idle_drafts: list[tuple[bool, str]] = []
        fade_frames: list[tuple[float, tuple[str, ...]]] = []

        def rendered(app: Application[str]) -> None:
            nonlocal draft_sent, accepted
            if terminal.phase == "等待模型" and not terminal.done.is_set():
                frames.add(str(terminal.toolbar()))
                if outcome in {"ok", "queued"} and not draft_sent:
                    pipe.send_text("draft\r" if outcome == "queued" else "draft")
                    draft_sent = True
            if outcome == "ok" and terminal.phase == expected and not terminal.running:
                idle_drafts.append((app.is_running, app.current_buffer.text))
                colors = tuple(
                    style
                    for style, text, *_ in to_formatted_text(terminal.toolbar())
                    if text == "•"
                )
                fade_frames.append((time.monotonic(), colors))
                if not accepted and not terminal.fading():
                    accepted = True
                    pipe.send_text("\r")
            if (
                outcome in {"stop", "fail"}
                and terminal.phase == expected
                and not terminal.fading()
                and not accepted
            ):
                accepted = True
                pipe.send_text("\r")

        terminal.session.app.after_render += rendered
        assert not terminal.session.refresh_interval
        initial = fragment_list_to_text(to_formatted_text(terminal.toolbar()))
        assert initial.count("\n") == 2, "reserve the activity row before the first turn"
        assert terminal.turn("hello") == ("draft" if outcome == "ok" else "")
        assert [item.text for item in terminal.pending] == (
            ["draft"] if outcome == "queued" else []
        )
        assert len(frames) >= 3, "animation must continue while the provider is blocked"
        assert not terminal.running and not terminal.session.refresh_interval
        if outcome == "ok":
            assert idle_drafts and all(running and text == "draft" for running, text in idle_drafts)
            assert len({colors for _, colors in fade_frames}) >= 3
            assert set(fade_frames[-1][1]) == {"#707a82"}
            fade_started = terminal._fade_started_at
            assert fade_started is not None
            assert fade_frames[-1][0] - fade_started >= 0.5
        if outcome in {"ok", "queued"}:
            assert terminal.s.leaf is not None, "the same turn still completes and is recorded"
        else:
            assert terminal.s.leaf is None
            assert any(n.status == "aborted" for n in terminal.s.log.state.nodes.values())
        idle = fragment_list_to_text(to_formatted_text(terminal.toolbar()))
        assert (
            expected in idle
            and ("↑ 撤回最新排队消息" if outcome == "queued" else "等待输入") in idle
        )
        assert "Esc 停止" not in idle
        assert re.search(r" · \d+\.\d{3}s · ", idle)
        assert idle.count("\n") == initial.count("\n"), "completion must not change toolbar height"
        finished = terminal.finished_at
        assert finished is not None
        with monkeypatch.context() as clock:
            clock.setattr(time, "monotonic", lambda: finished + 100)
            assert fragment_list_to_text(to_formatted_text(terminal.toolbar())) == idle


@pytest.mark.parametrize("width", [40, 80])
@pytest.mark.parametrize("running", [False, True])
def test_activity_phase_changes_keep_separators_fixed_and_labels_centered(
    repo: Path, monkeypatch: pytest.MonkeyPatch, width: int, running: bool
) -> None:
    import time

    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.formatted_text import fragment_list_to_text, to_formatted_text
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput
    from prompt_toolkit.utils import get_cwidth

    from kaipi import tui

    monkeypatch.setattr(time, "monotonic", lambda: 10.0)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        terminal = tui.Terminal(core.Session(repo))
        monkeypatch.setattr(terminal, "columns", lambda: width)
        terminal.running = running
        terminal.started_at = 8.75
        positions = []
        for phase in (
            "就绪",
            "准备中",
            "等待模型",
            "执行命令",
            "处理结果",
            "等待重试",
            "整理回答",
            "整理结果",
            "生成标题",
            "正在停止",
            "已完成",
            "已停止",
            "未完成",
        ):
            terminal.phase = phase
            activity = fragment_list_to_text(to_formatted_text(terminal.toolbar())).splitlines()[1]
            label = activity[14:].split(" · ")[0]
            assert label.strip() == phase
            assert get_cwidth(label) == 8
            left, right = len(label) - len(label.lstrip()), len(label) - len(label.rstrip())
            assert abs(left - right) <= 1
            positions.append(
                [get_cwidth(activity[:i]) for i, char in enumerate(activity) if char == "·"]
            )
            assert activity.startswith("•" * 12 + "  ")
            assert get_cwidth(activity) < width
        assert len(positions[0]) == 2 and all(p == positions[0] for p in positions)


def test_question_panel_renders_background_instead_of_fragment_repr(repo: Path) -> None:
    from io import StringIO

    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import ColorDepth
    from prompt_toolkit.output.vt100 import Vt100_Output
    from prompt_toolkit.utils import get_cwidth

    from kaipi import tui

    stream = StringIO()
    output = Vt100_Output(
        stream,
        lambda: Size(rows=24, columns=32),
        default_color_depth=ColorDepth.DEPTH_24_BIT,
    )
    question = "介绍一下你自己，再看看中文换行和 emoji 👋"
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        terminal = tui.Terminal(core.Session(repo))
        terminal.echo(question)
    rendered = stream.getvalue()
    assert "48;2;48;52;59" in rendered, "the question needs an actual background escape"
    assert "bg:#30343b" not in rendered and "[(''" not in rendered and r"\n" not in rendered
    plain = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", rendered).replace("\r", "")
    lines = plain.splitlines()
    assert "root> " + question in "".join(line.rstrip() for line in lines).strip()
    assert all(get_cwidth(line) <= 31 for line in lines)
    assert lines[0] == "" and lines[1] == " " * 31 and lines[-2] == " " * 31


def test_terminal_tool_steps_are_two_bounded_lines(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput
    from prompt_toolkit.utils import get_cwidth

    from kaipi import tui

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        terminal = tui.Terminal(core.Session(repo))
        terminal.hook("text", "**检查项目结构和代码**，" + "了解实现细节" * 40)
        terminal.hook("cmd", "sed -n '1,240p' kaipi/cli.py\n" + "long/path/" * 60)
        terminal.hook("out", "hidden tool output\n" * 400)
        lines = capsys.readouterr().out.splitlines()
        plain = [re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", line) for line in lines]
        assert len(plain) == 2
        assert plain[0].startswith("  · 检查项目结构和代码") and "**" not in plain[0]
        assert plain[1].startswith("  $ sed")
        assert all(get_cwidth(line) <= 79 and line.rstrip().endswith("…") for line in plain)
        terminal.hook("phase", "等待模型")
        terminal.hook("cmd", "rg TODO kaipi")
        fallback = capsys.readouterr().out.splitlines()
        assert len(fallback) == 2 and "查看项目文件与代码" in fallback[0]


def test_terminal_answer_renders_markdown(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from kaipi import tui

    monkeypatch.delenv("NO_COLOR", raising=False)
    answer = (
        "### 检查结果\n\n**通过**，查看 `app.py`。\n\n- 第一项\n\n"
        "```python\nprint('ok')\n```\n\n| 项目 | 状态 |\n|---|---|\n| 检查 | 通过 |"
    )
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        terminal = tui.Terminal(core.Session(repo))
        terminal.hook("text", answer)
        terminal.flush_answer()
        rendered = capsys.readouterr().out
        plain = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", rendered)
        assert "检查结果" in plain and "通过，查看 app.py" in plain and "第一项" in plain
        assert "print" in plain and "ok" in plain and "项目" in plain and "状态" in plain
        assert all(line.startswith("  ") for line in plain.splitlines() if line.strip())
        assert "48;2;39;40;34" in rendered, "code must have an opaque background"
        from prompt_toolkit.formatted_text import fragment_list_to_text, to_formatted_text

        assert fragment_list_to_text(to_formatted_text(terminal.message())).endswith("\nroot> ")
        assert "**" not in plain and "###" not in plain and "`" not in plain
        assert "\x1b[1m" in rendered, "bold must be rendered as an actual terminal style"
        terminal.flush_answer()
        assert capsys.readouterr().out == "", "the answer is printed only once"


def test_compact_turn_preserves_full_tool_payload(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from kaipi import agent, tui

    command = "cat README.md\n" + "long/path/" * 50
    tool_output = "full tool output\n" * 440

    class Inspect(Echo):
        calls = 0

        def complete(self, system: str, messages: list[Message], points: list[int]) -> Reply:
            self.calls += 1
            blocks: list[dict[str, object]] = (
                [
                    {"type": "text", "text": "先检查项目文件"},
                    {"type": "tool_use", "id": "t1", "name": "bash", "input": {"command": command}},
                ]
                if self.calls == 1
                else [{"type": "text", "text": "**检查完成**"}]
            )
            return Reply(
                content=blocks,
                stop_reason="tool_use" if self.calls == 1 else "end_turn",
                usage=Usage(output=1),
            )

    monkeypatch.setattr(core.Session, "_build", lambda self, model: Inspect())
    monkeypatch.setattr(agent, "run_bash", lambda *args, **kwargs: tool_output)
    terminal = tui.Terminal(core.Session(repo))
    nid, _ = cli.run_input(terminal.s, "检查项目", hook=terminal.hook)
    shown = capsys.readouterr().out
    assert "先检查项目文件" in shown and "检查完成" in shown
    assert "full tool output" not in shown and "**" not in shown
    lines = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", shown).splitlines()
    ledger_line = next(i for i, line in enumerate(lines) if "缓存读取" in line)
    assert not lines[ledger_line - 1].strip() and not lines[ledger_line + 1].strip()
    payload = str(terminal.s.log.state.nodes[nid].payload)
    assert command in terminal.s.log.state.nodes[nid].payload[1]["content"][1]["input"]["command"]
    assert tool_output in terminal.s.log.state.nodes[nid].payload[2]["content"][0]["content"]
    assert "tool_use" in payload


def test_new_preserves_history_and_resets_cursor_usage_and_project_instructions(repo: Path) -> None:
    from kaipi.store import Log, list_sessions

    s = core.Session(repo)
    node = Builder(s.log).node(None, "old question", tokens=1234)
    s.leaf = node
    s.pending = [ReferenceEdge(src_id=node, dst_id="")]
    views.cmd_rename(s, "旧对话")
    s.save()
    previous, payload = s.log.path, s.log.path.read_bytes()
    (repo / "AGENTS.md").write_text("New project instructions")
    work = repo / "work.txt"
    work.write_text("keep working tree changes")

    views.cmd_new(s)
    assert s.log.path != previous and previous.read_bytes() == payload
    assert not s.log.state.nodes and s.leaf is None and not s.pending
    assert not s.log.state.name and ledger.total_cost(s.log.state, s.pricing) == 0
    assert "New project instructions" in s.log.state.system_prompt
    assert s.log.state.model == s.wanted_model()
    assert s._cursor().session == s.log.path.name
    assert work.read_text() == "keep working tree changes"
    for _ in range(3):
        views.cmd_new(s)
    assert set(list_sessions(repo)) == {previous, s.log.path}, "empty restarts do not pile up"
    views.cmd_resume(s, previous.stem)
    assert s.log.state.name == "旧对话" and node in s.log.state.nodes
    assert Log(previous).path.read_bytes() == payload


def test_new_in_plain_cli_starts_an_independent_conversation(repo: Path) -> None:
    from kaipi import context
    from kaipi.store import Log, list_sessions

    out = CliRunner().invoke(cli.app, [], input="old question\n/new\nnew question\n/quit\n")
    assert out.exit_code == 0 and "已开始新会话" in out.output
    before, after = [Log(path) for path in list_sessions(repo)]
    assert len(before.state.nodes) == len(after.state.nodes) == 1
    node = next(iter(after.state.nodes.values()))
    assert node.parent_id is None and context.user_input(node) == "new question"
    assert "old question" not in str(node.payload)


def test_new_discards_queued_old_inputs_and_recreates_terminal(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kaipi import tui

    s = core.Session(repo)
    prompts = iter(["old question", "/new", "new question", "/quit"])
    terminals = []
    asked = []

    class Terminal:
        def __init__(self, session: core.Session) -> None:
            assert session is s
            terminals.append(self)
            self.pending: list[tui.QueuedInput] = []
            self.paused = False
            if len(terminals) > 1:
                assert not s.log.state.nodes and s.leaf is None and not s.pending

        def prompt(self) -> str:
            return next(prompts)

        def echo(self, line: str) -> None:
            pass

        def turn(self, text: str, *, explore: bool = False) -> str:
            asked.append(text)
            cli.run_input(s, text, hook=lambda *_: None)
            if text == "old question":
                self.pending.append(tui.QueuedInput("stale queued question", {}))
                self.paused = True
            return ""

    monkeypatch.setattr(tui, "Terminal", Terminal)
    tui.loop(s)
    assert len(terminals) == 2 and asked == ["old question", "new question"]


def test_every_kaipi_is_a_fresh_conversation_unless_resumed(repo: Path) -> None:
    from kaipi.store import Log, list_sessions

    r = CliRunner()
    assert r.invoke(cli.app, [], input="first\n/quit\n").exit_code == 0
    assert r.invoke(cli.app, [], input="second\n/quit\n").exit_code == 0
    a, b = list_sessions(repo)
    assert len(Log(a).state.nodes) == 1 and len(Log(b).state.nodes) == 1, "two conversations"

    # an empty fresh start leaves nothing behind
    assert r.invoke(cli.app, [], input="/quit\n").exit_code == 0
    assert r.invoke(cli.app, [], input="/quit\n").exit_code == 0
    assert [p.name for p in list_sessions(repo)] == [a.name, b.name]

    # -c picks up the latest, -r a specific one, /resume switches inside a session
    assert r.invoke(cli.app, ["-c"], input="third\n/quit\n").exit_code == 0
    assert len(Log(b).state.nodes) == 2
    out = r.invoke(cli.app, ["-r", a.stem[-6:]], input="/rename 第一条线\n/tree\n/quit\n")
    assert out.exit_code == 0, out.output
    assert Log(a).state.name == "第一条线" and "  first" in out.output, "the tree of a"
    out = r.invoke(cli.app, ["-c"], input=f"/resume {a.stem[-6:]}\nfourth\n/quit\n")
    assert out.exit_code == 0, out.output
    assert "第一条线" in out.output and len(Log(a).state.nodes) == 2
    out = r.invoke(cli.app, ["sessions"])
    assert "第一条线" in out.output and "second" in out.output
    out = r.invoke(cli.app, ["-c"], input="/resume\n2\n/quit\n")  # 1 is the current one
    assert "这个目录里的会话" in out.output and "接上" in out.output


@pytest.mark.usefixtures("distinct_node_suffixes")
def test_nodes_are_shown_and_addressed_by_number(repo: Path) -> None:
    """N1, N2, ... in creation order is what the tree shows and what commands take; the
    internal id still resolves by prefix or suffix."""
    r = CliRunner()
    out = r.invoke(cli.app, [], input="one\ntwo\n/tree\n/go N1\n/go 2\n/go n1\n/quit\n")
    assert out.exit_code == 0, out.output
    assert "N1>" in out.output and "N2>" in out.output and "N1 " in out.output
    s = core.Session(repo)
    ids = list(s.log.state.nodes)
    assert s.log.state.label(ids[1]) == "N2" and s.log.state.label(None) == "root"
    assert s.resolve("N2") == ids[1] == s.resolve("2") == s.resolve(ids[1][-6:])
    assert s.leaf == ids[0], "the last /go n1 moved the cursor"
    with pytest.raises(ValueError):
        s.resolve("N9")


def test_a_deep_working_directory_does_not_push_the_numbers_off_the_bar(repo: Path) -> None:
    """The status bar is one line. A macOS $TMPDIR is 60 characters before it says anything,
    and a path allowed to run that long takes the context, the spend and the savings with it
    off the right-hand edge - which is what it did, on macOS only, until this was fixed."""
    deep = repo / "a-rather-long-directory-name" / "and-another-one" / "and-a-third-here"
    deep.mkdir(parents=True)
    s = core.Session(deep, new=True)

    def plain(width: int) -> str:
        return re.sub(r"\x1b\[[0-9;]*m", "", views.status(s, width))

    for width in (72, 80, 100, 120, 200):
        bar = plain(width)
        assert len(bar) <= width, f"the bar overflows {width} columns: {bar}"
        for part in ("上下文", "累计", "预计节省"):
            assert part in bar, f"{part} was pushed off a {width}-column bar"

    assert plain(120).count("…/") == 1, "the head of the path is elided, not the tail"
    assert "and-a-third-here" in plain(120), "the end of the path is the useful end"
    assert "and-a-third-here" not in plain(72), "at 72 columns the path is what yields"


def test_a_graft_summary_stays_with_the_session_provider(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The packaged cheap model belongs to Anthropic. A user configured for another vendor
    has no key for it - and never asked for their conversation to go there."""
    asked: list[str] = []

    def spy(self: core.Session, model: str) -> Echo:
        asked.append(model)
        if not model.startswith("claude-"):  # this machine is configured for Anthropic only
            raise ValueError(f"{model} 还没有 API key")
        return Echo()

    monkeypatch.setattr(core.Session, "_build", spy)
    monkeypatch.setenv("KAIPI_MODEL", "kimi-anthropic-cn/kimi-k2.7-code")
    s = core.Session(repo, new=True)
    s._provider, s._provider_spec = Echo(), None  # the session's own, already built
    assert s.cheap is s._provider
    assert "claude-haiku-4-5" not in asked, "a second vendor must not be reached for a summary"

    # on the session's own vendor the packaged cheap model is used - and if it cannot be
    # built after all, the session's provider takes over rather than the graft failing
    monkeypatch.setenv("KAIPI_MODEL", "claude-opus-5")
    s = core.Session(repo, new=True)
    assert s.cheap is not s.provider and "claude-haiku-4-5" in asked
    monkeypatch.setattr(
        core.Session, "_build", lambda self, m: Echo() if m == "claude-opus-5" else fail(m)
    )
    s = core.Session(repo, new=True)
    assert s.cheap is s.provider

    # a model switch rebuilds it: otherwise the next summary goes to the vendor left behind
    asked.clear()
    monkeypatch.setattr(core.Session, "_build", spy)
    s = core.Session(repo, new=True)
    haiku = s.cheap
    monkeypatch.setenv("KAIPI_MODEL", "kimi-anthropic-cn/kimi-k2.7-code")
    s._provider, s._provider_spec = Echo(), None
    assert s.cheap is not haiku and s.cheap is s._provider

    # an unlisted bare id names no vendor, so nothing is assumed: the session's own model
    monkeypatch.setenv("KAIPI_MODEL", "qwen3-32b")
    s = core.Session(repo, new=True)
    s._provider, s._provider_spec = Echo(), None
    assert s.cheap is s._provider


def fail(model: str) -> Echo:
    raise ValueError(f"{model} 还没有 API key")


def test_an_empty_summary_is_billed_but_not_cached(repo: Path) -> None:
    """The request was made and paid for, so it is on the bill; but an empty summary that
    stuck would make every later graft of that node carry "(no summary available)"."""

    class NoProse(Echo):
        def complete(self, system: str, messages: list[Message], cache_points: list[int]) -> Reply:
            if system.startswith("Summarise"):  # a tool call and no text: agentic models do this
                return Reply(
                    content=[{"type": "tool_use", "id": "t1", "name": "bash", "input": {}}],
                    stop_reason="tool_use",
                    usage=Usage(input_uncached=30, output=7),
                )
            return super().complete(system, messages, cache_points)

    s = core.Session(repo, new=True)
    s._provider = s._cheap = NoProse()
    root, _ = cli.run_input(s, "one", hook=lambda k, t: None)
    side, _ = cli.run_input(s, "aside", hook=lambda k, t: None)
    s.leaf = root
    s.pending = [ReferenceEdge(src_id=side, dst_id="", depth="leaf+summary")]
    cli.run_input(s, "two", hook=lambda k, t: None)
    st = s.log.state
    assert st.nodes[side].summary == "", "recorded, so the spend is on the bill"
    assert ledger.report(st, s.pricing).usage.output >= 7, "the summary request is billed"
    assert not any(g.depth == "leaf+summary" for g in st.nodes[s.leaf or ""].grafts)


def test_a_summary_that_fails_cannot_strand_the_session(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before this, the staged edge survived the failure, so every later input died on it
    and nothing could clear it: the conversation was over."""

    class Refuses(Echo):
        def complete(self, system: str, messages: list[Message], cache_points: list[int]) -> Reply:
            if system.startswith("Summarise"):
                raise RuntimeError("no key for the summary model")
            return super().complete(system, messages, cache_points)

    s = core.Session(repo, new=True)
    s._provider = s._cheap = Refuses()
    root, _ = cli.run_input(s, "one", hook=lambda k, t: None)
    side, _ = cli.run_input(s, "aside", hook=lambda k, t: None)  # a branch worth grafting
    s.leaf = root
    s.pending = [ReferenceEdge(src_id=side, dst_id="", depth="leaf+summary")]
    said: list[str] = []
    nid, _ = cli.run_input(s, "two", hook=lambda k, t: said.append(t))
    assert s.pending == [], "the staged edge is gone whatever the summary did"
    grafts = s.log.state.nodes[nid].grafts
    assert [g.depth for g in grafts] == ["leaf"] and any("摘要没生成" in t for t in said)
    # and the next input runs normally rather than hitting the same failure again
    assert cli.run_input(s, "three", hook=lambda k, t: None)[0] != nid


def test_the_tree_shows_grafts_and_staged_grafts(repo: Path) -> None:
    s = core.Session(repo, new=True)
    s._provider = s._cheap = Echo()
    root, _ = cli.run_input(s, "one", hook=lambda k, t: None)
    side, _ = cli.run_input(s, "aside", hook=lambda k, t: None)
    s.leaf = root
    s.pending = [ReferenceEdge(src_id=side, dst_id="", depth="leaf")]
    assert "已登记待嫁接（下一句生效）：N2(leaf)" in "\n".join(views.cmd_tree(s))
    nid, _ = cli.run_input(s, "two", hook=lambda k, t: None)
    tree = "\n".join(views.cmd_tree(s))
    assert "⟵N2" in tree and "⟵嫁接" in tree
    assert s.log.state.nodes[nid].grafts, "the graft is a prefix of this node, not a node"


def test_raw_shows_what_the_next_turn_would_send(repo: Path) -> None:
    """The point of /raw is that it is not a second rendering of the context: it calls the
    same `context.build` the agent does, so what it prints is what would go out."""
    from kaipi import context as ctx_mod
    from kaipi import graph

    s = core.Session(repo, new=True)
    s._provider = s._cheap = Echo()
    root, _ = cli.run_input(s, "one", hook=lambda k, t: None)
    side, _ = cli.run_input(s, "aside", hook=lambda k, t: None)
    s.leaf = root
    s.pending = [ReferenceEdge(src_id=side, dst_id="", depth="leaf")]
    out = views.plain("\n".join(views.cmd_raw(s)))
    assert "=== system prompt ===" in out and "Run tests with pytest." in out  # AGENTS.md
    assert "<kaipi:graft" in out and "echo:aside" in out, "the staged graft is in it"
    assert views.PLACEHOLDER in out and "缓存断点" in out
    # it neither sends nor stages anything: the cursor is exactly where it was
    assert [e.src_id for e in s.pending] == [side] and s.leaf == root
    assert len(s.log.state.nodes) == 2

    # every block the agent would send is in it, and nothing else is
    built = ctx_mod.build(
        s.log.state,
        s.leaf,
        s.pending,
        views.PLACEHOLDER,
        guard=graph.is_exploration(s.log.state, s.leaf),
    )
    printed = [
        ln
        for row in views.cmd_raw(s)
        if not (ln := views.plain(row)).startswith(("===", "---", "  ["))
    ]
    sent = [s.log.state.system_prompt]
    for m in built.messages:
        for b in m["content"]:
            sent.append(b.get("text", ""))
    assert printed == sent, "same blocks, same order, nothing extra"


def test_raw_counts_the_tool_output_a_real_turn_is_mostly_made_of(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`text_of` drops tool blocks, so counting with it reported a turn that dumped a test
    log as ~0 tokens - the one number the command exists to produce."""
    log = "x" * 4000

    class Tools(Echo):
        def complete(self, system: str, messages: list[Message], cache_points: list[int]) -> Reply:
            if not any(b.get("type") == "tool_result" for b in messages[-1]["content"]):
                return Reply(
                    content=[
                        {
                            "type": "tool_use",
                            "id": "t1",
                            "name": "bash",
                            "input": {"command": "pytest -q"},
                        }
                    ],
                    stop_reason="tool_use",
                    usage=Usage(input_uncached=10, output=5),
                )
            return Reply(
                content=[{"type": "text", "text": "测试跑完了"}],
                stop_reason="end_turn",
                usage=Usage(input_uncached=20, output=5),
            )

    s = core.Session(repo, new=True)
    s._provider = s._cheap = Tools()
    from kaipi import agent

    monkeypatch.setattr(agent, "run_bash", lambda cmd, cwd, timeout=300, stop=None: log)
    cli.run_input(s, "run the tests", hook=lambda k, t: None)
    out = views.plain("\n".join(views.cmd_raw(s)))
    assert "$ pytest -q" in out and log in out, "the command and its output are shown"
    found = re.search(r"约 ([\d.]+)k token", out)
    assert found is not None and float(found.group(1)) >= 1.0, (
        f"tool output not counted: {out[-200:]}"
    )


def test_session_uses_provider_scoped_prices_for_turns_and_metadata(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = "groq/openai/gpt-oss-120b"
    monkeypatch.setenv("KAIPI_MODEL", spec)
    wire = Echo()
    wire.model = "openai/gpt-oss-120b"
    monkeypatch.setattr(core.Session, "_build", lambda self, model: wire)

    session = core.Session(repo)
    root, _ = cli.run_input(session, "first", lambda *_: None)
    branch, _ = cli.run_input(session, "explore", lambda *_: None, explore=True)
    session.go(root)
    session.graft(branch, "leaf+summary", [])
    cli.run_input(session, "continue", lambda *_: None)

    reopened = core.Session(repo)
    state = reopened.log.state
    assert {node.model for node in state.nodes.values()} == {spec}
    assert [model for model, _ in state.titles] == [spec]
    assert [model for model, _ in state.summaries] == [spec]
    assert ledger.total_cost(state, reopened.pricing) > 0


@pytest.mark.parametrize(
    ("who", "expected"),
    [
        ("deepseek", "deepseek-flash"),
        ("deepseek-anthropic", "deepseek-flash"),
        ("kimi-anthropic", "kimi-k3.1-pro"),
        ("kimi-anthropic-cn", "kimi-k3.1-pro"),
        ("glm-anthropic-cn", "glm-5.3"),
        ("opencode-anthropic", "kimi-k3.1-pro"),
        ("groq", "openai/gpt-oss-120b"),
        ("openrouter", "deepseek/deepseek-v4-pro"),
        ("opencode-go-anthropic", "deepseek-v4-pro"),
    ],
)
def test_provider_setup_shares_model_catalog_without_changing_route(
    repo: Path, who: str, expected: str
) -> None:
    from kaipi import providers

    providers.save_auth(who, models=[expected])  # a saved subset must not hide other models
    pick = list(providers.BUILTIN).index(who) + 1
    result = CliRunner().invoke(cli.app, ["provider"], input=f"{pick}\n2\n\nsk-test\n\n")
    assert result.exit_code == 0, result.output
    saved = providers.auth()["providers"][who]
    catalog = providers.BUILTIN[who].model_catalog or who
    pricing = ledger.Pricing.load()
    expected_ids = [
        m.removeprefix(f"{p.provider}/")
        for m, p in pricing.models.items()
        if p.provider == catalog and m not in pricing.legacy_models
    ]
    assert saved["models"] == expected_ids and expected in expected_ids
    assert len(saved["models"]) > 1
    assert "回车全部接受" in result.output and "价格表里这个提供商的模型" in result.output
    assert saved["base_url"] == providers.BUILTIN[who].base_url
    assert all(not m.startswith(f"{catalog}/") for m in saved["models"])
    model_pick = expected_ids.index(expected) + 1
    result = CliRunner().invoke(cli.app, ["model"], input=f"{model_pick}\n")
    assert result.exit_code == 0, result.output
    assert "不在价格表" not in result.output
    assert providers.active_model() == f"{who}/{expected}"


def test_manually_entered_deepseek_flash_has_price_and_uses_anthropic_endpoint(repo: Path) -> None:
    from kaipi import providers
    from kaipi.providers.anthropic import AnthropicProvider

    who = "deepseek-anthropic"
    pick = list(providers.BUILTIN).index(who) + 1
    result = CliRunner().invoke(cli.app, ["provider"], input=f"{pick}\n\nsk-test\ndeepseek-flash\n")
    assert result.exit_code == 0, result.output
    result = CliRunner().invoke(cli.app, ["model"], input="1\n")
    assert result.exit_code == 0 and "不在价格表" not in result.output
    spec = providers.active_model()
    price = ledger.Pricing.load().find(spec)
    assert price is not None and price.input > 0 and price.provider == who
    provider = providers.build(spec, {})
    assert isinstance(provider, AnthropicProvider)
    assert provider.model == "deepseek-flash" and provider.compat
    assert str(provider.client.base_url).startswith("https://api.deepseek.com/anthropic")
    provider.client.close()


@pytest.mark.parametrize("rows", [12, 24])
def test_slash_menu_is_above_input_and_shows_more_candidates(
    repo: Path, rows: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from prompt_toolkit.application import Application, create_app_session
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.layout.menus import CompletionsMenuControl
    from prompt_toolkit.output import DummyOutput

    from kaipi import tui

    class SizedOutput(DummyOutput):
        def get_size(self) -> Size:
            return Size(rows=rows, columns=100)

    monkeypatch.setenv("TERM", "xterm-256color")
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=SizedOutput()):
        terminal = tui.Terminal(core.Session(repo))

        async def inspect_menu() -> None:
            ready, menu_drawn = asyncio.Event(), asyncio.Event()

            def rendered(app: Application[str]) -> None:
                ready.set()
                screen = app.renderer.last_rendered_screen
                if screen and any(
                    isinstance(w.content, CompletionsMenuControl)
                    for w in screen.visible_windows_to_write_positions
                ):
                    menu_drawn.set()

            terminal.session.app.after_render += rendered
            prompt = asyncio.create_task(terminal.session.prompt_async())
            try:
                await asyncio.wait_for(ready.wait(), 5)
                pipe.send_text("/")
                await asyncio.wait_for(menu_drawn.wait(), 5)
                screen = terminal.session.app.renderer.last_rendered_screen
                assert screen is not None
                windows = screen.visible_windows_to_write_positions
                menu = next(
                    p for w, p in windows.items() if isinstance(w.content, CompletionsMenuControl)
                )
                cursor = screen.get_cursor_position(terminal.session.layout.current_window)
                assert menu.ypos + menu.height <= cursor.y
                assert menu.height >= min(10, rows - 5), (menu, cursor)
                pipe.send_text("\r")
                assert (await asyncio.wait_for(prompt, 5)).strip() == "/help"
            finally:
                terminal.session.app.after_render -= rendered
                prompt.cancel()
                await asyncio.gather(prompt, return_exceptions=True)

        asyncio.run(inspect_menu())


@pytest.mark.parametrize("mode", ["confirm", "typing", "expired", "running"])
def test_ctrl_c_requires_confirmation_without_losing_draft(
    repo: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    import asyncio

    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from kaipi import tui

    monkeypatch.setenv("TERM", "xterm-256color")
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        terminal = tui.Terminal(core.Session(repo))
        terminal.running = mode == "running"

        async def check() -> None:
            async def send() -> None:
                await asyncio.sleep(0.05)
                pipe.send_text("draft\x03")
                await asyncio.sleep(0.08)
                assert terminal.session.default_buffer.text == "draft"
                if mode == "running":
                    assert terminal.stop.is_set() and terminal._exit_requested_at is None
                    terminal.running = False  # the stopped worker has returned
                    pipe.send_text("\r")
                    return
                assert "再按一次 Ctrl+C" in terminal.notice
                if mode == "typing":
                    pipe.send_text("x")
                    await asyncio.sleep(0.05)
                    assert terminal._exit_requested_at is None
                    pipe.send_text("\r")
                    return
                if mode == "expired":
                    assert terminal._exit_requested_at is not None
                    terminal._exit_requested_at -= 4
                    pipe.send_text("\x03")
                    await asyncio.sleep(0.05)
                    assert terminal._exit_requested_at is not None
                pipe.send_text("\x03")

            typing = asyncio.create_task(send())
            try:
                if mode in ("confirm", "expired"):
                    with pytest.raises(KeyboardInterrupt):
                        await terminal.session.prompt_async()
                else:
                    result = await terminal.session.prompt_async()
                    assert result == ("draftx" if mode == "typing" else "draft")
            finally:
                await typing

        asyncio.run(check())


@pytest.mark.parametrize("exit_command", ["/quit\n", "/exit\n", ""])
def test_exit_shows_exact_resumable_session(repo: Path, exit_command: str) -> None:
    result = CliRunner().invoke(cli.app, ["-c"], input="hello\n" + exit_command)
    assert result.exit_code == 0, result.output
    match = re.search(r"恢复此会话：\n  kaipi -r (\w+)", result.output)
    assert match is not None
    session_id = match.group(1)
    assert (repo / ".kaipi" / "sessions" / f"{session_id}.jsonl").exists()
    resumed = CliRunner().invoke(cli.app, ["-r", session_id], input="/quit\n")
    assert resumed.exit_code == 0 and f"kaipi -r {session_id}" in resumed.output


@pytest.mark.parametrize("tty", [False, True])
@pytest.mark.parametrize("mode", ["new", "continue", "resume"])
def test_start_clears_terminal_before_onboarding_and_session_output(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tty: bool,
    mode: str,
) -> None:
    from typer.main import get_command

    session = core.Session(repo)
    Builder(session.log).node(None, "existing conversation")
    session.save()
    monkeypatch.setattr(sys.stdout, "isatty", lambda: tty)
    monkeypatch.setattr(cli, "onboard", lambda: typer.echo("onboarding"))
    monkeypatch.setattr(cli, "run_session", lambda s: typer.echo("opened cli"))
    cli.main(
        typer.Context(get_command(cli.app)),
        cont=mode == "continue",
        resume=session.log.path.stem if mode == "resume" else None,
    )
    output = capsys.readouterr().out
    clear = "\033[2J\033[3J\033[H"
    assert output.count(clear) == int(tty)
    if tty:
        assert output.startswith(clear)
    assert output.endswith("onboarding\nopened cli\n")


@pytest.mark.parametrize("tty", [False, True])
@pytest.mark.parametrize("empty", [False, True])
def test_exit_clears_terminal_and_shows_local_summary(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tty: bool,
    empty: bool,
) -> None:
    from kaipi.model import NodeArchived, SessionRenamed

    session = core.Session(repo)
    if not empty:
        builder = Builder(session.log)
        root = builder.node(None, "first question")
        session.leaf = builder.node(root, "current branch")
        side = builder.node(root, "side branch")
        session.log.append(NodeArchived(ids=[side]))
        session.log.append(SessionRenamed(name="登录验证修复"))
        session.pricing.models["fake"] = ledger.Price(input=1, output=2)
    before = session.log.path.read_bytes()

    def quit(s: core.Session) -> None:
        assert (s.cwd / ".kaipi" / "lock.json").is_file()
        typer.echo("old session display")

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("Exit summary must not call a model")

    monkeypatch.setattr(cli, "interactive", quit)
    monkeypatch.setattr(session, "_build", forbidden)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: tty)
    cli.run_session(session)
    output = capsys.readouterr().out
    clear = "\033[2J\033[3J\033[H"
    assert (clear in output) == tty
    if tty:
        assert (
            output.index("old session display") < output.index(clear) < output.index("已关闭会话")
        )
    plain = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)
    if empty:
        assert "重新开始：kaipi" in plain and "kaipi -r" not in plain
        assert not session.log.path.exists()
    else:
        assert f"会话详情：\n  登录验证修复 | {repo} | 3 个节点 | $0.0004" in plain
        assert f"恢复此会话：\n  kaipi -r {session.log.path.stem}" in plain
        assert session.log.path.read_bytes() == before
        assert core.Session(repo, resume=session.log.path.stem).leaf == session.leaf
    assert not (repo / ".kaipi" / "lock.json").exists()


def test_empty_session_cleanup_precedes_handoff(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = core.Session(repo)
    release = core.release_lock

    def handoff(cwd: Path) -> None:
        release(cwd)
        other = core.Session(cwd)
        other.go(Builder(other.log).node(None, "next client"))

    monkeypatch.setattr(cli, "interactive", lambda _: None)
    monkeypatch.setattr(core, "release_lock", handoff)
    cli.run_session(session)
    assert core.Session(repo).leaf is not None


def test_plain_ctrl_c_confirmation_and_resume_hint(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    session = core.Session(repo)
    cli.cli_turn(session, "hello")
    attempts = 0

    def interrupt(prompt: str) -> str:
        nonlocal attempts
        attempts += 1
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", interrupt)
    cli.run_session(session)
    output = capsys.readouterr().out
    assert attempts == 2 and "再按一次 Ctrl+C" in output
    assert f"kaipi -r {session.log.path.stem}" in output
    assert core.lock_holder(repo) is None


def test_graft_picker_stages_without_moving_or_repeating(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    s = core.Session(repo)
    root, _ = core.run_input(s, "root")
    side, _ = core.run_input(s, "side", explore=True)
    s.go(root)
    before = s.log.path.read_bytes()
    monkeypatch.setattr(cli, "_use_tui", lambda: True)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        cmd = views.parse_slash("/graft")
        pipe.send_text("\x1b")
        cli.slash(s, cmd)
        assert not s.pending
        pipe.send_text("\x1b[A\r\x1b[B\r")
        cli.slash(s, cmd)
        assert [(edge.src_id, edge.depth) for edge in s.pending] == [(side, "leaf+summary")]
        with pytest.raises(ValueError, match="没有可嫁接"):
            cli.slash(s, cmd)
    assert s.leaf == root and s.log.path.read_bytes() == before


def test_graft_plain_prompt(repo: Path) -> None:
    result = CliRunner().invoke(cli.app, [], input="first\nside\n/go N1\n/graft\nN2\n/quit\n")
    assert result.exit_code == 0
    s = core.Session(repo)
    assert s.name(s.leaf) == "N1" and s.name(s.pending[0].src_id) == "N2"


def test_graft_deduplicates_aliases_and_allows_removal(repo: Path) -> None:
    s = core.Session(repo)
    b = Builder(s.log)
    root = b.node(None, "root")
    first, second = b.node(root, "one"), b.node(root, "two")
    s.go(root)
    views.verb(s, views.parse_slash("/graft N2 --depth leaf"))
    views.verb(s, views.parse_slash("/graft N3"))
    before = s.cursor_path.read_bytes()
    with pytest.raises(ValueError, match="N2"):
        views.verb(s, views.parse_slash("/graft 2"))
    result = CliRunner().invoke(cli.app, ["graft", "N2", "--remove", "--depth", "leaf"])
    assert result.exit_code != 0 and "--remove" in views.plain(result.output)
    assert s.cursor_path.read_bytes() == before
    assert [g.src_id for g in s.inspect_context("next").grafts] == [first, second]
    views.verb(s, views.parse_slash("/graft N2 --remove"))
    assert [e.src_id for e in core.Session(repo).pending] == [second]
    assert CliRunner().invoke(cli.app, ["graft", "N3", "--remove"]).exit_code == 0
    assert not core.Session(repo).pending
