from unittest.mock import Mock, patch

from django.http import QueryDict
from django.test import RequestFactory, SimpleTestCase
from django.urls import reverse

from records import workspace
from records.ui_filters import date_sort


class AnalystWorkspacePolishTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.actor = Mock(pk="analyst-id", is_authenticated=True)
        self.actor.has_perm.return_value = True

    def request(self, data, query=""):
        request = self.factory.post("/incidents/claim/" + query, data)
        request.user = self.actor
        request.session = {}
        return request

    def test_bulk_claim_deduplicates_and_preserves_filters(self):
        request = self.request({"incident_ids": ["b", "a", "b"]}, "?category=X&category=Y&order=asc")
        with patch.object(workspace, "update_investigation", side_effect=[None, ValueError("occupied")]) as update:
            response = workspace.claim_incidents(request)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("incidents-page") + "?category=X&category=Y&order=asc")
        self.assertEqual(request.session["incident_claim_notice"], {"claimed": 1, "skipped": 1})
        self.assertEqual([call.args[1] for call in update.call_args_list], ["a", "b"])
        self.assertTrue(all(call.kwargs == {"claim": True} for call in update.call_args_list))

    def test_single_claim_ignores_bulk_selection(self):
        request = self.request({"single_incident": "a", "incident_ids": ["b", "c"]})
        with patch.object(workspace, "update_investigation") as update:
            workspace.claim_incidents(request)
        update.assert_called_once_with(self.actor, "a", claim=True)

    def test_claim_requires_investigation_permission(self):
        self.actor.has_perm.return_value = False
        with patch.object(workspace, "update_investigation") as update:
            response = workspace.claim_incidents(self.request({"incident_ids": ["a"]}))
        self.assertEqual(response.status_code, 403)
        update.assert_not_called()

    def test_sort_preserves_multiple_categories_and_drops_page(self):
        result = date_sort(QueryDict("category=A&category=B&page=5&scope=mine"))
        query = QueryDict(result["query"])
        self.assertEqual(query.getlist("category"), ["A", "B"])
        self.assertEqual(query["scope"], "mine")
        self.assertEqual(query["order"], "asc")
        self.assertNotIn("page", query)
        self.assertEqual(result["aria"], "descending")
        self.assertEqual(date_sort(query)["next"], "desc")
