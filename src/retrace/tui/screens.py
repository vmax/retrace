"""Modal dialogs.

A Textual app owns the terminal, so a confirmation is a dialog rather than a
prompt written to ``/dev/tty``.
"""

from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, OptionList, Static
from textual.widgets.option_list import Option


class ConfirmDelete(ModalScreen[str | None]):
    """Delete confirmation. Returns ``"purge"``, ``"index"`` or None.

    Destructive actions confirm and fail closed: escape, or dismissing this any
    other way, cancels.
    """

    BINDINGS = [
        Binding("escape", "cancel", "cancel"),
        Binding("y", "purge", "delete file"),
        Binding("i", "index_only", "index only"),
    ]

    def __init__(self, row: dict, paths: list[str]):
        super().__init__()
        self.row = row
        self.paths = paths

    def compose(self) -> ComposeResult:
        r = self.row
        with Vertical(id="dialog"):
            yield Label("Delete this session?", id="dialog-title")
            yield Static(Text(r["title"][:100], style="bold"))
            yield Static(Text(f"{r['source']}  {r['session']}  {r['n']} messages"))
            for p in self.paths:
                yield Static(Text(f"  {p}"), classes="path")
            yield Static(
                "[b red]Deleting the transcript is irreversible - "
                "it is the only copy of this conversation.[/]"
            )
            with Horizontal(id="dialog-buttons"):
                yield Button("Delete file (y)", variant="error", id="purge")
                yield Button("Index only (i)", variant="warning", id="index")
                yield Button("Cancel (esc)", variant="primary", id="cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(None if event.button.id == "cancel" else event.button.id)

    def action_purge(self) -> None:
        self.dismiss("purge")

    def action_index_only(self) -> None:
        self.dismiss("index")

    def action_cancel(self) -> None:
        self.dismiss(None)


class RenameSession(ModalScreen[str | None]):
    """Set or clear a session label. Empty input clears it; escape keeps it."""

    BINDINGS = [Binding("escape", "cancel", "cancel")]

    def __init__(self, row: dict, current: str | None):
        super().__init__()
        self.row = row
        self.current = current or ""

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label("Label this session", id="dialog-title")
            yield Static(Text(self.row["title"][:100], style="bold"))
            yield Static(Text(f"{self.row['source']}  {self.row['session']}", style="dim"))
            yield Static("[dim]stored in retrace's database; "
                         "the transcript is not touched[/]")
            yield Input(value=self.current, placeholder="empty to clear",
                        id="label-input")
            yield Static("[dim]enter save  ·  esc cancel  ·  empty clears label[/]")

    def on_mount(self) -> None:
        self.query_one("#label-input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())

    def action_cancel(self) -> None:
        self.dismiss(None)


class TextScreen(ModalScreen[str | None]):
    """A scrollable block of text: the summary, and the key help."""

    BINDINGS = [
        Binding("escape,q", "close", "close"),
        Binding("l", "label", "save as label"),
    ]

    def __init__(self, title: str, body: str, offer_label: bool = False,
                 markup: bool = False):
        super().__init__()
        self.title_text = title
        self.body = body
        self.offer_label = offer_label
        self.markup = markup

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(Text(self.title_text), id="dialog-title")
            with VerticalScroll(id="text-body"):
                yield Static(self.body, id="text-content", markup=self.markup)
            hint = "esc close" + ("  ·  l save as label" if self.offer_label else "")
            yield Static(f"[dim]{hint}[/]")

    def action_close(self) -> None:
        self.dismiss(None)

    def action_label(self) -> None:
        self.dismiss(self.body if self.offer_label else None)


#: (key, action, label). The key is the hotkey inside the menu, and the action is
#: the RetraceApp action it runs, so the menu cannot drift from the bindings: it
#: is a second way to reach them, not a second implementation.
MENU = [
    ("enter", "activate", "resume the session"),
    ("r", "pager", "read it in $PAGER"),
    ("s", "summarize", "summarise with claude/codex/agy"),
    ("l", "rename", "label it"),
    ("p", "print_message", "print the message and quit"),
    ("e", "toggle_initial_prompt", "expand/collapse initial & system text"),
    ("d", "delete", "delete… (confirms first)"),
]


class ActionMenu(ModalScreen[str | None]):
    """Everything you can do to the selected session, one letter each.

    Exists because the direct keys are scattered across ctrl/alt/f-keys - the
    search box owns most of the convenient ones - and an F-key on a laptop
    keyboard is a two-hand chord. Inside the menu nothing is typing, so plain
    letters are free.
    """

    BINDINGS = [Binding("escape,q", "cancel", "cancel")] + [
        Binding(key, f"pick('{action}')", label, show=False)
        for key, action, label in MENU if key != "enter"
    ]

    def __init__(self, row: dict, row_kind: str = "session"):
        super().__init__()
        self.row = row
        self.row_kind = row_kind

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog", classes="menu"):
            yield Label("Actions", id="dialog-title")
            yield Static(Text(self.row["title"][:100], style="bold"))
            yield Static(Text(f"{self.row['source']}  {self.row['session']}", style="dim"))
            options = []
            for key, action, label in MENU:
                if action == "print_message" and self.row_kind != "message":
                    label = "print the session and quit"
                options.append(Option(
                    f"[b]{'⏎' if key == 'enter' else key}[/b]  {label}",
                    id=action,
                ))
            yield OptionList(*options, id="menu")

    def on_mount(self) -> None:
        self.query_one("#menu", OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    def action_pick(self, action: str) -> None:
        self.dismiss(action)

    def action_cancel(self) -> None:
        self.dismiss(None)
