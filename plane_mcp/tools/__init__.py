"""Consolidated tool surface: one action-dispatch tool per Plane resource."""

from __future__ import annotations

from fastmcp import FastMCP
from fastmcp.utilities.logging import get_logger

from plane_mcp.toolkit import StripOutputSchemas
from plane_mcp.tools.legacy import LegacyNames

logger = get_logger(__name__)


TOOLSETS = ("dispatch", "split")


def register_tools(mcp: FastMCP, *, legacy_names: bool = True, toolset: str = "dispatch") -> int:
    """Register every resource tool. Returns the number advertised.

    `toolset="dispatch"` is the catalogue every existing client uses: one tool per
    resource, with an `action` parameter. `toolset="split"` advertises one
    verb-named tool per operation instead (see `split.py`) and nothing else, for
    clients that decide per tool whether a call needs approval.
    """
    if toolset not in TOOLSETS:
        raise ValueError(f"unknown toolset {toolset!r}; expected one of {', '.join(TOOLSETS)}")
    # Imported here, not at module scope: `registry` imports the resource modules
    # out of this package, so a top-level import would run while this module is
    # still initialising.
    from plane_mcp.tools.editions import edition, hidden_tools
    from plane_mcp.tools.registry import RESOURCES, alias_table

    hidden = hidden_tools()
    advertised = [mod for mod in RESOURCES if mod.NAME not in hidden]
    for mod in advertised:
        mod.register(mcp)

    if toolset == "split":
        from plane_mcp.tools.split import SplitTools, split_ops

        ops = split_ops(advertised)
        # Added before StripOutputSchemas so it is handed the registered tools
        # themselves, not per-listing copies, and can reuse what it builds.
        mcp.add_transform(SplitTools(ops))
        mcp.add_transform(StripOutputSchemas())
        count = len(ops)
    else:
        mcp.add_transform(StripOutputSchemas())
        if legacy_names:
            mcp.add_transform(LegacyNames(alias_table()))
        count = len(advertised)

    # Several clients cap how many tools they load and drop the rest silently.
    # One number in the log lets an operator compare against their client's limit.
    logger.info("Plane MCP: advertising %d tools (edition: %s, toolset: %s)", count, edition(), toolset)
    return count
