"""First-launch theme choice shown before the main TUI tabs."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, ClassVar

from mailflow.themes import TERMINAL_THEME, builtin_themes
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.dom import DOMNode
from textual.screen import Screen
from textual.widgets import Button, Collapsible, Select, Static

from mailflow_tui.pickers import AssistedInput
from mailflow_tui.widgets import ContentDialog, Input, SafeSelect

VSCODE_DARK_THEME = "vscode-dark-modern"
VSCODE_LIGHT_THEME = "vscode-light-modern"

_CHOICES: dict[str, str | None] = {
    "theme-dark": VSCODE_DARK_THEME,
    "theme-light": VSCODE_LIGHT_THEME,
    "theme-auto": TERMINAL_THEME,
    "theme-current": None,
}


class ThemeWelcomeScreen(Screen[str | None]):
    AUTO_FOCUS = "#theme-dark"
    BINDINGS: ClassVar[list[Any]] = [("escape", "keep_current", "")]

    DEFAULT_CSS = """
    ThemeWelcomeScreen {
        align: center middle;
        background: $background;
    }
    #theme-welcome {
        width: 96%;
        max-width: 88;
        height: auto;
        max-height: 100%;
        overflow-y: auto;
        border: round $border;
        background: $surface;
        padding: 1 2;
    }
    #theme-welcome-title {
        text-style: bold;
        color: $text;
        margin-bottom: 1;
    }
    #theme-welcome-description {
        color: $text-muted;
        margin-bottom: 1;
    }
    .theme-choice {
        height: auto;
        min-height: 3;
        margin-bottom: 0;
        border-bottom: solid $border-blurred;
    }
    .theme-choice-preview {
        width: 8;
        height: 3;
        content-align: center middle;
        margin-right: 1;
    }
    .theme-choice-copy {
        width: 1fr;
        height: auto;
        margin-right: 1;
    }
    .theme-choice-title {
        text-style: bold;
        color: $text;
    }
    .theme-choice-description {
        color: $text-muted;
    }
    .theme-choice Button {
        width: 16;
        height: 3;
        margin: 0;
    }
    #theme-welcome > .dialog-footer { height: 3; padding: 0; }
    #theme-current {
        width: 100%;
        margin-top: 0;
    }
    """

    def __init__(
        self,
        t: Callable[[str], str],
        *,
        current_theme: str,
        on_preview: Callable[[str | None], None],
        service: Any = None,
        on_settings: Callable[[dict[str, str]], None] | None = None,
    ) -> None:
        super().__init__()
        self._t = t
        self._current_theme = current_theme
        self._on_preview = on_preview
        self._service, self._on_settings = service, on_settings

    def compose(self) -> ComposeResult:
        dark_preview = Text()
        dark_palette = builtin_themes()[VSCODE_DARK_THEME].palette()
        dark_preview.append("● ", style=dark_palette["blue"])
        dark_preview.append("● ", style=dark_palette["yellow"])
        dark_preview.append("●", style=dark_palette["green"])
        light_preview = Text()
        light_palette = builtin_themes()[VSCODE_LIGHT_THEME].palette()
        light_preview.append("● ", style=light_palette["blue"])
        light_preview.append("● ", style=light_palette["red"])
        light_preview.append("●", style=light_palette["green"])
        auto_preview = Text()
        auto_preview.append("◐ ", style=dark_palette["blue"])
        auto_preview.append("◑ ", style=light_palette["blue"])
        auto_preview.append("◒", style=light_palette["green"])

        with ContentDialog(id="theme-welcome"):
            yield Static(self._t("tui.theme_welcome_title"), id="theme-welcome-title")
            yield Static(self._t("tui.theme_welcome_description"), id="theme-welcome-description")
            with Horizontal(id="theme-dark-row", classes="theme-choice"):
                yield Static(dark_preview, classes="theme-choice-preview")
                with Vertical(classes="theme-choice-copy"):
                    yield Static(self._t("tui.theme_welcome_dark"), classes="theme-choice-title")
                    yield Static(
                        self._t("tui.theme_welcome_dark_description"),
                        classes="theme-choice-description",
                    )
                yield Button(self._t("tui.theme_welcome_dark"), id="theme-dark", variant="primary")
            with Horizontal(id="theme-light-row", classes="theme-choice"):
                yield Static(light_preview, classes="theme-choice-preview")
                with Vertical(classes="theme-choice-copy"):
                    yield Static(self._t("tui.theme_welcome_light"), classes="theme-choice-title")
                    yield Static(
                        self._t("tui.theme_welcome_light_description"),
                        classes="theme-choice-description",
                    )
                yield Button(self._t("tui.theme_welcome_light"), id="theme-light")
            with Horizontal(id="theme-auto-row", classes="theme-choice"):
                yield Static(auto_preview, classes="theme-choice-preview")
                with Vertical(classes="theme-choice-copy"):
                    yield Static(self._t("tui.theme_welcome_auto"), classes="theme-choice-title")
                    yield Static(
                        self._t("tui.theme_welcome_auto_description"),
                        classes="theme-choice-description",
                    )
                yield Button(self._t("tui.theme_welcome_auto"), id="theme-auto")
            if self._service is not None:
                from zoneinfo import available_timezones

                with Collapsible(title=self._t("interface.welcome_locale"), collapsed=True):
                    yield SafeSelect(
                        [
                            (info.name, info.code)
                            for info in self._service.i18n.available_languages()
                        ],
                        value=self._service.config.general.language,
                        allow_blank=False,
                        id="welcome-language",
                    )
                    yield AssistedInput(
                        self._service,
                        self._service.config.general.timezone,
                        id="welcome-timezone",
                        mode="choice",
                        choices=[(zone, zone) for zone in sorted(available_timezones())],
                    )
                    yield Static(self._t("interface.welcome_locale_hint"))
            with Horizontal(classes="dialog-footer"):
                yield Button(self._t("tui.theme_welcome_current"), id="theme-current")

    def _preview_node(self, node: DOMNode | None) -> None:
        while node is not None and node is not self:
            choice = (node.id or "").removesuffix("-row")
            if choice == "theme-current":
                self._on_preview(self._current_theme)
                return
            if choice in _CHOICES:
                self._on_preview(_CHOICES[choice])
                return
            node = node.parent
        self._on_preview(None)

    def on_enter(self, event: events.Enter) -> None:
        self._preview_node(event.node)

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        self._preview_node(event.widget)

    def on_leave(self, event: events.Leave) -> None:
        if event.node is self:
            self._on_preview(None)

    def on_unmount(self) -> None:
        self._on_preview(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        choice = event.button.id or ""
        if choice in _CHOICES:
            event.stop()
            if self._service is not None and self._on_settings is not None:
                from typing import cast
                from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

                zone = self.query_one("#welcome-timezone", Input).value.strip()
                try:
                    ZoneInfo(zone)
                except (ZoneInfoNotFoundError, ValueError):
                    self.notify(self._t("interface.invalid_timezone"), severity="error")
                    return
                language = str(cast(Select[str], self.query_one("#welcome-language", Select)).value)
                self._on_settings(
                    {
                        key: value
                        for key, value in {
                            "general.language": language,
                            "general.timezone": zone,
                        }.items()
                        if value != getattr(self._service.config.general, key.split(".")[1])
                    }
                )
            self.dismiss(_CHOICES[choice])

    def action_keep_current(self) -> None:
        self.dismiss(None)
