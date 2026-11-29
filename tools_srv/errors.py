"""GLB-12(c): Exception for tool-server rejection of LLM argument types or values. The 'invalid_argument: ' prefix distinguishes it from infrastructure errors;
the message is returned to the LLM without stopping the run."""


class InvalidArgument(ValueError):
    """GLB-12(c): Argument type or value rejection."""

    def __str__(self) -> str:
        return "invalid_argument: " + super().__str__()
