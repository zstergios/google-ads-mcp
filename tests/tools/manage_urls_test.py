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

"""Tests for the replace_final_urls tool."""

from email.message import Message
import json
import re
import unittest
from unittest.mock import MagicMock, patch
import urllib.error

from fastmcp.exceptions import ToolError

from ads_mcp.tools import manage_urls
from tests import mutate_test_utils as mtu

_CUSTOMER = "1234567890"
_OLD = "eshop.example.gr"
_NEW = "www.example.gr"


def _campaign_name(number: int) -> str:
    return f"customers/{_CUSTOMER}/campaigns/{number}"


def _fake_check(url: str) -> dict:
    status = 404 if url.endswith("/promo") else 200
    return {"url": url, "status": status}


class TestReplaceFinalUrls(unittest.TestCase):
    """Tests the manage_replace_final_urls tool with a mocked account."""

    def setUp(self):
        self.fake = mtu.FakeGoogleAds()
        self.enums = mtu.real_client().enums
        patcher = patch(
            "ads_mcp.utils.get_googleads_client", return_value=self.fake.client
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        checker = patch.object(
            manage_urls, "check_url", side_effect=_fake_check
        )
        self.mock_check = checker.start()
        self.addCleanup(checker.stop)
        self._fill_account()

    def _fill_account(self):
        enums = self.enums
        row = self.fake.row

        def campaign(number, name, channel, domain="", merchant=0):
            def build(r):
                r.campaign.resource_name = _campaign_name(number)
                r.campaign.id = number
                r.campaign.name = name
                r.campaign.advertising_channel_type = getattr(
                    enums.AdvertisingChannelTypeEnum, channel
                )
                r.campaign.dynamic_search_ads_setting.domain_name = domain
                r.campaign.shopping_setting.merchant_id = merchant

            return row(build)

        def ad(ad_id, urls):
            def build(r):
                r.campaign.name = "Search"
                r.ad_group.name = "Eshop"
                r.ad_group_ad.ad.resource_name = (
                    f"customers/{_CUSTOMER}/ads/{ad_id}"
                )
                r.ad_group_ad.ad.id = ad_id
                r.ad_group_ad.ad.type_ = enums.AdTypeEnum.RESPONSIVE_SEARCH_AD
                r.ad_group_ad.ad.final_urls.extend(urls)

            return row(build)

        def asset_group(r):
            r.campaign.name = "PMax"
            r.asset_group.resource_name = (
                f"customers/{_CUSTOMER}/assetGroups/10"
            )
            r.asset_group.name = "All products"
            r.asset_group.final_urls.append(f"https://{_OLD}/")

        def keyword(r):
            r.campaign.name = "Search"
            r.ad_group.name = "Eshop"
            r.ad_group_criterion.resource_name = (
                f"customers/{_CUSTOMER}/adGroupCriteria/5~6"
            )
            r.ad_group_criterion.keyword.text = "eshop offers"
            r.ad_group_criterion.final_urls.append(f"https://{_OLD}/promo")

        def sitelink(r):
            r.asset.resource_name = f"customers/{_CUSTOMER}/assets/77"
            r.asset.type_ = enums.AssetTypeEnum.SITELINK
            r.asset.sitelink_asset.link_text = "Offers"
            r.asset.final_urls.append(f"https://{_OLD}/offers")

        def image(r):
            r.asset.resource_name = f"customers/{_CUSTOMER}/assets/78"
            r.asset.type_ = enums.AssetTypeEnum.IMAGE

        def smart_setting(r):
            r.smart_campaign_setting.resource_name = (
                f"customers/{_CUSTOMER}/smartCampaignSettings/444"
            )
            r.smart_campaign_setting.campaign = _campaign_name(444)
            r.smart_campaign_setting.final_url = f"https://{_OLD}/"

        self.fake.rows = {
            "campaign": [
                campaign(111, "Search", "SEARCH"),
                campaign(222, "DSA", "SEARCH", domain=_OLD),
                campaign(333, "PMax", "PERFORMANCE_MAX", merchant=42),
                campaign(444, "Smart", "SMART"),
            ],
            "ad_group_ad": [
                ad(1, [f"https://{_OLD}/eshop-development"]),
                ad(1, [f"https://{_OLD}/eshop-development"]),
                ad(2, [f"https://{_NEW}/"]),
                ad(3, ["https://ESHOP.example.gr/?utm_source=ads"]),
            ],
            "asset_group": [row(asset_group)],
            "ad_group_criterion": [row(keyword)],
            "asset": [row(sitelink), row(image)],
            "smart_campaign_setting": [row(smart_setting)],
        }

    def _propose(self, **kwargs):
        args = {"customer_id": _CUSTOMER, "find": _OLD, "replace": _NEW}
        args.update(kwargs)
        return json.loads(manage_urls.replace_final_urls(**args))

    def test_proposal_covers_every_scope(self):
        proposal = self._propose()

        self.assertEqual(proposal["status"], "PROPOSED")
        changes = {
            (item["entity_readable"], item["field_readable"])
            for item in proposal["change_items"]
        }
        self.assertEqual(
            changes,
            {
                ("Ad (RESPONSIVE_SEARCH_AD)", "final_urls"),
                ("Asset Group", "final_urls"),
                ("Keyword", "final_urls"),
                ("Asset (SITELINK)", "final_urls"),
                ("Smart Campaign Setting", "final_url"),
                (
                    "Campaign (Dynamic Search Ads domain)",
                    "dynamic_search_ads_setting.domain_name",
                ),
            },
        )
        self.assertEqual(len(proposal["change_items"]), 7)

        ad_items = [
            item
            for item in proposal["change_items"]
            if item["entity_readable"].startswith("Ad (")
        ]
        self.assertEqual(
            [item["value_readable"] for item in ad_items],
            [
                f'["https://{_NEW}/eshop-development"]',
                f'["https://{_NEW}/?utm_source=ads"]',
            ],
        )
        self.assertEqual(
            ad_items[0]["original_value_readable"],
            f'["https://{_OLD}/eshop-development"]',
        )

        checked = {check["url"] for check in proposal["url_checks"]}
        self.assertIn(f"https://{_NEW}/promo", checked)
        self.assertNotIn(_NEW, checked)
        self.assertTrue(
            any("/promo answered 404" in w for w in proposal["warnings"])
        )
        self.assertTrue(any("Merchant Center" in n for n in proposal["notes"]))

        invalid_check, validation = self.fake.mutate_requests()
        self.assertTrue(invalid_check.partial_failure)
        self.assertTrue(validation.validate_only)
        self.assertFalse(validation.partial_failure)
        bodies = mtu.operation_bodies(validation)
        self.assertEqual(len(bodies), 7)
        self.assertEqual(
            bodies[0],
            {
                "ad_operation": {
                    "update": {
                        "resource_name": f"customers/{_CUSTOMER}/ads/1",
                        "final_urls": [f"https://{_NEW}/eshop-development"],
                    },
                    "update_mask": "finalUrls",
                }
            },
        )

    def test_commit_after_confirmation(self):
        proposal = self._propose()
        self.mock_check.reset_mock()

        result = json.loads(
            manage_urls.replace_final_urls(
                customer_id=_CUSTOMER,
                find=_OLD,
                replace=_NEW,
                validate_only=False,
                checksum=proposal["checksum"],
            )
        )

        self.assertEqual(result["status"], "COMMITTED")
        self.mock_check.assert_not_called()
        self.assertFalse(self.fake.mutate_requests()[-1].validate_only)

    def test_account_changes_invalidate_the_checksum(self):
        proposal = self._propose()
        self.fake.rows["ad_group_ad"] = self.fake.rows["ad_group_ad"][:1]

        with self.assertRaisesRegex(ToolError, "mismatched checksum"):
            manage_urls.replace_final_urls(
                customer_id=_CUSTOMER,
                find=_OLD,
                replace=_NEW,
                validate_only=False,
                checksum=proposal["checksum"],
            )

    def test_rejected_changes_are_skipped(self):
        responses = iter(
            [
                mtu.partial_failure_response({0: "Field is immutable."}),
                self.fake.response(),
            ]
        )
        self.fake.service.mutate.side_effect = lambda request: next(responses)

        proposal = self._propose(scopes=["ADS"])

        self.assertEqual(len(proposal["skipped"]), 1)
        self.assertEqual(
            proposal["skipped"][0]["resource_name"],
            f"customers/{_CUSTOMER}/ads/1",
        )
        self.assertEqual(
            proposal["skipped"][0]["reason"], "Field is immutable."
        )
        bodies = mtu.operation_bodies(self.fake.mutate_requests()[-1])
        self.assertEqual(len(bodies), 1)
        self.assertEqual(
            bodies[0]["ad_operation"]["update"]["resource_name"],
            f"customers/{_CUSTOMER}/ads/3",
        )

    def test_campaign_filter(self):
        self.fake.rows["campaign_asset"] = self.fake.rows.pop("asset")

        proposal = self._propose(campaign_ids=["111", "111"], check_urls=False)

        ad_query = next(q for q in self.fake.queries if "FROM ad_group_ad" in q)
        self.assertTrue(ad_query.endswith("AND campaign.id IN (111)"))
        link_queries = [
            q
            for q in self.fake.queries
            if "FROM campaign_asset" in q or "FROM ad_group_asset" in q
        ]
        self.assertEqual(len(link_queries), 2)
        self.assertFalse(
            any(re.search(r"\bFROM asset\b", q) for q in self.fake.queries)
        )
        self.assertIn(
            "Account-level assets are not changed when campaign_ids is set.",
            proposal["notes"],
        )
        self.assertNotIn("url_checks", proposal)

    def test_no_matches(self):
        proposal = self._propose(find="nothing.example.gr")
        self.assertEqual(proposal["status"], "NO_MATCHES")
        self.fake.service.mutate.assert_not_called()

        with self.assertRaisesRegex(ToolError, "nothing to commit"):
            manage_urls.replace_final_urls(
                customer_id=_CUSTOMER,
                find="nothing.example.gr",
                replace=_NEW,
                validate_only=False,
                checksum="0" * 64,
            )

    def test_invalid_arguments(self):
        cases = {
            "must not be empty": {"find": " "},
            "must be different": {"replace": _OLD.upper()},
            "Invalid scope": {"scopes": ["EVERYTHING"]},
            "Invalid campaign ID": {"campaign_ids": ["abc"]},
        }
        for expected, overrides in cases.items():
            with self.subTest(expected=expected):
                with self.assertRaisesRegex(ToolError, expected):
                    self._propose(**overrides)


class TestCheckUrl(unittest.TestCase):
    """Tests the landing page check."""

    def test_private_and_non_http_urls_are_not_requested(self):
        for url in ("http://127.0.0.1:8080/", "ftp://example.gr/file"):
            with self.subTest(url=url):
                self.assertEqual(
                    manage_urls.check_url(url)["status"], "NOT_CHECKED"
                )

    @patch.object(manage_urls, "_is_public_http_url", return_value=True)
    @patch("urllib.request.build_opener")
    def test_redirects_are_reported_not_followed(self, mock_opener, _):
        headers = Message()
        headers["Location"] = "https://www.example.gr/"
        mock_opener.return_value.open.side_effect = urllib.error.HTTPError(
            "https://www.example.gr/old", 301, "Moved", headers, None
        )

        result = manage_urls.check_url("https://www.example.gr/old")

        self.assertEqual(result["status"], 301)
        self.assertEqual(result["redirects_to"], "https://www.example.gr/")
        results, warnings = manage_urls._check_urls(
            ["https://www.example.gr/old"], manage_urls.check_url
        )
        self.assertIn("redirects (301)", warnings[0])

    @patch.object(manage_urls, "_is_public_http_url", return_value=True)
    @patch("urllib.request.build_opener")
    def test_head_not_allowed_falls_back_to_get(self, mock_opener, _):
        response = MagicMock(status=200)
        response.__enter__.return_value = response
        mock_opener.return_value.open.side_effect = [
            urllib.error.HTTPError("u", 405, "Not allowed", Message(), None),
            response,
        ]

        result = manage_urls.check_url("https://www.example.gr/")

        self.assertEqual(result["status"], 200)
        methods = [
            call.args[0].get_method()
            for call in mock_opener.return_value.open.call_args_list
        ]
        self.assertEqual(methods, ["HEAD", "GET"])


if __name__ == "__main__":
    unittest.main()
