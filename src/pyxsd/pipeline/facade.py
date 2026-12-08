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
