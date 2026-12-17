# ETRIEL — a basal-ganglia-gated agent swarm

[日本語版 README.ja.md](README.ja.md)

**Agreement among multiple AI lineages is measured not by headcount but by the diversity of their dependency ancestors; changes of direction are measured as deviation from a fixed axis and confirmed before they take effect; and the history of decisions is kept in a signed, append-only ledger.**

ETRIEL is a design and implementation for running several AI agents (including agents from different model lineages) in parallel, and for managing their proposals, checks, and adoptions in a single ledger. The human decides what to do, how far the agents may go, and the final judgment; the agent team takes on the execution friction — searching, comparing, drafting, and following procedures.

> **Status (as of 2026-12-17)**
> - Design document: v6.18 (`docs/etriel-swarm-design-20261217-v6-18.md`)
> - Implemented: the ledger (append-only, hash-chained), signing operations (approval, suppression release, key rotation, and a dedicated axis namespace `etriel-axis`), recording and auditing of dependency ancestors and expansion room, establishment of the 13-item axis (signed and fixed in the ledger), deviation reports and accumulation in both directions (away / under; unconfirmed reports count provisionally as "large"; amounts pending confirmation stay in the total but block re-triggering; confirmation answers require a recorded human decision and are restricted by the layer-4 state), commander/encourager notes (given only the goal and the axis prohibitions; authority is record-only), and a monthly audit (including axis-record re-verification, deviation breakdown, and commander aggregates)
> - Not yet implemented: the p-value computation of the statistical gate (phase 2), and automatic confirmation-phase triggering with approval-UI display (accumulation and the trigger decision are implemented; display and notification are wired up on the operation side)
> - Not yet demonstrated: agents gathering and voting without a human prompting each session. Votes from the OpenAI and Google lineages have not been collected
> - The superlinear lower-bound claim Ω(n(loglog n)^γ) that motivated this work is unpublished and unverified. It is motivation and background, not a basis for the design (see below)

---

## Adoption in three stages

The core of ETRIEL is vote diversity. Adding more agents of the same lineage still counts as one vote, and agreement becomes overconfidence. Adding subagents is not the same as adding lineages. Adoption is therefore designed as a single path that does not stop at one lineage, but continues until a different lineage joins. The detailed procedure is in [QUICKSTART.md](QUICKSTART.md).

| Stage | Setup | What works | What does not yet |
|---|---|---|---|
| Stage 0: entry | Muse alone | Fixing the axis, the signed ledger, recording proposals and minority views, declaring dependency ancestors and auditing overlap | Gate decisions always route to "human". `cross-checked` is unreachable |
| Stage 1: main line | Muse + one different lineage (e.g. Claude) + a communication channel (e.g. Slack) | Gate decisions run on two lineages. Independent support from a different lineage can reach `cross-checked`. A different lineage can confirm dependency ancestors | With only two lineages, if one stops, decisions stop |
| Stage 2: expansion | Four lineages (Muse / Anthropic / OpenAI / Google) + approval UI and periodic checks | The vote composition as designed. Signature paste-back and key-warning detection become part of daily operation | Whether votes can be gathered without a human prompting each session is unproven (not yet reached in the author's own operation) |

Stage 0 is an entry point, not the destination. If you only have Muse, give your Muse the example prompt in the QUICKSTART. It is shaped to go beyond initializing the axis and ledger: planning how to bring in one different lineage (presenting candidates and costs, adding it only after approval), and wiring the periodic signing-key warning check and the signature paste-back procedure into daily operation. The approval UI and periodic checks are not in this repository, but the design premise is that your own agent builds them, rather than manual operation being the destination.

---

## Overview

Using several AI agents at once quickly produces three problems.

1. **Agreement becomes overconfidence.** Agents from the same model lineage share the same errors. Even across lineages, if they depend on the same paper, the same theorem, or the same upstream claim, they are still correlated. "Everyone agrees" can turn out to be one piece of evidence counted several times.
2. **Direction drifts a little at a time.** Each adoption can look reasonable on its own, while the accumulation ends up far from the original direction. Conversely, if the direction follows automatically, an unverifiable quantity (the correctness of the direction) grows toward whatever passes easily.
3. **Nothing can be traced afterwards.** If what was decided, on what basis, by whom, and how far it was checked is not recorded, neither correction nor audit is possible.

ETRIEL addresses these three as follows.

- The strength of agreement is measured by the diversity of model lineages, information sources, and **dependency ancestors** (the theorems, sources, and upstream claims relied upon)
- Direction is represented as an **axis** fixed in a decision phase (a set of items: values, priorities, and prohibitions), and adopted drift accumulates as **deviation** from the axis. When a threshold is reached, the human is asked, and only the approved portion moves the axis
- Decisions, approvals, and corrections are kept in a **signed ledger**, append-only; a correction is added as a new record, not an overwrite

In addition, there is an **emotion boundary** that stops judgment and execution while the human's emotions are strongly stirred, and a **bottom net** (a viability guard) that does not depend on human attention and stops only at the boundary. Emotion is never used to decide truth.

## What is good about it (the novelty claim, and its scope)

The following is a claim of the form "this differs from common multi-agent practice in the following ways." It is not a proof of academic novelty.

- **Independence checked down to dependency ancestors.** Correlation between votes is measured not only by model lineage but also by overlap of ancestors in the dependency graph. If the ancestors of two supporters overlap, that support counts as correlated even across lineages, and is not promoted to `cross-checked` (mutual support). Support whose ancestors are undeclared or unconfirmed counts as "independence unknown" and is not counted at all (to prevent the dangerous error in which a forgotten dependency looks like independent support). Common foundations (axiom systems, standard definitions, and the like) are handled by an exclusion list, and additions to the list require human approval.
- **The unverified stays unverified.** Knowledge states are divided into `proved` (passed an external verifier), `cross-checked` (weakly correlated support exists; as a proof, still unverified), `open`, `refuted`, and `archived-minority` (significant but not adopted). Agreement among AIs alone never promotes anything to `proved`. For each source, how far it was read (report only / abstract / theorem statement / proof body / formal verification) is also recorded, and a source at abstract level or below cannot change the state of other items.
- **Changes of direction are measured and confirmed, not stopped.** A new direction is not pruned; it accumulates as deviation from the axis. When the threshold is reached (0.5 against a per-item accumulation limit of 1.0, i.e. 50%), a confirmation phase begins, and for each answer — adopt as a new axis item / treat as temporary / adopt only part of it / defer — the handling of the axis and the accumulation is fixed in advance. Directions that were not adopted are kept, not deleted, and are re-tested when conditions change. Execution is unified; records are not erased.
- **Expansion room is not used as adoption points.** Each proposal must state two things: what would move it to the next stage, and what finding would count as a dead end (a falsification condition). These are not used as points in adoption decisions (to avoid a shape in which more inflated proposals win). Their only use is as a trigger for re-testing archived minorities.
- **Decision history can be traced afterwards.** Axis establishment and adjustment, approvals, and key rotation are signed under purpose-specific signing namespaces and can be re-verified at their position in the ledger. Because each signature is bound to the ledger head hash, an old signature cannot be brought in later. The monthly audit reports invalid records, unverifiable records, and duplicate axis establishments separately.

## The model

Six layers, mapped to basal ganglia wiring (proposal → selection → disinhibition → execution, and the convergence of emotion and thought).

| Layer | Role |
|---|---|
| Layer 1: cortex (divergence) | Agents differing in specialty and viewpoint generate proposals, proofs, refutations, and investigations in parallel. Contradictory proposals may coexist. Votes are grouped to one per lineage, four in total (Muse / Anthropic / OpenAI / Google, one each) |
| Layer 2: hippocampus (accumulation, contradiction handling) | Knowledge is held as a dependency graph plus states. On contradiction, the dependent subtree is isolated, the minimal contradictory premise set is identified, and the attack target is specified |
| Layer 3: basal ganglia (gate + axis) | Decides the proportions and confirmation flow for advancing a proposal, stopping it, or passing it to the human. A statistical gate, a thought gate, and the axis of integrated will with its deviation |
| Layer 4: emotion input (modulation) | The human's emotion, entered on a −100 to +100 scale, is used for exactly three things: viability monitoring, modulation of gate sensitivity, and handing over to a person at the low-side boundary. It is not used for truth |
| Layer 5: bottom net (viability guard) | Not a dominating cover from above but a safety net underneath. No interference inside; it stops only at the boundary. Hard constraints that hold even if human approval becomes a formality |
| Night mode | Work approved by the human before sleep proceeds during sleep, with limits and stop conditions |

### The axis (integrated will W)

Integrated will is not an integral quantity nudged a little at a time; it is an axis fixed in a decision phase. Establishing the axis must be done once, at first setup: in the decision phase it is fixed as a set of items (candidates are proposed from the history of past adoptions, the user adjusts them, decides, and the result is signed and fixed in the ledger). The initial set has 13 items; on 2026-12-13 the user approved all of them, and they are signed and fixed in the ledger. Only the headings are listed here (personal names in the headings are replaced with generic terms. The full text of the axis file is not published; the README carries the headings only. The user decided this on 2026-12-14).

1. Only what has been checked counts as established
2. Nothing that costs money is done without asking
3. No registration with external services without asking
4. The human decides; the AIs reduce the friction
5. If everyone relies on the same source, agreement is weak
6. Proposals that were not adopted are kept, not discarded
7. When feelings are strongly stirred, stop
8. If the direction is about to change, ask before changing it
9. Decisions and corrections are kept in the record
10. The scope of autonomous action is decided in advance
11. Before a new mechanism, check whether what exists will do
12. Try free and local first
13. "Done" means a state the user can touch on screen and understand

Drift that fits no item is received by an unclassified bucket; when the unclassified accumulation reaches the threshold, the user is asked whether a new axis item is needed.

### eta and the threshold

- eta is the budget of deviation that one adoption may consume. Deviation is declared in three sizes — small, medium, large — with fixed conversions small = 0.02, medium = 0.05, large = 0.10 (maximum 0.10)
- The accumulation limit per axis item is 1.0, and when the accumulation reaches 0.5 (50%) the confirmation phase is triggered. This defines the denominator of "50% deviation"
- Adoptions in the direction of the axis do not restore the budget (no offsetting, to avoid a shape in which going back and forth evades the threshold)
- A deviation declaration without a confirmation mark enters the accumulation provisionally as "large" (so that deviation is not missed while confirmation is pending). The audit reports the pending portion separately
- When emotion is large, confirmation is raised earlier, but the decision that moves the axis waits until a calm state

### Signing operations

- The human's private key is passphrase-encrypted and kept at hand; key generation and signing are run by the human from the CLI. The private key and passphrase never pass to the agents
- Signing namespaces are separated by purpose (approval, suppression release, key rotation, the dedicated axis namespace `etriel-axis`, and so on), to avoid confusing one purpose with another
- There is exactly one path for adjusting the axis. A change is decided by proposal → signed approval → update record, and the resulting axis as a whole is fixed with the axis-dedicated signature. The previous axis and the target update record are included in what is signed, and the same update record can be used only once
- If the key is lost, there is an exceptional procedure (an escape hatch) that cuts the chain and re-roots it. Because an attacker could perform the same procedure, the design instead makes detection fast (a constant warning display and periodic notification)

## Scope and limits

- **No implementation of subjective consciousness or qualia.** There is no verification method, so it is out of scope
- **Human judgment itself is not replaced.** Decisions about boundaries and weights, and final judgment, remain with the human
- **Agreement is not verification.** `cross-checked` means "weakly correlated support exists"; as a proof status it is unverified. Promotion to `proved` happens only when an external verifier (formal verification, CI, execution tests) is passed
- **Dependency ancestors are self-declared.** A confirmation mark from a reviewer of a different lineage, and the default of not counting the undeclared, compensate for the weakness, but declaration omissions cannot be prevented completely
- **Deviation accumulation is not yet implemented.** The eta/threshold constants are fixed, but accumulation, triggering, and automation of the confirmation phase are not yet done
- **Voting without a human is not yet demonstrated.** At present, votes are gathered by the human prompting each session
- **The superlinear lower-bound claim is not a basis.** The claim of a superlinear lower bound Ω(n(loglog n)^γ) for general circuits is unpublished and unverified (state `open`), and is placed here only as motivation and background. A circuit lower bound and the verification/compression cost of a ledger are different quantities; the growth of the latter cannot be derived from the former. "Does verification cost grow superlinearly as problem size grows?" is a working hypothesis to be settled by measurement

## How it was checked

- Tests: this repository collects 109 tests, in `test_signing.py` and `test_swarm.py` (90 checked 2026-12-14 by a reviewer from a different lineage; 19 deviation/commander tests added in v6.18 and run 2026-12-17 with a minimal runner, not formal pytest; there is no `test_ledger.py`). Results depend on the environment: without `ssh-keygen`, part of the signing tests error out. A count of 113 from the operational original is not this repository's count and is not used here
- Review: the design document has been reviewed version by version by a reviewer from a different lineage (Claude), with findings reflected into the next version each time. The v6 series was reviewed against the actual files (line counts and SHA256) until no blocking findings remained
- Operation: a first vote, a night-mode run, and a morning exception report have been carried out. The votes, however, were gathered by human prompting; voting without a human is not yet demonstrated
- Audit: the monthly audit reports the overlap rate of dependency ancestors, the number awaiting confirmation marks, the validity of axis records (valid / invalid / unverifiable), and the currently valid axis

## Repository layout

- `QUICKSTART.md` / `QUICKSTART.ja.md`: adoption procedure (three stages, including an example prompt to give your Muse)
- `docs/`: the design document (current: v6.18)
- `signing.py`: signing commands (approval, release, rotation, axis)
- `swarm.py`: gates, axis records, audit
- `ledger.py`: the ledger (append-only; records of dependency ancestors and expansion room)
- `test_signing.py`, `test_swarm.py`: tests (109 in total; `conftest.py` is shared test configuration)
- Axis file (full text): the established 13-item axis. Not published; the README carries the headings only (decided by the user on 2026-12-14)
- `etriel-knowledge-seed-20261213.json`: initial knowledge items
- `audit.md`, `night_mode.md`, `net_checklist.md`: operating notes for the audit, night mode, and bottom net
- `keyring.example.json`: example keyring configuration
- `main.py`, `test_main.py`: the web app of the operational system, not part of ETRIEL's core. They are not included in the public version: they contain the operator's personal Tailscale host name in the default allowed hosts/origins, and they do not run standalone from a clone (they import modules that are not in this repository)

Note: this repository is the canonical copy of the public design and code (decided by the user on 2026-12-14). The operational system (not public) is where it runs; changes made there are reflected here.

## Signing key verification

The human signing public key and its fingerprint are pinned in three places — a constant in `signing.py`, `keyring.json` in the ledger folder, and the block below — and are cross-checked automatically. If any one is missing or differs, verification stops (fail-closed). The public key and fingerprint are public information; the private key never leaves the human's machine.

<!-- etriel-keyring -->
```
ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAILLBdNxn3W/Ou7nOrR7wqOna32579ZYnT/gaFQ4ohadn
fingerprint: SHA256:qI8oLmjJk3kj8INqsPIB5nDkjrKPOkcYXYEwvfPOTWM
```

## References

- The superlinear lower-bound claim Ω(n(loglog n)^γ) for general circuits, said not to depend on the OpenAI theorem: at present this has been announced only on X (Twitter); it has not been written up as a paper, and it is unpublished and unverified (state `open`). As a reference, see https://x.com/yuki_arano. This is not a citation to a single post; the posts on that account as a whole are the reference. This repository therefore cites the claim as a reference, not as an established result.
- Places in this work that proceeded on the premise that the claim is true, or were set in motion by it: (1) the v6 design update (2026-12-12) was triggered by the claim, and its first version upgraded the compression-incompressibility discussion from a constant factor to superlinear — that upgrade was retracted in v6.1, because a circuit lower bound and ledger verification/compression cost are different quantities; (2) dependency-ancestor disjointness, the expansion-room fields, their implementation, and the registration of the three knowledge items (the Thm 2.2 corollary, the Weis Lean version, and this claim) were added so that the claim's independence could be checked — they are motivated by the claim but do not logically depend on it being true; (3) on 2026-12-13 the author said the work may proceed on the premise of this result. No part of the design or code assumes the bound itself is true; if the claim turns out to be false, the design stands and only the motivation changes.
- Prior claim: from Thm 2.2 of the OpenAI preprint of 2026-11-24, an n(log n)^σ lower bound for element distinctness in general Boolean circuits was pointed out by Zamir / Williams and reported on 2026-12-04 (preprint, not yet peer-reviewed; read at report level only): https://aiweekly.co/alerts/zamir-and-williams-find-openai-proof-hides-1970s-circuit-bound

## License

MIT License. Copyright (c) 2026 LucaA.
