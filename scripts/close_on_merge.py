#!/usr/bin/env python3
"""Close-on-merge for the Nebos tracker: one implementation for every Nebos-ai repo.

On a merged pull request, move the tasks the PR names to done (or in_review when the
task's verification asks for a check on the running service).

What counts as a reference (NPTE-181)
-------------------------------------
Only a line that STARTS (after optional spaces or tabs) with ``Task:``, ``Tasks:``,
``Closes:`` or ``Refs:`` (any case), followed by a list of full task UUIDs or short ids
(``PREFIX-N``, for example ``MTCE-28``) separated by commas, semicolons, ``&`` or ``and``.
The list ends at the first word that is not an id. Everything else is context and is never
acted on: prose, quoted text, URLs, fenced code blocks, Markdown checklist lines and a UUID
in the middle of a sentence.

Short ids (INFR-413) are resolved through the tracker, which answers
``GET /api/v1/tasks/<ref>`` for a UUID or a short id under the caller's scope. The task
they resolve to is then handled exactly like a UUID reference; a short id and its UUID on
the same PR close the task once.

Steps the PR delivers (task 3d7ab1bb)
-------------------------------------
Checklist lines never name a task, but they do say which of its steps the PR covers. Before
moving a named task, the script ticks each of its OPEN steps that a ``- [x]`` line under a
Requirements heading covers, then asks for done. The rule is the one the MCP requirements
gate applies when the PR is opened (nebos-backend ``nebos_mcp/requirements_parse.py``): the
section starts at a heading whose text starts with "Requirements" and runs to the next
heading of the same or a higher level, and a line covers a step when it contains the step's
id or the first 30 characters of its title, both lower-cased with whitespace collapsed.
``- [ ]`` lines, lines outside that section and fenced code tick nothing. The task's comment
lists the steps ticked. A tick the tracker refuses fails the run.

Close evidence (MTCE-67)
------------------------
The tracker's done-evidence gate (nebos-projects ``api/lib/task_done_evidence.py``, MTCE-65)
wants each close to name the record that shows the work landed. Every move to done sends
``evidence``: the merged PR ``{kind: pull_request, id: owner/repo#N, state: merged,
as_of: <merged_at>}`` and, when the event gives it, the merge commit ``{kind: commit, id:
owner/repo@<sha>}``. The PR ref also carries ``opened_at``, the PR's opened time, from which
the tracker fills an empty started_at (TUPA-42); the tracker's evidence gate drops the key
when it stores the record. Each ref is built only when its parts match the tracker's own formats,
because the tracker refuses malformed evidence in every mode; with nothing well formed the
move is sent without evidence, as before. Moves to in_review send none.

Workaround review (AIEP-378)
----------------------------
A task tagged ``kind:build`` or ``kind:fix`` reaches done only with its workaround review,
the same rule the MCP done gate applies to ``update_task_status``, ``update_tasks_bulk`` and
``task_checkpoint`` (AIEP-230, nebos-backend ``api/services/workaround_review.py``). The
tracker cannot see a review recorded in the backend, so the review is read from the merged
PR body: a heading whose text starts with "Workaround review" (any level, any case), running
to the next heading of the same or a higher level. It holds either list items::

    ## Workaround review
    - way: another route sets the same status without the check
      verdict: close
      evidence: test_close_on_merge.py refuses it
      area: security
      soss_finding: 8ea918d6
    - none_found_tried: read every caller of the script and each tracker route it uses

or one fenced JSON block with the object ``update_task_status`` takes as its
``workaround_review`` argument. The review must pass the backend's rules, ported here:
each item has a ``way``, a ``verdict`` (adopt, close, remove_need) and ``evidence``; an item
whose ``area`` is security, access or data names its ``soss_finding``; or, with no items,
``none_found_tried`` says what was tried in 8 words or more. ``none found:`` is read as
``none_found_tried``.

With a valid review the task moves to done as before, and the close comment carries the
review. Without one (no section, or one that breaks a rule) the task moves to in_review, never
done, with a comment naming what is missing and how to close it through the done gate. The
run stays green: a merge is never failed over a missing review. A task already done is not
gated again, and a task that cannot be read is closed only when the PR carries a valid
review; otherwise it is left as it is and the run is red.

A task whose steps are not all ticked is only partly built, so a missing review does not move
it to in_review: its status stays, and the comment names the review and the open steps. When
its steps cannot be read, the task is left as it is and the run is red.

Behaviour kept from the per-repo copies
---------------------------------------
- The task is read first. When its **verification** text asks for a live check (after
  deploy, in production, live, deployed, app/api.nebbos.ai) it moves to in_review with a
  comment, not to done. A task that is already done is never reopened.
- 422 ``task_done_gate_open_steps`` (open checklist steps): comment the open steps, leave
  the task open, exit 0. Any other 422 fails the run.
- 404 (unknown UUID or short id): warning, continue. 409: already in that status,
  idempotent.
- The run is red only when at least one reference (UUID or short id) exists and the
  service key is missing or rejected, a short id lookup gets any answer but 200 or 404,
  a covered step cannot be read or ticked, a transition fails, or a task or its steps cannot
  be read and the PR carries no valid workaround review.

The script uses only the Python standard library. It holds no secret and no tenant data:
the key and the API base come from the environment.

Environment: NEBOS_SERVICE_KEY, NEBOS_API_BASE, PR_NUMBER, PR_TITLE, PR_BODY, PR_URL, REPO,
and optionally MERGE_SHA, MERGED_AT and PR_CREATED_AT (the merge commit, merge time and opened
time of the PR).
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_SHORT = r"[A-Z][A-Z0-9]*-[0-9]+"

# A reference line: starts with the keyword, nothing in front of it but spaces or tabs.
_REF_LINE = re.compile(
    r"^[ \t]*(?:tasks?|closes|refs)[ \t]*:[ \t]*(?P<rest>.*)$", re.IGNORECASE
)
# One list item after the keyword: a full UUID or a short id, with an optional separator.
_ITEM = re.compile(
    r"[ \t]*(?:,|;|&|(?i:and)\b)?[ \t]*"
    rf"(?:(?P<uuid>{_UUID})(?![0-9A-Za-z_-])|(?P<short>{_SHORT})(?![0-9A-Za-z_-]))"
)
_FENCE = re.compile(r"^[ \t]*(```|~~~)")

_VERIFICATION = re.compile(
    r"\*\*verification\*\*:?\s*(.*?)(?=\n\*\*[A-Za-z_]+\*\*|\Z)", re.DOTALL | re.IGNORECASE
)
_LIVE_CHECK = re.compile(
    r"after (?:the |a |each |its )?deploy(?:ment)?\b|post[- ]deploy"
    r"|\b(?:in|on|against) prod(?:uction)?\b|\blive\b|\bdeployed\b"
    r"|\b(?:app|api)\.nebbos\.ai\b",
    re.IGNORECASE,
)

# Requirements checklist, as nebos-backend nebos_mcp/requirements_parse.py defines it.
_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_CHECKLIST = re.compile(r"^\s*[-*+]\s+\[([ xX])\]\s+(.*\S)\s*$")
_TITLE_PREFIX_CHARS = 30

# Close evidence id parts, as nebos-projects api/lib/task_done_evidence.py checks them.
_REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_PR_NUMBER = re.compile(r"^[1-9][0-9]*$")
_SHA = re.compile(r"^[0-9a-f]{7,40}$")

DONE_GATE_ERROR = "task_done_gate_open_steps"

# Workaround review rules, ported from nebos-backend api/services/workaround_review.py
# (AIEP-230 / WRES-9). Keep these in step with that module: it is the definition.
REVIEW_KINDS = frozenset({"kind:build", "kind:fix"})
VERDICTS: tuple[str, ...] = ("adopt", "close", "remove_need")
GUARDED_AREAS: tuple[str, ...] = ("security", "access", "data")
AREAS: tuple[str, ...] = (*GUARDED_AREAS, "other")
ITEM_KEYS = frozenset({"way", "verdict", "evidence", "area", "soss_finding"})
MAX_ITEMS = 30
TEXT_MAX_CHARS = 1000
NONE_FOUND_MIN_WORDS = 8
REVIEW_EVENT = "governance.workaround_review"
REVIEW_COMMENT_MAX_CHARS = 6000
# The tracker refuses a comment over 10,000 characters, so a longer one is cut, never lost.
COMMENT_MAX_CHARS = 9900

_REVIEW_HEADING = "workaround review"
_REVIEW_BULLET = re.compile(r"^(?P<indent>[ \t]*)[-*+][ \t]+(?:\[[ xX]\][ \t]+)?(?P<rest>.*)$")
_REVIEW_FIELD = re.compile(r"^(?P<key>[A-Za-z*_` -]{1,40}?)[ \t]*:(?P<value>.*)$")
_FIELD_ALIASES = {"none_found": "none_found_tried", "none_found_tried": "none_found_tried"}
_MISSING_REVIEW = (
    "a 'Workaround review' section in the PR body: each way the change could be used or "
    "reached without its intended path, with its verdict (adopt, close or remove_need) and "
    "evidence, and the security finding (soss_finding) for a security, access or data item; "
    f"or none found with what was tried ({NONE_FOUND_MIN_WORDS} words or more)"
)

HttpFn = Callable[[str, str, "dict[str, Any] | None", "str | None"], "tuple[int, Any]"]


def extract_refs(*texts: str) -> tuple[list[str], list[str]]:
    """Return (full UUIDs, short ids) named on explicit reference lines.

    First-seen order, de-duplicated. UUIDs are lower-cased, short ids upper-cased.
    """
    uuids: list[str] = []
    shorts: list[str] = []
    for text in texts:
        in_fence = False
        for line in (text or "").splitlines():
            if _FENCE.match(line):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            m = _REF_LINE.match(line)
            if not m:
                continue
            rest = m.group("rest")
            pos = 0
            while True:
                item = _ITEM.match(rest, pos)
                if not item:
                    break
                if item.group("uuid"):
                    uuids.append(item.group("uuid").lower())
                else:
                    shorts.append(item.group("short").upper())
                pos = item.end()
    return list(dict.fromkeys(uuids)), list(dict.fromkeys(shorts))


def _normalize(text: str) -> str:
    """Lower-case and collapse every whitespace run to one space."""
    return " ".join(str(text).lower().split())


def covered_lines(body: str) -> list[str]:
    """The normalised text of every ``- [x]`` line in the body's Requirements section(s).

    A section starts at a heading whose text starts with "Requirements" (any case, any
    level) and runs to the next heading of the same or a higher level; deeper headings stay
    inside it. Lines inside fenced code are skipped.
    """
    lines: list[str] = []
    section_level: int | None = None
    in_fence = False
    for line in (body or "").splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        heading = _HEADING.match(line)
        if heading:
            level = len(heading.group(1))
            if heading.group(2).strip().lower().startswith("requirements"):
                section_level = level
            elif section_level is not None and level <= section_level:
                section_level = None
            continue
        if section_level is None:
            continue
        item = _CHECKLIST.match(line)
        if item and item.group(1).lower() == "x":
            lines.append(_normalize(item.group(2)))
    return lines


def step_covered(step: Mapping[str, Any], lines: list[str]) -> bool:
    """True when a covered line contains the step's id or its title's first 30 characters."""
    step_id = _normalize(step.get("id") or "")
    prefix = _normalize(step.get("title") or "")[:_TITLE_PREFIX_CHARS].strip()
    return any((step_id and step_id in line) or (prefix and prefix in line) for line in lines)


def needs_review(task: Mapping[str, Any] | None) -> bool:
    """True for a task labelled kind:build or kind:fix (case and spaces ignored)."""
    tags = (task or {}).get("tags") or []
    return any(isinstance(t, str) and t.strip().lower() in REVIEW_KINDS for t in tags)


def _text_ok(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= TEXT_MAX_CHARS


def _item_problems(index: int, item: Any) -> list[str]:
    label = f"workaround_review.items[{index}]"
    if not isinstance(item, dict):
        return [f"{label} must be an object"]
    unknown = sorted(set(item) - ITEM_KEYS)
    if unknown:
        return [f"{label} has unknown field(s): {', '.join(unknown)}"]
    problems = [
        f"{label}.{key} must be text of 1-{TEXT_MAX_CHARS} characters"
        for key in ("way", "evidence")
        if not _text_ok(item.get(key))
    ]
    if item.get("verdict") not in VERDICTS:
        problems.append(f"{label}.verdict must be one of {', '.join(VERDICTS)}")
    area = item.get("area", "other")
    if area not in AREAS:
        problems.append(f"{label}.area must be one of {', '.join(AREAS)}")
    elif area in GUARDED_AREAS and not _text_ok(item.get("soss_finding")):
        problems.append(
            f"{label}.soss_finding is required for a {area} item: file it as a security "
            "finding first, then name the finding here"
        )
    return problems


def review_problems(review: Any) -> list[str]:
    """What is wrong with a review, each problem naming its field; empty when it is valid.

    The same checks, in the same order and words, as nebos-backend's ``review_problems``.
    """
    if not isinstance(review, dict):
        return ["workaround_review must be an object"]
    unknown = sorted(set(review) - {"items", "none_found_tried"})
    if unknown:
        return [f"workaround_review has unknown field(s): {', '.join(unknown)}"]
    items = review.get("items") or []
    if not isinstance(items, list):
        return ["workaround_review.items must be a list"]
    none_found = review.get("none_found_tried")
    if none_found is not None and not _text_ok(none_found):
        return [f"workaround_review.none_found_tried must be text of 1-{TEXT_MAX_CHARS} characters"]
    if not items:
        if none_found is None or len(none_found.split()) < NONE_FOUND_MIN_WORDS:
            return [
                "workaround_review needs items, or none_found_tried saying what was tried "
                f"({NONE_FOUND_MIN_WORDS} words or more)"
            ]
        return []
    if len(items) > MAX_ITEMS:
        return [f"workaround_review.items holds at most {MAX_ITEMS} items (got {len(items)})"]
    problems: list[str] = []
    for index, item in enumerate(items):
        problems.extend(_item_problems(index, item))
    return problems


def _review_section(body: str) -> tuple[bool, list[str], list[str]]:
    """(found, plain lines, first fenced block's lines) of the body's first review section.

    The section starts at a heading whose text starts with "Workaround review" (any case, any
    level) and runs to the next heading of the same or a higher level. Headings inside fenced
    code elsewhere in the body start nothing.
    """
    found = False
    level: int | None = None
    in_fence = False
    blocks = 0
    plain: list[str] = []
    fenced: list[str] = []
    for line in (body or "").splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
            if in_fence and level is not None:
                blocks += 1
            continue
        if in_fence:
            if level is not None and blocks == 1:
                fenced.append(line)
            continue
        heading = _HEADING.match(line)
        if heading:
            depth = len(heading.group(1))
            if level is not None and depth <= level:
                break
            text = heading.group(2).strip().strip("*_`").strip().lower()
            if level is None and text.startswith(_REVIEW_HEADING):
                level, found = depth, True
            continue
        if level is not None:
            plain.append(line)
    return found, plain, fenced


def _field_name(raw: str) -> str:
    name = re.sub(r"[\s-]+", "_", raw.strip().strip("*_`").strip().lower())
    return _FIELD_ALIASES.get(name, name)


def _field_value(name: str, raw: str) -> str:
    value = re.sub(r"^(?:\*\*|__)", "", raw.strip()).strip()
    if name in ("verdict", "area"):
        value = re.sub(r"[\s-]+", "_", value.strip("`*_. ").lower())
    return value


def _review_from_lines(lines: list[str]) -> dict[str, Any]:
    """Build the review object from the section's list items and ``key: value`` lines."""
    items: list[dict[str, Any]] = []
    none_found: str | None = None
    item: dict[str, Any] | None = None
    last: tuple[dict[str, Any], str] | None = None
    holder: dict[str, Any] = {}
    for line in lines:
        if not line.strip():
            continue
        bullet = _REVIEW_BULLET.match(line)
        new_item = bullet is not None and len(bullet.group("indent").expandtabs(4)) < 2
        rest = bullet.group("rest") if bullet else line.strip()
        field = _REVIEW_FIELD.match(rest)
        name = _field_name(field.group("key")) if field else ""
        if field and name == "none_found_tried":
            none_found = _field_value(name, field.group("value"))
            holder["none_found_tried"] = none_found
            item, last = None, (holder, "none_found_tried")
            continue
        if new_item:
            item = {}
            items.append(item)
            last = None
            if field:
                item[name] = _field_value(name, field.group("value"))
                last = (item, name)
            continue
        if field and (name in ITEM_KEYS or bullet is not None):
            if item is None:
                item = {}
                items.append(item)
            item[name] = _field_value(name, field.group("value"))
            last = (item, name)
            continue
        if last is not None and line[:1] in (" ", "\t"):
            target, key = last
            target[key] = f"{target[key]} {line.strip()}".strip()
            if target is holder:
                none_found = holder[key]
    review: dict[str, Any] = {}
    if items:
        review["items"] = items
    if none_found is not None:
        review["none_found_tried"] = none_found
    return review


def parse_workaround_review(body: str) -> tuple[dict[str, Any] | None, list[str], bool]:
    """(review, problems, section found) for the PR body. Valid when problems is empty."""
    found, plain, fenced = _review_section(body)
    if not found:
        return None, [f"Missing: {_MISSING_REVIEW}"], False
    raw = "\n".join(fenced).strip()
    if raw:
        try:
            review: Any = json.loads(raw)
        except ValueError as exc:
            return None, [f"the JSON block in the Workaround review section is not valid JSON ({exc})"], True
        if isinstance(review, dict) and set(review) == {"workaround_review"}:
            review = review["workaround_review"]
    else:
        review = _review_from_lines(plain)
    problems = review_problems(review)
    return (review if isinstance(review, dict) else None), problems, True


def _one_line(value: Any) -> str:
    return " ".join(str(value).split()).rstrip(" .;")


def render_review(review: Mapping[str, Any]) -> str:
    """The review as the task comment shows it, one line per item, at most 6000 characters."""
    lines = ["Workaround review (from the PR body):"]
    for item in review.get("items") or []:
        parts = [f"{key}: {_one_line(item[key])}" for key in ("way", "verdict", "evidence") if key in item]
        parts.append(f"area: {_one_line(item.get('area', 'other'))}")
        if item.get("soss_finding"):
            parts.append(f"soss_finding: {_one_line(item['soss_finding'])}")
        lines.append("- " + "; ".join(parts))
    if review.get("none_found_tried"):
        lines.append(f"- none found; tried: {_one_line(review['none_found_tried'])}")
    text = "\n".join(lines)
    if len(text) > REVIEW_COMMENT_MAX_CHARS:
        text = text[:REVIEW_COMMENT_MAX_CHARS] + " ..."
    return text


def missing_review_text(problems: list[str], found: bool) -> str:
    """Why a build or fix task did not reach done, and how to close it through the done gate."""
    what = (
        "the PR's Workaround review section breaks these rules: " + "; ".join(problems)
        if found
        else problems[0] if problems else f"Missing: {_MISSING_REVIEW}"
    )
    return (
        "It is a build or fix task, and it reaches done only with its workaround review, the "
        f"same rule as the done gate in update_task_status. {what[:1].upper()}{what[1:]}. To "
        "close it: send the review with update_task_status (its workaround_review argument), "
        f"or record it with record_governance_event (event_type {REVIEW_EVENT}, the task in "
        "its task_id argument, the review in metadata), then close the task again."
    )


def _iso_time(value: str) -> bool:
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def close_evidence(
    repo: str, pr_number: str, merge_sha: str = "", merged_at: str = "", opened_at: str = ""
) -> list[dict[str, str]]:
    """The done-evidence refs for this merge, or [] when repo or PR number is not well formed.

    Shapes are the tracker's MTCE-65 records: the merged PR (with ``as_of`` when the merge
    time parses as ISO-8601, and ``opened_at`` when the opened time does) and the merge commit (when the sha is 7-40 lower-case hex).
    """
    repo = (repo or "").strip()
    number = (pr_number or "").strip()
    if not _REPO_NAME.match(repo) or not _PR_NUMBER.match(number):
        return []
    pr: dict[str, str] = {"kind": "pull_request", "id": f"{repo}#{number}", "state": "merged"}
    when = (merged_at or "").strip()
    if when and _iso_time(when):
        pr["as_of"] = when
    opened = (opened_at or "").strip()
    if opened and _iso_time(opened):
        pr["opened_at"] = opened
    refs = [pr]
    sha = (merge_sha or "").strip().lower()
    if _SHA.match(sha):
        refs.append({"kind": "commit", "id": f"{repo}@{sha}"})
    return refs


def http_json(
    method: str, url: str, payload: dict[str, Any] | None = None, token: str | None = None
) -> tuple[int, Any]:
    """Minimal stdlib HTTP helper. Returns (status, parsed JSON or raw text); 0 on a network error."""
    if not url.lower().startswith("https://"):
        # The bearer token must never travel over plain HTTP or reach a file:/custom scheme.
        return 0, "refused: URL is not https"
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 - https base from env
            raw = resp.read().decode(errors="replace")
            try:
                return resp.status, json.loads(raw)
            except ValueError:
                return resp.status, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode(errors="replace")
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, raw
    except Exception as exc:  # network error, timeout
        return 0, str(exc)


def _ok(status: int) -> bool:
    return 200 <= status < 300


def _open_steps_detail(body: Any) -> dict[str, Any] | None:
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict) and detail.get("error") == DONE_GATE_ERROR:
        return detail
    return None


def _task_id_from(body: Any) -> str:
    """The task UUID in a GET /api/v1/tasks/<ref> answer (bare or under ``data``), or ''."""
    if not isinstance(body, dict):
        return ""
    task = body["data"] if isinstance(body.get("data"), dict) else body
    tid = str(task.get("id") or "").lower()
    return tid if re.fullmatch(_UUID, tid) else ""


def run(env: Mapping[str, str], http: HttpFn = http_json) -> int:
    key = (env.get("NEBOS_SERVICE_KEY") or "").strip()
    base = (env.get("NEBOS_API_BASE") or "").strip().rstrip("/")
    pr_number = env.get("PR_NUMBER", "")
    pr_title = env.get("PR_TITLE", "")
    pr_body = env.get("PR_BODY", "") or ""
    pr_url = env.get("PR_URL", "")
    repo = env.get("REPO", "")

    ids, shorts = extract_refs(pr_title, pr_body)
    refs = ids + shorts
    if not refs:
        print(
            f"No task reference on a Task:/Tasks:/Closes:/Refs: line in PR #{pr_number}; "
            "nothing to close."
        )
        return 0
    print(
        f"Acting on {len(refs)} task reference(s) from explicit lines in PR #{pr_number}: "
        + ", ".join(refs)
    )

    if not key:
        print(
            "::error::NEBOS_SERVICE_KEY is not set, so close-on-merge cannot close "
            f"tasks {refs}. Add the repo secret, then re-run this job."
        )
        return 1
    if not base:
        print("::error::NEBOS_API_BASE is not set, so close-on-merge cannot reach the tracker.")
        return 1

    status, body = http("POST", f"{base}/auth/service-token", {"key": key}, None)
    if status in (401, 403):
        print(
            f"::error::Service-token exchange failed (HTTP {status}): the service key is "
            f"invalid, expired or revoked. Tasks {refs} were NOT auto-closed."
        )
        return 1
    if not _ok(status):
        print(f"::error::Service-token exchange failed (HTTP {status}): {str(body)[:200]}")
        return 1
    data = body.get("data", body) if isinstance(body, dict) else {}
    bearer = str(data.get("access_token", "")) if isinstance(data, dict) else ""
    if not bearer:
        print("::error::No access_token in the service-token response.")
        return 1

    pr_label = f"PR #{pr_number} ([{pr_title}]({pr_url})) in {repo}"
    failed = False

    # Short ids: the tracker resolves PREFIX-N to the task UUID under the caller's scope.
    for sid in shorts:
        s_status, s_body = http("GET", f"{base}/api/v1/tasks/{sid}", None, bearer)
        if s_status == 404:
            print(f"::warning::Task {sid} not found (HTTP 404); skipped (unknown short id or wrong tenant).")
            continue
        tid = _task_id_from(s_body) if _ok(s_status) else ""
        if not tid:
            print(f"::warning::Could not resolve task {sid} (HTTP {s_status}): {str(s_body)[:200]}")
            failed = True
            continue
        print(f"  {sid} resolves to task {tid}.")
        if tid not in ids:
            ids.append(tid)

    def comment(tid: str, text: str) -> None:
        if len(text) > COMMENT_MAX_CHARS:
            text = text[:COMMENT_MAX_CHARS] + " ..."
        c_status, c_body = http("POST", f"{base}/api/v1/tasks/{tid}/comments", {"body": text}, bearer)
        if _ok(c_status):
            print(f"  Comment posted on task {tid}.")
        else:
            print(f"  ::notice::Comment on task {tid} failed (HTTP {c_status}): {str(c_body)[:100]}")

    def read_task(tid: str) -> tuple[int, tuple[str | None, str | None, bool] | None]:
        """(HTTP status, (task status, live check text or None, needs a review) or None)."""
        r_status, r_body = http("GET", f"{base}/api/v1/tasks/{tid}", None, bearer)
        if not _ok(r_status) or not isinstance(r_body, dict):
            print(f"  Reading task {tid} failed (HTTP {r_status}).")
            return r_status, None
        task = r_body["data"] if isinstance(r_body.get("data"), dict) else r_body
        m = _VERIFICATION.search(str(task.get("plain_summary") or ""))
        check = m.group(1).strip() if m else ""
        live = check if _LIVE_CHECK.search(check) else None
        return r_status, (task.get("status"), live, needs_review(task))

    covered = covered_lines(pr_body)
    review, review_issues, review_found = parse_workaround_review(pr_body)
    review_ok = review is not None and not review_issues
    if review_ok:
        print("The PR body carries a valid workaround review.")
    elif review_found:
        print("The PR body's workaround review breaks the rules: " + "; ".join(review_issues))
    else:
        print("The PR body has no workaround review section.")
    evidence = close_evidence(
        repo, pr_number, env.get("MERGE_SHA", ""), env.get("MERGED_AT", ""), env.get("PR_CREATED_AT", "")
    )
    if evidence:
        print("Close evidence for each move to done: " + ", ".join(r["id"] for r in evidence))
    else:
        print(f"::warning::No well-formed close evidence from REPO={repo!r} PR_NUMBER={pr_number!r}.")

    def read_steps(tid: str) -> tuple[int, list[Any] | None]:
        """(HTTP status, the task's steps or None when they cannot be read)."""
        l_status, l_body = http("GET", f"{base}/api/v1/tasks/{tid}/checklist", None, bearer)
        items = l_body.get("items") if _ok(l_status) and isinstance(l_body, dict) else None
        return l_status, items if isinstance(items, list) else None

    def tick_covered(tid: str) -> tuple[list[str], bool]:
        """Tick the task's open steps the PR marks [x]. Returns (ticked step lines, ok)."""
        if not covered:
            return [], True
        l_status, items = read_steps(tid)
        if l_status == 404:
            return [], True  # unknown task: the transition below reports it
        if items is None:
            print(f"::warning::Could not read the steps of task {tid} (HTTP {l_status}); none ticked.")
            return [], False
        ticked: list[str] = []
        ok = True
        for step in items:
            if not isinstance(step, dict) or step.get("is_checked") or not step_covered(step, covered):
                continue
            sid = str(step.get("id") or "")
            p_status, p_body = http(
                "PATCH", f"{base}/api/v1/tasks/{tid}/checklist/{sid}", {"is_checked": True}, bearer
            )
            if _ok(p_status):
                print(f"  Ticked step {sid} of task {tid}: the PR marks it [x] under Requirements.")
                ticked.append(f"- {step.get('title') or '(untitled)'} ({sid})")
            else:
                print(
                    f"::warning::Could not tick step {sid} of task {tid} "
                    f"(HTTP {p_status}): {str(p_body)[:200]}"
                )
                ok = False
        return ticked, ok

    def move_to_in_review(tid: str) -> bool | None:
        """True when moved, None when the task is unknown (404), False when the move failed."""
        t_status, t_body = http(
            "POST", f"{base}/api/v1/tasks/{tid}/transition", {"to_status": "in_review"}, bearer
        )
        print(f"  HTTP {t_status}: {str(t_body)[:200]}")
        if t_status == 404:
            print(f"::warning::Task {tid} not found (HTTP 404); skipped.")
            return None
        if not _ok(t_status):
            print(f"::warning::Failed to move task {tid} to in_review (HTTP {t_status}).")
            return False
        return True

    review_note = "\n\n" + render_review(review) if review_ok and review is not None else ""

    for tid in ids:
        r_status, read = read_task(tid)
        if r_status == 404:
            print(f"::warning::Task {tid} not found (HTTP 404); skipped (unknown id or wrong tenant).")
            continue
        ticked: list[str] = []
        if read is None or read[0] != "done":
            ticked, tick_ok = tick_covered(tid)
            failed = failed or not tick_ok
        note = (
            "\n\nTicked by this merge (the PR marks them [x] under Requirements):\n" + "\n".join(ticked)
            if ticked
            else ""
        )
        if read is None:
            if not review_ok:
                # Fail closed (AIEP-378): an unread task may be a build or fix task, so it is
                # not closed without a review, and it is not moved anywhere else either.
                print(
                    f"::warning::Could not read task {tid}, so close-on-merge cannot tell whether "
                    "it needs its workaround review, and the PR carries none; the task was left "
                    "as it is."
                )
                failed = True
                continue
            print(
                f"::warning::Could not read task {tid}; closing it without the live-check rule "
                "(the PR carries a valid workaround review)."
            )
        current, check, reviewed_kind = read if read is not None else (None, None, True)
        gated = reviewed_kind and current != "done"
        if read is not None and check:
            if current == "done":
                print(f"  Task {tid} is already done; not reopened.")
                continue
            if current != "in_review":
                print(f"Moving task {tid} to in_review (verification needs a live check).")
                moved_ok = move_to_in_review(tid)
                if moved_ok is None:
                    continue
                if not moved_ok:
                    failed = True
                    continue
            moved = "stays in" if current == "in_review" else "moves to"
            shown = check if len(check or "") <= 1500 else (check or "")[:1500] + " ..."
            extra = ""
            if gated:
                extra = (
                    review_note
                    + "\n\nWhen the check passes, send this review with update_task_status "
                    "(its workaround_review argument) as you close the task."
                    if review_ok
                    else "\n\n" + missing_review_text(review_issues, review_found)
                )
            comment(
                tid,
                f"Merged via {pr_label}. Its verification needs a check on the running service, "
                f"so the task {moved} in_review, not done. Move it to done once this check "
                f"passes:\n\n{shown}{extra}{note}",
            )
            continue

        if gated and not review_ok:
            s_status, all_steps = read_steps(tid)
            if all_steps is None:
                print(
                    f"::warning::Could not read the steps of task {tid} (HTTP {s_status}), so "
                    "close-on-merge cannot tell whether it is finished; the task was left as it is."
                )
                failed = True
                continue
            open_steps = [s for s in all_steps if isinstance(s, dict) and not s.get("is_checked")]
            if open_steps:
                # Partly built: in_review would say the whole task is built and waits for a check.
                print(
                    f"::notice::Task {tid} left as it is: {len(open_steps)} of {len(all_steps)} "
                    "checklist steps still open, and the PR carries no valid workaround review."
                )
                # The review comes before the lists, so a comment cut at the limit still names it.
                listed = "\n".join(
                    f"- {s.get('title', '(untitled)')} ({s.get('id', '?')})" for s in open_steps
                )
                comment(
                    tid,
                    f"Merged via {pr_label}. {len(open_steps)} of {len(all_steps)} checklist steps "
                    "are still open, so its status was left as it is. "
                    f"{missing_review_text(review_issues, review_found)}\n\nOpen steps:\n{listed}{note}",
                )
                continue
            print(
                f"::notice::Task {tid} is a build or fix task and the PR carries no valid "
                "workaround review; it goes to in_review, not done."
            )
            if current != "in_review":
                print(f"Moving task {tid} to in_review (workaround review missing).")
                moved_ok = move_to_in_review(tid)
                if moved_ok is None:
                    continue
                if not moved_ok:
                    failed = True
                    continue
            moved = "stays in" if current == "in_review" else "moves to"
            comment(
                tid,
                f"Merged via {pr_label}, so the task {moved} in_review, not done. "
                f"{missing_review_text(review_issues, review_found)}{note}",
            )
            continue

        task_review = review_note if gated else ""
        print(f"Moving task {tid} to done.")
        done: dict[str, Any] = {"to_status": "done"}
        if evidence:
            done["evidence"] = evidence
        t_status, t_body = http("POST", f"{base}/api/v1/tasks/{tid}/transition", done, bearer)
        print(f"  HTTP {t_status}: {str(t_body)[:200]}")
        if t_status == 409:
            print(f"  Task {tid} is already done; idempotent, skipped.")
            continue
        if t_status == 404:
            print(f"::warning::Task {tid} not found (HTTP 404); skipped (unknown id or wrong tenant).")
            continue
        if t_status == 422:
            detail = _open_steps_detail(t_body)
            if detail is not None:
                steps = detail.get("open_steps") or []
                count = detail.get("open_count", len(steps))
                total = detail.get("steps_total", "?")
                print(
                    f"::notice::Task {tid} left open: {count} of {total} checklist steps still open."
                )
                lines = [
                    f"Merged via {pr_label}, but {count} of {total} checklist steps are still "
                    "open, so the task stays open. Open steps:"
                ]
                lines += [
                    f"- {s.get('title', '(untitled)')} ({s.get('id', '?')})"
                    for s in steps
                    if isinstance(s, dict)
                ]
                comment(tid, "\n".join(lines) + task_review + note)
                continue
        if not _ok(t_status):
            print(f"::warning::Failed to move task {tid} to done (HTTP {t_status}).")
            failed = True
            continue
        print(f"  Task {tid} moved to done.")
        comment(tid, f"Closed by {pr_label}.{task_review}{note}")

    if failed:
        print("::error::One or more tasks failed to resolve, tick or transition; see the warnings above.")
        return 1
    print("Done.")
    return 0


def main() -> int:
    return run(os.environ)


if __name__ == "__main__":
    sys.exit(main())
