# Copyright 2015 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Functions for authenticating HTTP requests with OAuth2 tokens."""

from collections.abc import Sequence
import logging
import os
import subprocess

from chromite.lib import cipd
from chromite.lib import cros_build_lib


REFRESH_STATUS_CODES = [401]

# Retry times on get_access_token
RETRY_GET_ACCESS_TOKEN = 3

# OAuth2 scopes needed by luci-auth to authenticate Git-on-Borg / Gerrit HTTP
# requests, matching depot_tools' LuciContextAuthenticator.
_GERRIT_OAUTH_SCOPES = (
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/gerritcodereview",
)


class AccessTokenError(Exception):
    """Error accessing the token."""


def _GetCipdBinary(pkg_name, bin_name, instance_id):
    """Returns a local path to the given binary fetched from cipd."""
    path = cipd.InstallPackage(cipd.GetCIPDFromCache(), pkg_name, instance_id)

    return os.path.join(path, bin_name)


# crbug:871831 default to last sha1 version.
def GetLuciAuth(
    instance_id="git_revision:25cc6bb6f8d2417353f7fe9fbc9492d70ff381f1",
):
    """Returns a path to the luci-auth binary.

    This will download and install the luci-auth package if it is not already
    deployed.

    Args:
        instance_id: The instance-id of the package to install.

    Returns:
        the path to the luci-auth binary.
    """
    return _GetCipdBinary(
        "infra/tools/luci-auth/linux-amd64", "luci-auth", instance_id
    )


# crbug:871831 default to last sha1 version.
def GetLuciGitCreds(
    instance_id="git_revision:a589aeb19f0e17cb5f5cf9821ab1cce655ae85f8",
):
    """Returns a path to the git-credential-luci binary.

    This will download and install the git-credential-luci package if it is not
    already deployed.

    Args:
        instance_id: The instance-id of the package to install.

    Returns:
        the path to the git-credential-luci binary.
    """
    return _GetCipdBinary(
        "infra/tools/luci/git-credential-luci/linux-amd64",
        "git-credential-luci",
        instance_id,
    )


def Context(cmd: list[str], scopes: list[str] = None) -> list[str]:
    """Helper to wrap cmd with `luci-auth context --scopes=... -- [cmd]`."""
    wrapped = [GetLuciAuth(), "context"]

    # By default use basic userinfo.email scope only, the caller should provide
    # specific scopes as required.
    use_scopes = ["https://www.googleapis.com/auth/userinfo.email"]
    if scopes:
        use_scopes = scopes

    return wrapped + ["-scopes", " ".join(use_scopes), "--"] + cmd


def Login(service_account_json=None) -> None:
    """Logs a user into chrome-infra-auth using luci-auth.

    Runs 'luci-auth login' to get a OAuth2 refresh token.

    Args:
        service_account_json: A optional path to a service account.

    Raises:
        AccessTokenError if login command failed.
    """
    logging.info(
        "Logging into chrome-infra-auth with service_account %s",
        service_account_json,
    )

    cmd = [GetLuciAuth(), "login"]
    if service_account_json and os.path.isfile(service_account_json):
        cmd += ["-service-account-json=%s" % service_account_json]

    result = cros_build_lib.run(cmd, print_cmd=True, check=False)

    if result.returncode:
        raise AccessTokenError(
            "Failed at logging in to chrome-infra-auth: %s, may retry."
        )


def _GetLuciAuthToken(scopes: Sequence[str]) -> str | None:
    """Fetches an OAuth2 access token via luci-auth.

    Unlike git-credential-luci (which disables credential helpers), luci-auth
    supports LUCI_AUTH_CREDENTIAL_HELPER (such as sso-cred-helper backed by a
    7-day LOAS2 gcert).

    Args:
        scopes: OAuth2 scopes to request.

    Returns:
        The OAuth2 access token, or None if luci-auth fails or returns empty
        output.
    """
    try:
        command = [GetLuciAuth(), "token", "-scopes", " ".join(scopes)]
        result = cros_build_lib.run(
            command,
            print_cmd=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            encoding="utf-8",
            input=subprocess.DEVNULL,
        )
    except (cipd.Error, cros_build_lib.RunCommandError) as e:
        logging.debug("luci-auth token failed: %s", e)
        return None

    if result.returncode:
        logging.debug(
            "luci-auth token failed (rc=%s): %s",
            result.returncode,
            (result.stderr or "").strip(),
        )
        return None

    token = (result.stdout or "").strip()
    if not token:
        logging.debug("luci-auth token returned empty output.")
        return None

    return token


def GitCreds(
    service_account_json: str | os.PathLike[str] | None = None,
) -> str:
    """Gets a Git-on-Borg OAuth2 credential.

    When LUCI_AUTH_CREDENTIAL_HELPER is set (such as sso-cred-helper on Googler
    Cloudtops using 7-day LOAS2 gcert), prefers luci-auth because
    git-credential-luci disables credential helpers. Falls back to
    git-credential-luci when no credential helper is configured, a service
    account is specified, or luci-auth fails.

    Args:
        service_account_json: Optional path to a service account JSON file.

    Returns:
        The Git-on-Borg OAuth2 access token.

    Raises:
        AccessTokenError: If no credential could be fetched.
    """
    if not service_account_json and os.environ.get(
        "LUCI_AUTH_CREDENTIAL_HELPER"
    ):
        token = _GetLuciAuthToken(_GERRIT_OAUTH_SCOPES)
        if token:
            return token

    try:
        command = [GetLuciGitCreds(), "get"]
        if service_account_json and os.path.isfile(service_account_json):
            command += [f"-service-account-json={service_account_json}"]

        result = cros_build_lib.run(
            command,
            print_cmd=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            encoding="utf-8",
            input=subprocess.DEVNULL,
        )
    except (cipd.Error, cros_build_lib.RunCommandError) as e:
        logging.debug("git-credential-luci failed: %s", e)
        raise AccessTokenError("Unable to fetch git credential.") from e

    if result.returncode:
        logging.debug(
            "git-credential-luci failed (rc=%s): %s",
            result.returncode,
            (result.stderr or "").strip(),
        )
        raise AccessTokenError("Unable to fetch git credential.")

    for line in (result.stdout or "").splitlines():
        if line.startswith("password="):
            password = line.removeprefix("password=").strip()
            if password:
                return password

    raise AccessTokenError("Unable to fetch git credential.")
