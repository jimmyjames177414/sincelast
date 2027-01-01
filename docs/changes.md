# Change detection

`sincelast.gitscan`, layer 3. What moved under an agent while it was reasoning.

## Why this layer needs no cooperation

Detecting a peer's *writes* needs no hooks. The working tree, the index and the commit
graph are a complete record of what changed, by content, and nothing is asked of the peer.
That is what makes a **write-only peer** (Codex, a shell command, a human in an editor,
anything with no hook surface at all) still visible as a writer.

The read side is the opposite: nothing in git records that an agent *read* `src/auth.ts`
and reasoned about it, which is why read capture needs a provider hook and this layer does
not.

## The four functions

| Function | Answers |
|---|---|
| `repo_root_for(path)` | which repository owns this path, canonically |
| `resource_for(repo_root, absolute_path)` | which resource this file is, or `None` if it is outside |
| `current_revision(config, resource)` | what its content is *right now*, uncommitted included |
| `changes_since(config, repo_root, known)` | which of the resources an agent observed have moved |

### Roots come from `--git-common-dir`, not `--show-toplevel`

Linked worktrees share a common dir and have distinct toplevels. Two sessions in two
worktrees of one repository are peers, so they must derive one root; grouping on the
toplevel would split them and each would be told, truthfully and uselessly, that nothing
had changed.

Canonicalisation is `identity.path_key` everywhere and is never re-derived here. Two agents
that disagree about the canonical form of one path produce two disjoint halves of one join,
and the failure is silent: each half looks internally consistent.

### A revision is content, never a commit sha

The stale-context problem lives almost entirely in the working tree. A commit sha describes
a state no agent is currently reading, and two agents on the same commit can be looking at
different bytes. File revisions are `identity.content_revision(bytes)`, the same function
the read side uses, so the two sides compare equal, computed in process rather than through
`git hash-object`, which is slower and one flag (`-w`) away from writing to the object
store.

Comparison is by hash, never by mtime. A file written, reverted and saved has a new mtime
and the same bytes, and reporting that as stale is how a tool teaches agents to ignore it.

### The repository is a resource, and its revision is the base

`identity.resource_key` returns `"."` for the repository root, so the repository itself is
addressable like any other resource. This layer uses that slot for the **base**:

```python
base = current_revision(config, repo_resource(root))  # Revision(kind="commit")
known = {".": base, "src/auth.ts": observed_revision}
```

A change on `Resource(root, ".")` is the **base-moved** signal: `git checkout` in a shared
tree, which swaps the working tree out from under every other session at once and which no
per-file comparison can explain. Supplying `known["."]` is what enables it; omit it and a
checkout goes unreported.

A branch switch that lands on the *same* commit is not reported. Nothing in the working tree
moved, and the false-alarm rate is what decides whether these warnings keep being read.

## What `changes_since` is bounded by

`known` is the scope. The cost is one stat and one hash per observed resource, plus two git
invocations, regardless of repository size.

| Detected | How |
|---|---|
| modified | hash of the observed resource differs |
| deleted | the observed resource is gone → `after=None` |
| created | one `git status --porcelain -z -uall`, entries `??` or staged-`A`, not in `known` → `before=None` |
| base moved | HEAD differs from `known["."]` |

**Modifications to files the agent never observed are not reported.** They are not
answerable: "changed since you looked" needs a revision you looked at, and for an unobserved
file the only baseline available is HEAD, a different question wearing the same words.
Reporting them would inflate every scan with churn the agent has no dependency on, and
volume is how a warning becomes invisible.

Two kinds of file are the exception: creations, because a file that did not exist cannot be
in `known`, and a modified test of a file that is in `known` (by the naming convention in
[relevance.md](relevance.md)), because what is expected of that file has moved. That holds when
the test was moved to another name as well. A test that was changed and already committed shows up as the base moving, not here. Both are measured against HEAD rather than against the agent's start, so `Change.at` carries the
file's **mtime** and a caller that knows when its agent started can discard the ones that
predate it. At most `_MAX_CREATED` (500) are returned.

### Attribution is not attempted

`Change.by` is always `None`. This layer sees content, not authorship: the commit author of
an uncommitted edit is whoever ran `git config` last, and putting a peer's name on a change
they did not make is worse than saying nothing. The join that *can* attribute a change
happens above, in `cli.hook.stale_reads`: when a hook saw an agent leave exactly the bytes
that are on disk now, and it was the last writer on record, that agent is named. Everything
else, Codex included, stays unattributed and still invalidates.

### Whose change it is

The rule, kept in `core.state.project_knowledge`:

> A change belongs to somebody else unless the agent's own hooks prove that it made it itself.
> A write of its own may be left out only when the content just before it was what the agent
> had last read or written, or when there was no file and it knew of none.

What is not certain counts as somebody else's, until the agent reads the file again.

| What happened | Reported to agent A? |
|---|---|
| A reads, A edits, A edits again | no |
| a peer changes the file, A reads it, A edits it | no |
| A creates a file | no |
| a peer changes the file, A writes over it unread | yes, with the peer's name if it is known |
| somebody puts back an older version, A's own included | yes |
| two peers write one after the other | yes, the last one is named |
| the file is deleted and made again with the same content | no |
| the file is deleted and made again with other content, also by A | yes |
| the file A read is moved with `git mv` | yes, as deleted |
| A changes the file through the shell (`sed -i`, a formatter, `git checkout`) | yes, nobody can prove it was A |
| a peer writes between the hook and A's write, while the user is asked | yes, where Claude Code reports the text it replaced |

### Failure is surfaced, never rendered as "nothing changed"

`GitUnavailable` is raised when the repository cannot be read, git cannot be run, or
`config.timeout_s` runs out. It is never swallowed into an empty list. A confident
`COHERENT` from a system that could not look is the one output worse than no output at all;
callers turn the exception into a `degraded` reason on the check.

"This repository has no commits" is `None`, not an error, and is distinguished from "this
repository is unreadable" by a second probe.

## The read-only guarantee

Every invocation carries `--no-optional-locks`, and `GIT_OPTIONAL_LOCKS=0` is set in the
environment as well for a git old enough to lack the flag. This is load-bearing rather than
polite: `git status` opportunistically rewrites `.git/index` to cache stat information, and
this is what stops it. `tests/test_readonly_guarantee.py` measures it, with both guards
removed, a real scan moves the index mtime; with them in place, every file under `.git` is
byte-for-byte identical and `git status --porcelain` is unchanged. The test carries its own
control, so it cannot pass by having provoked nothing.

`gitcmd.run_git` is the only place a process starts, and it checks a **runtime allowlist**,
`{"rev-parse", "status"}`, exactly what this layer uses, before one does. An allowlist
rather than a denylist because a denylist has to enumerate every way git can write and is
wrong the first time git grows a subcommand; at runtime rather than by source scan because
a subcommand assembled at runtime is invisible to a scan.

The environment also drops `GIT_DIR`, `GIT_WORK_TREE` and `GIT_INDEX_FILE`. This layer
always addresses a repository by path, and inheriting a redirect from the agent's
environment would let two agents standing in the same tree derive two different roots.

## The revision cache, and exactly what it can miss

`current_revision` sits on the critical path, so file revisions are cached per process on
`(canonical path, st_mtime_ns, st_size)`. The cache is not shared between processes: hooks
are separate short-lived processes, and a cross-process cache would be a store, which this
layer does not own.

**Staleness window.** The key cannot see a rewrite that changes neither size nor mtime. On a
filesystem with nanosecond mtime that needs a same-size write inside the same nanosecond; on
one with one- or two-second granularity (FAT, exFAT, some network mounts) it needs only a
same-size write inside the same tick, which a peer agent editing a file can easily produce.
So a file modified within **one second** is re-hashed regardless of the cache. That bounds
the exposure to a same-size rewrite that also restores the previous mtime, which is not
something a normal write produces, and it costs nothing where it matters least: an untouched
file is the cheap case, and a file being actively edited is exactly the one whose freshness
is worth a hash. Both directions are pinned by tests.

## Known limitations

- **A worktree outside its parent's tree is not addressable.** The root is the parent of the
  common dir, so files in a worktree created *inside* the repository resolve normally
  (`.worktrees/feature/src/auth.ts`) and correctly distinguish the two trees, while a
  worktree created as a sibling resolves outside the root and `resource_for` returns `None`
  for its files. Grouping, which is what the root is for, is correct in both cases.
- **A corrupt `.git/HEAD` reads as "no commits"** rather than as unreadable. The probe that
  distinguishes the two asks whether the git dir resolves, which it still does.
- **A bare repository has no working tree to scan.** `repo_root_for` returns a usable
  grouping key for one, but `changes_since` raises `GitUnavailable` there, because there is
  no tree for an agent to have read.
- **Ordering within a scan is base, then observed (sorted), then created.** Callers should
  not depend on more than that.
