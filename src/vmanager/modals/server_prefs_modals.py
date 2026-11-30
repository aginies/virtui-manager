"""
Server pref modal
Main interface
"""
from __future__ import annotations

import os

import libvirt
from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, ScrollableContainer, Vertical
from textual.events import Key
from textual.widgets import Button, DataTable, Label, Static, TabbedContent, TabPane, Tree
from textual.worker import Worker

from .. import storage_manager
from ..constants import (
    ButtonLabels,
    DialogMessages,
    ErrorMessages,
    ServerPrefsConstants,
    StaticText,
    SuccessMessages,
    WarningMessages,
)
from ..libvirt_utils import _find_pool_by_path, get_network_info
from ..network_manager import (
    delete_network,
    get_vms_using_network,
    list_networks,
    set_network_active,
    set_network_autostart,
)
from ..storage_manager import get_running_vms_using_volume, list_storage_volumes
from ..utils import is_remote_connection
from ..vm_queries import get_all_network_usage, get_all_vm_disk_usage, get_all_vm_nvram_usage
from .base_modals import BaseModal
from .disk_pool_modals import (
    AddPoolModal,
    AttachVolumeModal,
    CreateVolumeModal,
    MoveVolumeModal,
    ResizeVolumeModal,
)
from .howto_modals import HowToModal
from .network_modals import AddEditNetworkModal
from .utils_modals import ConfirmationDialog, ProgressModal, _confirm_message
from .xml_modals import XMLDisplayModal


class InUseError(Exception):
    """Signals the volume is held by running VM(s); carries their names."""

    def __init__(self, vm_list: list[str]):
        super().__init__("volume in use")
        self.vm_list = vm_list


class ServerPrefModal(BaseModal[None]):
    """Modal screen for server preferences."""

    def __init__(self, uri: str | None = None) -> None:
        super().__init__()
        self.uri = uri
        self.storage_loaded = False
        self.network_loaded = False
        self.path_to_vm_list = {}
        # Context and modal reference for the in-flight resize worker.
        self._resize_ctx: dict = {}
        self._resize_progress_modal = None
        # Reference to the in-flight move worker's progress modal.
        self._move_progress_modal = None

    def compose(self) -> ComposeResult:
        with Vertical(
            id="server-pref-dialog",
        ):
            yield Label(StaticText.SERVER_PREFERENCES, id="server-pref-title")
            yield Static(classes="button-separator")
            with TabbedContent(id="server-pref-tabs"):
                with TabPane("Network", id="tab-network"):
                    # Network content will be loaded on mount
                    pass
                with TabPane("Storage", id="tab-storage"):
                    # Storage content will be loaded on demand
                    pass

    def on_mount(self) -> None:
        uri_to_connect = self.uri
        if uri_to_connect is None:
            if len(self.app.active_uris) == 0:
                self.app.show_error_message(ErrorMessages.NOT_CONNECTED_TO_ANY_SERVER_PREFS)
                self.dismiss()
                return
            if len(self.app.active_uris) > 1:
                # This should not happen if the app logic uses the server selection modal
                self.app.show_error_message(ErrorMessages.MULTIPLE_SERVERS_ACTIVE_NONE_SELECTED)
                self.dismiss()
                return
            uri_to_connect = self.app.active_uris[0]

        self.conn = self.app.vm_service.connect(uri_to_connect)
        if not self.conn:
            self.app.show_error_message(
                ErrorMessages.FAILED_TO_GET_CONNECTION_PREFS_TEMPLATE.format(uri=uri_to_connect)
            )
            self.dismiss()
            return
        self.is_remote = is_remote_connection(self.conn.getURI())

        # Get server hostname and update the title
        server_hostname = self.conn.getHostname()
        self.query_one("#server-pref-title", Label).update(
            StaticText.SERVER_PREFERENCES_TITLE_TEMPLATE.format(hostname=server_hostname)
        )
        # Load network content by default (first tab)
        self._load_network_content()

    def _load_network_content(self) -> None:
        """Load network tab content."""
        if self.network_loaded:
            return

        network_pane = self.query_one("#tab-network", TabPane)

        # Clear existing content
        network_pane.remove_children()

        # Build network UI
        table = DataTable(id="networks-table", classes="networks-table", cursor_type="row")
        scroll_container = ScrollableContainer(table)

        button_container = Vertical(
            Horizontal(
                Button(
                    ButtonLabels.DE_ACTIVE,
                    id="toggle-net-active-btn",
                    classes="toggle-detail-button",
                    variant="primary",
                    disabled=True,
                    tooltip=ButtonLabels.ACTIVATE_OR_DEACTIVATE_THE_SELECTED_NETWORK,
                ),
                Button(
                    ButtonLabels.AUTOSTART,
                    id="toggle-net-autostart-btn",
                    classes="toggle-detail-button",
                    variant="primary",
                    disabled=True,
                    tooltip=ButtonLabels.ENABLE_OR_DISABLE_AUTOSTART_FOR_THE_SELECTED_NETWORK,
                ),
            ),
            Horizontal(
                Button(
                    ButtonLabels.ADD,
                    id="add-net-btn",
                    variant="success",
                    classes="toggle-detail-button",
                    tooltip=ButtonLabels.ADD_A_NEW_NETWORK,
                ),
                Button(
                    ButtonLabels.EDIT,
                    id="edit-net-btn",
                    variant="success",
                    classes="toggle-detail-button",
                    disabled=True,
                    tooltip=ButtonLabels.EDIT_THE_SELECTED_NETWORK,
                ),
                Button(
                    ButtonLabels.VIEW,
                    id="view-net-btn",
                    variant="success",
                    classes="toggle-detail-button",
                    disabled=True,
                    tooltip=ButtonLabels.VIEW_XML_DETAILS_OF_THE_SELECTED_NETWORK,
                ),
                Button(
                    ButtonLabels.DELETE,
                    id="delete-net-btn",
                    variant="error",
                    classes="toggle-detail-button",
                    disabled=True,
                    tooltip=ButtonLabels.DELETE_THE_SELECTED_NETWORK,
                ),
                Button(
                    ButtonLabels.HELP,
                    id="help-net-btn",
                    variant="success",
                    classes="toggle-detail-button",
                    tooltip=ButtonLabels.SHOW_NETWORK_CONFIGURATION_HELP,
                ),
            ),
            classes="server-pref-button",
        )

        # Mount everything together
        network_pane.mount(scroll_container, button_container)

        # Load data after widgets are mounted
        self.call_after_refresh(self._load_networks)
        self.network_loaded = True

    def _load_storage_content(self) -> None:
        """Load storage tab content."""
        if self.storage_loaded:
            return

        # Prepare disk/nvram/overlay maps for storage (only when loading Storage tab)
        # This is done here to avoid slowing down the initial modal load
        if not self.path_to_vm_list:
            try:
                num_vms = self.conn.numOfDomains() + self.conn.numOfDefinedDomains()
            except libvirt.libvirtError:
                num_vms = 0

            if num_vms > ServerPrefsConstants.DONT_DISPLAY_DISK_USAGE:
                self.app.show_warning_message(
                    WarningMessages.TOO_MANY_VMS_DISK_USAGE_WARNING_TEMPLATE.format(
                        count=ServerPrefsConstants.DONT_DISPLAY_DISK_USAGE
                    )
                )
            else:
                # self.app.show_warning_message(WarningMessages.RUNNING_DISK_USAGE_SCAN_WARNING)
                disk_map = get_all_vm_disk_usage(self.conn)
                nvram_map = get_all_vm_nvram_usage(self.conn)

                # Merge the dictionaries
                self.path_to_vm_list = disk_map.copy()
                for path, vm_names in nvram_map.items():
                    if path in self.path_to_vm_list:
                        # Combine lists and remove duplicates
                        self.path_to_vm_list[path] = list(
                            set(self.path_to_vm_list[path] + vm_names)
                        )
                    else:
                        self.path_to_vm_list[path] = vm_names

        storage_pane = self.query_one("#tab-storage", TabPane)

        # Clear existing content
        storage_pane.remove_children()

        # Build storage UI
        tree = Tree(StaticText.STORAGE_POOLS_LABEL, id="storage-tree")
        scroll_container = ScrollableContainer(tree)

        button_container = Vertical(
            Horizontal(
                Button(
                    ButtonLabels.DE_ACTIVE,
                    id="toggle-active-pool-btn",
                    variant="primary",
                    classes="toggle-detail-button",
                    tooltip=ButtonLabels.ACTIVATE_OR_DEACTIVATE_THE_SELECTED_STORAGE_POOL,
                ),
                Button(
                    ButtonLabels.AUTOSTART,
                    id="toggle-autostart-pool-btn",
                    variant="primary",
                    classes="toggle-detail-button",
                    tooltip=ButtonLabels.ENABLE_OR_DISABLE_AUTOSTART_FOR_THE_SELECTED_STORAGE_POOL,
                ),
                Vertical(
                    Button(
                        ButtonLabels.ADD_POOL,
                        id="add-pool-btn",
                        variant="success",
                        classes="toggle-detail-button",
                        tooltip=ButtonLabels.ADD_A_NEW_STORAGE_POOL,
                    ),
                    Button(
                        ButtonLabels.DELETE_POOL,
                        id="del-pool-btn",
                        variant="error",
                        classes="toggle-detail-button",
                        tooltip=ButtonLabels.DELETE_THE_SELECTED_STORAGE_POOL,
                    ),
                ),
                Vertical(
                    Button(
                        ButtonLabels.NEW_VOLUME,
                        id="add-vol-btn",
                        variant="success",
                        classes="toggle-detail-button",
                        tooltip=ButtonLabels.CREATE_A_NEW_VOLUME_IN_THE_SELECTED_POOL,
                    ),
                    Button(
                        ButtonLabels.ATTACH_VOL,
                        id="attach-vol-btn",
                        variant="success",
                        classes="toggle-detail-button",
                        tooltip=ButtonLabels.ATTACH_AN_EXISTING_DISK_FILE_AS_A_VOLUME,
                    ),
                    Button(
                        ButtonLabels.MOVE_VOLUME,
                        id="move-vol-btn",
                        variant="success",
                        classes="toggle-detail-button",
                        tooltip=ButtonLabels.MOVE_THE_SELECTED_VOLUME_TO_ANOTHER_POOL,
                    ),
                    Button(
                        ButtonLabels.DELETE_VOLUME,
                        id="del-vol-btn",
                        variant="error",
                        classes="toggle-detail-button",
                        tooltip=ButtonLabels.DELETE_THE_SELECTED_VOLUME + " (d)",
                    ),
                    Button(
                        ButtonLabels.RESIZE_VOLUME,
                        id="resize-vol-btn",
                        variant="warning",
                        classes="toggle-detail-button",
                        tooltip=ButtonLabels.RESIZE_THE_SELECTED_VOLUME,
                    ),
                ),
                Vertical(
                    Button(
                        ButtonLabels.VIEW_XML,
                        id="view-storage-xml-btn",
                        variant="primary",
                        classes="toggle-detail-button",
                        tooltip=ButtonLabels.VIEW_XML_DETAILS_OF_THE_SELECTED_POOL_OR_VOLUME,
                    ),
                    Button(
                        ButtonLabels.EDIT_XML,
                        id="edit-pool-xml-btn",
                        variant="primary",
                        classes="toggle-detail-button",
                        tooltip=ButtonLabels.EDIT_XML_OF_THE_SELECTED_POOL,
                    ),
                ),
            ),
            classes="server-pref-button",
        )

        storage_pane.mount(scroll_container, button_container)

        self.call_after_refresh(self._load_storage_pools)
        self.storage_loaded = True

    def _unload_network_content(self) -> None:
        """Remove network tab content."""
        if not self.network_loaded:
            return

        network_pane = self.query_one("#tab-network", TabPane)
        network_pane.remove_children()
        self.network_loaded = False

    def _unload_storage_content(self) -> None:
        """Remove storage tab content."""
        if not self.storage_loaded:
            return

        storage_pane = self.query_one("#tab-storage", TabPane)
        storage_pane.remove_children()
        self.storage_loaded = False

    @on(TabbedContent.TabActivated)
    def on_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        """Handle tab changes to load/unload content dynamically."""
        active_pane = event.pane
        active_tab_id = active_pane.id if active_pane else None

        if active_tab_id == "tab-network":
            # Load network content, unload storage
            self._load_network_content()
            self._unload_storage_content()
        elif active_tab_id == "tab-storage":
            # Load storage content, unload network
            self._load_storage_content()
            self._unload_network_content()

    def _load_storage_pools(
        self, expand_pools: list[str] | None = None, select_pool: str | None = None
    ) -> None:
        """Load storage pools into the tree view."""
        tree: Tree[dict] = self.query_one("#storage-tree")
        tree.clear()
        tree.root.data = {"type": "root"}
        pools = storage_manager.list_storage_pools(self.conn)
        node_to_select = None

        for pool_data in pools:
            try:
                pool_name = pool_data["name"]
                status = pool_data["status"]
                autostart = "autostart" if pool_data["autostart"] else StaticText.NO_AUTOSTART_LABEL
                label = Text.assemble(
                    (pool_name, "bold"),
                    (f" [{status}, {autostart}]", "dim"),
                )
                pool_node = tree.root.add(label, data=pool_data)
                pool_node.data["type"] = "pool"
                # Add a dummy node to make the pool node expandable
                pool_node.add_leaf(StaticText.LOADING_VOLUMES)

                if expand_pools and pool_name in expand_pools:
                    self.app.call_later(pool_node.expand)

                if select_pool and pool_name == select_pool:
                    node_to_select = pool_node
            except libvirt.libvirtError:
                # Handle cases where pool might be listed but inaccessible (e.g. NFS down)
                pool_name = pool_data.get("name", "Unknown")
                label = Text.assemble(
                    (pool_name, "bold"),
                    (StaticText.POOL_UNAVAILABLE_SUFFIX, "bold red"),
                )
                pool_node = tree.root.add(label, data=pool_data)
                pool_node.data["type"] = "pool"
                pool_node.add_leaf(StaticText.POOL_UNAVAILABLE_LABEL)

        # Select the specified pool, or select root "Storage Pools" node by default
        if node_to_select:
            self.app.call_later(tree.select_node, node_to_select)
        elif not select_pool:
            # Auto-select the root "Storage Pools" node by default
            self.app.call_later(tree.select_node, tree.root)

    def _load_networks(self):
        table = self.query_one("#networks-table", DataTable)

        if not table.columns:
            table.add_column("Name", key="name")
            table.add_column("Mode", key="mode")
            table.add_column("Active", key="active")
            table.add_column("Autostart", key="autostart")
            table.add_column(StaticText.USED_BY_COLUMN, key="used_by")

        table.clear()

        # self.app.show_warning_message(WarningMessages.RUNNING_NETWORK_USAGE_SCAN_WARNING)
        network_usage = get_all_network_usage(self.conn)
        self.networks_list = list_networks(self.conn)

        for net in self.networks_list:
            vm_list = network_usage.get(net["name"], [])
            vms_text = (
                Text(", ".join(vm_list), style="italic magenta")
                if vm_list
                else Text(StaticText.NOT_IN_USE, style="dim")
            )
            active_text = (
                Text("✔", style="bold green") if net["active"] else Text("✘", style="bold red")
            )
            autostart_text = (
                Text("✔", style="bold green") if net["autostart"] else Text("✘", style="bold red")
            )

            table.add_row(
                Text(net["name"], style="bold"),
                net["mode"],
                active_text,
                autostart_text,
                vms_text,
                key=net["name"],
            )

    @on(Tree.NodeExpanded)
    async def on_tree_node_expanded(self, event: Tree.NodeExpanded) -> None:
        """Load child nodes when a node is expanded."""
        node = event.node
        node_data = node.data
        if not node_data or node_data.get("type") != "pool":
            return

        # If it's the first time expanding, the only child is the dummy "Loading..."
        if len(node.children) == 1 and node.children[0].data is None:
            node.remove_children()
            pool = node_data.get("pool")
            # Check cached status instead of calling pool.isActive() to avoid blocking
            if pool and node_data.get("status") == "active":
                volumes = storage_manager.list_storage_volumes(pool)
                for vol_data in volumes:
                    vol_name = vol_data["name"]
                    vol_path = vol_data["volume"].path()
                    capacity_gb = round(vol_data["capacity"] / (1024**3), 2)

                    vm_names = self.path_to_vm_list.get(vol_path, [])
                    parts = [
                        (vol_name, "bold"),
                        (StaticText.VOLUME_SIZE_TEMPLATE.format(size=capacity_gb), "yellow"),
                    ]
                    if vm_names:
                        parts.append(
                            (
                                StaticText.IN_USE_BY_TEMPLATE.format(vms=", ".join(vm_names)),
                                "italic magenta",
                            )
                        )

                    label = Text.assemble(*parts)
                    child_node = node.add(label, data=vol_data)
                    child_node.data["type"] = "volume"
                    child_node.allow_expand = False
            else:
                # Handle case where pool is not active
                node.add_leaf(StaticText.POOL_NOT_ACTIVE)

    @on(Tree.NodeSelected)
    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        """Handle node selection to enable/disable buttons."""
        node = event.node
        node_data = node.data if node else None

        is_pool = bool(node_data and node_data.get("type") == "pool")
        is_volume = bool(node_data and node_data.get("type") == "volume")

        toggle_active_btn = self.query_one("#toggle-active-pool-btn")
        toggle_autostart_btn = self.query_one("#toggle-autostart-pool-btn")
        del_pool_btn = self.query_one("#del-pool-btn")
        add_pool_btn = self.query_one("#add-pool-btn")

        toggle_active_btn.display = is_pool
        toggle_autostart_btn.display = is_pool
        del_pool_btn.display = is_pool
        add_pool_btn.display = not is_volume

        self.query_one("#del-vol-btn").display = is_volume
        self.query_one("#move-vol-btn").display = is_volume
        self.query_one("#resize-vol-btn").display = is_volume
        self.query_one("#view-storage-xml-btn").display = is_pool or is_volume
        self.query_one("#edit-pool-xml-btn").display = is_pool

        if is_pool:
            is_active = node_data.get("status") == "active"
            has_autostart = node_data.get("autostart", False)
            toggle_active_btn.label = "Deactivate" if is_active else "Activate"
            toggle_autostart_btn.label = (
                StaticText.AUTOSTART_OFF if has_autostart else StaticText.AUTOSTART_ON
            )

        self.query_one("#add-vol-btn").display = is_pool and is_active
        self.query_one("#attach-vol-btn").display = is_pool and is_active

    @on(Button.Pressed, "#view-storage-xml-btn")
    def on_view_storage_xml_button_pressed(self, event: Button.Pressed) -> None:
        """Handle the View XML button press to show pool/volume XML."""
        tree: Tree[dict] = self.query_one("#storage-tree")
        if not tree.cursor_node or not tree.cursor_node.data:
            return

        node_data = tree.cursor_node.data
        node_type = node_data.get("type")

        target_obj = None
        if node_type == "pool":
            target_obj = node_data.get("pool")
        elif node_type == "volume":
            target_obj = node_data.get("volume")
        else:
            return

        if not target_obj:
            self.app.show_error_message(ErrorMessages.COULD_NOT_FIND_OBJECT_XML)
            return

        try:
            xml_content = target_obj.XMLDesc(0)
            self.app.push_screen(
                XMLDisplayModal(xml_content, read_only=True, vm_name=target_obj.name())
            )
        except libvirt.libvirtError as e:
            self.app.show_error_message(
                ErrorMessages.ERROR_GETTING_XML_FOR_TYPE_TEMPLATE.format(
                    obj_type=node_type, error=e
                )
            )

    @on(Button.Pressed, "#edit-pool-xml-btn")
    def on_edit_pool_xml_button_pressed(self, event: Button.Pressed) -> None:
        """Handle the Edit Pool XML button press."""
        tree: Tree[dict] = self.query_one("#storage-tree")
        if not tree.cursor_node or not tree.cursor_node.data:
            return

        node_data = tree.cursor_node.data
        if node_data.get("type") != "pool":
            return

        pool = node_data.get("pool")
        if not pool:
            self.app.show_error_message(ErrorMessages.COULD_NOT_FIND_POOL_EDIT)
            return

        if node_data.get("status") == "active":
            self.app.show_error_message(ErrorMessages.POOL_MUST_BE_INACTIVE_FOR_XML_EDIT)
            return

        def on_edit_confirm(confirmed: bool) -> None:
            if not confirmed:
                return

            try:
                xml_content = pool.XMLDesc(0)
            except libvirt.libvirtError as e:
                self.app.show_error_message(
                    ErrorMessages.ERROR_GETTING_XML_FOR_POOL_TEMPLATE.format(error=e)
                )
                return

            def on_xml_save(new_xml: str | None) -> None:
                if new_xml is None:
                    return  # User cancelled

                try:
                    # Redefine the pool with the new XML
                    self.conn.storagePoolDefineXML(new_xml, 0)
                    self.app.show_success_message(
                        SuccessMessages.STORAGE_POOL_UPDATED_SUCCESSFULLY_TEMPLATE.format(
                            pool_name=pool.name()
                        )
                    )
                    storage_manager.list_storage_pools.cache_clear()
                    self._load_storage_pools()  # Refresh the tree
                except libvirt.libvirtError as e:
                    self.app.show_error_message(
                        ErrorMessages.ERROR_UPDATING_POOL_XML_TEMPLATE.format(error=e)
                    )
                except Exception as e:
                    self.app.show_error_message(
                        ErrorMessages.ERROR_TRUNCATED_TEMPLATE.format(
                            type=type(e).__name__, message=str(e)[:200]
                        )
                    )

            self.app.push_screen(
                XMLDisplayModal(xml_content, read_only=False, vm_name=pool.name()), on_xml_save
            )

        warning_message = ErrorMessages.EDIT_POOL_XML_WARNING
        self.app.push_screen(ConfirmationDialog(_confirm_message(warning_message)), on_edit_confirm)

    @on(Button.Pressed, "#toggle-active-pool-btn")
    def on_toggle_active_pool_button_pressed(self, event: Button.Pressed) -> None:
        """Handle pool activation/deactivation."""
        tree: Tree[dict] = self.query_one("#storage-tree")
        if not tree.cursor_node or not tree.cursor_node.data:
            return

        node_data = tree.cursor_node.data
        if node_data.get("type") != "pool":
            return

        pool = node_data.get("pool")
        pool_name = node_data.get("name")
        is_active = node_data.get("status") == "active"
        try:
            storage_manager.set_pool_active(pool, not is_active)
            status = "inactive" if is_active else "active"
            self.app.show_success_message(
                SuccessMessages.POOL_ACTIVATION_CHANGE_TEMPLATE.format(
                    pool_name=pool.name(), status=status
                )
            )
            node_data["status"] = "inactive" if is_active else "active"
            storage_manager.list_storage_pools.cache_clear()
            self._load_storage_pools(select_pool=pool_name)  # Refresh the tree
        except Exception as e:
            self.app.show_error_message(
                ErrorMessages.ERROR_TOGGLE_POOL_ACTIVE_TEMPLATE.format(error=e)
            )

    @on(Button.Pressed, "#toggle-autostart-pool-btn")
    def on_toggle_autostart_pool_button_pressed(self, event: Button.Pressed) -> None:
        """Handle pool autostart toggling."""
        tree: Tree[dict] = self.query_one("#storage-tree")
        if not tree.cursor_node or not tree.cursor_node.data:
            return

        node_data = tree.cursor_node.data
        if node_data.get("type") != "pool":
            return

        pool = node_data.get("pool")
        pool_name = node_data.get("name")
        has_autostart = node_data.get("autostart", False)
        try:
            storage_manager.set_pool_autostart(pool, not has_autostart)
            status = "off" if has_autostart else "on"
            self.app.show_success_message(
                SuccessMessages.POOL_AUTOSTART_CHANGE_TEMPLATE.format(
                    pool_name=pool.name(), status=status
                )
            )
            node_data["autostart"] = not has_autostart
            storage_manager.list_storage_pools.cache_clear()
            self._load_storage_pools(select_pool=pool_name)  # Refresh the tree
        except Exception as e:
            self.app.show_error_message(
                ErrorMessages.ERROR_TOGGLE_POOL_AUTOSTART_TEMPLATE.format(error=e)
            )

    @on(Button.Pressed, "#add-vol-btn")
    def on_add_volume_button_pressed(self, event: Button.Pressed) -> None:
        tree: Tree[dict] = self.query_one("#storage-tree")
        if not tree.cursor_node or not tree.cursor_node.data:
            return

        node_data = tree.cursor_node.data
        if node_data.get("type") != "pool":
            return

        pool = node_data.get("pool")
        pool_node = tree.cursor_node

        def on_create(result: dict | None) -> None:
            if result:
                try:
                    storage_manager.create_volume(
                        pool, result["name"], result["size_gb"], result["format"]
                    )
                    self.app.show_success_message(
                        SuccessMessages.VOLUME_CREATED_SUCCESSFULLY_TEMPLATE.format(
                            name=result["name"], size_gb=result["size_gb"], format=result["format"]
                        )
                    )
                    storage_manager.list_storage_volumes.cache_clear()
                    pool_node.add_leaf(result["name"])

                except Exception as e:
                    self.app.show_error_message(str(e))

        self.app.push_screen(CreateVolumeModal(), on_create)

    @on(Button.Pressed, "#attach-vol-btn")
    def on_attach_volume_button_pressed(self, event: Button.Pressed) -> None:
        def on_attach(result: dict | None) -> None:
            if not result:
                return

            volume_path = result.get("path")
            if not volume_path or (not self.is_remote and not os.path.exists(volume_path)):
                self.app.show_error_message(
                    ErrorMessages.INVALID_OR_NON_EXISTENT_PATH_TEMPLATE.format(path=volume_path)
                )
                return

            volume_dir = os.path.dirname(volume_path)
            existing_pool = _find_pool_by_path(self.conn, volume_dir)

            if existing_pool:
                try:
                    existing_pool.refresh(0)
                    storage_manager.list_storage_volumes.cache_clear()
                    self.app.show_success_message(
                        SuccessMessages.POOL_MANAGED_BY_EXISTING_POOL_TEMPLATE.format(
                            pool_name=existing_pool.name()
                        )
                    )
                except libvirt.libvirtError as e:
                    self.app.show_error_message(
                        ErrorMessages.ERROR_REFRESHING_POOL_TEMPLATE.format(error=e)
                    )

                self._load_storage_pools(expand_pools=[existing_pool.name()])
                return

            new_pool_name = f"pool_{os.path.basename(volume_dir)}".replace(" ", "_").replace(
                ".", "_"
            )

            def on_confirm_create(confirmed: bool) -> None:
                if confirmed:
                    try:
                        storage_manager.create_storage_pool(
                            self.conn, new_pool_name, "dir", volume_dir
                        )
                        self.app.show_success_message(
                            SuccessMessages.STORAGE_POOL_CREATED_TEMPLATE.format(name=new_pool_name)
                        )
                        storage_manager.list_storage_pools.cache_clear()
                        self._load_storage_pools(expand_pools=[new_pool_name])
                    except Exception as e:
                        self.app.show_error_message(
                            ErrorMessages.ERROR_CREATING_STORAGE_POOL_FOR_DIR_TEMPLATE.format(
                                error=e
                            )
                        )

            self.app.push_screen(
                ConfirmationDialog(
                    _confirm_message(
                        ErrorMessages.NO_POOL_FOR_DIRECTORY_CONFIRM_TEMPLATE.format(
                            directory=volume_dir, pool_name=new_pool_name
                        )
                    )
                ),
                on_confirm_create,
            )

        self.app.push_screen(AttachVolumeModal(is_remote=self.is_remote), on_attach)

    @on(Button.Pressed, "#add-pool-btn")
    def on_add_pool_button_pressed(self, event: Button.Pressed) -> None:
        def on_create(success: bool | None) -> None:
            if success:
                storage_manager.list_storage_pools.cache_clear()
                self._load_storage_pools()

        self.app.push_screen(AddPoolModal(self.conn, is_remote=self.is_remote), on_create)

    @on(Button.Pressed, "#del-pool-btn")
    def on_delete_pool_button_pressed(self, event: Button.Pressed) -> None:
        tree: Tree[dict] = self.query_one("#storage-tree")
        if not tree.cursor_node or not tree.cursor_node.data:
            return

        node_data = tree.cursor_node.data
        if node_data.get("type") != "pool":
            return

        pool_name = node_data.get("name")
        pool = node_data.get("pool")

        def on_confirm(confirmed: bool) -> None:
            if confirmed:
                try:
                    storage_manager.delete_storage_pool(pool)
                    self.app.show_success_message(
                        SuccessMessages.STORAGE_POOL_DELETED_SUCCESSFULLY_TEMPLATE.format(
                            pool_name=pool_name
                        )
                    )
                    storage_manager.list_storage_pools.cache_clear()
                    self._load_storage_pools()  # Refresh the tree
                except Exception as e:
                    self.app.show_error_message(
                        ErrorMessages.ERROR_TRUNCATED_TEMPLATE.format(
                            type=type(e).__name__, message=str(e)[:200]
                        )
                    )

        self.app.push_screen(
            ConfirmationDialog(
                _confirm_message(
                    ErrorMessages.DELETE_STORAGE_POOL_CONFIRMATION_TEMPLATE.format(
                        pool_name=pool_name
                    )
                )
            ),
            on_confirm,
        )

    @on(Button.Pressed, "#del-vol-btn")
    def on_delete_volume_button_pressed(self, event: Button.Pressed) -> None:
        tree: Tree[dict] = self.query_one("#storage-tree")
        if not tree.cursor_node or not tree.cursor_node.data:
            return

        node_data = tree.cursor_node.data
        if node_data.get("type") != "volume":
            return

        vol_name = node_data.get("name")
        vol = node_data.get("volume")

        def on_confirm(confirmed: bool) -> None:
            if confirmed:
                try:
                    storage_manager.delete_volume(vol)
                    self.app.show_success_message(
                        SuccessMessages.VOLUME_DELETED_SUCCESSFULLY_TEMPLATE.format(
                            volume_name=vol_name
                        )
                    )
                    # Clear the cache to force a refresh
                    list_storage_volumes.cache_clear()
                    # Refresh the parent node
                    parent_node = tree.cursor_node.parent
                    tree.cursor_node.remove()
                    if parent_node and not parent_node.children:
                        parent_node.add_leaf(StaticText.NO_VOLUMES)

                except Exception as e:
                    self.app.show_error_message(
                        ErrorMessages.ERROR_TRUNCATED_TEMPLATE.format(
                            type=type(e).__name__, message=str(e)[:200]
                        )
                    )

        self.app.push_screen(
            ConfirmationDialog(
                _confirm_message(
                    DialogMessages.DELETE_VOLUME_CONFIRMATION_TEMPLATE.format(vol_name=vol_name)
                )
            ),
            on_confirm,
        )

    @on(Button.Pressed, "#resize-vol-btn")
    def on_resize_volume_button_pressed(self, event: Button.Pressed) -> None:
        tree: Tree[dict] = self.query_one("#storage-tree")
        if not tree.cursor_node or not tree.cursor_node.data:
            return

        node_data = tree.cursor_node.data
        if node_data.get("type") != "volume":
            return

        vol = node_data.get("volume")
        vol_name = node_data.get("name")
        # capacity is already cached in node_data -> no libvirt call here
        current_size_gb = round(node_data.get("capacity", 0) / (1024**3), 2)
        pool_node = tree.cursor_node.parent
        pool_name = pool_node.data.get("name") if pool_node and pool_node.data else None
        pool_obj = pool_node.data.get("pool") if pool_node and pool_node.data else None

        def on_resize(new_size_gb: int | None) -> None:
            if not new_size_gb:
                return

            # Stash context for the worker-completion callback (UI thread).
            self._resize_ctx = {
                "pool_name": pool_name,
                "vol_name": vol_name,
                "new_size_gb": new_size_gb,
            }

            progress_modal = ProgressModal(
                title=StaticText.RESIZE_VOLUME_TITLE.format(volume_name=vol_name)
            )
            self._resize_progress_modal = progress_modal
            self.app.push_screen(progress_modal)

            def log_step(message: str) -> None:
                self.app.call_from_thread(progress_modal.add_log, message)

            def do_resize():
                """Runs entirely in a worker thread - no UI-thread blocking."""
                try:
                    # Path lookup + running-VM guard happen off the UI thread.
                    log_step(StaticText.RESIZE_LOG_CHECKING_USAGE)
                    vol_path = vol.path()
                    running_vms = get_running_vms_using_volume(self.conn, vol_path, vol_name)
                    if running_vms:
                        return InUseError(running_vms)

                    log_step(
                        StaticText.RESIZE_LOG_GROWING_TEMPLATE.format(
                            volume_name=vol_name, new_size=new_size_gb
                        )
                    )
                    storage_manager.resize_volume(vol, new_size_gb, pool=pool_obj)
                    self.app.call_from_thread(progress_modal.update_progress, 100)
                    log_step(StaticText.RESIZE_LOG_DONE)
                    return {
                        "message": SuccessMessages.VOLUME_RESIZED_SUCCESSFULLY_TEMPLATE.format(
                            volume_name=vol_name, new_size=new_size_gb
                        )
                    }
                except Exception as e:  # noqa: BLE001
                    return e

            self.run_worker(
                do_resize,
                name="resize_volume_worker",
                group="storage-resize",
                exclusive=True,
                thread=True,
            )

        self.app.push_screen(ResizeVolumeModal(vol_name, current_size_gb), on_resize)

    @on(Worker.StateChanged)
    def on_resize_volume_worker_done(self, event: Worker.StateChanged) -> None:
        if event.worker.name != "resize_volume_worker":
            return
        if event.worker.state not in ("SUCCESS", "ERROR"):
            return

        ctx = self._resize_ctx
        pool_name = ctx.get("pool_name")
        vol_name = ctx.get("vol_name", "")

        # Only pop our own progress modal; never whatever happens to be on top.
        progress_modal = self._resize_progress_modal
        if progress_modal is not None and self.app.screen is progress_modal:
            self.app.pop_screen()
        self._resize_progress_modal = None

        if event.worker.state == "SUCCESS":
            result = event.worker.result
            if isinstance(result, InUseError):
                self.app.show_error_message(
                    ErrorMessages.RESIZE_VOLUME_IN_USE_BY_RUNNING_VM_TEMPLATE.format(
                        volume_name=vol_name, vm_list=", ".join(result.vm_list)
                    )
                )
            elif isinstance(result, Exception):
                self.app.show_error_message(
                    ErrorMessages.ERROR_RESIZING_VOLUME_TEMPLATE.format(
                        volume_name=vol_name, error=result
                    )
                )
            else:
                self.app.show_success_message(result["message"])
                storage_manager.list_storage_volumes.cache_clear()
                storage_manager.list_storage_pools.cache_clear()
            self._load_storage_pools(
                expand_pools=[pool_name] if pool_name else None, select_pool=pool_name
            )
        elif event.worker.state == "ERROR":
            self.app.show_error_message(
                ErrorMessages.ERROR_RESIZING_VOLUME_TEMPLATE.format(
                    volume_name=vol_name, error=event.worker.error
                )
            )
            self._load_storage_pools()

    def on_key(self, event: Key) -> None:
        """Handle keyboard shortcuts in the Storage tab."""
        # Check if we're on the Storage tab
        tabbed_content = self.query_one(TabbedContent)
        if tabbed_content.active != "tab-storage":
            return

        # Handle 'd' key for delete volume
        if event.key == "d":
            tree: Tree[dict] = self.query_one("#storage-tree")
            if not tree.cursor_node or not tree.cursor_node.data:
                return

            node_data = tree.cursor_node.data
            if node_data.get("type") == "volume":
                # Call the existing delete volume logic
                self.on_delete_volume_button_pressed(event)
                event.prevent_default()

    @on(Button.Pressed, "#move-vol-btn")
    def on_move_volume_button_pressed(self, event: Button.Pressed) -> None:
        tree: Tree[dict] = self.query_one("#storage-tree")
        if not tree.cursor_node or not tree.cursor_node.data:
            return

        node_data = tree.cursor_node.data
        if node_data.get("type") != "volume":
            return

        volume_name = node_data.get("name")
        if not tree.cursor_node.parent or not tree.cursor_node.parent.data:
            self.app.show_error_message(ErrorMessages.COULD_NOT_DETERMINE_SOURCE_POOL)
            return
        source_pool_name = tree.cursor_node.parent.data.get("name")

        def on_move(result: dict | None) -> None:
            if not result:
                return

            dest_pool_name = result["dest_pool"]
            new_volume_name = result["new_name"]

            progress_modal = ProgressModal(
                title=StaticText.MOVING_VOLUME_TEMPLATE.format(volume_name=volume_name)
            )
            self._move_progress_modal = progress_modal
            self.app.push_screen(progress_modal)

            def progress_callback(progress: float):
                self.app.call_from_thread(progress_modal.update_progress, progress=progress)

            def log_callback(message: str):
                self.app.call_from_thread(progress_modal.add_log, message)

            def find_node_by_label(tree, label_text):
                """Find a node in the tree by its label."""

                def search_node(node):
                    # Check if current node's label matches
                    if str(node.label) == label_text:
                        return node
                    # Search in children recursively.
                    # Initialise to None
                    result = None
                    for child in node.children:
                        result = search_node(child)
                        if result:
                            break
                    return result

                return search_node(tree.root)

            def do_move():
                try:
                    updated_vms = storage_manager.move_volume(
                        self.conn,
                        source_pool_name,
                        dest_pool_name,
                        volume_name,
                        new_volume_name,
                        progress_callback=progress_callback,
                        log_callback=log_callback,
                    )
                    # Refresh the parent node
                    parent_node = tree.cursor_node.parent
                    tree.cursor_node.remove()
                    if parent_node and not parent_node.children:
                        parent_node.add_leaf(StaticText.NO_VOLUMES)
                    target_node = find_node_by_label(tree, dest_pool_name)
                    target_node.add_leaf(new_volume_name)
                    self._load_storage_pools()

                    return {
                        "message": SuccessMessages.VOLUME_MOVED_SUCCESSFULLY_TEMPLATE.format(
                            volume_name=volume_name, dest_pool_name=dest_pool_name
                        ),
                        "source_pool": source_pool_name,
                        "dest_pool": dest_pool_name,
                        "updated_vms": updated_vms,
                    }
                except Exception as e:
                    return e

            self.run_worker(
                do_move,
                name="move_volume_worker",
                group="storage-move",
                exclusive=True,
                thread=True,
            )

        self.app.push_screen(MoveVolumeModal(self.conn, source_pool_name, volume_name), on_move)

    @on(Worker.StateChanged)
    def on_move_volume_worker_done(self, event: Worker.StateChanged) -> None:
        """Called when the move volume worker is done."""
        if event.worker.name != "move_volume_worker":
            return

        # We only care about terminal states
        if event.worker.state not in ("SUCCESS", "ERROR"):
            return

        # Only pop our own progress modal; never whatever happens to be on top.
        progress_modal = self._move_progress_modal
        if progress_modal is not None and self.app.screen is progress_modal:
            self.app.pop_screen()
        self._move_progress_modal = None
        tree: Tree[dict] = self.query_one("#storage-tree")

        if event.worker.state == "SUCCESS":
            result = event.worker.result
            if isinstance(result, Exception):
                self.app.show_error_message(str(result))
                self._load_storage_pools()
            else:
                self.app.show_success_message(result["message"])
                storage_manager.list_storage_volumes.cache_clear()
                # Refresh the parent node
                parent_node = tree.cursor_node.parent
                tree.cursor_node.remove()
                if parent_node and not parent_node.children:
                    parent_node.add_leaf(StaticText.NO_VOLUMES)

                updated_vms = result.get("updated_vms", [])
                if updated_vms:
                    vm_list = ", ".join(updated_vms)
                    self.app.show_success_message(
                        SuccessMessages.UPDATED_VM_CONFIGURATIONS_TEMPLATE.format(vm_list=vm_list)
                    )
                self._load_storage_pools(expand_pools=[result["source_pool"], result["dest_pool"]])
        elif event.worker.state == "ERROR":
            self.app.show_error_message(
                ErrorMessages.MOVE_OPERATION_FAILED_TEMPLATE.format(error=event.worker.error)
            )
            self._load_storage_pools()

    @on(DataTable.RowSelected, "#networks-table")
    def on_network_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self.query_one("#view-net-btn").disabled = False
        self.query_one("#delete-net-btn").disabled = False
        self.query_one("#edit-net-btn").disabled = False

        toggle_active_btn = self.query_one("#toggle-net-active-btn")
        toggle_autostart_btn = self.query_one("#toggle-net-autostart-btn")
        toggle_active_btn.disabled = False
        toggle_autostart_btn.disabled = False

        selected_net_name = event.row_key.value
        net_info = next(
            (net for net in self.networks_list if net["name"] == selected_net_name), None
        )
        if net_info:
            toggle_active_btn.label = "Deactivate" if net_info["active"] else "Activate"
            toggle_autostart_btn.label = (
                StaticText.AUTOSTART_OFF if net_info["autostart"] else StaticText.AUTOSTART_ON
            )

    @on(Button.Pressed, "#toggle-net-active-btn")
    def on_toggle_net_active_pressed(self, event: Button.Pressed) -> None:
        table = self.query_one("#networks-table", DataTable)
        if not table.cursor_coordinate:
            return

        row_key, _ = table.coordinate_to_cell_key(table.cursor_coordinate)
        net_name = row_key.value
        net_info = next((net for net in self.networks_list if net["name"] == net_name), None)

        if net_info:
            try:
                set_network_active(self.conn, net_name, not net_info["active"])
                status = "inactive" if net_info["active"] else "active"
                self.app.show_success_message(
                    SuccessMessages.NETWORK_ACTIVATION_CHANGE_TEMPLATE.format(
                        net_name=net_name, status=status
                    )
                )
                list_networks.cache_clear()
                self._load_networks()
            except Exception as e:
                self.app.show_error_message(
                    ErrorMessages.ERROR_TRUNCATED_TEMPLATE.format(
                        type=type(e).__name__, message=str(e)[:200]
                    )
                )

    @on(Button.Pressed, "#toggle-net-autostart-btn")
    def on_toggle_net_autostart_pressed(self, event: Button.Pressed) -> None:
        table = self.query_one("#networks-table", DataTable)
        if not table.cursor_coordinate:
            return

        row_key, _ = table.coordinate_to_cell_key(table.cursor_coordinate)
        net_name = row_key.value
        net_info = next((net for net in self.networks_list if net["name"] == net_name), None)

        if net_info:
            try:
                set_network_autostart(self.conn, net_name, not net_info["autostart"])
                status = "off" if net_info["autostart"] else "on"
                self.app.show_success_message(
                    SuccessMessages.NETWORK_AUTOSTART_CHANGE_TEMPLATE.format(
                        net_name=net_name, status=status
                    )
                )
                list_networks.cache_clear()
                self._load_networks()
            except Exception as e:
                self.app.show_error_message(
                    ErrorMessages.ERROR_TRUNCATED_TEMPLATE.format(
                        type=type(e).__name__, message=str(e)[:200]
                    )
                )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close-btn":
            self.dismiss(None)
        elif event.button.id == "view-net-btn":
            table = self.query_one("#networks-table", DataTable)
            if not table.cursor_coordinate:
                return

            row_key, _ = table.coordinate_to_cell_key(table.cursor_coordinate)
            network_name = row_key.value
            try:
                conn = self.conn
                if conn is None:
                    self.app.show_error_message(ErrorMessages.NOT_CONNECTED_TO_LIBVIRT)
                    return
                net = conn.networkLookupByName(network_name)
                network_xml = net.XMLDesc(0)
                self.app.push_screen(
                    XMLDisplayModal(network_xml, read_only=True, vm_name=network_name)
                )
            except libvirt.libvirtError as e:
                self.app.show_error_message(
                    ErrorMessages.ERROR_GETTING_NETWORK_XML_TEMPLATE.format(error=e)
                )
            except Exception as e:
                self.app.show_error_message(
                    ErrorMessages.ERROR_TRUNCATED_TEMPLATE.format(
                        type=type(e).__name__, message=str(e)[:200]
                    )
                )

        elif event.button.id == "edit-net-btn":
            table = self.query_one("#networks-table", DataTable)
            if not table.cursor_coordinate:
                return

            row_key, _ = table.coordinate_to_cell_key(table.cursor_coordinate)
            network_name = row_key.value

            network_info = get_network_info(self.conn, network_name)
            if not network_info:
                self.app.show_error_message(
                    ErrorMessages.COULD_NOT_RETRIEVE_NETWORK_INFO_TEMPLATE.format(
                        network_name=network_name
                    )
                )
                return

            def on_create(success: bool):
                if success:
                    list_networks.cache_clear()
                    self._load_networks()

            self.app.push_screen(
                AddEditNetworkModal(self.conn, network_info=network_info), on_create
            )

        elif event.button.id == "add-net-btn":

            def on_create(success: bool):
                if success:
                    list_networks.cache_clear()
                    self._load_networks()

            self.app.push_screen(AddEditNetworkModal(self.conn), on_create)

        elif event.button.id == "delete-net-btn":
            table = self.query_one("#networks-table", DataTable)
            if not table.cursor_coordinate:
                return

            row_key, _ = table.coordinate_to_cell_key(table.cursor_coordinate)
            network_name = row_key.value
            vms_using_network = get_vms_using_network(self.conn, network_name)

            confirm_message = ErrorMessages.DELETE_NETWORK_CONFIRM_TEMPLATE.format(
                network_name=network_name
            )
            if vms_using_network:
                vm_list = ", ".join(vms_using_network)
                confirm_message += ErrorMessages.NETWORK_IN_USE_WARNING_TEMPLATE.format(
                    vm_list=vm_list
                )

            def on_confirm(confirmed: bool) -> None:
                if confirmed:
                    try:
                        delete_network(self.conn, network_name)
                        self.app.show_success_message(
                            SuccessMessages.NETWORK_DELETED_SUCCESSFULLY_TEMPLATE.format(
                                network_name=network_name
                            )
                        )
                        list_networks.cache_clear()
                        self._load_networks()
                    except Exception as e:
                        self.app.show_error_message(
                            ErrorMessages.ERROR_DELETING_NETWORK_TEMPLATE.format(
                                network_name=network_name, error=e
                            )
                        )

            self.app.push_screen(ConfirmationDialog(_confirm_message(confirm_message)), on_confirm)

        elif event.button.id == "help-net-btn":
            self.app.push_screen(HowToModal("network"))
