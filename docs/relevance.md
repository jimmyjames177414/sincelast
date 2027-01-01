# Relevance

`src/sincelast/relevance/` decides, for one agent, which of a peer's changes are worth
interrupting it about. Detecting that a file moved is arithmetic: git records it without
anyone's cooperation. Deciding that *this* agent should care is the product, and it is the
problem a coordinator-based system never has to solve: with a coordinator, every peer write
to a held artifact is relevant by construction. Here peers touch hundreds of files this agent
never looked at.

The failure mode that matters is not a missed change. It is a confident false alarm: one of
those and the agent learns to skip the warning, at which point the true positives stop being
read as well. Every rule below is therefore paired in the test suite with a negative case
naming the near miss it must not fire on.

## Pure by construction

Nothing in this package reads a clock, a file, an environment variable, a socket or a
subprocess. Anything time-relative takes `now` as an argument. `tests/test_relevance_rules.py`
walks the AST of every module in the package against an **import allowlist** and a banned
call list, so the property is checked on every run rather than promised in a docstring.

That is what makes the whole layer testable from fixtures, and it is why `build_check` takes
`max_shown` and `min_relevance` as plain values rather than reading `Config`, see
[Assembling the check](#assembling-the-check).

## v0.1 is file-level, and that is the load-bearing limitation

**The unit of coherence in v0.1 is a repo-relative file path.** There is no symbol tracking,
no parsing, and no dependency graph.

The case this cannot see is `COHERENCE-THESIS.md` §S2: the agent read `validateToken` and a
peer changed `refreshToken` in the same file. File-level tracking calls that stale, and it is
a false alarm.

The thesis originally specified that same-file-different-symbol be **reported as MEDIUM
rather than HIGH, precisely because file-level granularity cannot tell the two cases apart**.
That instruction cannot be implemented, and the reason is the instruction's own premise:
routing to MEDIUM requires *detecting* that a different symbol changed, and detecting that is
symbol tracking. Without it, `classify` has no branch to route, and S1 and S2 are byte-identical
inputs to it. Any MEDIUM produced here would therefore be a `DIFFERENT_SYMBOL` claim with
nothing behind it: a confident narrowing attached to a guess, which is the one thing this
layer refuses to fabricate.

**v0.1 reports a same-resource change to a file the agent read at HIGH**, and states the
granularity limit in the reason on every such invalidation:

> you read src/auth.ts at sha256:1b4f0e9d and codex/sess-cod changed it to sha256:a3f19c02;
> **v0.1 tracks whole files, so this may be a change to a part of the file you did not rely
> on**

An over-report is visible in that sentence and measurable as a false-alarm rate. A fabricated
narrowing is neither. The alternative, dropping *all* same-resource reads to MEDIUM, was
rejected because it blunts S1, the flagship case the product exists for, to guard against S2,
whose frequency has not been measured. `COHERENCE-THESIS.md` §S2 has been corrected to match.

**`DIFFERENT_SYMBOL` and `SAME_SYMBOL` are never emitted.** A test asserts it across every
case the classifier fires on. Symbol-level tracking is v0.2 and is not claimed anywhere.

## The signals

Tried strongest first. They are mutually exclusive by construction: a change is on the
observed resource, on the repository-root pseudo-resource, or on some other path.

| Signal | Fires when | Relevance |
|---|---|:--:|
| `SAME_RESOURCE` | the agent read exactly this resource and it changed | HIGH |
| `SAME_RESOURCE` from a search or a listing | the agent saw only that the file matched | LOW |
| `TEST_FOR_RESOURCE` | a test plausibly covering a file the agent read changed | MEDIUM |
| `BASE_MOVED` | HEAD moved under the agent | MEDIUM |
| `DIFFERENT_SYMBOL` | never in v0.1 | - |

**Severity is capped by how the agent looked.** A `SEARCH` or `LIST` observation caps any
signal at LOW. A grep hit shows that a file matched, never what it contains, and treating it
as evidence of understanding is how a relevance engine fills with noise.

### The three silences that matter most

**An observation made after the change is not stale.** Getting this backwards produces a
*permanent* false alarm: the change never ages out, so the warning never stops.

**Hash equality, not edit count.** If the agent already holds `change.after`, there is
nothing to say, however many writes landed in between. A file edited and reverted to what the
agent read is current.

**An agent never invalidates itself.** Compared on `AgentIdentity.key`, which includes
`agent_id`. Comparing on `session_id` would fold a subagent into its parent (they share one
session id, per anthropics/claude-code#76727) and silently swallow every invalidation a
subagent causes for the agent that spawned it.

### Revisions decide; time breaks the ties revisions cannot

In order, for a change on the resource the agent observed:

1. The agent holds `change.after` → **not stale**.
2. The agent holds `change.before` → **stale**, unless it read *strictly after* the change
   landed. Reading the pre-change content afterwards can only mean the file was reverted by a
   write nobody recorded, so what the agent holds is current.
3. Neither side matches → fall back to timestamps. Observation at or after the change →
   **silent**; strictly before → **stale**, and the reason says the two are tied together by
   timestamp alone.

Rule 2 overrides time only on a strict inequality, and rule 3 stays silent on a tie. Both
lean the same way: positive revision evidence is not thrown away by a coarse clock, and an
ambiguous tie produces nothing.

### The test-for-resource mapping

Conservative and closed. `changed` is a test for `source` when all three hold:

* **identical extensions**: `auth.ts` is not covered by `auth.test.js`;
* **the changed basename is one of exactly four strings**, matched literally:
  `X.test<ext>`, `X.spec<ext>`, `X_test<ext>`, `test_X<ext>`, where `X` is the source's stem;
* **the directories agree** after removing every `test` / `tests` / `__tests__` / `spec` /
  `specs` segment from both and dropping at most one leading `src` / `lib` / `app` from each.

So `src/auth/token.py` ↔ `tests/auth/test_token.py` matches, and
`packages/other/auth.test.ts` does not.

Known misses, stated rather than papered over: the Maven layout (`src/main/java` against
`src/test/java`) does not line up under the single leading drop, and `AuthTest.java`-style
suffixes are not in the candidate list. Both are silence, which is the direction this rule is
tuned for.

## Write collisions

Two or more **live** write intents from **different agents** on one resource produce a single
`WRITE_COLLISION`. Expired intents do not count; that is scenario S5, the dead claimant: an
agent declares an intent and its terminal is closed, and without expiry that intent blocks a
live agent forever. An intent whose own write has landed is over as well: from then on it is a
change to be read, not a write to wait for.

**A parent and its own subagent are one claimant.** Collisions compare on
`provider:session_id` and deliberately ignore `agent_id`, which is the opposite of the
invalidation rule. Both are right for their question: a parent and its subagent do not race
each other for a write, because the parent is blocked while the child runs, but a subagent's
*completed* write genuinely does invalidate a read the parent made earlier.

### Liveness is not this layer's

`detect_collisions` filters on **TTL alone**. It never asks whether a claimant's process still
exists, and `Lease.is_live` is the same arithmetic. `AgentIdentity` carries `pid` and
`create_time` precisely so that *something* can make that call, and the pair is needed rather
than the pid alone because a pid can be recycled. That something is the store, not here:
liveness is I/O, and this package is pure. Two tests pin it, an AST guard that fails if any
module reads `.pid` or `.create_time`, and one that builds the same collision three ways (a pid
that exists nowhere, no pid at all, a genuinely running process) and requires an identical
result from all three.

That matters for how the tests read. A test asserting a collision is *not* found could pass
vacuously if the claimants had been culled before the comparison ran, so each such test carries
an inline positive control: flip the one condition under test and the collision fires.

If a caller does cull dead claimants upstream, it should cull only when liveness is
**positively disproved**: pid and create_time present, and no matching process. Culling on
unverifiable liveness would be an asymmetric filter that only ever penalises providers
generous enough to report a pid, and a Claude background session reports none. A suppressed
real collision is the same failure class as a confident `COHERENT`, so an unverifiable
claimant belongs in `degraded`, not in the bin.

## Decision conflicts

The rule most able to discredit the tool, because its false positives arrive attached to an
architectural claim. A ledger that fires on loose text similarity is strictly worse than no
ledger. v0.1 therefore matches **prohibitions only**, by exact token sequence, inside a
matched scope, and stays silent everywhere else.

A `DECISION_CONFLICT` is emitted only when **all six** hold:

1. `decision.status` is `ACTIVE`. Superseded and withdrawn decisions never fire.
2. Some glob in `decision.scope` matches some entry in `resources`. An empty scope covers
   nothing.
3. `decision.text` contains a **negation marker** from a closed list: `do not`, `dont`,
   `does not`, `doesnt`, `must not`, `mustnt`, `should not`, `shouldnt`, `never`,
   `no longer`, `avoid`. A decision phrased as a mandate, "always validate on the server",
   never fires, because deciding whether an action *fails to do* something requires
   understanding the action, and v0.1 does not.
4. The **prohibited phrase** is the tokens after the first marker, to the end of that clause
   (clauses split on `.` and `;`). After dropping a small stop list it must have **at least
   two** content tokens; one is too weak to separate a real contradiction from a passing
   mention.
5. Those content tokens appear in one clause of the proposal as a **contiguous run** of its
   content tokens, in order. Presence-anywhere is not enough: "cache the results and refresh
   the tokens" must not trip a decision about caching refresh tokens.
6. The proposal does not itself negate the phrase: a negation token within **3** raw tokens
   before the run is read as compliance, so "we will not cache refresh tokens" and "remove
   cache refresh tokens" are both silent.

Deliberate misses: matching is on whole normalised tokens with **no stemming**, so a decision
about "tokens" will not fire on a proposal that says "token"; and only prohibitions are
matched at all. Both fail towards silence.

**Scope globs.** `**` matches zero or more whole segments, so `src/auth/**` covers `src/auth`
and everything under it. `*` and `?` stay inside one segment. Character classes are *not*
supported and are matched literally. Matching is **case-sensitive** against repo-relative
POSIX paths. Evaluated as a small state machine rather than by recursion, so a pattern with
several `**` cannot backtrack exponentially on a deep path.

## Leases

**Leases are not novel and nothing here claims they are.** Time-bounded claims, expiry and
fencing tokens are 1970s distributed-systems primitives; `NOVELTY.md` lists "novel leases"
among the claims this project must never make. They exist because the tool needs one for
`db-migration`-shaped work.

The one property worth stating: **a holder that resumes after expiry is rejected.** An agent
that acquires a lease, stalls past its TTL and wakes up believing it still owns the resource
is exactly what a fencing token exists to catch. Tokens are monotonic per resource, so the
next acquirer holds a strictly higher one and the stale holder is refused.

* `acquire`: grants when unheld or when the held lease has expired, bumping the token.
  Re-acquiring a lease you already hold keeps your token: an agent that asks twice has not
  lost its epoch.
* `renew`: the owner only, and **never after expiry**. Renewing there would hand the
  resource back to an agent that may already have been superseded, without the token moving,
  so nothing downstream could tell the two epochs apart.
* `release`: the owner only. Releasing an already-expired lease is a no-op, not an error.
* `check_fence`: the gate. Refuses a token behind the current one (fenced out by a
  successor), a token that was never issued, a token belonging to somebody else, and a
  current token on a lapsed lease.

`next_token` takes the highest token ever issued for the resource, because a token derived
from the currently-held lease alone resets to 1 the moment an expired lease is dropped from
the store, and a fencing token that can go backwards fences nothing.

Ownership is the full `AgentIdentity.key`: a subagent may not act on its parent's lease.

## Assembling the check

`build_check` runs four stages in this order, and the order is load-bearing.

**1. Upgrade.** An invalidation on a resource the agent holds a **live write intent** on
becomes `CRITICAL` with signal `WRITE_INTENT_OVERLAP`. Having read a thing and being about to
write it is the strongest case in the ordering. `classify` cannot make this call: it is
handed one observation against one change and never sees intents, so the rule lives in
`rules.upgrade_for_write_intent` and is applied here, which keeps `classify` per-pair and
pure. Intents are matched on the full `AgentIdentity.key`, so a subagent's intent does not
upgrade its parent's finding, and expired intents are ignored for the same reason they do not
collide.

The upgrade deliberately ignores the weak-observation cap. That cap exists because a grep hit
is poor evidence the agent understood the file; a declared intent to write the same file is
strong evidence it is about to act on it either way.

**2. Filter.** `min_relevance` (default MEDIUM) is a floor on **both** invalidations and
conflicts. One rule over both lists is predictable; a floor that silently covers one of two
is not. A floor of `Relevance.NONE` disables it, which is the honest way to turn a filter off
rather than a separate flag.

Upgrading before filtering is why a search-only read of a file the agent is about to write
still surfaces: it is LOW when classified, CRITICAL after the upgrade, and would have been
dropped had the floor run first.

**3. Order.** By relevance, then a total tiebreak of repo root, path, change time (compared
as ISO text, so a naive and an aware timestamp can never raise mid-check), signal, agent key
and observed revision. Identical input produces identical output; a check that shuffles
between runs is untrustworthy for its own reason, because the reader cannot tell a new
finding from a reordered one.

**4. Cap** at `max_shown` (default 5).

`suppressed` adds the three things removed: peer events considered and judged irrelevant,
findings below the floor, findings past the cap, because to a reader they mean the same
thing. Reporting the count is how a user sees the filter working rather than wondering
whether anything ran at all. `degraded` is carried through untouched: a confident `COHERENT`
from a system that could not see is the worst output this tool can produce.

**The caller selects which findings belong to the agent.** `build_check` does not filter by
identity. Telling agent A about agent B's stale reads is the same class of error as an agent
invalidating itself, and it is the caller's to avoid.

`max_shown` and `min_relevance` are plain values rather than a `Config` read, because
`Config.default_state_dir` touches the environment and this package may not. `explain.py`
holds the same default of 5 for `split_shown`, and a test asserts the two agree so they
cannot drift apart silently.

## Conflict signals

`Conflict` carries a `signal` in the same vocabulary an `Invalidation` uses:

| Conflict | Signal |
|---|---|
| `WRITE_COLLISION` | `WRITE_INTENT_OVERLAP` |
| `DECISION_CONFLICT` | `DECISION_SCOPE` |
| `LEASE_CONTENTION` | `NO_SIGNAL` |

`NO_SIGNAL` on a lease is stated rather than defaulted. A lease is contended on a *name*,
`db-migration` or `deploy:prod`, which need not be a resource at all, so none of the relevance
signals is evidence about anything there. Reaching for `SAME_RESOURCE` to avoid an
empty-looking field would be a claim.

Every `Conflict` must state a `reason`; the model's `__post_init__` rejects an empty one, as
it does for `Invalidation`. Nothing in this layer relies on that guard; a test asserts each
producer explains itself on its own.
