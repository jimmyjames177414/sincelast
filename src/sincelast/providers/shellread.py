"""Did this shell command print a file of the repository?

The answer only ever becomes a remark in ``check``: "this agent also read files in the shell,
and sincelast did not see which". It is never an observation, so a wrong yes costs a needless
exit 3 and a wrong no costs that remark. Hence two directions of doubt:

* **Is it a read at all?** In doubt, no. Only a known program that is given a file counts, and
  not behind a pipe (``pytest | tail -5`` shows the output of a program), not with its output
  sent to a file, and not ``sed -i``, which writes.
* **Is the file part of the repository?** In doubt, yes. Only a path that plainly lies outside
  does not count; ``$f`` or a folder that cannot be followed may be anything.

This is no shell. Quotes, separators, redirections, here-documents and ``cd`` are understood as
far as agents use them, and a command that cannot be split is not a read.
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Iterator

from ..identity import resource_key

READERS = frozenset({"awk", "bat", "cat", "head", "less", "more", "nl", "sed", "tac", "tail"})

_OPERATORS = ";&|<>()\n"
_BEFORE_A_COMMAND = frozenset(
    {"!", "{", "builtin", "command", "do", "elif", "else", "env", "if", "sudo", "then", "time"}
    | {"until", "while"}
)
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
_HEREDOC = re.compile(r"(?<!<)<<(?!<)-?[ \t]*(['\"]?)([A-Za-z_]\w*)\1")
_SED_IN_PLACE = re.compile(r"-[nErsuz]*[iI]|--in-place")
_TAKES_A_VALUE = {
    "awk": {"-F", "-f", "-v", "-i"},
    "bat": {"-H", "-l", "-r", "--language", "--line-range"},
    "head": {"-c", "-n", "--bytes", "--lines"},
    "nl": {"-b", "-s", "-v", "-w"},
    "tail": {"-c", "-n", "--bytes", "--lines"},
}


def shell_reader(command: str, cwd: str, tree: str) -> str | None:
    """Name of the first program that prints a file of ``tree``, or None."""
    here: str | None = cwd
    for words, source, depth in _commands(command):
        while words and (words[0] in _BEFORE_A_COMMAND or _ASSIGNMENT.match(words[0])):
            words = words[1:]
        if not words:
            continue
        name = words[0].rpartition("/")[2]
        if name == "cd" and depth == 0:
            here = _after_cd(here, words[1:])
        elif name in READERS:
            files = _files(name, words[1:])
            if files == [] and source is not None:
                files = [source]
            if any(_may_be_inside(file, here, tree) for file in files or []):
                return name
    return None


# ------------------------------------------------------------------ taking the command apart


def _commands(command: str) -> Iterator[tuple[list[str], str | None, int]]:
    """Each simple command that shows its output: words, redirected input, bracket depth.

    A command behind a pipe, or one whose output goes to a file, is left out.
    """
    words: list[str] = []
    source: str | None = None
    hidden = piped = comment = False
    target = ""  # the redirection whose file name comes next
    depth = 0
    for token in [*_tokens(command), ";"]:
        operator = not token.strip(_OPERATORS) and token != ""
        if comment and not (operator and "\n" in token):
            continue
        comment = False
        if operator and not set(token) & set("()\n;") and set(token) & set("<>"):
            fd = words.pop() if words and words[-1].isdigit() else ""
            target = token
            if ">" in token and token != ">&" and fd != "2":
                hidden = True
        elif operator:
            if words and not hidden and not piped:
                yield words, source, depth
            depth = max(0, depth + token.count("(") - token.count(")"))
            words, source, hidden, target = [], None, False, ""
            piped = token in ("|", "|&")
        elif target:
            if target == "<":
                source = token
            target = ""
        elif token.startswith("#"):
            comment = True
        else:
            words.append(token)


def _tokens(command: str) -> Iterator[str]:
    lexer = shlex.shlex(
        _without_heredocs(command.replace("\\\n", " ")), posix=True, punctuation_chars=_OPERATORS
    )
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        yield from lexer
    except ValueError:  # a quote that never closes: what follows cannot be told
        return


def _without_heredocs(command: str) -> str:
    """The command without the text of its here-documents, which is data."""
    position = 0
    while (start := _HEREDOC.search(command, position)) is not None:
        body = command.find("\n", start.end())
        if body < 0:
            break
        end = re.compile(rf"^[ \t]*{start.group(2)}[ \t]*$", re.M).search(command, body + 1)
        command = command[:body] + (command[end.end() :] if end else "")
        position = start.end()
    return command


# ------------------------------------------------------------------ what it was given


def _files(name: str, arguments: list[str]) -> list[str] | None:
    """The files among the arguments of a reader. None when it is a write."""
    files: list[str] = []
    script_given = name not in ("awk", "sed")
    takes_a_value = _TAKES_A_VALUE.get(name, set())
    rest = iter(arguments)
    for word in rest:
        if word == "--":
            files.extend(rest)
        elif name == "sed" and _SED_IN_PLACE.match(word):
            return None
        elif name == "sed" and re.match(r"-[nErsuz]*[ef]|--(expression|file)", word):
            script_given = True
            if re.fullmatch(r"-[nErsuz]*[ef]|--(expression|file)", word):
                next(rest, None)
        elif word in takes_a_value:
            value = next(rest, None)
            if name == "awk" and word == "-i" and value == "inplace":
                return None
            script_given = script_given or word == "-f"
        elif word.startswith("-") or (word.startswith("+") and name in ("less", "more", "tail")):
            continue
        elif not script_given:
            script_given = True
        elif name != "awk" or not _ASSIGNMENT.match(word):
            files.append(word)
    return files


# ------------------------------------------------------------------ where it lies


def _after_cd(here: str | None, arguments: list[str]) -> str | None:
    """The folder after ``cd``, or None when that cannot be told."""
    target = arguments[0] if arguments else "~"
    if len(arguments) > 1 or target.startswith("-") or re.search(r"[$`*?\[{]", target):
        return None
    path = _local_path(target)
    if here is None and not _is_rooted(path):
        return None
    return os.path.join(here or "", path)


def _may_be_inside(file: str, here: str | None, tree: str) -> bool:
    if "$" in file or "`" in file:
        return True
    pattern = re.search(r"[*?\[{]", file)
    if pattern is not None:  # everything that a pattern matches lies under the part before it
        file = file[: pattern.start()].rpartition("/")[0] + "/" if "/" in file else "."
    path = _local_path(file)
    if here is None and not _is_rooted(path):
        return True
    return resource_key(tree, os.path.join(here or "", path)) is not None


def _is_rooted(path: str) -> bool:
    return path.startswith("/") or os.path.isabs(path)


def _local_path(path: str) -> str:
    """A path as the shell writes it, as this system opens it: ``~``, and Git Bash's ``/c/``."""
    if os.name == "nt":
        path = _from_git_bash(path)
    return os.path.expanduser(path)


def _from_git_bash(path: str) -> str:
    return re.sub(r"^/([A-Za-z])(?=/|$)", r"\1:", path) + ("/" if len(path) == 2 else "")
