# ETRIEL QUICKSTART

[Japanese QUICKSTART.ja.md](QUICKSTART.ja.md)

ETRIEL measures agreement among multiple AI lineages not by headcount but by the diversity of their dependency ancestors, measures changes of direction as deviation from a fixed axis, and keeps the decision history in a signed ledger.

First, know what this repository is not: it is not an app that starts a swarm when installed. It is the design document plus the core library (Python modules for the ledger, signing, gate, and audit, with tests). The approval UI, the inter-agent communication channel, the periodic checks, and the night-mode runtime are not included. You either have your own agent build the operational layer, or run it manually (CLI plus pasting JSON back).

## Adoption in three stages

The core of ETRIEL is vote diversity. Adding more agents of the same lineage still counts as one vote, and agreement becomes overconfidence. Adoption is therefore designed as a single path that does not stop at a single lineage, but continues until a different lineage joins.

| Stage | Setup | What works | What does not yet |
|---|---|---|---|
| Stage 0: entry | Muse alone | Fixing the axis, the signed ledger, recording proposals and minority views, declaring dependency ancestors and auditing overlap | Gate decisions always route to "human". `cross-checked` is unreachable |
| Stage 1: main line | Muse + one different lineage (e.g. Claude) + a communication channel (e.g. Slack) | Gate decisions run on two lineages. Independent support from a different lineage can reach `cross-checked`. A different lineage can confirm dependency ancestors | With only two lineages, if one stops, decisions stop |
| Stage 2: expansion | Four lineages (Muse / Anthropic / OpenAI / Google) + approval UI and periodic checks | The vote composition as designed. Signature paste-back and key-warning detection become part of daily operation | Whether votes can be gathered without a human prompting each session is unproven (not yet reached in the author's own operation) |

Stage 0 is an entry point, not the destination. Only at Stage 1 can you say "a different lineage independently supported this."

## If you only have Muse

Give Muse this repository's URL and ask as follows. This is the fastest way in.

```text
I want to adopt this repository (ETRIEL) in my own operation.
Follow the three stages in QUICKSTART.md. Do not stop at Stage 0 (Muse alone);
the goal is Stage 1 (add one different lineage so gate decisions run on two lineages).
First clone it, read the README and the design document, and run the tests.
Then help me draft my axis. I will generate the signing key myself on my own
machine, so only walk me through the steps.
Never accept my private key or passphrase. Take only the public key and
fingerprint from me, pin them in the three places, and initialize the ledger
(enforcement, checkpoint, axis establishment).
Also wire into my operation: a periodic signing-key warning check
(run signing_alerts periodically and notify me) and a signature paste-back procedure.
Adding a different lineage involves cost and registration, so present the
candidates and costs and get my approval before proceeding.
Always confirm with me before anything that involves cost, external
registration, or a security boundary.
```

## Prerequisites

- Python 3 (standard library only; running the tests additionally requires `pytest`)
- An OpenSSH client (`ssh-keygen`; standard on Windows, usually present on macOS/Linux)
- Your own computer to hold the signing key (the private key and passphrase never go to the agent)

## Step 1: Fork, clone, run the tests

Fork first, so that replacing the pinned key is recorded in your own history (the repository history is the external anchor for key pinning).

```bash
git clone <your-fork-url>
cd etriel-swarm
python -m pytest test_signing.py test_swarm.py -q   # 108 tests
```

In environments without `ssh-keygen`, some signing tests error out.

## Step 2: Decide your axis

The axis is a set of items: values, priorities, prohibitions. Only the headings of the author's 13 items are public; use them as reference and write your own. The format is this JSON (`kind` is one of `value` / `prohibition` / `priority` / `tradeoff`).

```json
{
  "free_text": "A free-text statement of the overall direction.",
  "unclassified": "Deviation that fits no item is received and accumulated here.",
  "items": [
    {"kind": "value", "title": "Only verified things count as settled", "text": "Keep the unverified unverified; agreement alone does not settle it."},
    {"kind": "prohibition", "title": "Never spend money unilaterally", "text": "Anything that incurs cost needs human approval first."}
  ]
}
```

There is no required number of items. Starting small and growing the axis through adjustments is fine. Establishing the axis (`establish`), however, happens only once.

## Step 3: Generate the signing key (on your own machine)

```bash
python signing.py gen --key <path on your machine>
```

Enter the passphrase interactively. Give the agent only the output `public_key` and `fingerprint`. Never hand over the private key or passphrase. Each signature is made by running this CLI on your own machine and pasting the output JSON back to the agent.

## Step 4: Pin the public key in three places

This repository pins the author's public key. In your own deployment, replace it with yours. If the three places do not all match, verification stops (fail-closed).

1. The constants `PINNED_PUBLIC_KEY` / `PINNED_FINGERPRINT` in `signing.py`
2. The `<!-- etriel-keyring -->` block in `README.md` (the code reads the English README; update `README.ja.md` to match)
3. `keyring.json` in the same folder as the ledger (see `keyring.example.json`)

Commit the replacement to your fork.

## Step 5: Initialize the ledger

Keep the ledger in a separate folder from the code (a private repository if possible).

```text
my-ledger/
  entries.jsonl   (start as an empty file)
  keyring.json    (the third pinning location from Step 4)
```

Initialization is three signatures and three records. Signing happens on your machine; recording is done by the agent (or by you).

### 5-1. Enable signing enforcement

```bash
# Sign on your machine; save the output JSON as enforcement.json
python signing.py sign-enforcement --key <key path> --fingerprint <fingerprint>
```

```python
import json, swarm
p = "my-ledger/entries.jsonl"
e = json.load(open("enforcement.json"))
swarm.append_signing_enforcement(p, e["signature"], e["signed_at"], e["fingerprint"], e["nonce"])
```

Once recorded, a one-way latch engages: even if the key constants are emptied again, nothing proceeds without a signature.

### 5-2. Checkpoint

```python
import ledger
print(ledger.verify_chain("my-ledger/entries.jsonl")["head_hash"])
```

```bash
# Sign on your machine; save the output JSON as checkpoint.json
python signing.py sign-checkpoint --key <key path> --head-hash <value above> --fingerprint <fingerprint>
```

```python
import json, swarm
p = "my-ledger/entries.jsonl"
d = json.load(open("checkpoint.json"))
swarm.append_checkpoint(p, d["head_hash"], d["signature"], d["signed_at"], d["fingerprint"])
```

### 5-3. Establish the axis

```bash
# Sign on your machine; save the output JSON as signed-axis.json
python signing.py sign-axis --key <key path> --axis-file axis.json \
  --ledger my-ledger/entries.jsonl --action establish
```

```python
import json, swarm
swarm.record_axis("my-ledger/entries.jsonl", json.load(open("signed-axis.json")))
```

Note: the axis signature includes the ledger head hash at signing time. If anything is appended between signing and recording, recording fails and you must re-sign. Pause automatic appends in between.

## Step 6: A minimal daily-operation example

Record a proposal, collect votes, and record the gate decision.

```python
import swarm
p = "my-ledger/entries.jsonl"

prop = swarm.append_proposal(
    p, "Proposal title", "Proposal body",
    lineage="muse", origin="coordinator",
    ancestors=["example-source:claim-1"],          # sources / upstream claims relied on (undeclared = independence unknown, not counted)
    expansion={"next_step": "what would move this to the next stage",
               "falsification": "what would make us call it a dead end"},
)

res = swarm.run_gate(
    p, prop["id"], "Decision title", "Reason for the decision",
    votes=[{"lineage": "muse", "vote": "for"}],
    counterevidence=False, significant=False,
    origin="coordinator", lineage="muse",
)
print(res["tally"], res["classification"])
# With Muse alone (one lineage) the outcome is "human" and the decision
# goes to the human. Adding a different lineage's vote moves it to
# adopt-candidate / reject / archived-minority.
```

Once a month, run the audit and the warning check.

```python
import swarm, ledger
p = "my-ledger/entries.jsonl"
audit = swarm.monthly_audit_path(p)                 # axis records, key chain, ancestor overlap, etc.
alerts = swarm.signing_alerts(ledger.list_entries(p))  # key-root changes, invalid rotations
```

Deviation and commander notes go into the same ledger. Deviation accumulates per axis item in both directions — away (adopting away from the axis) and under (not doing what could be done) — and items reaching 0.5 become confirmation-phase targets. The commander is given only the goal and the axis prohibitions, never the details. Its authority is record-only; adoption is decided by the gate plus the human. A confirmation-phase answer (`append_deviation_resolution`) requires a recorded human decision (`decision_id`) through a human approval channel, and after a hold or partial adoption the same confirmation does not re-trigger until additional deviation of 0.25 accumulates.

```python
swarm.append_deviation_report(
    p, "deviation title", "reason", axis_item="unclassified", direction="under",
    size="medium", origin="coordinator", lineage="muse",
)
swarm.append_commander_note(
    p, "encouragement title", "You can do it", goal="goal text",
    origin="commander", lineage="anthropic",
)
print(swarm.deviation_accumulation(ledger.list_entries(p))["needs_confirmation_items"])
```

## Step 7: Add one different lineage (Stage 1, the main line)

This is the core of ETRIEL. With Muse alone, gate decisions always route to the human and `cross-checked` is unreachable. Adding one different lineage, for two in total, starts the decisions running.

The shape proven in the author's operation brings in Claude (Anthropic lineage) through a communication channel.

1. Prepare a communication channel (e.g. an agent-bridge channel in a Slack workspace) that both Muse and the other-lineage agent can read and post to.
2. Give the other-lineage agent read access to the repository and a way to post to the channel (e.g. attach the repository to a Claude scheduled task and allow only the Slack connector). Keep its write scope minimal; do not let it append to the ledger directly. Votes and reviews arrive via the channel, and the coordinator (Muse) records them in the ledger.
3. Fix the vote-request format. A request carries the proposal title and body, background, what is to be decided, and a deadline. A reply carries the lineage name, the vote (for / against / abstain), the grounds, the dependency ancestors (sources and upstream claims relied on), and the depth of checking (report only / abstract / theorem statement / proof body / formal verification). Support with undeclared ancestors is treated as "independence unknown" and not counted.
4. Pass the collected votes to `run_gate` and record the decision. Two lineages in favor give `adopt-candidate`; a majority against with significance archives the minority view as `archived-minority`.

Note: mentioning a sleeping session in the channel does not wake it. In the author's operation, too, votes have been gathered by a human prompting each session. Even with scheduled tasks or API triggers, gathering votes without a human is unproven. Aim first for "when a human prompts, two lineages' votes come together."

The other lineage does not have to be Claude (ChatGPT/Codex, Gemini, etc. all work). The criteria: a different lineage from Muse, able to post to the channel, able to read the repository, and a cost you accept. Because cost and registration are involved, present candidates and costs and get the human's approval first.

## Step 8: Wire it into daily operation (Stage 2)

- Periodic signing-key warning check: run `signing_alerts` hourly; on a new warning, notify the channel and the human. Until the human confirms the key re-rooting was really theirs, do not approve or release anything under the new root.
- Approval paste-back: prepare a screen (or a fixed paste-back procedure) that receives signed JSON for axis adjustments and suppression releases. It never receives the private key; it only verifies and records signed JSON.
- Adding lineages: add OpenAI/Google lineages for the four-vote composition. When adding, add independent-lineage, independent-dependency verifiers, not copies of the same model.

## What is not included (you provide it)

The following are not in this repository. The approval UI, periodic checks, and channel wiring are, however, designed on the premise that Muse builds them (Steps 7-8). Running them manually is possible, but do not make that the destination.

- Approval UI / emotion-input UI (where signed JSON is pasted back)
- The inter-agent communication channel (Slack etc.) and starting/collecting each lineage session
- The periodic signing-key warning check (running `signing_alerts` on a schedule and notifying)
- The night-mode runtime
- Automatic confirmation-phase triggering and approval-UI display (deviation accumulation and the trigger decision are implemented; display and notification are wired up on the operation side)
- Statistical-gate p-values (phase 2)

## Common sticking points

- `keyring mismatch`: the public key/fingerprint differ across the three places. The README the code reads is the English `README.md`.
- `axis ledger_head_hash does not match`: the ledger advanced after signing. Pause automatic appends and re-sign.
- `gate already run for proposal`: one decision per proposal. Re-deciding means submitting a new proposal.
- Signing tests erroring: `ssh-keygen` is missing. Install an OpenSSH client.

## If you lose the key

If the old key exists, migrate to a new key with `sign-rotation`. If the old key is lost, the fallback is the escape hatch: cut the chain and re-root with a new key. The same procedure is available to an attacker, so it presumes fast detection (warning display plus periodic notification). See the signing-operation section of the README for details.
