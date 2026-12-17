# Copyright 2014 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unittests for gob_util.py"""

import base64
import http.client
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any
import urllib.request

import pytest

from chromite.lib import auth
from chromite.lib import constants
from chromite.lib import cros_build_lib
from chromite.lib import cros_test_lib
from chromite.lib import git
from chromite.lib import gob_util
from chromite.lib import timeout_util


gob_util.TRY_LIMIT = 1


class FakeHTTPResponse:
    """Enough of a HTTPResponse for FetchUrl.

    See https://docs.python.org/3/library/http.client.html#httpresponse-objects
    for more details.
    """

    def __init__(
        self, body=b"", headers=(), reason=None, status=200, version=11
    ) -> None:
        if reason is None:
            reason = http.client.responses[status]

        self.body = body
        self.headers = dict(headers)
        self.msg = None
        self.reason = reason
        self.status = status
        self.version = version

    def read(self):
        return self.body

    def getheader(self, name, default=None):
        return self.headers.get(name, default)

    def getheaders(self):
        return tuple(self.headers.items())


class GobTest(cros_test_lib.MockTestCase):
    """Unittests that use mocks."""

    UTF8_DATA = b"That\xe2\x80\x99s an error. That\xe2\x80\x99s all we know."

    def setUp(self) -> None:
        self.create_http_request = self.PatchObject(
            gob_util, "CreateHttpReq", autospec=False
        )
        self.conn = self.PatchObject(urllib.request, "urlopen")

    def testUtf8Response(self) -> None:
        """Handle gerrit responses w/UTF8 in them."""
        self.conn.return_value.__enter__.return_value = FakeHTTPResponse(
            body=self.UTF8_DATA
        )
        gob_util.FetchUrl("", "")

    def testUtf8Response502(self) -> None:
        self.conn.return_value.__enter__.return_value = FakeHTTPResponse(
            body=self.UTF8_DATA, status=502
        )

        with self.assertRaises(gob_util.InternalGOBError):
            gob_util.FetchUrl("", "")

    def testCherryPick(self) -> None:
        """Test correct format of cherry-pick request."""
        body = json.dumps({"change_id": "I0001"}).encode()
        xss_protection_prefix = b")]}'\n"
        body = xss_protection_prefix + body
        self.conn.return_value.__enter__.return_value = FakeHTTPResponse(
            body=body
        )
        gob_util.CherryPick(
            host="chromium",
            change=1234,
            branch="target_branch",
            base_commit="I123",
        )
        self.create_http_request.assert_called_with(
            "chromium",
            "changes/1234/revisions/current/cherrypick",
            reqtype="POST",
            headers=None,
            body={
                "destination": "target_branch",
                "message": "",
                "allow_conflicts": False,
                "base": "I123",
            },
        )

    def testConnectionTimeout(self) -> None:
        """Exercise the timeout process."""
        # To finish the test quickly, we need to shorten the timeout.
        self.PatchObject(gob_util, "REQUEST_TIMEOUT_SECONDS", 1)

        # Setup a 'hanging' network connection.
        def simulateHang(*_args, **_kwargs) -> None:
            time.sleep(30)
            self.fail("Would hang forever.")

        self.conn.return_value.__enter__.side_effect = simulateHang

        # Verify that we fail, with expected timeout error.
        with self.assertRaises(timeout_util.TimeoutError):
            gob_util.FetchUrl("", "")

    def testHtmlParser(self) -> None:
        """Verify that GOB error message is parsed properly."""
        html_data = """
<!DOCTYPE html>
 <html lang=en>
 <meta charset=utf-8>
 <meta name=viewport>
 <title>Error 403 (Forbidden)!!1</title>
 <style>"*{margin:0;padding:0}"</style>
 <div id="af-error-container">
 <a href=//www.google.com><span id=logo aria-label=Google></span></a>

 <p>Error <b>403.</b><br><ins>That's an error.<p>Too bad...</ins>
 </div>
 <div id="come other stuff">
    some other stuff
 </div>
<html>"""
        expected_parsed_data = """Error 403.
That's an error.

Too bad..."""
        ep = gob_util.ErrorParser()
        ep.feed(html_data)
        ep.close()
        self.assertEqual(expected_parsed_data, ep.ParsedDiv())

    def testCreateChange(self) -> None:
        body = json.dumps({"change_num": 123456}).encode()
        xss_protection_prefix = b")]}'\n"
        body = xss_protection_prefix + body
        self.conn.return_value.__enter__.return_value = FakeHTTPResponse(
            body=body, status=200
        )
        change_json = gob_util.CreateChange(
            "some.git.url", "project", "branch", "subject", True
        )
        self.assertEqual(change_json["change_num"], 123456)

        self.conn.return_value.__enter__.return_value = FakeHTTPResponse(
            body=body, status=201
        )
        change_json = gob_util.CreateChange(
            "some.git.url", "project", "branch", "subject", True
        )
        self.assertEqual(change_json["change_num"], 123456)

    def testChangeEdit(self) -> None:
        self.conn.return_value.__enter__.return_value = FakeHTTPResponse(
            body={}, status=204
        )
        gob_util.ChangeEdit(
            "some.git.url", 123456, "some/file/path", "some file contents"
        )

    def testPublishChangeEdit(self) -> None:
        self.conn.return_value.__enter__.return_value = FakeHTTPResponse(
            body={}, status=204
        )
        gob_util.PublishChangeEdit("some.git.url", 123456)

    def testGetFileContents(self) -> None:
        expected_contents = "some file contents"
        body = base64.b64encode(expected_contents.encode())
        self.conn.return_value.__enter__.return_value = FakeHTTPResponse(
            body=body, status=200
        )
        contents = gob_util.GetFileContentsOnHead(
            "some.git.url", "some/file/path"
        )
        self.assertEqual(contents, expected_contents)
        contents = gob_util.GetFileContents("some.git.url", "some/file/path")
        self.assertEqual(contents, expected_contents)

    def testGetFileContentsFromGerrit(self) -> None:
        """Test for GetFileContentsFromGerrit()"""

        expected_contents = "some file contents"
        body = base64.b64encode(expected_contents.encode())
        self.conn.return_value.__enter__.return_value = FakeHTTPResponse(
            body=body, status=200
        )
        contents = gob_util.GetFileContentsFromGerrit(
            "some.git.url", "100000", "some/file/path"
        )
        self.assertEqual(contents, expected_contents)

    def testGetChangeMergeable(self) -> None:
        """Test for GetChangeMergeable()"""

        mergeable_info = {"mergeable": True}
        body = json.dumps(mergeable_info).encode()
        xss_protection_prefix = b")]}'\n"
        body = xss_protection_prefix + body
        self.conn.return_value.__enter__.return_value = FakeHTTPResponse(
            body=body, status=200
        )
        result = gob_util.GetChangeMergeable("some.git.url", "100000")
        self.assertEqual(result, mergeable_info)

    def testRebase(self) -> None:
        """Test for Rebase()"""

        change_info = {}
        body = json.dumps(change_info).encode()
        xss_protection_prefix = b")]}'\n"
        body = xss_protection_prefix + body
        self.conn.return_value.__enter__.return_value = FakeHTTPResponse(
            body=body, status=200
        )
        result = gob_util.Rebase(
            "some.git.url",
            "100000",
            base="200000",
            on_behalf_of_uploader=True,
            allow_conflicts=False,
        )
        self.assertEqual(result, change_info)

    def testRebaseDefault(self) -> None:
        """Test for Rebase() with default arguments (body={})."""

        change_info = {}
        body = json.dumps(change_info).encode()
        xss_protection_prefix = b")]}'\n"
        body = xss_protection_prefix + body
        self.conn.return_value.__enter__.return_value = FakeHTTPResponse(
            body=body, status=200
        )
        result = gob_util.Rebase("some.git.url", "100000")
        self.assertEqual(result, change_info)

    def testSetReviewAttentionSet(self) -> None:
        """Test SetReview() sends attention set updates."""
        body = b")]}'\n" + json.dumps({}).encode()
        self.conn.return_value.__enter__.return_value = FakeHTTPResponse(
            body=body, status=200
        )
        gob_util.SetReview(
            "some.git.url",
            "100000",
            notify="ALL",
            add_to_attention_set=["add@test.org"],
            remove_from_attention_set=["rem@test.org"],
        )
        self.create_http_request.assert_called_once_with(
            "some.git.url",
            "changes/100000/revisions/current/review",
            reqtype="POST",
            headers=None,
            body={
                "reviewers": [],
                "notify": "ALL",
                "add_to_attention_set": [
                    {"user": "add@test.org", "reason": "chromite gerrit CLI"}
                ],
                "remove_from_attention_set": [
                    {"user": "rem@test.org", "reason": "chromite gerrit CLI"}
                ],
            },
        )

    def testSetReviewNoOp(self) -> None:
        """Test SetReview() returns early when no changes are requested."""
        gob_util.SetReview(
            "some.git.url",
            "100000",
            notify="ALL",
            add_to_attention_set=set(),
            remove_from_attention_set=set(),
        )
        self.create_http_request.assert_not_called()


class GetCookieTests(cros_test_lib.TestCase):
    """Unittests for GetCookies()"""

    def testSimple(self) -> None:
        with tempfile.NamedTemporaryFile(mode="w+") as f:
            f.write(".googlesource.com\tTRUE\t/f\tTRUE\t2147483647\to\tfoo=bar")
            f.flush()
            cookies = gob_util.GetCookies(
                "foo.googlesource.com", "/foo", [f.name]
            )
            self.assertEqual(cookies, {"o": "foo=bar"})
            cookies = gob_util.GetCookies("google.com", "/foo", [f.name])
            self.assertEqual(cookies, {})
            cookies = gob_util.GetCookies("foo.googlesource.com", "/", [f.name])
            self.assertEqual(cookies, {})


class ParseConfigFileTest(cros_test_lib.TestCase):
    """Unittest for ParseConfig()"""

    def testSimple(self) -> None:
        with tempfile.NamedTemporaryFile(mode="w+") as f:
            secret = "Basic S0MEVERYL0NGSTR1NGHERETHATWENEEDT0GET="
            f.write(f"[http]\n\t\tExtraHeader = Authorization: {secret}\n")
            f.flush()
            headers = gob_util.ParseConfig(Path(f.name))
            self.assertEqual(headers, {"Authorization": secret})


class GetSsoConfigTest(cros_test_lib.MockTempDirTestCase):
    """Unittests for GetSsoConfig()."""

    def testRefreshSsoCreds(self) -> None:
        """Test that GetSsoConfig refreshes SSO cookies via git-remote-sso."""
        cookie_file = self.tempdir / "cookies.txt"
        config_file = self.tempdir / "gitconfig"
        config_file.write_text(
            "[http]\n\tExtraHeader = Authorization: Basic token\n",
            encoding="utf-8",
        )

        def fake_dbg_run(
            cmd: list[str], **_kwargs: Any
        ) -> cros_build_lib.CompletedProcess:
            if "--print_config" in cmd:
                return cros_build_lib.CompletedProcess(
                    args=cmd,
                    returncode=0,
                    stdout=(
                        "http.proxy=localhost:1234\n"
                        f"http.cookiefile={cookie_file}.999\n"
                        f"include.path={config_file}\n"
                    ),
                    stderr="",
                )
            cookie_file.write_text(
                ".google.com\tTRUE\t/\tTRUE\t2147483647\tsid\tval\n",
                encoding="utf-8",
            )
            return cros_build_lib.CompletedProcess(
                args=cmd, returncode=0, stdout="", stderr=""
            )

        dbg_run_mock = self.PatchObject(
            cros_build_lib, "dbg_run", side_effect=fake_dbg_run
        )
        cookies, headers, proxy = gob_util.GetSsoConfig(
            "chromium-review.googlesource.com"
        )
        self.assertEqual(cookies, {"sid": "val"})
        self.assertEqual(headers, {"Authorization": "Basic token"})
        self.assertEqual(proxy, "localhost:1234")
        dbg_run_mock.assert_any_call(
            [
                "git-remote-sso",
                "sso://chromium/All-Projects",
                "sso://chromium/All-Projects",
            ],
            input="list\n\n",
            check=False,
            capture_output=True,
            encoding="utf-8",
        )

    def test_given_sso_error_when_get_sso_config_then_attaches_warning(
        self,
    ) -> None:
        dbg_run_mock = self.PatchObject(
            cros_build_lib,
            "dbg_run",
            side_effect=cros_build_lib.RunCommandError(
                "git-remote-sso failed",
                cros_build_lib.CompletedProcess(
                    args=["git-remote-sso"],
                    returncode=1,
                    stderr="CorpSSO login required\n",
                ),
            ),
            autospec=True,
        )

        with self.assertNoLogs(level="WARNING"):
            with self.assertRaises(
                gob_util.SsoNotSupportedError
            ) as caught_error:
                gob_util.GetSsoConfig("CHROMIUM-REVIEW.GOOGLESOURCE.COM")

        dbg_run_mock.assert_called_once()
        self.assertEqual(
            dbg_run_mock.call_args.args[0],
            ["git-remote-sso", "--print_config", "sso://chromium"],
        )
        self.assertEqual(
            caught_error.exception.warning,
            "Unable to get SSO config: CorpSSO login required",
        )

    def test_given_blank_stderr_when_get_sso_config_then_uses_error_text(
        self,
    ) -> None:
        self.PatchObject(
            cros_build_lib,
            "dbg_run",
            side_effect=cros_build_lib.RunCommandError(
                "git-remote-sso failed",
                cros_build_lib.CompletedProcess(
                    args=["git-remote-sso"],
                    returncode=1,
                    stderr="  \n",
                ),
            ),
            autospec=True,
        )

        with self.assertNoLogs(level="WARNING"):
            with self.assertRaises(
                gob_util.SsoNotSupportedError
            ) as caught_error:
                gob_util.GetSsoConfig("chromium-review.googlesource.com")

        self.assertIsNotNone(caught_error.exception.warning)
        warning = caught_error.exception.warning or ""
        self.assertStartsWith(warning, "Unable to get SSO config: ")
        self.assertIn("git-remote-sso failed", warning)

    def test_given_missing_sso_when_get_sso_config_then_warning_none(
        self,
    ) -> None:
        self.PatchObject(
            cros_build_lib,
            "dbg_run",
            side_effect=cros_build_lib.RunCommandError(
                "git-remote-sso not found",
                cros_build_lib.CompletedProcess(
                    args=["git-remote-sso"],
                    returncode=127,
                    stderr="",
                ),
                exception=FileNotFoundError(),
            ),
            autospec=True,
        )

        with self.assertNoLogs(level="WARNING"):
            with self.assertRaises(
                gob_util.SsoNotSupportedError
            ) as caught_error:
                gob_util.GetSsoConfig("chromium-review.googlesource.com")

        self.assertIsNone(caught_error.exception.warning)

    def test_given_refresh_error_when_get_sso_config_then_attaches_warning(
        self,
    ) -> None:
        cookie_file = self.tempdir / "cookies.txt"
        config_file = self.tempdir / "gitconfig"
        self.PatchObject(
            cros_build_lib,
            "dbg_run",
            side_effect=[
                cros_build_lib.CompletedProcess(
                    args=["git-remote-sso", "--print_config"],
                    returncode=0,
                    stdout=(
                        "http.proxy=localhost:1234\n"
                        f"http.cookiefile={cookie_file}.999\n"
                        f"include.path={config_file}\n"
                    ),
                    stderr="",
                ),
                cros_build_lib.CompletedProcess(
                    args=["git-remote-sso"],
                    returncode=1,
                    stdout="",
                    stderr="  \n",
                ),
            ],
            autospec=True,
        )
        config_file.write_text(
            "[http]\n\tExtraHeader = Authorization: Basic token\n",
            encoding="utf-8",
        )

        with self.assertNoLogs(level="WARNING"):
            with self.assertRaises(
                gob_util.SsoNotSupportedError
            ) as caught_error:
                gob_util.GetSsoConfig("chromium-review.googlesource.com")

        self.assertEqual(
            caught_error.exception.warning,
            "SSO refresh failed with: exit code 1",
        )


class CreateHttpReqTest(cros_test_lib.MockTestCase):
    """Unittests for CreateHttpReq() authentication fallbacks."""

    def setUp(self) -> None:
        self.PatchDict(os.environ)
        os.environ.pop("GAE_VERSION", None)
        self.get_sso_config_mock = self.PatchObject(
            gob_util,
            "GetSsoConfig",
            side_effect=gob_util.SsoNotSupportedError(
                "git-remote-sso failed",
                warning="Unable to get SSO config: CorpSSO login required",
            ),
            autospec=True,
        )
        self.get_cookies_mock = self.PatchObject(
            gob_util, "GetCookies", return_value={}, autospec=True
        )
        self.git_creds_mock = self.PatchObject(
            auth,
            "GitCreds",
            side_effect=auth.AccessTokenError("Unable to fetch credential."),
            autospec=True,
        )
        self.PatchObject(
            git, "GetGitRepoRevision", return_value="abc123", autospec=True
        )

    def test_given_sso_active_when_create_http_req_then_uses_corp_host(
        self,
    ) -> None:
        self.get_sso_config_mock.side_effect = None
        self.get_sso_config_mock.return_value = (
            {"sid": "sso-cookie"},
            {"Authorization": "Basic sso-token"},
            "localhost:999",
        )

        with self.assertNoLogs(level="WARNING"):
            request = gob_util.CreateHttpReq(
                "CHROMIUM-REVIEW.GOOGLESOURCE.COM",
                "changes/1234/detail",
            )

        self.assertEqual(
            request.full_url,
            "http://chromium-review.git.corp.google.com/a/changes/1234/detail",
        )
        self.assertEqual(request.get_header("Authorization"), "Basic sso-token")
        self.assertEqual(request.get_header("Cookie"), "sid=sso-cookie")
        self.git_creds_mock.assert_not_called()
        self.get_cookies_mock.assert_not_called()

    def test_given_sso_error_and_git_creds_when_create_http_req_then_quiet(
        self,
    ) -> None:
        self.get_cookies_mock.return_value = {"o": "stale-cookie"}
        self.git_creds_mock.side_effect = None
        self.git_creds_mock.return_value = "loas2-bearer-token"

        with self.assertNoLogs(level="WARNING"):
            request = gob_util.CreateHttpReq(
                "chromium-review.googlesource.com",
                "changes/1234/detail",
            )

        self.assertEqual(
            request.full_url,
            "https://chromium-review.googlesource.com/a/changes/1234/detail",
        )
        self.assertEqual(
            request.get_header("Authorization"),
            "Bearer loas2-bearer-token",
        )
        self.assertIsNone(request.get_header("Cookie"))
        self.get_cookies_mock.assert_not_called()

    def test_given_empty_sso_and_git_creds_when_create_http_req_then_bearer(
        self,
    ) -> None:
        self.get_sso_config_mock.side_effect = None
        self.get_sso_config_mock.return_value = ({}, {}, "localhost:999")
        self.git_creds_mock.side_effect = None
        self.git_creds_mock.return_value = "loas2-bearer-token"

        with self.assertNoLogs(level="WARNING"):
            request = gob_util.CreateHttpReq(
                "chromium-review.googlesource.com",
                "changes/1234/detail",
            )

        self.assertEqual(
            request.full_url,
            "https://chromium-review.googlesource.com/a/changes/1234/detail",
        )
        self.assertEqual(
            request.get_header("Authorization"),
            "Bearer loas2-bearer-token",
        )

    def test_given_sso_and_git_creds_fail_when_create_http_req_then_warns(
        self,
    ) -> None:
        with self.assertLogs(level="WARNING") as captured_logs:
            request = gob_util.CreateHttpReq(
                "chromium-review.googlesource.com",
                "changes/1234/detail",
            )

        self.assertIsNone(request.get_header("Authorization"))
        self.assertIn(
            "Unable to get SSO config: CorpSSO login required",
            "\n".join(captured_logs.output),
        )

    def test_given_sso_error_and_cookies_when_create_http_req_then_quiet(
        self,
    ) -> None:
        self.get_cookies_mock.return_value = {"o": "cookie-token"}

        with self.assertNoLogs(level="WARNING"):
            request = gob_util.CreateHttpReq(
                "chromium-review.googlesource.com",
                "changes/1234/detail",
            )

        self.assertEqual(request.get_header("Cookie"), "o=cookie-token")

    def test_given_missing_sso_when_create_http_req_then_no_warning(
        self,
    ) -> None:
        self.get_sso_config_mock.side_effect = gob_util.SsoNotSupportedError(
            "git-remote-sso not found.", warning=None
        )

        with self.assertNoLogs(level="WARNING"):
            request = gob_util.CreateHttpReq(
                "chromium-review.googlesource.com",
                "changes/1234/detail",
            )

        self.assertIsNone(request.get_header("Authorization"))

    def test_given_non_google_host_when_create_http_req_then_skips_auth(
        self,
    ) -> None:
        self.PatchDict(os.environ, {"GAE_VERSION": "test"})
        app_creds_mock = self.PatchObject(
            gob_util, "_GetAppCredentials", autospec=True
        )
        self.git_creds_mock.side_effect = None
        self.git_creds_mock.return_value = "loas2-bearer-token"

        for untrusted_host in (
            "review.coreboot.org",
            "googlesource.com",
            "chromium-review.googlesource.com:443",
            "chromium-review.googlesource.com.evil.com",
            "chromium-review.googlesource.com:443@evil.com",
            "evil.com@chromium-review.googlesource.com",
        ):
            with self.subTest(untrusted_host=untrusted_host):
                with self.assertNoLogs(level="WARNING"):
                    request = gob_util.CreateHttpReq(
                        untrusted_host, "changes/1234/detail"
                    )
                self.assertIsNone(request.get_header("Authorization"))

        app_creds_mock.assert_not_called()
        self.get_sso_config_mock.assert_not_called()
        self.git_creds_mock.assert_not_called()


@pytest.mark.network_test
class NetworkGobTest(cros_test_lib.TestCase):
    """Unittests that talk to real Gerrit."""

    def test200(self) -> None:
        """Test successful loading of change."""
        gob_util.FetchUrlJson(
            constants.EXTERNAL_GOB_HOST,
            "changes/227254/detail",
        )

    def test404(self) -> None:
        gob_util.FetchUrlJson(constants.EXTERNAL_GOB_HOST, "foo/bar/baz")

    def test404Exception(self) -> None:
        with self.assertRaises(gob_util.GOBError) as ex:
            gob_util.FetchUrlJson(
                constants.EXTERNAL_GOB_HOST,
                "foo/bar/baz",
                ignore_404=False,
            )
        self.assertEqual(ex.exception.http_status, 404)
