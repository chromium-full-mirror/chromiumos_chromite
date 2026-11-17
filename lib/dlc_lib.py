# Copyright 2020 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Library to generate a DLC (Downloadable Content) artifact."""

import contextlib
import functools
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import stat
from typing import Any, Callable, Iterator, Optional
import zlib

from chromite.lib import build_target_lib
from chromite.lib import cros_build_lib
from chromite.lib import dlc_allowlist
from chromite.lib import gs
from chromite.lib import osutils
from chromite.lib import parallel
from chromite.lib import verity
from chromite.licensing import licenses_lib
from chromite.scripts import cros_set_lsb_release
from chromite.utils import pformat


# ChromiumOS Google Storage Buckets.
GS_LOCALMIRROR_BUCKET = "gs://chromeos-localmirror"
GS_LOCALMIRROR_PRIVATE_BUCKET = "gs://chromeos-localmirror-private"

# ChromiumOS Google Storage Bucket related paths.
GS_DLC_IMAGES_DIR = "dlc-images"

# ChromiumOS Google Storage Bucket related values.
GS_PUBLIC_READ_ACL = "public-read"

DLC_BUILD_DIR = "build/rootfs/dlc"
DLC_BUILD_DIR_SCALED = "build/rootfs/dlc-scaled"
DLC_BUILD_DIR_ARTIFACTS_META = "build/rootfs/dlc-meta"
DLC_FACTORY_INSTALL_DIR = "unencrypted/dlc-factory-images"
DLC_DEPLOY_DIR = "unencrypted/dlc-deployed-images/"
DLC_DIR = "dlc"
DLC_DIR_SCALED = "dlc-scaled"
DLC_GID = 20118
DLC_IMAGE = "dlc.img"
DLC_LOADPIN_FILE_HEADER = "# LOADPIN_TRUSTED_VERITY_ROOT_DIGESTS"
DLC_LOADPIN_TRUSTED_VERITY_DIGESTS = "_trusted_verity_digests"
DLC_METADATA_UTIL = "dlc_metadata_util"
DLC_META_DIR = "opt/google/dlc"
DLC_META_FILE_PREFIX = "_metadata_"
DLC_META_FILE_SIZE_LIMIT = 4096
DLC_META_JSON_BEGIN = b"{"
DLC_META_JSON_END = b"}"
DLC_META_POWERWASH_SAFE_FILE = "_powerwash_safe_"
DLC_PACKAGE = "package"
DLC_TMP_META_DIR = "meta"
DLC_UID = 20118
DLC_VERITY_TABLE = "table"
EBUILD_PARAMETERS = "ebuild_parameters.json"
IMAGELOADER_JSON = "imageloader.json"
LICENSE = "LICENSE"
LSB_RELEASE = "etc/lsb-release"
POWERWASH_SAFE_KEY = "powerwash-safe"
URI_PREFIX = "uri-prefix"

IMAGELOADER_IMAGE_SHA256_HASH_KEY = "image-sha256-hash"

DLC_ID_RE = r"[a-zA-Z0-9][a-zA-Z0-9-]*"

# This is a special pre-allocated-size option that allows dynamically resizing
# DLC slots after `cros flash` or `cros deploy`. This option should only be used
# during DLC development and it disables the DLC update.
MAGIC_DEV_SIZE = -1

# This is a special board that allows for out of band DLC build for builds that
# aren't associated with a specific board.
MAGIC_BOARD = "none"

# This file has major and minor version numbers that the update_engine client
# supports. These values are needed for generating a delta/full payload.
UPDATE_ENGINE_CONF = "etc/update_engine.conf"

_EXTRA_RESOURCES = (UPDATE_ENGINE_CONF,)
# The following boards don't have AppIds, but we allow DLCs to be generated for
# those boards for testing purposes.
_TEST_BOARDS_ALLOWLIST = (
    "amd64-generic",
    "amd64-generic-koosh",
    "arm64-generic",
    "arm-generic",
    "galaxy",
)

DLC_ID_KEY = "DLC_ID"
DLC_PACKAGE_KEY = "DLC_PACKAGE"
DLC_NAME_KEY = "DLC_NAME"
DLC_APPID_KEY = "DLC_RELEASE_APPID"

SQUASHFS_TYPE = "squashfs"
EXT2_TYPE = "ext2"
EXT4_TYPE = "ext4"
BLOB_TYPE = "blob"

_MAX_ID_NAME = 80

_IMAGE_SIZE_NEARING_RATIO = 1.05
_IMAGE_SIZE_GROWTH_RATIO = 1.2

# Compression options for squashfs-tool'ing.
ZSTD_COMP_NAME = "zstd"
ZSTD_COMP_LEVEL_OPT = "-Xcompression-level"

# Compression level for zstd
ZSTD_MAX_COMP_LEVEL = "22"

# Per-DLC resource bounds when parallel_emerge packs many DLCs concurrently.
_BUILDDIR_MKSQUASHFS_ARGS = ("-processors", "2", "-mem", "256M")
_BUILDDIR_UNSQUASHFS_ARGS = (
    "-processors",
    "2",
    "-data-queue",
    "64",
    "-frag-queue",
    "64",
)


@contextlib.contextmanager
def _WritableTempDir(prefix: str = "dlc_") -> Iterator[Path]:
    """TempDir that restores owner rwx on non-symlink dirs before teardown."""
    with osutils.TempDir(prefix=prefix) as temp_dir:
        temp_path = Path(temp_dir)
        try:
            yield temp_path
        finally:
            temp_path.chmod(temp_path.stat().st_mode | 0o700)
            for root, dirnames, _ in os.walk(temp_path):
                for dirname in dirnames:
                    subdir = Path(root, dirname)
                    st = subdir.lstat()
                    if stat.S_ISDIR(st.st_mode):
                        subdir.chmod(st.st_mode | 0o700)


# Predefined salts.
_SHORT_SALT = "1337D00D"


class Error(Exception):
    """Base class for dlc_lib errors."""


def CheckAndRaise(value: bool, err_msg: str) -> None:
    """Check and raises and exception with `err_msg` if `value` is False

    Raises:
        Error: on false `value`.
    """
    if not value:
        raise Error(err_msg)


def UniquePowerwashSafeDlcsInRootfs(rootfs: str) -> set[str]:
    """Generates the DLC IDs that are powerwash safe.

    Args:
        rootfs: Path to the platform rootfs.

    Returns:
        A set of DLC IDs that are powerwash safe.

    Raises:
        Error: if rootfs DLC meta paths are malformed.
    """
    unique_powerwash_safe_dlc_ids = set()

    rootfs_meta_path = os.path.join(rootfs, DLC_META_DIR)
    CheckAndRaise(
        os.path.exists(rootfs_meta_path),
        f"Missing metadata path: {rootfs_meta_path}",
    )

    metadata = DlcMetadata(metadata_path=rootfs_meta_path, sudo=False)
    for file_id in metadata.ListFiles():
        parsed = metadata.LoadDestMetadata(file_id)
        for dlc_id in parsed:
            ValidateDlcIdentifier(dlc_id)
            if parsed[dlc_id]["manifest"].get(POWERWASH_SAFE_KEY, False):
                unique_powerwash_safe_dlc_ids.add(dlc_id)

    return unique_powerwash_safe_dlc_ids


def CreatePowerwashSafeFileInRootfs(rootfs: str) -> None:
    """Creates the powerwash safe file in given rootfs.

    Args:
        rootfs: Path to the platform rootfs.

    Raises:
        Error: if rootfs DLC meta paths are malformed.
    """
    unique_powerwash_safe_dlc_ids = UniquePowerwashSafeDlcsInRootfs(rootfs)
    # Print list as powerwash-safe DLC list should not grow indefinitely.
    logging.info(
        "Creating powerwash safe metadata file containing %d DLCs: %s",
        len(unique_powerwash_safe_dlc_ids),
        unique_powerwash_safe_dlc_ids,
    )
    rootfs_meta_ps_file_path = os.path.join(
        rootfs, DLC_META_DIR, DLC_META_POWERWASH_SAFE_FILE
    )
    # Create even if empty.
    osutils.WriteFile(
        rootfs_meta_ps_file_path,
        "\n".join(unique_powerwash_safe_dlc_ids),
        makedirs=True,
        sudo=True,
    )


class DlcArtifacts:
    """Holds information about generated DLC artifacts.

    Attributes:
        image: The path to the DLC image.
        image_name: The DLC image name.
        image_hash: The hash of the DLC image.
        meta: The path to the DLC meta.
        uri_path: The URI path (dir) where artifacts should be uploaded.
    """

    def __init__(
        self,
        *,
        image: str,
        meta: str,
        uri_path: str = None,
    ) -> None:
        self.image = image
        self.image_name = os.path.basename(self.image)
        if self.image_name != DLC_IMAGE:
            err_msg = f"DLC image names should only be named {DLC_IMAGE}"
            logging.error(err_msg)
            raise Error(err_msg)
        if self.image:
            self.image_hash = HashFile(self.image)
        self.meta = meta
        self.uri_path = uri_path

    def StringJSON(self):
        """String format of this objects fields."""
        return pformat.json(self.__dict__)

    def Upload(self, dry_run: bool, private: bool) -> None:
        """Uploads based on fields.

        Args:
            dry_run: Dry run without actual uploading.
            private: No public read ACL.
        """
        gs_ctx = gs.GSContext(dry_run=dry_run)
        if self.uri_path:
            if self.image:
                if private:
                    gs_ctx.CopyInto(self.image, self.uri_path)
                else:
                    gs_ctx.CopyInto(
                        self.image, self.uri_path, acl=GS_PUBLIC_READ_ACL
                    )
            if self.meta:
                if private:
                    gs_ctx.CopyInto(self.meta, self.uri_path)
                else:
                    gs_ctx.CopyInto(
                        self.meta, self.uri_path, acl=GS_PUBLIC_READ_ACL
                    )


def HashFile(file_path: str) -> str:
    """Calculate the sha256 hash of a file.

    Args:
        file_path: Path to the file.

    Returns:
        The sha256 hash of the file.
    """
    sha256 = hashlib.sha256()
    with open(file_path, "rb") as f:
        for b in iter(lambda: f.read(2048), b""):
            sha256.update(b)
    return sha256.hexdigest()


def GetValueInJsonFile(json_path: str, key: str, default_value=None):
    """Reads file containing JSON and returns value or default_value for key.

    Args:
        json_path: File containing JSON.
        key: The desired key to lookup.
        default_value: The default value returned in case of missing key.
    """
    with open(json_path, "rb") as fd:
        return json.load(fd).get(key, default_value)


class EbuildParams:
    """Object to store and retrieve DLC ebuild parameters.

    Attributes:
        dlc_id: (str) DLC ID.
        dlc_package: (str) DLC package.
        fs_type: (str) file system type.
        pre_allocated_blocks: (int) number of blocks pre-allocated on device.
        version: (str) DLC version.
        name: (str) DLC name.
        description: (str) DLC description.
        preload: (bool) allow for preloading DLC.
        factory_install: (bool) allow factory installing the DLC.
        mount_file_required: (bool) allow for mount file generation for DLC.
        reserved: (bool) always reserve space for DLC on disk.
        critical_update: (bool) DLC always updates with the OS.
        fullnamerev: (str) The full package & version name.
        loadpin_verity_digest: (bool) DLC digest is part of LoadPin trusted
            dm-verity digest.
        scaled: (bool) DLC will be fed through scaling design.
        force_ota: (bool) DLC will force OTA installations.
        powerwash_safe: (bool) DLC will be powerwash safe.
        use_logical_volume: (bool) DLC will use logical volumes on LVM stateful
            partition migrated devices.
        user_tied: (bool) DLC will be tied to individual users.
        attributes: (dict) A set of DLC attributes
    """

    def __init__(
        self,
        dlc_id,
        dlc_package,
        fs_type,
        pre_allocated_blocks,
        version,
        name,
        description,
        preload,
        mount_file_required,
        fullnamerev,
        reserved=False,
        critical_update=False,
        factory_install=False,
        loadpin_verity_digest=False,
        scaled=False,
        force_ota=False,
        powerwash_safe=False,
        use_logical_volume=False,
        user_tied=False,
        attributes=None,
        *args,  # pylint: disable=unused-argument
        **kwargs,  # pylint: disable=unused-argument
    ) -> None:
        """Initializes the object.

        When adding a new variable in here, always set a default value. The
        reason is that this class is sometimes used to load a pre-existing
        ebuild params JSON file (through bin packages) and that file may not
        contain the new argument. So the build will fail.
        """
        self.dlc_id = dlc_id
        self.dlc_package = dlc_package
        self.fs_type = fs_type
        self.pre_allocated_blocks = pre_allocated_blocks
        self.version = version
        self.name = name
        self.description = description
        self.preload = preload
        self.factory_install = factory_install
        self.mount_file_required = mount_file_required
        self.fullnamerev = fullnamerev
        self.reserved = reserved
        self.critical_update = critical_update
        self.loadpin_verity_digest = loadpin_verity_digest
        self.scaled = scaled
        self.force_ota = force_ota
        self.powerwash_safe = powerwash_safe
        self.use_logical_volume = use_logical_volume
        self.user_tied = user_tied
        self.attributes = attributes if attributes else {}

    def GetUriPath(self, private: bool = False) -> str:
        """Retrieves the DLC image URI path based on field values

        Args:
            private: Use private mirror.
        """
        CheckAndRaise(self.dlc_id, "Missing DLC ID")
        CheckAndRaise(self.dlc_package, "Missing DLC package")
        CheckAndRaise(self.version, "Missing DLC version")
        return "/".join(
            (
                (
                    GS_LOCALMIRROR_PRIVATE_BUCKET
                    if private
                    else GS_LOCALMIRROR_BUCKET
                ),
                GS_DLC_IMAGES_DIR,
                self.dlc_id,
                self.dlc_package,
                self.version,
            )
        )

    def VerifyDlcParameters(self) -> None:
        """Verifies certain DLC parameters are valid and allowed.

        Raises:
            Error: if non-allowlisted in various DLC options.
        """
        if self.factory_install:
            if not dlc_allowlist.IsFactoryInstallAllowlisted(self.dlc_id):
                err_msg = (
                    f"DLC={self.dlc_id} is not allowed to be factory installed."
                )
                logging.error(err_msg)
                raise Error(err_msg)
        if self.powerwash_safe:
            if not dlc_allowlist.IsPowerwashSafeAllowlisted(self.dlc_id):
                err_msg = (
                    f"DLC={self.dlc_id} is not allowed to be powerwash safe."
                )
                logging.error(err_msg)
                raise Error(err_msg)

    def StoreDlcParameters(self, install_root_dir: str, sudo: bool) -> None:
        """Store DLC parameters defined in the ebuild.

        Store DLC parameters defined in the ebuild in a temporary file so they
        can be retrieved in the `cros build-image` phase.

        Args:
            install_root_dir: The path to the root installation directory.
            sudo: Use sudo to write the file.
        """
        ebuild_params_path = EbuildParams.GetParamsPath(
            install_root_dir,
            self.dlc_id,
            self.dlc_package,
            self.scaled,
        )
        osutils.WriteFile(
            ebuild_params_path,
            json.dumps(self.__dict__),
            makedirs=True,
            sudo=sudo,
        )

    @staticmethod
    def GetParamsPath(
        install_root_dir: str, dlc_id: str, dlc_package: str, scaled: bool
    ) -> str:
        """Get the path to the file storing the ebuild parameters.

        Args:
            install_root_dir: The path to the root installation directory.
            dlc_id: DLC ID.
            dlc_package: DLC package.
            scaled: Scaled DLC option.

        Returns:
            [str]: Path to |EBUILD_PARAMETERS|.
        """
        return os.path.join(
            install_root_dir,
            DLC_BUILD_DIR_SCALED if scaled else DLC_BUILD_DIR,
            dlc_id,
            dlc_package,
            EBUILD_PARAMETERS,
        )

    @classmethod
    def LoadEbuildParams(
        cls, sysroot: str, dlc_id: str, dlc_package: str, scaled: bool
    ) -> bool:
        """Read the stored ebuild parameters file and return a class instance.

        Args:
            dlc_id: DLC ID.
            dlc_package: DLC package.
            sysroot: The path to the build root directory.
            scaled: Scaled DLC option.

        Returns:
            True if |ebuild_params_path| exists, False otherwise.
        """
        path = cls.GetParamsPath(sysroot, dlc_id, dlc_package, scaled)
        if not os.path.exists(path):
            return None

        with open(path, "rb") as fp:
            return cls(**json.load(fp))

    def __str__(self) -> str:
        return str(self.__dict__)


# TODO(yuanpengni): Create a utility to use the metadata library from dlcservice
# so that the implementation of DLC metadata creation and on-device modification
# is in sync.
class DlcMetadata:
    """The class to create and read DLC metadata.

    The DLC metadata consists of metadata files. The metadata file contains
    compressed DLC metadata in json dict entries:
    <id>:{<package>:{"manifest":<manifest>,"table":<table>}},
    Multiple DLC metadata are grouped and compressed together as a file. The
    metadata files are named with the first of ascending DLC IDs it contains.
    """

    def __init__(
        self,
        metadata_path: str,
        max_file_size: int = DLC_META_FILE_SIZE_LIMIT,
        sudo: bool = False,
    ) -> None:
        """Object initializer.

        Args:
            metadata_path: The path to the metadata directory.
            max_file_size: The max size of each metadata file, align with
                           file system block size to get better efficiency.
            sudo: Write files as root.
        """
        self._metadata_path = metadata_path
        self._max_file_size = max_file_size
        self._sudo = sudo

        self._compressobj = zlib.compressobj(
            level=zlib.Z_BEST_COMPRESSION, wbits=-zlib.MAX_WBITS
        )
        # The buffer for creating compressed metadata files.
        self._compressed = bytearray()

        osutils.SafeMakedirs(path=metadata_path, sudo=sudo)

    def __enter__(self):
        """Enter the context and clear the existing metadata.

        Makes it ready for creating new metadata.
        """
        self.Clear()
        return self

    def __exit__(self, *args) -> None:
        """Exit the context"""

    def _CompressionSize(self, compressobj, metadata: bytes) -> int:
        """Estimate the compressed size of given metadata

        Compress and flush with a copy of compression object and get the size.

        Args:
            compressobj: The zlib compression object. This method will not
                         change the internal state of the object.
            metadata: The metadata for calculating the size after compression.

        Returns:
            The expected size after compress and full flush.
        """
        compressobj_copy = compressobj.copy()
        compress_size = len(compressobj_copy.compress(metadata))
        flushed_size = len(compressobj_copy.flush(zlib.Z_FULL_FLUSH))
        return compress_size + flushed_size

    def Clear(self) -> None:
        """Clear existing metadata files"""
        for f in self.ListFiles():
            osutils.SafeUnlink(
                os.path.join(self._metadata_path, f"{DLC_META_FILE_PREFIX}{f}"),
                self._sudo,
            )

    def Create(self, dlc_list: list) -> None:
        """Create DLC metadata from the source manifest and table files.

        Args:
            dlc_list: A list of tuples (dlc_id, build_dir)

        Raises:
            Error: if metadata is missing/compresses badly.
        """
        # The first of ascending DLC IDs added to current metadata file, it will
        # be used to name the metadata file.
        min_id = None
        for d_id, dlc_build_dir in sorted(dlc_list):
            metadata = self.LoadSrcMetadata(os.path.join(dlc_build_dir, d_id))
            if not metadata:
                raise Error(f"Unable to load metadata for DLC '{d_id}'.")

            metadata_str = json.dumps(metadata, separators=(",", ":"))
            metadata_enc = f'"{d_id}":{metadata_str},'.encode("utf-8")

            if (
                len(self._compressed)
                + self._CompressionSize(self._compressobj, metadata_enc)
                > self._max_file_size
            ):
                self.FlushCompressed(min_id)
                min_id = None

                if (
                    self._CompressionSize(self._compressobj, metadata_enc)
                    > self._max_file_size
                ):
                    raise Error(
                        f"Unable to add metadata for DLC '{d_id}' as it "
                        "exceeds the file size limit."
                    )

            self._compressed.extend(self._compressobj.compress(metadata_enc))
            if min_id is None:
                min_id = d_id

        self.FlushCompressed(min_id)
        logging.info("Created metadata for %d DLCs", len(dlc_list))

    def FlushCompressed(self, file_id: str) -> None:
        """Write the compressed metadata buffer to a file and reset the state.

        The metadata file name is the first of ascending DLC IDs added to the
        buffer.

        Args:
            file_id: The metadata file will be named `file_prefix``file_id`.
        """
        self._compressed.extend(self._compressobj.flush(zlib.Z_FULL_FLUSH))
        if file_id:
            assert len(self._compressed) > 0
            osutils.WriteFile(
                os.path.join(
                    self._metadata_path, f"{DLC_META_FILE_PREFIX}{file_id}"
                ),
                bytes(self._compressed),
                mode="wb",
                sudo=self._sudo,
            )
        self._compressed.clear()

    @staticmethod
    def LoadSrcMetadata(src_dir: str) -> dict:
        """Read manifest and table from the source directory and make metadata.

        Args:
            src_dir: The source dlc metadata directory.

        Returns:
            The metadata as a dict.
        """
        if not os.path.isdir(src_dir):
            return None

        for pkg in os.listdir(src_dir):
            for pkg_path in (
                os.path.join(src_dir, pkg, DLC_TMP_META_DIR),
                os.path.join(src_dir, pkg),
            ):
                if not os.path.isdir(pkg_path):
                    continue
                try:
                    with open(
                        os.path.join(pkg_path, IMAGELOADER_JSON),
                        encoding="utf-8",
                    ) as f:
                        manifest = json.load(f)
                    table = osutils.ReadFile(
                        os.path.join(pkg_path, DLC_VERITY_TABLE),
                        mode="rb",
                    ).strip()
                except Exception as e:
                    logging.error("Failed to read the source metadata: %s.", e)
                    continue

                if pkg != DLC_PACKAGE:
                    logging.warning(
                        "The package name should be '%s', but getting '%s' "
                        "from the source metadata directory %s",
                        DLC_PACKAGE,
                        pkg,
                        src_dir,
                    )
                return {
                    "manifest": manifest,
                    "table": table.decode("utf-8"),
                }

    def LoadDestMetadata(self, file_id: str) -> dict:
        """Load a metadata file from the destination directory and parse it.

        Args:
            file_id: The suffix name of the file to be loaded. It equals to
                     the first of ascending DLC IDs in the file.

        Returns:
            The metadata as a dict.

        Raises:
            Error: if parsed metadata is badly formatted.
        """
        # Read the file content and decompress.
        contents = osutils.ReadFile(
            os.path.join(
                self._metadata_path, f"{DLC_META_FILE_PREFIX}{file_id}"
            ),
            mode="rb",
        )
        decompressobj = zlib.decompressobj(wbits=-zlib.MAX_WBITS)
        decompressed = bytearray(decompressobj.decompress(contents))
        decompressed.extend(decompressobj.flush())

        # Parse json.
        parsed = json.loads(
            DLC_META_JSON_BEGIN + decompressed.rstrip(b",") + DLC_META_JSON_END
        )
        if not isinstance(parsed, dict):
            raise Error("The metadata file is corrupted.")

        return parsed

    def ListFiles(self) -> list:
        """List metadata files in the `self._metadata_path`.

        Returns:
            The metadata file list.
        """
        return [
            f[len(DLC_META_FILE_PREFIX) :]
            for f in os.listdir(self._metadata_path)
            if f.startswith(DLC_META_FILE_PREFIX) and f != DLC_META_FILE_PREFIX
        ]


class DlcGenerator:
    """Object to generate DLC artifacts."""

    # Block size for the DLC image.
    # We use 4K for various reasons:
    # 1. it's what imageloader (linux kernel) supports.
    # 2. it's what verity supports.
    _BLOCK_SIZE = 4096
    # Blocks in the initial sparse image.
    _BLOCKS = 500000
    # Version of manifest file.
    _MANIFEST_VERSION = 1

    # The DLC root path inside the DLC module.
    _DLC_ROOT_DIR = "root"

    def __init__(
        self,
        ebuild_params: EbuildParams,
        sysroot: str,
        board: str,
        src_dir: str = None,
        reproducible: bool = False,
        license_file: os.PathLike = None,
        builddir: Optional[Path] = None,
    ) -> None:
        """Object initializer.

        Args:
            sysroot: The path to the build root directory.
            ebuild_params: Ebuild variables.
            board: The target board we are building for.
            src_dir: Optional path to the DLC source root directory. When
                None, the default directory in |DLC_BUILD_DIR| is used.
            reproducible: Generates a completely reproducible squash image that
                produces identical bits each gen. (Only applicable to squashfs)
            license_file: Optional license file, but required for prebuilt DLCs.
            builddir: Optional Portage PORTAGE_BUILDDIR when packing inside
                the unprivileged ebuild sandbox during build-packages.
        """
        self.src_dir = src_dir
        self.sysroot = sysroot
        self.board = board
        self.ebuild_params = ebuild_params
        self.reproducible = reproducible
        self.license_file = license_file
        self.builddir = builddir
        # Portage stages installed files under ${PORTAGE_BUILDDIR}/image (${D}).
        self.install_root = builddir / "image" if builddir else None
        # Stage generated artifacts in a temp dir so build-image avoids per-file
        # sudo writes and build-packages keeps ${D} untouched if packing fails.
        self.temp_root = osutils.TempDir(
            prefix="dlc", sudo_rm=not self.install_root
        )

        build_dir = (
            DLC_BUILD_DIR_SCALED if ebuild_params.scaled else DLC_BUILD_DIR
        )
        # If the client is not overriding the src_dir, use the default one.
        if not self.src_dir:
            self.src_dir = os.path.join(
                self.install_root or self.sysroot,
                build_dir,
                self.ebuild_params.dlc_id,
                self.ebuild_params.dlc_package,
                self._DLC_ROOT_DIR,
            )

        self.image_dir = os.path.join(
            self.temp_root.tempdir,
            build_dir,
            self.ebuild_params.dlc_id,
            self.ebuild_params.dlc_package,
        )

        self.meta_dir = os.path.join(self.image_dir, DLC_TMP_META_DIR)
        osutils.SafeMakedirs(self.meta_dir)

        # Create path for all final artifacts.
        self.dest_image = os.path.join(self.image_dir, DLC_IMAGE)
        self.dest_table = os.path.join(self.meta_dir, "table")
        self.dest_imageloader_json = os.path.join(
            self.meta_dir, IMAGELOADER_JSON
        )

        # Log out the member variable values initially set.
        logging.debug(
            "Initial internal values of DlcGenerator: %s",
            repr({k: str(i) for k, i in self.__dict__.items()}),
        )

    def CopyTempContentsToBuildDir(self) -> None:
        """Copy the temp files to the build directory."""
        src = str(self.temp_root.tempdir).rstrip("/") + "/."
        dst = self.install_root or self.sysroot
        logging.debug(
            "Copy files from temporary directory (%s) to build directory (%s).",
            src,
            dst,
        )
        if self.install_root:
            # Copy only the generated artifacts into <id>/<pkg>/ so we never
            # copystat TempDir's 0o700 mode onto ${D} (install_root).
            rel_image_dir = os.path.relpath(
                self.image_dir, self.temp_root.tempdir
            )
            dst_pkg_dir = self.install_root / rel_image_dir
            dst_pkg_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self.dest_image, dst_pkg_dir / DLC_IMAGE)
            shutil.copytree(
                self.meta_dir,
                dst_pkg_dir / DLC_TMP_META_DIR,
                dirs_exist_ok=True,
            )
        else:
            cros_build_lib.sudo_run(["cp", "-dR", src, dst])

    def CopyArtifactsToOutput(self, image: os.PathLike, output: str) -> None:
        """Copy the artifacts to the output directory."""
        files = (image, self.meta_dir)
        logging.debug("Copying %s to %s", files, output)
        cros_build_lib.sudo_run(["cp", "-r", *files, output])

    def SquashOwnerships(self, path: str) -> None:
        """Squash the ownerships & permissions for files.

        Args:
            path: The path that contains all files to be processed.
        """
        cros_build_lib.sudo_run(["chown", "-R", "0:0", path])
        cros_build_lib.sudo_run(
            [
                "find",
                path,
                "-exec",
                "touch",
                "-h",
                "-t",
                "197001010000.00",
                "{}",
                "+",
            ]
        )

    def CreateExtImage(self, ext_type: str) -> None:
        """Create an ext image.

        Args:
            ext_type: The ext[N] type.
        """
        if ext_type not in (EXT2_TYPE, EXT4_TYPE):
            raise Error("Unsupported ext type given: %s" % ext_type)

        with osutils.TempDir(prefix="dlc_") as temp_dir:
            mount_point = os.path.join(temp_dir, "mount_point")
            preallocated_bytes = (
                self.ebuild_params.pre_allocated_blocks * self._BLOCK_SIZE
            )
            # Create a raw image file.
            osutils.AllocateFile(
                self.dest_image, preallocated_bytes, makedirs=True
            )
            if ext_type == EXT2_TYPE:
                cros_build_lib.run(
                    [
                        "/sbin/mkfs.ext2",
                        "-b",
                        str(self._BLOCK_SIZE),
                        self.dest_image,
                    ],
                    capture_output=True,
                )
            elif ext_type == EXT4_TYPE:
                cros_build_lib.run(
                    [
                        "/sbin/mkfs.ext4",
                        "-b",
                        str(self._BLOCK_SIZE),
                        "-O",
                        "^has_journal",
                        self.dest_image,
                    ],
                    capture_output=True,
                )
            osutils.SafeMakedirs(mount_point)
            with osutils.MountDirContext(
                self.dest_image,
                mount_point,
                fs_type=ext_type,
                mount_opts=("loop", "rw"),
            ):
                self.SetupDlcImageFiles(mount_point, sudo=True)

            # Shrink to minimum size.
            cros_build_lib.run(
                ["/sbin/e2fsck", "-y", "-f", self.dest_image],
                capture_output=True,
            )
            cros_build_lib.run(
                ["/sbin/resize2fs", "-M", self.dest_image], capture_output=True
            )

    def CreateSquashfsImage(self) -> None:
        """Create a squashfs image."""
        with _WritableTempDir(prefix="dlc_") as temp_dir:
            squashfs_root = os.path.join(temp_dir, "squashfs-root")
            self.SetupDlcImageFiles(squashfs_root)

            mksquashfs = [
                "mksquashfs",
                squashfs_root,
                self.dest_image,
                "-4k-align",
                "-noappend",
                # Replaces SquashOwnerships's chown 0:0 without sudo.
                "-all-root",
                "-comp",
                ZSTD_COMP_NAME,
                ZSTD_COMP_LEVEL_OPT,
                ZSTD_MAX_COMP_LEVEL,
            ]
            # Bound per-package threads/RAM under parallel_emerge.
            if self.builddir:
                mksquashfs.extend(_BUILDDIR_MKSQUASHFS_ARGS)
            # SquashOwnerships always zeroed file mtimes (-all-time 0); only
            # the superblock timestamp (-mkfs-time 0) depends on reproducible.
            if self.reproducible:
                mksquashfs.extend(["-mkfs-time", "0"])
            mksquashfs.extend(["-all-time", "0"])

            ret = cros_build_lib.run(
                mksquashfs,
                capture_output=True,
                # Portage exports SOURCE_DATE_EPOCH during build-packages,
                # which mksquashfs rejects alongside -mkfs-time / -all-time.
                clear_env=["SOURCE_DATE_EPOCH"],
            )
            logging.debug(ret.stdout)

            # Verity cannot create hashes for device images which are less than
            # two pages in size. So fix this squashfs image if it's too small.
            # Check out b/187725419 for details.
            if os.path.getsize(self.dest_image) < self._BLOCK_SIZE * 2:
                logging.warning(
                    "Increasing DLC image size to at least two pages."
                )
                os.truncate(self.dest_image, self._BLOCK_SIZE * 2)

            # Verify that the generated squashfs is valid and compressed
            # correctly without any corruption.
            # Refer to b/303628900 for details.
            squashfs_out = os.path.join(temp_dir, "squashfs-out")
            ret = cros_build_lib.run(
                [
                    "unsquashfs",
                    "-d",
                    squashfs_out,
                    *(_BUILDDIR_UNSQUASHFS_ARGS if self.builddir else ()),
                    self.dest_image,
                ],
                capture_output=True,
            )
            logging.debug(ret.stdout)

    def SetupDlcImageFiles(self, dlc_dir: str, sudo: bool = False) -> None:
        """Prepares the directory dlc_dir with all the files a DLC needs.

        Args:
            dlc_dir: The path to where to setup files inside the DLC.
            sudo: Run through sudo.
        """
        dlc_root_dir = os.path.join(dlc_dir, self._DLC_ROOT_DIR)
        osutils.SafeMakedirs(dlc_root_dir, sudo=sudo)
        if sudo:
            cros_build_lib.sudo_run(
                [
                    "cp",
                    "-dR",
                    str(self.src_dir).rstrip("/") + "/.",
                    dlc_root_dir,
                ],
                debug_level=logging.DEBUG,
                stderr=True,
            )
        else:
            osutils.CopyDirContents(self.src_dir, dlc_root_dir, symlinks=True)
        self.PrepareLsbRelease(dlc_dir, sudo=sudo)
        self.AddLicensingFile(dlc_dir, sudo=sudo)
        self.CollectExtraResources(dlc_dir, sudo=sudo)
        # Only ext2/ext4 loop mounts (sudo=True) need SquashOwnerships;
        # squashfs normalizes ownership and mtimes via mksquashfs flags.
        if sudo:
            self.SquashOwnerships(dlc_dir)

    def PrepareLsbRelease(self, dlc_dir: str, sudo: bool = False) -> None:
        """Prepare the file /etc/lsb-release in the DLC module.

        This file is used dropping some identification parameters for the DLC.

        Args:
            dlc_dir: The path to the mounted point during image creation.
            sudo: Use sudo to write the file.

        Raises:
            Error: if key from lsb-release is missing.
        """
        if self.board == MAGIC_BOARD:
            logging.info("Skipping lsb prep since magic board.")
            return

        app_id = None
        platform_lsb_rel_path = os.path.join(self.sysroot, LSB_RELEASE)
        if os.path.isfile(platform_lsb_rel_path):
            # Reading the platform APPID and creating the DLC APPID.
            platform_lsb_release = osutils.ReadFile(platform_lsb_rel_path)
            for line in platform_lsb_release.split("\n"):
                if line.startswith(cros_set_lsb_release.LSB_KEY_APPID_RELEASE):
                    app_id = line.split("=")[1]

        if app_id is None and self.board not in _TEST_BOARDS_ALLOWLIST:
            raise Error(
                "%s does not have a valid key %s"
                % (
                    platform_lsb_rel_path,
                    cros_set_lsb_release.LSB_KEY_APPID_RELEASE,
                )
            )

        fields = (
            (DLC_ID_KEY, self.ebuild_params.dlc_id),
            (DLC_PACKAGE_KEY, self.ebuild_params.dlc_package),
            (DLC_NAME_KEY, self.ebuild_params.name),
            # The DLC appid is generated by concatenating the platform appid
            # with the DLC ID using an underscore. This pattern should never be
            # changed once set otherwise it can break a lot of things!
            (
                DLC_APPID_KEY,
                "%s_%s" % (app_id if app_id else "", self.ebuild_params.dlc_id),
            ),
        )

        lsb_release = os.path.join(dlc_dir, LSB_RELEASE)
        osutils.SafeMakedirs(os.path.dirname(lsb_release), sudo=sudo)
        content = "".join("%s=%s\n" % (k, v) for k, v in fields)
        osutils.WriteFile(lsb_release, content, sudo=sudo)

    def AddLicensingFile(self, dlc_dir: str, sudo: bool = False) -> None:
        """Add the licensing file for this DLC.

        Args:
            dlc_dir: The path to the mounted point during image creation.
            sudo: Run through sudo.

        Raises:
            Error: if license file is missing.
        """
        license_path = os.path.join(dlc_dir, LICENSE)
        # Out-of-band prebuilt DLCs supply license_file directly; builddir
        # builds also use MAGIC_BOARD, so fall through to license.json.
        if self.board == MAGIC_BOARD and not self.builddir:
            if not self.license_file or not os.path.exists(self.license_file):
                raise Error("License file missing")
            if sudo:
                cros_build_lib.sudo_run(
                    [
                        "cp",
                        self.license_file,
                        license_path,
                    ],
                    debug_level=logging.DEBUG,
                    stderr=True,
                )
            else:
                shutil.copyfile(self.license_file, license_path)
            return

        if not self.ebuild_params.fullnamerev:
            return

        if self.builddir:
            # During build-packages, the package is not installed under
            # var/db/pkg yet; load the dump from gen-package-licenses.sh.
            licensing = licenses_lib.Licensing(self.sysroot, [], False)
            licensing.LoadPackageDump(
                self.ebuild_params.fullnamerev,
                self.builddir / "build-info" / "license.json",
            )
        else:
            sysroot = build_target_lib.get_default_sysroot_path(self.board)
            licensing = licenses_lib.Licensing(
                sysroot, [self.ebuild_params.fullnamerev], True
            )
            licensing.LoadPackageInfo()
            licensing.ProcessPackageLicenses()
        licenses = licensing.GenerateLicenseText()
        # The first (and only) item contains the values for |self.fullnamerev|.
        if licenses:
            _, license_txt = next(iter(licenses.items()))
            osutils.WriteFile(license_path, license_txt, sudo=sudo)
        else:
            logging.info(
                "LICENSE text is empty. Skipping LICENSE file creation."
            )

    def CollectExtraResources(self, dlc_dir: str, sudo: bool = False) -> None:
        """Collect the extra resources needed by the DLC module.

        Look at the documentation around _EXTRA_RESOURCES.

        Args:
            dlc_dir: The path to the mounted point during image creation.
            sudo: Run through sudo.
        """
        if self.board == MAGIC_BOARD:
            logging.info("Skipping extra collection since magic board.")
            return

        for r in _EXTRA_RESOURCES:
            source_path = os.path.join(self.sysroot, r)
            target_path = os.path.join(dlc_dir, r)
            osutils.SafeMakedirs(os.path.dirname(target_path), sudo=sudo)
            if sudo:
                cros_build_lib.sudo_run(
                    [
                        "cp",
                        source_path,
                        target_path,
                    ],
                    debug_level=logging.DEBUG,
                    stderr=True,
                )
            else:
                shutil.copyfile(source_path, target_path)

    def CreateImage(self) -> None:
        """Create the image and copy the DLC files to it."""
        logging.debug("Creating the DLC image.")
        if self.ebuild_params.fs_type == EXT2_TYPE:
            self.CreateExtImage(EXT2_TYPE)
        elif self.ebuild_params.fs_type == EXT4_TYPE:
            self.CreateExtImage(EXT4_TYPE)
        elif self.ebuild_params.fs_type == SQUASHFS_TYPE:
            self.CreateSquashfsImage()
        else:
            raise ValueError(
                "Wrong fs type: %s used:" % self.ebuild_params.fs_type
            )

    def VerifyImageSize(self, image: os.PathLike) -> None:
        """Verify the image can fit to the reserved file."""
        if self.ebuild_params.pre_allocated_blocks == MAGIC_DEV_SIZE:
            logging.warning(
                "The DLC image size will not be verified since it is set to "
                "be still under development."
            )
            return

        logging.debug("Verifying the DLC image size.")
        image_bytes = os.path.getsize(image)
        preallocated_bytes = (
            self.ebuild_params.pre_allocated_blocks * self._BLOCK_SIZE
        )
        # Verifies the actual size of the DLC image is NOT larger than the
        # preallocated space.
        if preallocated_bytes < image_bytes:
            raise ValueError(
                "The DLC_PREALLOC_BLOCKS (%s) value set in DLC ebuild resulted "
                "in a max size of DLC_PREALLOC_BLOCKS * 4K (%s) bytes the DLC "
                "image is allowed to occupy. The value is smaller than the "
                "actual image size (%s) required. Increase DLC_PREALLOC_BLOCKS "
                "in your ebuild to at least %d."
                % (
                    self.ebuild_params.pre_allocated_blocks,
                    preallocated_bytes,
                    image_bytes,
                    self.GetOptimalImageBlockSize(image_bytes),
                )
            )

        image_size_ratio = preallocated_bytes / image_bytes

        # Warn if the DLC image size is nearing the preallocated size.
        if image_size_ratio <= _IMAGE_SIZE_NEARING_RATIO:
            logging.warning(
                "The %s DLC image size (%s) is nearing the preallocated size "
                "(%s).",
                self.ebuild_params.dlc_id,
                image_bytes,
                preallocated_bytes,
            )

        # Warn if the DLC preallocated size is too much.
        if image_size_ratio >= _IMAGE_SIZE_GROWTH_RATIO:
            logging.warning(
                "The %s DLC image size (%s) is significantly less than the "
                "preallocated size (%s). Reduce the DLC_PREALLOC_BLOCKS in "
                "your ebuild",
                self.ebuild_params.dlc_id,
                image_bytes,
                preallocated_bytes,
            )

    def GetOptimalImageBlockSize(self, image_bytes):
        """Given the image bytes, get the least amount of blocks required."""
        return int(math.ceil(image_bytes / self._BLOCK_SIZE))

    def GetImageloaderJsonContent(
        self, image_hash: str, table_hash: str, blocks: int
    ) -> str:
        """Return the content of imageloader.json file.

        Args:
            image_hash: The sha256 hash of the DLC image.
            table_hash: The sha256 hash of the DLC table file.
            blocks: The number of blocks in the DLC image.

        Returns:
            The content of imageloader.json file.
        """
        return {
            "fs-type": self.ebuild_params.fs_type,
            "id": self.ebuild_params.dlc_id,
            "package": self.ebuild_params.dlc_package,
            "image-sha256-hash": image_hash,
            "image-type": "dlc",
            "is-removable": True,
            "manifest-version": self._MANIFEST_VERSION,
            "name": self.ebuild_params.name,
            "description": self.ebuild_params.description,
            "pre-allocated-size": str(
                MAGIC_DEV_SIZE
                if self.ebuild_params.pre_allocated_blocks == MAGIC_DEV_SIZE
                else self.ebuild_params.pre_allocated_blocks * self._BLOCK_SIZE
            ),
            "size": str(blocks * self._BLOCK_SIZE),
            "table-sha256-hash": table_hash,
            "version": self.ebuild_params.version,
            "preload-allowed": self.ebuild_params.preload,
            "factory-install": self.ebuild_params.factory_install,
            "mount-file-required": self.ebuild_params.mount_file_required,
            "reserved": self.ebuild_params.reserved,
            "critical-update": self.ebuild_params.critical_update,
            "loadpin-verity-digest": self.ebuild_params.loadpin_verity_digest,
            "scaled": self.ebuild_params.scaled,
            "force-ota": self.ebuild_params.force_ota,
            # All scaled enabled DLCs will by default use logical volume, even
            # when usage of logical volumes are force disabled.
            # Legacy DLCs are allowed to use logical volumes as well.
            "use-logical-volume": (
                self.ebuild_params.scaled
                or self.ebuild_params.use_logical_volume
            ),
            "powerwash-safe": self.ebuild_params.powerwash_safe,
            "user-tied": self.ebuild_params.user_tied,
            "attributes": self.ebuild_params.attributes,
        }

    def GenerateVerity(self, salt: Optional[str] = None) -> None:
        """Generate verity parameters and hashes for the image.

        Args:
            salt: An optional hex string to salt verity gen. Please refer
                to details of verity userspace tool to determine max length.
        """
        logging.debug("Generating DLC image verity.")
        with osutils.TempDir(prefix="dlc_") as temp_dir:
            hash_tree = os.path.join(temp_dir, "hash_tree")
            # Get blocks in the image.
            blocks = math.ceil(
                os.path.getsize(self.dest_image) / self._BLOCK_SIZE
            )
            result = cros_build_lib.run(
                [
                    "verity",
                    "--mode=create",
                    "--alg=sha256",
                    f"--payload={self.dest_image}",
                    f"--payload_blocks={blocks}",
                    f"--hashtree={hash_tree}",
                    f"--salt={salt if salt else 'random'}",
                ],
                capture_output=True,
            )
            table = result.stdout

            # Append the merkle tree to the image.
            osutils.WriteFile(
                self.dest_image,
                osutils.ReadFile(hash_tree, mode="rb"),
                mode="a+b",
            )

            # Write verity parameter to table file.
            osutils.WriteFile(self.dest_table, table, mode="wb")

            # Create imageloader.json file.
            self.GenerateImageloaderJson(self.dest_image, self.dest_table)

    def GenerateImageloaderJson(
        self, image: os.PathLike, table: os.PathLike
    ) -> None:
        # Compute image hash.
        image_hash = HashFile(image)
        table_hash = HashFile(table)
        # Write image hash to imageloader.json file.
        blocks = math.ceil(os.path.getsize(image) / self._BLOCK_SIZE)
        imageloader_json_content = self.GetImageloaderJsonContent(
            image_hash, table_hash, int(blocks)
        )
        pformat.json(imageloader_json_content, fp=self.dest_imageloader_json)

    def GenerateDLC(self) -> None:
        """Generate a DLC artifact."""
        # Create directories.
        osutils.SafeMakedirs(self.image_dir)
        osutils.SafeMakedirs(self.meta_dir)

        # Create the image into |self.temp_root| and copy the DLC files to it.
        self.CreateImage()
        # Generate hash tree and other metadata and save them under
        # |self.temp_root|.
        self.GenerateVerity(_SHORT_SALT if self.reproducible else None)
        # Verify the image created is within pre-allocated size.
        self.VerifyImageSize(self.dest_image)
        # Copy the files from |self.temp_root| into the build directory.
        self.CopyTempContentsToBuildDir()

        # Now that the image was successfully generated, delete
        # |ebuild_params_path| to indicate that the image in the build directory
        # is in sync with the files installed during the build_package phase
        # (and so build-image skips repacking DLCs packed in build-packages).
        ebuild_params_path = EbuildParams.GetParamsPath(
            str(self.install_root) if self.install_root else self.sysroot,
            self.ebuild_params.dlc_id,
            self.ebuild_params.dlc_package,
            self.ebuild_params.scaled,
        )
        osutils.SafeUnlink(ebuild_params_path, sudo=not self.install_root)

    def ExternalGenerateDLC(self, output: str) -> DlcArtifacts:
        """Generate the DLC artifacts from external / non-SDK builds

        Args:
            output: Path in which generated contents are emitted.

        Returns:
            The `DlcArtifacts` class.
        """
        self.CreateImage()
        self.GenerateVerity(_SHORT_SALT if self.reproducible else None)
        self.VerifyImageSize(self.dest_image)
        self.CopyArtifactsToOutput(self.dest_image, output)
        return DlcArtifacts(
            image=os.path.join(output, DLC_IMAGE),
            meta=os.path.join(output, DLC_TMP_META_DIR),
        )

    def ExternalGenerateBlobDLC(self, output: str) -> DlcArtifacts:
        # Copy the prebuilt blob as the DLC image directly.
        src_image = os.path.join(self.src_dir, DLC_IMAGE)
        self.VerifyImageSize(src_image)
        # Create an empty table since there is no verity.
        osutils.WriteFile(self.dest_table, b"", mode="wb")
        self.GenerateImageloaderJson(src_image, self.dest_table)
        self.CopyArtifactsToOutput(src_image, output)
        return DlcArtifacts(
            image=os.path.join(output, DLC_IMAGE),
            meta=os.path.join(output, DLC_TMP_META_DIR),
        )


def IsFieldAllowed(dlc_id: str, dlc_build_dir: str, field: str):
    """Checks if a field is allowed.

    Args:
        dlc_id: TheDLC ID.
        dlc_build_dir: The root path where DLC build files reside.
        field: The field name in the metadata json.
    """
    dlc_id_dir = os.path.join(dlc_build_dir, dlc_id)
    if not os.path.exists(dlc_id_dir):
        return False

    for package in os.listdir(dlc_id_dir):
        for image_loader_json in (
            os.path.join(
                dlc_id_dir, package, DLC_TMP_META_DIR, IMAGELOADER_JSON
            ),
            os.path.join(dlc_id_dir, package, IMAGELOADER_JSON),
        ):
            if not os.path.exists(image_loader_json):
                continue
            if not GetValueInJsonFile(
                json_path=image_loader_json, key=field, default_value=False
            ):
                continue
            return True

    return False


def IsDlcPreloadingAllowed(dlc_id: str, dlc_build_dir: str):
    """Validates that DLC is built with DLC_PRELOAD=true.

    Args:
        dlc_id: The DLC ID.
        dlc_build_dir: The root path where DLC build files reside.
    """
    return IsFieldAllowed(dlc_id, dlc_build_dir, "preload-allowed")


def IsFactoryInstallAllowed(dlc_id: str, dlc_build_dir: str) -> bool:
    """Validates that DLC is built with DLC_FACTORY_INSTALL=true.

    Args:
        dlc_id: The DLC ID.
        dlc_build_dir: The root path where DLC build files reside.

    Returns:
        Whether the factory installation for the DLC is allowed.

    Raises:
        Error: if factory install is not allowed.
    """
    if not IsFieldAllowed(dlc_id, dlc_build_dir, "factory-install"):
        return False

    if not dlc_allowlist.IsFactoryInstallAllowlisted(dlc_id):
        err_msg = f"DLC={dlc_id} is not allowed to be factory installed."
        logging.error(err_msg)
        raise Error(err_msg)

    return True


def IsPowerwashSafeAllowed(dlc_id: str, dlc_build_dir: str) -> bool:
    """Validates that DLC is built with DLC_POWERWASH_SAFE=true.

    Args:
        dlc_id: The DLC ID.
        dlc_build_dir: The root path where DLC build files reside.

    Returns:
        Whether powerwash safety for the DLC is allowed.

    Raises:
        Error: if powerwash safety is not allowed.
    """
    if not IsFieldAllowed(dlc_id, dlc_build_dir, "powerwash-safe"):
        return False

    if not dlc_allowlist.IsPowerwashSafeAllowlisted(dlc_id):
        err_msg = f"DLC={dlc_id} is not allowed to be powerwash safe."
        logging.error(err_msg)
        raise Error(err_msg)

    return True


def IsLoadPinVerityDigestAllowed(dlc_id: str, dlc_build_dir: str) -> bool:
    """Checks that DLC is built with DLC_LOADPIN_VERITY_DIGEST set to true.

    Args:
        dlc_id: The DLC ID.
        dlc_build_dir: The root path where DLC build files reside.

    Returns:
        Boolean based on field being true or false.
    """
    return IsFieldAllowed(dlc_id, dlc_build_dir, "loadpin-verity-digest")


def InstallDlcImages(
    sysroot: str,
    board: str,
    dlc_id: str = None,
    install_root_dir: str = None,
    preload: bool = False,
    factory_install: bool = False,
    rootfs: str = None,
    stateful: str = None,
    src_dir: str = None,
    reproducible: bool = False,
) -> None:
    """Copies all DLC image files into the images directory.

    Copies the DLC image files in the given build directory into the given DLC
    image directory. If the DLC build directory does not exist, or there is no
    DLC for that board, this function does nothing.

    Args:
        sysroot: Path to directory containing DLC images, e.g /build/<board>.
        board: The target board we are building for.
        dlc_id: The DLC ID. If None, all the DLCs will be installed.
        install_root_dir: Path to DLC output directory, e.g.
            src/build/images/<board>/<version>. If None, the image will be
            generated but will not be copied to a destination.
        preload: When true, only copies DLC(s) if built with DLC_PRELOAD=true.
        factory_install: When true, copies DLC(s) built with
            DLC_FACTORY_INSTALL=true.
        rootfs: Path to the platform rootfs.
        stateful: Path to the platform stateful.
        src_dir: Path to the DLC source root directory.
        reproducible: Generate reproducible DLC images.

    Raises:
        Error: in case anything goes wrong, check error message.
    """
    # Handle the artifacts meta DLC(s).
    build_dir = os.path.join(sysroot, DLC_BUILD_DIR)
    build_dir_scaled = os.path.join(sysroot, DLC_BUILD_DIR_SCALED)
    build_dir_artifacts_meta = os.path.join(
        sysroot, DLC_BUILD_DIR_ARTIFACTS_META
    )

    build_dir_exists = os.path.exists(build_dir)
    build_dir_scaled_exists = os.path.exists(build_dir_scaled)
    build_dir_artifacts_meta_exists = os.path.exists(build_dir_artifacts_meta)
    if (
        not build_dir_exists
        and not build_dir_scaled_exists
        and not build_dir_artifacts_meta_exists
    ):
        logging.debug(
            "DLC build directories (%s) (%s) (%s) do not exist, ignoring.",
            build_dir,
            build_dir_scaled,
            build_dir_artifacts_meta,
        )
        return

    # Check to make sure that each DLC ID is unique from various install paths.
    # In case it is not enforced during DLC ebuild installations.
    legacy_dlc_ids = os.listdir(build_dir) if build_dir_exists else []
    scaled_dlc_ids = (
        os.listdir(build_dir_scaled) if build_dir_scaled_exists else []
    )
    artifacts_meta_dlc_ids = (
        os.listdir(build_dir_artifacts_meta)
        if build_dir_artifacts_meta_exists
        else []
    )

    unique_dlc_set = set()
    dupe_dlc_set = set(
        x
        for x in legacy_dlc_ids + scaled_dlc_ids + artifacts_meta_dlc_ids
        if x in unique_dlc_set or unique_dlc_set.add(x)
    )

    if dupe_dlc_set:
        err_msg = f"There are duplicate DLC IDs: {dupe_dlc_set}"
        # TODO: Convert this to an error.
        logging.warning(err_msg)

    BuildDlcs(
        board=board,
        build_dir=build_dir,
        build_dir_scaled=build_dir_scaled,
        build_dir_artifacts_meta=build_dir_artifacts_meta,
        dlc_id=dlc_id,
        install_root_dir=install_root_dir,
        rootfs=rootfs,
        src_dir=src_dir,
        stateful=stateful,
        sysroot=sysroot,
        factory_install=factory_install,
        preload=preload,
        reproducible=reproducible,
    )

    # This read from rootfs directly, which should now hold all the installed
    # metadata. For cleanup, redirect metadata installations into a secondary
    # temporary rootfs path.
    if rootfs and not dlc_id:
        CreatePowerwashSafeFileInRootfs(rootfs)

    # Skip creating compressed metadata when installing a single DLC (e.g. for
    # `cros deploy`).
    if rootfs and not dlc_id:
        logging.info("Creating compressed DLC metadata.")
        dlc_all = []

        artifacts_meta_dir = os.path.join(sysroot, DLC_BUILD_DIR_ARTIFACTS_META)
        if os.path.exists(artifacts_meta_dir):
            artifacts_meta_dlc_ids = os.listdir(artifacts_meta_dir)
            if artifacts_meta_dlc_ids:
                dlc_all.extend(
                    (x, artifacts_meta_dir) for x in artifacts_meta_dlc_ids
                )
                logging.info(
                    "Detected artifacts meta for %d DLCs.",
                    len(artifacts_meta_dlc_ids),
                )
            else:
                logging.info("There are no artifacts meta DLC(s), ignoring.")
        else:
            logging.info("Artifacts meta directory missing, ignoring.")

        for scaled in (False, True):
            dlc_build_dir = build_dir_scaled if scaled else build_dir

            if not os.path.isdir(dlc_build_dir):
                logging.debug("Skipping build directory %s.", dlc_build_dir)
                continue

            dlc_all.extend(
                (x, dlc_build_dir) for x in os.listdir(dlc_build_dir)
            )

        with DlcMetadata(
            metadata_path=os.path.join(rootfs, DLC_META_DIR),
            sudo=True,
        ) as metadata:
            metadata.Create(dlc_all)

    logging.debug("Done installing DLCs.")


_MAX_PARALLEL_TASKS = 32


def _CallWithDlcId(func: Callable[..., None], dlc_id: str) -> None:
    """Adapter: BackgroundTaskRunner passes queued args positionally."""
    func(dlc_id=dlc_id)


def _RunPerDlc(
    func: Callable[..., None],
    dlc_ids: list[str],
    **kwargs: Any,
) -> None:
    """Runs keyword-only |func| across |dlc_ids| in a bounded worker pool.

    Uses BackgroundTaskRunner rather than RunParallelSteps, which forks one
    process per step up front even when max_parallel is set.
    """
    if not dlc_ids:
        return
    bound_func = functools.partial(func, **kwargs)
    with parallel.BackgroundTaskRunner(
        _CallWithDlcId,
        bound_func,
        processes=min(_MAX_PARALLEL_TASKS, len(dlc_ids)),
    ) as queue:
        for d_id in dlc_ids:
            # Each queued list is unpacked as positional args after bound_func,
            # invoking _CallWithDlcId(bound_func, d_id).
            queue.put([d_id])


def BuildDlcs(
    *,
    board: str,
    build_dir: str,
    build_dir_scaled: str,
    build_dir_artifacts_meta: str,
    dlc_id: str,
    install_root_dir: str,
    rootfs: str,
    src_dir: str,
    stateful: str,
    sysroot: str,
    factory_install: bool,
    preload: bool,
    reproducible: bool,
):
    """Builds the DLC related contents.

    Args:
        board: The target board we are building for.
        build_dir: The root path where DLC build files reside.
        build_dir_scaled: The root path where scaled DLC build files reside.
        build_dir_artifacts_meta: The root path where prebuilt DLC build files
                                  reside.
        dlc_id: The DLC ID.
        install_root_dir: The path to the root installation directory.
        rootfs: Path to the platform rootfs.
        src_dir: The source dlc metadata directory.
        stateful: Path to the platform stateful.
        sysroot: The path to the build root directory.
        factory_install: Allow for factory installation.
        preload: Allow for preload.
        reproducible: Generate reproducible DLC images with constant salt.

    Raises:
        Error: if issues encountered during any DLC generation.
    """
    if rootfs:
        # Create metadata directory in rootfs.
        osutils.SafeMakedirs(os.path.join(rootfs, DLC_META_DIR), sudo=True)

    for info in (
        {"dlc_build_dir": build_dir},
        {"dlc_build_dir": build_dir_scaled, "scaled": True},
        {"dlc_build_dir": build_dir_artifacts_meta, "only_preload": True},
    ):
        dlc_build_dir = info.get("dlc_build_dir")
        scaled = info.get("scaled", False)

        if not os.path.exists(dlc_build_dir):
            logging.debug("Skipping build directory %s.", dlc_build_dir)
            continue

        if dlc_id is not None:
            if not os.path.exists(os.path.join(dlc_build_dir, dlc_id)):
                logging.warning(
                    "DLC '%s' does not exist in the build directory %s.",
                    dlc_id,
                    dlc_build_dir,
                )
                continue
            dlc_ids = [dlc_id]
        else:
            # Process all DLCs.
            # Sort to ease testing.
            dlc_ids = sorted(os.listdir(dlc_build_dir))
            if not dlc_ids:
                logging.info("There are no DLC(s) to copy to output, ignoring.")
                return

            logging.info(
                "Detected the following DLCs (scaled=%s): %s",
                scaled,
                ", ".join(dlc_ids),
            )

        if info.get("only_preload"):
            _RunPerDlc(
                PreloadDlc,
                dlc_ids,
                dlc_build_dir=dlc_build_dir,
                install_root_dir=install_root_dir,
                preload=preload,
            )
            continue

        _RunPerDlc(
            GenerateDlc,
            dlc_ids,
            board=board,
            dlc_build_dir=dlc_build_dir,
            src_dir=src_dir,
            sysroot=sysroot,
            scaled=scaled,
            reproducible=reproducible,
        )

        _RunPerDlc(
            PreloadDlc,
            dlc_ids,
            dlc_build_dir=dlc_build_dir,
            install_root_dir=install_root_dir,
            preload=preload,
            stateful=stateful,
        )

        if stateful and factory_install:
            _RunPerDlc(
                FactoryInstallDlc,
                dlc_ids,
                dlc_build_dir=dlc_build_dir,
                stateful=stateful,
            )

        for d_id in dlc_ids:
            dlc_id_path = os.path.join(dlc_build_dir, d_id)
            dlc_packages = [
                direct
                for direct in os.listdir(dlc_id_path)
                if os.path.isdir(os.path.join(dlc_id_path, direct))
            ]
            for d_package in dlc_packages:
                if rootfs:
                    meta_dir_src = os.path.join(
                        dlc_build_dir, d_id, d_package, DLC_TMP_META_DIR
                    )
                    # Only allow if explicitly set when emerge'ing the DLC
                    # ebuild.
                    if IsLoadPinVerityDigestAllowed(d_id, dlc_build_dir):
                        # Append the DLC root dm-verity digest.
                        root_hexdigest = verity.ExtractRootHexdigest(
                            os.path.join(meta_dir_src, DLC_VERITY_TABLE)
                        )
                        if not root_hexdigest:
                            raise Error(
                                f"Could not find root dm-verity digest of "
                                f"{d_id} in dm-verity table"
                            )
                        trusted_verity_digests = os.path.join(
                            rootfs,
                            DLC_META_DIR,
                            DLC_LOADPIN_TRUSTED_VERITY_DIGESTS,
                        )

                        # Create the initial digests file with correct LoadPin
                        # header.
                        if not os.path.exists(trusted_verity_digests):
                            osutils.WriteFile(
                                trusted_verity_digests,
                                DLC_LOADPIN_FILE_HEADER + "\n",
                                mode="w",
                                sudo=True,
                            )

                        # Handle duplicates.
                        if (
                            root_hexdigest
                            not in osutils.ReadFile(
                                trusted_verity_digests
                            ).split()
                        ):
                            osutils.WriteFile(
                                trusted_verity_digests,
                                root_hexdigest + "\n",
                                mode="a",
                                sudo=True,
                            )
                    else:
                        logging.debug(
                            "Skipping addition of LoadPin dm-verity digest of "
                            "%s.",
                            d_id,
                        )


def GenerateDlc(
    *,
    board: str,
    dlc_build_dir: str,
    dlc_id: str,
    src_dir: str,
    sysroot: str,
    scaled: bool,
    reproducible: bool,
) -> None:
    """Generates a DLC.

    Args:
        board: The target board we are building for.
        dlc_build_dir: The root path where DLC build files reside.
        dlc_id: The DLC ID.
        src_dir: The source dlc metadata directory.
        sysroot: The path to the build root directory.
        scaled: Scaled DLC option.
        reproducible: Generate a reproducible DLC image.
    """
    dlc_id_path = os.path.join(dlc_build_dir, dlc_id)
    dlc_packages = [
        direct
        for direct in os.listdir(dlc_id_path)
        if os.path.isdir(os.path.join(dlc_id_path, direct))
    ]
    for d_package in dlc_packages:
        logging.debug("Building image: DLC %s", dlc_id)
        params = EbuildParams.LoadEbuildParams(
            sysroot=sysroot,
            dlc_id=dlc_id,
            dlc_package=d_package,
            scaled=scaled,
        )
        # Because portage sandboxes every ebuild package during
        # `cros build-packages` phase, we cannot delete the old image
        # during that phase, but we can use the existence of the file
        # |EBUILD_PARAMETERS| to know if the image has to be generated
        # or not.
        if not params:
            logging.debug(
                "The ebuild parameters file (%s) for DLC (%s) does not "
                "exist. This means that the image was already "
                "generated and there is no need to create it again.",
                EbuildParams.GetParamsPath(
                    sysroot, dlc_id, d_package, scaled=scaled
                ),
                dlc_id,
            )
        else:
            # Install time validity check.
            params.VerifyDlcParameters()

            dlc_generator = DlcGenerator(
                src_dir=src_dir,
                sysroot=sysroot,
                board=board,
                ebuild_params=params,
                reproducible=reproducible,
            )
            dlc_generator.GenerateDLC()


def PreloadDlc(
    *,
    dlc_build_dir: str,
    dlc_id: str,
    install_root_dir: str,
    preload: bool,
    stateful: Optional[str] = None,
) -> None:
    """Preloads a DLC.

    Args:
        install_root_dir: The path to the root installation directory.
        dlc_id: The DLC ID.
        dlc_build_dir: The root path where DLC build files reside.
        preload: Allow for preloading.
        stateful: The stateful path of the build.
    """
    dlc_id_path = os.path.join(dlc_build_dir, dlc_id)
    dlc_packages = [
        direct
        for direct in os.listdir(dlc_id_path)
        if os.path.isdir(os.path.join(dlc_id_path, direct))
    ]
    for d_package in dlc_packages:
        if install_root_dir:
            if preload and not IsDlcPreloadingAllowed(dlc_id, dlc_build_dir):
                logging.debug(
                    "Skipping installation of DLC %s because the "
                    "preload flag is set and the DLC does not "
                    "support preloading.",
                    dlc_id,
                )
            else:
                if stateful:
                    install_stateful_root = os.path.join(
                        stateful, DLC_FACTORY_INSTALL_DIR
                    )
                    install_stateful_path = os.path.join(
                        install_stateful_root,
                        dlc_id,
                    )
                    if os.path.exists(install_stateful_path):
                        logging.warning(
                            "Removing factory installed DLC %s on test images, "
                            "this is to address the double dipping of storage "
                            "use.",
                            dlc_id,
                        )
                        osutils.RmDir(
                            install_stateful_path,
                            ignore_missing=True,
                            sudo=True,
                        )

                osutils.SafeMakedirsNonRoot(install_root_dir)
                install_dlc_dir = os.path.join(
                    install_root_dir, dlc_id, d_package
                )
                osutils.SafeMakedirsNonRoot(install_dlc_dir)
                source_dlc_dir = os.path.join(dlc_build_dir, dlc_id, d_package)
                for filepath in (
                    os.path.join(source_dlc_dir, fname)
                    for fname in os.listdir(source_dlc_dir)
                    if fname.endswith(".img")
                ):
                    logging.debug(
                        "Copying DLC(%s) image from %s to %s: ",
                        dlc_id,
                        filepath,
                        install_dlc_dir,
                    )
                    osutils.reflink_or_copy_file(filepath, install_dlc_dir)
                    logging.debug("Done copying DLC to %s.", install_dlc_dir)
        else:
            logging.debug(
                "install_root_dir value was not provided. Copying dlc"
                " image skipped."
            )


def FactoryInstallDlc(
    *,
    dlc_build_dir: str,
    dlc_id: str,
    stateful: str,
) -> None:
    """Factory installs a DLC.

    Args:
        stateful: Path to the platform stateful.
        dlc_id: The DLC ID.
        dlc_build_dir: The root path where DLC build files reside.

    Raises:
        Error: if factory install is not allowed.
    """
    if not IsFactoryInstallAllowed(dlc_id, dlc_build_dir):
        return

    dlc_id_path = os.path.join(dlc_build_dir, dlc_id)
    dlc_packages = [
        direct
        for direct in os.listdir(dlc_id_path)
        if os.path.isdir(os.path.join(dlc_id_path, direct))
    ]
    install_stateful_root = os.path.join(stateful, DLC_FACTORY_INSTALL_DIR)
    for d_package in dlc_packages:
        install_stateful_dir = os.path.join(
            install_stateful_root, dlc_id, d_package
        )
        osutils.SafeMakedirs(install_stateful_dir, mode=0o755, sudo=True)
        source_dlc_dir = os.path.join(dlc_build_dir, dlc_id, d_package)
        for filepath, fname in (
            (os.path.join(source_dlc_dir, fname), fname)
            for fname in os.listdir(source_dlc_dir)
            if fname.endswith(".img")
        ):
            logging.debug(
                "Factory installing DLC(%s) image from %s to %s: ",
                dlc_id,
                filepath,
                install_stateful_dir,
            )
            cros_build_lib.sudo_run(
                ["cp", filepath, install_stateful_dir],
                print_cmd=False,
                stderr=True,
            )
            osutils.Chmod(
                os.path.join(install_stateful_dir, fname),
                0o644,
                sudo=True,
            )

    if dlc_packages:
        # Change the owner + group of factory install directory.
        # Refer to
        # http://cs/chromeos_public/src/third_party/eclass-overlay
        # or DLC/dlcservice related uid + gid.
        cros_build_lib.sudo_run(
            [
                "chown",
                "-R",
                "%d:%d" % (DLC_UID, DLC_GID),
                install_stateful_root,
            ]
        )


def ValidateDlcIdentifier(name) -> None:
    """Validates the DLC identifiers like ID and package names.

    The name specifications are:
      - No underscore.
      - First character should be only alphanumeric.
      - Other characters can be alphanumeric and '-' (dash).
      - Maximum length (_MAX_ID_NAME) characters.

    For more info see:
    https://chromium.googlesource.com/chromiumos/platform2/+/HEAD/dlcservice/docs/developer.md#create-a-dlc-module

    Args:
        name: The value of the string to be validated.

    Raises:
        Error: if name is not a valid DLC identifier.
    """
    errors = []
    if not name:
        errors.append("Must not be empty.")
    if not name[0].isalnum():
        errors.append("Must start with alphanumeric character.")
    if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9-]*$", name):
        errors.append("Must only use alphanumeric and - (dash).")
    if len(name) > _MAX_ID_NAME:
        errors.append("Must be within %d characters." % _MAX_ID_NAME)

    if errors:
        msg = "%s is invalid:\n%s" % (name, "\n".join(errors))
        raise Error(msg)


def PackScaledPackageDlcs(
    builddir: Path,
    sysroot: Path,
    reproducible: bool = True,
) -> None:
    """Packs scaled squashfs DLC images in ${PORTAGE_BUILDDIR}/image."""
    scaled_dir = builddir / "image" / DLC_BUILD_DIR_SCALED
    pkg_install_mask = builddir / "build-info" / "PKG_INSTALL_MASK"
    # glob() returns empty when scaled_dir does not exist (non-DLC packages).
    for params_path in sorted(scaled_dir.glob(f"*/*/{EBUILD_PARAMETERS}")):
        params = EbuildParams(**json.loads(params_path.read_bytes()))
        # Portage's unprivileged ebuild sandbox cannot loop-mount ext2/ext4
        # images; leave them (only test DLCs) for build-image.
        if params.fs_type != SQUASHFS_TYPE:
            continue
        params.VerifyDlcParameters()
        DlcGenerator(
            ebuild_params=params,
            sysroot=str(sysroot),
            # Scaled DLCs are board-agnostic; MAGIC_BOARD skips board APPID
            # (etc/lsb-release) and update_engine.conf collection.
            board=MAGIC_BOARD,
            reproducible=reproducible,
            builddir=builddir,
        ).GenerateDLC()
        # Mask root/ from the binary package only after GenerateDLC() succeeds
        # so skipped or reverted hooks never publish binpkgs missing both.
        mask_entry = (
            f"\n/{DLC_BUILD_DIR_SCALED}/{params.dlc_id}/"
            f"{params.dlc_package}/root\n"
        )
        osutils.WriteFile(pkg_install_mask, mask_entry, mode="a", makedirs=True)
