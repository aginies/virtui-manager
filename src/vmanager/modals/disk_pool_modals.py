"""
Storage Pool Volume
"""
from __future__ import annotations

import os
import re

import libvirt
from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, ScrollableContainer, Vertical
from textual.widgets import (
    Button,
    Checkbox,
    Input,
    Label,
    ListView,
    Select,
    Static,
)

from ..constants import ButtonLabels, ErrorMessages, StaticText, SuccessMessages
from ..storage_manager import create_storage_pool, list_storage_pools
from .base_modals import BaseModal, ValueListItem
from .input_modals import _sanitize_input
from .utils_modals import DirectorySelectionModal, FileSelectionModal
from typing import Optional


class SelectPoolModal(BaseModal[Optional[str]]):
    """Modal screen for selecting a storage pool from a list."""

    def __init__(self, pools: list[str], prompt: str) -> None:
        """Initialize the modal with pool list and prompt."""
        super().__init__()
        self.pools = pools
        self.prompt = prompt
        self.selected_pool = None

    def compose(self) -> ComposeResult:
        with Vertical(id="select-pool-dialog", classes="select-pool-dialog"):
            yield Label(self.prompt)
            with ScrollableContainer():
                yield ListView(
                    *[ValueListItem(Label(pool), value=pool) for pool in self.pools],
                    id="pool-selection-list",
                )
            yield Button(ButtonLabels.CANCEL, variant="error", id="cancel")

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        """Handle list view selection."""
        self.selected_pool = event.item.value
        self.dismiss(self.selected_pool)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Handle button press events."""
        if event.button.id == "cancel":
            self.dismiss(None)


class SelectDiskModal(BaseModal[Optional[str]]):
    """Modal screen for selecting a disk from a list."""

    def __init__(self, disks: list[str], prompt: str) -> None:
        """Initialize the modal with disk list and prompt."""
        super().__init__()
        self.disks = disks
        self.prompt = prompt
        self.selected_disk = None

    def compose(self) -> ComposeResult:
        """Compose the modal UI."""
        with Vertical(id="select-disk-dialog"):
            yield Label(self.prompt)
            with ScrollableContainer():
                yield ListView(
                    *[
                        ValueListItem(Label(os.path.basename(disk)), value=disk)
                        for disk in self.disks
                    ],
                    id="disk-selection-list",
                )
            yield Button(ButtonLabels.CANCEL, variant="error", id="cancel")

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        """Handle list view selection."""
        self.selected_disk = event.item.value
        self.dismiss(self.selected_disk)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Handle button press events."""
        if event.button.id == "cancel":
            self.dismiss(None)


class AddDiskModal(BaseModal[Optional[dict]]):
    """Modal screen for adding a new disk."""

    def __init__(self, pools: list[str] | None = None) -> None:
        super().__init__()
        self.pools = pools or []

    def compose(self) -> ComposeResult:
        with ScrollableContainer(id="add-disk-dialog"):
            yield Label(StaticText.ADD_NEW_DISK)
            with Horizontal():
                yield Input(placeholder=StaticText.DISK_PATH_PLACEHOLDER, id="disk-path-input")
                yield Button(ButtonLabels.BROWSE, id="browse-disk-btn")
            yield Checkbox(StaticText.CREATE_NEW_DISK_IMAGE, id="create-disk-checkbox")

            # Fields for creating a new disk
            yield Select(
                [(pool, pool) for pool in self.pools],
                id="pool-select",
                disabled=True,
                prompt=StaticText.STORAGE_POOL_PROMPT,
            )
            yield Input(
                placeholder=StaticText.VOLUME_NAME_PLACEHOLDER,
                id="volume-name-input",
                disabled=True,
            )
            yield Input(
                placeholder=StaticText.DISK_SIZE_PLACEHOLDER, id="disk-size-input", disabled=True
            )
            yield Select(
                [("qcow2", "qcow2"), ("raw", "raw")],
                id="disk-format-select",
                disabled=True,
                value="qcow2",
            )

            yield Checkbox(StaticText.CD_ROM, id="cdrom-checkbox")
            yield Select(
                [
                    ("virtio", "virtio"),
                    ("sata", "sata"),
                    ("scsi", "scsi"),
                    ("ide", "ide"),
                    ("usb", "usb"),
                ],
                id="disk-bus-select",
                value="virtio",
            )
            with Horizontal():
                yield Button(
                    ButtonLabels.ADD, variant="primary", id="add-btn", classes="Buttonpage"
                )
                yield Button(
                    ButtonLabels.CANCEL, variant="default", id="cancel-btn", classes="Buttonpage"
                )

    def _update_device_type_from_path(self, path: str) -> None:
        """Automatically sets CD-ROM checkbox based on file extension."""
        is_cdrom_checkbox = self.query_one("#cdrom-checkbox", Checkbox)

        ext = os.path.splitext(path)[1].lower()
        if ext in [".iso"]:
            if not is_cdrom_checkbox.value:  # Only update if different
                is_cdrom_checkbox.value = True
                self.on_cdrom_checkbox_changed(Checkbox.Changed(is_cdrom_checkbox, value=True))
        elif ext in [".qcow2", ".raw", ".img", ".vmdk", ".vhdx"]:  # Common disk image formats
            if is_cdrom_checkbox.value:  # Only update if different
                is_cdrom_checkbox.value = False
                self.on_cdrom_checkbox_changed(Checkbox.Changed(is_cdrom_checkbox, value=False))
        # For other extensions or no extension, leave as is, or default to disk if current is cdrom
        elif is_cdrom_checkbox.value:
            is_cdrom_checkbox.value = False
            self.on_cdrom_checkbox_changed(Checkbox.Changed(is_cdrom_checkbox, value=False))

    @on(Input.Changed, "#disk-path-input")
    def on_disk_path_input_changed(self, event: Input.Changed) -> None:
        if event.value:
            self._update_device_type_from_path(event.value)
        else:  # Clear if input is empty
            if self.query_one("#cdrom-checkbox", Checkbox).value:
                cdrom_checkbox = self.query_one("#cdrom-checkbox", Checkbox)
                cdrom_checkbox.value = False
                self.on_cdrom_checkbox_changed(Checkbox.Changed(cdrom_checkbox, value=False))

    @on(Checkbox.Changed, "#create-disk-checkbox")
    def on_create_disk_checkbox_changed(self, event: Checkbox.Changed) -> None:
        is_creating = event.value
        self.query_one("#pool-select", Select).disabled = not is_creating
        self.query_one("#volume-name-input", Input).disabled = not is_creating
        self.query_one("#disk-size-input", Input).disabled = not is_creating
        self.query_one("#disk-format-select", Select).disabled = not is_creating

        # When creating a new disk, the path input is for the name, not a path
        self.query_one("#disk-path-input", Input).disabled = is_creating
        self.query_one("#browse-disk-btn", Button).disabled = is_creating

        # If creating a disk, it cannot be a CD-ROM
        if is_creating:
            cdrom_checkbox = self.query_one("#cdrom-checkbox", Checkbox)
            if cdrom_checkbox.value:
                cdrom_checkbox.value = False
                self.on_cdrom_checkbox_changed(
                    Checkbox.Changed(cdrom_checkbox, value=False)
                )  # Trigger its handler

    @on(Checkbox.Changed, "#cdrom-checkbox")
    def on_cdrom_checkbox_changed(self, event: Checkbox.Changed) -> None:
        self.query_one("#create-disk-checkbox").disabled = event.value
        bus_select = self.query_one("#disk-bus-select", Select)
        if event.value:
            self.query_one("#create-disk-checkbox").value = False
            bus_select.set_options(
                [("sata", "sata"), ("ide", "ide"), ("scsi", "scsi"), ("usb", "usb")]
            )
            bus_select.value = "sata"
        else:
            bus_select.set_options(
                [
                    ("virtio", "virtio"),
                    ("sata", "sata"),
                    ("scsi", "scsi"),
                    ("ide", "ide"),
                    ("usb", "usb"),
                ]
            )
            bus_select.value = "virtio"

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Handle button press events."""
        if event.button.id == "browse-disk-btn":
            input_to_update = self.query_one("#disk-path-input", Input)

            def on_file_selected(path: str | None) -> None:
                if path:
                    input_to_update.value = path
                    self._update_device_type_from_path(path)  # Call helper here too

            self.app.push_screen(FileSelectionModal(path=input_to_update.value), on_file_selected)
            return

        if event.button.id == "add-btn":
            create_disk = self.query_one("#create-disk-checkbox", Checkbox).value
            is_cdrom = self.query_one("#cdrom-checkbox", Checkbox).value
            bus = self.query_one("#disk-bus-select", Select).value

            result = {
                "create": create_disk,
                "device_type": "cdrom" if is_cdrom else "disk",
                "bus": bus,
            }

            if create_disk:
                pool = self.query_one("#pool-select", Select).value
                vol_name = self.query_one("#volume-name-input", Input).value
                disk_size_str = self.query_one("#disk-size-input", Input).value
                disk_format = self.query_one("#disk-format-select", Select).value

                if not all([pool, vol_name, disk_size_str]):
                    self.app.show_error_message(ErrorMessages.CREATE_DISK_REQUIRED_FIELDS)
                    return

                numeric_part = re.sub(r"[^0-9]", "", disk_size_str)
                disk_size = int(numeric_part) if numeric_part else 10

                result.update(
                    {
                        "pool": pool,
                        "disk_path": vol_name,  # For creation, path is the name
                        "size_gb": disk_size,
                        "disk_format": disk_format,
                    }
                )
            else:
                disk_path = self.query_one("#disk-path-input", Input).value
                if not disk_path:
                    self.app.show_error_message(ErrorMessages.DISK_IMAGE_PATH_REQUIRED)
                    return
                result["disk_path"] = disk_path

            self.dismiss(result)
        elif event.button.id == "cancel-btn":
            self.dismiss(None)


class AddPoolModal(BaseModal[Optional[bool]]):
    """Modal screen for adding a new storage pool."""

    def __init__(self, conn: libvirt.virConnect, is_remote: bool = False) -> None:
        super().__init__()
        self.conn = conn
        self.is_remote = is_remote

    def compose(self) -> ComposeResult:
        with Vertical(id="add-pool-dialog"):
            yield Label(StaticText.ADD_NEW_STORAGE_POOL)
            yield Input(placeholder=StaticText.POOL_NAME_PLACEHOLDER, id="pool-name-input")
            yield Select(
                [
                    (StaticText.POOL_TYPE_DIR_LABEL, "dir"),
                    (StaticText.POOL_TYPE_NETFS_LABEL, "netfs"),
                ],
                id="pool-type-select",
                prompt=StaticText.POOL_TYPE_PROMPT,
                value="dir",
            )

            # Fields for `dir` type
            with Vertical(id="dir-fields"):
                yield Label(StaticText.TARGET_PATH_VOLUMES)
                with Vertical():
                    with Horizontal():
                        yield Input(
                            value="/var/lib/libvirt/images/",
                            id="dir-target-path-input",
                            placeholder=StaticText.DIR_TARGET_PATH_PLACEHOLDER,
                        )
                        yield Button(
                            ButtonLabels.BROWSE, id="browse-dir-btn", disabled=self.is_remote
                        )

            # Fields for `netfs` type
            with Vertical(id="netfs-fields"):
                with ScrollableContainer():
                    yield Label(StaticText.TARGET_PATH_HOST)
                    with Vertical():
                        yield Input("/mnt/nfs", id="netfs-target-path-input")
                        yield Button(
                            ButtonLabels.BROWSE, id="browse-netfs-btn", disabled=self.is_remote
                        )
                    yield Select(
                        [
                            ("auto", "auto"),
                            ("nfs", "nfs"),
                            ("glusterfs", "glusterfs"),
                            ("cifs", "cifs"),
                        ],
                        id="netfs-format-select",
                        value="auto",
                    )
                    yield Label(StaticText.SOURCE_HOSTNAME)
                    yield Input(placeholder="nfs.example.com", id="netfs-host-input")
                    yield Label(StaticText.SOURCE_PATH_REMOTE)
                    yield Input(placeholder="host0", id="netfs-source-path-input", value="host0")

            with Horizontal():
                yield Button(ButtonLabels.ADD, variant="primary", id="add-btn")
                yield Button(ButtonLabels.CANCEL, variant="default", id="cancel-btn")

    def on_mount(self) -> None:
        """Handle modal mount event."""
        self.query_one("#netfs-fields").display = False
        self.query_one("#dir-fields").display = True

    @on(Select.Changed, "#pool-type-select")
    def on_pool_type_select_changed(self, event: Select.Changed) -> None:
        """Handle pool type selection changes."""
        is_dir = event.value == "dir"
        self.query_one("#dir-fields").display = is_dir
        self.query_one("#netfs-fields").display = not is_dir

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Handle button press events."""
        if event.button.id in ("browse-dir-btn", "browse-netfs-btn"):
            if self.is_remote:
                return
            input_id = (
                "#dir-target-path-input"
                if event.button.id == "browse-dir-btn"
                else "#netfs-target-path-input"
            )
            input_to_update = self.query_one(input_id, Input)

            def on_directory_selected(path: str | None) -> None:
                if path:
                    input_to_update.value = path

            self.app.push_screen(
                DirectorySelectionModal(path=input_to_update.value), on_directory_selected
            )
            return

        if event.button.id == "add-btn":
            pool_name_raw = self.query_one("#pool-name-input", Input).value
            pool_type = self.query_one("#pool-type-select", Select).value

            try:
                pool_name, was_modified = _sanitize_input(pool_name_raw)
            except ValueError as e:
                self.app.show_error_message(str(e))
                return

            if was_modified:
                self.app.show_success_message(
                    SuccessMessages.INPUT_SANITIZED.format(
                        original_input=pool_name_raw, sanitized_input=pool_name
                    )
                )

            if not pool_name:
                self.app.show_error_message(ErrorMessages.POOL_NAME_REQUIRED)
                return

            pool_details = {"name": pool_name, "type": pool_type}

            if pool_type == "dir":
                target_path = self.query_one("#dir-target-path-input", Input).value
                if not target_path:
                    self.app.show_error_message(ErrorMessages.TARGET_PATH_REQUIRED_FOR_DIR)
                    return
                if target_path == "/var/lib/libvirt/images/":
                    target_path = os.path.join(target_path, pool_name)
                pool_details["target"] = target_path
            elif pool_type == "netfs":
                target_path = self.query_one("#netfs-target-path-input", Input).value
                netfs_format = self.query_one("#netfs-format-select", Select).value
                host = self.query_one("#netfs-host-input", Input).value
                source_path = self.query_one("#netfs-source-path-input", Input).value
                if not all([target_path, host, source_path]):
                    self.app.show_error_message(ErrorMessages.NETFS_FIELDS_REQUIRED)
                    return
                pool_details["target"] = target_path
                pool_details["format"] = netfs_format
                pool_details["host"] = host
                pool_details["source"] = source_path

            def do_create_pool():
                try:
                    if pool_details["type"] == "dir":
                        create_storage_pool(
                            self.conn,
                            pool_details["name"],
                            pool_details["type"],
                            pool_details["target"],
                        )
                    elif pool_details["type"] == "netfs":
                        create_storage_pool(
                            self.conn,
                            pool_details["name"],
                            pool_details["type"],
                            pool_details["target"],
                            source_host=pool_details["host"],
                            source_path=pool_details["source"],
                            source_format=pool_details["format"],
                        )
                    self.app.call_from_thread(
                        self.app.show_success_message,
                        SuccessMessages.STORAGE_POOL_CREATED_TEMPLATE.format(
                            name=pool_details["name"]
                        ),
                    )
                    self.app.call_from_thread(self.dismiss, True)
                except (libvirt.libvirtError, OSError) as e:
                    self.app.call_from_thread(
                        self.app.show_error_message,
                        ErrorMessages.ERROR_CREATING_STORAGE_POOL_TEMPLATE.format(error=e),
                    )

            self.app.worker_manager.run(
                do_create_pool, name=f"create_storage_pool_{pool_details['name']}"
            )

        elif event.button.id == "cancel-btn":
            self.dismiss(None)


class CreateVolumeModal(BaseModal[Optional[dict]]):
    """Modal screen for creating a new storage volume."""

    def compose(self) -> ComposeResult:
        with Vertical(id="create-volume-dialog"):
            yield Label(StaticText.CREATE_NEW_STORAGE_VOLUME)
            yield Input(placeholder=StaticText.VOLUME_NAME_PLACEHOLDER, id="vol-name-input")
            yield Input(
                placeholder=StaticText.DISK_SIZE_PLACEHOLDER, id="vol-size-input", type="integer"
            )
            yield Select(
                [("qcow2", "qcow2"), ("raw", "raw")], id="vol-format-select", value="qcow2"
            )
            with Horizontal():
                yield Button(ButtonLabels.CREATE, variant="primary", id="create-btn")
                yield Button(ButtonLabels.CANCEL, variant="default", id="cancel-btn")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Handle button press events."""
        if event.button.id == "create-btn":
            name_raw = self.query_one("#vol-name-input", Input).value
            size = self.query_one("#vol-size-input", Input).value
            vol_format = self.query_one("#vol-format-select", Select).value

            try:
                name, was_modified = _sanitize_input(name_raw)
            except ValueError as e:
                self.app.show_error_message(str(e))
                return

            if was_modified:
                self.app.show_success_message(
                    SuccessMessages.INPUT_SANITIZED.format(
                        original_input=name_raw, sanitized_input=name
                    )
                )

            if not name or not size:
                self.app.show_error_message(ErrorMessages.NAME_AND_SIZE_REQUIRED)
                return

            try:
                size_gb = int(size)
            except ValueError:
                self.app.show_error_message(ErrorMessages.SIZE_MUST_BE_INTEGER)
                return

            self.dismiss({"name": name, "size_gb": size_gb, "format": vol_format})
        elif event.button.id == "cancel-btn":
            self.dismiss(None)


class ResizeVolumeModal(BaseModal[Optional[int]]):
    """Modal to grow an existing storage volume to a new absolute size (GB)."""

    def __init__(self, volume_name: str, current_size_gb: float):
        super().__init__()
        self.volume_name = volume_name
        self.current_size_gb = current_size_gb

    def compose(self) -> ComposeResult:
        with Vertical(id="resize-volume-dialog"):
            yield Label(StaticText.RESIZE_VOLUME_TITLE.format(volume_name=self.volume_name))
            yield Label(StaticText.CURRENT_SIZE_LABEL.format(size=f"{self.current_size_gb:g}"))
            yield Label(StaticText.NEW_SIZE_GB_LABEL)
            yield Input(
                placeholder=StaticText.DISK_SIZE_PLACEHOLDER,
                id="resize-size-input",
                type="integer",
            )
            with Horizontal():
                yield Button(ButtonLabels.RESIZE_VOLUME, variant="primary", id="resize-btn")
                yield Button(ButtonLabels.CANCEL, variant="default", id="cancel-btn")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Handle button press events."""
        if event.button.id == "resize-btn":
            size = self.query_one("#resize-size-input", Input).value
            if not size:
                self.app.show_error_message(ErrorMessages.NAME_AND_SIZE_REQUIRED)
                return
            try:
                new_size_gb = int(size)
            except ValueError:
                self.app.show_error_message(ErrorMessages.SIZE_MUST_BE_INTEGER)
                return
            if new_size_gb <= self.current_size_gb:
                self.app.show_error_message(
                    ErrorMessages.RESIZE_NEW_SIZE_MUST_BE_LARGER_TEMPLATE.format(
                        new_size=new_size_gb, current_size=f"{self.current_size_gb:g}"
                    )
                )
                return
            self.dismiss(new_size_gb)
        elif event.button.id == "cancel-btn":
            self.dismiss(None)


class EditDiskModal(BaseModal[Optional[dict]]):
    """Modal screen for editing an existing disk."""

    def __init__(self, disk_info: dict, is_stopped: bool):
        super().__init__()
        self.disk_info = disk_info
        self.is_stopped = is_stopped

    def compose(self) -> ComposeResult:
        cache_options = [
            ("default", "default"),
            ("none", "none"),
            ("writethrough", "writethrough"),
            ("writeback", "writeback"),
            ("directsync", "directsync"),
            ("unsafe", "unsafe"),
        ]
        discard_options = [("unmap", "unmap"), ("ignore", "ignore")]
        bus_options = [
            ("virtio", "virtio"),
            ("sata", "sata"),
            ("scsi", "scsi"),
            ("ide", "ide"),
            ("usb", "usb"),
            ("fdc", "fdc"),
        ]
        device_options = [
            ("disk", "disk"),
            ("cdrom", "cdrom"),
            ("floppy", "floppy"),
            ("lun", "lun"),
        ]

        with Vertical(id="edit-disk-dialog"):
            yield Label(
                StaticText.EDIT_DISK_TITLE.format(path=self.disk_info["path"]), id="edit-disk-title"
            )

            yield Label(StaticText.DEVICE_TYPE)
            yield Select(
                device_options,
                value=self.disk_info.get("device_type") or "disk",
                id="edit-device-type",
                disabled=not self.is_stopped,
            )

            yield Label(StaticText.BUS_TYPE)
            yield Select(
                bus_options,
                value=self.disk_info.get("bus"),
                id="edit-bus-type",
                disabled=not self.is_stopped,
            )

            yield Label(StaticText.CACHE_MODE)
            yield Select(
                cache_options,
                value=self.disk_info.get("cache_mode") or "none",
                id="edit-cache-mode",
                disabled=not self.is_stopped,
            )

            yield Label(StaticText.DISCARD_MODE)
            yield Select(
                discard_options,
                value=self.disk_info.get("discard_mode") or "unmap",
                id="edit-discard-mode",
                disabled=not self.is_stopped,
            )

            if not self.is_stopped:
                yield Label(StaticText.VM_MUST_BE_STOPPED_EDIT_DISK, classes="warning")

            with Horizontal(classes="modal-buttons"):
                yield Button(
                    ButtonLabels.APPLY,
                    variant="primary",
                    id="apply-disk-edit",
                    disabled=not self.is_stopped,
                )
                yield Button(ButtonLabels.CANCEL, id="cancel-disk-edit")

    @on(Button.Pressed, "#apply-disk-edit")
    def on_apply(self):
        """Handle apply button press."""
        result = {
            "bus": self.query_one("#edit-bus-type", Select).value,
            "cache": self.query_one("#edit-cache-mode", Select).value,
            "discard": self.query_one("#edit-discard-mode", Select).value,
            "device": self.query_one("#edit-device-type", Select).value,
        }
        self.dismiss(result)

    @on(Button.Pressed, "#cancel-disk-edit")
    def on_cancel(self):
        """Handle cancel button press."""
        self.dismiss(None)


class MoveVolumeModal(BaseModal[dict]):
    """Modal to move a volume to another storage pool."""

    def __init__(self, conn: libvirt.virConnect, source_pool_name: str, volume_name: str):
        super().__init__()
        self.conn = conn
        self.source_pool_name = source_pool_name
        self.volume_name = volume_name

    def compose(self) -> ComposeResult:
        with Vertical(id="move-volume-dialog"):
            yield Label(
                StaticText.MOVE_VOLUME_TITLE.format(volume_name=self.volume_name),
                id="move-volume-title",
            )
            yield Static(
                StaticText.FROM_POOL.format(source_pool_name=self.source_pool_name),
                classes="label-like",
            )

            pools = list_storage_pools(self.conn)
            # Filter out the source pool from the destination choices
            dest_pools = [
                (p["name"], p["name"])
                for p in pools
                if p["name"] != self.source_pool_name and p["status"] == "active"
            ]

            if not dest_pools:
                yield Label(StaticText.NO_OTHER_ACTIVE_POOLS, classes="error-text")
                yield Button(ButtonLabels.CANCEL, id="cancel-btn", variant="default")
            else:
                yield Label(StaticText.DESTINATION_POOL, classes="label-like")
                yield Select(dest_pools, id="dest-pool-select")

                yield Label(StaticText.NEW_VOLUME_NAME, classes="label-like")
                yield Input(value=self.volume_name, id="new-volume-name-input")

                with Horizontal(classes="button-bar"):
                    yield Button(ButtonLabels.MOVE, id="move-btn", variant="primary")
                    yield Button(ButtonLabels.CANCEL, id="cancel-btn", variant="default")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Handle button press events."""
        if event.button.id == "cancel-btn":
            self.dismiss(None)
        elif event.button.id == "move-btn":
            dest_pool_select = self.query_one("#dest-pool-select", Select)
            new_name_input_raw = self.query_one("#new-volume-name-input", Input).value

            try:
                new_name, was_modified = _sanitize_input(new_name_input_raw)
            except ValueError as e:
                self.app.show_error_message(str(e))
                return

            if was_modified:
                self.app.show_success_message(
                    SuccessMessages.INPUT_SANITIZED.format(
                        original_input=new_name_input_raw, sanitized_input=new_name
                    )
                )

            if dest_pool_select.value and new_name:
                self.dismiss({"dest_pool": dest_pool_select.value, "new_name": new_name})
            else:
                self.app.show_error_message(ErrorMessages.DEST_POOL_AND_NAME_REQUIRED)


class AttachVolumeModal(BaseModal[Optional[dict]]):
    """Modal screen for attaching an existing disk file as a storage volume."""

    def __init__(self, is_remote: bool = False) -> None:
        super().__init__()
        self.is_remote = is_remote
        self.detected_format: str | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="attach-volume-dialog"):
            yield Label(StaticText.ATTACH_EXISTING_DISK_AS_VOLUME)
            yield Input(
                placeholder=StaticText.EXISTING_VOLUME_NAME_PLACEHOLDER,
                id="vol-name-input",
                disabled=True,
            )
            with Horizontal():
                yield Input(placeholder=StaticText.DISK_IMAGE_PATH_PLACEHOLDER, id="vol-path-input")
                yield Button(ButtonLabels.BROWSE, id="browse-vol-btn", disabled=self.is_remote)
            with Horizontal():
                yield Button(ButtonLabels.ATTACH, variant="primary", id="attach-btn")
                yield Button(ButtonLabels.CANCEL, variant="default", id="cancel-btn")

    @on(Input.Changed, "#vol-path-input")
    def on_vol_path_input_changed(self, event: Input.Changed) -> None:
        """Handle volume path input changes."""
        if event.value:
            # Set the volume name from the file name
            vol_name_input = self.query_one("#vol-name-input", Input)
            try:
                sanitized_name, was_modified = _sanitize_input(os.path.basename(event.value))
                if was_modified:
                    self.app.show_success_message(
                        SuccessMessages.INPUT_SANITIZED.format(
                            original_input=os.path.basename(event.value),
                            sanitized_input=sanitized_name,
                        )
                    )

                vol_name_input.value = sanitized_name
            except ValueError as e:
                self.app.show_error_message(str(e))
                vol_name_input.value = ""  # Clear if sanitized name is invalid

            # Autodetect format based on extension
            ext = os.path.splitext(event.value)[1].lower()
            if ext == ".qcow2":
                self.detected_format = "qcow2"
            elif ext in [".img", ".raw"]:
                self.detected_format = "raw"
            elif ext == ".iso":
                self.detected_format = "iso"
            else:
                self.detected_format = "raw"  # Default to raw if unknown
        else:
            self.detected_format = None
            self.query_one("#vol-name-input", Input).value = ""

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Handle button press events."""
        if event.button.id == "browse-vol-btn":
            if self.is_remote:
                return
            input_to_update = self.query_one("#vol-path-input", Input)

            def on_file_selected(path: str | None) -> None:
                if path:
                    input_to_update.value = path

            self.app.push_screen(FileSelectionModal(path=input_to_update.value), on_file_selected)
            return

        if event.button.id == "attach-btn":
            name_raw = self.query_one("#vol-name-input", Input).value
            path = self.query_one("#vol-path-input", Input).value
            vol_format = self.detected_format

            try:
                name, was_modified = _sanitize_input(name_raw)
            except ValueError as e:
                self.app.show_error_message(str(e))
                return

            if was_modified:
                self.app.show_success_message(
                    SuccessMessages.INPUT_SANITIZED.format(
                        original_input=name_raw, sanitized_input=name
                    )
                )

            if not name or not path or not vol_format:
                self.app.show_error_message(ErrorMessages.NAME_PATH_FORMAT_REQUIRED)
                return

            self.dismiss({"name": name, "path": path, "format": vol_format})
        elif event.button.id == "cancel-btn":
            self.dismiss(None)
