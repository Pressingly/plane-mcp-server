"""Adapt plane-sdk to the response shapes the self-hosted Plane API returns (Moneta fork).

plane-sdk's models are written against Plane Cloud. Our self-hosted Plane
(``plane/apps/api``) answers the same routes with shapes those models reject:

* ``IssueSerializer.to_representation`` returns ``assignees`` and ``labels`` as bare
  UUID strings unless they are in ``expand``, but ``WorkItemDetail`` declares them as
  ``list[UserLite]`` / ``list[Label]``. Every ``retrieve_work_item`` without that
  expand failed validation, and so did ``add/remove_work_item_label/assignee``, which
  retrieve before they update — the update was never sent (FOSS-224).
* ``BaseSerializer`` expands a foreign key into a nested object (``parent`` becomes
  ``{}`` when unset), while the SDK types those fields ``str | None``.
  The cycle-issue and module-issue lists serve work items through the same
  serializer, so they get the same treatment.
* ``cycle_view=current`` on the cycle list returns a bare list, and
  ``external_id`` + ``external_source`` on the work-item list returns a single
  object; the SDK expects a paginated envelope for both.
* plane-sdk 0.3 lists projects, cycles, modules and workspace members through
  ``*-lite`` routes, and work item relations through ``dependencies/`` and
  ``work-item-relations/``. None of those exist on the self-hosted ``/api/v1``, so
  they are served from the full routes (``projects/``, ``cycles/``, ``modules/``,
  ``members/``, ``relations/``) and reshaped into the models the SDK expects.
  ``members/`` applies no filters, so the member filters run here.
* Relations have no remove route on ``/api/v1`` at all: ``relations/`` serves GET and
  POST only. The web app removes one through the app route
  ``issues/<id>/remove-relation/`` (``IssueRelationViewSet.remove_relation``), so
  both of the SDK's remove calls go there. That route authenticates by session
  only, which mPass establishes from the id_token Bearer, so it needs the Cognito
  connection; an ``X-Api-Key``-only connection is refused before the call.
* There is no workspace-wide work-item list and no workspace state catalogue, so an
  unscoped list, or a state call without a project, fails with a message naming
  ``project_id`` instead of an opaque 404.

:class:`SelfHostedPlaneClient` swaps in resource subclasses that normalise those
payloads before validating them into the SDK's own models, so the tool return types
and their output schemas are unchanged.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from fastmcp.exceptions import ToolError
from plane import PlaneClient
from plane.api.base_resource import BaseResource
from plane.api.cycles import Cycles
from plane.api.modules import Modules
from plane.api.projects import Projects
from plane.api.work_items import WorkItems
from plane.api.work_items.base import prepare_work_item_params
from plane.api.work_items.custom_relations import WorkItemCustomRelations
from plane.api.work_items.dependencies import WorkItemDependencies
from plane.api.workspace_states import WorkspaceStates
from plane.api.workspaces import Workspaces
from plane.errors.errors import HttpError
from plane.models.cycles import PaginatedCycleLiteResponse, PaginatedCycleResponse, PaginatedCycleWorkItemResponse
from plane.models.modules import PaginatedModuleLiteResponse, PaginatedModuleWorkItemResponse
from plane.models.projects import PaginatedProjectLiteResponse
from plane.models.query_params import (
    CycleLiteListQueryParams,
    LiteListQueryParams,
    MemberListQueryParams,
    ProjectLiteListQueryParams,
    RetrieveQueryParams,
    WorkItemQueryParams,
)
from plane.models.work_items import (
    CreateWorkItemDependency,
    PaginatedWorkItemResponse,
    WorkItem,
    WorkItemDependencyResponse,
    WorkItemDetail,
    WorkItemWithRelationType,
)
from plane.models.workspaces import PaginatedWorkspaceMemberResponse
from requests import Response

RELATIONS_ALWAYS_EXPANDED = ("assignees", "labels")

NO_WORKSPACE_LIST = (
    "This Plane server has no workspace-wide work item list: pass project_id "
    "(`project list` returns the project ids) and list one project at a time."
)

NO_WORKSPACE_STATES = (
    "This Plane server keeps workflow states per project and has no workspace state catalogue: "
    "pass project_id (`project list` returns the project ids)."
)

NO_RELATION_TEMPLATE = (
    "Work item {item} has no relation with {related}, so there is nothing to remove. "
    "`workitem_relation list` shows its relations."
)

ALREADY_REMOVED_TEMPLATE = (
    "The relation between work items {item} and {related} is gone, but Plane answered 500,"
    " so its activity entry may be missing."
)

NOT_A_WORK_ITEM_ID = (
    "related_workitem_id must be a work item UUID, not {value!r}. "
    "`workitem retrieve_by_identifier` turns an identifier like FOSS-12 into one."
)

NOT_IN_PROJECT_TEMPLATE = (
    "Work item {item} is not in project {project}, so no relation was removed. "
    "Pass the project_id of the project the work item belongs to."
)

UNEXPECTED_REMOVAL_RESPONSE = (
    "Plane answered the relation removal with an unexpected response (HTTP {status}), "
    "so it may not have been removed. `workitem_relation list` shows whether it is still there."
)

SIGNED_IN_ONLY = (
    "Removing a relation needs a signed-in (Cognito) connection: Plane removes relations only through "
    "its web app's session-authenticated route, which an API-key connection cannot reach."
)

# The fields UserLiteSerializer sends for each member, which are all a filter can match.
MEMBER_TEXT_FILTERS = ("first_name", "last_name", "email", "display_name")


def _id_typed_fields(model: type) -> frozenset[str]:
    return frozenset(name for name, field in model.model_fields.items() if field.annotation == (str | None))


_WORK_ITEM_ID_FIELDS = _id_typed_fields(WorkItem)
_WORK_ITEM_DETAIL_ID_FIELDS = _id_typed_fields(WorkItemDetail)


def collapse_expanded_fields(payload: Mapping[str, Any], id_fields: frozenset[str]) -> dict[str, Any]:
    """Reduce expanded objects on ``str``-typed fields to their id, keeping the object as ``<field>_detail``.

    A null foreign key can still expand to a non-empty object without an id (a
    serializer with writable fields renders its defaults), so ``_detail`` is only
    kept when the object identifies something.
    """
    collapsed: dict[str, Any] = {}
    for key, value in payload.items():
        if key in id_fields and isinstance(value, Mapping):
            collapsed[key] = value.get("id")
            if value.get("id"):
                collapsed[f"{key}_detail"] = dict(value)
        else:
            collapsed[key] = value
    return collapsed


def _as_reference(value: Any, **defaults: Any) -> Any:
    return {"id": value, **defaults} if isinstance(value, str) else value


def normalize_work_item_detail(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Shape a self-hosted work-item payload so it validates as ``WorkItemDetail``."""
    normalized = collapse_expanded_fields(payload, _WORK_ITEM_DETAIL_ID_FIELDS)
    normalized["assignees"] = [_as_reference(a) for a in normalized.get("assignees") or []]
    normalized["labels"] = [_as_reference(lb, name="") for lb in normalized.get("labels") or []]
    return normalized


def as_page(response: Any) -> Any:
    """Wrap a bare list or a single object in the paginated envelope the SDK expects."""
    if isinstance(response, list):
        results = response
    elif isinstance(response, Mapping) and "results" not in response:
        results = [response]
    else:
        return response
    count = len(results)
    return {
        "results": results,
        "count": count,
        "total_count": count,
        "total_results": count,
        "total_pages": 1,
        "next_cursor": "",
        "prev_cursor": "",
        "next_page_results": False,
        "prev_page_results": False,
    }


def normalize_work_item_page(response: Any) -> Any:
    page = as_page(response)
    return {
        **page,
        "results": [collapse_expanded_fields(item, _WORK_ITEM_ID_FIELDS) for item in page.get("results") or []],
    }


def with_relations_expanded(params: RetrieveQueryParams | None) -> dict[str, Any]:
    """Query params for a retrieve, with ``assignees`` and ``labels`` always expanded."""
    query = params.model_dump(exclude_none=True) if params else {}
    requested = [name.strip() for name in query.get("expand", "").split(",") if name.strip()]
    return {**query, "expand": ",".join(dict.fromkeys([*requested, *RELATIONS_ALWAYS_EXPANDED]))}


def lite_query(params: LiteListQueryParams | None) -> dict[str, Any] | None:
    """Ordering and paging params for a full list route, from the SDK's lite params.

    ``include_archived`` has no counterpart on the full routes, and the lite cycle
    ``status`` filter is spelled ``cycle_view`` there.
    """
    if params is None:
        return None
    query = params.to_query_params()
    query.pop("include_archived", None)
    if "status" in query:
        query["cycle_view"] = query.pop("status")
    return query or None


def _contains(value: Any, wanted: str) -> bool:
    return isinstance(value, str) and wanted.lower() in value.lower()


def member_matches(member: Mapping[str, Any], filters: Mapping[str, Any]) -> bool:
    """Apply the name and email filters the self-hosted ``members/`` route ignores.

    They match case-insensitively on a substring and combine with AND. The payload
    carries no role slug, activity or bot flag, so those filters are refused before
    a call gets here (:mod:`plane_mcp.moneta.trims`), never treated as a match.
    """
    return all(_contains(member.get(name), filters[name]) for name in MEMBER_TEXT_FILTERS if filters.get(name))


def dependency_groups(response: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Reshape ``relations/`` (``{type: [{issue_id, project_id}]}``) into dependency groups."""
    return {
        relation_type: [
            {"id": entry.get("issue_id"), "project_id": entry.get("project_id"), "relation_type": relation_type}
            for entry in entries or []
            if isinstance(entry, Mapping)
        ]
        for relation_type, entries in response.items()
        if isinstance(entries, list)
    }


def canonical_work_item_id(value: str) -> str:
    """``value`` in the lowercase hyphenated form Plane lists ids in."""
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise ToolError(NOT_A_WORK_ITEM_ID.format(value=value)) from None


def relation_type_with(groups: Mapping[str, list[Mapping[str, Any]]], related_id: str) -> str | None:
    """The first relation type, from this work item's side, under which ``related_id`` is listed.

    Where the pair shares more than one relation, Plane removes the most recently
    created one, which may not be the type returned here, so the removal's activity
    entry can then be labelled with the other type.
    """
    return next((kind for kind, entries in groups.items() if any(e.get("id") == related_id for e in entries)), None)


def _relations_route(workspace_slug: str, project_id: str, work_item_id: str) -> str:
    return f"{workspace_slug}/projects/{project_id}/work-items/{work_item_id}/relations"


def _work_item_route(workspace_slug: str, project_id: str, work_item_id: str) -> str:
    return f"{workspace_slug}/projects/{project_id}/work-items/{work_item_id}"


def _ensure_in_project(resource: BaseResource, workspace_slug: str, project_id: str, work_item_id: str) -> None:
    """Refuse unless ``work_item_id`` belongs to ``project_id``.

    Neither ``relations/`` nor the remove route checks that the work item is in the
    project in the URL, so a removal would otherwise reach a work item in any project
    the caller can reach. The v1 work-item read is scoped to the project.
    """
    not_in_project = ToolError(NOT_IN_PROJECT_TEMPLATE.format(item=work_item_id, project=project_id))
    try:
        work_item = resource._get(
            _work_item_route(workspace_slug, project_id, work_item_id), params={"fields": "id,project"}
        )
    except HttpError as error:
        if error.status_code == 404:
            raise not_in_project from None
        raise
    if not isinstance(work_item, Mapping):
        raise ToolError(SIGNED_IN_ONLY)
    if not _same_id(work_item.get("project"), project_id) or not _same_id(work_item.get("id"), work_item_id):
        raise not_in_project


def _same_id(listed: Any, given: str) -> bool:
    try:
        return UUID(str(listed)) == UUID(str(given))
    except ValueError:
        return False


def _relation_groups(
    resource: BaseResource, workspace_slug: str, project_id: str, work_item_id: str
) -> dict[str, list[dict[str, Any]]]:
    """The pair groups ``relations/`` lists; anything but JSON means the sign-in proxy answered instead."""
    response = resource._get(_relations_route(workspace_slug, project_id, work_item_id))
    if not isinstance(response, Mapping):
        raise ToolError(SIGNED_IN_ONLY)
    return dependency_groups(response)


def remove_relation_url(base_path: str, workspace_slug: str, project_id: str, work_item_id: str) -> str:
    """The app route the web app removes a relation through; ``base_path`` ends in ``/api/v1``."""
    app_api = base_path.rstrip("/").removesuffix("/v1")
    return f"{app_api}/workspaces/{workspace_slug}/projects/{project_id}/issues/{work_item_id}/remove-relation/"


def remove_relation(
    resource: BaseResource, workspace_slug: str, project_id: str, work_item_id: str, related_work_item_id: str
) -> None:
    """Remove the relation between two work items, in whichever direction it was created.

    The app route deletes the first relation it finds between the pair and answers
    500 when there is none, so the pair is checked against ``relations/`` first.
    The body carries ``relation_type`` from this work item's side, as the web app
    sends it: the route ignores it, but the activity entry it queues is labelled
    with it. Redirects are not followed: a redirect means the request never got past the
    sign-in proxy, and following it would turn the POST into a GET that succeeds;
    for the same reason only a 204 counts as a removal.
    A 500 is what the route answers when the relation vanished after the check (a
    concurrent removal, or a lagging read replica), so it is re-checked before it is
    reported as a failure. The work item is first checked to be in ``project_id``,
    because neither Plane route checks it.
    """
    if not resource.config.access_token:
        raise ToolError(SIGNED_IN_ONLY)
    related_id = canonical_work_item_id(related_work_item_id)
    _ensure_in_project(resource, workspace_slug, project_id, work_item_id)
    relation_type = relation_type_with(_relation_groups(resource, workspace_slug, project_id, work_item_id), related_id)
    if relation_type is None:
        raise ToolError(NO_RELATION_TEMPLATE.format(item=work_item_id, related=related_id))
    response = resource.session.post(
        remove_relation_url(resource.config.base_path, workspace_slug, project_id, work_item_id),
        headers=resource._headers(),
        json={"relation_type": relation_type, "related_issue": related_id},
        timeout=resource.config.timeout,
        allow_redirects=False,
    )
    if response.is_redirect:
        raise ToolError(SIGNED_IN_ONLY)
    if response.status_code == 500 and _pair_is_gone(resource, workspace_slug, project_id, work_item_id, related_id):
        raise ToolError(ALREADY_REMOVED_TEMPLATE.format(item=work_item_id, related=related_id))
    resource._handle_response(response)
    _require_no_content(response)


def _require_no_content(response: Response) -> None:
    """The route answers 204 on a removal; any other success means something else answered."""
    if response.status_code == 204:
        return
    if "text/html" in response.headers.get("content-type", "").lower():
        raise ToolError(SIGNED_IN_ONLY)
    raise ToolError(UNEXPECTED_REMOVAL_RESPONSE.format(status=response.status_code))


def _pair_is_gone(
    resource: BaseResource, workspace_slug: str, project_id: str, work_item_id: str, related_id: str
) -> bool:
    try:
        groups = _relation_groups(resource, workspace_slug, project_id, work_item_id)
    except (HttpError, ToolError):
        return False
    return relation_type_with(groups, related_id) is None


class SelfHostedDependencies(WorkItemDependencies):
    """Dependencies served from the self-hosted ``relations/`` route."""

    def list(self, workspace_slug: str, project_id: str, work_item_id: str) -> WorkItemDependencyResponse:
        response = self._get(_relations_route(workspace_slug, project_id, work_item_id))
        return WorkItemDependencyResponse.model_validate(dependency_groups(response or {}))

    def create(
        self,
        workspace_slug: str,
        project_id: str,
        work_item_id: str,
        data: CreateWorkItemDependency,
    ) -> list[WorkItemWithRelationType]:
        self._post(
            _relations_route(workspace_slug, project_id, work_item_id),
            {"relation_type": data.relation_type, "issues": data.work_item_ids},
        )
        return [
            WorkItemWithRelationType(id=target, project_id=project_id, relation_type=data.relation_type)
            for target in data.work_item_ids
        ]

    def remove(self, workspace_slug: str, project_id: str, work_item_id: str, related_work_item_id: str) -> None:
        remove_relation(self, workspace_slug, project_id, work_item_id, related_work_item_id)


class SelfHostedCustomRelations(WorkItemCustomRelations):
    """Custom relation definitions are a Plane Cloud feature, so there are none to list.

    Every relation lives in the one ``relations/`` system, so removing a "custom" one
    removes the relation between the pair like a dependency removal does.
    """

    def list(self, workspace_slug: str, project_id: str, work_item_id: str) -> dict[str, list[Any]]:
        return {}

    def remove(self, workspace_slug: str, project_id: str, work_item_id: str, related_work_item_id: str) -> None:
        remove_relation(self, workspace_slug, project_id, work_item_id, related_work_item_id)


class SelfHostedWorkItems(WorkItems):
    def __init__(self, config: Any) -> None:
        super().__init__(config)
        self.dependencies = SelfHostedDependencies(config)
        self.custom_relations = SelfHostedCustomRelations(config)

    def retrieve(
        self,
        workspace_slug: str,
        project_id: str,
        work_item_id: str,
        params: RetrieveQueryParams | None = None,
    ) -> WorkItemDetail:
        response = self._get(
            f"{workspace_slug}/projects/{project_id}/work-items/{work_item_id}",
            params=with_relations_expanded(params),
        )
        return WorkItemDetail.model_validate(normalize_work_item_detail(response))

    def retrieve_by_identifier(
        self,
        workspace_slug: str,
        project_identifier: str,
        issue_identifier: int,
        params: RetrieveQueryParams | None = None,
    ) -> WorkItemDetail:
        response = self._get(
            f"{workspace_slug}/work-items/{project_identifier}-{issue_identifier}",
            params=with_relations_expanded(params),
        )
        return WorkItemDetail.model_validate(normalize_work_item_detail(response))

    def list(
        self,
        workspace_slug: str,
        project_id: str,
        params: WorkItemQueryParams | None = None,
    ) -> PaginatedWorkItemResponse:
        response = self._get(
            f"{workspace_slug}/projects/{project_id}/work-items",
            params=prepare_work_item_params(params),
        )
        return PaginatedWorkItemResponse.model_validate(normalize_work_item_page(response))

    def list_workspace(self, workspace_slug: str, params: WorkItemQueryParams | None = None) -> Any:
        raise ToolError(NO_WORKSPACE_LIST)


class SelfHostedCycles(Cycles):
    def list(
        self, workspace_slug: str, project_id: str, params: Mapping[str, Any] | None = None
    ) -> PaginatedCycleResponse:
        response = self._get(f"{workspace_slug}/projects/{project_id}/cycles", params=params)
        return PaginatedCycleResponse.model_validate(as_page(response))

    def list_lite(
        self, workspace_slug: str, project_id: str, params: CycleLiteListQueryParams | None = None
    ) -> PaginatedCycleLiteResponse:
        response = self._get(f"{workspace_slug}/projects/{project_id}/cycles", params=lite_query(params))
        return PaginatedCycleLiteResponse.model_validate(as_page(response))

    def list_work_items(
        self,
        workspace_slug: str,
        project_id: str,
        cycle_id: str,
        params: WorkItemQueryParams | Mapping[str, Any] | None = None,
    ) -> PaginatedCycleWorkItemResponse:
        response = self._get(
            f"{workspace_slug}/projects/{project_id}/cycles/{cycle_id}/cycle-issues",
            params=prepare_work_item_params(params),
        )
        return PaginatedCycleWorkItemResponse.model_validate(normalize_work_item_page(response))


class SelfHostedModules(Modules):
    def list_lite(
        self, workspace_slug: str, project_id: str, params: LiteListQueryParams | None = None
    ) -> PaginatedModuleLiteResponse:
        response = self._get(f"{workspace_slug}/projects/{project_id}/modules", params=lite_query(params))
        return PaginatedModuleLiteResponse.model_validate(as_page(response))

    def list_work_items(
        self,
        workspace_slug: str,
        project_id: str,
        module_id: str,
        params: WorkItemQueryParams | Mapping[str, Any] | None = None,
    ) -> PaginatedModuleWorkItemResponse:
        response = self._get(
            f"{workspace_slug}/projects/{project_id}/modules/{module_id}/module-issues",
            params=prepare_work_item_params(params),
        )
        return PaginatedModuleWorkItemResponse.model_validate(normalize_work_item_page(response))


class SelfHostedProjects(Projects):
    def list_lite(
        self, workspace_slug: str, params: ProjectLiteListQueryParams | None = None
    ) -> PaginatedProjectLiteResponse:
        response = self._get(f"{workspace_slug}/projects", params=lite_query(params))
        return PaginatedProjectLiteResponse.model_validate(as_page(response))


class SelfHostedWorkspaces(Workspaces):
    def get_members_lite(
        self, workspace_slug: str, params: MemberListQueryParams | None = None
    ) -> PaginatedWorkspaceMemberResponse:
        response = self._get(f"{workspace_slug}/members")
        filters = params.model_dump(exclude_none=True) if params else {}
        members = [m for m in as_page(response or [])["results"] if member_matches(m, filters)]
        return PaginatedWorkspaceMemberResponse.model_validate(as_page(members))


class SelfHostedWorkspaceStates(WorkspaceStates):
    """The workspace state catalogue is Plane Cloud's; the self-hosted API has no ``states/`` at workspace level."""

    def _unavailable(self, *args: Any, **kwargs: Any) -> Any:
        raise ToolError(NO_WORKSPACE_STATES)

    list = retrieve = retrieve_by_external_id = create = update = delete = _unavailable


class SelfHostedPlaneClient(PlaneClient):
    """``PlaneClient`` whose resources speak the self-hosted Plane API's routes and response shapes."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.work_items = SelfHostedWorkItems(self.config)
        self.cycles = SelfHostedCycles(self.config)
        self.modules = SelfHostedModules(self.config)
        self.projects = SelfHostedProjects(self.config)
        self.workspaces = SelfHostedWorkspaces(self.config)
        self.workspace_states = SelfHostedWorkspaceStates(self.config)
