"""Public entry point for checked processing plans."""

from __future__ import annotations

from collections.abc import Mapping
from typing import final

import pyxsd as _pyxsd
import pyxsd.pipeline as _pipeline

__all__ = ["Pipeline"]


@final
class Pipeline:
    """Build and run processing plans with an optional resource policy.

    The policy must expose callable ``read`` and ``parse`` methods. The
    facade keeps it by identity and does not invoke it at construction.
    """

    __slots__ = ("_policy",)

    def __init__(self, *, resource_policy: _pyxsd.ResourcePolicy | None = None) -> None:
        if resource_policy is not None:
            from pyxsd.pipeline.adapters import AdapterContext

            AdapterContext("pipeline", resource_policy=resource_policy)
        self._policy = resource_policy

    def builder(self) -> _pipeline.PlanBuilder:
        """Return a new builder for authoring a checked processing plan."""
        from pyxsd.pipeline.plans import PlanBuilder

        return PlanBuilder()

    def compile(
        self,
        source: object,
        *,
        document: _pipeline.PipelineDocument | None = None,
        **options: object,
    ) -> _pipeline.ProcessingPlan:
        """Compile an implemented program source into a processing plan.

        An ``NvdlProgram`` delegates to its ``compile_plan(document)`` and
        therefore requires ``document``; the only accepted option is
        ``dispatch``, forwarded to ``compile_plan``.  An already-built
        ``ProcessingPlan`` is returned unchanged and a ``PlanBuilder`` is
        built with the required ``terminal`` option — for those sources
        ``document`` and unrelated options are rejected rather than ignored.
        The NVDL check is a local import so this module gains no import
        cycle with ``pyxsd.nvdl``.

        :raises ~pyxsd.pipeline.errors.PlanDefinitionError: An NVDL program
            is compiled without a document, or a builder without a terminal.
        :raises TypeError: The source is not an implemented program type, or
            an option does not belong to the source type.
        """
        from pyxsd.nvdl.compiler import NvdlProgram
        from pyxsd.pipeline.errors import PlanDefinitionError
        from pyxsd.pipeline.plans import PlanBuilder, ProcessingPlan

        if isinstance(source, NvdlProgram):
            if document is None:
                raise PlanDefinitionError(
                    "compiling an NvdlProgram requires a document; "
                    "pass document=... to Pipeline.compile()"
                )
            dispatch = options.pop("dispatch", None)
            if options:
                raise TypeError(
                    f"unexpected compile options for an NvdlProgram: {', '.join(sorted(options))}"
                )
            return source.compile_plan(document, dispatch=dispatch)  # type: ignore[arg-type]
        if isinstance(source, ProcessingPlan):
            if document is not None:
                raise TypeError("document is not accepted when compiling a ProcessingPlan")
            if options:
                raise TypeError(
                    f"unexpected compile options for a ProcessingPlan: {', '.join(sorted(options))}"
                )
            return source
        if isinstance(source, PlanBuilder):
            if document is not None:
                raise TypeError("document is not accepted when compiling a PlanBuilder")
            terminal = options.pop("terminal", None)
            if terminal is None:
                raise PlanDefinitionError(
                    "compiling a PlanBuilder requires a terminal; pass terminal=... "
                    "to Pipeline.compile()"
                )
            if options:
                raise TypeError(
                    f"unexpected compile options for a PlanBuilder: {', '.join(sorted(options))}"
                )
            return source.build(terminal)  # type: ignore[arg-type]
        raise TypeError(
            f"unsupported compile source {type(source).__name__!r}: "
            "expected an NvdlProgram, ProcessingPlan, or PlanBuilder"
        )

    def run(
        self,
        plan: _pipeline.ProcessingPlan,
        document: _pipeline.PipelineDocument,
        *,
        destinations: Mapping[str, _pipeline.Destination] | None = None,
    ) -> _pipeline.PipelineResult:
        """Execute the plan once with the supplied destinations.

        Invalidity is returned as a result. An operational failure raises
        :class:`~pyxsd.pipeline.errors.PipelineExecutionError` with a partial
        result.
        """
        from pyxsd.pipeline.executor import execute_plan

        return execute_plan(plan, document, resource_policy=self._policy, destinations=destinations)
