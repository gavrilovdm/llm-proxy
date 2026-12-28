from __future__ import annotations

import argparse
import io
import json
import re
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote
from xml.etree import ElementTree
from xml.parsers import expat

sys.path.insert(0, str(Path(__file__).resolve().parent))
import role_check  # noqa: E402
from accepted import status_in  # noqa: E402
from ids_check import SPEC_ID, Mark, named_tests, read_marks, requirement_texts, tests_without_id  # noqa: E402
from small_fix import NAMED_PLAN, PLAN  # noqa: E402

PASSED, FAILED, SKIPPED, NOT_RUN = "passed", "failed", "skipped", "not run"
WORST_FIRST = (FAILED, SKIPPED, NOT_RUN, PASSED)
CHANGED, NO_TEST = "changed in this PR", "no test named"
PARAMETERS = re.compile(r"(?<=\w)\[.*\]$", re.S)
TEST_REPORT = re.compile(r"test-report(-.*)?")
ARTIFACT = "requirements"
OWN_WORKFLOW = ".github/workflows/roles.yml"
RUN_URL = re.compile(r"https://[^/]+/[^/]+/[^/]+/actions/runs/(\d+)")
PAGE = 100
FILE_SHAPE = {"v": 1, "pr": 0, "commit": "", "run_url": "", "folders": []}
READ_ERRORS = (role_check.GhError, OSError, LookupError, TypeError, ValueError, zipfile.BadZipFile)


class NoFile(Exception):
    pass


@dataclass(frozen=True)
class Requirement:
    text: str
    tests: tuple[str, ...]
    mark: Mark | None = None


@dataclass(frozen=True)
class Report:
    url: str
    cases: tuple[tuple[str, str], ...]


def read_requirements(spec: str) -> dict[int, Requirement]:
    named, without_id = named_tests(spec), tests_without_id(spec)
    marks = read_marks(spec).marks
    return {n: Requirement(SPEC_ID.sub("", text).strip(),
                           tuple(dict.fromkeys([*named.get(n, ()), *without_id.get(n, ())])), marks.get(n))
            for n, text in requirement_texts(spec).items()}


def worst(results) -> str:
    return next(result for result in WORST_FIRST if result in results)


def is_named(case: str, name: str) -> bool:
    return any(title == name or title.endswith(f" {name}") for title in (case, PARAMETERS.sub("", case)))


def evidence(name: str, reports: list[Report]) -> list[dict]:
    found = []
    for report in reports:
        results = {result for case, result in report.cases if is_named(case, name)}
        if results:
            found.append({"name": name, "result": worst(results), "url": report.url})
    return found or [{"name": name, "result": NOT_RUN, "url": ""}]


def judge(number: int, requirement: Requirement, changed: bool, reports: list[Report]) -> dict:
    if requirement.mark and not changed:
        return {"id": f"R{number}", "text": requirement.text, "status": role_check.NO_PERMANENT_TEST,
                "reason": requirement.mark.reason, "checked_by": requirement.mark.checked_by, "tests": []}
    tests = [item for name in requirement.tests for item in evidence(name, reports)]
    result = worst({item["result"] for item in tests}) if tests else NO_TEST
    reason = CHANGED if changed else "" if result == PASSED else result
    return {"id": f"R{number}", "text": requirement.text, "status": "unproved" if reason else "proved", "reason": reason, "tests": tests}


def judge_folder(folder: str, accepted: dict[int, Requirement], before: dict[int, Requirement],
                 after: dict[int, Requirement], reports: list[Report]) -> dict:
    changed = {n for n in {*before, *after} if before.get(n) != after.get(n)}
    return {"folder": folder,
            "requirements": [judge(n, requirement, n in changed, reports) for n, requirement in accepted.items()],
            "added": [f"R{n}" for n in after if n in changed and n not in before and n not in accepted]}


def refuse_doctype(*_) -> None:
    raise ValueError("a test report has a DOCTYPE")


def read_cases(xml: bytes) -> list[tuple[str, str]]:
    # SECURITY: a DOCTYPE can expand entities without limit; it is refused before ElementTree reads the text.
    guard = expat.ParserCreate()
    guard.StartDoctypeDeclHandler = refuse_doctype
    try:
        guard.Parse(xml, True)
        root = ElementTree.fromstring(xml)
    except (expat.ExpatError, ElementTree.ParseError) as error:
        raise ValueError(f"a test report is not readable XML: {error}") from error
    uncounted = {case for suite in root.iter("testsuite") if has_uncounted_cases(suite) for case in suite.findall("testcase")}
    return [(case.get("name", ""), case_result(case, SKIPPED if case in uncounted else PASSED)) for case in root.iter("testcase")]


def has_uncounted_cases(suite: ElementTree.Element) -> bool:
    # WORKAROUND: jest-junit writes a todo as a case without a mark and leaves it out of `tests`; drop when it marks todos as skipped.
    return "tests" in suite.attrib and int(suite.attrib["tests"]) < len(suite.findall("testcase"))


def case_result(case: ElementTree.Element, unmarked: str) -> str:
    marks = {child.tag for child in case}
    return FAILED if marks & {"failure", "error"} else SKIPPED if "skipped" in marks else unmarked


def listed(gh, path: str, key: str) -> list[dict]:
    items, page = [], 1
    while True:
        found = role_check._get(gh, f"{path}{'&' if '?' in path else '?'}per_page={PAGE}&page={page}")[key]
        items += found
        if len(found) < PAGE:
            return items
        page += 1


def unpacked(gh, artifact: dict, ending: str) -> list[bytes]:
    packed = gh("api", f"repos/{{owner}}/{{repo}}/actions/artifacts/{artifact['id']}/zip", binary=True)
    with zipfile.ZipFile(io.BytesIO(packed)) as archive:
        return [archive.read(name) for name in archive.namelist() if name.endswith(ending)]


def newest_runs(gh, commit: str) -> list[dict]:
    newest: dict[int, dict] = {}
    for run in listed(gh, f"actions/runs?head_sha={commit}&event=pull_request&status=completed", "workflow_runs"):
        known = newest.get(run["workflow_id"])
        if known is None or role_check._time(run["run_started_at"]) > role_check._time(known["run_started_at"]):
            newest[run["workflow_id"]] = run
    return list(newest.values())


def read_reports(gh, commit: str) -> list[Report]:
    reports = []
    for run in newest_runs(gh, commit):
        attempt_began = role_check._time(run["run_started_at"])
        files = [xml for artifact in listed(gh, f"actions/runs/{run['id']}/artifacts", "artifacts")
                 if TEST_REPORT.fullmatch(artifact["name"]) and role_check._time(artifact["created_at"]) >= attempt_began
                 for xml in unpacked(gh, artifact, ".xml")]
        if files:
            reports.append(Report(run["html_url"], tuple(case for xml in files for case in read_cases(xml))))
    return reports


def pull_at(gh, pr: str, commit: str) -> dict:
    pull = role_check._get(gh, f"pulls/{pr}")
    if pull["head"]["sha"] != commit:
        raise NoFile(f"{commit[:7]} is not the head of PR #{pr} any more")
    return pull


def plan_folders(gh, pull: dict, files: list[dict]) -> list[str]:
    plans = {file["filename"] for file in files if PLAN.fullmatch(file["filename"]) and file["status"] != "removed"}
    plans |= {plan for plan in NAMED_PLAN.findall(pull["body"] or "")
              if plan not in plans and role_check._content(gh, plan, pull["head"]["sha"]) is not None}
    return sorted(plan.rsplit("/", 1)[0] for plan in plans)


def accepted_requirements(gh, folder: str) -> dict[int, Requirement]:
    spec = role_check._content(gh, f"{folder}/spec.md")
    found = read_requirements(spec) if spec and status_in(spec) == "accepted" else {}
    if not found:
        raise NoFile(f"{folder} has no accepted spec with requirements on the default branch")
    return found


def edited_requirements(gh, pull: dict, folder: str, touched: set[str]) -> list[dict[int, Requirement]]:
    path = f"{folder}/spec.md"
    if path not in touched:
        return [{}, {}]
    head = pull["head"]["sha"]
    base = role_check._get(gh, f"compare/{quote(pull['base']['ref'], safe='')}...{head}")["merge_base_commit"]["sha"]
    return [read_requirements(role_check._content(gh, path, ref) or "") for ref in (base, head)]


def build(gh, pr: str, commit: str, run_url: str) -> dict:
    pull = pull_at(gh, pr, commit)
    files = role_check._changed_files(gh, pr)
    if len(files) < pull["changed_files"]:
        raise ValueError(f"GitHub returned {len(files)} of {pull['changed_files']} changed files")
    folders = plan_folders(gh, pull, files)
    if not folders:
        raise NoFile(f"PR #{pr} has no plan")
    accepted = {folder: accepted_requirements(gh, folder) for folder in folders}
    reports = read_reports(gh, commit)
    if not reports:
        raise NoFile(f"no test report of {commit[:7]}")
    touched = {file.get(key) for file in files for key in ("filename", "previous_filename")}
    judged = [judge_folder(folder, accepted[folder], *edited_requirements(gh, pull, folder, touched), reports) for folder in folders]
    pull_at(gh, pr, commit)
    return {"v": 1, "pr": int(pr), "commit": commit, "run_url": run_url, "folders": judged}


def trusted_run(gh, url: str) -> str:
    # SECURITY: any bot can write a comment that looks like a card, so the run it names is checked before its file is read.
    # A workflow_run run of roles.yml always comes from the default branch.
    found = RUN_URL.fullmatch(url)
    if not found:
        raise ValueError(f"the card names no run: {url}")
    run = role_check._get(gh, f"actions/runs/{found.group(1)}")
    if (run["event"], run["path"].split("@")[0], run["html_url"]) != ("workflow_run", OWN_WORKFLOW, url):
        raise ValueError(f"{url} is not a run of the check")
    return found.group(1)


def download(gh, entry: dict) -> dict:
    run = trusted_run(gh, entry["url"])
    kept = [artifact for artifact in listed(gh, f"actions/runs/{run}/artifacts", "artifacts") if artifact["name"] == ARTIFACT]
    if not kept:
        raise ValueError(f"{entry['url']} holds no file any more")
    newest = max(kept, key=lambda artifact: role_check._time(artifact["created_at"]))
    if newest["expired"]:
        raise ValueError(f"the file of {entry['url']} has expired")
    file = json.loads(unpacked(gh, newest, ".json")[0])
    if not role_check._has_shape(file, FILE_SHAPE) or not any(folder["requirements"] for folder in file["folders"]):
        raise ValueError(f"{entry['url']} holds something else than a requirements file")
    if file["pr"] != entry["pr"]:
        raise ValueError(f"the file of {entry['url']} is of PR #{file['pr']}, not #{entry['pr']}")
    return file


def file_on_the_card(gh, number: str) -> dict:
    resolution = role_check.resolve_task(gh, number)
    entry = role_check._sound_data(resolution)["requirements"] if resolution.card else None
    if entry is None:
        raise NoFile(f"no file: the card of #{number} names none")
    if resolution.thread.is_pr and entry["pr"] != int(number):
        raise NoFile(f"no file for PR #{number}: the card names one of PR #{entry['pr']}")
    return download(gh, entry)


def requirement_lines(file: dict) -> list[str]:
    lines = []
    for folder in file["folders"]:
        for item in folder["requirements"]:
            label = role_check.shown_id(file, folder, item["id"])
            if item["status"] == role_check.NO_PERMANENT_TEST:
                lines.append(f"{label}: {role_check.NO_PERMANENT_TEST}: {item['reason']}. Checked by: {item['checked_by']}.")
            elif item["status"] != "proved":
                lines.append(f"{label}: {item['reason']}: {item['text']}")
        lines += [f"{role_check.shown_id(file, folder, added)}: not accepted yet" for added in folder["added"]]
    return lines


def fetch(gh, number: str, out: str | None) -> int:
    file = file_on_the_card(gh, number)
    if out:
        Path(out).write_text(json.dumps(file, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    head = role_check._get(gh, f"pulls/{file['pr']}")["head"]["sha"]
    if file["commit"] != head:
        raise NoFile(f"PR #{file['pr']}: the file is for the older commit {file['commit'][:7]}, the head is {head[:7]}")
    entry = role_check.requirements_entry(file)
    print("\n".join([f"PR #{file['pr']} at {head[:7]}: {entry['proved']} of {entry['total']} requirements proved",
                     *requirement_lines(file)]))
    return 1 if entry["left"] or entry["added"] else 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build")
    b.add_argument("pr")
    b.add_argument("--commit", required=True)
    b.add_argument("--run-url", required=True)
    b.add_argument("--out", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("number")
    f.add_argument("--out")
    args = parser.parse_args(argv[1:])

    if args.command == "build":
        try:
            file = build(role_check.run_gh, args.pr, args.commit, args.run_url)
            Path(args.out).write_text(json.dumps(file, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except NoFile as reason:
            print(f"build: no file: {reason}", file=sys.stderr)
        except READ_ERRORS as error:
            print(f"build: GitHub or a report cannot be read: {error!r}", file=sys.stderr)
            return 1
        return 0
    try:
        return fetch(role_check.run_gh, args.number, args.out)
    except NoFile as reason:
        print(reason)
        return 1
    except READ_ERRORS as error:
        print(f"fetch: GitHub or the file cannot be read: {error!r}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
