"""The repository's versioned verification exam matches the active project gate."""
import sys as _sys
import unittest
from pathlib import Path

for _p in (str(Path(__file__).resolve().parents[1]),
           str(Path(__file__).resolve().parents[1] / "scripts")):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)

from codeloop.cp import runtime


class ProjectExamPolicyTests(unittest.TestCase):
    def test_repository_exam_copies_the_registered_verification_policy(self):
        project_root = Path(__file__).resolve().parents[3]
        exam_path = project_root / runtime.EXAM_PATH
        exam = runtime.parse_exam(exam_path.read_text(encoding="utf-8"))

        self.assertEqual({"verification": [
            ["{python}", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"],
            ["{python}", "code-loop/scripts/test_shims.py"],
            ["{python}", "-m", "unittest", "discover", "-s", "services/code-loop/tests",
             "-p", "test_*.py"],
        ], "required_checks": []}, exam)
