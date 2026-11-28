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

"""Tests for the set_status and update_budget tools."""

import json
import unittest
from unittest.mock import patch

from fastmcp.exceptions import ToolError

from ads_mcp.tools import manage_entities
from tests import mutate_test_utils as mtu

_CUSTOMER = "1234567890"


class TestSetStatus(unittest.TestCase):
    """Tests the manage_set_status tool."""

    def setUp(self):
        self.fake = mtu.FakeGoogleAds()
        self.enums = mtu.real_client().enums
        patcher = patch(
            "ads_mcp.utils.get_googleads_client", return_value=self.fake.client
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_pause_campaigns(self):
        def build(row):
            row.campaign.resource_name = f"customers/{_CUSTOMER}/campaigns/111"
            row.campaign.name = "Brand"
            row.campaign.status = self.enums.CampaignStatusEnum.ENABLED

        self.fake.rows["campaign"] = [self.fake.row(build)]

        proposal = json.loads(
            manage_entities.set_status(
                customer_id=_CUSTOMER,
                entity_type="CAMPAIGN",
                entity_ids=["111", f"customers/{_CUSTOMER}/campaigns/222"],
                status="PAUSED",
            )
        )

        self.assertIn(
            f"WHERE campaign.resource_name IN ('customers/{_CUSTOMER}/"
            f"campaigns/111', 'customers/{_CUSTOMER}/campaigns/222')",
            self.fake.queries[0],
        )
        first, second = proposal["change_items"]
        self.assertEqual(
            first["primary_key_readable"],
            f"Brand (customers/{_CUSTOMER}/campaigns/111)",
        )
        self.assertEqual(first["original_value_readable"], "ENABLED")
        self.assertEqual(first["value_readable"], "PAUSED")
        self.assertEqual(
            second["primary_key_readable"],
            f"customers/{_CUSTOMER}/campaigns/222",
        )

        bodies = mtu.operation_bodies(self.fake.mutate_requests()[0])
        self.assertEqual(
            bodies[0],
            {
                "campaign_operation": {
                    "update": {
                        "resource_name": f"customers/{_CUSTOMER}/campaigns/111",
                        "status": "PAUSED",
                    },
                    "update_mask": "status",
                }
            },
        )

        self.fake.service.mutate.side_effect = lambda request: (
            self.fake.response(results=2)
        )
        result = json.loads(
            manage_entities.set_status(
                customer_id=_CUSTOMER,
                entity_type="CAMPAIGN",
                entity_ids=["111", f"customers/{_CUSTOMER}/campaigns/222"],
                status="PAUSED",
                validate_only=False,
                checksum=proposal["checksum"],
            )
        )
        self.assertEqual(result["status"], "COMMITTED")

    def test_keyword_ids_are_composite(self):
        json.loads(
            manage_entities.set_status(
                customer_id=_CUSTOMER,
                entity_type="KEYWORD",
                entity_ids=["456~789"],
                status="ENABLED",
            )
        )
        bodies = mtu.operation_bodies(self.fake.mutate_requests()[0])
        self.assertEqual(
            bodies[0]["ad_group_criterion_operation"]["update"][
                "resource_name"
            ],
            f"customers/{_CUSTOMER}/adGroupCriteria/456~789",
        )

        with self.assertRaisesRegex(ToolError, "Expected '{ad_group_id}~{id}'"):
            manage_entities.set_status(
                customer_id=_CUSTOMER,
                entity_type="AD",
                entity_ids=["789"],
                status="PAUSED",
            )

    def test_rejects_removed_status_and_bad_type(self):
        with self.assertRaisesRegex(ToolError, "Must be ENABLED or PAUSED"):
            manage_entities.set_status(
                customer_id=_CUSTOMER,
                entity_type="CAMPAIGN",
                entity_ids=["1"],
                status="REMOVED",
            )
        with self.assertRaisesRegex(ToolError, "Invalid entity_type"):
            manage_entities.set_status(
                customer_id=_CUSTOMER,
                entity_type="BUDGET",
                entity_ids=["1"],
                status="PAUSED",
            )


class TestUpdateBudget(unittest.TestCase):
    """Tests the manage_update_budget tool."""

    def setUp(self):
        self.fake = mtu.FakeGoogleAds()
        patcher = patch(
            "ads_mcp.utils.get_googleads_client", return_value=self.fake.client
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _budget_row(self, reference_count: int = 1):
        def build(row):
            row.campaign.name = "Search"
            row.campaign_budget.resource_name = (
                f"customers/{_CUSTOMER}/campaignBudgets/55"
            )
            row.campaign_budget.name = "Daily"
            row.campaign_budget.amount_micros = 10_000_000
            row.campaign_budget.reference_count = reference_count
            row.customer.currency_code = "EUR"

        return self.fake.row(build)

    def test_update_from_campaign(self):
        self.fake.rows["campaign"] = [self._budget_row()]

        proposal = json.loads(
            manage_entities.update_budget(
                customer_id=_CUSTOMER, amount=15.555, campaign_id="111"
            )
        )

        self.assertIn("WHERE campaign.id = 111", self.fake.queries[0])
        item = proposal["change_items"][0]
        self.assertEqual(item["value_readable"], "15.56 EUR")
        self.assertEqual(item["original_value_readable"], "10.00 EUR")
        self.assertNotIn("warning", proposal)
        bodies = mtu.operation_bodies(self.fake.mutate_requests()[0])
        self.assertEqual(
            bodies[0]["campaign_budget_operation"]["update"]["amount_micros"],
            "15560000",
        )

    def test_shared_budget_warning(self):
        self.fake.rows["campaign_budget"] = [
            self._budget_row(reference_count=3)
        ]
        proposal = json.loads(
            manage_entities.update_budget(
                customer_id=_CUSTOMER, amount=20, budget_id="55"
            )
        )
        self.assertIn("shared by 3 campaigns", proposal["warning"])

    def test_invalid_input(self):
        with self.assertRaisesRegex(ToolError, "exactly one of"):
            manage_entities.update_budget(customer_id=_CUSTOMER, amount=5)
        with self.assertRaisesRegex(ToolError, "greater than 0"):
            manage_entities.update_budget(
                customer_id=_CUSTOMER, amount=0, campaign_id="1"
            )
        with self.assertRaisesRegex(ToolError, "was not found"):
            manage_entities.update_budget(
                customer_id=_CUSTOMER, amount=5, campaign_id="1"
            )


if __name__ == "__main__":
    unittest.main()
