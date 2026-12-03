"""Offline tests for languages_calendar.py: no network access and no token.

    python3 -m unittest discover -s scripts -v
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import languages_calendar as lc  # noqa: E402

PRIVATE = "example-org/private-engagement"
PUBLIC = "FluffyHorizon1/FluffyHorizon1"
SHAS = {PRIVATE: "1111111111111111111111111111111111111111",
        PUBLIC: "2222222222222222222222222222222222222222"}
LINGUIST = b"Python:\n  type: programming\n  color: '#3572A5'\n  extensions: ['.py']\n"


class Response(io.BytesIO):
    headers = {}


def calendar(query):
    """GraphQL answer to CAL_Q: one week, one private and one public repository.

    Like the real API, isPrivate is only returned when the query asks for it."""
    days = [{"date": f"2026-07-{12 + i}", "weekday": i, "contributionCount": 0,
             "contributionLevel": "NONE"} for i in range(7)]
    nodes = []
    for name, private in ((PRIVATE, True), (PUBLIC, False)):
        repo = {"nameWithOwner": name, "isFork": False, "defaultBranchRef": {"name": "main"}}
        if "isPrivate" in query:
            repo["isPrivate"] = private
        nodes.append({"repository": repo})
    return {"data": {"user": {"contributionsCollection": {
        "startedAt": "2025-12-03T00:00:00Z", "endedAt": "2026-12-03T00:00:00Z",
        "contributionCalendar": {"totalContributions": 0,
                                 "weeks": [{"contributionDays": days}]},
        "commitContributionsByRepository": nodes}}}}


def run_main(fails=lambda url: False, code=500):
    """Run main() offline. GitHub answers HTTP `code` to every URL for which
    fails(url) is true. Returns (exit message, stdout, svg)."""
    def urlopen(r, timeout=None):
        url = getattr(r, "full_url", r)
        if url == lc.LINGUIST:
            return Response(LINGUIST)
        if url == lc.API + "/graphql":
            return Response(json.dumps(calendar(json.loads(r.data)["query"])).encode())
        if fails(url):
            raise urllib.error.HTTPError(url, code, "simulated", {}, None)
        full = "/".join(url.split("/repos/", 1)[1].split("/")[:2])
        if "/commits?" in url:
            return Response(json.dumps([{
                "sha": SHAS[full], "parents": [{"sha": "0" * 40}],
                "commit": {"author": {"date": "2026-07-14T10:00:00Z"}}}]).encode())
        return Response(json.dumps({"sha": SHAS[full], "files": [
            {"filename": "app.py", "additions": 3, "deletions": 1}]}).encode())

    with tempfile.TemporaryDirectory() as tmp, \
            mock.patch.object(lc, "TOKEN", "test-token"), \
            mock.patch.object(lc, "OUT", os.path.join(tmp, "out.svg")), \
            mock.patch.object(lc, "CACHE", os.path.join(tmp, "cache.json")), \
            mock.patch.object(lc.urllib.request, "urlopen", urlopen), \
            mock.patch.object(lc.time, "sleep"), \
            contextlib.redirect_stdout(io.StringIO()) as out:
        try:
            lc.main()
            message = ""
        except SystemExit as e:
            message = str(e.code)
        svg = ""
        if os.path.exists(lc.OUT):
            with open(lc.OUT) as f:
                svg = f.read()
    return message, out.getvalue(), svg


class ErrorOutput(unittest.TestCase):
    """A failed API call stops the run with a message in the Actions log,
    which anyone can read. It must not name a private repository."""

    def assertNotNamed(self, text):
        for part in (PRIVATE, "private-engagement", "example-org", SHAS[PRIVATE][:7]):
            self.assertNotIn(part, text)

    def test_private_commit_list_error(self):
        message, _, _ = run_main(lambda url: f"/repos/{PRIVATE}/commits?" in url)
        self.assertIn("GitHub API error 500", message)
        self.assertIn("private repository", message)
        self.assertNotNamed(message)

    def test_private_commit_error(self):
        commit = f"/repos/{PRIVATE}/commits/{SHAS[PRIVATE]}"
        message, _, _ = run_main(lambda url: url.endswith(commit))
        self.assertIn("GitHub API error 500", message)
        self.assertIn("private repository", message)
        self.assertNotNamed(message)

    def test_private_error_after_retries(self):
        message, _, _ = run_main(lambda url: f"/repos/{PRIVATE}/" in url, code=403)
        self.assertIn("GitHub API error 403", message)
        self.assertNotNamed(message)

    def test_public_errors_still_name_the_repository(self):
        message, _, _ = run_main(lambda url: f"/repos/{PUBLIC}/commits?" in url)
        self.assertIn("GitHub API error 500", message)
        self.assertIn(PUBLIC, message)
        commit = f"/repos/{PUBLIC}/commits/{SHAS[PUBLIC]}"
        message, _, _ = run_main(lambda url: url.endswith(commit))
        self.assertIn("GitHub API error 500", message)
        self.assertIn(PUBLIC, message)
        self.assertIn(SHAS[PUBLIC], message)

    def test_successful_run_names_no_repository(self):
        message, printed, svg = run_main()
        self.assertEqual(message, "")
        self.assertIn("2 commits across 2 repos", printed)
        self.assertIn("Python 100%", svg)
        for text in (printed, svg):
            self.assertNotNamed(text)
            self.assertNotIn(PUBLIC, text)


if __name__ == "__main__":
    unittest.main()
