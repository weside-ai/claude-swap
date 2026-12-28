"""Live auto-switch screen: the real engine, visualized.

Runs :class:`AutoSwitchEngine` in a thread worker and renders its typed
events. Going live is an explicit, confirmed action; the mode chosen (either
way) is saved as ``ui.autoViewMode`` and the view reopens in it, so a process
restart does not silently stop a rotation that was live (2026-11-08: a
restart left the view in dry-run and nothing rotated until someone pressed
``l``). A view nobody ever took live opens in **dry-run**. ``cswap auto-view
live|dry-run`` and ``cswap tui --auto`` (live) pick the mode on the command
line instead. A start in LIVE is the first log line and an INFO line in the
log file.

Leaving the view stops a DRY-RUN engine, but a LIVE one keeps switching in
the background (``CswapApp.background_engine``) until the view is opened
again and takes it back, it fails, or cswap exits; each of those writes a
line to the log file. Stopping it on leave would end the rotation without a
trace whenever someone steps out to the dashboard, for example to switch by
hand. While it runs, the snapshot poller stays store-only.

One engine per machine is LIVE. While another one holds that lock, a view that
asked for LIVE shows STANDBY and goes live once the lock is free; left, it
waits in the background just as a LIVE one keeps switching there. The
engine's own state file semantics (shared cooldown, quarantine list, state
lock) make it safe to run alongside an external ``cswap auto``.

The active account's full card sits on top (same widget as the dashboard's
panel, with the threshold tick); this screen adds the engine badge, the
ranked switch candidates, and the decision log. While it is up, the app's
snapshot poller runs store-only: the engine is the only fetcher.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.widgets import Footer, RichLog, Static

from claude_swap import oauth
from claude_swap.autoswitch import (
    AutoSwitchEngine,
    AutoSwitchEvent,
    pct_label,
)
from claude_swap.lines import binding_window
from claude_swap.models import AccountSnapshot, AccountsSnapshot
from claude_swap.settings import (
    SETTING_SPECS,
    format_setting_value,
    load_settings,
    load_ui_settings,
    parse_model_names,
    set_setting,
)
from claude_swap.tui import data
from claude_swap.tui.modals import AccountThresholdModal, ConfirmModal
from claude_swap.tui.theme import Palette
from claude_swap.tui.widgets import (
    AccountsPanel,
    fit_login,
    login_segment,
    spend_mini,
)

if TYPE_CHECKING:
    from claude_swap.tui.app import CswapApp

_EVENT_ROLES = {
    "switch": "accent",
    "error": "sev_warn",
    "account-quarantined": "sev_warn",
    "all-exhausted": "sev_crit",
}
_QUIET_KINDS = {"poll", "no-switch", "sleep", "account-unquarantined"}
_logger = logging.getLogger("claude-swap")


def event_text(event: AutoSwitchEvent, *, palette: Palette = Palette.DARK) -> Text:
    """Log line for one engine event, styled like the CLI's human renderer."""
    role = _EVENT_ROLES.get(event.kind)
    if role is not None:
        style = getattr(palette, role)
    else:
        style = palette.muted if event.kind in _QUIET_KINDS else palette.foreground
    text = Text()
    text.append(f"{data.clock_stamp()}  ", style=palette.muted)
    text.append(event.human(), style=style)
    return text


def _wants_live(engine: AutoSwitchEngine) -> bool:
    """LIVE, or on standby for it. False for a dry run and for an engine whose
    loop ended. Demotion read first: a promotion clears `dry_run` before it."""
    return engine.demoted_from_live or not engine.dry_run


class AutoScreen(Screen):
    BINDINGS = [
        Binding("l", "toggle_live", "Go live / dry-run"),
        Binding("t", "adjust_threshold", "Threshold"),
        Binding("a", "account_threshold", "Account threshold"),
        Binding("left", "threshold_step(-1)", "-1%"),
        Binding("right", "threshold_step(1)", "+1%"),
        Binding("enter", "adjust_done", "Save"),
        Binding("escape,q", "back", "Back"),
    ]

    app: "CswapApp"

    def __init__(self, mode: str | None = None) -> None:
        super().__init__()
        # "live"/"dry-run" from the command line (`cswap auto-view live`);
        # None opens in the mode saved by the last toggle.
        self._mode_override = mode
        self._engine: AutoSwitchEngine | None = None
        self._settings = None
        # Global threshold adjustment (t, then arrows). The arrows only
        # preview: ``_settings`` and the bar ticks move, the engine does not.
        # Enter or t saves the value and hands it to the engine; anything
        # else that ends the mode goes back to ``_entry_threshold``, the
        # value when it was entered.
        self._adjusting = False
        self._entry_threshold: float | None = None

    def compose(self) -> ComposeResult:
        yield AccountsPanel(show_minis=False, id="auto-active-panel")
        with Vertical(id="auto-top"):
            with Horizontal(id="auto-title-row"):
                yield Static(" DRY-RUN ", id="mode-badge", classes="dry")
                yield Static("", id="auto-summary")
            yield Static("", id="candidates")
        yield RichLog(id="event-log", highlight=False, markup=False, wrap=True)
        yield Footer()

    # -- lifecycle ----------------------------------------------------------

    def on_mount(self) -> None:
        self.app.set_store_only(True)
        self._settings = load_settings(self.app.switcher.backup_dir)
        # The bar tick reads app.threshold_pct unless the account has its own.
        # It is loaded once at app startup: sync it to the fresh file value so
        # bars and engine agree.
        self.app.threshold_pct = self._settings.threshold
        self.app.weekly_threshold_pct = self._settings.weekly_threshold
        self._update_summary()
        self.watch(self.app, "snapshot", self._on_snapshot)
        self.watch(self.app, "refresh_status", self._on_refresh_status)
        self.watch(self.app, "theme", self._on_theme_change)
        if self._mode_override is not None:
            mode, origin = self._mode_override, "from the command line"
            self._save_mode(mode)
        else:
            try:
                mode = load_ui_settings(self.app.switcher.backup_dir).auto_view_mode
            except Exception:
                mode = "dry-run"
            origin = "restored from last session" if mode == "live" else None
        background, self.app.background_engine = self.app.background_engine, None
        if background is not None and mode == "live" and _wants_live(background):
            self._adopt_engine(background)
            return
        if background is not None:
            background.stop()
            _logger.info("Auto-switch: background LIVE engine stopped (view reopened in %s)", mode)
        self._start_engine(dry_run=mode != "live", origin=origin)

    def on_unmount(self) -> None:
        if self._adjusting:  # left without confirming: drop the preview
            self.app.threshold_pct = self._entry_threshold
        engine = self._engine
        if engine is not None and _wants_live(engine) and not self.app.exiting:
            self._leave_running(engine)
            return
        if engine is not None:
            engine.stop()
        # The engine pinned the poll planner to its settings; unpin it.
        self.app.switcher.clear_poll_policy_inputs()
        self.app.set_store_only(False)

    def _on_theme_change(self, _theme: str) -> None:
        self._update_summary()
        self._update_badge()
        snap = self.app.snapshot
        if snap is not None:
            self._on_snapshot(snap)

    def _on_refresh_status(self, _status: str) -> None:
        self._update_summary()

    def action_back(self) -> None:
        if self._adjusting:
            self._discard_adjust()
            return
        self.app.pop_screen()

    # -- threshold adjust mode ------------------------------------------------

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        if action in ("threshold_step", "adjust_done") and not self._adjusting:
            return False  # hidden and inert until adjust mode is armed
        return True

    def action_adjust_threshold(self) -> None:
        if self._adjusting:
            self._confirm_adjust()
            return
        self._adjusting = True
        self._entry_threshold = self._settings.threshold
        self._update_summary()
        self.refresh_bindings()

    def action_adjust_done(self) -> None:
        if self._adjusting:
            self._confirm_adjust()

    def action_threshold_step(self, delta: float) -> None:
        if not self._adjusting:
            return
        spec = SETTING_SPECS["autoswitch.threshold"]
        value = min(spec.hi, max(spec.lo, self._settings.threshold + delta))
        self._show_threshold(value)

    # -- per-account threshold ------------------------------------------------

    def action_account_threshold(self) -> None:
        self._discard_adjust()
        snap = self.app.snapshot
        if snap is None or not snap.accounts:
            self.app.notify("No accounts loaded yet", severity="warning")
            return
        self.app.push_screen(
            AccountThresholdModal(snap.accounts, self._settings.threshold),
            self._on_account_threshold,
        )

    def _on_account_threshold(self, choice: tuple[str, float | None] | None) -> None:
        if choice is not None:
            number, value = choice
            self.app.do_set_threshold(number, value, self._engine)

    def _end_adjust(self) -> None:
        self._adjusting = False
        self._update_summary()
        self.refresh_bindings()

    def _discard_adjust(self) -> None:
        """End adjust mode, if it is on, on the value it started with."""
        if self._adjusting:
            self._show_threshold(self._entry_threshold)
            self._end_adjust()

    def _confirm_adjust(self) -> None:
        """Save the adjusted value the way ``cswap config`` does and put the
        engine on it now. A value that cannot be saved is not used either."""
        value = self._settings.threshold
        if value == self._entry_threshold:
            self._end_adjust()
            return  # no net change: nothing to save or announce
        try:
            set_setting(
                self.app.switcher.backup_dir,
                "autoswitch.threshold",
                format_setting_value(value),
            )
        except Exception as exc:  # never crash the view over persistence
            _logger.warning("Could not save the threshold: %s", exc)
            self.app.notify(f"Could not save the threshold: {exc}", severity="error")
            self._discard_adjust()
            return
        self._end_adjust()
        if self._engine is not None:
            self._engine.apply_threshold(value)
            self._engine.wake()  # show a decision at the new value now
        self.query_one("#event-log", RichLog).write(
            Text(
                f"— threshold set to {pct_label(value)}% and saved —",
                style=Palette.from_theme(self.app.current_theme).muted,
            )
        )

    def _show_threshold(self, value: float) -> None:
        if value == self._settings.threshold:
            return
        self._settings = replace(self._settings, threshold=value)
        self.app.threshold_pct = value
        self.query_one("#auto-active-panel", AccountsPanel).refresh()
        self._update_summary()
        # The Next best list ranks by the lines in force, so it must follow
        # the shown value now rather than at the next snapshot: under a
        # weekly line the order and the 5h rows' "(line N%)" both move.
        self._on_snapshot(self.app.snapshot)

    def _update_summary(self) -> None:
        palette = Palette.from_theme(self.app.current_theme)
        text = Text()
        # Leading: #auto-title-row is one line and clips the end of the text.
        if self.app.refresh_status:
            text.append(f"{self.app.refresh_status} · ", style=palette.sev_warn)
        text.append("auto-switch · ")
        text.append(
            f"threshold {pct_label(self._settings.threshold)}%",
            style=palette.accent if self._adjusting else "",
        )
        if self._settings.weekly_threshold is not None:
            text.append(
                f" · weekly {pct_label(self._settings.weekly_threshold)}%"
            )
        text.append(f" · poll every {self._settings.interval_seconds:.0f}s")
        if self._adjusting:
            text.append("   ← → adjust · enter save · esc cancel", style=palette.muted)
        self.query_one("#auto-summary", Static).update(text)

    # -- engine -------------------------------------------------------------

    def _start_engine(self, *, dry_run: bool, origin: str | None = None) -> None:
        engine = AutoSwitchEngine(
            self.app.switcher,
            self._settings,
            self._emit_from_thread,
            dry_run=dry_run,
        )
        self._engine = engine
        # A demoted engine refused a LIVE request: report what started. Read
        # before the worker starts, which may promote it.
        standby, dry_run = engine.demoted_from_live, engine.dry_run
        # On the app, not the screen: removing the screen cancels its
        # workers, and a LIVE engine outlives the view (see _leave_running).
        self.app.run_worker(
            engine.run_loop,
            thread=True,
            group="engine",
            exit_on_error=False,
            name=f"auto-engine-{'dry' if dry_run else 'live'}",
        )
        self._update_badge()
        log = self.query_one("#event-log", RichLog)
        mode = "DRY-RUN (watching only)" if dry_run else "LIVE (will switch accounts)"
        if standby:
            mode = "STANDBY (goes live when it can)"
        suffix = f", {origin}" if origin else ""
        palette = Palette.from_theme(self.app.current_theme)
        log.write(
            Text(
                f"— engine started: {mode}{suffix} —",
                # A live start nobody pressed `l` for this session must not
                # read as background noise.
                style=palette.muted if dry_run else palette.accent,
            )
        )
        _logger.info("Auto-switch view: engine started %s%s", mode, suffix)

    def _adopt_engine(self, engine: AutoSwitchEngine) -> None:
        """Take back the LIVE engine the view left running, on the threshold
        now in the file (``cswap config`` may have changed it meanwhile)."""
        self._engine = engine
        if engine.settings.threshold != self._settings.threshold:
            engine.apply_threshold(self._settings.threshold)
            engine.wake()
        engine.on_event = self._emit_from_thread
        self._update_badge()
        palette = Palette.from_theme(self.app.current_theme)
        self.query_one("#event-log", RichLog).write(
            Text(
                "— engine still running: STANDBY (goes live when it can) —"
                if engine.demoted_from_live
                else "— engine still running: LIVE (will switch accounts) —",
                style=palette.accent,
            )
        )
        _logger.info("Auto-switch view: reopened on the running engine")

    def _leave_running(self, engine: AutoSwitchEngine) -> None:
        """Leaving the view: the LIVE engine keeps switching in the background,
        one on standby keeps waiting there for its turn.

        The poller stays store-only: the engine is still the fetcher."""
        engine.on_event = self.app.background_engine_event
        self.app.background_engine = engine
        if engine.demoted_from_live:
            log = "Auto-switch view closed; its engine stays on standby in the background"
            note = "Auto-switch stays on standby in the background"
        else:
            log = "Auto-switch view closed; the LIVE engine keeps switching in the background"
            note = "Auto-switch keeps running LIVE in the background"
        _logger.info(log)
        self.app.notify(note, timeout=4)

    def _emit_from_thread(self, event: AutoSwitchEvent) -> None:
        """Engine ``on_event`` callback — runs on the worker thread."""
        try:
            self.app.call_from_thread(self._on_engine_event, event)
        except Exception:
            # App/screen tearing down mid-tick; the event has nowhere to go.
            pass

    def _on_engine_event(self, event: AutoSwitchEvent) -> None:
        if not self.is_attached:
            return
        palette = Palette.from_theme(self.app.current_theme)
        self.query_one("#event-log", RichLog).write(event_text(event, palette=palette))
        # A demoted engine can promote itself mid-run.
        self._update_badge()
        if event.kind == "switch":
            self.app.request_refresh()

    def action_toggle_live(self) -> None:
        if self._engine is None:
            return
        self._discard_adjust()  # the next engine starts on the saved value
        # A demoted engine has asked for LIVE already: the key withdraws that.
        if _wants_live(self._engine):
            self._restart_engine(dry_run=True)
        else:
            self.app.push_screen(
                ConfirmModal(
                    "Go live? claude-swap will switch your active account "
                    "automatically when the threshold is reached.\n\n"
                    "(Same behavior as running `cswap auto` in a terminal.)",
                    title="Go live",
                    yes_label="Go live",
                ),
                self._on_live_confirm,
            )

    def _on_live_confirm(self, confirmed: bool | None) -> None:
        if confirmed:
            self._restart_engine(dry_run=False)

    def _restart_engine(self, *, dry_run: bool) -> None:
        if self._engine is not None:
            self._engine.stop()
        self._save_mode("dry-run" if dry_run else "live")
        self._start_engine(dry_run=dry_run)

    def _save_mode(self, mode: str) -> None:
        """Remember the mode for the next open; best-effort like the theme."""
        try:
            set_setting(self.app.switcher.backup_dir, "ui.autoViewMode", mode)
        except Exception as exc:  # never crash the view over persistence
            _logger.warning("Could not save auto-view mode %r: %s", mode, exc)
            self.app.notify(
                f"Could not save auto-view mode: {exc}", severity="warning"
            )

    def _update_badge(self) -> None:
        badge = self.query_one("#mode-badge", Static)
        engine = self._engine
        # Demotion read first: a promotion clears `dry_run` before it.
        standby = engine is not None and engine.demoted_from_live
        if engine is not None and not engine.dry_run:
            badge.update(" LIVE ")
            badge.set_classes("live")
        else:
            badge.update(" STANDBY " if standby else " DRY-RUN ")
            badge.set_classes("dry")

    # -- candidates -----------------------------------------------------------

    def _on_snapshot(self, snap: AccountsSnapshot | None) -> None:
        if snap is None:
            return
        self.query_one("#candidates", Static).update(
            self._candidates_text(snap, active_number=snap.active_number)
        )

    def _candidates_text(
        self, snap: AccountsSnapshot, active_number: str | None
    ) -> Text:
        """Switch targets ranked by headroom against their own switch lines
        (best first) — the engine's own ordering."""
        # Same window set AND the same lines as the engine: autoswitch.model,
        # each account's own line (its policy threshold, else the global
        # threshold — `_settings` is what `_show_threshold` replaces), the
        # weekly line, and the global threshold as the ruler every account is
        # scored on, so the displayed ranking can never disagree with the
        # account it picks.
        palette = Palette.from_theme(self.app.current_theme)
        settings = self._settings
        models = parse_model_names(settings.model) if settings else ()
        threshold = settings.threshold if settings else 90.0
        weekly = settings.weekly_threshold if settings else None
        candidates = [
            acc for acc in snap.accounts
            if acc.number != active_number and acc.switchable
        ]
        ranked: list[tuple[float, str]] = []  # (sort key: -policy headroom, number)
        lines: dict[str, tuple[AccountSnapshot, Text, Text]] = {}  # (acc, name, the rest)
        for acc in candidates:
            line = (
                acc.policy.threshold if acc.policy.threshold is not None else threshold
            )
            binding = binding_window(
                oauth.relevant_windows(acc.usage.last_good, models),
                line,
                weekly,
                scale=threshold,
            )
            head, entry = Text(), Text()
            head.append(f"\n  {acc.number:>2}  ", style=palette.foreground)
            head.append(acc.email, style=palette.foreground)
            if acc.usage.sentinel is not None:
                entry.append(
                    f"  {data.sentinel_label(acc.usage.sentinel, acc.number)}",
                    style=palette.muted,
                )
                ranked.append((998.0, acc.number))
            elif binding is None:
                entry.append("  ")
                entry.append_text(
                    spend_mini(acc, palette)
                    or Text("usage unknown", style=palette.muted)
                )
                ranked.append((999.0, acc.number))
            else:
                # The raw pct of the window that binds, and — only once the
                # lines differ, globally or for this account — the line it is
                # judged against.
                entry.append(
                    f"  {binding.label} {binding.pct:3.0f}% used",
                    style=palette.severity(binding.pct),
                )
                if weekly is not None or acc.policy.threshold is not None:
                    entry.append(
                        f" (line {pct_label(binding.line)}%)", style=palette.muted
                    )
                ranked.append((-binding.line_headroom, acc.number))
            lines[acc.number] = (acc, head, entry)

        text = Text()
        text.append("Next best", style=palette.muted)
        if not ranked:
            text.append("\n  no other switchable accounts", style=palette.muted)
            return text
        order = [lines[number] for _pct, number in sorted(ranked)]
        # The box has no width before its first layout; its CSS padding is 2 a side.
        budget = self.query_one("#candidates", Static).size.width or self.app.size.width - 4
        for row in fit_login(
            lambda login: [
                Text.assemble(head, tail, Text(login_segment(acc, login), style=palette.muted))
                for acc, head, tail in order
            ],
            budget,
        ):
            text.append(row)
        return text
