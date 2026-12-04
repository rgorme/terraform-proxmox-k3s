"""Offline tests for soc_agent.py: a fake GitHub, a fake Grafana, stubbed models.

Standard library only, no network, no credentials. From the repository root:

    python3 -m unittest discover -s soc-agent/tests -v
"""

from __future__ import annotations

import base64
import copy
import datetime as dt
import io
import os
import re
import sys
import tempfile
import types
import unittest
import urllib.error
import urllib.parse
from unittest import mock


def _stub_third_party() -> None:
    """The agent imports the Anthropic SDK and PyJWT at module level. Nothing
    under test calls them, so stand-ins keep the tests free of packages."""
    anthropic = types.ModuleType("anthropic")
    anthropic.Anthropic = object
    anthropic.beta_tool = lambda f: f  # tools stay plain functions
    credentials = types.ModuleType("anthropic.lib.credentials")
    credentials.WorkloadIdentityCredentials = object
    sys.modules.update({
        "anthropic": anthropic,
        "anthropic.lib": types.ModuleType("anthropic.lib"),
        "anthropic.lib.credentials": credentials,
        "jwt": types.ModuleType("jwt"),
    })


_stub_third_party()
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import soc_agent as s  # noqa: E402

REPO = f"/repos/{s.GITHUB_REPO}"


def iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeGitHub:
    """Just enough of the GitHub REST API for the agent, in memory.

    Returns copies, like the network would, so the agent only sees its own
    changes through what the API hands back.
    """

    def __init__(self) -> None:
        self.issues: dict[int, dict] = {}
        self.prs: dict[int, dict] = {}
        self.comments: list[tuple[int, str]] = []
        self.calls: list[tuple[str, str, object]] = []
        self.refs = {"main": "main-sha"}
        self.trees: dict[str, dict[str, str]] = {"main-sha": {}}
        self.parents: dict[str, str] = {}
        self.writes: dict[str, list[str]] = {}  # branch -> paths written there
        self.next = 100

    # ------------------------------------------------------------ setup helpers

    def number(self) -> int:
        self.next += 1
        return self.next

    def add_issue(self, title, *, labels=(), body="", bot=True, comments=0, state="open", state_reason=None):
        num = self.number()
        self.issues[num] = {
            "number": num, "title": title, "body": body, "state": state, "state_reason": state_reason,
            "comments": comments, "labels": [{"name": n} for n in labels], "assignees": [],
            "html_url": f"https://github.test/issues/{num}", "user": {"type": "Bot" if bot else "User"},
        }
        return copy.deepcopy(self.issues[num])

    def add_finding(self, key, *, waiting=False, **kw):
        labels = [s.FINDING_LABEL] + ([s.WAITING_LABEL] if waiting else [])
        return self.add_issue(key, labels=labels, body=s.marker(key), **kw)

    def add_pr(self, head, files, *, merged_at=None, merge_sha=None, title="change"):
        num = self.number()
        self.prs[num] = {
            "number": num, "title": title, "head": {"ref": head}, "body": "",
            "state": "closed" if merged_at else "open", "merged_at": merged_at,
            "merge_commit_sha": merge_sha, "labels": [], "assignees": [],
            "_files": [{"filename": f, "status": "modified"} if isinstance(f, str) else f for f in files],
        }
        return self.public_pr(num)

    def public_pr(self, num):
        return {k: v for k, v in copy.deepcopy(self.prs[num]).items() if not k.startswith("_")}

    def labels(self, num) -> list[str]:
        item = self.issues.get(num) or self.prs[num]
        return [n["name"] for n in item["labels"]]

    def did(self, method, pattern) -> list:
        return [c for c in self.calls if c[0] == method and re.search(pattern, c[1])]

    def tree(self, ref) -> dict[str, str]:
        return self.trees[self.refs.get(ref, ref)]

    def opened_prs(self) -> list[dict]:
        return [self.prs[n] for n in sorted(self.prs) if self.prs[n]["head"]["ref"].startswith("soc-agent/")]

    # ------------------------------------------------------------ the API

    def __call__(self, method, path, data=None):
        self.calls.append((method, path, data))
        url = urllib.parse.urlsplit(path)
        q = dict(urllib.parse.parse_qsl(url.query))
        route = f"{method} {urllib.parse.unquote(url.path.removeprefix(REPO))}"

        def m(pattern):
            return re.fullmatch(pattern, route)

        if m(r"GET /issues"):
            label = q.get("labels")
            return [copy.deepcopy(i) for i in sorted(self.issues.values(), key=lambda i: -i["number"])
                    if i["state"] == q.get("state", "open")
                    and (not label or label in [n["name"] for n in i["labels"]])]
        if m(r"POST /issues"):
            num = self.number()
            self.issues[num] = {
                "number": num, "title": data["title"], "body": data["body"], "state": "open",
                "state_reason": None, "comments": 0, "labels": [{"name": n} for n in data.get("labels", [])],
                "assignees": list(data.get("assignees", [])), "html_url": f"https://github.test/issues/{num}",
                "user": {"type": "Bot"},
            }
            return copy.deepcopy(self.issues[num])
        if r := m(r"PATCH /issues/(\d+)"):
            self.issues[int(r[1])].update(data)
            return copy.deepcopy(self.issues[int(r[1])])
        if r := m(r"GET /issues/(\d+)/comments"):
            return [{"user": {"type": "Bot"}, "body": b} for n, b in self.comments if n == int(r[1])]
        if r := m(r"POST /issues/(\d+)/comments"):
            self.comments.append((int(r[1]), data["body"]))
            if int(r[1]) in self.issues:
                self.issues[int(r[1])]["comments"] += 1
            return {}
        if r := m(r"POST /issues/(\d+)/labels"):
            item = self.issues.get(int(r[1])) or self.prs[int(r[1])]
            have = [n["name"] for n in item["labels"]]
            item["labels"] += [{"name": n} for n in data["labels"] if n not in have]
            return copy.deepcopy(item["labels"])
        if r := m(r"DELETE /issues/(\d+)/labels/(.+)"):
            item = self.issues[int(r[1])]
            if r[2] not in [n["name"] for n in item["labels"]]:
                raise urllib.error.HTTPError(path, 404, "Label does not exist", None, io.BytesIO())
            item["labels"] = [n for n in item["labels"] if n["name"] != r[2]]
            return copy.deepcopy(item["labels"])
        if r := m(r"POST /issues/(\d+)/assignees"):
            (self.issues.get(int(r[1])) or self.prs[int(r[1])])["assignees"] += data["assignees"]
            return {}
        if m(r"GET /pulls"):
            state = q.get("state", "open")
            return [self.public_pr(n) for n in sorted(self.prs, reverse=True) if self.prs[n]["state"] == state]
        if r := m(r"GET /pulls/(\d+)/files"):
            return copy.deepcopy(self.prs[int(r[1])]["_files"])
        if m(r"POST /pulls"):
            num = self.number()
            self.prs[num] = {
                "number": num, "title": data["title"], "body": data["body"], "head": {"ref": data["head"]},
                "base": data["base"], "state": "open", "merged_at": None, "labels": [], "assignees": [],
                "reviewers": [], "_files": [{"filename": p, "status": "modified"}
                                            for p in self.writes.get(data["head"], [])],
            }
            return self.public_pr(num)
        if r := m(r"POST /pulls/(\d+)/requested_reviewers"):
            self.prs[int(r[1])]["reviewers"] += data["reviewers"]
            return {}
        if r := m(r"GET /git/ref/heads/(.+)"):
            return {"object": {"sha": self.refs[r[1]]}}
        if m(r"POST /git/refs"):
            name = data["ref"].removeprefix("refs/heads/")
            assert name not in self.refs, f"branch {name} exists (GitHub 422)"
            self.refs[name] = f"{name}-sha"
            self.trees[self.refs[name]] = dict(self.tree(data["sha"]))
            return {}
        if r := m(r"GET /git/commits/(.+)"):
            return {"parents": [{"sha": self.parents[r[1]]}]}
        if r := m(r"GET /contents/(.+)"):
            tree = self.tree(q["ref"])
            if r[1] not in tree:
                raise urllib.error.HTTPError(path, 404, "Not Found", None, io.BytesIO())
            content = tree[r[1]]
            return {"type": "file", "path": r[1], "sha": f"blob-{abs(hash(content))}",
                    "content": base64.b64encode(content.encode()).decode()}
        if r := m(r"(PUT|DELETE) /contents/(.+)"):
            branch = data["branch"]
            assert branch != "main" and not branch.startswith("main"), "write to main"
            if r[1] == "PUT":
                self.tree(branch)[r[2]] = base64.b64decode(data["content"]).decode()
            else:
                del self.tree(branch)[r[2]]
            self.writes.setdefault(branch, []).append(r[2])
            return {}
        raise AssertionError(f"unexpected GitHub call {method} {path}")


def fake_grafana(states: dict[str, tuple[str, str]]):
    """Grafana whose SOC Overview has the Argo CD "Applications" panel.

    states maps app -> (sync, health); the test may change it between runs.
    Frames come one per series with the labels on the value field, the way
    Grafana's /api/ds/query returns them.
    """
    class FakeGrafana:
        logins = 0

        def __init__(self):
            type(self).logins += 1

        def get(self, path):
            return {"dashboard": {"panels": [
                {"title": s.APPS_PANEL, "type": "table", "targets": [{"expr": "argocd_app_info"}]},
            ]}}

        def query(self, target, hours):
            return {"frames": [
                {"schema": {"fields": [{"name": "Time"}, {"name": "Value", "labels": {
                    "name": name, "sync_status": sync, "health_status": health}}]},
                 "data": {"values": [[0], [1]]}}
                for name, (sync, health) in states.items()
            ]}
    return FakeGrafana


def finding(key, severity="high", fixable=True):
    return {"key": key, "severity": severity, "title": key, "evidence": "evidence", "recommendation": "rec",
            "fixable": fixable, "fix_approach": "bump the version" if fixable else ""}


def fix_model(*plans):
    """The fix step's model. Each call takes the next (decision, paths) and
    edits those paths through the real propose_edit tool."""
    plans = list(plans)

    def run_model(client, model, system, tools, prompt, effort, schema):
        decision, paths = plans.pop(0)
        propose_edit = tools[-1]
        for path in paths:
            result = propose_edit(path, "version: 1.0.0", "version: 1.0.1")
            assert result.startswith("recorded"), result
        return {"decision": decision, "pr_title": "fix: bump to 1.0.1", "explanation": "1.0.1 fixes it"}
    return run_model


class AgentTest(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()
        self.patch("github", self.gh)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.patch("WATCH_STATE", os.path.join(tmp.name, "watch.json"))
        self.patch("ESCALATED_CVES", os.path.join(tmp.name, "escalated-cves.json"))

    def patch(self, name, value):
        p = mock.patch.object(s, name, value)
        p.start()
        self.addCleanup(p.stop)

    def on_main(self, *paths):
        for path in paths:
            self.gh.trees["main-sha"][path] = "image:\n  version: 1.0.0\n"


# ---------------------------------------------------------------- findings


class FindingsTest(AgentTest):
    def test_status_follows_the_worst_severity(self):
        self.assertEqual(s.derive_status([]), "OK")
        self.assertEqual(s.derive_status([finding("a", "low")]), "OK")
        self.assertEqual(s.derive_status([finding("a", "low"), finding("b", "medium")]), "ATTENTION")
        self.assertEqual(s.derive_status([finding("a", "medium"), finding("b", "high")]), "ACTION")

    def test_slug_is_stable_and_safe(self):
        self.assertEqual(s.slug("CVE-2026-1 in Authentik/RADIUS!"), "cve-2026-1-in-authentik-radius")
        self.assertEqual(s.slug("--"), "finding")
        self.assertLessEqual(len(s.slug("x" * 200)), 60)

    def test_sync_opens_comments_and_closes(self):
        seen = self.gh.add_finding("seen")
        gone = self.gh.add_finding("gone")
        existing = {"seen": seen, "gone": gone}
        rows, closed = s.sync_findings([finding("seen"), finding("new", "medium")],
                                       ["seen", "gone", "never-existed"], existing, "2026-12-03")
        self.assertEqual([(f["key"], how) for f, _, how in rows], [("seen", "seen again"), ("new", "new")])
        new = rows[1][1]
        self.assertEqual(self.gh.labels(new["number"]), [s.FINDING_LABEL, "severity:medium"])
        self.assertIn(s.marker("new"), new["body"])
        self.assertTrue(any(n == seen["number"] and "Seen again" in b for n, b in self.gh.comments))
        # Reported resolved and also current: the finding wins, nothing closes.
        self.assertEqual([i["number"] for i in closed], [gone["number"]])
        self.assertEqual(self.gh.issues[seen["number"]]["state"], "open")
        self.assertEqual(self.gh.issues[gone["number"]]["state_reason"], "completed")

    def test_only_bot_issues_count_as_findings(self):
        bot = self.gh.add_finding("bot-one")
        self.gh.add_finding("human-one", bot=False)
        self.gh.add_finding("accepted", state="closed", state_reason="not_planned")
        self.gh.add_finding("human-closed", bot=False, state="closed", state_reason="not_planned")
        self.gh.add_finding("fixed", state="closed", state_reason="completed")
        self.assertEqual(list(s.open_findings()), ["bot-one"])
        self.assertEqual(s.open_findings()["bot-one"]["number"], bot["number"])
        self.assertEqual(list(s.accepted_findings()), ["accepted"])

    def test_model_output_cannot_ping_or_embed_images(self):
        text = s.defang("hi @rgorme ![x](https://evil/x.png) mail a@b")
        self.assertNotIn("@rgorme", text)
        self.assertNotIn("![", text)


# ---------------------------------------------------------------- fix PRs


class FixTest(AgentTest):
    def test_two_fixes_for_one_file_open_one_pr(self):
        path = "apps/authentik/application.yaml"
        self.on_main(path)
        a, b = self.gh.add_finding("radius-openssl"), self.gh.add_finding("authentik-setuptools")
        self.patch("run_model", fix_model(("fix", [path]), ("fix", [path])))
        notes = s.propose_fixes(None, [(finding("radius-openssl"), a, "seen again"),
                                       (finding("authentik-setuptools", "low"), b, "new")])
        prs = self.gh.opened_prs()
        self.assertEqual(len(prs), 1)
        self.assertIn("already changes the same files", notes[1])
        self.assertTrue(any(n == b["number"] and f"#{prs[0]['number']}" in body for n, body in self.gh.comments))

    def test_pr_refers_to_the_finding_without_closing_it(self):
        path = "apps/home-assistant/values.yaml"
        self.on_main(path)
        a = self.gh.add_finding("ha-cve")
        self.patch("run_model", fix_model(("fix", [path])))
        s.propose_fixes(None, [(finding("ha-cve"), a, "new")])
        pr = self.gh.opened_prs()[0]
        self.assertTrue(pr["body"].startswith(f"Refs #{a['number']}"))
        self.assertIsNone(re.search(r"\b(close[sd]?|fix(e[sd])?|resolve[sd]?) #\d", pr["body"], re.I))
        self.assertEqual(pr["head"]["ref"], f"soc-agent/fix-{a['number']}")
        self.assertEqual(pr["base"], "main")
        self.assertEqual(self.gh.labels(pr["number"]), [s.FIX_LABEL])
        self.assertEqual(pr["reviewers"], [s.OWNER])
        self.assertIn("version: 1.0.1", self.gh.tree(pr["head"]["ref"])[path])
        self.assertIn("version: 1.0.0", self.gh.tree("main")[path])

    def test_open_pr_by_someone_else_on_the_file_blocks_a_fix(self):
        path = "apps/kube-prometheus-stack/application.yaml"
        self.on_main(path)
        renovate = self.gh.add_pr("renovate/kps", [path])
        c = self.gh.add_finding("monitoring-cves")
        self.patch("run_model", fix_model(("fix", [path])))
        notes = s.propose_fixes(None, [(finding("monitoring-cves", "medium"), c, "seen again")])
        self.assertEqual(self.gh.opened_prs(), [])
        self.assertIn(f"#{renovate['number']}", notes[0])

    def test_finding_with_an_open_fix_pr_is_skipped(self):
        a = self.gh.add_finding("x")
        self.gh.add_pr(f"soc-agent/fix-{a['number']}", ["apps/x/values.yaml"])
        self.patch("run_model", fix_model())  # any model call would pop from an empty list
        self.assertEqual(s.propose_fixes(None, [(finding("x"), a, "seen again")]), [])

    def test_no_release_labels_waiting_upstream_and_explains_once(self):
        d = self.gh.add_finding("ha-authlib")
        self.patch("run_model", fix_model(("no_release", []), ("no_release", [])))
        notes = s.propose_fixes(None, [(finding("ha-authlib"), d, "seen again")])
        self.assertIn(s.WAITING_LABEL, self.gh.labels(d["number"]))
        self.assertIn("waiting on upstream", notes[0])
        self.assertTrue(self.gh.comments[-1][1].startswith(s.NO_FIX_MARKER))
        self.assertIn("waiting-upstream", self.gh.comments[-1][1])

        again = (finding("ha-authlib"), copy.deepcopy(self.gh.issues[d["number"]]), "seen again")
        self.assertIn("declined less than", s.propose_fixes(None, [again])[0])  # the next days: skipped
        self.patch("recently_declined", lambda issue: False)  # 3 days later: asks again
        before = len(self.gh.calls)
        s.propose_fixes(None, [again])
        self.assertNotIn("waiting-upstream", self.gh.comments[-1][1])
        self.assertFalse([c for c in self.gh.calls[before:] if c[0] == "POST" and c[1].endswith("/labels")])

    def test_a_fix_or_no_fix_makes_the_finding_count_again(self):
        path = "apps/home-assistant/values.yaml"
        self.on_main(path)
        d = self.gh.add_finding("ha-authlib", waiting=True)
        e = self.gh.add_finding("other", waiting=True)
        self.patch("run_model", fix_model(("fix", [path]), ("no_fix", [])))
        s.propose_fixes(None, [(finding("ha-authlib"), d, "seen again"), (finding("other"), e, "seen again")])
        self.assertNotIn(s.WAITING_LABEL, self.gh.labels(d["number"]))
        self.assertNotIn(s.WAITING_LABEL, self.gh.labels(e["number"]))

    def test_recently_declined_finding_is_not_retried(self):
        d = self.gh.add_finding("declined")
        self.gh("POST", f"{REPO}/issues/{d['number']}/comments", {"body": f"{s.NO_FIX_MARKER}:\n\nno"})
        d = copy.deepcopy(self.gh.issues[d["number"]])
        self.patch("run_model", fix_model())
        notes = s.propose_fixes(None, [(finding("declined"), d, "seen again")])
        self.assertIn("declined less than", notes[0])

    def test_at_most_two_prs_per_run(self):
        rows = []
        for i in range(3):
            self.on_main(f"apps/app{i}/values.yaml")
            rows.append((finding(f"f{i}"), self.gh.add_finding(f"f{i}"), "new"))
        self.patch("run_model", fix_model(*[("fix", [f"apps/app{i}/values.yaml"]) for i in range(3)]))
        s.propose_fixes(None, rows)
        self.assertEqual(len(self.gh.opened_prs()), s.MAX_FIX_PRS_PER_RUN)

    def test_unfixable_findings_get_no_model_call(self):
        a = self.gh.add_finding("info")
        self.patch("run_model", fix_model())
        self.assertEqual(s.propose_fixes(None, [(finding("info", fixable=False), a, "new")]), [])

    def test_propose_edit_only_edits_existing_files_under_apps_and_charts(self):
        self.on_main(*[f"apps/a{i}/values.yaml" for i in range(6)])
        self.gh.trees["main-sha"]["apps/twice/values.yaml"] = "version: 1\nversion: 1\n"
        edits: dict[str, str] = {}
        propose_edit = s.build_fix_tools(edits)[-1]
        for path in ("ansible/secrets.yml", ".github/workflows/ci.yml", "apps/../ansible/x.yaml",
                     "apps/a0/script.sh"):
            self.assertTrue(propose_edit(path, "a", "b").startswith("rejected"), path)
        self.assertIn("cannot read", propose_edit("apps/missing/values.yaml", "a", "b"))
        self.assertIn("occurs 2 times", propose_edit("apps/twice/values.yaml", "version: 1", "version: 2"))
        for i in range(5):
            self.assertTrue(propose_edit(f"apps/a{i}/values.yaml", "1.0.0", "1.0.1").startswith("recorded"))
        self.assertIn("at most 5 files", propose_edit("apps/a5/values.yaml", "1.0.0", "1.0.1"))
        # A second edit to a recorded file builds on the first.
        self.assertTrue(propose_edit("apps/a0/values.yaml", "1.0.1", "1.0.2").startswith("recorded"))
        self.assertIn("1.0.2", edits["apps/a0/values.yaml"])
        self.assertEqual(s.build_fix_tools(edits)[1]("apps/a0/values.yaml"), edits["apps/a0/values.yaml"])

    def test_fix_pr_never_writes_outside_apps_and_charts(self):
        a = self.gh.add_finding("x")
        plan = {"pr_title": "t", "explanation": "e"}
        with self.assertRaises(RuntimeError):
            s.open_fix_pr(a, plan, {"ansible/secrets.yml": "x"})
        self.assertFalse(self.gh.did("PUT", "/contents/"))
        self.assertFalse(self.gh.did("POST", r"/pulls$"))


# ---------------------------------------------------------------- daily digest


class DigestTest(AgentTest):
    def run_main(self, findings, *, fixes=(), resolved=(), argv=("soc_agent.py",)):
        self.patch("Grafana", type("G", (), {"get": lambda self, p: {"dashboard": {"panels": []}}}))
        self.patch("tunnel_exposure", lambda grafana, panels: ({}, ""))
        self.patch("exposed_cves", lambda *a: [])
        self.patch("claude_client", lambda: None)
        self.patch("ESCALATE_IF", {})
        digest = {"_model": "stub", "status": "OK", "summary": "quiet", "renovate": "none",
                  "findings": findings, "resolved_keys": list(resolved)}
        fix = fix_model(*fixes)
        self.patch("run_model", lambda client, model, system, tools, prompt, effort, schema: (
            copy.deepcopy(digest) if schema is s.DIGEST_SCHEMA
            else fix(client, model, system, tools, prompt, effort, schema)))
        with mock.patch.object(sys, "argv", list(argv)), mock.patch("builtins.print"):
            code = s.main()
        digests = [i for i in self.gh.issues.values() if s.DIGEST_LABEL in [n["name"] for n in i["labels"]]]
        return code, (digests[-1] if digests else None)

    def test_quiet_day_is_ok_and_unassigned(self):
        code, digest = self.run_main([finding("minor", "low", fixable=False)])
        self.assertEqual(code, 0)
        self.assertTrue(digest["title"].endswith(": OK"))
        self.assertEqual(digest["assignees"], [])

    def test_waiting_high_alone_is_ok(self):
        self.gh.add_finding("ha-authlib", waiting=True)
        code, digest = self.run_main([finding("ha-authlib")], fixes=[("no_release", [])])
        self.assertTrue(digest["title"].endswith(": OK"), digest["title"])
        self.assertEqual(digest["assignees"], [])
        self.assertIn("waiting on upstream, not counted", digest["body"])

    def test_new_high_counts_on_its_first_day_even_if_labelled_now(self):
        code, digest = self.run_main([finding("new-critical")], fixes=[("no_release", [])])
        self.assertTrue(digest["title"].endswith(": ACTION"))
        self.assertEqual(digest["assignees"], [s.OWNER])
        self.assertTrue(any(s.WAITING_LABEL in self.gh.labels(n) for n in self.gh.issues))

    def test_waiting_high_plus_medium_is_attention(self):
        self.gh.add_finding("ha-authlib", waiting=True)
        self.gh.add_finding("monitoring")
        code, digest = self.run_main([finding("ha-authlib"), finding("monitoring", "medium", fixable=False)],
                                     fixes=[("no_release", [])])
        self.assertTrue(digest["title"].endswith(": ATTENTION"))

    def test_accepted_findings_stay_quiet(self):
        self.gh.add_finding("users-mac", state="closed", state_reason="not_planned")
        code, digest = self.run_main([finding("users-mac", fixable=False)])
        self.assertTrue(digest["title"].endswith(": OK"))
        self.assertNotIn("users-mac", digest["body"])
        self.assertEqual(len([i for i in self.gh.issues.values() if i["state"] == "open"]), 1)

    def test_older_digests_are_closed(self):
        old = self.gh.add_issue("SOC digest 2026-12-02: ACTION", labels=[s.DIGEST_LABEL])
        human = self.gh.add_issue("my notes", labels=[s.DIGEST_LABEL], bot=False)
        code, digest = self.run_main([])
        self.assertEqual(self.gh.issues[old["number"]]["state"], "closed")
        self.assertIn((old["number"], f"Superseded by #{digest['number']}."), self.gh.comments)
        self.assertEqual(self.gh.issues[human["number"]]["state"], "open")
        self.assertEqual(digest["state"], "open")

    def test_dry_run_writes_nothing(self):
        code, digest = self.run_main([finding("x")], argv=("soc_agent.py", "--dry-run"))
        self.assertEqual(code, 0)
        self.assertIsNone(digest)
        self.assertFalse([c for c in self.gh.calls if c[0] != "GET"])

    def test_broken_run_exits_1_with_an_assigned_failure_issue(self):
        def broken():
            raise urllib.error.URLError("dns")
        self.patch("Grafana", broken)
        with mock.patch.object(sys, "argv", ["soc_agent.py"]), mock.patch("sys.stderr"):
            self.assertEqual(s.main(), 1)
        failures = [i for i in self.gh.issues.values() if s.FAILURE_LABEL in [n["name"] for n in i["labels"]]]
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["assignees"], [s.OWNER])
        with mock.patch.object(sys, "argv", ["soc_agent.py"]), mock.patch("sys.stderr"):
            self.assertEqual(s.main(), 1)
        self.assertEqual(len([n for n, _ in self.gh.comments if n == failures[0]["number"]]), 1)


# ---------------------------------------------------------------- post-merge watch


class WatchTest(AgentTest):
    def setUp(self):
        super().setUp()
        self.now = dt.datetime.now(dt.UTC)
        self.states = {"pve-exporter": ("Synced", "Healthy"), "grafana": ("Synced", "Healthy")}
        self.patch("Grafana", fake_grafana(self.states))

    def merge(self, minutes_ago, before, after, files=None):
        """A merged PR that changed the tree from before to after; main is at after."""
        self.gh.trees["parent-sha"] = dict(before)
        self.gh.trees["merge-sha"] = dict(after)
        self.gh.trees["main-sha"] = dict(after)
        self.gh.parents["merge-sha"] = "parent-sha"
        changed = files or sorted({p for p in before.keys() | after.keys() if before.get(p) != after.get(p)})
        return self.gh.add_pr("renovate/pve-exporter", changed, merged_at=iso(self.now - dt.timedelta(minutes=minutes_ago)),
                              merge_sha="merge-sha", title="bump pve-exporter")

    def watch(self, minutes_later=0):
        with mock.patch("builtins.print"):
            return s.watch(self.now + dt.timedelta(minutes=minutes_later))

    def test_a_fresh_merge_does_not_log_in_to_grafana(self):
        self.merge(5, {"apps/pve-exporter/values.yaml": "tag: 1"}, {"apps/pve-exporter/values.yaml": "tag: 2"})
        self.assertEqual(self.watch(), [])
        self.assertEqual(s.Grafana.logins, 0)

    def test_no_merges_costs_one_github_call(self):
        self.assertEqual(self.watch(), [])
        self.assertEqual(len(self.gh.calls), 1)
        self.assertEqual(s.Grafana.logins, 0)

    def test_unhealthy_twice_opens_an_exact_revert(self):
        before = {"apps/pve-exporter/values.yaml": "tag: 1\n", "apps/grafana/values.yaml": "x"}
        after = {"apps/pve-exporter/values.yaml": "tag: bad\n", "apps/pve-exporter/extra.yaml": "new",
                 "apps/grafana/values.yaml": "x"}
        pr = self.merge(20, before, after)
        self.states["pve-exporter"] = ("Synced", "Degraded")

        first = self.watch()
        self.assertIn("checking again", first[0])
        self.assertEqual(self.gh.opened_prs(), [])
        self.assertEqual(self.watch(5), [])  # too soon to confirm

        done = self.watch(15)
        self.assertIn(f"revert PR", done[0])
        revert = self.gh.opened_prs()[0]
        self.assertEqual(revert["head"]["ref"], f"soc-agent/revert-{pr['number']}")
        self.assertEqual(self.gh.tree(revert["head"]["ref"]), before)
        self.assertEqual(self.gh.tree("main"), after)
        self.assertEqual(self.gh.labels(revert["number"]), [s.REVERT_LABEL])
        self.assertEqual(revert["assignees"], [s.OWNER])
        self.assertEqual(revert["reviewers"], [s.OWNER])
        self.assertTrue(revert["body"].startswith(f"Reverts #{pr['number']}."))
        self.assertTrue(any(n == pr["number"] for n, _ in self.gh.comments))

        self.assertEqual(self.watch(30), [])  # handled: never a second revert
        self.assertEqual(len(self.gh.opened_prs()), 1)

    def test_progressing_and_unaffected_apps_are_ignored(self):
        self.merge(20, {"apps/pve-exporter/values.yaml": "1"}, {"apps/pve-exporter/values.yaml": "2"})
        self.states["pve-exporter"] = ("OutOfSync", "Progressing")
        self.states["grafana"] = ("Synced", "Degraded")
        self.assertEqual(self.watch(), [])
        self.assertEqual(self.watch(15), [])
        self.assertEqual(self.gh.opened_prs(), [])

    def test_a_chart_change_can_break_any_app(self):
        self.merge(20, {"charts/grafana-dashboards/a.json": "1"}, {"charts/grafana-dashboards/a.json": "2"})
        self.states["grafana"] = ("Synced", "Degraded")
        self.watch()
        self.watch(15)
        self.assertEqual(len(self.gh.opened_prs()), 1)

    def test_recovery_starts_the_confirmation_over(self):
        self.merge(20, {"apps/pve-exporter/values.yaml": "1"}, {"apps/pve-exporter/values.yaml": "2"})
        self.states["pve-exporter"] = ("Synced", "Degraded")
        self.watch()
        self.states["pve-exporter"] = ("Synced", "Healthy")
        self.watch(15)
        self.states["pve-exporter"] = ("Synced", "Degraded")
        self.assertIn("checking again", self.watch(30)[0])
        self.assertEqual(self.gh.opened_prs(), [])

    def test_file_changed_again_after_the_merge_gets_an_issue_not_a_revert(self):
        pr = self.merge(20, {"apps/pve-exporter/values.yaml": "1"}, {"apps/pve-exporter/values.yaml": "2"})
        self.gh.trees["main-sha"]["apps/pve-exporter/values.yaml"] = "3"
        self.states["pve-exporter"] = ("Synced", "Degraded")
        self.watch()
        done = self.watch(15)
        self.assertIn("manual revert", done[0])
        self.assertEqual(self.gh.opened_prs(), [])
        issue = [i for i in self.gh.issues.values() if s.REVERT_LABEL in [n["name"] for n in i["labels"]]][0]
        self.assertIn(f"#{pr['number']}", issue["title"])
        self.assertEqual(issue["assignees"], [s.OWNER])

    def test_merges_outside_apps_and_charts_are_not_watched(self):
        self.gh.add_pr("docs", ["README.md", "ci/render.py"], merged_at=iso(self.now - dt.timedelta(minutes=30)))
        self.states["grafana"] = ("Synced", "Degraded")
        self.assertEqual(self.watch(), [])
        self.assertEqual(s.Grafana.logins, 0)

    def test_failing_watch_reports_once_without_comment_spam(self):
        self.merge(20, {"apps/pve-exporter/values.yaml": "1"}, {"apps/pve-exporter/values.yaml": "2"})
        self.states.clear()  # argocd_app_info missing
        with mock.patch.object(sys, "argv", ["soc_agent.py", "--watch"]), mock.patch("sys.stderr"):
            self.assertEqual(s.main(), 1)
            self.assertEqual(s.main(), 1)
        failures = [i for i in self.gh.issues.values() if s.FAILURE_LABEL in [n["name"] for n in i["labels"]]]
        self.assertEqual(len(failures), 1)
        self.assertEqual(self.gh.comments, [])


# ---------------------------------------------------------------- escalation state


class EscalationTest(AgentTest):
    def test_exposed_critical_cves_escalate_once_per_14_days(self):
        today = dt.date(2026, 12, 3)
        escalated = {"CVE-OLD": "2026-11-01", "CVE-RECENT": "2026-12-01"}
        new = s.new_exposed_criticals({"CVE-OLD", "CVE-RECENT", "CVE-NEW"}, escalated, today)
        self.assertEqual(new, {"CVE-OLD", "CVE-NEW"})

    def test_state_forgets_cves_that_are_gone(self):
        today = dt.date(2026, 12, 3)
        s.save_escalated({"CVE-GONE": "2026-11-30", "CVE-KEPT": "2026-12-01"}, {"CVE-NEW"},
                         {"CVE-KEPT", "CVE-NEW"}, today)
        self.assertEqual(s.load_escalated(), {"CVE-KEPT": "2026-12-01", "CVE-NEW": "2026-12-03"})

    def test_missing_or_broken_state_means_nothing_escalated(self):
        self.assertEqual(s.load_escalated(), {})
        with open(s.ESCALATED_CVES, "w") as f:
            f.write("{broken")
        self.assertEqual(s.load_escalated(), {})


if __name__ == "__main__":
    unittest.main()
