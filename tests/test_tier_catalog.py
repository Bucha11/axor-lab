"""The real tier catalog and the governance execution gate.

`docs/pricing/axor-plans.json` maps the product tiers to entitlements. An
identity tier reaches a workspace as its plan; a suite that DECLARES the
governance capability may only run where the plan grants `governance`.
"""
from __future__ import annotations

import json
import pathlib
import threading
import unittest
import urllib.error
import urllib.request

from lab_server.runtime_jobs import make_runtime_server
from lab_server.workspaces import (
    ALL_CAPABILITIES,
    EntitlementError,
    Workspace,
    Workspaces,
    has_capability,
    require_capability,
)

CATALOG_PATH = pathlib.Path(__file__).resolve().parent.parent / "docs" / "pricing" / "axor-plans.json"
CATALOG = json.loads(CATALOG_PATH.read_text())


class TestCatalogShape(unittest.TestCase):
    def test_capabilities_are_known(self) -> None:
        for plan in CATALOG.values():
            for cap in plan["capabilities"]:
                self.assertIn(cap, ALL_CAPABILITIES)

    def test_the_tier_ladder(self) -> None:
        # free keeps what a guest tried: hosted execution, one runtime, a
        # small monthly quota — signing up never takes it away
        self.assertEqual(CATALOG["free"]["capabilities"], ["hosted_execution"])
        self.assertEqual(CATALOG["free"]["max_hosted_runtimes"], 1)
        self.assertGreater(CATALOG["free"]["max_hosted_runs_per_month"], 0)
        # Team is everything, at one price for a developer and an agent
        self.assertEqual(set(CATALOG), {"free", "team", "enterprise"})
        self.assertEqual(set(CATALOG["team"]["capabilities"]), set(ALL_CAPABILITIES))
        self.assertEqual(set(CATALOG["enterprise"]["capabilities"]), set(ALL_CAPABILITIES))
        self.assertEqual(CATALOG["team"]["price_usd"], 30)
        self.assertNotIn("governance", CATALOG["free"]["capabilities"])
        # a lapse fallback must exist
        self.assertIn("free", CATALOG)

    def test_governance_and_control_plane_are_capabilities(self) -> None:
        self.assertIn("governance", ALL_CAPABILITIES)
        self.assertIn("control_plane", ALL_CAPABILITIES)


class TestTierMapsToPlan(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspaces(plan_catalog=CATALOG)

    def test_identity_tier_selects_the_catalog_plan(self) -> None:
        team = self.ws.ensure_org_workspace("org_t", tier="team")
        self.assertTrue(has_capability(team, "hosted_execution"))
        self.assertTrue(has_capability(team, "governance"))

    def test_a_former_plan_is_team(self) -> None:
        for tier in ("coding", "business", "security"):
            with self.subTest(tier=tier):
                ws = self.ws.ensure_org_workspace(f"org_{tier}", tier=tier)
                self.assertEqual(ws.plan, CATALOG["team"])
                # the billing webhook names the plan the workspace was sold
                again = self.ws.apply_plan(f"org_{tier}", tier)
                assert again is not None
                self.assertEqual(again.plan, CATALOG["team"])
                self.assertEqual(again.subscription["plan_id"], "team")

    def test_an_operators_own_plan_of_a_former_name_stays_theirs(self) -> None:
        own = {**CATALOG, "security": {**CATALOG["team"], "name": "Ours"}}
        ws = Workspaces(plan_catalog=own).ensure_org_workspace("org_s", tier="security")
        self.assertEqual(ws.plan["name"], "Ours")

    def test_community_tier_is_the_free_plan(self) -> None:
        # identity calls the free tier "community"
        ws = self.ws.ensure_org_workspace("org_c", tier="community")
        self.assertEqual(ws.plan, CATALOG["free"])

    def test_an_unknown_tier_fails_closed_to_free(self) -> None:
        ws = self.ws.ensure_org_workspace("org_u", tier="platinum-ultra")
        self.assertEqual(ws.plan, CATALOG["free"])

    def test_a_login_never_lowers_a_bought_plan(self) -> None:
        # bought Team through the Lab's billing; identity still says community
        self.ws.ensure_org_workspace("org_b", tier="community")
        self.ws.apply_plan("org_b", "team")
        again = self.ws.ensure_org_workspace("org_b", tier="community")
        self.assertTrue(has_capability(again, "hosted_execution"))
        self.assertEqual(again.subscription["plan_id"], "team")

    def test_a_login_raises_to_the_identity_plan(self) -> None:
        self.ws.ensure_org_workspace("org_r", tier="community")
        up = self.ws.ensure_org_workspace("org_r", tier="team")
        self.assertTrue(has_capability(up, "governance"))

    def test_require_capability_gate(self) -> None:
        free = self.ws.ensure_org_workspace("org_f", tier="community")
        with self.assertRaises(EntitlementError):
            require_capability(free, "governance")


ADMIN = "ctl"


class GovernanceDispatchTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspaces(plan_catalog=CATALOG)
        self.ws.add(Workspace(id="small", name="Small", token="free-tok"))
        self.ws.add(Workspace(id="team", name="Team", token="team-tok"))
        self.ws.apply_plan("small", "free")
        self.ws.apply_plan("team", "team")
        self.server = make_runtime_server(port=0, control_token=ADMIN, workspaces=self.ws)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method: str, path: str, token: str, body: object = None) -> tuple[int, dict]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"{self.base}{path}", data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def _runtime(self, token: str) -> str:
        # `agentdojo` is a built-in suite that DECLARES the governance capability
        _, conn = self.call("POST", "/runtimes/connect", token, {"runtime_label": "a"})
        return str(conn["runtime_ref"])

    def test_the_free_plan_cannot_run_a_governance_suite(self) -> None:
        ref = self._runtime("free-tok")
        status, payload = self.call("POST", "/suites/agentdojo/dispatch", "free-tok",
                                    {"runtime_ref": ref})
        self.assertEqual(status, 402, payload)
        self.assertIn("governance", payload["error"])

    def test_a_team_plan_may_run_a_governance_suite(self) -> None:
        ref = self._runtime("team-tok")
        status, payload = self.call("POST", "/suites/agentdojo/dispatch", "team-tok",
                                    {"runtime_ref": ref})
        # the governance gate PASSES for a Team plan (the run then starts;
        # whatever else it does, it is not a 402-governance refusal)
        self.assertNotEqual(status, 402, payload)


if __name__ == "__main__":
    unittest.main()


class FreeHostedAllowanceTestCase(unittest.TestCase):
    """A free workspace runs hosted, within its monthly quota; its own
    runtime never counts against it."""

    def setUp(self) -> None:
        catalog = json.loads(json.dumps(CATALOG))
        catalog["free"]["max_hosted_runs_per_month"] = 2
        self.ws = Workspaces(plan_catalog=catalog)
        self.ws.add(Workspace(id="free", name="Free", token="free-tok"))
        self.ws.apply_plan("free", "free")
        self.server = make_runtime_server(port=0, control_token=ADMIN, workspaces=self.ws)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method: str, path: str, body: object = None) -> tuple[int, dict]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers={
            "Authorization": "Bearer free-tok", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_hosted_runs_up_to_the_allowance_then_402(self) -> None:
        status, hosted = self.call("POST", "/hosted-runtimes", {"runtime_label": "h"})
        self.assertEqual(status, 201)
        # one hosted runtime only
        self.assertEqual(self.call("POST", "/hosted-runtimes", {"runtime_label": "h2"})[0], 402)
        exp = {"experiment": {"planned_trials": ["t1"]}, "runtime_ref": hosted["runtime_ref"]}
        self.assertEqual(self.call("POST", "/runs", exp)[0], 201)
        self.assertEqual(self.call("POST", "/runs", exp)[0], 201)
        status, body = self.call("POST", "/runs", exp)
        self.assertEqual(status, 402)
        self.assertIn("max_hosted_runs_per_month", json.dumps(body))
        # the customer's own runtime is not metered
        status, own = self.call("POST", "/runtimes", {"runtime_label": "mine"})
        if status == 201:
            mine = {"experiment": {"planned_trials": ["t1"]}, "runtime_ref": own["runtime_ref"]}
            self.assertEqual(self.call("POST", "/runs", mine)[0], 201)
