"""Tests for storage_manager: the capacity an uploaded image keeps.

The upload defines the volume at the size of the local file, which is the
capacity of a raw image but only the compressed size of a qcow2 one. libvirt
probes the qcow2 header on a refresh and reports the virtual size the image was
built with, and that is what the volume must end up at: create_overlay_volume()
takes an overlay's capacity from its backing volume, so a base left at its
download size gives every clone a disk of that size.
"""

import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import libvirt

from vmanager.storage_manager import (
    create_overlay_volume,
    get_running_vms_using_volume,
    resize_volume,
    upload_file_to_volume,
)

VOLUME_XML = (
    "<volume><name>base</name><capacity unit='bytes'>1024</capacity>"
    "<target><format type='qcow2'/></target></volume>"
)


class TestUploadCapacity(unittest.TestCase):
    """upload_file_to_volume adopts the capacity the uploaded image records."""

    def _local_file(self, size=1024):
        handle = tempfile.NamedTemporaryFile("wb", suffix="-image.qcow2", delete=False)
        handle.write(b"x" * size)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def _pool(self, probed_capacity):
        """A pool whose refresh reports the given capacity for the new volume."""
        pool = MagicMock()
        pool.isActive.return_value = True
        created = MagicMock()
        created.name.return_value = "base"
        pool.createXML.return_value = created

        refreshed = MagicMock()
        refreshed.name.return_value = "base"
        refreshed.info.return_value = (0, probed_capacity, 0)
        refreshed.XMLDesc.return_value = VOLUME_XML
        pool.storageVolLookupByName.return_value = refreshed
        return pool, created, refreshed

    def _raised_capacity(self, refreshed):
        """The capacity the volume was resized to, or None when it was not."""
        if not refreshed.resize.called:
            return None
        return refreshed.resize.call_args[0][0]

    def test_a_qcow2_takes_the_virtual_size_of_the_image(self):
        """A 20 GB image downloaded as 1 KiB leaves a 20 GB volume behind it."""
        path = self._local_file()
        pool, _created, refreshed = self._pool(probed_capacity=20 * 1024**3)

        upload_file_to_volume(pool, "base", path)

        self.assertEqual(self._raised_capacity(refreshed), 20 * 1024**3)
        self.assertEqual(refreshed.resize.call_args[0][1], 0)
        pool.refresh.assert_called_once_with(0)
        pool.createXML.assert_called_once()

    def test_a_raw_image_keeps_the_size_of_the_file(self):
        """Nothing is resized when libvirt reports the size already defined."""
        path = self._local_file(size=1024)
        pool, _created, refreshed = self._pool(probed_capacity=1024)

        vol = upload_file_to_volume(pool, "base", path)

        refreshed.resize.assert_not_called()
        self.assertIs(vol, refreshed)

    def test_a_pool_that_cannot_probe_keeps_the_uploaded_volume(self):
        """A failed refresh is not a failed upload: the volume is returned."""
        path = self._local_file()
        pool, created, _refreshed = self._pool(probed_capacity=0)
        pool.refresh.side_effect = libvirt.libvirtError("no pool")

        vol = upload_file_to_volume(pool, "base", path)

        self.assertIs(vol, created)
        pool.connect.return_value.storageVolDefineXML.assert_not_called()

    def test_a_pool_that_cannot_resize_keeps_the_uploaded_volume(self):
        """A backend that refuses the redefinition still has a usable volume."""
        path = self._local_file()
        pool, _created, refreshed = self._pool(probed_capacity=20 * 1024**3)
        pool.connect.return_value.storageVolDefineXML.side_effect = libvirt.libvirtError("no")

        vol = upload_file_to_volume(pool, "base", path)

        self.assertIs(vol, refreshed)


class TestUploadFailure(unittest.TestCase):
    """A half-written volume is removed rather than left behind."""

    def test_a_failed_stream_deletes_the_partial_volume(self):
        pool = MagicMock()
        pool.isActive.return_value = True
        created = MagicMock()
        created.name.return_value = "base"
        pool.createXML.return_value = created
        pool.connect.return_value.newStream.return_value.send.side_effect = Exception("broken")

        handle = tempfile.NamedTemporaryFile("wb", suffix="-image.qcow2", delete=False)
        handle.write(b"x" * 1024)
        handle.close()
        self.addCleanup(os.unlink, handle.name)

        with self.assertRaises(Exception):
            upload_file_to_volume(pool, "base", handle.name)

        created.delete.assert_called_once_with(0)


class TestResizeVolume(unittest.TestCase):
    """resize_volume grows a volume and refuses to shrink it."""

    def _volume(self, capacity=10 * 1024**3):
        vol = MagicMock()
        vol.name.return_value = "disk.qcow2"
        vol.info.return_value = (0, capacity, 0)
        return vol

    def test_growing_passes_the_new_size_in_bytes(self):
        """A larger size is handed to libvirt as bytes, with no resize flags."""
        vol = self._volume(capacity=10 * 1024**3)

        resize_volume(vol, 20)

        vol.resize.assert_called_once_with(20 * 1024**3, 0)

    def test_the_same_size_is_rejected_before_resizing(self):
        """Equal is not larger: libvirt is never asked."""
        vol = self._volume(capacity=10 * 1024**3)

        with self.assertRaises(Exception):
            resize_volume(vol, 10)

        vol.resize.assert_not_called()

    def test_a_smaller_size_is_rejected_before_resizing(self):
        """Shrinking is out of scope: libvirt is never asked."""
        vol = self._volume(capacity=10 * 1024**3)

        with self.assertRaises(Exception):
            resize_volume(vol, 5)

        vol.resize.assert_not_called()

    def test_a_libvirt_error_becomes_a_descriptive_exception(self):
        """The raw libvirt error is wrapped and names the volume."""
        vol = self._volume(capacity=10 * 1024**3)
        vol.resize.side_effect = libvirt.libvirtError("no space")

        with self.assertRaises(Exception) as raised:
            resize_volume(vol, 20)

        self.assertIn("disk.qcow2", str(raised.exception))
        self.assertIn("no space", str(raised.exception))

    def test_a_deactivated_pool_is_reported_before_resizing(self):
        """A pool that cannot be activated yields a clear message."""
        vol = self._volume(capacity=10 * 1024**3)
        pool = MagicMock()
        pool.name.return_value = "cold"
        pool.isActive.return_value = False
        pool.create.side_effect = libvirt.libvirtError("cannot activate")

        with self.assertRaises(Exception) as raised:
            resize_volume(vol, 20, pool=pool)

        self.assertIn("cold", str(raised.exception))
        vol.resize.assert_not_called()


class TestRunningVmsUsingVolume(unittest.TestCase):
    """get_running_vms_using_volume keeps only the active domains."""

    def test_only_active_domains_are_reported(self):
        running = MagicMock()
        running.name.return_value = "running-vm"
        running.isActive.return_value = True
        paused = MagicMock()
        paused.name.return_value = "paused-vm"
        paused.isActive.return_value = True
        stopped = MagicMock()
        stopped.name.return_value = "stopped-vm"
        stopped.isActive.return_value = False

        conn = MagicMock()
        with patch(
            "vmanager.storage_manager.find_vms_using_volume",
            return_value=[running, paused, stopped],
        ):
            names = get_running_vms_using_volume(conn, "/pool/disk.qcow2", "disk.qcow2")

        self.assertEqual(names, ["running-vm", "paused-vm"])

    def test_without_a_connection_nothing_is_reported(self):
        self.assertEqual(get_running_vms_using_volume(None, "/pool/disk.qcow2", "disk.qcow2"), [])


class TestOverlayCapacity(unittest.TestCase):
    """create_overlay_volume takes the capacity its caller already has."""

    def _pool(self):
        pool = MagicMock()
        pool.isActive.return_value = True
        pool.name.return_value = "sidekick"
        pool.createXML.return_value = MagicMock()
        return pool

    def test_a_given_capacity_skips_the_backing_volume_walk(self):
        """No pool-by-pool lookup of the backing path, and so no logged misses."""
        pool = self._pool()

        with patch("vmanager.storage_manager._find_vol_by_path") as walk:
            create_overlay_volume(
                pool, "inst1", "/var/lib/sidekick/base", backing_capacity=10 * 1024**3
            )

        walk.assert_not_called()
        xml = pool.createXML.call_args[0][0]
        self.assertIn(f"<capacity unit=\"bytes\">{10 * 1024**3}</capacity>", xml)
        self.assertIn("/var/lib/sidekick/base", xml)

    def test_without_a_capacity_the_backing_volume_is_found_by_path(self):
        """The TUI callers pass no capacity, so the walk still happens."""
        pool = self._pool()
        backing = MagicMock()
        backing.info.return_value = (0, 5 * 1024**3, 0)

        with patch(
            "vmanager.storage_manager._find_vol_by_path", return_value=(backing, pool)
        ) as walk:
            create_overlay_volume(pool, "inst1", "/var/lib/sidekick/base")

        walk.assert_called_once()
        self.assertIn(f"{5 * 1024**3}", pool.createXML.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
