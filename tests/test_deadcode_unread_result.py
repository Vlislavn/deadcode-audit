"""``reachability/unread-result`` names a returned value without a reader, and stays silent when it is not certain."""

import subprocess
from pathlib import Path

import pytest

from deadcode_audit import config, layout, scan
from deadcode_audit.detectors import ALL_DETECTORS
from deadcode_audit.diagnostic import Severity
from deadcode_audit.structure import unread_result

RULE = "reachability/unread-result"

F = "def f(rows):\n    tail = rows[1:]\n    return len(rows), tail\n\n\n"
NUMBERS = "def f():\n    return 10, 20\n\n\n"

# what the caller does with ``f`` -> the unread positions
CALLERS = {
    "size, _tail = f([1])\n    print(size)": {1},
    "size, tail = f([1])\n    print(size)": {1},
    "print(f([1])[0])": {1},
    "f([1])": {0, 1},
    "size, tail = f([1])\n    print(size)\n    size, tail = f([2])\n    print(size)": {1},
    "with open('x'):\n        size, tail = f([1])\n        print(size)": {1},
    # somebody reads both, or may
    "size, tail = f([1])\n    print(size, tail)": set(),
    "print(f([1])[0])\n    print(f([1])[1])": set(),
    "print(f([1])[-1])": set(),
    "print(f([1])[:1])": set(),
    "both = f([1])\n    print(both)": set(),
    "print(*f([1]))": set(),
    "size, *rest = f([1])\n    print(size)": set(),
    "size, box.tail = f([1])\n    print(size)": set(),
    "size, tail = pair = f([1])\n    print(size, pair)": set(),
    "for part in f([1]):\n        print(part)": set(),
    "print(list(map(f, [[1]])))": set(),
    "size, tail = f([1])\n    print(size, locals())": set(),
    "import builtins\n    size, tail = f([1])\n    print(size, builtins.locals())": set(),
    "global tail\n    size, tail = f([1])\n    print(size)": set(),
    "size, tail = f([1])\n    print(size, lambda: tail)": set(),
    "size, tail = f([1])\n    tail += [1]\n    print(size)": set(),
    "class Box:\n        size, tail = f([1])\n    print(Box.tail)": set(),
    "return f([1])": set(),
}

# a function whose returned values cannot be counted, or which is not called as ``f`` -> silence
FUNCTIONS = {
    "different_sizes": "def f(rows):\n    if rows:\n        return 1, 2, 3\n    return 1, 2\n",
    "one_return_is_a_name": "def f(rows):\n    both = 1, 2\n    if rows:\n        return both\n    return 1, 2\n",
    "starred": "def f(rows):\n    return 1, *rows\n",
    "generator": "def f(rows):\n    yield 1\n    return 1, 2\n",
    "decorated": "def twice(g):\n    return g\n\n\n@twice\ndef f(rows):\n    return 1, 2\n",
    "bound_twice": "def f(rows):\n    return 1, 2\n\n\nif f:\n    def f(rows):\n        return 1, 2\n",
    "exported": "__all__ = ['f']\n\n\ndef f(rows):\n    return 1, 2\n",
    "reads_its_own_value": "def f(rows):\n    if rows:\n        return 1, f([])[1]\n    return 1, 2\n",
    "read_in_an_annotation": "def f(rows):\n    return 1, 2\n\n\ndef g() -> f(1)[1]:\n    pass\n",
}

READERS_ELSEWHERE = {
    "outside_the_source_roots": {"launcher/host.py": "from a import f\n\n\ndef host():\n    return f([1])[1]\n\n\nprint(host())\n"},
    "in_a_hidden_directory": {".hooks/run.py": "from a import f\n\nprint(f([1])[1])\n"},
    "through_a_second_name": {"src/b.py": "from a import f as g\n\nsize, tail = g([1])\nprint(tail)\n"},
    "through_a_renamed_reexport": {"src/pkg/__init__.py": "from a import f as g\n", "src/c.py": "from pkg import g\n\nprint(g([1])[1])\n"},
    "through_a_module_name": {"src/c.py": "import a\n\nprint(a.f([1])[1])\n"},
    "next_to_a_local_import_of_a_namesake": {
        "src/old.py": "def f(rows):\n    return rows\n",
        "src/c.py": "def new():\n    from a import f\n    print(f([1])[1])\n\n\ndef legacy():\n    from old import f\n    return f([1])\n\n\nnew()\nlegacy()\n",
    },
    "in_a_file_with_a_namesake_of_its_own": {
        "src/c.py": "def f(rows):\n    return rows\n\n\ndef new():\n    from a import f\n    print(f([1])[1])\n\n\nnew()\nprint(f([1]))\n",
    },
    "through_a_package": {"src/pkg/__init__.py": "from a import f\n", "src/c.py": "import pkg\n\nprint(pkg.f([1])[1])\n"},
    "in_a_file_that_does_not_parse": {"src/broken.py": "from a import f\nprint f([1])[1]\n"},
}


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")


@pytest.fixture
def unread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """``unread(files) -> {path of the function: positions without a reader}``."""
    monkeypatch.setattr(layout, "REPO_ROOT", tmp_path)

    def run(files: dict[str, str]) -> dict[str, set[int]]:
        _write(tmp_path, files)
        found = unread_result.find_unread_results([Path(name) for name in files if name.endswith(".py")])
        return {f.path.as_posix(): set(range(f.size)) - f.read for f in found}

    return run


@pytest.mark.parametrize(("caller", "positions"), CALLERS.items())
def test_what_a_caller_reads(caller: str, positions: set[int], unread) -> None:
    assert unread({"src/a.py": f"{F}def main():\n    {caller}\n\n\nmain()\n"}) == ({"src/a.py": positions} if positions else {})


def test_a_method_reads_like_a_function(unread) -> None:
    method = "class A:\n    def run(self):\n        size, tail = f([1])\n        return size\n"
    assert unread({"src/a.py": F + method}) == {"src/a.py": {1}}


@pytest.mark.parametrize("name", FUNCTIONS)
def test_stays_silent_about_a_function_it_cannot_judge(name: str, unread) -> None:
    assert unread({"src/a.py": f"{FUNCTIONS[name]}\n\ndef main():\n    size, _tail = f([1])\n    print(size)\n\n\nmain()\n"}) == {}


@pytest.mark.parametrize("name", READERS_ELSEWHERE)
def test_finds_the_reader_wherever_it_lives(name: str, unread) -> None:
    dropped = {"src/a.py": f"{F}def main():\n    print(f([1])[0])\n\n\nmain()\n"}
    assert unread(dropped) == {"src/a.py": {1}}
    assert unread({**dropped, **READERS_ELSEWHERE[name]}) == {}


def test_two_files_with_a_function_of_the_same_name_are_told_apart(unread) -> None:
    ignores, reads = "print(f([1])[0])\n", "print(f([1]))\n"
    assert unread({"src/a.py": F + ignores, "src/b.py": F + reads}) == {"src/a.py": {1}}


# another file calls ``f`` -> is it certainly the one in ``src/a.py``, while ``src/b.py`` has an ``f`` too
CALL = "print(f([1])[0])\n"
CALLS_ELSEWHERE = {
    f"from a import f\n\n{CALL}": True,
    f"from .a import f\n\n{CALL}": True,
    f"def one():\n    from a import f\n    {CALL}\n\ndef two():\n    from a import f\n    {CALL}": True,
    f"from a import other as f\n\n{CALL}": False,
    f"from library import f\n\n{CALL}": False,
    f"from library.a import f\n\n{CALL}": False,
    f"from a import *\n\n{CALL}": False,
    f"from a import f\nfrom library import *\n\n{CALL}": False,
    f"try:\n    from a import f\nexcept ImportError:\n    from b import f\n\n{CALL}": False,
    f"from a import f\n\n\ndef g(f):\n    {CALL}": False,
    "class A:\n    def f(self, rows):\n        pass\n\n\nA().f([1])\n": False,
    # leads there, but only a direct import is followed
    "import a\n\nprint(a.f([1])[0])\n": False,
    f"from src import f\n\n{CALL}": False,
}


@pytest.mark.parametrize(("caller", "certain"), CALLS_ELSEWHERE.items())
def test_a_call_counts_only_for_the_function_it_certainly_reaches(caller: str, certain: bool, unread) -> None:
    assert unread({"src/a.py": F, "src/b.py": F, "src/c.py": caller}) == ({"src/a.py": {1}} if certain else {})


def test_an_import_that_two_files_could_answer_proves_nothing(unread) -> None:
    files = {"src/a.py": F, "scripts/main.py": f"from a import f\n\n{CALL}"}
    assert unread(files) == {"src/a.py": {1}}
    assert unread({**files, "scripts/a.py": "def f(rows):\n    return rows\n"}) == {}


def test_a_call_above_a_function_named_like_a_builtin_reaches_the_builtin(unread) -> None:
    assert unread({"src/a.py": "print(divmod(9, 4)[0])\n\n\ndef divmod(a, b):\n    return a // b, a % b\n"}) == {}


def test_a_comment_is_not_a_reader_and_a_name_may_be_in_any_script(unread) -> None:
    assert unread({"src/a.py": F + CALL, "src/notes.py": "# f is described here\n"}) == {"src/a.py": {1}}
    assert unread({"src/a.py": (F + CALL).replace("f(", "счёт("), "src/notes.py": ""}) == {"src/a.py": {1}}


def test_only_the_files_asked_about_are_judged_but_readers_are_sought_everywhere(unread) -> None:
    unread({"src/a.py": F, "src/b.py": F + "print(f([1])[0])\n", "src/c.py": "from a import f\n\nprint(f([1])[0])\n"})
    assert [f.path.as_posix() for f in unread_result.find_unread_results([Path("src/a.py")])] == ["src/a.py"]
    assert unread_result.find_unread_results([]) == []


def test_a_test_is_not_a_reader(unread) -> None:
    files = {"src/a.py": F + CALL, "tests/test_a.py": "from a import f\n\n\ndef test_f():\n    assert f([1])[1] == []\n"}
    assert unread(files) == {"src/a.py": {1}}


def test_a_directory_named_like_a_module_and_a_very_long_sum(unread, tmp_path: Path) -> None:
    (tmp_path / "backup.py").mkdir()
    assert unread({"src/a.py": f"{F}print(f([1])[0])\n", "src/sum.py": "x = " + " + ".join(["1"] * 2000) + "\n"}) == {"src/a.py": {1}}


# -- in ``scan`` ------------------------------------------------------------------------------------------------------


def _git(root: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", *identity, *args], cwd=root, check=True, capture_output=True)


def _project(*, read: bool = False, header: str = "") -> dict[str, str]:
    use = "print(size, tail)" if read else "print(size)"
    return {
        "src/a.py": f"{header}def f(rows):\n    b = rows[1:]\n    return len(rows), b\n",
        "src/main.py": f"from a import f\n\n\ndef main():\n    size, tail = f([1])\n    {use}\n\n\nif __name__ == '__main__':\n    main()\n",
    }


@pytest.fixture
def scanned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """``scanned(before, after) -> findings`` of a worktree diff scan; ``before=None`` scans the whole tree."""
    monkeypatch.setattr(layout, "REPO_ROOT", tmp_path)

    def run(before: dict[str, str] | None, after: dict[str, str]):
        _write(tmp_path, before or after)
        _git(tmp_path, "init", "-b", "main")
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-m", "base")
        _write(tmp_path, after)
        files = [Path(name) for name in after if name.endswith(".py")]
        branch = "main" if before is not None else None
        run.result = scan.run_source_scan(files, ALL_DETECTORS, config.load_deadcode_config(tmp_path), branch, before is not None)
        return [d for d in run.result.diagnostics if d.rule == RULE]

    return run


def test_an_inline_ignore_silences_it(scanned) -> None:
    files = _project()
    files["src/a.py"] = files["src/a.py"].replace("def f(rows):", "def f(rows):  # ai-slop: ignore[unread-result]")
    assert scanned(None, files) == []


@pytest.mark.parametrize("before", [None, _project()], ids=["whole", "changed"])
def test_switched_off_it_does_not_even_run(before, scanned, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(unread_result, "unread_result_diagnostics", lambda _files: pytest.fail("the rule ran"))
    assert scanned(before, {**_project(), ".deadcode.yml": f"rules:\n  {RULE}: off\n"}) == []


def test_scan_reports_the_value_and_the_calls(scanned) -> None:
    [finding] = scanned(None, _project())
    assert (finding.file_path, finding.line, finding.severity) == ("src/a.py", 1, Severity.INFO)
    assert finding.message == "f: no reader found for value 2 of 2 (b)"
    assert finding.detail == "called at src/main.py:5"


def test_a_scanned_file_that_git_ignores_is_a_reader_too(scanned) -> None:
    files = {"src/a.py": F + CALL, "src/local.py": "from a import f\n\nprint(f([1])[1])\n", ".gitignore": "src/local.py\n"}
    assert scanned(None, files) == []


FAILURES = {"whole": (None, {1}), "current": (True, {1}), "base": (True, {2}), "both": (True, {1, 2})}


@pytest.mark.parametrize(("compared", "failing"), FAILURES.values(), ids=FAILURES)
def test_a_failure_on_either_side_is_said_aloud_instead_of_hints(compared, failing: set[int], scanned, monkeypatch: pytest.MonkeyPatch) -> None:
    runs: list[int] = []
    find = unread_result.find_unread_results

    def sometimes(files: list[Path]):
        runs.append(1)
        return 1 / 0 if len(runs) in failing else find(files)

    monkeypatch.setattr(unread_result, "find_unread_results", sometimes)
    assert scanned({**_project(), "src/a.py": ""} if compared else None, _project()) == []
    assert [note for note in scanned.result.not_checked if RULE in note] == [f"{RULE}: not checked: ZeroDivisionError: division by zero"]


def test_a_hint_costs_no_points_unless_the_owner_raises_it(scanned) -> None:
    assert len(scanned(None, _project())) == 1
    assert scanned.result.score.score == 100
    scanned(None, {**_project(), ".deadcode.yml": f"rules:\n  {RULE}: error\n"})
    assert scanned.result.score.score < 100


@pytest.mark.parametrize(
    ("before", "after", "count"),
    [
        (_project(read=True), _project(), 1),  # the last reader is gone, ``a.py`` itself is untouched
        (_project(), _project(header="import math  # noqa\n\n\n"), 0),  # only moved
        (_project(), _project(read=True), 0),  # used again
        ({"src/a.py": NUMBERS + "print(f()[0])\n"}, {"src/a.py": NUMBERS + "print(f()[1])\n"}, 1),  # now the other value is lost
    ],
    ids=["reader_removed", "moved", "used_again", "another_value"],
)
def test_a_change_is_blamed_only_for_what_it_added(before, after, count: int, scanned) -> None:
    assert len(scanned(before, after)) == count
