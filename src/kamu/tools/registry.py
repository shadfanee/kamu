"""The tool registry: what servers offer, filtered through the policy allowlist."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from kamu.config.policy import Policy, Tier, qualified_name
from kamu.tools.base import ServerHealth, ToolProvider, ToolSpec

log = logging.getLogger("kamu.tools")


@dataclass
class Registry:
    policy: Policy
    providers: dict[str, ToolProvider]
    list_timeout: float = 20
    tools: dict[str, ToolSpec] = field(default_factory=dict)  # qualified -> spec (allowed only)
    health: dict[str, ServerHealth] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    _dropped_logged: set[str] = field(default_factory=set)

    async def refresh(self) -> None:
        """List tools from every provider. A failing server only loses its own tools."""
        results = await asyncio.gather(
            *(self._list(name, p) for name, p in self.providers.items()), return_exceptions=False
        )
        tools: dict[str, ToolSpec] = {}
        warnings: list[str] = []
        for name, specs in results:
            if specs is None:
                # Keep the last known tools of a server that is down, so status can report them.
                tools.update({q: s for q, s in self.tools.items() if s.server == name})
                continue
            offered = []
            for spec in specs:
                q = spec.qualified
                tier = self.policy.tier_of(q)
                if tier is Tier.NEVER:
                    if q in self.policy.tools:
                        warnings.append(
                            f"{name} offers {spec.name}, which the policy marks Never (not offered to the model)"
                        )
                    elif q not in self._dropped_logged:
                        log.info("dropping %s: not in the policy (unlisted tools are Never)", q)
                        self._dropped_logged.add(q)
                    continue
                if tier is Tier.DRAFT and spec.kind != "builtin":
                    warnings.append(f"{q}: only built-in tools can be Draft tier; treating it as Never")
                    continue
                tools[q] = spec
                offered.append(q)
            self.health[name].offered = offered
        self.tools = tools
        self.warnings = warnings
        for w in warnings:
            log.warning("%s", w)

    async def _list(self, name: str, p: ToolProvider) -> tuple[str, list[ToolSpec] | None]:
        h = self.health.setdefault(name, ServerHealth())
        try:
            async with asyncio.timeout(self.list_timeout):
                specs = await p.list_tools()
        except Exception as e:  # noqa: BLE001 - any failure means this server is down
            h.state, h.checked_at, h.detail = "error", time.time(), type(e).__name__
            log.warning("tool server %s is unavailable: %s", name, type(e).__name__)
            return name, None
        except BaseException as e:
            if isinstance(e, (KeyboardInterrupt, SystemExit, asyncio.CancelledError)):
                raise
            h.state, h.checked_at, h.detail = "error", time.time(), type(e).__name__
            return name, None
        h.state, h.checked_at, h.detail = "ok", time.time(), None
        return name, specs

    def offered(self, toolset: str) -> list[ToolSpec]:
        names = self.policy.toolset(toolset)
        return [
            self.tools[q]
            for q in names
            if q in self.tools and self.health.get(self.tools[q].server, ServerHealth()).state != "error"
        ]

    def resolve(self, model_fn: str) -> tuple[str | None, ToolSpec | None]:
        """Map a function name from the model to (qualified name, spec if allowed)."""
        q = qualified_name(model_fn)
        if q is None:
            return None, None
        return q, self.tools.get(q)

    def mark(self, server: str, ok: bool, detail: str | None = None) -> None:
        h = self.health.setdefault(server, ServerHealth())
        if ok:
            h.state = "ok"
        elif detail in ("unavailable", "timeout"):
            h.state = "error"
        else:
            h.state = "degraded"
        h.checked_at = time.time()
        h.detail = detail
