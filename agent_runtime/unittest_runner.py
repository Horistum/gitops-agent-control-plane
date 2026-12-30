"""Build a self-contained verification command for ordinary unittest projects.

The policy carries the runner source, so every observation uses the same
implementation, including on the original revision without any product edits.
"""
import inspect

from .io import Closed
from .paths import valid_path


def command(directory: str, report: str) -> list[str]:
    """Return Podman argv. Test IDs are discovery-relative module.Class:method."""
    def literal(path):
        return valid_path(path) and len(path) <= 500 and not any(c in path for c in "*?[")

    if not literal(report) or (directory != "." and not literal(directory)):
        raise Closed("Use literal repository-relative unittest and report paths.")
    if not report.endswith(".xml"):
        raise Closed("Provide a generated .xml file for unittest results.")
    source = inspect.getsource(_run) + "\n_run()"
    return ["python3", "-c", source, directory, report]


def _run():
    import sys
    sys.dont_write_bytecode = True
    if sys.path[0] == "":
        sys.path.pop(0)
    from pathlib import Path
    import re
    import unittest
    import xml.etree.ElementTree as ET

    root = Path.cwd()
    directory, report = (root / arg for arg in sys.argv[1:])
    del sys.argv[1:]
    if directory.resolve() != directory or report.resolve() != report:
        sys.exit("Unexpected symlink in unittest paths")
    sys.path.insert(0, str(root))
    if (root / "src").is_dir():
        sys.path.insert(1, str(root / "src"))
    top = directory
    while top != root and (top / "__init__.py").is_file():
        top = top.parent
    package = ".".join(directory.relative_to(top).parts)
    prefix = package + "." if package else ""
    suite = ET.Element("testsuite")

    class Result(unittest.TestResult):
        current = None

        def case(self, test):
            if test is self.current:
                return self.row
            name, _, method = test.id().rpartition(".")
            return ET.SubElement(suite, "testcase", classname=name.removeprefix(prefix)
                                 or type(test).__name__, name=method)

        def startTest(self, test):
            super().startTest(test)
            self.row = self.case(test)
            self.current = test

        def stopTest(self, test):
            self.current = None
            super().stopTest(test)

        def record(self, test, kind, message):
            row = self.case(test)
            # A skipped subtest must never hide a failure in another subtest.
            if kind == "skipped" and len(row):
                return
            skip = row.find("skipped")
            if skip is not None:
                row.remove(skip)
            ET.SubElement(row, kind).text = re.sub(
                r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]", "?", str(message)[-1000:])

        def addFailure(self, test, err):
            super().addFailure(test, err)
            self.record(test, "failure", self.failures[-1][1])

        def addError(self, test, err):
            super().addError(test, err)
            self.record(test, "error", self.errors[-1][1])

        def addSubTest(self, test, subtest, err):
            if err:
                if issubclass(err[0], test.failureException):
                    self.addFailure(test, err)
                else:
                    self.addError(test, err)

        def addSkip(self, test, reason):
            super().addSkip(test, reason)
            self.record(getattr(test, "test_case", test), "skipped", reason)

        def addExpectedFailure(self, test, err):
            super().addExpectedFailure(test, err)
            self.record(test, "skipped", "expected failure")

        def addUnexpectedSuccess(self, test):
            super().addUnexpectedSuccess(test)
            self.record(test, "error", "unexpected success")

    report.parent.mkdir(parents=True, exist_ok=True)
    with report.open("xb") as stream:
        result = Result()
        tests = unittest.TestLoader().discover(str(directory), "test_*.py", str(top))
        tests.run(result)
        suite.set("tests", str(len(suite)))
        for tag, key in (("skipped", "skipped"), ("failure", "failures"), ("error", "errors")):
            suite.set(key, str(sum(case.find(tag) is not None for case in suite)))
        ET.ElementTree(suite).write(stream, encoding="utf-8")
    if len(suite) == 0:
        sys.exit(f"No unittest cases discovered in {directory.relative_to(root)} (test_*.py)")
    print(f"Ran {result.testsRun} tests, {suite.get('failures')} failed, "
          f"{suite.get('errors')} errors, {suite.get('skipped')} skipped")
    sys.exit(0 if result.testsRun and result.wasSuccessful() else 1)
