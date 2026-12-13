import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from spark_console.db import session_scope
from spark_console.models import User
from tests.console import test_directory


class DesignSystemTests(TestCase):
    def setUp(self):
        self.fixture = test_directory.DirectoryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.client = self.fixture.client

    def test_user_pages_share_design_and_keep_workflow_controls(self):
        for route in ['/dashboard', '/accounts', '/runs', '/subscription',
                      '/attention', '/notifications', '/account-center', '/help']:
            with self.subTest(route=route):
                response = self.client.get(route)
                self.assertEqual(response.status_code, 200, response.text[:200])
                self.assertIn('<div id="app"></div>', response.text)
                self.assertIn('/assets/index-', response.text)
        self.assertEqual(200, self.client.get('/api/studio').status_code)

    def test_admin_diagnostics_do_not_claim_a_backup_schedule(self):
        with session_scope(self.fixture.engine) as db:
            db.get(User, self.fixture.owner).role = 'admin'
        for route in ['/admin/overview', '/admin/today', '/admin/users', '/admin/tasks', '/admin/runs',
                      '/admin/subscriptions', '/admin/codes', '/admin/audit',
                      '/admin/operations', '/admin/settings', '/admin/settings/mail']:
            with self.subTest(route=route):
                response = self.client.get(route)
                self.assertEqual(response.status_code, 200, response.text[:200])
                self.assertIn('<div id="app"></div>', response.text)
        # Restoring the full process environment drops empty variables on Windows.
        with TemporaryDirectory() as directory, patch.object(
            os, "environ", {**os.environ, "DYFIRE_UPDATE_DIR": directory}
        ):
            response = self.client.get('/admin/diagnostics')
            self.assertEqual(200, response.status_code)
            self.assertIn('items', response.json())
            self.assertNotIn('backup', response.json())

    def test_ordinary_user_cannot_read_admin_diagnostics(self):
        self.assertIn(self.client.get('/admin/diagnostics').status_code, (403,404))

    def test_legacy_task_list_redirects_to_studio(self):
        response=self.client.get('/tasks?account=example',follow_redirects=False)
        self.assertEqual(response.status_code,200)
        self.assertIn('<div id="app"></div>', response.text)

    def test_login_lands_on_account_first_overview(self):
        response=self.fixture.fx.login()
        self.assertEqual(response.headers['location'],'/dashboard')
        self.assertEqual(self.client.get('/',follow_redirects=False).headers['location'],'/dashboard')
        html=self.client.get('/dashboard').text
        self.assertIn('<div id="app"></div>',html)
