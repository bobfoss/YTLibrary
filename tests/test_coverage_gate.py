from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests import check_coverage as gate


class CoverageGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(patch.object(gate, "PROTECTED", {"one.py::protected"}))
        self.totals = {"covered_lines": 100, "num_statements": 100, "covered_branches": 100, "num_branches": 100}
        self.module = {
            "summary": self.totals.copy(),
            "functions": {"protected": {"summary": self.totals.copy()}},
            "classes": {"Scope": {"summary": self.totals.copy()}},
        }
        self.report = {"meta": {"branch_coverage": True}, "totals": self.totals, "files": {"one.py": self.module}}

    def test_new_nested_production_module_cannot_vanish_from_the_report(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ("one.py", "yt_library/domain/nested.py", "scripts/tool.py", "tests/test_example.py"):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            files = gate.source_files(root)
            self.assertEqual(files, {"one.py", "yt_library/domain/nested.py", "scripts/tool.py"})
            issues = gate.check(self.report, files, ["one.py::renamed"])
            self.assertEqual(len(issues), 3)
            for name in ("nested.py", "tool.py", "renamed"):
                self.assertIn(name, str(issues))

    def test_requires_independent_floors_and_branch_measurement(self) -> None:
        for metric in ("covered_lines", "covered_branches"):
            with self.subTest(metric=metric):
                self.totals[metric] = 20
                self.assertEqual(len(gate.check(self.report, {"one.py"}, [])), 1)
                self.totals[metric] = 100
        self.report["meta"]["branch_coverage"] = False
        self.assertTrue(gate.check(self.report, {"one.py"}, []))

    def test_moving_scope_and_protected_scope_have_distinct_requirements(self) -> None:
        target = ["one.py", "one.py::Scope"]
        selected = self.module["classes"]["Scope"]["summary"]
        selected["covered_branches"] = 95
        self.assertEqual(gate.check(self.report, {"one.py"}, target), [])
        selected["covered_branches"] = 94
        self.module["functions"]["protected"]["summary"]["covered_lines"] = 99
        self.assertEqual(len(gate.check(self.report, {"one.py"}, target)), 2)
