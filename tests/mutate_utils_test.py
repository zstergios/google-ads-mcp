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

"""Tests for the shared GoogleAdsService.Mutate engine."""

import json
import unittest
from unittest.mock import patch

from fastmcp.exceptions import ToolError

from ads_mcp import mutate_utils
from tests import mutate_test_utils as mtu

_CAMPAIGN = "customers/1234567890/campaigns/111"


def _pause(resource_name: str = _CAMPAIGN) -> dict:
    return {
        "campaign_operation": {
            "update": {"resource_name": resource_name, "status": "PAUSED"},
            "update_mask": "status",
        }
    }


class TestParsing(unittest.TestCase):
    """Parsing of Google Ads API JSON operations."""

    def setUp(self):
        self.client = mtu.real_client()

    def test_snake_case_and_mask_normalization(self):
        self.assertEqual(
            mutate_utils.to_snake_case("cpcBidMicros"), "cpc_bid_micros"
        )
        self.assertEqual(mutate_utils.to_snake_case("status"), "status")
        self.assertEqual(
            mutate_utils.normalize_mask_paths(
                "dynamicSearchAdsSetting.domainName, status"
            ),
            ["dynamic_search_ads_setting.domain_name", "status"],
        )
        self.assertEqual(
            mutate_utils.normalize_mask_paths({"paths": ["finalUrls"]}),
            ["final_urls"],
        )
        self.assertEqual(mutate_utils.normalize_mask_paths(None), [])

    def test_camel_case_operation_and_computed_mask(self):
        parsed = mutate_utils.parse_operations(
            self.client,
            [
                {
                    "adGroupOperation": {
                        "update": {
                            "resourceName": "customers/1234567890/adGroups/2",
                            "cpcBidMicros": "800000",
                        }
                    }
                }
            ],
        )
        op = parsed[0]
        self.assertEqual(op.operation_field, "ad_group_operation")
        self.assertEqual(op.action, "UPDATE")
        self.assertEqual(op.mask_paths, ("cpc_bid_micros",))
        self.assertEqual(
            list(op.inner_pb().update_mask.paths), ["cpc_bid_micros"]
        )
        self.assertEqual(op.resource_name, "customers/1234567890/adGroups/2")

    def test_update_only_operation_type(self):
        parsed = mutate_utils.parse_operations(
            self.client,
            [
                {
                    "smart_campaign_setting_operation": {
                        "update": {
                            "resource_name": (
                                "customers/1234567890/smartCampaignSettings/1"
                            ),
                            "final_url": "https://www.example.com/",
                        }
                    }
                }
            ],
        )
        self.assertEqual(parsed[0].action, "UPDATE")
        self.assertEqual(parsed[0].mask_paths, ("final_url",))

    def test_create_and_remove(self):
        parsed = mutate_utils.parse_operations(
            self.client,
            [
                {
                    "ad_group_criterion_operation": {
                        "create": {
                            "ad_group": "customers/1234567890/adGroups/2",
                            "keyword": {
                                "text": "eshop",
                                "match_type": "PHRASE",
                            },
                        }
                    }
                },
                {
                    "ad_group_criterion_operation": {
                        "remove": "customers/1234567890/adGroupCriteria/2~3"
                    }
                },
            ],
        )
        self.assertEqual([op.action for op in parsed], ["CREATE", "REMOVE"])
        self.assertEqual(
            parsed[1].resource_name, "customers/1234567890/adGroupCriteria/2~3"
        )

    def test_invalid_operations(self):
        invalid_cases = {
            "exactly one key": [{"a_operation": {}, "b_operation": {}}],
            "unknown operation type": [{"unknown_operation": {"create": {}}}],
            "could not be parsed": [
                {
                    "campaign_operation": {
                        "update": {"resource_name": _CAMPAIGN, "statuss": "X"}
                    }
                }
            ],
            "sets no fields": [
                {"campaign_operation": {"update": {"resource_name": _CAMPAIGN}}}
            ],
            "resource_name' is required": [
                {"campaign_operation": {"update": {"status": "PAUSED"}}}
            ],
            "only valid with 'update'": [
                {
                    "campaign_operation": {
                        "remove": _CAMPAIGN,
                        "update_mask": "status",
                    }
                }
            ],
            "must contain exactly one of": [
                {"campaign_operation": {"update_mask": "status"}}
            ],
            "at least one operation": [],
        }
        for expected, operations in invalid_cases.items():
            with self.subTest(expected=expected):
                with self.assertRaisesRegex(ToolError, expected):
                    mutate_utils.parse_operations(self.client, operations)

    def test_too_many_operations(self):
        with patch.object(mutate_utils, "MAX_OPERATIONS", 1):
            with self.assertRaisesRegex(ToolError, "At most 1 operations"):
                mutate_utils.parse_operations(self.client, [_pause(), _pause()])


class TestDescribing(unittest.TestCase):
    """Readable change items and current values."""

    def setUp(self):
        self.fake = mtu.FakeGoogleAds()
        self.client = mtu.real_client()

    def test_describe_update_create_remove(self):
        parsed = mutate_utils.parse_operations(
            self.client,
            [
                _pause(),
                {
                    "campaign_budget_operation": {
                        "create": {
                            "resource_name": (
                                "customers/1234567890/campaignBudgets/-1"
                            ),
                            "name": "Daily budget",
                            "amount_micros": 5000000,
                        }
                    }
                },
                {"campaign_operation": {"remove": _CAMPAIGN}},
            ],
        )
        items = [
            item.to_dict()
            for item in mutate_utils.describe_operations(
                parsed, {_CAMPAIGN: {"status": "ENABLED"}}
            )
        ]
        self.assertEqual(items[0]["operation"], "UPDATE")
        self.assertEqual(items[0]["field_readable"], "status")
        self.assertEqual(items[0]["value_readable"], "PAUSED")
        self.assertEqual(items[0]["original_value_readable"], "ENABLED")

        creates = [item for item in items if item["operation"] == "CREATE"]
        self.assertEqual(
            creates[0]["primary_key_readable"],
            "(new) Daily budget customers/1234567890/campaignBudgets/-1",
        )
        self.assertIn(
            ("amount_micros", "5000000"),
            [(i["field_readable"], i["value_readable"]) for i in creates],
        )

        self.assertEqual(items[-1]["operation"], "REMOVE")
        self.assertIn("irreversible", items[-1]["entity_readable"])

    def test_fetch_current_values(self):
        def build(row):
            row.campaign.resource_name = _CAMPAIGN
            row.campaign.status = self.client.enums.CampaignStatusEnum.ENABLED

        self.fake.rows["campaign"] = [self.fake.row(build)]
        parsed = mutate_utils.parse_operations(self.client, [_pause()])

        current = mutate_utils.fetch_current_values(
            self.fake.service, "1234567890", parsed
        )

        self.assertEqual(current, {_CAMPAIGN: {"status": "ENABLED"}})
        self.assertEqual(
            self.fake.queries[0],
            "SELECT campaign.resource_name, campaign.status FROM campaign "
            f"WHERE campaign.resource_name IN ('{_CAMPAIGN}')",
        )

    def test_fetch_current_values_is_best_effort(self):
        self.fake.service.search.side_effect = RuntimeError("not selectable")
        parsed = mutate_utils.parse_operations(self.client, [_pause()])
        self.assertEqual(
            mutate_utils.fetch_current_values(
                self.fake.service, "1234567890", parsed
            ),
            {},
        )

    def test_find_invalid_operations(self):
        self.fake.service.mutate.side_effect = None
        self.fake.service.mutate.return_value = mtu.partial_failure_response(
            {1: "The field is immutable."}
        )
        parsed = mutate_utils.parse_operations(
            self.client,
            [_pause(), _pause("customers/1234567890/campaigns/222")],
        )

        invalid = mutate_utils.find_invalid_operations(
            self.fake.client, self.fake.service, "1234567890", parsed
        )

        self.assertEqual(invalid, {1: "The field is immutable."})
        request = self.fake.mutate_requests()[0]
        self.assertTrue(request.validate_only)
        self.assertTrue(request.partial_failure)


class TestGuardedMutate(unittest.TestCase):
    """The propose & confirm flow of run_guarded_mutate."""

    def setUp(self):
        self.fake = mtu.FakeGoogleAds()
        patcher = patch(
            "ads_mcp.utils.get_googleads_client", return_value=self.fake.client
        )
        self.mock_get_client = patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, **kwargs):
        args = {
            "tool_name": "test_tool",
            "customer_id": "123-456-7890",
            "operations": [_pause()],
            "validate_only": True,
            "checksum": None,
        }
        args.update(kwargs)
        return mutate_utils.run_guarded_mutate(**args)

    def test_propose_then_commit(self):
        proposal = json.loads(self._run(login_customer_id="999"))
        self.mock_get_client.assert_called_with(login_customer_id="999")
        self.assertEqual(proposal["status"], "PROPOSED")
        self.assertEqual(proposal["customer_id"], "1234567890")
        self.assertEqual(
            proposal["change_items"][0]["value_readable"], "PAUSED"
        )
        proposed_request = self.fake.mutate_requests()[0]
        self.assertTrue(proposed_request.validate_only)
        self.assertFalse(proposed_request.partial_failure)

        self.fake.service.mutate.side_effect = lambda request: (
            self.fake.response(results=1)
        )
        result = json.loads(
            self._run(validate_only=False, checksum=proposal["checksum"])
        )

        self.assertEqual(result["status"], "COMMITTED")
        self.assertEqual(result["results"][0]["status"], "OK")
        self.assertEqual(
            result["results"][0]["resource_name"],
            "customers/1234567890/campaigns/0",
        )
        self.assertFalse(self.fake.mutate_requests()[-1].validate_only)

    def test_commit_requires_matching_checksum(self):
        proposal = json.loads(self._run())
        self.fake.service.mutate.reset_mock()
        changed = _pause("customers/1234567890/campaigns/999")

        with self.assertRaisesRegex(ToolError, "mismatched checksum"):
            self._run(
                operations=[changed],
                validate_only=False,
                checksum=proposal["checksum"],
            )
        with self.assertRaisesRegex(ToolError, "checksum .* is required"):
            self._run(validate_only=False)
        self.fake.service.mutate.assert_not_called()

    def test_checksum_is_bound_to_the_tool(self):
        proposal = json.loads(self._run())
        with self.assertRaisesRegex(ToolError, "mismatched checksum"):
            self._run(
                tool_name="other_tool",
                validate_only=False,
                checksum=proposal["checksum"],
            )

    def test_remove_is_flagged_and_extras_are_merged(self):
        proposal = json.loads(
            self._run(
                operations=[{"campaign_operation": {"remove": _CAMPAIGN}}],
                proposal_extras={"notes": ["a note"]},
            )
        )
        self.assertIn("irreversible", proposal)
        self.assertEqual(proposal["notes"], ["a note"])

    def test_partial_failure_warnings_in_proposal(self):
        self.fake.service.mutate.side_effect = None
        self.fake.service.mutate.return_value = mtu.partial_failure_response(
            {0: "Bad value."}
        )
        proposal = json.loads(self._run(partial_failure=True))
        self.assertEqual(
            proposal["validation_warnings"], ["Some operations failed."]
        )

    def test_invalid_customer_id(self):
        with self.assertRaisesRegex(ToolError, "must contain digits"):
            self._run(customer_id="abc")


if __name__ == "__main__":
    unittest.main()
