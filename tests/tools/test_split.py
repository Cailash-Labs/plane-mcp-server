"""The split toolset: one verb-named tool per operation, on its own endpoint (Cailash fork).

Three promises, each pinned here:

1. Every operation of the dispatch surface has exactly one split tool, and its name
   and annotations put it in the agentes.chat level it belongs to (read, write or
   approval) -- the reason the toolset exists.
2. A split tool does exactly what the dispatch tool does for that action: same SDK
   call, same result, same accepted arguments.
3. The dispatch catalogue is untouched: same tools, and none of the split names
   leak into it.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from fastmcp import Client, FastMCP
from plane.models.labels import PaginatedLabelResponse

from plane_mcp.instructions import SPLIT_SERVER_INSTRUCTIONS
from plane_mcp.middleware import PlaneLoggingMiddleware
from plane_mcp.server import _configured
from plane_mcp.tools import register_tools
from plane_mcp.tools.editions import COMMUNITY_HIDDEN
from plane_mcp.tools.registry import RESOURCES, alias_table
from plane_mcp.tools.split import (
    APPROVAL_VERBS,
    READ_VERBS,
    SPLIT_NAMES,
    WRITE_VERBS,
    split_alias_table,
    split_ops,
)

from .test_dispatch import NEEDS_FIXTURE, _call_args


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _outcome(coro):
    """A tool run's result, or the error it raised, in a comparable form.

    `SpyClient` answers with stand-ins some results cannot serialise; both tools
    then fail the same way, which is still the same behaviour.
    """
    try:
        result = _run(coro)
    except Exception as exc:  # noqa: BLE001 - the comparison is the point
        return ("error", type(exc).__name__, str(exc))
    return ("ok", result.content, result.structured_content)


@pytest.fixture(scope="module")
def ops():
    return split_ops(RESOURCES)


@pytest.fixture(scope="module")
def split_server():
    mcp = FastMCP("split")
    register_tools(mcp, toolset="split")
    return mcp


@pytest.fixture(scope="module")
def dispatch_server():
    mcp = FastMCP("dispatch")
    register_tools(mcp)
    return mcp


@pytest.fixture(scope="module")
def split_tools(split_server):
    return {tool.name: tool for tool in _run(split_server.list_tools())}


# --- 1. the catalogue and its classification ----------------------------------


def test_every_action_of_every_resource_has_one_split_tool(ops):
    covered = {(op.resource, op.action.name) for op in ops.values()}
    declared = {(mod.NAME, action.name) for mod in RESOURCES for action in mod.ACTIONS}
    assert covered == declared
    assert len(ops) == len(declared) == 233


def test_split_names_has_no_entry_for_an_unknown_resource():
    assert set(SPLIT_NAMES) == {mod.NAME for mod in RESOURCES}


def test_a_resource_missing_from_the_table_fails_loudly(monkeypatch):
    monkeypatch.delitem(SPLIT_NAMES, "label")
    with pytest.raises(ValueError, match="label"):
        split_ops(RESOURCES)


def test_the_listing_is_exactly_the_split_catalogue_in_order(split_tools, ops):
    assert list(split_tools) == list(ops)


@pytest.mark.parametrize("name", sorted(split_ops(RESOURCES)))
def test_name_and_annotations_agree_on_the_agentes_level(name, ops, split_tools):
    """agentes.chat reads readOnlyHint, then destructiveHint, then the leading verb."""
    op = ops[name]
    hints = split_tools[name].annotations
    if op.level == "read":
        assert hints.readOnlyHint is True and hints.destructiveHint is False
        assert name.startswith(READ_VERBS), f"{name} is a read but does not start with {READ_VERBS}"
    elif op.level == "write":
        assert hints.readOnlyHint is False and hints.destructiveHint is False
        # With neither hint set, the verb alone decides; anything else is "ambiguous".
        assert name.startswith(WRITE_VERBS), f"{name} is a write but does not start with {WRITE_VERBS}"
    else:
        # destructiveHint alone decides; the verb is only kept from contradicting it.
        assert hints.readOnlyHint is False and hints.destructiveHint is True
        assert not name.startswith(READ_VERBS), f"{name} needs approval but reads as a read"
        if op.action.destructive:
            assert name.startswith(APPROVAL_VERBS), f"{name} deletes but does not start with {APPROVAL_VERBS}"


def test_every_dispatch_destructive_action_still_needs_approval(ops):
    for op in ops.values():
        if op.action.destructive:
            assert op.level == "approval", op.name


@pytest.mark.parametrize(
    ("name", "level"),
    [
        ("list_workitems", "read"),
        ("get_workitem", "read"),
        ("search_workitems", "read"),
        ("get_pql_reference", "read"),
        ("create_workitem", "write"),
        ("update_workitem", "write"),
        ("create_workitem_comment", "write"),
        ("update_cycle_archive", "write"),
        ("add_project_member", "write"),
        ("delete_workitem", "approval"),
        ("remove_project_member", "approval"),
        # Not destructive in the dispatch declaration, but not undone by its opposite.
        ("update_workspace_member_role", "approval"),
    ],
)
def test_known_operations_land_where_expected(name, level, ops):
    assert ops[name].level == level


def test_idempotent_hint(split_tools):
    assert split_tools["get_label"].annotations.idempotentHint is True
    assert split_tools["update_label"].annotations.idempotentHint is True
    assert split_tools["delete_label"].annotations.idempotentHint is True
    assert split_tools["create_label"].annotations.idempotentHint is False
    # Finds or creates; never duplicates.
    assert split_tools["create_or_get_workitem_type"].annotations.idempotentHint is True


def test_open_world_carries_over(split_tools):
    assert split_tools["create_workitem_attachment_from_url"].annotations.openWorldHint is True
    assert split_tools["list_labels"].annotations.openWorldHint is False


@pytest.mark.parametrize("name", sorted(split_ops(RESOURCES)))
def test_schema_exposes_exactly_what_the_action_accepts(name, ops, split_tools):
    op = ops[name]
    schema = split_tools[name].parameters
    assert "action" not in schema["properties"]
    assert set(schema["properties"]) == set(op.action.requires) | set(op.action.optional)
    assert set(schema.get("required", [])) == set(op.action.requires)


def test_split_names_never_collide_with_a_retired_name_for_another_operation():
    retired = alias_table()
    split = split_alias_table(RESOURCES)
    clashes = {n: (retired[n], split[n]) for n in retired.keys() & split.keys() if retired[n] != split[n]}
    assert not clashes


def test_community_edition_hides_the_same_resources(monkeypatch):
    monkeypatch.setenv("PLANE_EDITION", "community")
    mcp = FastMCP("split-community")
    register_tools(mcp, toolset="split")
    resources = {
        op.resource for op in split_ops(RESOURCES).values() if op.name in {t.name for t in _run(mcp.list_tools())}
    }
    assert resources == {mod.NAME for mod in RESOURCES} - COMMUNITY_HIDDEN
    assert _run(mcp.get_tool("list_customers")) is None


def test_an_unknown_toolset_is_refused():
    with pytest.raises(ValueError, match="toolset"):
        register_tools(FastMCP("x"), toolset="bogus")


def test_split_instructions_name_split_tools(ops):
    import re

    named = set(re.findall(r"`([a-z_]+)`", SPLIT_SERVER_INSTRUCTIONS))
    assert named and named <= set(ops)


# --- 2. same behaviour as the dispatch tool -----------------------------------


def _cases():
    for name, op in split_ops(RESOURCES).items():
        mod = next(m for m in RESOURCES if m.NAME == op.resource)
        yield pytest.param(name, mod, op.action, id=name)


@pytest.mark.parametrize(("name", "mod", "action"), list(_cases()))
def test_a_split_tool_makes_the_dispatch_tools_call_and_returns_its_result(
    name, mod, action, dispatch_server, split_server, spy
):
    if (mod.NAME, action.name) in NEEDS_FIXTURE:
        pytest.skip("needs populated remote state; covered by test_attachments.py")
    # Through get_tool, as a call is served: the `registered` fixture holds the
    # listing's copies, whose output schema is stripped, which changes the result.
    dispatch = _run(dispatch_server.get_tool(mod.NAME))
    args = _call_args(mod, action, dispatch)

    expected = _outcome(dispatch.run(args))
    expected_calls = [(c.method, c.kwargs) for c in spy.recorder.calls]
    spy.recorder.calls.clear()

    split = _run(split_server.get_tool(name))
    actual = _outcome(split.run({k: v for k, v in args.items() if k != "action"}))
    actual_calls = [(c.method, c.kwargs) for c in spy.recorder.calls]

    assert actual_calls == expected_calls
    assert actual == expected


def test_an_argument_the_operation_does_not_take_is_refused(split_server, spy):
    """The dispatch endpoint refuses it in middleware; here the schema has no such field."""

    async def call():
        async with Client(_configured(FastMCP("split-mw"), "split")) as client:
            return await client.call_tool("list_labels", {"project_id": "p", "label_id": "l"}, raise_on_error=False)

    result = _run(call())
    assert result.is_error
    assert "label_id" in result.content[0].text
    assert not spy.recorder.calls


def test_a_call_through_the_full_middleware_stack_reaches_the_sdk(spy):
    spy.returns["labels.list"] = PaginatedLabelResponse(
        results=[],
        next_cursor="n",
        prev_cursor="p",
        next_page_results=False,
        prev_page_results=False,
        count=0,
        total_pages=1,
        total_results=0,
        total_count=0,
    )

    async def call():
        async with Client(_configured(FastMCP("split-mw"), "split")) as client:
            # per_page sent as a string is repaired by CoerceArguments, as on the dispatch endpoint.
            return await client.call_tool("list_labels", {"project_id": "p", "per_page": "5"})

    result = _run(call())
    assert not result.is_error
    call = spy.recorder.only()
    assert call.method == "labels.list"
    assert call.kwargs["project_id"] == "p"
    assert call.kwargs["params"]["per_page"] == 5


def test_a_missing_required_argument_is_refused_before_the_sdk(split_server, spy):
    async def call():
        async with Client(_configured(FastMCP("split-mw"), "split")) as client:
            return await client.call_tool("get_label", {"project_id": "p"}, raise_on_error=False)

    result = _run(call())
    assert result.is_error
    assert "label_id" in result.content[0].text
    assert not spy.recorder.calls


def test_the_log_records_resource_and_action_for_a_split_name():
    from types import SimpleNamespace

    context = SimpleNamespace(method="tools/call", message=SimpleNamespace(name="get_label", arguments={}))
    middleware = PlaneLoggingMiddleware(aliases=split_alias_table(RESOURCES))
    assert middleware._operation(context) == {"tool": "get_label", "resource": "label", "action": "retrieve"}
    # The dispatch server serves no such tool, so it does not pretend to know which ran.
    assert PlaneLoggingMiddleware()._operation(context) == {"tool": "get_label", "resource": "get_label"}


# --- 3. the dispatch catalogue is unchanged -----------------------------------


def test_the_dispatch_server_still_lists_only_dispatch_tools(registered):
    assert set(registered) == {mod.NAME for mod in RESOURCES}


def test_split_only_names_do_not_resolve_on_the_dispatch_server(ops):
    mcp = FastMCP("dispatch")
    register_tools(mcp)
    retired = alias_table()
    split_only = [name for name in ops if name not in retired and name not in {m.NAME for m in RESOURCES}]
    assert split_only
    for name in split_only:
        assert _run(mcp.get_tool(name)) is None, name


def test_dispatch_names_do_not_resolve_on_the_split_server(split_server):
    for mod in RESOURCES:
        if mod.NAME == "get_pql_reference":
            continue  # already verb-named; the split tool keeps the name
        assert _run(split_server.get_tool(mod.NAME)) is None, mod.NAME


def test_the_dispatch_listing_does_not_depend_on_the_split_module():
    """Registering a split server first must not change the dispatch listing."""

    def listing():
        mcp = FastMCP("dispatch")
        register_tools(mcp)
        return json.dumps([t.to_mcp_tool().model_dump(exclude_none=True) for t in _run(mcp.list_tools())])

    before = listing()
    register_tools(FastMCP("split"), toolset="split")
    assert listing() == before


def test_stdio_serves_dispatch_unless_told_otherwise(monkeypatch):
    from plane_mcp.server import get_stdio_mcp

    def names():
        return {tool.name for tool in _run(get_stdio_mcp().list_tools())}

    monkeypatch.delenv("PLANE_MCP_TOOLSET", raising=False)
    assert "workitem" in names()
    monkeypatch.setenv("PLANE_MCP_TOOLSET", "split")
    assert "list_workitems" in names() and "workitem" not in names()
