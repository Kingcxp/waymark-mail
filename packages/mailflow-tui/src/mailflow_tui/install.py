"""Local plugin installer: pick a folder in the directory tree — either a
single plugin folder or a folder holding several independent plugin folders
— and install every plugin found in it."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Any, ClassVar

from mailflow.service import MailFlowService
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.screen import ModalScreen
from textual.widgets import Button, DirectoryTree, Static
from textual.worker import Worker, WorkerCancelled

from mailflow_tui.labels import error_message
from mailflow_tui.widgets import ContentDialog


class InstallScreen(ModalScreen[list[str] | None]):
    """Directory-tree wizard that installs local plugins (single or batch)."""

    BINDINGS: ClassVar[list[Any]] = []

    def __init__(self, service: MailFlowService) -> None:
        super().__init__()
        self._service = service
        self._installing = False
        self._install_worker: Worker[None] | None = None
        self._bindings.bind("escape", "dismiss_modal", self._t("tui.btn_cancel"))

    def _t(self, key: str, **params: Any) -> str:
        return self._service.t(key, **params)

    def compose(self) -> ComposeResult:
        with ContentDialog(id="install-dialog"):
            yield Static(self._t("tui.install_title"), classes="scaffold-title")
            yield Static(self._t("tui.install_pick_folder"), classes="scaffold-hint")
            yield DirectoryTree(Path.cwd(), id="install-tree")
            yield Static("", id="install-status", markup=False)
            with Horizontal(id="install-actions", classes="dialog-footer"):
                yield Button(self._t("tui.btn_install"), id="install-run", variant="success")
                yield Button(self._t("tui.btn_cancel"), id="install-cancel", variant="default")

    def action_dismiss_modal(self) -> None:
        if self._installing:
            self.run_worker(self._cancel_install(), group="install-cancel", exclusive=True)
        else:
            self.dismiss(None)

    async def _cancel_install(self) -> None:
        self.query_one("#install-cancel", Button).disabled = True
        if self._install_worker is not None:
            self._install_worker.cancel()
            with contextlib.suppress(WorkerCancelled):
                await self._install_worker.wait()
        if self.is_mounted:
            self.query_one("#install-status", Static).update(self._t("interface.install_cancelled"))
            self.query_one("#install-cancel", Button).disabled = False

    def on_mount(self) -> None:
        self.query_one("#install-tree", DirectoryTree).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        if button_id == "install-cancel":
            self.action_dismiss_modal()
        elif button_id == "install-run":
            self._run_install()

    def _run_install(self) -> None:
        if self._installing:
            return
        tree = self.query_one("#install-tree", DirectoryTree)
        node = tree.cursor_node
        if node is None or node.data is None:
            self.notify(self._t("tui.install_pick_folder"), severity="error", timeout=6)
            return
        base = Path(node.data.path)
        if base.is_file():
            base = base.parent
        self._installing = True
        self.query_one("#install-run", Button).disabled = True
        self.query_one("#install-status", Static).update(self._t("interface.loading"))
        self._install_worker = self.run_worker(
            self._install(base), group="local-install", exclusive=True, exit_on_error=False
        )

    async def _install(self, base: Path) -> None:
        async def progress(**event: Any) -> None:
            if self.is_mounted:
                self.query_one("#install-status", Static).update(
                    self._t("interface.install_" + event["stage"])
                )

        unsubscribe = self._service.on("plugin.install.progress", progress)
        try:
            await self._service.plugin_install_local(base)
            self.dismiss([])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.query_one("#install-status", Static).update(error_message(self._service, exc))
        finally:
            unsubscribe()
            self._installing = False
            if self.is_mounted:
                self.query_one("#install-run", Button).disabled = False
