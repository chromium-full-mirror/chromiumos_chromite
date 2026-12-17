# Copyright 2016 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Module that contains unittests for auth module."""

import os
from pathlib import Path
import subprocess
import tempfile
import time

from chromite.lib import auth
from chromite.lib import cipd
from chromite.lib import cros_build_lib
from chromite.lib import cros_test_lib


# Space-delimited scopes passed to `luci-auth token -scopes` for Gerrit auth.
_EXPECTED_GERRIT_SCOPES = (
    "https://www.googleapis.com/auth/userinfo.email "
    "https://www.googleapis.com/auth/gerritcodereview"
)
# Environment variable checked by auth.GitCreds to select luci-auth.
_CREDENTIAL_HELPER_ENVVAR = "LUCI_AUTH_CREDENTIAL_HELPER"
# Sample credential helper path used in unit tests.
_TEST_CREDENTIAL_HELPER = "/usr/bin/sso-cred-helper"


class AuthTest(cros_test_lib.RunCommandTestCase):
    """Test cases for methods in auth."""

    def setUp(self) -> None:
        self.PatchObject(time, "sleep")
        self.get_luci_auth_mock = self.PatchObject(
            auth, "GetLuciAuth", return_value="luci-auth", autospec=True
        )
        self.get_luci_git_creds_mock = self.PatchObject(
            auth,
            "GetLuciGitCreds",
            return_value="git-credential-luci",
            autospec=True,
        )
        self.PatchDict(os.environ)
        os.environ.pop(_CREDENTIAL_HELPER_ENVVAR, None)

    def testContextDefaultScopes(self) -> None:
        """Test Context with default scopes."""
        self.assertEqual(
            auth.Context(["gsutil", "ls"]),
            [
                "luci-auth",
                "context",
                "-scopes",
                "https://www.googleapis.com/auth/userinfo.email",
                "--",
                "gsutil",
                "ls",
            ],
        )

    def testContextSuppliedScopes(self) -> None:
        """Test Context with scopes supplied."""
        self.assertEqual(
            auth.Context(
                ["gsutil", "ls"], ["https://fake-scope", "https://fake-scope2"]
            ),
            [
                "luci-auth",
                "context",
                "-scopes",
                "https://fake-scope https://fake-scope2",
                "--",
                "gsutil",
                "ls",
            ],
        )

    def testLoginFailed(self) -> None:
        """Test Login failing."""
        self.rc.AddCmdResult(["luci-auth", "login"], stderr="", returncode=1)
        self.assertRaises(auth.AccessTokenError, auth.Login)

    def testLoginPassed(self) -> None:
        """Test Login working."""
        self.rc.AddCmdResult(["luci-auth", "login"], stdout="")
        self.assertIsNone(auth.Login())

    def testGitCredsFailed(self) -> None:
        """Test git-credential-luci failing."""
        self.rc.AddCmdResult(
            ["git-credential-luci", "get"], stderr="", returncode=1
        )
        self.assertRaises(auth.AccessTokenError, auth.GitCreds)

    def testGitCredsPassed(self) -> None:
        """Test git-credential-luci working."""
        stdout = "\n".join(
            [
                "user=some-luci-user",
                "password=some-git-password",
            ]
        )
        self.rc.AddCmdResult(["git-credential-luci", "get"], stdout=stdout)
        self.assertEqual(auth.GitCreds(), "some-git-password")

    def testGitCredsNoPassword(self) -> None:
        """Test git-credential-luci returning unknown output."""
        stdout = "\n".join(
            [
                "unknown stdout format, line #1",
                "unknown stdout format, line #2",
            ]
        )
        self.rc.AddCmdResult(["git-credential-luci", "get"], stdout=stdout)
        self.assertRaises(auth.AccessTokenError, auth.GitCreds)

    def test_given_helper_set_when_git_creds_then_uses_luci_auth(self) -> None:
        self.PatchDict(
            os.environ, {_CREDENTIAL_HELPER_ENVVAR: _TEST_CREDENTIAL_HELPER}
        )
        self.rc.AddCmdResult(
            ["luci-auth", "token", "-scopes", _EXPECTED_GERRIT_SCOPES],
            stdout="sso-access-token\n",
        )

        self.assertEqual(auth.GitCreds(), "sso-access-token")
        self.assertCommandContains(
            ["luci-auth", "token", "-scopes", _EXPECTED_GERRIT_SCOPES],
            input=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.assertCommandContains(
            ["git-credential-luci", "get"], expected=False
        )

    def test_given_empty_helper_when_git_creds_then_skips_luci_auth(
        self,
    ) -> None:
        self.PatchDict(os.environ, {_CREDENTIAL_HELPER_ENVVAR: ""})
        self.rc.AddCmdResult(
            ["git-credential-luci", "get"],
            stdout="password=token=with=equals\n",
        )

        self.assertEqual(auth.GitCreds(), "token=with=equals")
        self.assertCommandContains(["luci-auth", "token"], expected=False)

    def test_given_helper_set_when_luci_auth_fails_then_falls_back(
        self,
    ) -> None:
        self.PatchDict(
            os.environ, {_CREDENTIAL_HELPER_ENVVAR: _TEST_CREDENTIAL_HELPER}
        )
        self.rc.AddCmdResult(
            ["luci-auth", "token", "-scopes", _EXPECTED_GERRIT_SCOPES],
            stderr="No LOAS credentials available",
            returncode=1,
        )
        self.rc.AddCmdResult(
            ["git-credential-luci", "get"],
            stdout="username=git-luci\npassword=fallback-token\n",
        )

        self.assertEqual(auth.GitCreds(), "fallback-token")
        self.assertCommandContains(
            ["git-credential-luci", "get"],
            input=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def test_given_helper_set_when_luci_auth_empty_then_falls_back(
        self,
    ) -> None:
        self.PatchDict(
            os.environ, {_CREDENTIAL_HELPER_ENVVAR: _TEST_CREDENTIAL_HELPER}
        )
        self.rc.AddCmdResult(
            ["luci-auth", "token", "-scopes", _EXPECTED_GERRIT_SCOPES],
            stdout="  \n",
        )
        self.rc.AddCmdResult(
            ["git-credential-luci", "get"],
            stdout="password=fallback-token\n",
        )

        self.assertEqual(auth.GitCreds(), "fallback-token")

    def test_given_helper_set_when_cipd_fails_then_falls_back(self) -> None:
        self.PatchDict(
            os.environ, {_CREDENTIAL_HELPER_ENVVAR: _TEST_CREDENTIAL_HELPER}
        )
        self.get_luci_auth_mock.side_effect = cipd.Error("cipd failed")
        self.rc.AddCmdResult(
            ["git-credential-luci", "get"],
            stdout="password=fallback-token\n",
        )

        self.assertEqual(auth.GitCreds(), "fallback-token")

    def test_given_helper_set_when_luci_run_errors_then_falls_back(
        self,
    ) -> None:
        self.PatchDict(
            os.environ, {_CREDENTIAL_HELPER_ENVVAR: _TEST_CREDENTIAL_HELPER}
        )
        self.get_luci_auth_mock.side_effect = cros_build_lib.RunCommandError(
            "cipd ensure failed"
        )
        self.rc.AddCmdResult(
            ["git-credential-luci", "get"],
            stdout="password=fallback-token\n",
        )

        self.assertEqual(auth.GitCreds(), "fallback-token")

    def test_given_git_helper_error_when_git_creds_then_raises_error(
        self,
    ) -> None:
        self.get_luci_git_creds_mock.side_effect = (
            cros_build_lib.RunCommandError("cipd failed")
        )

        self.assertRaises(auth.AccessTokenError, auth.GitCreds)

    def test_given_empty_password_when_git_creds_then_raises_error(
        self,
    ) -> None:
        self.rc.AddCmdResult(
            ["git-credential-luci", "get"],
            stdout="username=git-luci\npassword=   \n",
        )

        self.assertRaises(auth.AccessTokenError, auth.GitCreds)

    def test_given_service_account_when_git_creds_then_skips_luci_auth(
        self,
    ) -> None:
        self.PatchDict(
            os.environ, {_CREDENTIAL_HELPER_ENVVAR: _TEST_CREDENTIAL_HELPER}
        )
        with tempfile.NamedTemporaryFile() as service_account_file:
            service_account_path = Path(service_account_file.name)
            self.rc.AddCmdResult(
                [
                    "git-credential-luci",
                    "get",
                    f"-service-account-json={service_account_path}",
                ],
                stdout="password=service-account-token\n",
            )

            self.assertEqual(
                auth.GitCreds(service_account_path),
                "service-account-token",
            )
            self.assertCommandContains(["luci-auth", "token"], expected=False)
