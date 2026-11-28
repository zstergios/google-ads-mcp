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

"""Helpers shared by the tests of the GoogleAdsService.Mutate based tools."""

from collections.abc import Callable
import re
from typing import Any
from unittest.mock import MagicMock, create_autospec

from google.ads.googleads.client import GoogleAdsClient
from google.auth.credentials import AnonymousCredentials
from google.protobuf import any_pb2
from google.rpc import status_pb2

_REAL_CLIENT: GoogleAdsClient | None = None


def real_client() -> GoogleAdsClient:
    """A Google Ads client that only builds messages, never calls the API."""
    global _REAL_CLIENT
    if _REAL_CLIENT is None:
        _REAL_CLIENT = GoogleAdsClient(
            credentials=AnonymousCredentials(),
            developer_token="fake-token",
            use_proto_plus=True,
        )
    return _REAL_CLIENT


class FakeGoogleAds:
    """A mocked client whose GoogleAdsService answers GAQL by FROM clause."""

    def __init__(self):
        client = real_client()
        service_class = type(client.get_service("GoogleAdsService"))
        self.service = create_autospec(service_class, instance=True)
        self.client = MagicMock()
        self.client.get_type.side_effect = client.get_type
        self.client.get_service.return_value = self.service
        self.rows: dict[str, list[Any]] = {}
        self.queries: list[str] = []
        self.service.search.side_effect = self._search
        self.service.mutate.side_effect = lambda request: self.response()

    def _search(self, customer_id: str, query: str) -> list[Any]:
        self.queries.append(query)
        match = re.search(r"\bFROM\s+(\w+)", query)
        return list(self.rows.get(match.group(1) if match else "", []))

    def row(self, build: Callable[[Any], None]) -> Any:
        """Creates a GoogleAdsRow and lets `build` fill it in."""
        row = real_client().get_type("GoogleAdsRow")
        build(row)
        return row

    def response(self, results: int = 0) -> Any:
        """An empty MutateGoogleAdsResponse with `results` campaign results."""
        response = real_client().get_type("MutateGoogleAdsResponse")
        for number in range(results):
            item = real_client().get_type("MutateOperationResponse")
            item.campaign_result.resource_name = (
                f"customers/1234567890/campaigns/{number}"
            )
            response.mutate_operation_responses.append(item)
        return response

    def mutate_requests(self) -> list[Any]:
        """Requests sent to GoogleAdsService.mutate, in order."""
        return [
            call.kwargs["request"]
            for call in self.service.mutate.call_args_list
        ]


def partial_failure_response(errors: dict[int, str]) -> Any:
    """A MutateGoogleAdsResponse reporting a failure per operation index."""
    client = real_client()
    failure = client.get_type("GoogleAdsFailure")
    for index, message in errors.items():
        error = client.get_type("GoogleAdsError")
        error.message = message
        element = type(error.location).FieldPathElement(
            field_name="mutate_operations", index=index
        )
        error.location.field_path_elements.append(element)
        failure.errors.append(error)

    detail = any_pb2.Any(
        type_url="type.googleapis.com/google.ads.googleads.errors.GoogleAdsFailure",
        value=type(failure).serialize(failure),
    )
    response = client.get_type("MutateGoogleAdsResponse")
    response.partial_failure_error = status_pb2.Status(
        code=3, message="Some operations failed.", details=[detail]
    )
    return response


def operation_bodies(request: Any) -> list[dict[str, Any]]:
    """Returns the operations of a MutateGoogleAdsRequest as dicts."""
    from ads_mcp import mutate_utils

    return [
        mutate_utils.message_to_dict(type(op).pb(op), False)
        for op in request.mutate_operations
    ]
