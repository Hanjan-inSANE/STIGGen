"""GLB-11, LLM-04: Lossless semantic tool feedback, explicit context rotation and tool-call budget counters.
History uses a provider-neutral format, converted to API formats by client.py adapters."""
import json
import copy
from dataclasses import asdict, dataclass, field


@dataclass
class ToolCall:
    """LLM-01: One response tool call: provider call ID, LLM-visible tool name, and arguments."""
    id: str
    name: str
    args: dict
    args_error: str | None = None  # LLM-01 (revision 31): JSON-object parse failure reason, returned as invalid_argument without executing the tool.
    raw_arguments: str | None = None  # ADM-07: Retain original provider argument text, including malformed input.


@dataclass
class ToolResult:
    """LLM-01, GLB-11: Tool result. raw=True awaits its first model delivery; False has been consumed, with semantic feedback retained."""
    call_id: str
    name: str
    content: object
    raw: bool = True


@dataclass
class Message:
    """LLM-01: Provider-neutral history item. role ∈ {user, assistant}; user has text or tool_results, assistant has text/tool_calls."""
    role: str
    text: str | None = None
    tool_calls: list = field(default_factory=list)
    tool_results: list = field(default_factory=list)


def summarize_result(name: str, content):
    """Keep the complete tool result in the role session."""
    return copy.deepcopy(content)


# LLM-04: Message returned instead of a tool result when the limit is reached (REQ wording).
CAP_REACHED_MESSAGE = "Limit reached; provide the final response"


class ToolLimitReached(RuntimeError):
    """LLM-04: A relay refused dispatch because its resource budget is exhausted."""

    def __init__(self, resource: str):
        """LLM-04: Keep refusal distinct from a successfully returned tool string."""
        super().__init__(f"{CAP_REACHED_MESSAGE}; {resource}")



class ToolBudget:
    """LLM-04: Independent tool-call limits for rule-level and candidate-level work."""

    def __init__(self, rule_cap: int, candidate_cap: int):
        """LLM-04: Set rule-level and candidate-level tool-call caps."""
        self.rule_cap = int(rule_cap)
        self.candidate_cap = int(candidate_cap)
        self.rule_calls = 0
        self.candidate_calls: dict[str, int] = {}
        self.current_candidate: str | None = None
        self.candidate_allowance = self.candidate_cap

    def set_candidate(self, candidate_id) -> None:
        """LLM-04: A candidate is charged separately; None means rule-level work."""
        self.current_candidate = candidate_id

    def consume(self) -> bool:
        """LLM-04: Count one call, or return False without counting if the limit was reached."""
        if self.current_candidate is None:
            if self.rule_calls >= self.rule_cap:
                return False
            self.rule_calls += 1
            return True
        used = self.candidate_calls.get(self.current_candidate, 0)
        if used >= min(self.candidate_cap, self.candidate_allowance):
            return False
        self.candidate_calls[self.current_candidate] = used + 1
        return True

    @property
    def remaining(self) -> int:
        """LLM-04: Remaining dispatch capacity, using the same rule/candidate accounting as consume."""
        if self.current_candidate is None:
            return max(0, self.rule_cap - self.rule_calls)
        return max(0, min(self.candidate_cap, self.candidate_allowance) - self.candidate_calls.get(self.current_candidate, 0))


class Session:
    """One role session: system prompt, history, and tool-call budget.
    A provider rejection may rebuild the request from the current stage card."""

    def __init__(self, system: str, budget: ToolBudget, skill_text: str = ""):
        """Set role instructions and preserve complete tool observations."""
        self.system = system
        self.skill_text = skill_text
        self.runtime_notice: str = ""
        self.budget = budget
        self.messages: list[Message] = []
        self.resumed = 0
        self.output_instruction: str | None = None
        self.retained_evidence: dict = {}

    def add_user(self, text: str) -> None:
        """LLM-01: Append a card as a user turn."""
        self.messages.append(Message("user", text=text))

    def add_assistant(self, text: str | None, tool_calls: list) -> None:
        """LLM-01: Append an LLM response (text/tool calls)."""
        self.messages.append(Message("assistant", text=text, tool_calls=list(tool_calls)))

    def add_tool_results(self, results: list) -> None:
        """LLM-01: Append raw tool results for the next turn."""
        self.messages.append(Message("user", tool_results=list(results)))

    def consume_raw_results(self) -> int:
        """GLB-11: Mark feedback consumed; preserve known semantic tool results and return the processed count."""
        n = 0
        for m in self.messages:
            for r in m.tool_results:
                if r.raw:
                    r.content = summarize_result(r.name, r.content)
                    r.raw = False
                    n += 1
        return n

    def resume(self, card: str, *, preserve_evidence: bool = False, pending_call_ids=(), retain_evidence: bool = True) -> None:
        """GLB-11: Rotate context; a second rotation can drop old tool history while keeping the current card."""
        documents = {"search", "fetch", "catalog", "sections", "read_section", "lookup_rules"}
        keep = documents | {"execute", "dashboard_query"} if preserve_evidence else documents
        retained = ({key: value for key, value in self.retained_evidence.items() if value["tool"] in keep}
                    if retain_evidence else {})
        calls = {call.id: call for message in self.messages for call in message.tool_calls}
        for message in self.messages if retain_evidence else ():
            for result in message.tool_results:
                if result.name in keep:
                    content = copy.deepcopy(result.content)
                    call = calls.get(result.call_id)
                    args = copy.deepcopy(call.args) if call else None
                    key = json.dumps([result.name, args, content], sort_keys=True, default=str)
                    if result.call_id in pending_call_ids:
                        # The client carries this exact call/result pair after the current card.
                        retained.pop(key, None)
                    else:
                        retained[key] = {"tool": result.name, "arguments": args, "result": content}
        self.retained_evidence = retained
        self.messages = [Message("user", text=card)]
        if retained:
            self.add_user(json.dumps({"retained_tool_evidence": list(retained.values())}, ensure_ascii=False, separators=(",", ":")))
        self.output_instruction = None
        self.resumed += 1

    def history_chars(self) -> int:
        """GLB-11: History length in characters, measured by T-GLB-11."""
        return len(json.dumps([m.__dict__ for m in self.messages], ensure_ascii=False, default=lambda o: o.__dict__))

    def checkpoint(self) -> dict:
        """Serialize a role conversation and its consumed tool budget for an interrupted reboot."""
        return {"system": self.system, "skill_text": self.skill_text,
                "runtime_notice": self.runtime_notice,
                "messages": [asdict(message) for message in self.messages],
                "resumed": self.resumed, "output_instruction": self.output_instruction,
                "retained_evidence": copy.deepcopy(self.retained_evidence),
                "budget": {"rule_cap": self.budget.rule_cap, "candidate_cap": self.budget.candidate_cap,
                           "rule_calls": self.budget.rule_calls,
                           "candidate_calls": dict(self.budget.candidate_calls),
                           "current_candidate": self.budget.current_candidate,
                           "candidate_allowance": self.budget.candidate_allowance}}

    @classmethod
    def from_checkpoint(cls, value: dict) -> "Session":
        """Restore the same provider-neutral conversation without replaying tool calls."""
        limits = value["budget"]
        budget = ToolBudget(limits["rule_cap"], limits["candidate_cap"])
        budget.rule_calls = limits["rule_calls"]
        budget.candidate_calls = dict(limits["candidate_calls"])
        budget.current_candidate = limits["current_candidate"]
        budget.candidate_allowance = limits["candidate_allowance"]
        session = cls(value["system"], budget, skill_text=value["skill_text"])
        session.runtime_notice = value["runtime_notice"]
        session.resumed = value["resumed"]
        session.output_instruction = value["output_instruction"]
        session.retained_evidence = copy.deepcopy(value["retained_evidence"])
        session.messages = [Message(message["role"], message["text"],
                                    [ToolCall(**call) for call in message["tool_calls"]],
                                    [ToolResult(**result) for result in message["tool_results"]])
                            for message in value["messages"]]
        return session
