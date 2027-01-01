# Changelog

Nothing is published to a package index. You get what is on `main` when you install.

## Unreleased

**Paste the hook settings again.** Run `sincelast install` and replace the old `sincelast`
entries in your `settings.json` with the block it prints. This version also has to see when a
write has finished. With the old entries `check` holds an agent's own edits against it;
`sincelast doctor` now says `OUT OF DATE` in that case.

### Changed

- The hook's note no longer switches off Claude Code's permission question.
- A Claude Code session that wrote a file is named as the writer.
- An agent's own edit, notebooks included, is left out, but only when the file held what that
  agent last read or wrote just before it. Writing over an unread change, an older version that
  was put back, and a file that came back with an old date are reported.
- `check` exits `3` when the agent opened files of the repository in the shell. Files outside the
  repository do not count.
- `check` exits `0` and says `NOTHING TO COMPARE` when no agent has been active for two hours.
- A changed test of a file the agent read is reported, also when the test was moved.
- There is no collision warning any more about a write that has already landed.

### Fixed

- An agent that works in a subfolder of the repository (`cd src`) is told about a peer's change
  like one in the root. Its files were filed under the subfolder, so nobody else's matched them.
- A changed base commit is still noticed when the agent has worked on one commit for over two
  hours, and a move back to an earlier commit no longer leaves a warning that stays.
- Windows: no more Ctrl-C in the console without `psutil`, and `check` finds the events of a
  folder that is not a git repository.
