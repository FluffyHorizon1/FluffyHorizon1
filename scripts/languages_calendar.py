#!/usr/bin/env python3
"""Render a contributions calendar whose cells are stacked by language.

Each day of the last year is one cell. A day with commits is split into
horizontal bands, one per language touched that day, sized by changed
lines (additions + deletions) and coloured with GitHub Linguist colours.
Days with contributions but no detectable code (issues, PRs, reviews,
docs/config-only commits) are neutral grey. Cell opacity follows GitHub's
contribution level for the day.

Only aggregate data is written to the SVG: dates, contribution counts,
language names and percentages. Repository names and file paths are never
written out, so private repositories cannot leak through the image. Error
messages end up in the public Actions log, so they name public repositories
only.

Env: GH_TOKEN (required), GH_USER (default FluffyHorizon1),
     OUT (default github-languages-calendar.svg),
     CACHE (default .cache/languages-calendar.json), TZ_NAME (Europe/London)
"""
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import yaml

TOKEN = os.environ.get("GH_TOKEN", "")
USER = os.environ.get("GH_USER", "FluffyHorizon1")
OUT = os.environ.get("OUT", "github-languages-calendar.svg")
CACHE = os.environ.get("CACHE", ".cache/languages-calendar.json")
TZ = ZoneInfo(os.environ.get("TZ_NAME", "Europe/London"))
LINGUIST = "https://raw.githubusercontent.com/github-linguist/linguist/main/lib/linguist/languages.yml"
API = "https://api.github.com"

# Extensions Linguist maps to several languages: pick the common one.
PREFER = {
    ".h": "C", ".m": "Objective-C", ".pl": "Perl", ".pro": "QMake", ".sql": "SQL",
    ".ts": "TypeScript", ".rs": "Rust", ".md": "Markdown", ".cs": "C#",
    ".fs": "F#", ".v": "Verilog", ".r": "R", ".inc": "PHP", ".cls": "Apex",
    ".mod": "Go Module", ".yml": "YAML", ".yaml": "YAML", ".json": "JSON",
    ".toml": "TOML", ".xml": "XML", ".html": "HTML", ".css": "CSS", ".sh": "Shell",
    ".cmake": "CMake", ".kt": "Kotlin", ".gradle": "Gradle", ".tsx": "TSX",
    ".jsx": "JavaScript", ".js": "JavaScript", ".py": "Python", ".ps1": "PowerShell",
    ".bat": "Batchfile", ".cpp": "C++", ".hpp": "C++", ".cc": "C++", ".c": "C",
}
# Language types Linguist calls "programming" or "markup" count as code.
CODE_TYPES = {"programming", "markup"}
SKIP_PARTS = ("node_modules/", "vendor/", "third_party/", "dist/", "build/", ".min.js",
              ".min.css", ".map", "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
              "Cargo.lock", "poetry.lock", "go.sum", "Pipfile.lock", "composer.lock")


def req(url, body=None, accept="application/vnd.github+json", what="GitHub API request"):
    # `what` describes the request in error messages. The URL is not printed:
    # it can name a private repository, and the Actions log is public.
    for attempt in range(5):
        r = urllib.request.Request(url, data=json.dumps(body).encode() if body else None)
        r.add_header("Authorization", f"Bearer {TOKEN}")
        r.add_header("Accept", accept)
        r.add_header("X-GitHub-Api-Version", "2022-11-28")
        r.add_header("User-Agent", "languages-calendar")
        try:
            with urllib.request.urlopen(r, timeout=60) as resp:
                return json.load(resp), resp.headers
        except urllib.error.HTTPError as e:
            if e.code in (403, 429, 502, 503) and attempt < 4:
                reset = e.headers.get("Retry-After") or 0
                wait = int(reset) if str(reset).isdigit() and int(reset) < 120 else 10 * (attempt + 1)
                time.sleep(wait)
                continue
            if e.code in (404, 409, 451):  # empty / blocked repo
                return None, e.headers
            raise SystemExit(f"GitHub API error {e.code} on {what}")
    return None, {}


def gql(query, variables):
    data, _ = req(API + "/graphql", {"query": query, "variables": variables},
                  what="GraphQL query")
    if not data or data.get("errors"):
        raise SystemExit("GraphQL error: " + json.dumps((data or {}).get("errors"))[:400])
    return data["data"]


def load_linguist():
    with urllib.request.urlopen(LINGUIST, timeout=60) as resp:
        langs = yaml.safe_load(resp)
    ext, names, info = {}, {}, {}
    for name, d in langs.items():
        info[name] = {"color": d.get("color"), "type": d.get("type"),
                      "group": d.get("group")}
        for e in d.get("extensions", []) or []:
            ext.setdefault(e.lower(), name)
        for f in d.get("filenames", []) or []:
            names.setdefault(f, name)
    for e, name in PREFER.items():
        if name in info:
            ext[e] = name
    return ext, names, info


def language_of(path, ext, names, info):
    if any(p in path for p in SKIP_PARTS):
        return None
    base = path.rsplit("/", 1)[-1]
    name = names.get(base)
    if not name:
        dot = base.rfind(".")
        if dot <= 0:
            return None
        name = ext.get(base[dot:].lower())
        # multi-dot extensions such as .d.ts
        if base.count(".") > 1:
            name = ext.get("." + base.split(".", 1)[1].lower(), name)
    if not name:
        return None
    meta = info.get(name, {})
    group = meta.get("group")  # e.g. TSX -> TypeScript keeps one colour per family
    if group and group in info and info[group].get("color"):
        name, meta = group, info[group]
    return name if meta.get("type") in CODE_TYPES else ""


CAL_Q = """query($login:String!){ user(login:$login){
  contributionsCollection{
    startedAt endedAt
    contributionCalendar{ totalContributions weeks{ contributionDays{
      date weekday contributionCount contributionLevel } } }
    commitContributionsByRepository(maxRepositories:100){
      repository{ nameWithOwner isFork isPrivate defaultBranchRef{ name } } } } } }"""


def main():
    if not TOKEN:
        raise SystemExit("GH_TOKEN is not set")
    ext, names, info = load_linguist()
    cc = gql(CAL_Q, {"login": USER})["user"]["contributionsCollection"]
    weeks = cc["contributionCalendar"]["weeks"]
    since = cc["startedAt"]
    repos = [r["repository"] for r in cc["commitContributionsByRepository"]
             if r["repository"]["defaultBranchRef"]]
    # Only repositories GitHub reports as public are named in error messages.
    public = {r["nameWithOwner"] for r in repos if r.get("isPrivate") is False}

    cache = {}
    if os.path.exists(CACHE):
        try:
            cache = json.load(open(CACHE))
        except ValueError:
            cache = {}

    # Collect this user's non-merge commits on each default branch.
    todo = []
    for repo in repos:
        full, branch = repo["nameWithOwner"], repo["defaultBranchRef"]["name"]
        page = 1
        while True:
            data, _ = req(f"{API}/repos/{full}/commits?sha={branch}&author={USER}"
                          f"&since={since}&per_page=100&page={page}",
                          what=f"commit list of {full}" if full in public
                          else "commit list of a private repository")
            if not data:
                break
            for c in data:
                if len(c.get("parents", [])) > 1:
                    continue
                key = hashlib.sha256(f"{full}@{c['sha']}".encode()).hexdigest()[:24]
                when = c["commit"]["author"]["date"]
                todo.append((full, c["sha"], key, when))
            if len(data) < 100:
                break
            page += 1

    def fetch(item):
        full, sha, key, when = item
        if key in cache:
            return key, cache[key]
        data, _ = req(f"{API}/repos/{full}/commits/{sha}",
                      what=f"commit {sha} of {full}" if full in public
                      else "a commit of a private repository")
        files = (data or {}).get("files", []) or []
        out = defaultdict(int)
        for f in files:
            lang = language_of(f.get("filename", ""), ext, names, info)
            if lang is None:
                continue
            out[lang or "_other"] += int(f.get("additions", 0)) + int(f.get("deletions", 0))
        return key, dict(out)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = dict(pool.map(fetch, todo))
    cache = {k: results[k] for k in results}  # drop entries older than the window
    os.makedirs(os.path.dirname(CACHE) or ".", exist_ok=True)
    json.dump(cache, open(CACHE, "w"))

    per_day = defaultdict(lambda: defaultdict(int))
    for full, sha, key, when in todo:
        day = datetime.fromisoformat(when.replace("Z", "+00:00")).astimezone(TZ).date().isoformat()
        for lang, n in results[key].items():
            if lang != "_other":
                per_day[day][lang] += n

    svg = render(weeks, per_day, info, cc["contributionCalendar"]["totalContributions"])
    open(OUT, "w").write(svg)
    print(f"wrote {OUT}: {len(todo)} commits across {len(repos)} repos, "
          f"{sum(1 for d in per_day if per_day[d])} days with code")


GREY = "#9aa4ae"
EMPTY = "#ebedf0"
OPACITY = {"NONE": 1, "FIRST_QUARTILE": 0.55, "SECOND_QUARTILE": 0.7,
           "THIRD_QUARTILE": 0.85, "FOURTH_QUARTILE": 1}
MAX_STACK = 4


def colour(lang, info):
    return (info.get(lang) or {}).get("color") or "#8b949e"


def render(weeks, per_day, info, total):
    cell, pitch, left, top = 12, 15, 30, 58
    width = left + len(weeks) * pitch + 10
    totals = defaultdict(int)
    for d in per_day.values():
        for lang, n in d.items():
            totals[lang] += n
    grand = sum(totals.values()) or 1
    legend = sorted(totals.items(), key=lambda kv: -kv[1])[:10]
    legend_rows = (len(legend) + 2 + 4) // 5
    height = top + 7 * pitch + 24 + legend_rows * 20 - 4

    p = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
         f'viewBox="0 0 {width} {height}" role="img" aria-label="Contributions calendar by language">',
         '<style>text{font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif;'
         'fill:#777;font-size:11px}.h{fill:#0366d6;font-size:16px}.s{font-size:12px}'
         '.day{stroke:rgba(27,31,35,.06);stroke-width:1}</style>',
         f'<defs><clipPath id="c"><rect width="{cell}" height="{cell}" rx="2" ry="2"/></clipPath></defs>',
         '<g transform="translate(6,0)">',
         '<path fill="#959da5" transform="translate(0,6)" fill-rule="evenodd" d="M4.75 0a.75.75 0 01.75.75V2h5V.75a.75.75 0 011.5 0V2h1.25c.966 0 1.750.784 1.75 1.75v10.5A1.75 1.75 0 0113.25 16H2.75A1.75 1.75 0 011 14.25V3.75C1 2.784 1.784 2 2.75 2H4V.75A.75.75 0 014.75 0zm0 3.5h8.5a.25.25 0 01.25.25V6h-11V3.75a.25.25 0 01.25-.25h2zm-2.25 4v6.75c0 .138.112.25.25.25h10.5a.25.25 0 00.25-.25V7.5h-11z"/>',
         f'<text x="24" y="19" class="h">Contributions calendar by language</text>',
         f'<text x="{width - 16}" y="19" class="s" text-anchor="end">{total} contributions in the last year</text>',
         '</g>']
    # weekday and month labels
    for i, name in ((1, "Mon"), (3, "Wed"), (5, "Fri")):
        p.append(f'<text x="2" y="{top + i * pitch + 10}">{name}</text>')
    last_month = None
    for wi, w in enumerate(weeks):
        first = w["contributionDays"][0]["date"]
        m = first[5:7]
        if m != last_month and int(first[8:10]) <= 7 and wi < len(weeks) - 2:
            label = datetime.strptime(first, "%Y-%m-%d").strftime("%b")
            p.append(f'<text x="{left + wi * pitch}" y="{top - 6}">{label}</text>')
        last_month = m if int(first[8:10]) <= 7 else last_month

    for wi, w in enumerate(weeks):
        for d in w["contributionDays"]:
            x, y = left + wi * pitch, top + d["weekday"] * pitch
            count, date = d["contributionCount"], d["date"]
            langs = sorted(per_day.get(date, {}).items(), key=lambda kv: -kv[1])
            if len(langs) > MAX_STACK:  # fold the tail into the last band
                tail = sum(n for _, n in langs[MAX_STACK - 1:])
                langs = langs[:MAX_STACK - 1] + [("Other languages", tail)]
            op = OPACITY.get(d["contributionLevel"], 1)
            day_total = sum(n for _, n in langs) or 1
            tip = f"{date}: {count} contribution{'s' if count != 1 else ''}"
            if langs:
                tip += " · " + ", ".join(f"{l} {round(100 * n / day_total)}%" for l, n in langs)
            p.append(f'<g transform="translate({x},{y})" clip-path="url(#c)"><title>{escape(tip)}</title>')
            if count == 0 and not langs:
                p.append(f'<rect class="day" width="{cell}" height="{cell}" fill="{EMPTY}"/>')
            elif not langs:
                p.append(f'<rect width="{cell}" height="{cell}" fill="{GREY}" opacity="{op}"/>')
            else:
                # bands stacked bottom-up, each at least 2px tall
                heights = [max(2, n / day_total * cell) for _, n in langs]
                scale = cell / sum(heights)
                yy = cell
                for (lang, _), h in zip(langs, heights):
                    h *= scale
                    yy -= h
                    fill = "#8b949e" if lang == "Other languages" else colour(lang, info)
                    p.append(f'<rect y="{yy:.2f}" width="{cell}" height="{h + 0.05:.2f}" '
                             f'fill="{fill}" opacity="{op}"/>')
            p.append('</g>')

    # legend: top languages by changed lines over the year
    ly = top + 7 * pitch + 22
    items = [(l, colour(l, info), f"{l} {100 * n / grand:.1f}%") for l, n in legend]
    items += [("_grey", GREY, "Non-code activity"), ("_none", EMPTY, "No contributions")]
    col_w = (width - left) / 5
    for i, (_, fill, label) in enumerate(items):
        x = left + (i % 5) * col_w
        y = ly + (i // 5) * 20
        p.append(f'<rect x="{x:.1f}" y="{y - 9}" width="10" height="10" rx="2" fill="{fill}"/>'
                 f'<text x="{x + 15:.1f}" y="{y}">{escape(label)}</text>')
    p.append('</svg>')
    return "\n".join(p) + "\n"


if __name__ == "__main__":
    sys.exit(main())
