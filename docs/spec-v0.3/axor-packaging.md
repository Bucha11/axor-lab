# Axor — Packaging (v2) — SINGLE SOURCE OF TRUTH

Canonical for plan names, prices, what each plan includes, and what is counted. Where `lab-economics.md`, `cp-monetization.md`, `spec-lab.md`, or any mock disagree with this file, **this file wins**. Those docs describe *why*; this one fixes *what and how much*. The Control Plane's code carries the same numbers (`axor_backend/ee/pricing.py`, `ee/license.py`).

---

## 0. The frame

> **Your team's agents, from the IDE to production. Run them freely. Stay in control.**

People orchestrate agents however they like: one in a terminal, a swarm, a factory, their own agents in production. Axor is the layer under all of them that keeps them safe, and the Lab is where a policy is tested before it is trusted. One product, one account, one license, one price — the Lab and the Control Plane are not sold apart.

## 1. The plans

| Plan | Price | What it is |
|---|---|---|
| **Free** (`community`; `free` in the Lab's catalog) | **$0** | up to 3 developers with one agent family (Claude Code, Codex or Qwen Code) · 1 production agent operated from the plane · 1 team runner · agent trees, swarms and factories · all safety · the whole Lab locally, and hosted: 1 runtime, 50 runs a month · runs kept 7 days |
| **Team** (`team`) | **$30 a month per developer whose agents ran, and $30 per production agent** | everything: any number of developers, agents and runners, agent families together, team memory, one policy, who may do what, single sign-on and SCIM, the full audit trail, scheduled regression tests, alert routing · the Lab hosted without a run limit, the org's private registry, governance suites · runs kept 90 days |
| **Enterprise** (`enterprise`) | **from $30k / year, by contract** | Team, plus the signed compliance pack, legal hold, retention of choice, and price and support agreed |

No base fee and nothing "included": the first developer and the first production agent cost the same as the tenth. 5 developers are $150; 10 developers and 3 agents are $390.

## 2. What is counted

- **A developer** is someone whose coding agents reported in the month, counted once however many sessions, trees, swarms or factories they ran. The Control Plane learns it from the profile each coding session posts about itself (an opaque hashed id, never an address).
- **A production agent** is counted at the month's peak.
- **Not counted:** people who only watch or approve; an agent inside a tree, a swarm or a factory; runners; sessions and repositories; Lab runs; EvidenceCases (counting them makes people avoid creating them).
- **Models are the customer's own** subscriptions and keys. Axor does not resell tokens.

## 3. Hosted and self-hosted

The same plans at the same price. A self-hosted install carries a signed license checked offline, so it works with no internet access. Usage limits of the hosted Lab live in the plan catalog, not in the license.

## 4. One license for both

The Ed25519-signed, offline-verifiable file of `cp-monetization.md` §4:

```json
{
  "organization": "acme",
  "workspace_tier": "team",
  "governed_node_ceiling": 0,
  "self_hosted_runner": true,
  "expires_at": "..."
}
```

A ceiling of 0 means every production agent is billed; it is never a limit. Expiry degrades to the free plan's features and never disables safety (Line 1).

**Former plans.** `coding`, `business` and `security` were plans until 2026-12. A license or a subscription for one of them stays valid and reads as `team`.

## 5. Upgrades

Free → Team is self-serve, by card, on the same account. Enterprise is contracted.

## 6. The free / paid line

Free forever: local runs, replay, local regressions, publishing, and every safety feature — gates, taint, EvidenceCase capture — at any size. Paid is what a team needs around it. The trigger is organizational use, never a safety feature.
