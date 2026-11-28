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

"""Tests for the generic mutate tool."""

import json
import unittest
from unittest.mock import patch

from fastmcp.exceptions import ToolError
from google.ads.googleads.errors import GoogleAdsException

from ads_mcp.mcp_header_interceptor import MCPHeaderInterceptor
from ads_mcp.tools import manage_mutate
from tests import mutate_test_utils as mtu

_OPERATIONS = [
    {
        "campaign_budget_operation": {
            "create": {
                "resource_name": "customers/1234567890/campaignBudgets/-1",
                "name": "Search budget",
                "amount_micros": 10000000,
            }
        }
    },
    {
        "campaign_operation": {
            "create": {
                "resource_name": "customers/1234567890/campaigns/-2",
                "name": "Search - eshop",
                "status": "PAUSED",
                "advertising_channel_type": "SEARCH",
                "campaign_budget": "customers/1234567890/campaignBudgets/-1",
                "manual_cpc": {},
                "contains_eu_political_advertising": (
                    "DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING"
                ),
            }
        }
    },
]


class TestMutate(unittest.TestCase):
    """Tests the manage_mutate tool end to end with a mocked service."""

    def setUp(self):
        self.fake = mtu.FakeGoogleAds()
        patcher = patch(
            "ads_mcp.utils.get_googleads_client", return_value=self.fake.client
        )
        self.mock_get_client = patcher.start()
        self.addCleanup(patcher.stop)

    def test_propose_and_commit(self):
        proposal = json.loads(
            manage_mutate.mutate(
                customer_id="123-456-7890",
                operations=_OPERATIONS,
                login_customer_id="999-888-7777",
            )
        )

        self.mock_get_client.assert_called_with(
            login_customer_id="999-888-7777"
        )
        _, service_kwargs = self.fake.client.get_service.call_args
        self.assertIsInstance(
            service_kwargs["interceptors"][0], MCPHeaderInterceptor
        )
        self.assertEqual(proposal["status"], "PROPOSED")
        entities = {
            item["entity_readable"] for item in proposal["change_items"]
        }
        self.assertEqual(entities, {"Campaign Budget", "Campaign"})

        request = self.fake.mutate_requests()[0]
        self.assertEqual(request.customer_id, "1234567890")
        self.assertTrue(request.validate_only)
        bodies = mtu.operation_bodies(request)
        self.assertEqual(
            bodies[1]["campaign_operation"]["create"]["campaign_budget"],
            "customers/1234567890/campaignBudgets/-1",
        )

        self.fake.service.mutate.side_effect = lambda request: (
            self.fake.response(results=2)
        )
        result = json.loads(
            manage_mutate.mutate(
                customer_id="1234567890",
                operations=_OPERATIONS,
                login_customer_id="999-888-7777",
                validate_only=False,
                checksum=proposal["checksum"],
            )
        )
        self.assertEqual(result["status"], "COMMITTED")
        self.assertEqual(len(result["results"]), 2)
        self.assertFalse(self.fake.mutate_requests()[-1].validate_only)

    def test_validation_error_is_reported(self):
        failure = mtu.real_client().get_type("GoogleAdsFailure")
        error = mtu.real_client().get_type("GoogleAdsError")
        error.message = "Budget amount is too low."
        failure.errors.append(error)
        exception = GoogleAdsException(
            error=None, call=None, failure=failure, request_id="req-1"
        )
        self.fake.service.mutate.side_effect = exception

        with self.assertRaisesRegex(ToolError, "Budget amount is too low"):
            manage_mutate.mutate(
                customer_id="1234567890", operations=_OPERATIONS
            )

    def test_partial_failure_commit(self):
        operations = [
            {
                "campaign_operation": {
                    "update": {
                        "resource_name": f"customers/1234567890/campaigns/{i}",
                        "status": "PAUSED",
                    }
                }
            }
            for i in (1, 2)
        ]
        proposal = json.loads(
            manage_mutate.mutate(
                customer_id="1234567890",
                operations=operations,
                partial_failure=True,
            )
        )
        self.assertTrue(self.fake.mutate_requests()[0].partial_failure)

        response = mtu.partial_failure_response({1: "Not found."})
        item = mtu.real_client().get_type("MutateOperationResponse")
        item.campaign_result.resource_name = "customers/1234567890/campaigns/1"
        response.mutate_operation_responses.append(item)
        response.mutate_operation_responses.append(
            mtu.real_client().get_type("MutateOperationResponse")
        )
        self.fake.service.mutate.side_effect = None
        self.fake.service.mutate.return_value = response

        result = json.loads(
            manage_mutate.mutate(
                customer_id="1234567890",
                operations=operations,
                partial_failure=True,
                validate_only=False,
                checksum=proposal["checksum"],
            )
        )
        self.assertEqual(result["status"], "PARTIALLY_COMMITTED")
        self.assertEqual(
            [r["status"] for r in result["results"]], ["OK", "FAILED"]
        )


if __name__ == "__main__":
    unittest.main()
