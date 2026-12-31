"""Build a self-contained verification command for ordinary unittest projects.

The policy carries the runner source, so every observation uses the same
implementation, including on the original revision without any product edits.
"""
from fnmatch import fnmatchcase
import inspect
from pathlib import PurePosixPath
from unittest.loader import VALID_MODULE_NAME

from .contracts import ARGV
from .io import Closed
from .paths import valid_path


DEFAULT_PATTERN = "test_*.py"


def _patterns(patterns):
    if not isinstance(patterns, (tuple, list)):
        raise Closed("Expected a list of --test-pattern values.")
    for pattern in patterns:
        if (not isinstance(pattern, str) or not pattern.isprintable() or not pattern.strip()
                or "/" in pattern or "\\" in pattern or pattern in {".", ".."} or len(pattern) > 255):
            raise Closed("Use a filename glob for --test-pattern and set the directory with --tests.")
    return tuple(dict.fromkeys(patterns))


def discoverable_files(directory, tree):
    """Yield tracked modules reachable by unittest discovery without importing them."""
    root = PurePosixPath(directory)
    for name in tree:
        path = PurePosixPath(name)
        if not path.is_relative_to(root) or not VALID_MODULE_NAME.fullmatch(path.name):
            continue
        # unittest descends into a child directory only if it is a package.
        parents = path.relative_to(root).parents
        if any(str(root / parent / "__init__.py") not in tree for parent in parents if parent.parts):
            continue
        yield path


def selected_files(directory, patterns, tree):
    """Check explicit selectors against tracked modules without importing product code."""
    patterns = _patterns(patterns)
    selected, matched = set(), set()
    for path in discoverable_files(directory, tree):
        for pattern in patterns:
            if fnmatchcase(path.name, pattern):
                matched.add(pattern)
                selected.add(str(path))
    for pattern in patterns:
        if pattern not in matched:
            raise Closed(f"No tracked unittest module under {directory} matches --test-pattern {pattern!r}.")
    return selected


def command(directory: str, report: str, patterns=(), *, independent=None, related=()) -> list[str]:
    """Return Podman argv. Test IDs are discovery-relative module.Class:method."""
    def literal(path):
        return valid_path(path) and len(path) <= 500 and not any(c in path for c in "*?[")

    if not literal(report) or (directory != "." and not literal(directory)):
        raise Closed("Use literal repository-relative unittest and report paths.")
    if not report.endswith(".xml"):
        raise Closed("Provide a generated .xml file for unittest results.")
    if independent is not None and (
            not literal(independent) or PurePosixPath(independent).parent != PurePosixPath(directory)):
        raise Closed("The independent unittest must be directly inside the discovery directory.")
    if any(not literal(path) or not PurePosixPath(path).is_relative_to(directory) for path in related):
        raise Closed("Use literal related test files inside the discovery directory.")
    # Keep exact paths separate from filename globs, including in nested packages.
    # valid_path excludes control characters, so a newline cannot appear in a filename.
    extra = "\n".join([independent or ".", *related])
    if len(extra) > ARGV["items"]["maxLength"]:
        raise Closed("Related tests exceed command size. Narrow --allow or use --no-related-tests.")
    source = inspect.getsource(_run) + "\n_run()"
    argv = ["python3", "-c", source, directory, report, extra]
    patterns = _patterns(patterns) or (DEFAULT_PATTERN,)
    limit = ARGV["maxItems"] - len(argv)
    if len(patterns) > limit:
        raise Closed(f"Use at most {limit} distinct --test-pattern values.")
    return [*argv, *patterns]


def _run():
    import sys
    sys.dont_write_bytecode = True
    if sys.path[0] == "":
        sys.path.pop(0)
    from fnmatch import fnmatchcase
    from pathlib import Path
    import re
    import unittest
    import xml.etree.ElementTree as ET

    root = Path.cwd()
    directory, report = map(root.joinpath, sys.argv[1:3])
    extra = {str(root / path) for path in sys.argv[3].split("\n")}
    patterns = sys.argv[4:]
    del sys.argv[1:]
    if directory.resolve() != directory or report.resolve() != report:
        sys.exit("Symlink in test paths")
    sys.path.insert(0, str(root))
    if (root / "src").is_dir():
        sys.path.insert(1, str(root / "src"))
    top = directory
    while top != root and (top / "__init__.py").is_file():
        top = top.parent
    prefix = "".join(part + "." for part in directory.relative_to(top).parts)
    suite = ET.Element("testsuite")

    class Loader(unittest.TestLoader):
        def _match_path(self, path, full_path, pattern):
            return full_path in extra or any(fnmatchcase(path, p) for p in patterns)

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
            if kind == "skipped" and len(row):
                return
            skip = row.find("skipped")
            if skip is not None:
                row.remove(skip)
            ET.SubElement(row, kind).text = re.sub(
                r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]", "?", str(message)[-1000:])

        def addFailure(self, test, err):
            if getattr(test, "_agentctl_pair", False) and not len(self.row):
                self.row.set("paired", "1")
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
        Loader().discover(str(directory), patterns[0], str(top)).run(result)
        suite.set("tests", str(len(suite)))
        for tag, key in (("skipped", "skipped"), ("failure", "failures"), ("error", "errors")):
            suite.set(key, str(len(suite.findall(f"*[{tag}]"))))
        ET.ElementTree(suite).write(stream, encoding="utf-8")
    if not len(suite):
        sys.exit(f"No tests in {directory}")
    print(f"Ran {result.testsRun} tests, {suite.get('failures')} failed, "
          f"{suite.get('errors')} errors, {suite.get('skipped')} skipped")
    sys.exit(not (result.testsRun and result.wasSuccessful()))
