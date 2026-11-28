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

"""Everyday management tools: status changes and budget amounts."""

from dataclasses import dataclass
from enum import Enum
import re
from typing import Any

from fastmcp.exceptions import ToolError
from google.ads.googleads.errors import GoogleAdsException
from mcp.types import ToolAnnotations

from ads_mcp import mutate_utils
from ads_mcp import propose_and_confirm as pac
from ads_mcp.tools import manage_mcp
import ads_mcp.utils as utils

_SIMPLE_ID = re.compile(r"^\d+$")
_COMPOSITE_ID = re.compile(r"^\d+~\d+$")


class StatusEntityType(str, Enum):
    """Entities whose status can be changed with `set_status`."""

    CAMPAIGN = "CAMPAIGN"
    AD_GROUP = "AD_GROUP"
    AD = "AD"
    KEYWORD = "KEYWORD"
    ASSET_GROUP = "ASSET_GROUP"


class EntityStatus(str, Enum):
    """Statuses `set_status` can apply. Removal goes through `mutate`."""

    ENABLED = "ENABLED"
    PAUSED = "PAUSED"


@dataclass(frozen=True)
class _StatusTarget:
    operation_field: str
    collection: str
    resource: str
    label_fields: tuple[str, ...]
    composite_id: bool


_STATUS_TARGETS: dict[str, _StatusTarget] = {
    StatusEntityType.CAMPAIGN.value: _StatusTarget(
        operation_field="campaign_operation",
        collection="campaigns",
        resource="campaign",
        label_fields=("campaign.name",),
        composite_id=False,
    ),
    StatusEntityType.AD_GROUP.value: _StatusTarget(
        operation_field="ad_group_operation",
        collection="adGroups",
        resource="ad_group",
        label_fields=("campaign.name", "ad_group.name"),
        composite_id=False,
    ),
    StatusEntityType.AD.value: _StatusTarget(
        operation_field="ad_group_ad_operation",
        collection="adGroupAds",
        resource="ad_group_ad",
        label_fields=("campaign.name", "ad_group.name", "ad_group_ad.ad.id"),
        composite_id=True,
    ),
    StatusEntityType.KEYWORD.value: _StatusTarget(
        operation_field="ad_group_criterion_operation",
        collection="adGroupCriteria",
        resource="ad_group_criterion",
        label_fields=(
            "campaign.name",
            "ad_group.name",
            "ad_group_criterion.keyword.text",
        ),
        composite_id=True,
    ),
    StatusEntityType.ASSET_GROUP.value: _StatusTarget(
        operation_field="asset_group_operation",
        collection="assetGroups",
        resource="asset_group",
        label_fields=("campaign.name", "asset_group.name"),
        composite_id=False,
    ),
}


def _enum_value(value: Any) -> str:
    return value.value if isinstance(value, Enum) else str(value).upper()


def _normalize_entity_id(raw_id: str, target: _StatusTarget) -> str:
    """Accepts an ID or a full resource name and returns the ID part."""
    entity_id = utils.extract_id(str(raw_id).strip())
    pattern = _COMPOSITE_ID if target.composite_id else _SIMPLE_ID
    if not pattern.match(entity_id):
        expected = (
            "'{ad_group_id}~{id}' (e.g. '456~789')"
            if target.composite_id
            else "digits (e.g. '456')"
        )
        raise ToolError(
            f"Error: Invalid ID '{raw_id}'. Expected {expected} or the full "
            "resource name."
        )
    return entity_id


def _search(service: Any, customer_id: str, query: str) -> list[Any]:
    try:
        return list(service.search(customer_id=customer_id, query=query))
    except GoogleAdsException as exc:
        raise ToolError(utils.format_google_ads_error(exc)) from exc


def _row_values(row: Any) -> dict[str, Any]:
    """Converts a GoogleAdsRow to a nested dict with enum names."""
    return mutate_utils.message_to_dict(type(row).pb(row), True)


@manage_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True)
)
def set_status(
    customer_id: str | int,
    entity_type: StatusEntityType,
    entity_ids: list[str],
    status: EntityStatus,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Pauses or enables campaigns, ad groups, ads, keywords or asset groups.

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call `set_status` with `validate_only=True` (the default). The tool returns `change_items` with each entity's current and new status, plus a `checksum`, without changing anything.
    2. Present the `change_items` to the user and wait for explicit user approval.
    3. Only after user confirmation, call `set_status` with `validate_only=False`, the exact same parameters and the `checksum` returned by the previous `validate_only=True` call.

    Args:
        customer_id: Google Ads Customer ID (digits or hyphenated, e.g. '1234567890').
        entity_type: 'CAMPAIGN', 'AD_GROUP', 'AD', 'KEYWORD' or 'ASSET_GROUP'.
        entity_ids: IDs or resource names of the entities. CAMPAIGN, AD_GROUP and ASSET_GROUP take their ID (e.g. '456'); AD and KEYWORD take '{ad_group_id}~{ad_id}' or '{ad_group_id}~{criterion_id}' (e.g. '456~789').
        status: 'ENABLED' or 'PAUSED'. To remove an entity use the `mutate` tool.
        login_customer_id: Optional manager customer ID to use as the login-customer-id header.
        validate_only: If True (default), validates and returns proposed `change_items` and a `checksum` without changing anything. If False, requires `checksum` from a prior `validate_only=True` call to commit.
        checksum: Checksum returned by a prior `validate_only=True` call. Required when `validate_only=False`.
    """
    cleaned_customer_id = utils.clean_customer_id(customer_id)
    if not cleaned_customer_id:
        raise ToolError("Error: 'customer_id' must contain digits.")

    type_upper = _enum_value(entity_type)
    target = _STATUS_TARGETS.get(type_upper)
    if target is None:
        valid_types = ", ".join(_STATUS_TARGETS)
        raise ToolError(
            f"Error: Invalid entity_type '{entity_type}'. Must be one of: "
            f"{valid_types}."
        )

    status_upper = _enum_value(status)
    if status_upper not in EntityStatus.__members__:
        raise ToolError(
            f"Error: Invalid status '{status}'. Must be ENABLED or PAUSED. "
            "Use the `mutate` tool to remove entities."
        )

    if not entity_ids:
        raise ToolError("Error: 'entity_ids' must contain at least one ID.")

    resource_names = sorted(
        {
            f"customers/{cleaned_customer_id}/{target.collection}/"
            f"{_normalize_entity_id(raw_id, target)}"
            for raw_id in entity_ids
        }
    )

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    service = utils.get_googleads_service_from_client(
        ga_client, "GoogleAdsService"
    )

    current: dict[str, tuple[str, str]] = {}
    if validate_only:
        quoted_names = ", ".join(f"'{name}'" for name in resource_names)
        fields = [
            f"{target.resource}.resource_name",
            f"{target.resource}.status",
            *target.label_fields,
        ]
        query = (
            f"SELECT {', '.join(fields)} FROM {target.resource} "
            f"WHERE {target.resource}.resource_name IN ({quoted_names})"
        )
        for row in _search(service, cleaned_customer_id, query):
            values = _row_values(row)
            name = mutate_utils.dig(values, f"{target.resource}.resource_name")
            labels = (
                mutate_utils.dig(values, field) for field in target.label_fields
            )
            status_value = mutate_utils.dig(values, f"{target.resource}.status")
            current[name] = (
                " › ".join(str(label) for label in labels if label),
                str(status_value or ""),
            )

    operations = [
        {
            target.operation_field: {
                "update": {"resource_name": name, "status": status_upper},
                "update_mask": "status",
            }
        }
        for name in resource_names
    ]

    change_items = []
    for name in resource_names:
        label, current_status = current.get(name, ("", ""))
        change_items.append(
            pac.ChangeItem(
                operation="UPDATE",
                entity_readable=type_upper.replace("_", " ").title(),
                primary_key_readable=f"{label} ({name})" if label else name,
                field_readable="status",
                value_readable=status_upper,
                original_value_readable=current_status,
            )
        )

    return mutate_utils.run_guarded_mutate(
        tool_name="set_status",
        customer_id=cleaned_customer_id,
        operations=operations,
        validate_only=validate_only,
        checksum=checksum,
        change_items=change_items,
        error_prefix=f"Failed to set {type_upper.lower()} status",
        client=ga_client,
    )


@manage_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True)
)
def update_budget(
    customer_id: str | int,
    amount: float,
    campaign_id: str | None = None,
    budget_id: str | None = None,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Changes the amount of a campaign budget, in the account currency.

    Give either `campaign_id` (the budget the campaign uses) or `budget_id`. If
    the budget is shared, the proposal warns that the new amount applies to
    every campaign using it.

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call `update_budget` with `validate_only=True` (the default). The tool returns `change_items` with the current and new amount, plus a `checksum`, without changing anything.
    2. Present the `change_items` to the user and wait for explicit user approval.
    3. Only after user confirmation, call `update_budget` with `validate_only=False`, the exact same parameters and the `checksum` returned by the previous `validate_only=True` call.

    Args:
        customer_id: Google Ads Customer ID (digits or hyphenated, e.g. '1234567890').
        amount: New budget amount in the account currency (e.g. 15.5 for 15.50 a day). Rounded to 2 decimals.
        campaign_id: ID of the campaign whose budget to change. Use this or `budget_id`.
        budget_id: ID of the campaign budget to change. Use this or `campaign_id`.
        login_customer_id: Optional manager customer ID to use as the login-customer-id header.
        validate_only: If True (default), validates and returns proposed `change_items` and a `checksum` without changing anything. If False, requires `checksum` from a prior `validate_only=True` call to commit.
        checksum: Checksum returned by a prior `validate_only=True` call. Required when `validate_only=False`.
    """
    cleaned_customer_id = utils.clean_customer_id(customer_id)
    if not cleaned_customer_id:
        raise ToolError("Error: 'customer_id' must contain digits.")
    if (campaign_id is None) == (budget_id is None):
        raise ToolError(
            "Error: Provide exactly one of 'campaign_id' or 'budget_id'."
        )
    if amount is None or amount <= 0:
        raise ToolError("Error: 'amount' must be greater than 0.")

    amount_micros = int(round(amount * 100)) * 10_000

    lookup_id = utils.extract_id(str(campaign_id or budget_id).strip())
    if not _SIMPLE_ID.match(lookup_id):
        raise ToolError(f"Error: Invalid ID '{campaign_id or budget_id}'.")

    budget_fields = (
        "campaign_budget.resource_name, campaign_budget.name, "
        "campaign_budget.amount_micros, campaign_budget.reference_count, "
        "customer.currency_code"
    )
    if campaign_id is not None:
        query = (
            f"SELECT campaign.name, {budget_fields} FROM campaign "
            f"WHERE campaign.id = {lookup_id}"
        )
    else:
        query = (
            f"SELECT {budget_fields} FROM campaign_budget "
            f"WHERE campaign_budget.id = {lookup_id}"
        )

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    service = utils.get_googleads_service_from_client(
        ga_client, "GoogleAdsService"
    )
    rows = _search(service, cleaned_customer_id, query)
    if not rows:
        entity = "Campaign" if campaign_id is not None else "Campaign budget"
        raise ToolError(f"Error: {entity} '{lookup_id}' was not found.")

    values = _row_values(rows[0])
    budget = values.get("campaign_budget", {})
    budget_name = budget.get("resource_name")
    if not budget_name:
        raise ToolError(
            f"Error: Campaign '{lookup_id}' has no campaign budget to change."
        )
    currency = mutate_utils.dig(values, "customer.currency_code") or ""
    current_micros = int(budget.get("amount_micros") or 0)
    reference_count = int(budget.get("reference_count") or 0)
    label = budget.get("name") or budget_name

    operations = [
        {
            "campaign_budget_operation": {
                "update": {
                    "resource_name": budget_name,
                    "amount_micros": amount_micros,
                },
                "update_mask": "amount_micros",
            }
        }
    ]
    change_items = [
        pac.ChangeItem(
            operation="UPDATE",
            entity_readable="Campaign Budget",
            primary_key_readable=f"{label} ({budget_name})",
            field_readable="amount",
            value_readable=f"{amount_micros / 1_000_000:.2f} {currency}".strip(),
            original_value_readable=(
                f"{current_micros / 1_000_000:.2f} {currency}".strip()
            ),
        )
    ]
    proposal_extras = {}
    if reference_count > 1:
        proposal_extras["warning"] = (
            f"This budget is shared by {reference_count} campaigns; the new "
            "amount applies to all of them."
        )

    return mutate_utils.run_guarded_mutate(
        tool_name="update_budget",
        customer_id=cleaned_customer_id,
        operations=operations,
        validate_only=validate_only,
        checksum=checksum,
        change_items=change_items,
        proposal_extras=proposal_extras,
        error_prefix="Failed to update campaign budget",
        client=ga_client,
    )
