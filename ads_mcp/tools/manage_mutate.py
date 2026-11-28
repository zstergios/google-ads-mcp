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

"""Generic, guarded GoogleAdsService.Mutate tool."""

from typing import Any

from mcp.types import ToolAnnotations

from ads_mcp import mutate_utils
from ads_mcp.tools import manage_mcp


@manage_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True)
)
def mutate(
    customer_id: str | int,
    operations: list[dict[str, Any]],
    partial_failure: bool = False,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Creates, updates or removes any Google Ads resource in one atomic request.

    Use it for everything the other tools do not cover: campaigns, campaign
    budgets, ad groups, ads (e.g. responsive search ads), keywords and negative
    keywords, bids, targeting criteria (locations, languages, ad schedules,
    devices), conversion goals and asset links (campaign_asset, ad_group_asset,
    customer_asset, asset_group_asset).

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call `mutate` with `validate_only=True` (the default). Google Ads validates every operation and nothing changes. The tool returns `change_items` (with current values where they can be read) and a `checksum`.
    2. Present the `change_items` to the user and wait for explicit user approval. Point out removals, which are irreversible.
    3. Only after user confirmation, call `mutate` with `validate_only=False`, the exact same parameters and the `checksum` returned by the previous `validate_only=True` call.

    Operation format: every item has exactly one key, the MutateOperation field
    (snake_case or camelCase), holding one of `create`, `update` or `remove`
    with Google Ads API field and enum names. Examples:
    - Pause a campaign: {"campaign_operation": {"update": {"resource_name": "customers/1234567890/campaigns/111", "status": "PAUSED"}, "update_mask": "status"}}
    - Set an ad group's max CPC to 0.80: {"ad_group_operation": {"update": {"resource_name": "customers/1234567890/adGroups/222", "cpc_bid_micros": 800000}}}
    - Add a phrase match keyword: {"ad_group_criterion_operation": {"create": {"ad_group": "customers/1234567890/adGroups/222", "status": "ENABLED", "keyword": {"text": "eshop development", "match_type": "PHRASE"}}}}
    - Add a campaign negative keyword: {"campaign_criterion_operation": {"create": {"campaign": "customers/1234567890/campaigns/111", "negative": true, "keyword": {"text": "free", "match_type": "BROAD"}}}}
    - Link a sitelink asset to a campaign: {"campaign_asset_operation": {"create": {"campaign": "customers/1234567890/campaigns/111", "asset": "customers/1234567890/assets/333", "field_type": "SITELINK"}}}
    - Remove a keyword (irreversible): {"ad_group_criterion_operation": {"remove": "customers/1234567890/adGroupCriteria/222~444"}}
    - Budget and campaign together: create the budget first with a temporary resource name such as "customers/1234567890/campaignBudgets/-1", then the campaign with its own temporary id ("customers/1234567890/campaigns/-2") and "campaign_budget": "customers/1234567890/campaignBudgets/-1".

    Rules:
    - `update_mask` is optional; when omitted it is computed from the fields set in `update`. List a field in `update_mask` without a value to clear it.
    - Money values are micros: 1.00 in the account currency is 1000000.
    - Change responsive search ad text and final URLs with `ad_operation` on 'customers/{customer_id}/ads/{ad_id}'; change ad status with `ad_group_ad_operation` on 'customers/{customer_id}/adGroupAds/{ad_group_id}~{ad_id}'.
    - A campaign create needs a bidding strategy field (e.g. `manual_cpc`, `maximize_conversions`, `target_spend`), `advertising_channel_type` and `contains_eu_political_advertising` (usually DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING). Create campaigns PAUSED so the user can review them.
    - Negative keywords can not be updated; remove and recreate them.
    - Look up resource names with `search` and field names with `get_resource_metadata` instead of guessing.

    Args:
        customer_id: Google Ads Customer ID (digits or hyphenated, e.g. '1234567890').
        operations: List of MutateOperation objects in Google Ads API JSON, as described above. At most 2000.
        partial_failure: If True, valid operations are committed even when others fail, and failures are reported. If False (default), all operations are committed or none.
        login_customer_id: Optional manager customer ID to use as the login-customer-id header.
        validate_only: If True (default), validates the operations and returns proposed `change_items` and a `checksum` without changing anything. If False, requires `checksum` from a prior `validate_only=True` call to commit.
        checksum: Checksum of the validated operations returned by a prior `validate_only=True` call. Required when `validate_only=False`.
    """
    return mutate_utils.run_guarded_mutate(
        tool_name="mutate",
        customer_id=customer_id,
        operations=operations,
        partial_failure=partial_failure,
        login_customer_id=login_customer_id,
        validate_only=validate_only,
        checksum=checksum,
        error_prefix="Failed to execute mutate operations",
    )
