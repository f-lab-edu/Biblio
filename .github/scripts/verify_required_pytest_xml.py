"""Fail CI if required pytest modules/classes were skipped, failed, or never executed."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
import sys
import xml.etree.ElementTree as ET


@dataclass(frozen=True)
class TestCaseResult:
    classname: str
    name: str
    status: str
    detail: str = ""

    @property
    def label(self) -> str:
        return f"{self.classname}::{self.name}" if self.classname else self.name


def _parse_testcase(element: ET.Element) -> TestCaseResult:
    classname = element.attrib.get("classname", "")
    name = element.attrib.get("name", "")
    for tag, status in (("failure", "failed"), ("error", "error"), ("skipped", "skipped")):
        child = element.find(tag)
        if child is not None:
            detail = child.attrib.get("message") or (child.text or "").strip()
            return TestCaseResult(classname=classname, name=name, status=status, detail=detail)
    return TestCaseResult(classname=classname, name=name, status="passed")


def load_testcases(junit_paths: list[Path]) -> list[TestCaseResult]:
    cases: list[TestCaseResult] = []
    for path in junit_paths:
        if not path.is_file():
            raise FileNotFoundError(f"JUnit XML report not found: {path}")
        root = ET.parse(path).getroot()
        cases.extend(_parse_testcase(node) for node in root.iter("testcase"))
    return cases


def _matches_target(classname: str, target: str) -> bool:
    return classname == target or classname.startswith(f"{target}.")


def verify_testcases(
    cases: list[TestCaseResult],
    required_targets: list[str],
    *,
    forbid_skips: bool,
) -> tuple[list[str], dict[str, int]]:
    errors: list[str] = []
    if not cases:
        errors.append("No test cases were recorded in the JUnit XML report(s).")
        return errors, {}

    non_passing = [case for case in cases if case.status in ("failed", "error")]
    if non_passing:
        sample = ", ".join(case.label for case in non_passing[:10])
        errors.append(f"Found {len(non_passing)} failing/errored test(s): {sample}")

    if forbid_skips:
        skipped = [case for case in cases if case.status == "skipped"]
        if skipped:
            details = "; ".join(f"{case.label} ({case.detail})" for case in skipped[:10])
            errors.append(f"Found {len(skipped)} skipped test(s) while skips are forbidden: {details}")

    counts: dict[str, int] = {}
    for target in required_targets:
        matched = [case for case in cases if _matches_target(case.classname, target)]
        passed = [case for case in matched if case.status == "passed"]
        skipped = [case for case in matched if case.status == "skipped"]
        counts[target] = len(passed)
        if not matched:
            errors.append(f"Required test target did not run: {target}")
        elif skipped:
            details = "; ".join(f"{case.label} ({case.detail})" for case in skipped[:5])
            errors.append(f"Required test target had {len(skipped)} skipped test(s): {target} -> {details}")
        elif not passed:
            errors.append(f"Required test target had 0 passing tests: {target}")

    return errors, counts


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--junit",
        action="append",
        required=True,
        type=Path,
        help="Path to a pytest --junitxml report file (repeatable).",
    )
    parser.add_argument(
        "--require",
        action="append",
        required=True,
        help="Required dotted pytest classname or module prefix that must pass without skips.",
    )
    parser.add_argument(
        "--forbid-skips",
        action="store_true",
        help="Fail if any test case in the provided JUnit XML report(s) was skipped.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cases = load_testcases(args.junit)
    except (FileNotFoundError, ET.ParseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    errors, counts = verify_testcases(
        cases,
        args.require,
        forbid_skips=args.forbid_skips,
    )
    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1

    summary = ", ".join(f"{target}={count}" for target, count in counts.items())
    print(f"Verified {len(cases)} executed test case(s) with 0 skips: {summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
