"""Split toolset: one verb-named tool per (resource, action).

Cailash fork addition. The dispatch surface puts every operation of a resource in
one tool behind an `action` parameter, so its annotations must describe the worst
of them: `label` is destructive because `delete` is. A client that decides per tool
whether to ask a human -- agentes.chat reads `readOnlyHint`/`destructiveHint`, then
the verb the tool name starts with -- therefore has to ask before every call, a
`list` included.

This module re-serves the same operations one per tool. Nothing is reimplemented:
each split tool is the dispatch tool with `action` fixed and hidden, and every
parameter that action does not take hidden too (`ValidateActionArguments` already
refused those, so the accepted arguments are unchanged). Results are byte-for-byte
the dispatch tool's.

The split tools are served on their own endpoint (see `__main__.build_http_app`),
never beside the dispatch tools, so clients already configured against the
dispatch catalogue see no new tools.

Naming follows the classifier's vocabulary, and `tests/tools/test_split.py` holds
every name to it:

| level    | annotation                         | name starts with        |
|----------|------------------------------------|-------------------------|
| read     | readOnlyHint                       | get_ / list_ / search_  |
| write    | neither                            | create_ / update_ / add_|
| approval | destructiveHint                    | delete_ / remove_       |

A reversible operation with its own verb (archive, complete, transfer) is named as
the update it is -- `update_cycle_archive` -- so it lands in write rather than in
the classifier's "ambiguous, always ask" bucket.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from types import ModuleType

from fastmcp.server.transforms import GetToolNext, Transform
from fastmcp.tools.base import Tool
from fastmcp.tools.tool_transform import ArgTransform
from mcp.types import ToolAnnotations

from plane_mcp.toolkit.spec import Action

# resource tool -> action -> split tool name. Order is the advertised order.
SPLIT_NAMES: dict[str, dict[str, str]] = {
    "customer": {
        "list": "list_customers",
        "retrieve": "get_customer",
        "create": "create_customer",
        "update": "update_customer",
        "delete": "delete_customer",
        "list_workitems": "list_customer_workitems",
        "manage_workitems": "update_customer_workitems",
    },
    "customer_property": {
        "list": "list_customer_properties",
        "retrieve": "get_customer_property",
        "create": "create_customer_property",
        "update": "update_customer_property",
        "delete": "delete_customer_property",
        "get_values": "get_customer_property_values",
        "set_values": "update_customer_property_values",
    },
    "customer_request": {
        "list": "list_customer_requests",
        "retrieve": "get_customer_request",
        "create": "create_customer_request",
        "update": "update_customer_request",
        "delete": "delete_customer_request",
    },
    "cycle": {
        "list": "list_cycles",
        "retrieve": "get_cycle",
        "create": "create_cycle",
        "update": "update_cycle",
        "delete": "delete_cycle",
        "list_workitems": "list_cycle_workitems",
        "manage_workitems": "update_cycle_workitems",
        "transfer_workitems": "update_cycle_transfer_workitems",
        "complete": "update_cycle_complete",
        "archive": "update_cycle_archive",
        "unarchive": "update_cycle_unarchive",
    },
    "get_pql_reference": {
        "read": "get_pql_reference",
    },
    "initiative": {
        "list": "list_initiatives",
        "retrieve": "get_initiative",
        "create": "create_initiative",
        "update": "update_initiative",
        "delete": "delete_initiative",
        "list_projects": "list_initiative_projects",
        "add_projects": "add_initiative_projects",
        "remove_projects": "remove_initiative_projects",
        "list_workitems": "list_initiative_workitems",
        "manage_workitems": "update_initiative_workitems",
    },
    "intake": {
        "list": "list_intake_workitems",
        "retrieve": "get_intake_workitem",
        "create": "create_intake_workitem",
        "update": "update_intake_workitem",
        "delete": "delete_intake_workitem",
    },
    "label": {
        "list": "list_labels",
        "retrieve": "get_label",
        "create": "create_label",
        "update": "update_label",
        "delete": "delete_label",
    },
    "member": {
        "me": "get_me",
        "list_workspace": "list_workspace_members",
        "list_project": "list_project_members",
        "list_roles": "list_roles",
        "retrieve_role": "get_role",
        "add_to_project": "add_project_member",
        "change_project_role": "update_project_member_role",
        "remove_from_project": "remove_project_member",
        "change_workspace_role": "update_workspace_member_role",
    },
    "milestone": {
        "list": "list_milestones",
        "retrieve": "get_milestone",
        "create": "create_milestone",
        "update": "update_milestone",
        "delete": "delete_milestone",
        "list_workitems": "list_milestone_workitems",
        "manage_workitems": "update_milestone_workitems",
    },
    "module": {
        "list": "list_modules",
        "retrieve": "get_module",
        "create": "create_module",
        "update": "update_module",
        "delete": "delete_module",
        "list_workitems": "list_module_workitems",
        "manage_workitems": "update_module_workitems",
        "archive": "update_module_archive",
        "unarchive": "update_module_unarchive",
    },
    "page": {
        "list": "list_pages",
        "retrieve": "get_page",
        "create": "create_page",
        "update": "update_page",
        "archive": "update_page_archive",
        "delete": "delete_page",
        "set_collection": "update_page_collection",
        "list_workitem_pages": "list_workitem_pages",
        "attach_to_workitem": "add_page_to_workitem",
        "detach_from_workitem": "remove_page_from_workitem",
    },
    "project": {
        "list": "list_projects",
        "retrieve": "get_project",
        "create": "create_project",
        "update": "update_project",
        "delete": "delete_project",
        "archive": "update_project_archive",
        "unarchive": "update_project_unarchive",
        "worklog_summary": "get_project_worklog_summary",
        "get_features": "get_project_features",
        "update_features": "update_project_features",
    },
    "project_estimate": {
        "retrieve": "get_project_estimate",
        "create": "create_project_estimate",
        "update": "update_project_estimate",
        "delete": "delete_project_estimate",
        "link": "update_project_active_estimate",
        "list_points": "list_project_estimate_points",
        "create_points": "create_project_estimate_points",
        "update_point": "update_project_estimate_point",
        "delete_point": "delete_project_estimate_point",
    },
    "release": {
        "list": "list_releases",
        "retrieve": "get_release",
        "create": "create_release",
        "update": "update_release",
        "delete": "delete_release",
        "get_changelog": "get_release_changelog",
        "update_changelog": "update_release_changelog",
        "list_workitems": "list_release_workitems",
        "manage_workitems": "update_release_workitems",
    },
    "release_label": {
        "list": "list_release_labels",
        "create": "create_release_label",
        "update": "update_release_label",
        "delete": "delete_release_label",
        "attach": "add_release_labels",
        "detach": "remove_release_labels",
    },
    "release_tag": {
        "list": "list_release_tags",
        "retrieve": "get_release_tag",
        "create": "create_release_tag",
        "update": "update_release_tag",
        "delete": "delete_release_tag",
    },
    "state": {
        "list": "list_states",
        "retrieve": "get_state",
        "create": "create_state",
        "update": "update_state",
        "delete": "delete_state",
    },
    "work_log": {
        "list": "list_work_logs",
        "create": "create_work_log",
        "update": "update_work_log",
        "delete": "delete_work_log",
    },
    "workitem": {
        "list": "list_workitems",
        "list_archived": "list_archived_workitems",
        "retrieve": "get_workitem",
        "retrieve_by_identifier": "get_workitem_by_identifier",
        "search": "search_workitems",
        "count": "get_workitem_count",
        "create": "create_workitem",
        "update": "update_workitem",
        "delete": "delete_workitem",
        "archive": "update_workitem_archive",
        "manage_assignee": "update_workitem_assignees",
        "manage_label": "update_workitem_labels",
        "read_description_image": "get_workitem_description_image",
    },
    "workitem_activity": {
        "list": "list_workitem_activities",
        "retrieve": "get_workitem_activity",
    },
    "workitem_attachment": {
        "list": "list_workitem_attachments",
        "read": "get_workitem_attachment",
        "download_url": "get_workitem_attachment_download_url",
        "upload_from_url": "create_workitem_attachment_from_url",
        "delete": "delete_workitem_attachment",
    },
    "workitem_comment": {
        "list": "list_workitem_comments",
        "retrieve": "get_workitem_comment",
        "create": "create_workitem_comment",
        "update": "update_workitem_comment",
        "delete": "delete_workitem_comment",
    },
    "workitem_link": {
        "list": "list_workitem_links",
        "retrieve": "get_workitem_link",
        "create": "create_workitem_link",
        "update": "update_workitem_link",
        "delete": "delete_workitem_link",
    },
    "workitem_property": {
        "list": "list_workitem_properties",
        "retrieve": "get_workitem_property",
        "create": "create_workitem_property",
        "update": "update_workitem_property",
        "delete": "delete_workitem_property",
        "manage_type_properties": "update_workitem_type_properties",
        "list_options": "list_workitem_property_options",
        "retrieve_option": "get_workitem_property_option",
        "create_option": "create_workitem_property_option",
        "update_option": "update_workitem_property_option",
        "delete_option": "delete_workitem_property_option",
        "get_value": "get_workitem_property_value",
        "set_value": "update_workitem_property_value",
        "delete_value": "delete_workitem_property_value",
    },
    "workitem_relation": {
        "list": "list_workitem_relations",
        "create": "create_workitem_relation",
        "delete": "delete_workitem_relation",
        "list_definitions": "list_workitem_relation_definitions",
        "create_definition": "create_workitem_relation_definition",
        "update_definition": "update_workitem_relation_definition",
        "delete_definition": "delete_workitem_relation_definition",
    },
    "workitem_type": {
        "list": "list_workitem_types",
        "retrieve": "get_workitem_type",
        "resolve": "create_or_get_workitem_type",
        "create": "create_workitem_type",
        "update": "update_workitem_type",
        "delete": "delete_workitem_type",
        "import_to_project": "add_workitem_types_to_project",
    },
    "workspace": {
        "retrieve": "get_workspace",
        "get_features": "get_workspace_features",
        "update_features": "update_workspace_features",
    },
    "template": {
        "list": "list_templates",
        "create": "create_template",
        "update": "update_template",
        "delete": "delete_template",
    },
    "collection": {
        "list": "list_collections",
        "retrieve": "get_collection",
        "create": "create_collection",
        "update": "update_collection",
        "delete": "delete_collection",
        "list_pages": "list_collection_pages",
        "search_pages": "search_collection_candidate_pages",
        "add_pages": "add_collection_pages",
        "remove_page": "remove_collection_page",
        "list_members": "list_collection_members",
        "add_member": "add_collection_member",
        "update_member": "update_collection_member",
        "remove_member": "remove_collection_member",
    },
    "dashboard": {
        "list": "list_dashboards",
        "retrieve": "get_dashboard",
        "create": "create_dashboard",
        "update": "update_dashboard",
        "delete": "delete_dashboard",
        "copy": "create_dashboard_copy",
        "list_widget_types": "list_dashboard_widget_types",
        "list_widgets": "list_dashboard_widgets",
        "retrieve_widget": "get_dashboard_widget",
        "create_widget": "create_dashboard_widget",
        "update_widget": "update_dashboard_widget",
        "delete_widget": "delete_dashboard_widget",
        "get_chart": "get_dashboard_widget_chart",
        "get_charts": "get_dashboard_charts",
    },
    "view": {
        "list": "list_views",
        "retrieve": "get_view",
        "create": "create_view",
        "update": "update_view",
        "delete": "delete_view",
    },
    "workitem_subscriber": {
        "list": "list_workitem_subscribers",
        "manage": "update_workitem_subscribers",
    },
}

# Operations the dispatch declaration does not mark destructive, but which a human
# should approve: their effect is not undone by calling the opposite operation.
DESTRUCTIVE_OVERRIDES: frozenset[tuple[str, str]] = frozenset(
    {
        # A guest also becomes a guest in every project and leaves every teamspace;
        # promoting them back does not restore those memberships.
        ("member", "change_workspace_role"),
    }
)

# Writes that leave the same state however many times they run.
IDEMPOTENT_VERBS = ("update_", "delete_", "remove_")
IDEMPOTENT_OVERRIDES: frozenset[str] = frozenset({"create_or_get_workitem_type"})

READ_VERBS = ("get_", "list_", "search_")
WRITE_VERBS = ("create_", "update_", "add_")
APPROVAL_VERBS = ("delete_", "remove_", "send_")


@dataclass(frozen=True, slots=True)
class SplitOp:
    """One split tool: a dispatch tool with its action fixed."""

    name: str
    resource: str
    action: Action
    destructive: bool

    @property
    def level(self) -> str:
        """How agentes.chat classifies this tool: read, write or approval."""
        if self.action.read:
            return "read"
        return "approval" if self.destructive else "write"

    @property
    def title(self) -> str:
        return self.name.replace("_", " ").capitalize()

    def annotations(self) -> ToolAnnotations:
        read = self.action.read
        return ToolAnnotations(
            title=self.title,
            readOnlyHint=read,
            destructiveHint=self.destructive,
            idempotentHint=read or self.name.startswith(IDEMPOTENT_VERBS) or self.name in IDEMPOTENT_OVERRIDES,
            openWorldHint=self.action.open_world,
        )

    def description(self, parent: Tool) -> str:
        """The dispatch tool's one-line summary, then this operation's parameters.

        The dispatch footer is left out: it is written for every action of the
        resource and names them in the dispatch vocabulary (`project list`), and
        repeated on each split tool it would double the size of the listing.
        Parameter descriptions are inherited from the dispatch schema unchanged.
        """
        text = parent.description or ""
        summary, found, _ = text.partition("\n\nActions:\n")
        if not found:
            # A tool with no actions block (get_pql_reference) keeps its own text.
            return text
        lines = [summary.strip()]
        if self.action.requires:
            lines.append(f"Requires: {', '.join(self.action.requires)}.")
        if self.action.optional:
            lines.append(f"Optional: {', '.join(self.action.optional)}.")
        if self.action.note:
            lines.append(f"Note: {self.action.note}.")
        return "\n".join(lines)

    def build(self, parent: Tool) -> Tool:
        properties = (parent.parameters or {}).get("properties", {})
        accepted = set(self.action.requires) | set(self.action.optional)
        transforms: dict[str, ArgTransform] = {}
        for param in properties:
            if param == "action":
                transforms[param] = ArgTransform(hide=True, default=self.action.name)
            elif param not in accepted:
                transforms[param] = ArgTransform(hide=True)
            elif param in self.action.requires:
                transforms[param] = ArgTransform(required=True)
        return Tool.from_tool(
            parent,
            name=self.name,
            title=self.title,
            description=self.description(parent),
            annotations=self.annotations(),
            transform_args=transforms,
        )


def split_ops(resources: Sequence[ModuleType]) -> dict[str, SplitOp]:
    """Split tool name -> its operation, in advertised order. Raises on any gap."""
    ops: dict[str, SplitOp] = {}
    for mod in resources:
        names = SPLIT_NAMES.get(mod.NAME)
        if names is None:
            raise ValueError(f"resource {mod.NAME!r} has no entry in SPLIT_NAMES")
        declared = {action.name for action in mod.ACTIONS}
        if set(names) != declared:
            raise ValueError(f"SPLIT_NAMES[{mod.NAME!r}] does not match its actions: {sorted(set(names) ^ declared)}")
        for action in mod.ACTIONS:
            name = names[action.name]
            if name in ops:
                raise ValueError(f"duplicate split tool name: {name}")
            ops[name] = SplitOp(
                name=name,
                resource=mod.NAME,
                action=action,
                destructive=action.destructive or (mod.NAME, action.name) in DESTRUCTIVE_OVERRIDES,
            )
    return ops


def split_alias_table(resources: Sequence[ModuleType]) -> dict[str, tuple[str, str]]:
    """Split tool name -> (resource tool name, action), for logging."""
    return {name: (op.resource, op.action.name) for name, op in split_ops(resources).items()}


class SplitTools(Transform):
    """Serve the split tools in place of the dispatch tools they are built from.

    `list_tools` advertises only split tools, and only those whose dispatch tool is
    registered, so the edition filter carries over. `get_tool` resolves only split
    names: this endpoint is the split catalogue, not a superset of the dispatch one.
    """

    def __init__(self, ops: dict[str, SplitOp]) -> None:
        self._ops = ops
        # A TransformedTool is rebuilt only when its parent changes, which it does
        # not after startup; the listing and every call reuse the same object.
        self._built: dict[str, tuple[Tool, Tool]] = {}

    def _tool(self, op: SplitOp, parent: Tool) -> Tool:
        cached = self._built.get(op.name)
        if cached is not None and cached[0] is parent:
            return cached[1]
        tool = op.build(parent)
        self._built[op.name] = (parent, tool)
        return tool

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        parents = {tool.name: tool for tool in tools}
        return [self._tool(op, parents[op.resource]) for op in self._ops.values() if op.resource in parents]

    async def get_tool(self, name: str, call_next: GetToolNext, *, version=None) -> Tool | None:
        op = self._ops.get(name)
        if op is None:
            return None
        parent = await call_next(op.resource, version=version)
        if parent is None:
            return None
        return self._tool(op, parent)
