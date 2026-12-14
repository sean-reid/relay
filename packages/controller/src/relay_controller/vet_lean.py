"""What a proof task's trusted statement says and evaluates to: the sentence it formalizes, its
signature, and its proposition on the instances the owner listed, all before submit."""

import dataclasses
import re
import secrets
from collections.abc import Callable, Sequence

from relay_controller.lean_checks import trusted_file, trusted_upstream
from relay_controller.lean_eval import Evaluation
from relay_controller.lean_steps import Ended, Plan, Step, shared_steps
from relay_controller.prove_handoff import Handoff
from relay_domain.acceptance import LEAN_ADAPTERS, CheckDefinition, StatementInstance
from relay_domain.lean_args import args_problem
from relay_domain.vetting import MAX_DETAIL_CHARS, InstanceResult, VettedStatement

MARK = "relay-eval"
MESSAGE = re.compile(r"^[^\s:]+:(\d+):\d+: (error|warning|info)(?:\([^)]*\))?: ?(.*)$")
UNDECIDABLE = re.compile(r"failed to synthesize(?: instance of type class)? Decidable\b")
NONCOMPUTABLE = "consider marking it as 'noncomputable'"
UNTRUSTED = "the evaluation output is not trusted"
HYPOTHESIS = re.compile(r"\(\s*[hH]\w*(?:\s+\w+)*\s*:|→|->")
MAX_SENTENCE_CHARS = 500
MAX_SIGNATURE_CHARS = 1000

Run = Callable[[Plan, str], Evaluation]


def declaration(name: str) -> re.Pattern[str]:
    last = re.escape(name.rsplit(".", 1)[-1])
    return re.compile(
        r"(?:@\[[^\]]*\]\s*)*(?:(?:private|protected|nonrec)\s+)*(?:theorem|lemma)\s+"
        rf"(?:[\w.«»']*\.)?{last}(?![\w.'])"
    )


def _flat(text: str, limit: int) -> str:
    return " ".join(text.split())[:limit]


def doc_sentence(statement: str, theorem: str) -> str | None:
    """The doc comment right above the theorem, on one line, or None when it has none."""
    found = declaration(theorem).search(statement)
    if found is None:
        return None
    before = statement[: found.start()].rstrip()
    if not before.endswith("-/"):
        return None
    start = before.rfind("/--")
    comment = before[start + 3 : -2] if start >= 0 else ""
    return _flat(comment, MAX_SENTENCE_CHARS) or None


def signature(statement: str, theorem: str) -> str | None:
    """The theorem from its keyword to the `:=` that begins its proof, on one line."""
    found = declaration(theorem).search(statement)
    if found is None:
        return None
    end = statement.find(":=", found.end())
    kept = statement[found.start() : end if end >= 0 else len(statement)]
    return _flat(re.sub(r"^(?:@\[[^\]]*\]\s*)*", "", kept), MAX_SIGNATURE_CHARS) or None


def eval_line(index: int, theorem: str, instance: StatementInstance, nonce: str) -> str:
    if (problem := args_problem(instance.args)) is not None:
        raise ValueError(f"instance {instance.args}: {problem}")
    return (
        f'#eval IO.println ("{MARK} {nonce} {index} " ++ '
        f"toString (decide (type_of% (_root_.{theorem} {instance.args}))))"
    )


def _result(nonce: str) -> re.Pattern[str]:
    return re.compile(rf"^{MARK} {re.escape(nonce)} (\d+) (true|false)$", re.MULTILINE)


def eval_text(
    statement: str, theorem: str, instances: Sequence[StatementInstance], nonce: str
) -> tuple[str, int]:
    """The statement followed by one `#eval` line per instance, and the line the first is on.
    Each line prints `nonce`, which only this run knows."""
    kept = statement.rstrip("\n")
    first = kept.count("\n") + 3
    lines = [eval_line(index, theorem, item, nonce) for index, item in enumerate(instances)]
    return kept + "\n\n" + "\n".join(lines) + "\n", first


def _messages(output: str, result: re.Pattern[str]) -> list[tuple[int, str, str]]:
    """Each message of the compiler as the line it points at, its severity, and its text on one
    line."""
    found: list[tuple[int, str, list[str]]] = []
    for line in output.splitlines():
        start = MESSAGE.match(line)
        if start is not None:
            found.append((int(start.group(1)), start.group(2), [start.group(3)]))
        elif found and line.strip() and not result.match(line):
            found[-1][2].append(line.strip())
    return [(at, severity, " ".join(parts)) for at, severity, parts in found]


def _failure(text: str) -> tuple[str, str]:
    undecidable = UNDECIDABLE.search(text) is not None or NONCOMPUTABLE in text
    return ("undecidable" if undecidable else "error"), _flat(
        text.split("Hint:")[0], MAX_DETAIL_CHARS
    )


def read_eval(
    output: str, instances: Sequence[StatementInstance], first: int, why: str, nonce: str
) -> tuple[InstanceResult, ...]:
    """One result per instance from what the compiler printed. `why` says what an instance that
    printed nothing and drew no error did not get: a result."""
    result = _result(nonce)
    printed = [(int(index), word) for index, word in result.findall(output)]
    asked = [index for index, _ in printed]
    if len(set(asked)) != len(asked) or any(index >= len(instances) for index in asked):
        return tuple(
            InstanceResult(args=i.args, expect=i.expect, result="error", detail=UNTRUSTED)
            for i in instances
        )
    found = dict(printed)
    failed: dict[int, tuple[str, str]] = {}
    broken = ""
    for at, severity, text in _messages(output, result):
        if severity != "error":
            continue
        if at < first:
            broken = broken or text
            continue
        index = min(at - first, len(instances) - 1)
        if text.startswith("unexpected token '#eval'") and index > 0:
            index -= 1
        failed.setdefault(index, _failure(text))
    results = []
    for index, instance in enumerate(instances):
        if index in found:
            verdict, detail = found[index], ""
        elif index in failed:
            verdict, detail = failed[index]
        elif broken:
            verdict, detail = (
                "error",
                _flat(f"the statement does not compile: {broken}", MAX_DETAIL_CHARS),
            )
        else:
            verdict, detail = "error", why or "no result"
        results.append(
            InstanceResult(
                args=instance.args,
                expect=instance.expect,
                result=verdict,
                detail=detail,
            )
        )
    return tuple(results)


def proof_checks(handoff: Handoff, task_id: str) -> list[CheckDefinition]:
    """The Lean checks of the task, empty for a task that has no proof."""
    task = next((item for item in handoff.manifest.tasks if item.id == task_id), None)
    if task is None:
        return []
    return [
        check
        for name in task.acceptance_checks
        if (check := next((c for c in handoff.acceptance.checks if c.id == name), None))
        and check.adapter in LEAN_ADAPTERS
    ]


def _steps(handoff: Handoff, task_id: str) -> Plan | None:
    """The shared Lean steps of the task's checks, None for a task that has no proof."""
    return shared_steps(proof_checks(handoff, task_id))


def _unevaluated(step: Step) -> str:
    return step.detail or f"the container {step.ended.value}"


def _errors(instances: Sequence[StatementInstance], detail: str) -> tuple[InstanceResult, ...]:
    return tuple(
        InstanceResult(args=i.args, expect=i.expect, result="error", detail=detail)
        for i in instances
    )


def _statement(
    task: str, challenge: CheckDefinition, text: str | None, run: Run | None, plan: Plan | None
) -> VettedStatement:
    theorem = challenge.theorem or ""
    shown = signature(text, theorem) if text is not None else None
    facts = {
        "task": task,
        "source": challenge.source or (doc_sentence(text, theorem) if text is not None else None),
        "statement": shown,
        "has_hypotheses": bool(shown and HYPOTHESIS.search(shown)),
    }
    instances = challenge.instances
    if not instances:
        return VettedStatement(**facts, evaluated=False)

    def skipped(note: str) -> VettedStatement:
        return VettedStatement(
            **facts, evaluated=False, note=note, instances=_errors(instances, note)
        )

    if text is None or plan is None:
        return skipped("the trusted statement or one of its upstream files is not in the handoff")
    if run is None:
        return skipped("no Lean container was available")
    nonce = secrets.token_hex(8)
    try:
        combined, first = eval_text(text, theorem, instances, nonce)
    except ValueError as error:
        return skipped(str(error))
    step, output = run(plan, combined)
    if step.ended not in (Ended.PASSED, Ended.TIMED_OUT):
        return skipped(_unevaluated(step))
    why = "" if step.ended is Ended.PASSED else step.detail
    return VettedStatement(
        **facts, evaluated=True, instances=read_eval(output, instances, first, why, nonce)
    )


def statements(handoff: Handoff, run: Run | None) -> tuple[VettedStatement, ...]:
    """The vetted statement of each proof task of `handoff`. Instances are evaluated with `run`,
    one compile per task; with none, or when the trusted files are missing, they are recorded as
    not evaluated."""
    found = []
    for task in handoff.manifest.tasks:
        steps = _steps(handoff, task.id)
        if steps is None:
            continue
        path = trusted_file(steps.challenge, handoff.held_out)
        upstream = trusted_upstream(steps.challenge, handoff.held_out)
        text = path.read_bytes().decode("utf-8") if path is not None else None
        plan = None
        if text is not None and upstream is not None:
            plan = dataclasses.replace(steps, trusted_upstream=upstream)
        found.append(_statement(task.id, steps.challenge, text, run, plan))
    return tuple(found)
