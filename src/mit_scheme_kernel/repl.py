import re
from dataclasses import dataclass

from metakernel import REPLWrapper

PROMPT_RE = re.compile(r"\d (?:\]=>|error>)")
ERROR_RE = re.compile(r"\d error>")  # Regex to match MIT Scheme error messages
CONTINUATION_PROMPT_RE = re.compile(r"")

UNBALANCED_BRACKETS_ERROR = "Unbalanced parentheses in input code."

# MIT Scheme reports a condition as a run of lines each starting with ";", the
# first of which is the message and the rest the RESTART menu. Only the first
# is worth putting in `evalue`; the menu goes in the traceback.
_RESTART_OPTION_RE = re.compile(r"^\(RESTART \d+\)")
_ENAME_BY_PHRASE = (
    ("Unbound variable", "UnboundVariable"),
    ("Unassigned variable", "UnassignedVariable"),
    ("is not the correct type", "WrongType"),
    ("is not in the correct range", "BadRange"),
    ("Division by zero", "DivisionByZero"),
    ("has been called with", "WrongNumberOfArguments"),
    ("is not applicable", "InapplicableObject"),
    ("Unable to find file", "FileNotFound"),
    ("Aborting", "Aborted"),
)


def parse_scheme_error(text: str) -> tuple[str, str]:
    """Turn an MIT Scheme error block into a Jupyter (ename, evalue) pair."""
    message = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line.startswith(";"):
            continue
        body = line[1:].strip()
        if not body or body.startswith("To continue") or _RESTART_OPTION_RE.match(body):
            continue
        message = body
        break

    if not message:
        stripped = [ln.strip() for ln in text.splitlines() if ln.strip()]
        message = stripped[0] if stripped else "error in the MIT Scheme REPL"

    for phrase, ename in _ENAME_BY_PHRASE:
        if phrase in message:
            return ename, message
    return "MitSchemeError", message


def strip_comment(line: str) -> str:
    """Return `line` without a trailing `;` comment.

    String literals and character literals such as `#\\;` are respected, so a
    semicolon inside them is not mistaken for the start of a comment.
    """
    out: list[str] = []
    i, n, in_string = 0, len(line), False
    while i < n:
        ch = line[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(line[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if line.startswith("#\\", i) and i + 2 < n:
            out.append(line[i:i + 3])
            i += 3
            continue
        if ch == ";":
            break
        out.append(ch)
        i += 1
    return "".join(out)


def code_only(line: str) -> str:
    """Return `line` with comments, string literals and character literals removed.

    What is left is the text whose parentheses are structural, which is what the
    bracket-balance count must look at. A string opening on one line and closing
    on a later one is not tracked across lines, so the remainder of that line is
    dropped rather than miscounted.
    """
    out: list[str] = []
    i, n, in_string = 0, len(line), False
    while i < n:
        ch = line[i]
        if in_string:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            i += 1
            continue
        if line.startswith("#\\", i) and i + 2 < n:
            i += 3
            continue
        if ch == ";":
            break
        out.append(ch)
        i += 1
    return "".join(out)


def is_skippable(line: str) -> bool:
    """True for a line the REPL would produce no prompt for: blank, or comment only.

    Sending such a line and then waiting for a prompt hangs the kernel, because
    MIT Scheme's reader consumes it and keeps waiting for a datum.
    """
    stripped = line.strip()
    if not strip_comment(line).strip():
        return True
    return stripped.startswith("#|") and stripped.endswith("|#")


@dataclass
class KernelConfig:
    executable: str
    auto_restart_on_error: bool
    restart_command: str
    filter_output: bool
    return_only_last_output: bool
    output_value_regex: str
    check_brackets_balance: bool = True
    inline_plots: bool = True


class MitSchemeWrapper(REPLWrapper):
    def __init__(
        self,
        *args,
        kernel_config: KernelConfig,
        **kwargs,
    ):
        # Remove 'continuation_prompt_regex' from kwargs if present
        kwargs.pop("continuation_prompt_regex", None)
        super(MitSchemeWrapper, self).__init__(*args, **kwargs)

        self.child.delaybeforesend = 0.0
        self.bracket_balance = 0
        # Set when the REPL drops to an `N error>` prompt; the kernel reads it
        # back with `take_last_error` and turns it into a real Jupyter error.
        self.last_error: str | None = None

        self.config = kernel_config

    def take_last_error(self) -> str | None:
        """Return the error captured by the last `run_command`, and clear it."""
        error, self.last_error = self.last_error, None
        return error

    def _check_bracket_balance(self, line):
        for char in code_only(line):
            if char == "(":
                self.bracket_balance += 1
            elif char == ")":
                self.bracket_balance -= 1
        return self.bracket_balance == 0

    def _restart_bracket_balance(self):
        self.bracket_balance = 0

    def _filter_value(self, s: str) -> str:
        match = re.search(self.config.output_value_regex, s)
        return match.group(1) if match else s

    def run_command(self, code, timeout=-1, stream_handler=None, line_handler=None, stdin_handler=None):
        lines = code.splitlines()
        res = []
        error: bool = False
        self.last_error = None
        self._restart_bracket_balance()
        for line in lines:
            if is_skippable(line):
                continue

            self.sendline(line)
            if self._check_bracket_balance(line):
                self._expect_prompt(timeout=timeout)
                res.append(self.child.before)
            else:
                self.child.expect(CONTINUATION_PROMPT_RE, timeout=timeout)

            if re.match(ERROR_RE, self.child.after):
                error = True
                if self.last_error is None:
                    # `before` is the output of the form that failed, which is
                    # where the ";..." condition report lives.
                    self.last_error = self.child.before

        if error:
            if self.config.auto_restart_on_error:
                self._restart_bracket_balance()
                self.sendline(self.config.restart_command)
                self._expect_prompt(timeout=timeout)
                res.append(self.child.before)
                res.append(f"Automatically restarted REPL with command: {self.config.restart_command}")

        if self.config.check_brackets_balance and self.bracket_balance != 0:
            res = [s.strip() for s in res if s.strip() and s is not None]
            error_msg = UNBALANCED_BRACKETS_ERROR
            if len(res) > 0:
                res = "\n".join(res)
                error_msg += f"\nIntermediate output: {res}"
            raise ValueError(error_msg)

        if self.config.return_only_last_output:
            res = res[-1:]

        output = []
        for r in res:
            if r := r.strip():
                output.append(self._filter_value(r) if self.config.filter_output else r)

        return "\n".join([self._filter_value(s) for s in output]) if self.config.filter_output else "\n".join(output)
