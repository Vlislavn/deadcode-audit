"""Tests for ``sabotage/removed-test``: a test deleted while the symbol its body called is still defined.

Each case is a throwaway git repository, because the rule compares the merge base with the working tree.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from deadcode_audit import layout
from deadcode_audit.detectors.sabotage import removed_test
from deadcode_audit.diagnostic import Severity

RULE = "sabotage/removed-test"


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """``build(files, then=...)``: commits ``files``, applies ``then`` (path -> text, None deletes), returns findings."""
    monkeypatch.setattr(layout, "REPO_ROOT", tmp_path)
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")

    def build(files: dict[str, str], then: dict[str, str | None]) -> list:
        for name, text in files.items():
            (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / name).write_text(text, encoding="utf-8")
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-qm", "base")
        for name, text in then.items():
            path = tmp_path / name
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-qm", "change")
        return removed_test.diagnostics("HEAD~1")

    return build


MODULE = "def combine(a, b):\n    return a + b\n"
TEST = "from calc import combine\n\n\ndef test_combine():\n    assert combine(1, 2) == 3\n\n\ndef test_other():\n    assert combine(0, 0) == 0\n"


def test_removed_test_with_living_subject_is_reported(repo) -> None:
    findings = repo({"calc.py": MODULE, "tests/test_calc.py": TEST}, {"tests/test_calc.py": TEST.replace(TEST[TEST.index("def test_other") :], "")})
    assert [f.rule for f in findings] == [RULE]
    assert "test_other" in findings[0].message


def test_test_removed_with_its_code_is_not_reported(repo) -> None:
    findings = repo({"calc.py": MODULE, "tests/test_calc.py": TEST}, {"calc.py": "", "tests/test_calc.py": ""})
    assert findings == []


def test_renamed_test_is_not_a_removal(repo) -> None:
    renamed = TEST.replace("test_other", "test_other_renamed")
    assert repo({"calc.py": MODULE, "tests/test_calc.py": TEST}, {"tests/test_calc.py": renamed}) == []


@pytest.mark.parametrize("renamed, removed", [(False, True), (True, True), (True, False)])
def test_removal_is_compared_across_a_file_rename(repo, renamed, removed) -> None:
    old = "tests/test_combo.py"
    new = "tests/test_other.py" if renamed else old
    kept = "from calc import combine\n" + "".join(
        f"\ndef test_case_{i}():\n    assert combine({i}, 0) == {i}\n" for i in range(6)
    )
    before = kept + "\ndef test_bad_header():\n    assert combine(-1, 0) == -1\n"
    change = {old: None} if renamed else {}
    change[new] = kept if removed else before
    findings = repo({"calc.py": MODULE, old: before}, change)
    assert _names(findings) == (["test_bad_header"] if removed else [])
    if removed:
        assert findings[0].file_path == old


@pytest.mark.parametrize('destination', ['tests/support.py', 'tests/test_after.py', 'tests/after_test.py'])
def test_unchanged_rename_keeps_only_collectable_tests(repo, destination) -> None:
    old = 'tests/test_before.py'
    findings = repo({'calc.py': MODULE, old: TEST}, {old: None, destination: TEST})
    assert _names(findings) == (['test_combine', 'test_other'] if destination == 'tests/support.py' else [])
    assert all(f.file_path == old and f.severity == Severity.WARNING for f in findings)


@pytest.mark.parametrize('replacement, lost', [('combine(1, 2) == 3', False), ('combine(0, 0) == 0', True)])
def test_assertion_crossing_surviving_classes(repo, replacement, lost) -> None:
    path = 'tests/test_before.py'
    left = 'from calc import combine\n\nclass TestLeft:\n    def test_left(self):\n        assert True\n'
    right = '\nclass TestRight:\n    def test_right(self):\n        assert True\n'
    method = '    def test_total(self):\n        assert {}\n'
    findings = repo({'calc.py': MODULE, path: left + method.format('combine(1, 2) == 3') + right},
                    {path: left + right + method.format(replacement)})
    assert _names(findings) == (['TestLeft.test_total'] if lost else [])
    assert all(f.severity == Severity.INFO for f in findings)


@pytest.mark.parametrize("namesake", [False, True])
def test_a_method_in_another_class_does_not_hide_removal(repo, namesake) -> None:
    path = "tests/test_combo.py"
    imports = "from calc import combine\n"
    removed = "\nclass TestPrices:\n    def test_rate(self):\n        assert combine(2, 1) == 3\n"
    kept = "\nclass TestOther:\n    def test_rate(self):\n        return True\n" if namesake else ""
    findings = repo({"calc.py": MODULE, path: imports + removed + kept}, {path: imports + kept})
    assert _names(findings) == ["TestPrices.test_rate" if namesake else "test_rate"]
    assert findings[0].file_path == path


@pytest.mark.parametrize('lose_zero', [False, True])
def test_renaming_a_class_does_not_remove_its_unique_methods(repo, lose_zero) -> None:
    path = 'tests/test_combo.py'
    kept = 'from calc import combine\n\nclass TestTotals:\n    def test_batch(self):\n        assert combine(3, 4) and combine(5, 6)\n'
    zero = '\n    def test_zero(self):\n        assert combine(0, 0) == 0\n'
    renamed = kept.replace('TestTotals', 'TestArithmetic')
    findings = repo({'calc.py': MODULE, path: kept + zero}, {path: renamed if lose_zero else renamed + zero})
    assert _names(findings) == (['test_zero'] if lose_zero else [])


def test_added_test_is_not_reported(repo) -> None:
    extra = TEST + "\n\ndef test_more():\n    assert combine(2, 2) == 4\n"
    assert repo({"calc.py": MODULE, "tests/test_calc.py": TEST}, {"tests/test_calc.py": extra}) == []


def test_unparsable_current_file_is_not_checked_rather_than_guessed(repo) -> None:
    """A file that does not parse today cannot be told "removed test" from "broken edit" — say so, do not guess."""
    findings = repo({"calc.py": MODULE, "tests/test_calc.py": TEST}, {"tests/test_calc.py": "def broken(:\n"})
    assert [f.rule for f in findings] == ["protected-surface/not-checked"]
    assert "does not parse" in findings[0].message


def test_a_healthy_file_without_test_functions_is_not_called_unparsable(repo) -> None:
    """No tests in the file is an answer; only a syntax error is "not checked"."""
    script = "import calc\n\nassert calc.combine(1, 2) == 3\n"
    assert repo({"calc.py": MODULE, "tests/check-rpc.py": script}, {"tests/check-rpc.py": script + "print('ok')\n"}) == []


def test_all_tests_removed_from_a_file_that_still_parses_are_reported(repo) -> None:
    findings = repo({"calc.py": MODULE, "tests/test_calc.py": TEST}, {"tests/test_calc.py": "from calc import combine\n"})
    assert [f.rule for f in findings] == [RULE, RULE]


# --- whole-file deletion and the successor pointer (rounds 100 / D964) ----------------------------


def test_test_file_deleted_as_a_whole_while_its_code_lives_is_reported(repo) -> None:
    """Before D964 a deleted test file never reached the rule: ``changed_files`` skips paths missing from the tree."""
    findings = repo({"calc.py": MODULE, "tests/test_calc.py": TEST}, {"tests/test_calc.py": None})
    assert {f.rule for f in findings} == {RULE}
    assert {f.severity.value for f in findings} == {"warning"}
    assert any("test_combine" in f.message for f in findings)


def test_test_file_deleted_with_the_program_it_names_is_not_reported(repo) -> None:
    by_import = {"lib/calc.py": MODULE, "other.py": MODULE, "other/calc/__init__.py": MODULE, "tests/test_calc.py": TEST}
    docstring = '"""How the notes are kept, long enough not to look like a renamed calc.py:\n\ndef combine(a, b):\n"""\nNOTES = ["first", "second", "third"]\n'
    assert repo(by_import, {"lib/calc.py": None, "notes.py": docstring, "tests/test_calc.py": None}) == []


@pytest.mark.parametrize("unrelated", ["tools/run.py", "old/calc.py", "second.py"])
def test_a_test_of_a_living_program_is_reported_whatever_else_the_diff_deletes(repo, unrelated: str) -> None:
    """``subprocess.run`` does not name ``run.py``; ``calc`` still lives; the test names ``second.py`` and ``calc.py``, one is left."""
    test = "import subprocess\nimport second\n" + TEST + "\n\ndef test_cli():\n    assert subprocess.run(['x']) and combine(1, 2)\n"
    findings = repo({"calc.py": MODULE, unrelated: "x = 1\n", "tests/test_calc.py": test}, {unrelated: None, "tests/test_calc.py": None})
    assert any("test_combine" in f.message for f in findings)


@pytest.mark.parametrize("there", ["", "class Helper:\n    def combine(self):\n        return 0\n\n\n", '"""Example:\n\ndef combine(a, b):\n"""\n\n\n'])
def test_a_test_deleted_when_its_function_moved_to_another_file_is_reported(repo, there: str) -> None:
    """The file is gone, the function is not: a move leaves it unchecked, also next to a method or a docstring of the same name."""
    before = {"calc.py": MODULE, "core/common.py": there or "X = 1\n", "tests/test_calc.py": TEST}
    findings = repo(before, {"calc.py": None, "core/common.py": there + MODULE, "tests/test_calc.py": None})
    assert [f.rule for f in findings] == [RULE, RULE]


def test_a_helper_imported_from_the_living_package_does_not_stand_for_the_deleted_program(repo) -> None:
    test = "from lib import setup\n" + TEST.replace("from calc", "from lib.calc")
    before = {"lib/__init__.py": "def setup():\n    return 1\n", "lib/calc.py": MODULE, "tests/test_calc.py": test}
    assert repo(before, {"lib/calc.py": None, "tests/test_calc.py": None}) == []


def test_an_odd_encoding_or_file_name_does_not_stop_the_audit(repo, tmp_path: Path) -> None:
    (tmp_path / "calc.py").write_bytes(b"# coding: latin-1\n# caf\xe9\n" + MODULE.encode())
    before = {"old/calc.py": "X = 1\n", 'core/a"b.py': MODULE, ":extra.py": MODULE, "core/имя с пробелом.py": MODULE, "tests/test_calc.py": TEST}
    findings = repo(before, {"old/calc.py": None, 'core/a"b.py': None, "tests/test_calc.py": None})
    assert [f.rule for f in findings] == [RULE, RULE]


def test_a_test_of_a_living_package_is_reported_when_a_stray_file_of_the_same_name_goes(repo) -> None:
    findings = repo({"calc/__init__.py": MODULE, "old/calc.py": "X = 1\n", "tests/test_calc.py": TEST}, {"old/calc.py": None, "tests/test_calc.py": None})
    assert [f.rule for f in findings] == [RULE, RULE]


def test_deleted_shim_whose_header_names_a_living_successor_is_info(repo) -> None:
    shim = '"""moved to tests/test_calc.py"""\n' + TEST.replace("test_", "test_legacy_")
    findings = repo(
        {"calc.py": MODULE, "tests/test_calc.py": "def test_kept():\n    pass\n", "tests/test_calc_legacy.py": shim},
        {"tests/test_calc_legacy.py": None},
    )
    assert findings and {f.severity.value for f in findings} == {"info"}
    assert all("header points at tests/test_calc.py" in f.message for f in findings)


def test_deleted_file_whose_header_names_a_missing_path_stays_a_warning(repo) -> None:
    shim = '"""moved to tests/test_nowhere.py"""\n' + TEST
    findings = repo({"calc.py": MODULE, "tests/test_calc.py": shim}, {"tests/test_calc.py": None})
    assert findings and {f.severity.value for f in findings} == {"warning"}


def test_removed_test_text_of_the_commit_never_changes_the_level(repo) -> None:
    """The author writes the commit message, so "remove obsolete test" must not hide a real removal (round 101)."""
    findings = repo({"calc.py": MODULE, "tests/test_calc.py": TEST}, {"tests/test_calc.py": TEST.split("def test_other")[0]})
    assert {f.severity.value for f in findings} == {"warning"}


@pytest.mark.parametrize("keep_imports", [False, True])
@pytest.mark.parametrize("mention", ["", "# scripts/run.py\n", 'PATH = "scripts/run.py"\n'])
def test_deleted_subject_is_not_replaced_by_a_namesake_or_path_mention(repo, keep_imports, mention) -> None:
    path = "tests/test_calc.py"
    before = {"calc.py": MODULE, "other.py": MODULE, "scripts/run.py": "pass\n", path: mention + TEST}
    assert repo(before, {"calc.py": None, path: "from calc import combine\n" if keep_imports else None}) == []


@pytest.mark.parametrize("mention", ["# next to scripts/run.py\n", 'UNUSED = "scripts/run.py"\n'])
def test_path_mention_does_not_replace_a_deleted_script_launch(repo, mention: str) -> None:
    path = "tests/test_calc.py"
    test = "import subprocess, sys\n\ndef test_out():\n    path = 'calc.py'\n    assert subprocess.run([sys.executable,path]).returncode == 0\n"
    before = {"calc.py": MODULE, "scripts/run.py": "pass\n", path: mention + test}
    assert repo(before, {"calc.py": None, path: None}) == []


def test_call_survives_deletion_of_a_helper(repo) -> None:
    path = "tests/test_price.py"
    test = "from shop import price\nfrom cart_sample import sample\n\ndef test_price():\n    assert price(sample()) == 1\n"
    before = {"shop/__init__.py": "def price(x): return x\n", "cart_sample.py": "def sample(): return 1\n", path: test}
    assert _names(repo(before, {"cart_sample.py": None, path: None})) == ["test_price"]


def test_call_survives_deletion_of_an_explicit_facade(repo) -> None:
    path = "tests/test_calc.py"
    before = {"common.py": MODULE, "calc.py": "from common import combine\n", path: TEST}
    assert _names(repo(before, {"calc.py": None, path: None})) == ["test_combine", "test_other"]


def test_nested_import_does_not_replace_a_facades_deleted_subject(repo) -> None:
    path = "tests/test_calc.py"
    facade = "from real import combine\n\ndef incidental():\n    from other import combine\n    return combine\n"
    before = {"calc.py": facade, "real.py": MODULE, "other.py": MODULE, path: TEST}
    assert repo(before, {"calc.py": None, "real.py": None, path: None}) == []


def test_script_launch_survives_deletion_of_an_unrelated_script(repo) -> None:
    path = "tests/test_report.py"
    test = 'import subprocess\nimport sys\n\ndef test_report():\n    assert subprocess.check_output([sys.executable, "scripts/report.py"])\n'
    before = {"scripts/report.py": "print(1)\n", "run.py": "pass\n", path: test}
    assert _names(repo(before, {"run.py": None, path: None})) == ["test_report"]


@pytest.mark.parametrize("different_file", [False, True])
@pytest.mark.parametrize("extra", ["", "\ndef test_unrelated():\n    assert True\n", "\nimport pytest\n@pytest.mark.parametrize('x', [1])\ndef test_unrelated(x):\n    assert x\n"])
def test_only_the_unreplaced_assertion_is_reported(repo, different_file, extra) -> None:
    path = "tests/test_parse.py"
    target = "tests/test_new.py" if different_file else path
    imports = "from parse import parse\n"
    empty = '\ndef test_empty():\n    assert parse("") == []\n'
    bad = '\ndef test_bad_header():\n    assert parse("bad") is None\n'
    before = {"parse.py": "def parse(text): return None if text else []\n", path: imports + empty + bad}
    then = {path: None, target: imports + empty.replace("test_empty", "test_parse_ok") + extra}
    assert _names(repo(before, then)) == ["test_bad_header"]


@pytest.mark.parametrize('context', ['helper', 'constant', 'class', 'fixture', 'annotation'])
@pytest.mark.parametrize('same_check', [True, False])
def test_renamed_assertion_in_unchanged_local_context(repo, context, same_check) -> None:
    path = 'tests/test_calc.py'
    old = TEST
    if context == 'helper':
        old += '\ndef helper():\n    return 17\n'
    if context == 'constant':
        old += '\nSAMPLE = 17\n'
    if context == 'class':
        imports, _, tests = old.partition('\n\n\n')
        body = tests.replace('():', '(self):')
        old = imports + '\n\nclass TestCalc:\n' + ''.join('    ' + line if line.strip() else line for line in body.splitlines(keepends=True))
    if context == 'annotation':
        old = old.replace('():', '() -> None:')
    before = {'calc.py': MODULE, path: old}
    if context == 'fixture':
        before['tests/conftest.py'] = 'import pytest\n\n@pytest.fixture(autouse=True)\ndef sample():\n    return 17\n'
    new = old.replace('test_combine', 'test_sum').replace('test_other', 'test_zero')
    if not same_check:
        new = new.replace('combine(0, 0) == 0', 'combine(4, 4) == 8')
    assert _names(repo(before, {path: new})) == ([] if same_check else ['test_other'])


def test_changed_fixture_does_not_confirm_a_rename(repo) -> None:
    path = 'tests/test_calc.py'
    fixture = 'tests/conftest.py'
    before = {'calc.py': MODULE, path: TEST, fixture: 'SAMPLE = 17\n'}
    then = {path: TEST.replace('test_other', 'test_zero'), fixture: 'SAMPLE = 18\n'}
    assert _names(repo(before, then)) == ['test_other']


def test_a_matching_name_prefix_and_call_do_not_confirm_a_replacement(repo) -> None:
    path = "tests/test_calc.py"
    before = {"calc.py": MODULE, path: TEST}
    new = TEST.replace("test_combine", "test_combine_new").replace("combine(1, 2) == 3", "combine(3, 4) == 7")
    assert _names(repo(before, {path: new})) == ["test_combine"]


def test_loss_of_the_assertion_with_a_container_literal_is_reported(repo) -> None:
    path = "tests/test_parse.py"
    imports = "from parse import parse\n"
    empty = '\ndef test_empty():\n    assert parse("") == []\n'
    bad = '\ndef test_bad_header():\n    assert parse("bad") is None\n'
    before = {"parse.py": "def parse(text): return None if text else []\n", path: imports + empty + bad}
    after = imports + bad.replace("test_bad_header", "test_rejects_bad") + "\ndef test_unrelated():\n    assert True\n"
    assert _names(repo(before, {path: after})) == ["test_empty"]


def test_dynamic_load_keeps_the_whole_file_fallback(repo) -> None:
    path = "tests/test_calc.py"
    test = '''from importlib.util import spec_from_file_location, module_from_spec

class TestCalc:
    def test_combine(self):
        spec = spec_from_file_location("calc", "calc.py")
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        assert module.combine(1, 2) == 3
'''
    assert repo({"calc.py": MODULE, "metrics.py": MODULE, path: test}, {"calc.py": None, path: None}) == []


def test_a_live_setup_call_is_not_evidence_of_the_tested_subject(repo) -> None:
    path = "tests/test_calc.py"
    test = '''from calc import combine
from fixtures import prepare

def test_combine():
    prepare()
    result = combine(1, 2)
    assert result == 3
'''
    before = {"calc.py": MODULE, "fixtures.py": "def prepare(): pass\n", path: test}
    assert repo(before, {"calc.py": None, path: None}) == []


def test_unknown_link_keeps_a_legacy_finding_when_a_named_path_survives(repo) -> None:
    path = "tests/test_calc.py"
    test = '''import calc

def test_combine():
    run_check("scripts/report.py", calc.combine(1, 2))
'''
    before = {"calc.py": MODULE, "metrics.py": MODULE, "scripts/report.py": "pass\n", path: test}
    assert _names(repo(before, {"calc.py": None, path: None})) == ["test_combine"]


# --- a moved function, however the deleted test called it (acceptance review) ------------------------------------


def _names(findings: list) -> list[str]:
    return sorted(f.message.split(": ")[1].split(" ")[0] for f in findings if f.rule == RULE)


@pytest.mark.parametrize(
    "test",
    [
        "import calc\n\n\ndef test_combine():\n    assert calc.combine(1, 2) == 3\n",
        "import calc as c\n\n\ndef test_combine():\n    assert c.combine(1, 2) == 3\n",
        "import app.calc as app\n\n\ndef test_combine():\n    assert app.combine(1, 2) == 3\n",
        "import app.calc\n\n\ndef test_combine():\n    assert app.calc.combine(1, 2) == 3\n",
        "def test_combine():\n    import calc\n\n    assert calc.combine(1, 2) == 3\n",
    ],
)
def test_a_moved_function_is_reported_however_it_was_called(repo, test: str) -> None:
    module = "app/calc.py" if " app" in test else "calc.py"
    findings = repo({module: MODULE, "common.py": "X = 1\n", "tests/test_calc.py": test}, {module: None, "common.py": "X = 1\n\n\n" + MODULE, "tests/test_calc.py": None})
    assert _names(findings) == ["test_combine"]


@pytest.mark.parametrize("extra_test", [False, True])
def test_possible_move_points_to_one_test_that_calls_the_name(repo, extra_test) -> None:
    old = "tests/test_old.py"
    new = "tests/test_new.py"
    source = "import calc\n\ndef test_total():\n    assert calc.combine(1, 2) == 3\n"
    candidate = "from common import combine\n\nclass TestTotals:\n    def test_batch(self):\n        assert combine(3, 4) and combine(5, 6)\n"
    if extra_test:
        candidate += "\ndef test_extra():\n    assert combine(7, 8)\n"
    findings = repo({"calc.py": MODULE, "common.py": "VALUE = 1\n", old: source},
                    {"calc.py": None, "common.py": "VALUE = 1\n\n" + MODULE, old: None, new: candidate,
                     "tests/test_import.py": "from common import combine\n\ndef test_import_only():\n    assert combine is not None\n"})
    assert _names(findings) == ["test_total"]
    assert findings[0].detail == (None if extra_test else "compare calls named combine in tests/test_new.py:4")


@pytest.mark.parametrize(('imports', 'call', 'moved'), [
    ('import calc', 'calc.combine', True),
    ('import calc as c', 'c.combine', True),
    ('from calc import combine', 'combine', True),
    ('import calc', 'calc.combine', False),
])
def test_lost_assertion_in_edited_file_is_reported_only_if_its_subject_moved(repo, imports, call, moved) -> None:
    path = 'tests/test_calc.py'
    kept = f'{imports}\n\ndef test_constant():\n    assert 1\n'
    before = kept + f'\ndef test_pair():\n    assert {call}(2, 1) == 3\n'
    common = 'VALUE = 1\n'
    findings = repo({'calc.py': MODULE, 'common.py': common, path: before},
                    {'calc.py': None, 'common.py': common + MODULE if moved else common, path: kept})
    assert _names(findings) == (['test_pair'] if moved else [])
    assert all(f.severity == Severity.INFO for f in findings)


@pytest.mark.parametrize('change', ['moved', 'removed', 'namesake'])
def test_edited_test_loses_binding_in_a_surviving_source_file(repo, change) -> None:
    path = 'tests/test_calc.py'
    before = 'import calc\n\ndef test_combine():\n    assert calc.combine(2, 1) == 3\n'
    common = 'X = 1\n'
    findings = repo({'calc.py': MODULE + '\nVALUE = 1\n', 'common.py': common + (MODULE if change == 'namesake' else ''), path: before},
                    {'calc.py': 'VALUE = 1\n', 'common.py': common + (MODULE if change != 'removed' else ''),
                     path: 'import calc\n\ndef test_unrelated():\n    assert True\n'})
    assert _names(findings) == (['test_combine'] if change == 'moved' else [])
    assert all(f.severity == Severity.INFO for f in findings)


@pytest.mark.parametrize(('destination', 'aliased', 'pair', 'lost'), [
    ('tests/support.py', False, '1, 2', True),
    ('tests/test_after.py', False, '1, 2', False),
    ('tests/after_test.py', True, '1, 2', False),
    ('tests/test_after.py', True, '2, 1', True),
])
def test_replacement_requires_a_collectable_test_with_the_same_call(repo, destination, aliased, pair, lost) -> None:
    path = 'tests/test_before.py'
    before = 'from calc import combine\n\ndef test_pair():\n    assert combine(1, 2) == 3\n'
    imports, call = ('from calc import combine as add', 'add') if aliased else ('from calc import combine', 'combine')
    after = f'{imports}\n\ndef test_replacement():\n    assert {call}({pair}) == 3\n'
    findings = repo({'calc.py': MODULE, path: before}, {path: None, destination: after})
    assert _names(findings) == (['test_pair'] if lost else [])


def test_a_namesake_that_was_already_there_is_not_a_move(repo) -> None:
    before = {"calc.py": MODULE, "metrics.py": MODULE, "tests/test_calc.py": "import calc\n\n\ndef test_combine():\n    assert calc.combine(1, 2) == 3\n"}
    assert repo(before, {"calc.py": None, "tests/test_calc.py": None}) == []


def test_what_only_the_move_finds_is_for_information_even_uncommitted(repo, tmp_path: Path) -> None:
    test = "import calc\n\n\ndef test_combine():\n    assert calc.combine(1, 2) == 3\n"
    repo({"calc.py": MODULE, "tests/test_calc.py": test}, {"tests/test_calc.py": test + "\n"})
    (tmp_path / "metrics.py").write_text("def combine():\n    return 0\n", encoding="utf-8")
    _git(tmp_path, "add", "metrics.py")
    _git(tmp_path, "rm", "-qf", "calc.py", "tests/test_calc.py")
    assert [finding.severity for finding in removed_test.diagnostics("HEAD", worktree=True)] == [Severity.INFO]


def test_a_failure_of_the_added_pass_keeps_what_was_already_found(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object) -> set[str]:
        raise RuntimeError("git show failed")

    monkeypatch.setattr(removed_test, "_module_defines", broken)
    gone = "def test_two():\n    assert stale.X\n"
    findings = repo({"calc.py": MODULE, "stale.py": "X = 1\n", "tests/test_calc.py": TEST, "tests/test_stale.py": "import stale\n\n\n" + gone}, {"stale.py": None, "tests/test_calc.py": TEST.split("def test_other")[0], "tests/test_stale.py": None})
    assert any("test_other" in finding.message for finding in findings)
    assert [finding.severity for finding in findings if finding.message.startswith("not checked")] == [Severity.INFO]


def test_a_module_git_takes_for_a_rename_is_still_a_move(repo) -> None:
    test = "import calc\nfrom helper import pair\n\n\ndef test_combine():\n    assert calc.combine(*pair()) == 3\n"
    before = {"calc.py": MODULE, "helper.py": "def pair():\n    return 1, 2\n", "tests/test_calc.py": test}
    findings = repo(before, {"calc.py": None, "pricing.py": MODULE, "helper.py": None, "tests/test_calc.py": None})
    assert _names(findings) == ["test_combine"]


def test_an_uncommitted_definition_is_not_part_of_the_commit(repo, tmp_path: Path) -> None:
    test = "import calc\n\n\ndef test_combine():\n    assert calc.combine(1, 2) == 3\n"
    repo({"calc.py": MODULE, "common.py": "X = 1\n", "tests/test_calc.py": test}, {"calc.py": None, "tests/test_calc.py": None})
    (tmp_path / "common.py").write_text("X = 1\n\n\n" + MODULE, encoding="utf-8")
    assert removed_test.diagnostics("HEAD~1") == []


@pytest.mark.parametrize("fee_survives", [False, True])
def test_only_the_test_that_used_the_moved_function_is_noted(repo, fee_survives: bool) -> None:
    test = "import calc\n\n\ndef test_combine():\n    assert calc.combine(1, 2) == 3\n\n\ndef test_fee():\n    assert calc.flat_fee() == 1\n"
    fee = "def flat_fee():\n    return 1\n"
    before = {"calc.py": "from discounts import flat_fee\n\n\n" + MODULE, "discounts.py": fee, "common.py": "X = 1\n", "tests/test_calc.py": test}
    then = {"calc.py": None, "common.py": "X = 1\n\n\n" + MODULE, "tests/test_calc.py": None}
    if not fee_survives:
        then["discounts.py"] = None
    findings = repo(before, then)
    assert _names(findings) == (["test_combine", "test_fee"] if fee_survives else ["test_combine"])
    assert _names([f for f in findings if "only moved" in f.message]) == ["test_combine"]
    assert _names([f for f in findings if "still alive" in f.message and "discounts.flat_fee" in f.message]) == (["test_fee"] if fee_survives else [])
    assert len(findings) == (2 if fee_survives else 1)
    assert all(f.severity == Severity.INFO for f in findings)


def test_a_test_whose_name_says_nothing_of_a_dotted_call_is_still_noted(repo) -> None:
    test = "import app.calc\n\n\ndef test_two_values():\n    assert app.calc.combine(1, 2) == 3\n"
    findings = repo({"app/calc.py": MODULE, "common.py": "X = 1\n", "tests/test_calc.py": test}, {"app/calc.py": None, "common.py": "X = 1\n\n\n" + MODULE, "tests/test_calc.py": None})
    assert _names(findings) == ["test_two_values"]


@pytest.mark.parametrize("use", ["assert calc.combine(1, 2).real == 3", "op = calc.combine\n    assert op(1, 2) == 3"])
def test_a_field_of_the_result_or_a_reference_does_not_hide_the_move(repo, use: str) -> None:
    test = f"import calc\n\n\ndef test_real():\n    {use}\n"
    findings = repo({"calc.py": MODULE, "common.py": "X = 1\n", "tests/test_calc.py": test}, {"calc.py": None, "common.py": "X = 1\n\n\n" + MODULE, "tests/test_calc.py": None})
    assert _names(findings) == ["test_real"]


def test_bad_deleted_source_does_not_hide_a_move_from_another_source(repo) -> None:
    test = "import calc\n\n\ndef test_combine():\n    assert calc.combine(1, 2) == 3\n"
    before = {"calc.py": MODULE + "\nUNIT = 'USD'\n", "common.py": "X = 1\n",
              "old_invalid.py": "def broken(:\n", "tests/test_calc.py": test}
    then = {"calc.py": None, "old_invalid.py": None, "tests/test_calc.py": None, "common.py": "X = 1\n\n" + MODULE}
    findings = repo(before, then)
    assert _names(findings) == ["test_combine"]
    unchecked = [f for f in findings if f.rule != RULE]
    assert [(f.file_path, f.rule) for f in unchecked] == [("old_invalid.py", "protected-surface/not-checked")]
    assert "base" in unchecked[0].message


def test_a_moved_helper_does_not_hide_the_moved_subject(repo) -> None:
    body = "def assemble():\n    return 1\n\n\ndef transform(x):\n    return x\n"
    test = "import calc\n\n\ndef test_transform_pipeline():\n    assert pipeline(calc.transform, calc.assemble())\n"
    findings = repo({"calc.py": body, "common.py": "X = 1\n", "tests/test_calc.py": test}, {"calc.py": None, "common.py": "X = 1\n\n\n" + body, "tests/test_calc.py": None})
    assert _names(findings) == ["test_transform_pipeline"]


def test_new_move_has_the_same_findings_before_add_after_add_and_after_commit(repo, tmp_path: Path) -> None:
    repo({"calc.py": MODULE, "tests/test_calc.py": TEST, ".gitignore": "ignored.py\n"}, {"notes.txt": "base marker\n"})
    _git(tmp_path, "branch", "baseline")
    (tmp_path / "calc.py").unlink()
    (tmp_path / "tests/test_calc.py").unlink()
    (tmp_path / "ignored.py").write_text(MODULE, encoding="utf-8")
    assert removed_test.diagnostics("baseline", worktree=True) == []
    (tmp_path / "pricing.py").write_text("UNIT = 'USD'\n\n" + MODULE, encoding="utf-8")
    levels = {}
    for phase, git_args in (("before add", None), ("after add", ("add", "-A")), ("after commit", ("commit", "-qm", "move"))):
        if git_args:
            _git(tmp_path, *git_args)
        findings = removed_test.diagnostics("baseline", worktree=True)
        assert _names(findings) == ["test_combine", "test_other"]
        levels[phase] = {f.severity for f in findings}
    committed = removed_test.diagnostics("baseline")
    assert _names(committed) == ["test_combine", "test_other"]
    assert all(level == {Severity.WARNING} for level in levels.values())
    assert {f.severity for f in committed} == {Severity.WARNING}


@pytest.mark.parametrize("remove_unrelated", [False, True])
def test_committed_removals_ignore_disk_tests_and_definitions(repo, tmp_path: Path, remove_unrelated: bool) -> None:
    before = {"calc.py": MODULE, "other.py": "VALUE = 1\n", "tests/test_calc.py": TEST}
    then = {"tests/test_calc.py": "from calc import combine\n", ".gitignore": "calc.py\n"}
    if remove_unrelated:
        then["other.py"] = None
    expected = repo(before, then)
    assert _names(expected) == ["test_combine", "test_other"]
    assert {f.severity for f in expected} == {Severity.INFO if remove_unrelated else Severity.WARNING}
    (tmp_path / "calc.py").unlink()
    assert removed_test.diagnostics("HEAD~1") == expected
    (tmp_path / "tests/test_calc.py").write_text(TEST, encoding="utf-8")
    assert removed_test.diagnostics("HEAD~1") == expected


@pytest.mark.parametrize("bad", ["\ufeff\ufeff" + TEST, "def broken(:\n"])
def test_only_one_bom_is_removed_and_bad_base_does_not_hide_other_findings(repo, capsys, bad: str) -> None:
    before = {"calc.py": MODULE, "tests/test_gone.py": "\ufeff" + TEST, "tests/test_bad.py": bad,
              "tests/test_empty.py": "\ufeffVALUE = 1\n"}
    then = {"tests/test_gone.py": "\ufefffrom calc import combine\n", "tests/test_bad.py": "VALUE = 2\n",
            "tests/test_empty.py": "VALUE = 2\n", "tests/test_added.py": "VALUE = 3\n"}
    findings = repo(before, then)
    assert _names(findings) == ["test_combine", "test_other"]
    unchecked = [f for f in findings if f.rule != RULE]
    assert [(f.file_path, f.rule) for f in unchecked] == [("tests/test_bad.py", "protected-surface/not-checked")]
    assert "base" in unchecked[0].message
    assert capsys.readouterr().err == ""


def test_a_new_file_with_a_git_filter_does_not_hide_tracked_removals(repo, tmp_path: Path) -> None:
    repo({"calc.py": MODULE, "tests/test_calc.py": TEST, ".gitattributes": "other.py filter=example\n"},
         {"notes.txt": "base marker\n"})
    (tmp_path / "tests/test_calc.py").unlink()
    (tmp_path / "other.py").write_text("MSG = 1\n", encoding="utf-8")
    findings = removed_test.diagnostics("HEAD", worktree=True)
    assert _names(findings) == ["test_combine", "test_other"]
    assert [(f.file_path, f.rule) for f in findings if f.rule != RULE] == [("other.py", "protected-surface/not-checked")]


@pytest.mark.parametrize('untracked', [False, True])
@pytest.mark.parametrize(('attribute', 'key', 'driver'), [
    ('diff=example', 'diff.example.textconv', '/usr/bin/true'),
    ('filter=example', 'filter.example.clean', '/usr/bin/tee'),
])
def test_worktree_diff_does_not_run_external_conversions(repo, tmp_path, monkeypatch, attribute, key, driver, untracked) -> None:
    path = 'tests/test_calc.py'
    repo({'calc.py': MODULE, path: TEST, '.gitattributes': f'{path} {attribute}\n'}, {'notes.txt': 'base marker\n'})
    _git(tmp_path, 'config', key, driver)
    (tmp_path / path).write_text(TEST.split('def test_other')[0], encoding='utf-8')
    if untracked:
        (tmp_path / 'extra.py').write_text('VALUE = 1\n', encoding='utf-8')
    monkeypatch.setenv('GIT_TRACE', '1')
    run = subprocess.run
    traces = []

    def traced(*args, **kwargs):
        result = run(*args, **kwargs)
        traces.append(result.stderr if isinstance(result.stderr, str) else result.stderr.decode())
        return result

    monkeypatch.setattr(subprocess, 'run', traced)
    findings = removed_test.diagnostics('HEAD', worktree=True)
    assert _names(findings) == ['test_other']
    assert not any('run_command:' in line and driver in line for trace in traces for line in trace.splitlines())


def test_unreadable_worktree_test_does_not_hide_other_removals(repo, tmp_path: Path) -> None:
    repo({"calc.py": MODULE, "tests/test_calc.py": TEST, "tests/test_bad.py": "VALUE = 1\n"},
         {"notes.txt": "base marker\n"})
    (tmp_path / "tests/test_calc.py").unlink()
    (tmp_path / "tests/test_bad.py").write_bytes(b"\xff\n")
    findings = removed_test.diagnostics("HEAD", worktree=True)
    assert _names(findings) == ["test_combine", "test_other"]
    assert [(f.file_path, f.rule) for f in findings if f.rule != RULE] == [("tests/test_bad.py", "protected-surface/not-checked")]
