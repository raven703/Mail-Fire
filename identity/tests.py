from argon2 import PasswordHasher
from django.contrib.auth import authenticate
from django.core.management import call_command
from django.test import Client, TestCase

from identity.accounts import AccountError, save_account
from identity.models import User
from records.models import Account


class AuthCutoverTests(TestCase):
    def test_account_editor_is_modal_and_errors_preserve_values_not_password(self):
        admin = User.objects.create_user("modal-admin", "admin-test-password", role="admin")
        self.client.force_login(admin)
        session = self.client.session
        session["mice_access_version"] = admin.access_version
        session.save()
        response = self.client.get("/users/?new=1")
        self.assertContains(response, '<dialog class="editor-dialog"')
        self.assertContains(response, 'aria-labelledby="account-dialog-title"')
        self.assertContains(response, "data-dialog-close")
        response = self.client.post(
            "/users/",
            {
                "username": "bad",
                "role": "invalid",
                "password": "never-echo-this-secret",
                "action": "save",
            },
        )
        self.assertContains(response, '<dialog class="editor-dialog"')
        self.assertContains(response, 'value="bad"')
        self.assertNotContains(response, "never-echo-this-secret")

    def test_account_management_sync_revocation_and_self_protection(self):
        admin = User.objects.create_user("administrator", "admin-test-password", role="admin")
        self.assertTrue(Account.objects.filter(pk=admin.pk, role="admin").exists())
        user = save_account(
            admin,
            {
                "username": "new-analyst",
                "role": "analyst",
                "originals": True,
                "password": "analyst-test-password",
            },
        )
        self.assertEqual(Account.objects.get(pk=user.pk).username, user.username)
        self.client.post(
            "/api/login",
            {"username": user.username, "password": "analyst-test-password"},
            content_type="application/json",
        )
        self.assertEqual(self.client.get("/api/me").status_code, 200)
        save_account(admin, {"username": user.username, "role": "observer"}, user.pk)
        self.assertEqual(self.client.get("/api/me").status_code, 401)
        with self.assertRaises(AccountError):
            save_account(admin, account_id=admin.pk, revoke=True)
        save_account(admin, account_id=user.pk, revoke=True)
        self.assertFalse(Account.objects.get(pk=user.pk).enabled)

    def test_import_login_upgrade_and_permissions(self):
        account = Account.objects.create(
            username="legacy-admin",
            password_hash=PasswordHasher().hash("a-test-password"),
            role="admin",
            originals=False,
            enabled=True,
        )
        call_command("import_legacy_accounts", verbosity=0)
        user = authenticate(username="legacy-admin", password="a-test-password")
        self.assertEqual(user.pk, account.pk)
        self.assertTrue(user.password.startswith("argon2$"))
        self.assertTrue(user.has_perm("identity.administer"))
        self.assertFalse(user.has_perm("identity.view_originals"))
        user.is_superuser = True
        self.assertFalse(user.has_perm("identity.view_originals"))
        user.role = "observer"
        self.assertFalse(user.has_perm("identity.investigate"))
        user.is_active = False
        self.assertFalse(user.has_perm("identity.access_mice"))
        call_command("import_legacy_accounts", verbosity=0)
        self.assertEqual(User.objects.count(), 1)

    def test_csrf_login_logout_and_disabled_account(self):
        user = User.objects.create_user("analyst", "test-password", role="analyst")
        client = Client(enforce_csrf_checks=True)
        body = {"username": "analyst", "password": "test-password"}
        self.assertEqual(client.post("/api/login", body, content_type="application/json").status_code, 403)
        token = client.get("/api/csrf").json()["csrf"]
        response = client.post("/api/login", body, content_type="application/json", HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(client.get("/api/me").json()["role"], "analyst")
        self.assertEqual(
            client.post("/api/logout", HTTP_X_CSRFTOKEN=response.json()["csrf"]).status_code, 200
        )
        self.assertEqual(client.get("/api/me").status_code, 401)
        user.is_active = False
        user.save()
        self.assertIsNone(authenticate(username="analyst", password="test-password"))


class TrainerImportNavigationTests(TestCase):
    """Boosted workspace links must receive a complete #mice-content response."""

    def setUp(self):
        admin = User.objects.create_user("trainer-nav-admin", "test-password", role="admin")
        self.client.force_login(admin)
        session = self.client.session
        session["mice_access_version"] = admin.access_version
        session.save()

    def test_boosted_get_contains_workspace_and_navigation_can_continue(self):
        response = self.client.get("/models/import/", HTTP_HX_REQUEST="true",
                                   HTTP_HX_TARGET="mice-content")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="mice-content"')
        self.assertContains(response, 'id="trainer-import"')
        self.assertContains(response, 'id="workspace-navigation"')

    def test_import_form_post_returns_fragment_only_for_its_own_target(self):
        response = self.client.post("/models/import/", {}, HTTP_HX_REQUEST="true",
                                    HTTP_HX_TARGET="trainer-import")
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, 'Импорт обученных моделей', status_code=400)
        self.assertNotContains(response, 'id="mice-content"', status_code=400)
        response = self.client.post("/models/import/", {}, HTTP_HX_REQUEST="true",
                                    HTTP_HX_TARGET="mice-content")
        self.assertContains(response, 'id="mice-content"', status_code=400)


class TableWidthPreferencesTests(TestCase):
    def setUp(self):
        self.first = User.objects.create_user("width-user-a", "test-password", role="analyst")
        self.second = User.objects.create_user("width-user-b", "test-password", role="analyst")
        self.client.force_login(self.first)

    def test_widths_persist_per_user_and_table_without_erasing_theme(self):
        from records.models import Setting

        self.assertEqual(self.client.post("/api/workspace/preferences", {"theme": "dark"}).status_code, 200)
        widths = '{"c1-n8": 240, "c4-n8": 360}'
        response = self.client.post("/api/workspace/preferences", {"table": "incidents", "widths": widths})
        self.assertEqual(response.status_code, 200)
        self.client.post("/api/workspace/preferences", {"table": "messages", "widths": '{"c2-n10": 180}'})
        saved = self.client.get("/api/workspace/preferences").json()
        self.assertEqual(saved["theme"], "dark")
        self.assertEqual(saved["table_widths"]["incidents"], {"c1-n8": 240, "c4-n8": 360})
        self.assertEqual(saved["table_widths"]["messages"], {"c2-n10": 180})
        self.client.post("/api/workspace/preferences", {"theme": "light"})
        self.assertEqual(self.client.get("/api/workspace/preferences").json()["table_widths"]["incidents"]["c1-n8"], 240)
        self.assertEqual(Setting.objects.get(pk="ui:" + self.first.pk).value["theme"], "light")
        self.client.force_login(self.second)
        self.assertEqual(self.client.get("/api/workspace/preferences").json()["table_widths"], {})

    def test_invalid_widths_rejected(self):
        for widths in ('{"c1-n8": -2}', '{"c1-n8": 100000}', '{"bad key": 100}',
                       '{"c1-n8": true}', '[]', 'not json'):
            with self.subTest(widths=widths):
                self.assertEqual(self.client.post("/api/workspace/preferences", {
                    "table": "incidents", "widths": widths,
                }).status_code, 400)
        self.assertEqual(self.client.post("/api/workspace/preferences", {
            "theme": "dark", "table": "incidents", "widths": "{}",
        }).status_code, 400)

    def test_tables_opt_in_only_on_requested_pages(self):
        from django.template.loader import render_to_string
        html = render_to_string("records/messages.html")
        self.assertIn('data-resizable-table="messages"', html)
        self.assertIn("table-resize.js", render_to_string("identity/base.html"))
        html = render_to_string("records/incidents.html")
        self.assertIn('data-resizable-table="incidents"', html)
