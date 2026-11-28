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

"""Find and replace text, usually a domain, in landing page URLs."""

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import Enum
import ipaddress
import json
import re
import socket
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from fastmcp.exceptions import ToolError
from google.ads.googleads.errors import GoogleAdsException
from mcp.types import ToolAnnotations

from ads_mcp import mutate_utils
from ads_mcp import propose_and_confirm as pac
from ads_mcp.tools import manage_mcp
import ads_mcp.utils as utils

_URL_CHECK_TIMEOUT_SECONDS = 6
_MAX_URL_CHECKS = 25
_USER_AGENT = "Mozilla/5.0 (compatible; google-ads-mcp url-check)"
_URL_FIELDS = ("final_urls", "final_mobile_urls")


class UrlScope(str, Enum):
    """Places where `replace_final_urls` looks for URLs."""

    ADS = "ADS"
    ASSET_GROUPS = "ASSET_GROUPS"
    KEYWORDS = "KEYWORDS"
    ASSETS = "ASSETS"
    SMART_CAMPAIGNS = "SMART_CAMPAIGNS"
    DSA_DOMAINS = "DSA_DOMAINS"


@dataclass(frozen=True)
class _UrlChange:
    """One resource whose URLs change."""

    entity: str
    label: str
    resource_name: str
    operation: dict[str, Any]
    diffs: tuple[tuple[str, Any, Any], ...]


class _Replacer:
    """Case-insensitive literal find and replace."""

    def __init__(self, find: str, replace: str):
        self._pattern = re.compile(re.escape(find), re.IGNORECASE)
        self._replace = replace

    def text(self, value: str) -> str:
        return self._pattern.sub(lambda _: self._replace, value)

    def urls(self, values: Sequence[str]) -> list[str]:
        return [self.text(value) for value in values]


def _scope_values(scopes: Sequence[UrlScope | str] | None) -> list[str]:
    if not scopes:
        return [scope.value for scope in UrlScope]
    values = []
    for scope in scopes:
        value = scope.value if isinstance(scope, Enum) else str(scope).upper()
        if value not in UrlScope.__members__:
            valid = ", ".join(UrlScope.__members__)
            raise ToolError(
                f"Error: Invalid scope '{scope}'. Must be one of: {valid}."
            )
        values.append(value)
    return sorted(set(values))


def _campaign_id_values(campaign_ids: Sequence[str] | None) -> list[str]:
    values = set()
    for raw_id in campaign_ids or []:
        campaign_id = utils.extract_id(str(raw_id).strip())
        if not campaign_id.isdigit():
            raise ToolError(f"Error: Invalid campaign ID '{raw_id}'.")
        values.add(campaign_id)
    return sorted(values, key=int)


def _search(service: Any, customer_id: str, query: str) -> list[Any]:
    try:
        return list(service.search(customer_id=customer_id, query=query))
    except GoogleAdsException as exc:
        raise ToolError(utils.format_google_ads_error(exc)) from exc


def _url_update(
    resource_name: str,
    current: dict[str, list[str]],
    replacer: _Replacer,
) -> tuple[dict[str, Any], tuple[tuple[str, Any, Any], ...]]:
    """Builds an update operation body for the URL fields that change."""
    update: dict[str, Any] = {"resource_name": resource_name}
    mask = []
    diffs = []
    for field, urls in current.items():
        new_urls = replacer.urls(urls)
        if new_urls != urls:
            update[field] = new_urls
            mask.append(field)
            diffs.append((field, urls, new_urls))
    body = {"update": update, "update_mask": ",".join(mask)}
    return body, tuple(diffs)


def _url_fields(message: Any) -> dict[str, list[str]]:
    return {field: list(getattr(message, field)) for field in _URL_FIELDS}


def _collect_ads(
    service: Any, customer_id: str, condition: str, replacer: _Replacer
) -> list[_UrlChange]:
    query = (
        "SELECT campaign.name, ad_group.name, ad_group_ad.ad.resource_name, "
        "ad_group_ad.ad.id, ad_group_ad.ad.type, ad_group_ad.ad.final_urls, "
        "ad_group_ad.ad.final_mobile_urls FROM ad_group_ad "
        "WHERE ad_group_ad.status != 'REMOVED' "
        f"AND campaign.status != 'REMOVED'{condition}"
    )
    changes: dict[str, _UrlChange] = {}
    for row in _search(service, customer_id, query):
        ad = row.ad_group_ad.ad
        if ad.resource_name in changes:
            continue
        body, diffs = _url_update(ad.resource_name, _url_fields(ad), replacer)
        if diffs:
            changes[ad.resource_name] = _UrlChange(
                entity=f"Ad ({ad.type_.name})",
                label=f"{row.campaign.name} › {row.ad_group.name} › Ad {ad.id}",
                resource_name=ad.resource_name,
                operation={"ad_operation": body},
                diffs=diffs,
            )
    return list(changes.values())


def _collect_asset_groups(
    service: Any, customer_id: str, condition: str, replacer: _Replacer
) -> list[_UrlChange]:
    query = (
        "SELECT campaign.name, asset_group.resource_name, asset_group.name, "
        "asset_group.final_urls, asset_group.final_mobile_urls "
        "FROM asset_group WHERE asset_group.status != 'REMOVED' "
        f"AND campaign.status != 'REMOVED'{condition}"
    )
    changes = []
    for row in _search(service, customer_id, query):
        group = row.asset_group
        body, diffs = _url_update(
            group.resource_name, _url_fields(group), replacer
        )
        if diffs:
            changes.append(
                _UrlChange(
                    entity="Asset Group",
                    label=f"{row.campaign.name} › {group.name}",
                    resource_name=group.resource_name,
                    operation={"asset_group_operation": body},
                    diffs=diffs,
                )
            )
    return changes


def _collect_keywords(
    service: Any, customer_id: str, condition: str, replacer: _Replacer
) -> list[_UrlChange]:
    query = (
        "SELECT campaign.name, ad_group.name, "
        "ad_group_criterion.resource_name, ad_group_criterion.keyword.text, "
        "ad_group_criterion.final_urls, ad_group_criterion.final_mobile_urls "
        "FROM ad_group_criterion WHERE ad_group_criterion.status != 'REMOVED' "
        "AND ad_group_criterion.type = 'KEYWORD' "
        "AND ad_group_criterion.negative = FALSE "
        f"AND campaign.status != 'REMOVED'{condition}"
    )
    changes = []
    for row in _search(service, customer_id, query):
        criterion = row.ad_group_criterion
        body, diffs = _url_update(
            criterion.resource_name, _url_fields(criterion), replacer
        )
        if diffs:
            changes.append(
                _UrlChange(
                    entity="Keyword",
                    label=(
                        f"{row.campaign.name} › {row.ad_group.name} › "
                        f"'{criterion.keyword.text}'"
                    ),
                    resource_name=criterion.resource_name,
                    operation={"ad_group_criterion_operation": body},
                    diffs=diffs,
                )
            )
    return changes


def _collect_assets(
    service: Any,
    customer_id: str,
    campaign_ids: Sequence[str],
    replacer: _Replacer,
) -> list[_UrlChange]:
    asset_fields = (
        "asset.resource_name, asset.type, asset.name, "
        "asset.sitelink_asset.link_text, asset.final_urls, "
        "asset.final_mobile_urls"
    )
    if campaign_ids:
        id_list = ", ".join(campaign_ids)
        queries = [
            f"SELECT campaign.id, {asset_fields} FROM {link} "
            f"WHERE campaign.id IN ({id_list}) AND {link}.status != 'REMOVED'"
            for link in ("campaign_asset", "ad_group_asset")
        ]
    else:
        queries = [f"SELECT {asset_fields} FROM asset"]

    changes: dict[str, _UrlChange] = {}
    for query in queries:
        for row in _search(service, customer_id, query):
            asset = row.asset
            if asset.resource_name in changes:
                continue
            body, diffs = _url_update(
                asset.resource_name, _url_fields(asset), replacer
            )
            if diffs:
                label = (
                    asset.sitelink_asset.link_text
                    or asset.name
                    or f"Asset {utils.extract_id(asset.resource_name)}"
                )
                changes[asset.resource_name] = _UrlChange(
                    entity=f"Asset ({asset.type_.name})",
                    label=label,
                    resource_name=asset.resource_name,
                    operation={"asset_operation": body},
                    diffs=diffs,
                )
    return list(changes.values())


def _collect_smart_campaigns(
    service: Any,
    customer_id: str,
    campaigns: dict[str, Any],
    replacer: _Replacer,
) -> list[_UrlChange]:
    query = (
        "SELECT smart_campaign_setting.resource_name, "
        "smart_campaign_setting.campaign, smart_campaign_setting.final_url "
        "FROM smart_campaign_setting"
    )
    changes = []
    for row in _search(service, customer_id, query):
        setting = row.smart_campaign_setting
        campaign = campaigns.get(setting.campaign)
        if campaign is None or not setting.final_url:
            continue
        new_url = replacer.text(setting.final_url)
        if new_url == setting.final_url:
            continue
        changes.append(
            _UrlChange(
                entity="Smart Campaign Setting",
                label=campaign.name,
                resource_name=setting.resource_name,
                operation={
                    "smart_campaign_setting_operation": {
                        "update": {
                            "resource_name": setting.resource_name,
                            "final_url": new_url,
                        },
                        "update_mask": "final_url",
                    }
                },
                diffs=(("final_url", setting.final_url, new_url),),
            )
        )
    return changes


def _collect_dsa_domains(
    campaigns: dict[str, Any], replacer: _Replacer
) -> list[_UrlChange]:
    changes = []
    for resource_name, campaign in campaigns.items():
        domain = campaign.dynamic_search_ads_setting.domain_name
        if not domain:
            continue
        new_domain = replacer.text(domain)
        if new_domain == domain:
            continue
        path = "dynamic_search_ads_setting.domain_name"
        changes.append(
            _UrlChange(
                entity="Campaign (Dynamic Search Ads domain)",
                label=campaign.name,
                resource_name=resource_name,
                operation={
                    "campaign_operation": {
                        "update": {
                            "resource_name": resource_name,
                            "dynamic_search_ads_setting": {
                                "domain_name": new_domain
                            },
                        },
                        "update_mask": path,
                    }
                },
                diffs=((path, domain, new_domain),),
            )
        )
    return changes


def _load_campaigns(
    service: Any, customer_id: str, condition: str
) -> dict[str, Any]:
    query = (
        "SELECT campaign.resource_name, campaign.id, campaign.name, "
        "campaign.advertising_channel_type, "
        "campaign.dynamic_search_ads_setting.domain_name, "
        "campaign.shopping_setting.merchant_id FROM campaign "
        f"WHERE campaign.status != 'REMOVED'{condition}"
    )
    return {
        row.campaign.resource_name: row.campaign
        for row in _search(service, customer_id, query)
    }


def _feed_notes(campaigns: dict[str, Any]) -> list[str]:
    notes = []
    for campaign in campaigns.values():
        channel = campaign.advertising_channel_type.name
        uses_feed = channel == "SHOPPING" or (
            channel == "PERFORMANCE_MAX"
            and campaign.shopping_setting.merchant_id
        )
        if uses_feed:
            notes.append(
                f"Campaign '{campaign.name}' ({channel}) also shows products "
                "whose links come from the Merchant Center feed. Change those "
                "product URLs in the feed or in Merchant Center."
            )
    return notes


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Reports redirects instead of following them."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _is_public_http_url(url: str) -> bool:
    """True when the URL is http(s) and its host resolves to public IPs."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        addresses = socket.getaddrinfo(parts.hostname, port)
    except OSError:
        return False
    return all(
        ipaddress.ip_address(address[4][0]).is_global for address in addresses
    )


def check_url(url: str) -> dict[str, Any]:
    """Requests a URL without following redirects and reports its status."""
    result: dict[str, Any] = {"url": url}
    if not _is_public_http_url(url):
        result["status"] = "NOT_CHECKED"
        result["error"] = (
            "Not a public http(s) URL or the host does not resolve."
        )
        return result

    opener = urllib.request.build_opener(_NoRedirect)
    for method in ("HEAD", "GET"):
        request = urllib.request.Request(
            url, method=method, headers={"User-Agent": _USER_AGENT}
        )
        try:
            with opener.open(request, timeout=_URL_CHECK_TIMEOUT_SECONDS) as r:
                result["status"] = r.status
                return result
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                result["status"] = exc.code
                result["redirects_to"] = exc.headers.get("Location", "")
                return result
            if method == "HEAD" and exc.code in (403, 405, 501):
                continue
            result["status"] = exc.code
            return result
        except (urllib.error.URLError, OSError, ValueError) as exc:
            result["status"] = "ERROR"
            result["error"] = str(getattr(exc, "reason", exc))
            return result
    return result


def _check_urls(
    urls: Sequence[str], checker: Callable[[str], dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[str]]:
    """Checks up to _MAX_URL_CHECKS unique URLs and returns results, warnings."""
    unique_urls = sorted(set(urls))
    checked = unique_urls[:_MAX_URL_CHECKS]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(checker, checked))

    warnings = []
    for result in results:
        status = result.get("status")
        if isinstance(status, int) and 300 <= status < 400:
            warnings.append(
                f"{result['url']} redirects ({status}) to "
                f"{result.get('redirects_to') or 'another page'}; check that "
                "this is the intended landing page."
            )
        elif not (isinstance(status, int) and status < 300):
            warnings.append(
                f"{result['url']} answered {status}"
                f"{': ' + result['error'] if result.get('error') else ''}. "
                "Visitors may land on a missing or broken page."
            )
    if len(unique_urls) > len(checked):
        warnings.append(
            f"Only the first {len(checked)} of {len(unique_urls)} new URLs "
            "were checked."
        )
    return results, warnings


def _change_items(changes: Sequence[_UrlChange]) -> list[pac.ChangeItem]:
    items = []
    for change in changes:
        for field, old, new in change.diffs:
            items.append(
                pac.ChangeItem(
                    operation="UPDATE",
                    entity_readable=change.entity,
                    primary_key_readable=(
                        f"{change.label} ({change.resource_name})"
                    ),
                    field_readable=field,
                    value_readable=mutate_utils.readable(new),
                    original_value_readable=mutate_utils.readable(old),
                )
            )
    return items


def _new_urls(changes: Sequence[_UrlChange]) -> list[str]:
    urls = []
    for change in changes:
        if change.entity.startswith("Campaign (Dynamic"):
            continue
        for _, _, new in change.diffs:
            urls.extend(new if isinstance(new, list) else [new])
    return urls


@manage_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True)
)
def replace_final_urls(
    customer_id: str | int,
    find: str,
    replace: str,
    campaign_ids: list[str] | None = None,
    scopes: list[UrlScope] | None = None,
    check_urls: bool = True,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Finds text, usually a domain, in landing page URLs and replaces it.

    Example: move every ad from 'eshop.example.com' to 'www.example.com' with
    find='eshop.example.com' and replace='www.example.com'. Matching is
    case-insensitive; paths and query strings are kept as they are.

    Looks in (see `scopes`): final URLs and final mobile URLs of ads (ADS),
    Performance Max asset groups (ASSET_GROUPS), keywords with their own final
    URLs (KEYWORDS), URL-bearing assets such as sitelinks and promotions
    (ASSETS), the landing page of Smart campaigns (SMART_CAMPAIGNS) and the
    domain of Dynamic Search Ads campaigns (DSA_DOMAINS). Removed entities and
    removed campaigns are skipped. Product links of Shopping and retail
    Performance Max campaigns come from Merchant Center and are listed under
    `notes` instead of being changed.

    The proposal also lists:
    - `url_checks`: with `check_urls=True`, the HTTP status of each new URL (redirects are reported, not followed), so missing pages show up before anything changes. Tell the user about every entry in `warnings`.
    - `skipped`: changes Google Ads would reject, with the reason. They are left out of the proposal.

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call `replace_final_urls` with `validate_only=True` (the default). Nothing changes. The tool returns `change_items` with old and new URLs, plus a `checksum`.
    2. Present the `change_items`, `warnings` and `notes` to the user and wait for explicit user approval.
    3. Only after user confirmation, call `replace_final_urls` with `validate_only=False`, the exact same parameters and the `checksum`. The account is read again; if anything changed since the proposal, the checksum no longer matches and a new proposal is needed.

    Args:
        customer_id: Google Ads Customer ID (digits or hyphenated, e.g. '1234567890').
        find: Text to find in URLs, e.g. 'eshop.example.com'.
        replace: Replacement text, e.g. 'www.example.com'.
        campaign_ids: Optional campaign IDs to limit the change to. With campaign IDs, only assets linked to those campaigns or their ad groups are changed, not account-level assets.
        scopes: Optional subset of ADS, ASSET_GROUPS, KEYWORDS, ASSETS, SMART_CAMPAIGNS, DSA_DOMAINS. Defaults to all.
        check_urls: If True (default), requests each new URL during the proposal and reports its HTTP status.
        login_customer_id: Optional manager customer ID to use as the login-customer-id header.
        validate_only: If True (default), returns proposed `change_items` and a `checksum` without changing anything. If False, requires `checksum` from a prior `validate_only=True` call to commit.
        checksum: Checksum returned by a prior `validate_only=True` call. Required when `validate_only=False`.
    """
    cleaned_customer_id = utils.clean_customer_id(customer_id)
    if not cleaned_customer_id:
        raise ToolError("Error: 'customer_id' must contain digits.")
    find = (find or "").strip()
    replace = (replace or "").strip()
    if not find or not replace:
        raise ToolError("Error: 'find' and 'replace' must not be empty.")
    if find.lower() == replace.lower():
        raise ToolError("Error: 'find' and 'replace' must be different.")

    scope_values = _scope_values(scopes)
    campaign_id_values = _campaign_id_values(campaign_ids)
    condition = (
        f" AND campaign.id IN ({', '.join(campaign_id_values)})"
        if campaign_id_values
        else ""
    )

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    service = utils.get_googleads_service_from_client(
        ga_client, "GoogleAdsService"
    )
    replacer = _Replacer(find, replace)
    campaigns = _load_campaigns(service, cleaned_customer_id, condition)

    collectors: dict[str, Callable[[], list[_UrlChange]]] = {
        UrlScope.ADS.value: lambda: _collect_ads(
            service, cleaned_customer_id, condition, replacer
        ),
        UrlScope.ASSET_GROUPS.value: lambda: _collect_asset_groups(
            service, cleaned_customer_id, condition, replacer
        ),
        UrlScope.KEYWORDS.value: lambda: _collect_keywords(
            service, cleaned_customer_id, condition, replacer
        ),
        UrlScope.ASSETS.value: lambda: _collect_assets(
            service, cleaned_customer_id, campaign_id_values, replacer
        ),
        UrlScope.SMART_CAMPAIGNS.value: lambda: _collect_smart_campaigns(
            service, cleaned_customer_id, campaigns, replacer
        ),
        UrlScope.DSA_DOMAINS.value: lambda: _collect_dsa_domains(
            campaigns, replacer
        ),
    }
    changes: list[_UrlChange] = []
    for scope in scope_values:
        changes.extend(
            sorted(collectors[scope](), key=lambda c: c.resource_name)
        )

    notes = _feed_notes(campaigns)
    if campaign_id_values and UrlScope.ASSETS.value in scope_values:
        notes.append(
            "Account-level assets are not changed when campaign_ids is set."
        )

    if not changes:
        if not validate_only:
            raise ToolError(
                f"Error: No URLs containing '{find}' were found; nothing to "
                "commit."
            )
        return json.dumps(
            {
                "status": "NO_MATCHES",
                "customer_id": cleaned_customer_id,
                "message": f"No URLs containing '{find}' were found.",
                "notes": notes,
            },
            indent=2,
            ensure_ascii=False,
        )

    parsed = mutate_utils.parse_operations(
        ga_client, [change.operation for change in changes]
    )
    invalid = mutate_utils.find_invalid_operations(
        ga_client, service, cleaned_customer_id, parsed
    )
    skipped = [
        {
            "entity": change.entity,
            "label": change.label,
            "resource_name": change.resource_name,
            "reason": invalid[index],
        }
        for index, change in enumerate(changes)
        if index in invalid
    ]
    valid_changes = [
        change for index, change in enumerate(changes) if index not in invalid
    ]
    if not valid_changes:
        if not validate_only:
            raise ToolError("Error: Google Ads would reject every change.")
        return json.dumps(
            {
                "status": "NOTHING_VALID",
                "customer_id": cleaned_customer_id,
                "message": "Google Ads would reject every change.",
                "skipped": skipped,
                "notes": notes,
            },
            indent=2,
            ensure_ascii=False,
        )

    proposal_extras: dict[str, Any] = {}
    if validate_only:
        if check_urls:
            url_checks, warnings = _check_urls(
                _new_urls(valid_changes), check_url
            )
            proposal_extras["url_checks"] = url_checks
            if warnings:
                proposal_extras["warnings"] = warnings
        if skipped:
            proposal_extras["skipped"] = skipped
        if notes:
            proposal_extras["notes"] = notes

    return mutate_utils.run_guarded_mutate(
        tool_name="replace_final_urls",
        customer_id=cleaned_customer_id,
        operations=[change.operation for change in valid_changes],
        validate_only=validate_only,
        checksum=checksum,
        change_items=_change_items(valid_changes),
        payload_extras={
            "find": find,
            "replace": replace,
            "campaign_ids": campaign_id_values,
            "scopes": scope_values,
        },
        proposal_extras=proposal_extras,
        error_prefix="Failed to replace final URLs",
        client=ga_client,
    )
