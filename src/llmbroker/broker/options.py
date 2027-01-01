"""The options of one routed call, stated once."""

from dataclasses import dataclass

from llmbroker.models import check_preset


@dataclass(frozen=True, slots=True)
class CallOptions:
    """What a host states about a routed call; passed whole below the public methods."""

    preset: str = "balanced"
    operation: str | None = None
    trace_id: str | None = None
    wait: float | None = None
    fastest_of: int | None = None
    parallel_recovery: bool = True
    response_format: dict | None = None

    def __post_init__(self) -> None:
        check_preset(self.preset)

    def check_racing(self) -> None:
        """Refuse unusable racing options. Apart from construction, because a single
        answer provisions the pool first and that failure is the one its caller sees."""
        width = self.fastest_of
        if isinstance(width, bool) or (
            width is not None and (not isinstance(width, int) or width < 1)
        ):
            raise ValueError(f"fastest_of must be None or a positive int, got {width!r}")
        if not isinstance(self.parallel_recovery, bool):
            # Both validation knobs have historically used ValueError; keep that public
            # contract even though this particular invalid value also has the wrong type.
            raise ValueError(  # noqa: TRY004
                f"parallel_recovery must be True or False, got {self.parallel_recovery!r}",
            )

    @property
    def width(self) -> int:
        """How many candidates open at once."""
        return self.fastest_of or 1

    @property
    def recovery_width(self) -> int:
        """How many open where a model coming back from a cooldown is among them."""
        return 2 if self.parallel_recovery else 1
