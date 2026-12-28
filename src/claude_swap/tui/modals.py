"""Modal screens: confirmations, token entry, and captured-output display."""

from __future__ import annotations

from dataclasses import dataclass

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, ListItem, ListView, Static

from claude_swap.autoswitch import pct_label
from claude_swap.models import (
    ACCOUNT_THRESHOLD_MAX,
    ACCOUNT_THRESHOLD_MIN,
    AccountSnapshot,
)


class ConfirmModal(ModalScreen[bool]):
    """Yes/No confirmation. Dismisses with True only on explicit confirm.

    Keyboard-first: ←/→ move between the buttons (Enter presses the focused
    one), y/n answer directly, Esc cancels. Clicking still works.
    """

    BINDINGS = [
        Binding("y", "confirm", "Yes", show=False),
        Binding("n,escape", "cancel", "No", show=False),
        Binding("left", "app.focus_previous", show=False),
        Binding("right", "app.focus_next", show=False),
    ]

    def __init__(
        self, message: str, *, title: str = "Confirm", yes_label: str = "Yes"
    ) -> None:
        super().__init__()
        self._title = title
        self._message = message
        self._yes_label = yes_label

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box"):
            yield Label(self._title, classes="modal-title")
            # Plain text: an organization tag in brackets is not markup.
            yield Static(self._message, classes="modal-body", markup=False)
            with Horizontal(classes="modal-buttons"):
                yield Button(self._yes_label, id="yes")
                yield Button("Cancel", id="no")
            yield Static(
                f"← → · enter  ·  y {self._yes_label.lower()}  ·  n / esc cancel",
                classes="modal-hint",
            )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_confirm(self) -> None:
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)


@dataclass
class TokenForm:
    """What the add-token modal collects."""

    token: str
    email: str | None
    slot: int | None


class AddTokenModal(ModalScreen["TokenForm | None"]):
    """Collects a setup-token/API key, optional email label, optional slot.

    ←/→ only reach the screen when a Button is focused (a focused Input
    consumes them for cursor movement), so they safely double as button
    navigation.
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("left", "app.focus_previous", show=False),
        Binding("right", "app.focus_next", show=False),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box"):
            yield Label("Add account from token", classes="modal-title")
            yield Static(
                "OAuth setup-token (sk-ant-oat…) or Console API key "
                "(sk-ant-api…, sk-ant-usr…); the type is auto-detected.",
                classes="modal-body",
            )
            yield Input(password=True, placeholder="token (required)", id="token")
            yield Input(placeholder="email label (optional)", id="email")
            yield Input(placeholder="slot number (optional)", id="slot", type="integer")
            yield Static("", id="form-error", classes="form-error")
            with Horizontal(classes="modal-buttons"):
                yield Button("Add", id="add")
                yield Button("Cancel", id="cancel")
            yield Static(
                "enter add  ·  tab next field  ·  esc cancel",
                classes="modal-hint",
            )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            self.dismiss(None)
            return
        self._submit()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._submit()

    def _submit(self) -> None:
        token = self.query_one("#token", Input).value.strip()
        email = self.query_one("#email", Input).value.strip() or None
        slot_raw = self.query_one("#slot", Input).value.strip()
        if not token:
            self.query_one("#form-error", Static).update("Token is required.")
            return
        slot: int | None = None
        if slot_raw:
            try:
                slot = int(slot_raw)
            except ValueError:
                self.query_one("#form-error", Static).update(
                    "Slot must be a number."
                )
                return
            if slot < 1:
                self.query_one("#form-error", Static).update("Slot must be >= 1.")
                return
        self.dismiss(TokenForm(token=token, email=email, slot=slot))

    def action_cancel(self) -> None:
        self.dismiss(None)


class AccountThresholdModal(ModalScreen["tuple[str, float | None] | None"]):
    """Pick an account and edit its own switch-away threshold.

    Dismisses with ``(number, threshold)`` to save — ``None`` as threshold
    returns the account to the global default — or ``None`` when there is
    nothing to save. The edit belongs to the row under the cursor; moving to
    another row drops it. Writing is the caller's job.
    """

    # priority: the list would otherwise take these keys (left/right scroll,
    # enter selects — which a mouse click does too, and must not save).
    BINDINGS = [
        Binding("left", "step(-1)", show=False, priority=True),
        Binding("right", "step(1)", show=False, priority=True),
        Binding("u", "unset", show=False),
        Binding("enter", "save", show=False, priority=True),
        Binding("escape", "cancel", show=False),
    ]

    def __init__(
        self, accounts: tuple[AccountSnapshot, ...], default: float
    ) -> None:
        super().__init__()
        self._accounts = accounts
        self._default = default
        self._index = next(
            (i for i, acc in enumerate(accounts) if acc.is_active), 0
        )
        self._draft = accounts[self._index].policy.threshold

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box modal-box-wide"):
            yield Label("Account threshold", classes="modal-title")
            yield Static(
                f"Global default {pct_label(self._default)}%. * marks an "
                "account with its own.",
                classes="modal-body",
            )
            yield ListView(
                *(
                    ListItem(Static(self._row(i), markup=False))
                    for i in range(len(self._accounts))
                ),
                initial_index=self._index,
                id="threshold-accounts",
            )
            yield Static(
                "↑ ↓ account  ·  ← → 1%  ·  u global default  ·  "
                "enter save  ·  esc discard",
                classes="modal-hint",
            )

    def _row(self, index: int) -> str:
        acc = self._accounts[index]
        saved = acc.policy.threshold
        value = self._draft if index == self._index else saved
        own = "*" if value is not None else " "
        shown = pct_label(self._default if value is None else value)
        note = "own" if value is not None else "global"
        unsaved = "  (unsaved)" if value != saved else ""
        name = f"{acc.alias} ({acc.email})" if acc.alias else acc.email
        return f"{own} {acc.number:>2}  {shown:>4}% {note:<6}  {name}{unsaved}"

    def _redraw(self) -> None:
        for i, row in enumerate(self.query("#threshold-accounts Static")):
            row.update(self._row(i))

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        index = event.list_view.index
        if index is None or index == self._index:
            return
        self._index = index
        self._draft = self._accounts[index].policy.threshold
        self._redraw()

    def action_step(self, delta: int) -> None:
        value = self._default if self._draft is None else self._draft
        value = min(ACCOUNT_THRESHOLD_MAX, max(ACCOUNT_THRESHOLD_MIN, value + delta))
        self._draft = round(value, 1)
        self._redraw()

    def action_unset(self) -> None:
        self._draft = None
        self._redraw()

    def action_save(self) -> None:
        acc = self._accounts[self._index]
        if self._draft == acc.policy.threshold:
            self.dismiss(None)
        else:
            self.dismiss((acc.number, self._draft))

    def action_cancel(self) -> None:
        self.dismiss(None)


class OutputModal(ModalScreen[None]):
    """Scrollable display of captured (ANSI-colored) action output."""

    BINDINGS = [Binding("escape,q,enter", "dismiss_modal", "Close", show=False)]

    def __init__(self, title: str, output: str) -> None:
        super().__init__()
        self._title = title
        self._output = output

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box modal-box-wide"):
            yield Label(self._title, classes="modal-title")
            with VerticalScroll(classes="modal-output"):
                yield Static(Text.from_ansi(self._output.rstrip() or "(no output)"))
            with Horizontal(classes="modal-buttons"):
                yield Button("Close", id="close")
            yield Static("esc close", classes="modal-hint")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(None)

    def action_dismiss_modal(self) -> None:
        self.dismiss(None)
