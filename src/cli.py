#!/usr/bin/env python3
import argparse
import difflib
from html.parser import HTMLParser
import json
import re
import textwrap
import sys
from pathlib import Path
from urllib.parse import quote

import httpx

CG_BASE_URL = "https://code.golf"
DEFAULT_LANG = "python"
DEFAULT_SCORE_LIMIT = 20
DEFAULT_SCORING = "bytes"
DEFAULT_TRUNCATE_CHARS = 2000
DEFAULT_TRUNCATE_LINES = 20
DIFF_TRUNCATE_CHARS = 2000
DIFF_TRUNCATE_LINES = 20

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
RED = "\033[31m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
BLUE = "\033[34m"
MAGENTA = "\033[35m"
CYAN = "\033[36m"

BYTES_SOLUTION_SIZE_RE = re.compile(r"is ([\d,]+) bytes, ([\d,]+) chars\.")
CHARS_SOLUTION_SIZE_RE = re.compile(r"is ([\d,]+) chars, ([\d,]+) bytes\.")


def submit_solution(code: str, hole: str, lang: str) -> dict:
    with httpx.Client(base_url=CG_BASE_URL, timeout=30) as client:
        response = client.post(
            "/solution",
            json={"code": code, "hole": hole, "lang": lang},
        )

    if response.status_code != 200:
        raise RuntimeError(
            f"submission failed with HTTP {response.status_code}: {response.text}"
        )

    return response.json()


def fetch_scores(hole: str, lang: str) -> list[dict]:
    path = f"/scores/{quote(hole, safe='')}/{quote(lang, safe='')}/all"
    with httpx.Client(base_url=CG_BASE_URL, timeout=30) as client:
        response = client.get(path)

    if response.status_code != 200:
        raise RuntimeError(
            f"scores request failed with HTTP {response.status_code}: {response.text}"
        )

    data = response.json()
    if not isinstance(data, list):
        raise RuntimeError(f"scores request returned unexpected JSON: {stringify(data)}")
    return data


def fetch_hole(hole: str) -> dict[str, str]:
    path = f"/{quote(hole, safe='')}"
    with httpx.Client(base_url=CG_BASE_URL, timeout=30) as client:
        response = client.get(path)

    if response.status_code != 200:
        raise RuntimeError(
            f"hole request failed with HTTP {response.status_code}: {response.text}"
        )

    parser = HoleDescriptionParser()
    parser.feed(response.text)
    description = parser.description()
    if not description:
        raise RuntimeError(f"hole page did not include a description for {hole}")

    return {
        "title": parser.title or hole,
        "description": description,
    }


def fetch_score_runtimes(hole: str, lang: str, scoring: str) -> dict[tuple, str]:
    runtimes = {}
    scoring_modes = ("bytes", "chars") if scoring == "all" else (scoring,)
    with httpx.Client(base_url=CG_BASE_URL, timeout=30) as client:
        for scoring_mode in scoring_modes:
            path = (
                f"/rankings/holes/{quote(hole, safe='')}/"
                f"{quote(lang, safe='')}/{quote(scoring_mode, safe='')}"
            )
            response = client.get(path)
            if response.status_code != 200:
                raise RuntimeError(
                    "runtimes request failed with HTTP "
                    f"{response.status_code}: {response.text}"
                )

            parser = RankingsRuntimeParser(scoring_mode)
            parser.feed(response.text)
            runtimes.update(parser.runtimes)
    return runtimes


def submit_command(args: argparse.Namespace) -> int:
    code = args.solution.read_text(encoding="utf-8")
    hole = args.hole or args.solution.stem

    data = submit_solution(code, hole, args.lang)
    print(format_submission_response(data))
    return 0


def hole_command(args: argparse.Namespace) -> int:
    data = fetch_hole(args.hole)
    print(format_hole_response(data))
    return 0


def scores_command(args: argparse.Namespace) -> int:
    data = fetch_scores(args.hole, args.lang)
    runtimes = fetch_score_runtimes(args.hole, args.lang, args.scoring)
    print(
        format_scores_response(
            data,
            args.hole,
            args.lang,
            limit=args.limit,
            runtimes=runtimes,
            scoring=args.scoring,
        )
    )
    return 0


def get_field(data: dict, *names: str):
    for name in names:
        if name in data:
            return data[name]
    lower_names = {name.lower() for name in names}
    for key, value in data.items():
        if key.lower() in lower_names:
            return value
    return None


class RankingsRuntimeParser(HTMLParser):
    def __init__(self, scoring: str):
        super().__init__(convert_charrefs=True)
        self.scoring = scoring
        self.runtimes = {}
        self.in_tbody = False
        self.current_row = None
        self.td_index = 0
        self.capturing_runtime = False
        self.runtime_parts = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_dict = dict(attrs)
        if tag == "tbody":
            self.in_tbody = True
            return
        if not self.in_tbody:
            return
        if tag == "tr":
            self.record_row()
            self.current_row = {"scoring": self.scoring}
            self.td_index = 0
            return
        if self.current_row is None:
            return
        if tag == "td":
            self.td_index += 1
            return
        if tag == "a":
            self.capture_golfer(attrs_dict)
            self.capture_solution_size(attrs_dict)
            return
        if tag == "time" and self.td_index == 5:
            self.capturing_runtime = True
            self.runtime_parts = []
            return
        if tag == "time" and self.td_index == 6:
            self.current_row["submitted"] = normalize_submitted(
                attrs_dict.get("datetime")
            )

    def handle_data(self, data: str) -> None:
        if self.capturing_runtime:
            self.runtime_parts.append(data.strip())

    def handle_endtag(self, tag: str) -> None:
        if tag == "tbody":
            self.record_row()
            self.in_tbody = False
            self.current_row = None
            return
        if self.current_row is None:
            return
        if tag == "time" and self.capturing_runtime:
            self.current_row["runtime"] = "".join(self.runtime_parts)
            self.capturing_runtime = False
            return
        if tag == "tr":
            self.record_row()
            self.current_row = None

    def capture_golfer(self, attrs: dict[str, str | None]) -> None:
        href = attrs.get("href") or ""
        if not href.startswith("/golfers/"):
            return
        golfer_path = href.removeprefix("/golfers/")
        if "/" in golfer_path:
            return
        self.current_row["login"] = attrs.get("title") or golfer_path

    def capture_solution_size(self, attrs: dict[str, str | None]) -> None:
        tooltip = attrs.get("data-tooltip") or ""
        if self.scoring == "bytes":
            match = BYTES_SOLUTION_SIZE_RE.search(tooltip)
            if not match:
                return
            self.current_row["bytes"] = int(match.group(1).replace(",", ""))
            self.current_row["chars"] = int(match.group(2).replace(",", ""))
            return

        match = CHARS_SOLUTION_SIZE_RE.search(tooltip)
        if match:
            self.current_row["chars"] = int(match.group(1).replace(",", ""))
            self.current_row["bytes"] = int(match.group(2).replace(",", ""))

    def record_row(self) -> None:
        row = self.current_row or {}
        required_fields = ("scoring", "login", "bytes", "chars", "runtime")
        if any(field not in row for field in required_fields):
            return

        submitted = row.get("submitted")
        full_key = (
            row["scoring"],
            row["login"],
            row["bytes"],
            row["chars"],
            submitted,
        )
        fallback_key = (
            row["scoring"],
            row["login"],
            row["bytes"],
            row["chars"],
            None,
        )
        agnostic_full_key = (
            None,
            row["login"],
            row["bytes"],
            row["chars"],
            submitted,
        )
        agnostic_fallback_key = (
            None,
            row["login"],
            row["bytes"],
            row["chars"],
            None,
        )
        self.runtimes[full_key] = row["runtime"]
        self.runtimes.setdefault(fallback_key, row["runtime"])
        self.runtimes.setdefault(agnostic_full_key, row["runtime"])
        self.runtimes.setdefault(agnostic_fallback_key, row["runtime"])


class HoleDescriptionParser(HTMLParser):
    SKIP_TAGS = {"button", "script", "span", "style", "svg", "summary"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.in_title = False
        self.in_details = False
        self.skip_depth = 0
        self.parts = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_dict = dict(attrs)
        if tag == "title":
            self.in_title = True
            return
        if tag == "details" and attrs_dict.get("id") == "details":
            self.in_details = True
            return
        if not self.in_details:
            return
        if tag in self.SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if tag in {"p", "div", "pre"}:
            self.add_break()
            return
        if tag == "br":
            self.parts.append("\n")
            return
        if tag == "li":
            self.add_break()
            self.parts.append("- ")

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title += data.strip()
            return
        if not self.in_details or self.skip_depth:
            return
        text = " ".join(data.split())
        if text:
            self.add_text(text)

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False
            return
        if tag == "details":
            self.in_details = False
            return
        if not self.in_details:
            return
        if tag in self.SKIP_TAGS and self.skip_depth:
            self.skip_depth -= 1
            return
        if self.skip_depth:
            return
        if tag in {"p", "div", "pre", "li"}:
            self.add_break()

    def add_text(self, text: str) -> None:
        if (
            self.parts
            and self.parts[-1] not in {"\n", "\n\n", "- "}
            and not text.startswith((".", ",", ":", ";", "!", "?"))
        ):
            self.parts.append(" ")
        self.parts.append(text)

    def add_break(self) -> None:
        while self.parts and self.parts[-1] == " ":
            self.parts.pop()
        if not self.parts or self.parts[-1] == "\n\n":
            return
        self.parts.append("\n\n")

    def description(self) -> str:
        text = "".join(self.parts).strip()
        while "\n\n\n" in text:
            text = text.replace("\n\n\n", "\n\n")
        return text


def stringify(value) -> str:
    if value is None:
        return "(not provided)"
    if isinstance(value, str):
        return value if value else "(empty)"
    return json.dumps(value, indent=2, sort_keys=True)


def color(text: str, *styles: str) -> str:
    return f"{''.join(styles)}{text}{RESET}"


def truncate_text(
    text: str,
    *,
    max_chars: int = DEFAULT_TRUNCATE_CHARS,
    max_lines: int = DEFAULT_TRUNCATE_LINES,
) -> str:
    lines = text.splitlines()
    truncated_by_lines = len(lines) > max_lines
    if truncated_by_lines:
        text = "\n".join(lines[:max_lines])

    truncated_by_chars = len(text) > max_chars
    if truncated_by_chars:
        text = text[:max_chars].rstrip()

    if truncated_by_lines or truncated_by_chars:
        omitted = []
        if truncated_by_lines:
            omitted.append(f"{len(lines) - max_lines} lines")
        if truncated_by_chars:
            omitted.append("additional characters")
        text = f"{text}\n... truncated ({', '.join(omitted)} omitted)"

    return text


def indent(text: str) -> str:
    return "\n".join(f"  {line}" if line else "  " for line in text.splitlines())


def color_diff(text: str) -> str:
    colored_lines = []
    for line in text.splitlines():
        if line.startswith("---") or line.startswith("+++"):
            colored_lines.append(color(line, BOLD, BLUE))
        elif line.startswith("@@"):
            colored_lines.append(color(line, MAGENTA))
        elif line.startswith("+"):
            colored_lines.append(color(line, GREEN))
        elif line.startswith("-"):
            colored_lines.append(color(line, RED))
        elif line.startswith("... truncated"):
            colored_lines.append(color(line, YELLOW))
        elif line.startswith("("):
            colored_lines.append(color(line, DIM))
        else:
            colored_lines.append(line)
    return "\n".join(colored_lines)


def format_block(
    label: str,
    value,
    *,
    max_chars: int,
    max_lines: int,
    diff: bool = False,
) -> str:
    text = truncate_text(stringify(value), max_chars=max_chars, max_lines=max_lines)
    if diff:
        text = color_diff(text)
    elif text.startswith("("):
        text = color(text, DIM)
    return f"{color(label, BOLD, CYAN)}\n{indent(text)}"


def format_pass(value) -> tuple[str, str]:
    if value is True:
        return "PASS", GREEN
    if value is False:
        return "FAIL", RED
    return stringify(value), YELLOW


def format_time(time_ns) -> str:
    if not isinstance(time_ns, (int, float)):
        return ""
    if time_ns >= 1_000_000_000:
        return f"{time_ns / 1_000_000_000:.2f}s"
    if time_ns >= 1_000_000:
        return f"{time_ns / 1_000_000:.2f}ms"
    if time_ns >= 1_000:
        return f"{time_ns / 1_000:.2f}us"
    return f"{time_ns}ns"


def format_submission_response(data: dict) -> str:
    runs = data.get("runs")
    if not isinstance(runs, list):
        runs = []

    if runs:
        passing = all(run.get("pass") is True for run in runs if isinstance(run, dict))
        status_text, status_color = format_pass(passing)
    else:
        status_text, status_color = "(not provided)", YELLOW

    parts = [
        f"Submission {color(status_text, BOLD, status_color)}",
    ]

    for index, run in enumerate(runs, start=1):
        if not isinstance(run, dict):
            parts.append(
                "\n".join([
                    color(f"Run {index}", BOLD, CYAN),
                    indent(truncate_text(stringify(run))),
                ])
            )
            continue

        run_status, run_status_color = format_pass(run.get("pass"))
        exit_code = run.get("exit_code")
        exit_color = GREEN if exit_code == 0 else RED
        meta = [f"{color('exit', DIM)} {color(stringify(exit_code), exit_color)}"]
        time_text = format_time(run.get("time_ns"))
        if time_text:
            meta.append(color(time_text, DIM))
        if run.get("timeout"):
            meta.append(color("timeout", RED))

        run_parts = [
            f"{color(f'Run {index}', BOLD, CYAN)} {color(run_status, BOLD, run_status_color)} {' | '.join(meta)}",
            format_block(
                "STDOUT",
                run.get("stdout"),
                max_chars=DEFAULT_TRUNCATE_CHARS,
                max_lines=DEFAULT_TRUNCATE_LINES,
            ),
            format_block(
                "STDERR",
                run.get("stderr"),
                max_chars=DEFAULT_TRUNCATE_CHARS,
                max_lines=DEFAULT_TRUNCATE_LINES,
            ),
            format_block(
                "Solution diff",
                make_solution_diff(run.get("answer"), run.get("stdout")),
                max_chars=DIFF_TRUNCATE_CHARS,
                max_lines=DIFF_TRUNCATE_LINES,
                diff=True,
            ),
        ]
        parts.append("\n".join(run_parts))

    return "\n\n".join(parts)


def format_hole_response(data: dict[str, str]) -> str:
    title = data.get("title") or "Hole"
    description = wrap_paragraphs(data.get("description") or "")
    return f"{color(title, BOLD)}\n\n{description}"


def wrap_paragraphs(text: str, width: int = 88) -> str:
    paragraphs = text.split("\n\n")
    wrapped = []
    for paragraph in paragraphs:
        if paragraph.startswith("- "):
            wrapped.append(
                textwrap.fill(
                    paragraph,
                    width=width,
                    subsequent_indent="  ",
                    break_long_words=False,
                    break_on_hyphens=False,
                )
            )
            continue
        wrapped.append(
            textwrap.fill(
                paragraph,
                width=width,
                break_long_words=False,
                break_on_hyphens=False,
            )
        )
    return "\n\n".join(wrapped)


def format_scores_response(
    data: list[dict],
    hole: str,
    lang: str,
    *,
    limit: int = DEFAULT_SCORE_LIMIT,
    runtimes: dict[tuple, str] | None = None,
    scoring: str = DEFAULT_SCORING,
) -> str:
    scores = [score for score in data if score_matches_scoring(score, scoring)]
    if not scores:
        return f"No scores found for {hole} in {lang}."

    rows = []
    total_rows = len(scores)
    runtimes = runtimes or {}
    for score in sorted(scores, key=score_sort_key)[:limit]:
        if not isinstance(score, dict):
            rows.append(
                {
                    "scoring": "?",
                    "login": stringify(score),
                    "bytes": "",
                    "chars": "",
                    "runtime": "",
                    "submitted": "",
                }
            )
            continue

        rows.append(
            {
                "scoring": stringify(score.get("scoring")),
                "login": stringify(score.get("login")),
                "bytes": stringify(score.get("bytes")),
                "chars": stringify(score.get("chars")),
                "runtime": score_runtime(score, runtimes),
                "submitted": format_submitted(score.get("submitted")),
            }
        )

    columns = [
        ("login", "Golfer", False),
        ("bytes", "Bytes", True),
        ("chars", "Chars", True),
        ("runtime", "Time", True),
        ("submitted", "Submitted", False),
    ]
    if scoring == "all":
        columns.insert(0, ("scoring", "Scoring", False))
    widths = {
        key: max(len(label), *(len(row[key]) for row in rows))
        for key, label, _right_aligned in columns
    }

    header = "  ".join(label.ljust(widths[key]) for key, label, _ in columns)
    separator = "  ".join("-" * widths[key] for key, _label, _ in columns)
    count_text = f"top {len(rows)} of {total_rows} rows"
    if len(rows) == total_rows:
        count_text = f"{total_rows} rows"
    lines = [
        (
            f"{scoring.title()} scores for {color(hole, BOLD)} "
            f"in {color(lang, BOLD)} ({count_text})"
        ),
        color(header, BOLD, CYAN),
        color(separator, DIM),
    ]

    for row in rows:
        cells = []
        for key, _label, right_aligned in columns:
            value = row[key]
            if right_aligned:
                cells.append(value.rjust(widths[key]))
            else:
                cells.append(value.ljust(widths[key]))
        lines.append("  ".join(cells))

    return "\n".join(lines)


def score_matches_scoring(score, scoring: str) -> bool:
    if scoring == "all":
        return True
    return isinstance(score, dict) and score.get("scoring") == scoring


def score_sort_key(score) -> tuple[float, str, str]:
    if not isinstance(score, dict):
        return (float("inf"), "", stringify(score))
    return (
        numeric_score_value(score.get("bytes")),
        submitted_sort_value(score.get("submitted")),
        stringify(score.get("login")),
    )


def score_runtime(score: dict, runtimes: dict[tuple, str]) -> str:
    full_key = runtime_lookup_key(score, include_submitted=True)
    fallback_key = runtime_lookup_key(score, include_submitted=False)
    agnostic_full_key = runtime_lookup_key(
        score,
        include_submitted=True,
        include_scoring=False,
    )
    agnostic_fallback_key = runtime_lookup_key(
        score,
        include_submitted=False,
        include_scoring=False,
    )
    return (
        runtimes.get(full_key)
        or runtimes.get(fallback_key)
        or runtimes.get(agnostic_full_key)
        or runtimes.get(agnostic_fallback_key)
        or "(not provided)"
    )


def runtime_lookup_key(
    score: dict,
    *,
    include_submitted: bool,
    include_scoring: bool = True,
) -> tuple:
    key = (
        stringify(score.get("scoring")) if include_scoring else None,
        stringify(score.get("login")),
        score.get("bytes"),
        score.get("chars"),
    )
    if include_submitted:
        return (*key, normalize_submitted(score.get("submitted")))
    return (*key, None)


def numeric_score_value(value) -> float:
    if isinstance(value, bool):
        return float("inf")
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            pass
    return float("inf")


def submitted_sort_value(value) -> str:
    if isinstance(value, str) and value:
        return value
    return "9999-12-31T23:59:59"


def normalize_submitted(value) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return value.removesuffix("Z")


def format_submitted(value) -> str:
    if not isinstance(value, str) or not value:
        return stringify(value)
    date, separator, time = value.partition("T")
    if not separator:
        return value
    seconds = time.split(".", 1)[0]
    return f"{date} {seconds}"


def positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def make_solution_diff(answer, stdout) -> str:
    if answer is None:
        return "(not provided)"
    if stdout is None:
        return "(stdout not provided)"
    if answer == stdout:
        return "(no diff)"

    expected = stringify(answer).splitlines()
    actual = stringify(stdout).splitlines()
    diff = difflib.unified_diff(
        expected,
        actual,
        fromfile="expected",
        tofile="stdout",
        lineterm="",
    )
    return "\n".join(diff)


def main():
    parser = argparse.ArgumentParser(
        prog="cg",
        description="code.golf CLI",
    )
    subparsers = parser.add_subparsers(dest='command', required=True)

    submit_parser = subparsers.add_parser(
        "submit",
        help="Submit a solution",
        add_help=False,
    )
    submit_parser.add_argument(
        "--help",
        action="help",
        help="show this help message and exit",
    )
    submit_parser.add_argument(
        "solution",
        type=Path,
        help="path to the source file to submit; defaults hole ID to the file stem",
    )
    submit_parser.add_argument(
        "-h",
        dest="hole",
        help="hole ID (e.g. 'fizz-buzz')",
    )
    submit_parser.add_argument(
        "-l",
        "--lang",
        default=DEFAULT_LANG,
        help=f"language ID (default: {DEFAULT_LANG})",
    )
    submit_parser.set_defaults(func=submit_command)

    hole_parser = subparsers.add_parser(
        "hole",
        help="Show a hole description",
    )
    hole_parser.add_argument(
        "hole",
        help="hole ID (e.g. 'fizz-buzz')",
    )
    hole_parser.set_defaults(func=hole_command)

    scores_parser = subparsers.add_parser(
        "scores",
        help="Show scores for a hole/language combination",
    )
    scores_parser.add_argument(
        "hole",
        help="hole ID (e.g. 'fizz-buzz')",
    )
    scores_parser.add_argument(
        "lang",
        help="language ID (e.g. 'python')",
    )
    scores_parser.add_argument(
        "--limit",
        type=positive_int,
        default=DEFAULT_SCORE_LIMIT,
        help=f"maximum rows to show (default: {DEFAULT_SCORE_LIMIT})",
    )
    scores_parser.add_argument(
        "--scoring",
        choices=("bytes", "chars", "all"),
        default=DEFAULT_SCORING,
        help=f"leaderboard scoring mode (default: {DEFAULT_SCORING})",
    )
    scores_parser.set_defaults(func=scores_command)

    args = parser.parse_args()
    try:
        return args.func(args)
    except (OSError, httpx.HTTPError, RuntimeError) as exc:
        print(f"cg: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
