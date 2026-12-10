# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Tests for generate_firmware_configs.py."""

import pytest

from chromite.contrib import generate_firmware_configs


@pytest.mark.parametrize(
    "board,tot_build_id,ec_tot_build_id,model,version,expected_uri",
    [
        # Regression test for b/594867851: brya URIs must include the canonical
        # top-level board directory under firmware-image-archive.
        (
            "brya",
            None,
            None,
            "redrix",
            "14505.885.10",
            "gs://firmware-image-archive/brya/"
            "firmware-android-brya-14505.885.B/14505.885.10/"
            "redrix.14505.885.10.tar.bz2",
        ),
        (
            "brya",
            None,
            None,
            "redrix.EC",
            "14505.885.10",
            "gs://firmware-image-archive/brya/"
            "firmware-android-brya-14505.885.B/14505.885.10/"
            "redrix.EC.14505.885.10.tar.bz2",
        ),
        (
            "brya",
            "118396-8683328236611256305",
            "118396-8683328236611256305",
            "redrix",
            "14505.885.10",
            "gs://firmware-image-archive/brya/"
            "firmware-android-brya-14505.885.B/14505.885.10/"
            "redrix.14505.885.10.tar.bz2",
        ),
        (
            "nissa",
            None,
            None,
            "nivviks",
            "15217.100.0",
            "gs://firmware-image-archive/nissa/firmware-*.B/15217.100.0/"
            "nivviks.15217.100.0.tar.bz2",
        ),
        (
            "nissa",
            "",
            "",
            "nivviks",
            "15217.100.0",
            "gs://firmware-image-archive/nissa/firmware-*.B/15217.100.0/"
            "nivviks.15217.100.0.tar.bz2",
        ),
        (
            "rauru",
            "118396-8683328236611256305",
            None,
            "navi",
            "16660.0.0",
            "gs://chromeos-image-archive/firmware-android-postsubmit/"
            "R*-16660.0.0-118396-8683328236611256305/"
            "navi.16660.0.0.tar.bz2",
        ),
        (
            "rauru",
            None,
            "118396-8683328236611256305",
            "navi.EC",
            "16660.0.0",
            "gs://chromeos-image-archive/firmware-zephyr-postsubmit/"
            "R*-16660.0.0-118396-8683328236611256305/"
            "navi.EC.16660.0.0.tar.bz2",
        ),
    ],
)
def test_get_firmware_image_archive_uri(
    board: str,
    tot_build_id: str | None,
    ec_tot_build_id: str | None,
    model: str,
    version: str,
    expected_uri: str,
) -> None:
    """Verify get_firmware_image_archive_uri returns canonical GS URIs."""
    actual = generate_firmware_configs.get_firmware_image_archive_uri(
        board=board,
        tot_build_id=tot_build_id,
        ec_tot_build_id=ec_tot_build_id,
        model=model,
        version=version,
    )
    assert actual == expected_uri
