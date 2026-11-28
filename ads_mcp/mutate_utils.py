# Copyright 2026 zstergios.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Shared engine for the tools built on GoogleAdsService.Mutate.

Operations are accepted as Google Ads API JSON (snake_case or camelCase),
validated by Google Ads with ``validate_only=True`` and committed in one atomic
request through the propose & confirm workflow.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import logging
import re
from typing import Any

from fastmcp.exceptions import ToolError
from google.ads.googleads.client import GoogleAdsClient
from google.ads.googleads.errors import GoogleAdsException
from google.api_core import protobuf_helpers
from google.protobuf import json_format
from google.protobuf.message import Message as PbMessage

from ads_mcp import propose_and_confirm as pac
import ads_mcp.utils as utils

logger = logging.getLogger(__name__)

# GoogleAdsService.Mutate accepts up to 10,000 operations per request. A lower
# limit keeps every proposal small enough for a person to review.
MAX_OPERATIONS = 2000

# Resources per type whose current values are read to show before/after.
MAX_CURRENT_VALUE_LOOKUPS = 200

# Longest value shown in a single change item.
MAX_READABLE_CHARS = 2000

_ACTIONS = {"create": "CREATE", "update": "UPDATE", "remove": "REMOVE"}

_CAMEL_BOUNDARY = re.compile(r"(?<!^)(?=[A-Z])")

_RESOURCE_NAME_PATTERN = re.compile(r"^customers/\d+(/[A-Za-z]+/[\d~-]+)?$")

_EMPTY = "(empty)"


@dataclass(frozen=True)
class ParsedOperation:
    """A parsed MutateOperation with the metadata needed to describe it."""

    index: int
    mutate_operation: Any
    operation_field: str
    action: str
    mask_paths: tuple[str, ...]

    @property
    def resource_type(self) -> str:
        """The GAQL resource of the operation, e.g. 'ad_group_criterion'."""
        return self.operation_field.removesuffix("_operation")

    @property
    def entity_readable(self) -> str:
        """A readable entity name, e.g. 'Ad Group Criterion'."""
        words = self.resource_type.split("_")
        return " ".join(word.capitalize() for word in words)

    def inner_pb(self) -> PbMessage:
        """The per-resource operation, e.g. a CampaignOperation protobuf."""
        mutate_pb = type(self.mutate_operation).pb(self.mutate_operation)
        return getattr(mutate_pb, self.operation_field)

    def payload_pb(self) -> PbMessage | None:
        """The create or update message, or None for a remove."""
        if self.action == "REMOVE":
            return None
        return getattr(self.inner_pb(), self.action.lower())

    @property
    def resource_name(self) -> str:
        """The resource name targeted (may be a temporary id for creates)."""
        if self.action == "REMOVE":
            return self.inner_pb().remove
        payload = self.payload_pb()
        if "resource_name" in payload.DESCRIPTOR.fields_by_name:
            return payload.resource_name
        return ""


def to_snake_case(name: str) -> str:
    """Converts a camelCase name to snake_case; snake_case stays unchanged."""
    return _CAMEL_BOUNDARY.sub("_", name).lower()


def normalize_mask_paths(update_mask: Any) -> list[str]:
    """Normalizes an update mask given as a string, a list or {'paths': []}.

    Paths may use snake_case or camelCase segments and are returned in
    snake_case, which is what the protobuf FieldMask expects.
    """
    if update_mask is None or update_mask == "":
        return []
    if isinstance(update_mask, Mapping):
        update_mask = update_mask.get("paths", [])
    if isinstance(update_mask, str):
        update_mask = update_mask.split(",")
    if not isinstance(update_mask, Sequence):
        raise ToolError(
            "Error: 'update_mask' must be a comma separated string or a list "
            "of field paths."
        )

    paths: list[str] = []
    for raw_path in update_mask:
        path = str(raw_path).strip()
        if path:
            segments = (to_snake_case(part) for part in path.split("."))
            paths.append(".".join(segments))
    return paths


def parse_operations(
    client: GoogleAdsClient,
    operations: Sequence[Mapping[str, Any]],
) -> list[ParsedOperation]:
    """Parses and checks Google Ads API JSON operations.

    Raises:
        ToolError: when an operation is malformed, with its index.
    """
    if not operations:
        raise ToolError(
            "Error: 'operations' must contain at least one operation."
        )
    if len(operations) > MAX_OPERATIONS:
        raise ToolError(
            f"Error: At most {MAX_OPERATIONS} operations are allowed per "
            f"call; got {len(operations)}. Split them into smaller batches."
        )
    return [
        _parse_operation(client, index, raw)
        for index, raw in enumerate(operations)
    ]


def _parse_operation(
    client: GoogleAdsClient,
    index: int,
    raw: Mapping[str, Any],
) -> ParsedOperation:
    location = f"operations[{index}]"
    if not isinstance(raw, Mapping) or len(raw) != 1:
        raise ToolError(
            f"Error: {location} must be an object with exactly one key that "
            "names the operation type, e.g. {'campaign_operation': {...}}."
        )

    ((raw_field, raw_body),) = raw.items()
    operation_field = to_snake_case(str(raw_field))
    if not isinstance(raw_body, Mapping):
        raise ToolError(f"Error: {location}.{raw_field} must be an object.")

    mutate_operation = client.get_type("MutateOperation")
    mutate_pb = type(mutate_operation).pb(mutate_operation)
    if operation_field not in mutate_pb.DESCRIPTOR.fields_by_name:
        raise ToolError(
            f"Error: {location}: unknown operation type '{raw_field}'. Use a "
            "MutateOperation field such as campaign_operation, "
            "campaign_budget_operation, ad_group_operation, "
            "ad_group_ad_operation, ad_operation, "
            "ad_group_criterion_operation, campaign_criterion_operation, "
            "asset_operation or campaign_asset_operation."
        )

    body = dict(raw_body)
    snake_mask = body.pop("update_mask", None)
    camel_mask = body.pop("updateMask", None)
    mask_paths = normalize_mask_paths(
        snake_mask if snake_mask is not None else camel_mask
    )

    try:
        json_format.ParseDict({operation_field: body}, mutate_pb)
    except json_format.ParseError as exc:
        raise ToolError(
            f"Error: {location} could not be parsed: {exc}"
        ) from exc

    inner = getattr(mutate_pb, operation_field)
    action = _detect_action(inner)
    if action is None:
        raise ToolError(
            f"Error: {location}.{raw_field} must contain exactly one of "
            "'create', 'update' or 'remove'."
        )

    if action == "UPDATE":
        mask_paths = mask_paths or _computed_mask_paths(inner.update)
        if not mask_paths:
            raise ToolError(
                f"Error: {location}: 'update' sets no fields to change. Add "
                "the new values, or list the fields to clear in "
                "'update_mask'."
            )
        if (
            "resource_name" in inner.update.DESCRIPTOR.fields_by_name
            and not inner.update.resource_name
        ):
            raise ToolError(
                f"Error: {location}: 'update.resource_name' is required."
            )
        inner.update_mask.paths.extend(mask_paths)
    elif mask_paths:
        raise ToolError(
            f"Error: {location}: 'update_mask' is only valid with 'update'."
        )

    if action == "REMOVE" and not inner.remove:
        raise ToolError(
            f"Error: {location}: 'remove' must be the resource name to remove."
        )

    return ParsedOperation(
        index=index,
        mutate_operation=mutate_operation,
        operation_field=operation_field,
        action=action,
        mask_paths=tuple(mask_paths),
    )


def _detect_action(inner: PbMessage) -> str | None:
    """Returns CREATE, UPDATE or REMOVE for a per-resource operation."""
    if "operation" in inner.DESCRIPTOR.oneofs_by_name:
        return _ACTIONS.get(inner.WhichOneof("operation") or "")
    # Operations such as SmartCampaignSettingOperation only support update.
    if "update" in inner.DESCRIPTOR.fields_by_name and inner.HasField("update"):
        return "UPDATE"
    return None


def _computed_mask_paths(update: PbMessage) -> list[str]:
    """Builds update mask paths from the fields set on an update message."""
    mask = protobuf_helpers.field_mask(None, update)
    return [path for path in mask.paths if path != "resource_name"]


def message_to_dict(message: PbMessage, with_defaults: bool) -> dict[str, Any]:
    """Converts a protobuf message to a dict with enum names as strings."""
    return json_format.MessageToDict(
        message,
        preserving_proto_field_name=True,
        always_print_fields_with_no_presence=with_defaults,
    )


def dig(values: Mapping[str, Any], path: str) -> Any:
    """Returns the value at a dotted path of a nested dict, or None."""
    current: Any = values
    for part in path.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return None
        current = current[part]
    return current


def readable(value: Any) -> str:
    """Formats a value for a change item, shortened when very long."""
    if value is None or value == [] or value == {}:
        return _EMPTY
    text = (
        json.dumps(value, ensure_ascii=False, sort_keys=True)
        if isinstance(value, (dict, list))
        else str(value)
    )
    if len(text) > MAX_READABLE_CHARS:
        return text[:MAX_READABLE_CHARS] + "…"
    return text


def fetch_current_values(
    service: Any,
    customer_id: str,
    parsed: Sequence[ParsedOperation],
) -> dict[str, dict[str, Any]]:
    """Reads the current values of the fields that updates will change.

    This is best effort: a resource type GAQL cannot read is skipped, so the
    proposal simply shows no original value for it.

    Returns:
        Mapping of resource name to {field path: current value}.
    """
    targets: dict[str, dict[str, set[str]]] = {}
    for op in parsed:
        resource_name = op.resource_name
        if op.action != "UPDATE" or not _RESOURCE_NAME_PATTERN.match(
            resource_name
        ):
            continue
        per_type = targets.setdefault(op.resource_type, {})
        per_type.setdefault(resource_name, set()).update(op.mask_paths)

    current: dict[str, dict[str, Any]] = {}
    for resource_type, per_resource in targets.items():
        names = sorted(per_resource)[:MAX_CURRENT_VALUE_LOOKUPS]
        paths = sorted({path for name in names for path in per_resource[name]})
        fields = [f"{resource_type}.resource_name"] + [
            f"{resource_type}.{path}" for path in paths
        ]
        quoted_names = ", ".join(f"'{name}'" for name in names)
        query = (
            f"SELECT {', '.join(fields)} FROM {resource_type} "
            f"WHERE {resource_type}.resource_name IN ({quoted_names})"
        )
        try:
            rows = service.search(customer_id=customer_id, query=query)
            for row in rows:
                row_values = message_to_dict(type(row).pb(row), True)
                resource_values = row_values.get(resource_type, {})
                name = resource_values.get("resource_name")
                if name:
                    current[name] = {
                        path: dig(resource_values, path) for path in paths
                    }
        except Exception as exc:  # Best effort, never blocks a proposal.
            logger.info(
                "Could not read current values of %s: %s", resource_type, exc
            )
    return current


def describe_operations(
    parsed: Sequence[ParsedOperation],
    current_values: Mapping[str, Mapping[str, Any]],
) -> list[pac.ChangeItem]:
    """Builds readable change items for parsed operations."""
    items: list[pac.ChangeItem] = []
    for op in parsed:
        resource_name = op.resource_name

        if op.action == "REMOVE":
            items.append(
                pac.ChangeItem(
                    operation="REMOVE",
                    entity_readable=f"{op.entity_readable} (irreversible)",
                    primary_key_readable=resource_name,
                    field_readable="resource_name",
                    value_readable=resource_name,
                )
            )
            continue

        if op.action == "CREATE":
            values = message_to_dict(op.payload_pb(), False)
            items.extend(
                pac.build_change_items(
                    operation="CREATE",
                    entity_readable=op.entity_readable,
                    primary_key_readable=_creation_label(resource_name, values),
                    fields={
                        key: readable(value)
                        for key, value in values.items()
                        if key != "resource_name"
                    },
                )
            )
            continue

        values = message_to_dict(op.payload_pb(), True)
        current = current_values.get(resource_name, {})
        items.extend(
            pac.build_change_items(
                operation="UPDATE",
                entity_readable=op.entity_readable,
                primary_key_readable=resource_name,
                fields={
                    path: readable(dig(values, path)) for path in op.mask_paths
                },
                original_fields={
                    path: readable(current[path])
                    for path in op.mask_paths
                    if path in current
                },
            )
        )
    return items


def _creation_label(resource_name: str, values: Mapping[str, Any]) -> str:
    """Labels a new resource by name or keyword text when it has one."""
    name = values.get("name") or dig(values, "keyword.text")
    label = f"(new) {name}" if name else "(new)"
    return f"{label} {resource_name}".strip() if resource_name else label


def build_request(
    client: GoogleAdsClient,
    customer_id: str,
    parsed: Sequence[ParsedOperation],
    partial_failure: bool,
) -> Any:
    """Builds a MutateGoogleAdsRequest for the parsed operations."""
    request = client.get_type("MutateGoogleAdsRequest")
    request.customer_id = customer_id
    request.mutate_operations.extend([op.mutate_operation for op in parsed])
    request.partial_failure = partial_failure
    return request


def find_invalid_operations(
    client: GoogleAdsClient,
    service: Any,
    customer_id: str,
    parsed: Sequence[ParsedOperation],
) -> dict[int, str]:
    """Validates operations one by one and returns those Google would reject.

    Runs a single validate-only request with partial failure enabled.

    Returns:
        Mapping of operation index to the reason it would fail.

    Raises:
        ToolError: when the request fails as a whole (e.g. no access).
    """
    request = build_request(client, customer_id, parsed, partial_failure=True)
    request.validate_only = True
    try:
        response = service.mutate(request=request)
    except GoogleAdsException as exc:
        return _errors_by_index(exc.failure.errors, exc)
    return _partial_failure_errors(client, response)


def _partial_failure_errors(client: GoogleAdsClient, response: Any) -> dict:
    status = getattr(response, "partial_failure_error", None)
    if status is None or not status.code:
        return {}
    failure_type = type(client.get_type("GoogleAdsFailure"))
    errors = []
    for detail in status.details:
        errors.extend(failure_type.deserialize(detail.value).errors)
    return _errors_by_index(errors)


def _errors_by_index(
    errors: Sequence[Any], exc: GoogleAdsException | None = None
) -> dict[int, str]:
    by_index: dict[int, str] = {}
    for error in errors:
        elements = error.location.field_path_elements
        if not elements or elements[0].field_name != "mutate_operations":
            if exc is not None:
                raise ToolError(utils.format_google_ads_error(exc)) from exc
            raise ToolError(f"Google Ads API Error: {error.message}")
        index = elements[0].index
        by_index[index] = (
            f"{by_index[index]}; {error.message}"
            if index in by_index
            else error.message
        )
    return by_index


def format_commit_response(
    customer_id: str,
    parsed: Sequence[ParsedOperation],
    response: Any,
) -> str:
    """Summarizes a committed MutateGoogleAdsResponse as JSON."""
    results = []
    for op, item in zip(parsed, response.mutate_operation_responses):
        item_pb = type(item).pb(item)
        result_field = item_pb.WhichOneof("response")
        resource_name = (
            getattr(getattr(item_pb, result_field), "resource_name", "")
            if result_field
            else ""
        )
        results.append(
            {
                "operation": op.action,
                "entity": op.entity_readable,
                "resource_name": resource_name or op.resource_name,
                "status": "OK" if result_field else "FAILED",
            }
        )

    payload: dict[str, Any] = {
        "status": "COMMITTED",
        "customer_id": customer_id,
        "results": results,
    }
    partial_error = getattr(response, "partial_failure_error", None)
    if partial_error is not None and partial_error.code:
        payload["status"] = "PARTIALLY_COMMITTED"
        payload["partial_failure_error"] = partial_error.message
    return json.dumps(payload, indent=2, ensure_ascii=False)


def run_guarded_mutate(
    *,
    tool_name: str,
    customer_id: str | int,
    operations: Sequence[Mapping[str, Any]],
    validate_only: bool,
    checksum: str | None,
    login_customer_id: str | int | None = None,
    partial_failure: bool = False,
    change_items: Sequence[pac.ChangeItem] | None = None,
    payload_extras: Mapping[str, Any] | None = None,
    proposal_extras: Mapping[str, Any] | None = None,
    error_prefix: str = "Failed to execute mutate operations",
    client: GoogleAdsClient | None = None,
) -> str:
    """Runs operations through the propose & confirm workflow.

    Args:
        tool_name: Name bound into the checksum so proposals of one tool can
            not be confirmed through another.
        customer_id: Google Ads customer ID.
        operations: Google Ads API JSON operations (see `parse_operations`).
        validate_only: True to propose, False to commit.
        checksum: Checksum from the proposal, required to commit.
        login_customer_id: Optional manager account ID.
        partial_failure: Commit valid operations even if others fail.
        change_items: Custom change items; generated when omitted.
        payload_extras: Extra tool parameters bound into the checksum.
        proposal_extras: Extra keys merged into the proposal JSON.
        error_prefix: Prefix of error messages.
        client: An existing Google Ads client to reuse.
    """
    cleaned_customer_id = utils.clean_customer_id(customer_id)
    if not cleaned_customer_id:
        raise ToolError("Error: 'customer_id' must contain digits.")

    ga_client = client or utils.get_googleads_client(
        login_customer_id=login_customer_id
    )
    service = utils.get_googleads_service_from_client(
        ga_client, "GoogleAdsService"
    )
    parsed = parse_operations(ga_client, operations)

    if change_items is None:
        current_values = (
            fetch_current_values(service, cleaned_customer_id, parsed)
            if validate_only
            else {}
        )
        change_items = describe_operations(parsed, current_values)

    operation_payload = {
        "tool": tool_name,
        "partial_failure": partial_failure,
        "operations": [op.mutate_operation for op in parsed],
        **dict(payload_extras or {}),
    }
    request = build_request(
        ga_client, cleaned_customer_id, parsed, partial_failure
    )
    validation_warnings: list[str] = []

    def _validate() -> None:
        request.validate_only = True
        response = service.mutate(request=request)
        partial_error = getattr(response, "partial_failure_error", None)
        if partial_error is not None and partial_error.code:
            validation_warnings.append(partial_error.message)

    def _commit() -> str:
        request.validate_only = False
        response = service.mutate(request=request)
        return format_commit_response(cleaned_customer_id, parsed, response)

    result = pac.propose_and_confirm(
        customer_id=cleaned_customer_id,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=operation_payload,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix=error_prefix,
    )
    if not validate_only:
        return result

    extras = dict(proposal_extras or {})
    if validation_warnings:
        extras["validation_warnings"] = validation_warnings
    if any(op.action == "REMOVE" for op in parsed):
        extras["irreversible"] = (
            "This proposal removes resources. Removed resources can not be "
            "restored; make sure the user approves each removal."
        )
    return merge_proposal(result, extras)


def merge_proposal(proposal_json: str, extras: Mapping[str, Any]) -> str:
    """Adds extra keys to a proposal JSON returned by propose_and_confirm."""
    if not extras:
        return proposal_json
    proposal = json.loads(proposal_json)
    proposal.update(extras)
    return json.dumps(proposal, indent=2, ensure_ascii=False)
