# Finding-Code Registry

The consolidated, script-verified list of every finding code each checker in
`idea-decomposer-plugin/skills/idea-decomposer/scripts/` can emit. Codes are
grepped from each script's emission sites (not copied from memory); the
"Derivation" column names the evidence. `(info)` marks an informational code
- excluded from a canary's `must_fire` grading and from `closeout_gate`'s
propagated findings, never a defect signal on its own.

| Checker | Path | Codes | Derivation |
| --- | --- | --- | --- |
| `family_check` | `scripts/family_check.py` | `FAMILY_SOURCE_MISSING`, `FAMILY_LITERAL_CELLS`, `FAMILY_CELL_UNCOVERED`, `FAMILY_EMITTER_MISSING` | grep `FAMILY_[A-Z_]*` emit sites; matches the docstring's FINDING CODES block exactly; confirmed live via `fixtures/canaries/family_check/` (`FAMILY_LITERAL_CELLS`/`FAMILY_CELL_UNCOVERED` fire per its `must_fire` list; `FAMILY_SOURCE_MISSING`/`FAMILY_EMITTER_MISSING` are grep-only) |
| `concurrency_lint` | `scripts/concurrency_lint.py` | `CONC_UNPREDICATED_WRITE`, `CONC_WRITE_UNOBSERVED`, `CONC_DELETE_KEYLESS`, `CONC_CLAIM_NOT_EXCLUSIVE`, `CONC_STALE_USE_AFTER_CLAIM`, `CONC_UNLOCKED_SHARED_MUTATION` | grep `CONC_[A-Z_]*` emit sites; confirmed live via `fixtures/canaries/concurrency_lint/` (all six fire, `exit=1`) |
| `receipt_lint` | `scripts/receipt_lint.py` | `RCPT_BRANCH_NO_RECEIPT`, `RCPT_UNRESOLVED_BRANCH`; `RCPT_REPORT` (info), `RCPT_EXEMPT` (info) | grep `RCPT_[A-Z_]*` emit sites; confirmed live via `fixtures/canaries/receipt_lint/` |
| `requeue_check` | `scripts/requeue_check.py` | `RQ_LEDGER_MISSING`, `RQ_ENTRY_OPEN`, `RQ_ENTRY_STALE`, `RQ_RESOLUTION_UNCITED`, `RQ_L2_RERUN_MISSING` | grep `RQ_[A-Z_]*` emit sites; matches the five-code normative contract exactly - the draft's `RQ_ENTRY_MISSING` folds into `RQ_ENTRY_OPEN`; its `RQ_LEDGER_STALE` and the artifact-missing/predates-trigger halves of `RQ_CITATION_INVALID` fold into `RQ_ENTRY_STALE` (union of citation-staleness and ledger-recency, per orchestration.md's requeue-ledger section); `RQ_CITATION_INVALID`'s resolver-is-implementor half folds into `RQ_RESOLUTION_UNCITED` (a self-certified resolution is an improper close, not a stale one); `RQ_TOKEN_DRIFT` is dropped as out-of-scope for a ledger checker; the draft's local `DECISION_SCOPE_UNKNOWN`/`DECISION_DATE_UNKNOWN` are dropped (orchestration.md assigns `DECISION_*` to the vendored `chain_check`, not to this script); confirmed live via `fixtures/canaries/requeue_check/` (`RQ_ENTRY_OPEN`/`RQ_RESOLUTION_UNCITED`/`RQ_L2_RERUN_MISSING` fire per its `must_fire` list; `RQ_LEDGER_MISSING`/`RQ_ENTRY_STALE` are grep-only) |
| `closeout_gate` | `scripts/closeout_gate.py` | `GATE_CHECKER_MISSING`, `GATE_HASH_MISMATCH`, `GATE_CANARY_SILENT`, `GATE_CODES_DRIFT`, `GATE_RUN_MISSING` | grep `GATE_[A-Z_]*` emit sites; `GATE_DEPTH`/`GATE_TIMEOUT` substring hits are the `CLOSEOUT_GATE_DEPTH`/`CLOSEOUT_GATE_TIMEOUT` env vars, not codes, and are excluded |
| `chain_check` (vendored 0.7.0) | `scripts/chain_check.py` | `SPEC_MISSING`, `SPEC_REV_MISMATCH`, `SPEC_ORPHAN`, `ACCEPT_LINE_MISSING`, `FIT_MISSING`, `UNASSIGNED_NODE`, `UNKNOWN_NODE`, `UNKNOWN_COMPONENT`, `CYCLE`, `DEFERRED_NOT_BACK_EDGE`, `DEFERRED_CLOSES_CYCLE`, `LOGIC_MISSING`, `FEATURE_UNMAPPED`, `ACCEPTANCE_MISSING`, `GOAL_MISSING`, `EXCLUSION_MISSING`, `GLOSSARY_MISSING`, `UNWALKED_NODE`, `SCHEMA_MISSING`, `FLOW_MISSING`, `FLOW_SYNTAX`, `FLOW_PARTICIPANT_UNKNOWN`, `FLOW_EVENT_UNLABELED`, `FLOW_COVERS_MISSING`, `FLOW_COVERS_UNKNOWN`, `SCENARIO_UNCOVERED`, `SM_TABLE_MISSING`, `SM_TABLE_MALFORMED`, `SM_NO_TURN_MODEL`, `SM_NO_ADVANCE`, `FLOW_EVENT_UNKNOWN`, `SM_EVENT_UNFLOWED`, `EDGE_CONTRACT_MISSING`, `CONTRACT_UNDECLARED`, `CONTRACT_UNUSED`, `CONTRACT_EMPTY`, `FLOW_EDGE_UNDECLARED`, `DEPLOY_DEFERRED`, `DECISION_SCOPE_UNKNOWN`, `DECISION_REV_UNAPPLIED`, `ACCEPT_UNLINKED`, `ACCEPT_TEST_MISSING`, `OBSTACLE_QUOTA`, `SM_REMOVAL_UNSPECIFIED`, `RUNTIME_SCENARIO_MISSING`, `COMPOSITION_ROOT_MISSING`, `COMPOSITION_ROOT_MULTIPLE`; `RESULT` (info) | `--help` output cross-checked against grep `['"][A-Z][A-Z0-9_]*[: ]` emit sites - the two agree on all 47 finding codes plus the `RESULT:` trailer; confirmed live via `fixtures/canaries/chain_check/` (`SPEC_MISSING`/`SPEC_REV_MISMATCH`/`SPEC_ORPHAN` fire per its `must_fire` list; the other 44 are grep-only, the two `DEFERRED_*` among them - the canary's `03_components.md` declares no edges at all, so no edge-shaped code can fire there; `tests/test_checkers.py` covers both live) |
| `trace_check` (vendored v0.6) | `scripts/trace_check.py` | `GAP_IMPL`, `GAP_TEST`, `ORPHAN`, `STALE_REV`, `REV_AHEAD`, `SKIPPABLE_GATE`, `UNTRACED_TEST_TREE`, `DEFERRED_ACCEPTANCE`, `DUPLICATE_NODE`; `RESULT` (info) | `--help` lists the first eight; grep of the `(label, items)` emission tuple (source line `("DUPLICATE_NODE", dupes)`) turns up a ninth, `DUPLICATE_NODE`, that neither `--help` nor the module docstring documents - recorded here as what the script actually emits, not what it claims to; confirmed live via `fixtures/canaries/trace_check/` (`GAP_IMPL`/`ORPHAN`/`STALE_REV` fire per its `must_fire` list; the other six are grep-only) |
| `iface_check` (vendored v0.6) | `scripts/iface_check.py` | `IFACE_UNTYPED`, `IFACE_VARARG_ONLY`, `IFACE_ENTITY_EMPTY`, `IFACE_CONTRACT_TYPE_MISSING`, `IFACE_DELEGATION_UNDISCHARGED`, `IFACE_CT_EDGE_UNWIRED`; `RESULT` (info) | `--help` output matches grep `IFACE_[A-Z_]*` emit sites exactly; confirmed live via `fixtures/canaries/iface_check/` (`IFACE_UNTYPED`/`IFACE_VARARG_ONLY`/`IFACE_ENTITY_EMPTY` fire per its `must_fire` list; the other three are grep-only - the two `--components` codes, since the canary carries no `03_components.md` for the entry mode to pass, and `IFACE_DELEGATION_UNDISCHARGED`, whose schema >= 3 gate the canary's `"schema": 1` manifest holds closed) |
| `boot_check` (vendored v0.6) | `scripts/boot_check.py` | `BOOT_NO_ENTRYPOINT`, `BOOT_START_FAILED`, `BOOT_EXITED_EARLY`, `BOOT_HEALTH_FAILED`, `BOOT_SIGTERM_TIMEOUT`, `BOOT_SIGTERM_UNCLEAN`; `RESULT` (info) | `--help` output matches grep `BOOT_[A-Z_]*` emit sites exactly; confirmed live via `fixtures/canaries/boot_check/` (`BOOT_EXITED_EARLY` fires per its `must_fire` list - the entrypoint is the only spawn a manifest declares, so one boot finding ends the run and the other five are grep-only) |
| `pytest_budget` (vendored v0.6) | `scripts/pytest_budget.py` | `TEST_FAILURES`, `SKIP_BUDGET_EXCEEDED`, `NO_TESTS_COLLECTED`; `RESULT` (info) | `--help` output matches grep emit sites exactly; confirmed live via `fixtures/canaries/pytest_budget/` (`TEST_FAILURES`/`SKIP_BUDGET_EXCEEDED` fire per its `must_fire` list; `NO_TESTS_COLLECTED` is grep-only - a corpus with zero tests cannot also carry a failing one) |
| `ontology_lint` (vendored v0.6) | `scripts/ontology_lint.py` | `MISSING_COLUMNS`, `EMPTY_ID`, `BAD_ID_FORMAT`, `DUPLICATE_ID`, `UNKNOWN_PARENT`, `LEAF_WITHOUT_QUESTION`, `UNKNOWN_KIND`; `RESULT` (info) | takes a positional `<ontology.csv>` arg, not flags - `--help` errors as a bad path rather than printing usage, so this row is read straight off the `findings.append(...)` call sites in source; confirmed live via `fixtures/canaries/ontology_lint/` (`DUPLICATE_ID`/`UNKNOWN_PARENT`/`BAD_ID_FORMAT` fire per its `must_fire` list; the other four are grep-only) |

## Informational (non-finding) codes

These summarize a run rather than fault it. `closeout_gate.py`'s
`INFORMATIONAL_CODES` constant hand-maintains this same set for its own
propagation and canary-grading logic; this table is the durable cross-check
against that hand-maintained set, so a drift between the two is a defect in
one of them.

| Code | Emitted by | Meaning |
| --- | --- | --- |
| `RESULT` | every vendored legacy checker (`chain_check`, `trace_check`, `iface_check`, `boot_check`, `pytest_budget`, `ontology_lint`) | trailer line, `RESULT: clean` or `RESULT: N finding(s)` |
| `RCPT_REPORT` | `receipt_lint` | per-run summary (`branches=N unresolved=N exempted=N`), carries no locator |
| `RCPT_EXEMPT` | `receipt_lint` | one line per refusal admitted under an exemption class, not a defect |

`closeout_gate.py`'s current `INFORMATIONAL_CODES = frozenset({"RCPT_REPORT",
"RCPT_EXEMPT", "RESULT"})` matches this set exactly as of this registry.

## Checker inventory

11 checkers total: 5 new (`family_check`, `concurrency_lint`, `receipt_lint`,
`requeue_check`, `closeout_gate`) and 6 vendored legacy checkers -
`chain_check` at 0.7.0, and `trace_check`, `iface_check`, `boot_check`,
`pytest_budget`, `ontology_lint` at v0.6. All 11 ship, and all 11 carry a
known-bad canary corpus under `fixtures/canaries/<name>/`. The six vendored
legacy checkers additionally accept a single `<repo_root>` positional
argument (optionally `--json PATH`) alongside their native flags, and
`ontology_lint.py`'s entry mode prints the same gate-parseable
`CODE path:line message` shape every other checker does (native mode is
unchanged) - so `closeout_gate.py` invokes all 11 checkers uniformly as
`<script> <repo_root>` and parses every one of them the same way. A
uniform invocation is not the same as a guaranteed clean live run,
though: `ontology_lint`'s live run against a project repo still needs
`decomposition/ontology.csv` (or the skill's own bundled one) to actually
be reachable from that root, which most decomposed project repos do not
carry yet - a gap tracked for a later task, not this one.
