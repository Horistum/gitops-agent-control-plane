"""Run unittest from the product root and write JUnit results."""

import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path


class Report(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.suite = ET.Element("testsuite")
        self.current = None

    def startTest(self, test):
        super().startTest(test)
        self.current = test
        self.case = self._new_case(test)

    def _new_case(self, test):
        return ET.SubElement(self.suite, "testcase", classname=type(test).__name__,
                             name=getattr(test, "_testMethodName", test.id()))

    def _outcome(self, test, kind):
        # Class and module fixtures can fail without a preceding startTest.
        case = self.case if test is self.current else self._new_case(test)
        return ET.SubElement(case, kind)

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._outcome(test, "failure").text = self.failures[-1][1]

    def addError(self, test, err):
        super().addError(test, err)
        self._outcome(test, "error").text = self.errors[-1][1]

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self._outcome(getattr(test, "test_case", test), "skipped").set("message", reason)

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self._outcome(test, "skipped").set("message", "expected failure")

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self._outcome(test, "error").text = "unexpected success"

    def addSubTest(self, test, subtest, err):
        if err is not None:
            if issubclass(err[0], test.failureException):
                self.addFailure(test, err)
            else:
                self.addError(test, err)


if __name__ == "__main__":
    sys.path.insert(0, str(Path.cwd()))
    result = Report()
    unittest.defaultTestLoader.discover("tests", pattern="test_*.py").run(result)
    Path("results").mkdir(exist_ok=True)
    ET.ElementTree(result.suite).write("results/tests.xml", encoding="utf-8")
    errors = len(result.errors) + len(result.unexpectedSuccesses)
    print(f"{result.testsRun} tests, {len(result.failures)} failures, {errors} errors")
    sys.exit(0 if result.wasSuccessful() else 1)
