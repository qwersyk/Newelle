from gi.repository import Gtk, GObject, Pango, Gio, GLib, Adw, Gdk
import threading
import time
import traceback
import uuid
import os
import subprocess
import gettext
from ...utility.system import open_website
from ..widgets import TipsCarousel, SkillWidget, CompactionMarkerWidget
from ...utility.strings import clean_message_tts, markwon_to_pango
from ...ui.widgets import Message, MultilineEntry, ToolCallsGroupWidget
from ...utility.message_chunk import get_message_chunks

_ = gettext.gettext
SCHEMA_ID = "io.github.qwersyk.Newelle"

# Treat "close enough" as the bottom: rows are laid out asynchronously and an
# exact match is rarely reached while content is still growing.
_SCROLL_BOTTOM_TOLERANCE_PX = 8.0
# Ignore small upward movements: relayouting a message (widgets removed and
# re-added, expanders animating) can lower the adjustment value without any
# user input, which must not stop auto-following. Wheel and touchpad gestures
# are handled separately by _on_user_scroll, so this only filters per-event
# drifts rather than real scrolling.
_USER_SCROLL_PAUSE_PX = 24.0


class SpeechRequest:
    """A message being read aloud from its action toolbar"""

    def __init__(self, box, tts):
        self.box = box
        self.tts = tts
        self.thread = None


class ChatHistory(Gtk.Box):
    __gsignals__ = {
        "focus-input": (GObject.SignalFlags.RUN_LAST, None, ()),
        "branch-requested": (GObject.SignalFlags.RUN_LAST, None, (GObject.TYPE_INT,)),
        "clear-requested": (GObject.SignalFlags.RUN_LAST, None, ()),
        "continue-requested": (GObject.SignalFlags.RUN_LAST, None, ()),
        "regenerate-requested": (GObject.SignalFlags.RUN_LAST, None, ()),
        "stop-requested": (GObject.SignalFlags.RUN_LAST, None, ()),
        "files-dropped": (GObject.SignalFlags.RUN_LAST, None, (GObject.TYPE_PYOBJECT,)),
    }

    def __init__(self, window, chat, chat_id):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, css_classes=["background", "view"], vexpand=True)
        self.status = True
        self.window = window
        self.chat_id = chat_id
        self.controller = window.controller
        
        # Lazy loading state
        self.lazy_load_enabled = True
        self.lazy_load_batch_size = 10  # Number of messages to load initially and per batch
        self.lazy_load_threshold = 0.1  # Load more when within 10% of top/bottom
        self.lazy_loaded_start = 0  # First loaded message index
        self.lazy_loaded_end = 0  # Last loaded message index (exclusive)
        self.lazy_loading_in_progress = False
        self._initial_load_generation = 0
        self._initial_load_source_id = None
        self._pending_load_range = None
        self._loading_cancelled = False
        self._deletion_scroll_pending = False
        self._deletion_generation = 0
        self.scroll_handler_id = None  # Store scroll handler ID to disconnect when needed
        self.scroll_bounds_handler_id = None
        self._follow_new_content = True
        self._programmatic_scroll = False
        self._last_scroll_value = None
        self._scroll_to_bottom_source_id = None
        self._preamble_row_count = 0  # Number of warning/disclaimer rows at the top

        self.messages_box = []
        self.edit_entries = {}
        self.last_error_box = None
        self._speech_request = None
        self._compact_tool_groups = {}
        self._tool_call_cache = {}
        self._tool_chain_starts = {}
        self._active_compact_tool_group = None
        self._compact_hidden_rows = set()
        self._compaction_marker_row = None
        # Suggestions vars
        self.message_suggestion_buttons_array = []
        self.message_suggestion_buttons_array_placeholder = []
        # Show history/placeholder
        self.history_block = Gtk.Stack(transition_type=Gtk.StackTransitionType.SLIDE_DOWN, transition_duration=300)
        self._add_drag_and_drop()

        # Add history
        self.chat_scroll = Gtk.ScrolledWindow(vexpand=True)
        self._user_scroll_controller = Gtk.EventControllerScroll.new(
            Gtk.EventControllerScrollFlags.VERTICAL
        )
        self._user_scroll_controller.connect("scroll", self._on_user_scroll)
        self.chat_scroll.add_controller(self._user_scroll_controller)
        self.history_block.add_named(self.chat_scroll, "history")
        
        self.chat_scroll_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.chat_list_block = Gtk.ListBox(
            css_classes=["background", "view"]
        )
        self.chat_list_block.set_selection_mode(Gtk.SelectionMode.NONE)
        self.chat_scroll_box.append(self.chat_list_block)
        
        # Offers
        self.offers_entry_block = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=6,
            valign=Gtk.Align.END,
            halign=Gtk.Align.FILL,
            vexpand=True,
            margin_bottom=6,
        )
        self.chat_scroll_box.append(self.offers_entry_block)
        self.chat_scroll.set_child(self.chat_scroll_box)
        
        # Existing conversations do not need the tips carousel or the second
        # set of suggestion buttons until the conversation is cleared.
        self.empty_chat_placeholder = None
        if not self.chat:
            self.build_placeholder()
            self.history_block.add_named(self.empty_chat_placeholder, "placeholder")
        self.history_block.set_visible_child_name("history" if len(self.chat) > 0 else "placeholder") 
        self.append(self.history_block)
        # Chat controls
        self.chat_controls_entry_block = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=6,
            valign=Gtk.Align.END,
            halign=Gtk.Align.CENTER,
            margin_top=6,
            margin_bottom=6,
        )
        self.append(self.chat_controls_entry_block)

        # Add buttons
        self._build_buttons()

        self.offers = self.controller.newelle_settings.offers
        self.build_offers()

    def cancel_loading(self):
        """Discard work belonging to a history that is being replaced."""
        self._loading_cancelled = True
        self._initial_load_generation += 1
        self._deletion_generation += 1
        for attribute in ("_initial_load_source_id", "_scroll_to_bottom_source_id"):
            source = getattr(self, attribute)
            if source is not None:
                GLib.source_remove(source)
                setattr(self, attribute, None)
        self._pending_load_range = None
        self.lazy_loading_in_progress = False
        self._follow_new_content = False
        for message in self._message_widgets():
            message.cancel_streaming()

    def show_placeholder(self):
        if self.empty_chat_placeholder is None:
            self.build_placeholder()
            self.history_block.add_named(self.empty_chat_placeholder, "placeholder")
            self._build_placeholder_offers()
        self.history_block.set_visible_child_name("placeholder")
        self.tips_section.shuffle_tips()

    def hide_placeholder(self):
        self.history_block.set_visible_child_name("history")

    def focus_input(self):
        self.emit("focus-input")

    def focus_history(self):
        """Focus the most recent visible message in the chat history."""
        row = self.chat_list_block.get_last_child()
        while row is not None and not row.get_visible():
            row = row.get_prev_sibling()
        if row is not None:
            row.set_focusable(True)
            row.grab_focus()

    def set_generating(self, generating: bool):
        self.status = not generating
        self.update_button_text()

    def populate_chat(self):
        self._loading_cancelled = False
        self._deletion_generation += 1
        self._deletion_scroll_pending = False
        self._initial_load_generation += 1
        if self._initial_load_source_id is not None:
            GLib.source_remove(self._initial_load_source_id)
            self._initial_load_source_id = None
        self._pending_load_range = None
        self.lazy_loading_in_progress = False
        self._compact_tool_groups = {}
        self._tool_call_cache.clear()
        self._tool_chain_starts.clear()
        self._active_compact_tool_group = None
        self._compact_hidden_rows = set()
        self._preamble_row_count = 0
        if not self.controller.newelle_settings.hide_warning:
            if not self.controller.newelle_settings.virtualization:
                self.add_message("WarningNoVirtual")
            else:
                self.add_message("Disclaimer")
            self._preamble_row_count = 1
        total_messages = len(self.chat)
        if self.scroll_handler_id is not None:
            adjustment = self.chat_scroll.get_vadjustment()
            adjustment.disconnect(self.scroll_handler_id)
        if self.scroll_bounds_handler_id is not None:
            adjustment = self.chat_scroll.get_vadjustment()
            adjustment.disconnect(self.scroll_bounds_handler_id)
        adjustment = self.chat_scroll.get_vadjustment()
        self.scroll_handler_id = adjustment.connect("value-changed", self._on_scroll_changed)
        self.scroll_bounds_handler_id = adjustment.connect(
            "notify::upper",
            self._on_scroll_bounds_changed,
        )
        # Lazy load if
        if self.lazy_load_enabled and total_messages > self.lazy_load_batch_size:
            # Load only the last batch_size messages initially
            # Messages are indexed from 0 (oldest) to len-1 (newest)
            nominal_start = max(0, total_messages - self.lazy_load_batch_size)
            start_idx = nominal_start
            if self.controller.newelle_settings.compact_mode:
                # A long tool run can contain more Console/protocol records
                # than the raw lazy-load batch. Include the latest real user
                # turn so its first assistant message and the compact group's
                # true owner are present immediately when switching chats.
                for index in range(total_messages - 1, -1, -1):
                    entry = self.chat[index]
                    if entry.get("User") == "User" and not entry.get(
                        "ToolContext"
                    ):
                        start_idx = min(start_idx, index)
                        break
            self.lazy_loaded_start = start_idx
            self.lazy_loaded_end = total_messages
            if start_idx < nominal_start:
                self._load_message_range_incrementally(start_idx, total_messages)
            else:
                self._load_message_range(start_idx, total_messages)
        else:
            self.lazy_loaded_start = 0
            self.lazy_loaded_end = total_messages
            self._load_message_range(0, total_messages)
        GLib.idle_add(self.refresh_compaction_marker)
        GLib.timeout_add(200, self.scrolled_chat)
        GLib.idle_add(self.update_button_text)

    def _load_message_range_incrementally(self, start_idx: int, end_idx: int):
        """Restore an expanded compact turn without blocking a tab switch.

        Restoring a tool message may construct a custom result widget on the
        GTK thread. Yield between records so input, layout and message renders
        run first, without adding a fixed delay for each restored message.
        """
        generation = self._initial_load_generation
        pending = [start_idx, end_idx]
        self._pending_load_range = pending
        self.lazy_loading_in_progress = True

        def load_next():
            if (
                generation != self._initial_load_generation
                or self.get_parent() is None
            ):
                self.lazy_loading_in_progress = False
                self._initial_load_source_id = None
                return GLib.SOURCE_REMOVE

            while pending[0] < pending[1]:
                index = pending[0]
                pending[0] += 1
                entry = self.chat[index]
                if entry.get("ToolContext"):
                    continue
                self._load_message_range(index, index + 1)
                if (
                    entry.get("User")
                    in ("User", "Assistant", "Command", "File", "Folder")
                    or (
                        entry.get("User") == "Console"
                        and entry.get("skill_name")
                    )
                ):
                    break

            if pending[0] >= pending[1]:
                self._pending_load_range = None
                self.lazy_loading_in_progress = False
                self._initial_load_source_id = None
                GLib.idle_add(self.prune_compact_empty_rows)
                GLib.idle_add(self.refresh_compaction_marker)
                GLib.idle_add(self.scrolled_chat)
                return GLib.SOURCE_REMOVE

            return GLib.SOURCE_CONTINUE

        self._initial_load_source_id = GLib.idle_add(load_next, priority=GLib.PRIORITY_LOW)

    def _assistant_has_tool_calls(self, index):
        if index < 0 or index >= len(self.chat):
            return False
        entry = self.chat[index]
        if entry.get("User") != "Assistant":
            return False
        return self._message_has_tool_calls(entry.get("Message", ""), index)

    def _previous_real_message_index(self, index):
        """Find the prior conversational entry before *index*.

        Console results and synthetic tool-context user entries are execution
        bookkeeping, not boundaries between assistant tool iterations.
        """
        for candidate in range(min(index - 1, len(self.chat) - 1), -1, -1):
            entry = self.chat[candidate]
            if entry.get("User") == "Console":
                continue
            if entry.get("User") == "User" and entry.get("ToolContext"):
                continue
            return candidate
        return None

    def _tool_chain_start(self, index):
        # Compress each traversed chain once instead of reparsing every older
        # tool message for each new continuation in a long restored turn.
        start = index
        visited = []
        while start not in self._tool_chain_starts:
            visited.append(start)
            previous = self._previous_real_message_index(start)
            if previous is None or not self._assistant_has_tool_calls(previous):
                break
            start = previous
        start = self._tool_chain_starts.get(start, start)
        for candidate in visited:
            self._tool_chain_starts[candidate] = start
        return start

    def _message_has_tool_calls(self, message, index=None):
        cached = self._tool_call_cache.get(index) if index is not None else None
        if cached is not None and cached[0] == message:
            return cached[1]
        try:
            result = any(
                chunk.type == "tool_call"
                for chunk in get_message_chunks(message or "", allow_latex=False)
            )
        except Exception:
            return False
        if index is not None:
            if cached is not None and cached[1] != result:
                self._tool_chain_starts.clear()
            self._tool_call_cache[index] = (message, result)
        return result

    def get_compact_tool_group(self, id_message, message="", is_user=False, streaming=False):
        """Return the shared group for an assistant tool-call chain."""
        if is_user:
            self._active_compact_tool_group = None
            return None
        if not self.controller.newelle_settings.compact_mode:
            return None
        if streaming and not message:
            return self._active_compact_tool_group
        if not self._message_has_tool_calls(message, id_message):
            self._active_compact_tool_group = None
            return None

        chain_start = self._tool_chain_start(id_message)
        group = self._compact_tool_groups.get(chain_start)
        if group is None:
            group = ToolCallsGroupWidget()
            self._compact_tool_groups[chain_start] = group
        self._active_compact_tool_group = group
        return group

    def register_compact_tool_group(self, group, chain_start):
        """Register a group created lazily when a stream first yields a tool."""
        if not self.controller.newelle_settings.compact_mode:
            return
        existing = self._compact_tool_groups.get(chain_start)
        if existing is not None and existing is not group:
            return
        self._compact_tool_groups[chain_start] = group
        self._active_compact_tool_group = group

    def refresh_compact_groups(self):
        """Merge already-rendered continuation messages after a mode toggle."""
        if not self.controller.newelle_settings.compact_mode:
            return
        self._tool_call_cache.clear()
        self._tool_chain_starts.clear()
        groups = {}
        messages = sorted(
            self._message_widgets(),
            key=lambda message: (
                message.id_message if message.id_message >= 0 else float("inf")
            ),
        )
        for message in messages:
            if not message._tool_slots_in_order():
                continue
            chain_start = self._tool_chain_start(message.id_message)
            group = groups.get(chain_start)
            if group is None:
                group = message.tool_calls_group or ToolCallsGroupWidget()
                if getattr(group, "owner_message", None) is None:
                    group.owner_message = message
                groups[chain_start] = group
            message.attach_tool_group(group)
        self._compact_tool_groups.update(groups)
        if groups:
            self._active_compact_tool_group = next(reversed(groups.values()))

    def finish_compact_message(self, message):
        """Close a pre-attached chain and report whether its row is disposable."""
        if not self.controller.newelle_settings.compact_mode:
            return False
        group = message.tool_calls_group
        # The live parent is authoritative. Ownership can change while older
        # messages are lazy-loaded or existing rows are regrouped, but a row
        # that currently contains the expander must never be hidden.
        if group is not None and group.get_parent() is message:
            self._active_compact_tool_group = group
            return False
        slots = message._tool_slots_in_order()
        has_outside_content = message._has_content_outside_tool_group()
        if slots:
            self._active_compact_tool_group = group
            return not has_outside_content
        if self._active_compact_tool_group is group:
            self._active_compact_tool_group = None
        return not has_outside_content

    def remove_message_widget(self, message):
        """Remove an empty streaming row while retaining any shared group."""
        row = message.get_ancestor(Gtk.ListBoxRow)
        if row is not None:
            row.set_visible(False)
            self._compact_hidden_rows.add(row)

    def restore_message_widget(self, message):
        """Re-show a row if deferred rendering added visible content to it."""
        row = message.get_ancestor(Gtk.ListBoxRow)
        if row is not None and row in self._compact_hidden_rows:
            row.set_visible(True)
            self._compact_hidden_rows.discard(row)

    def prune_compact_message_row(self, message):
        """Hide one protocol-only assistant row after its final render.

        A streamed continuation can finish before its last ``Message`` idle
        render has moved tool slots/text into the shared group.  In that
        window ``finish_compact_message`` cannot reliably classify the row,
        leaving an empty ListBox row beneath the expander.  Re-check the live
        widgets once the UI queue has drained and hide only rows with no
        content outside the group.  The row containing the live expander is
        always retained.
        """
        if not self.controller.newelle_settings.compact_mode:
            return GLib.SOURCE_REMOVE

        if message.is_user or message.streaming:
            return GLib.SOURCE_REMOVE
        if message._has_content_outside_tool_group():
            self.restore_message_widget(message)
            return GLib.SOURCE_REMOVE

        group = getattr(message, "tool_calls_group", None)
        group_child = (
            group
            if group is not None and group.get_parent() is message
            else None
        )
        if group_child is not None:
            # This is the row that visibly owns the expander, regardless
            # of whether cached ownership has caught up yet.
            self.restore_message_widget(message)
            return GLib.SOURCE_REMOVE
        child = message.get_first_child()
        while child is not None:
            if child.get_visible():
                self.restore_message_widget(message)
                return GLib.SOURCE_REMOVE
            child = child.get_next_sibling()

        slots = message._tool_slots_in_order()
        if not ((group is not None and group.slots) or slots) and str(
            getattr(message, "message", "") or ""
        ).strip():
            self.restore_message_widget(message)
            return GLib.SOURCE_REMOVE

        self.remove_message_widget(message)
        return GLib.SOURCE_REMOVE

    def prune_compact_empty_rows(self):
        """Reconcile all compact rows after regrouping or incremental load."""
        if not self.controller.newelle_settings.compact_mode:
            return GLib.SOURCE_REMOVE
        for message in self._message_widgets():
            self.prune_compact_message_row(message)
        return GLib.SOURCE_REMOVE

    def restore_hidden_compact_rows(self):
        for row in list(self._compact_hidden_rows):
            row.set_visible(True)
        self._compact_hidden_rows.clear()

    def _message_widgets(self):
        roots = list(self.messages_box)
        roots.extend(box.editing_message for box in self._message_bubbles()
                     if getattr(box, "editing_message", None) is not None)
        # Include live rows as well as bookkeeping roots for lazy wrappers
        # and compact message layouts.
        row = self.chat_list_block.get_first_child()
        while row is not None:
            roots.append(row)
            row = row.get_next_sibling()
        seen = set()
        for root in roots:
            stack = [root]
            while stack:
                widget = stack.pop()
                if isinstance(widget, Message):
                    marker = id(widget)
                    if marker not in seen:
                        seen.add(marker)
                        yield widget
                    continue
                child = widget.get_first_child() if widget is not None else None
                while child is not None:
                    stack.append(child)
                    child = child.get_next_sibling()

    def begin_streaming_scroll(self, force_follow=False):
        """Start a stream, preserving a paused scroll during automatic continuations."""
        return self.scroll_to_bottom(
            force_follow or self._is_at_bottom(self.chat_scroll.get_vadjustment())
        )

    def scroll_to_bottom(self, force=False):
        """Follow the newest content, optionally overriding a paused scroll.

        Tool results that need the user (command confirmations, questions) are
        inserted and expanded once the model turn has ended, i.e. while
        following may already be paused. Such prompts are useless below the
        viewport, so callers pass ``force`` to bring them back into view.
        """
        if force:
            self._follow_new_content = True
        return self.scrolled_chat()

    def scrolled_chat(self):
        """Follow new content only while the user has not scrolled away."""
        if self._deletion_scroll_pending or not self._follow_new_content:
            return GLib.SOURCE_REMOVE

        self.chat_scroll.queue_resize()
        if self._scroll_to_bottom_source_id is None:
            self._scroll_to_bottom_source_id = GLib.idle_add(self._do_scroll)
        return GLib.SOURCE_REMOVE

    def _do_scroll(self):
        """Move to the exact bottom without treating it as user input."""
        self._scroll_to_bottom_source_id = None
        if self._deletion_scroll_pending or not self._follow_new_content:
            return GLib.SOURCE_REMOVE

        adjustment = self.chat_scroll.get_vadjustment()
        bottom = max(
            adjustment.get_lower(),
            adjustment.get_upper() - adjustment.get_page_size(),
        )
        self._programmatic_scroll = True
        adjustment.set_value(bottom)
        self._last_scroll_value = adjustment.get_value()
        self._programmatic_scroll = False
        return GLib.SOURCE_REMOVE

    @staticmethod
    def _is_at_bottom(adjustment, tolerance=_SCROLL_BOTTOM_TOLERANCE_PX):
        bottom = max(
            adjustment.get_lower(),
            adjustment.get_upper() - adjustment.get_page_size(),
        )
        return bottom - adjustment.get_value() <= tolerance

    def _on_scroll_bounds_changed(self, adjustment, _pspec):
        """Keep following as streamed content increases the scrollable height."""
        if self._follow_new_content:
            self.scrolled_chat()

    def _on_user_scroll(self, _controller, _dx, dy):
        """Pause following as soon as the user wheels or swipes upward."""
        if dy < 0:
            self._pause_auto_scroll()
        return False

    def _pause_auto_scroll(self):
        self._follow_new_content = False
        if self._scroll_to_bottom_source_id is not None:
            GLib.source_remove(self._scroll_to_bottom_source_id)
            self._scroll_to_bottom_source_id = None

    def update_button_text(self):
        """Update clear chat, regenerate message and continue buttons, add offers"""
        for box in self._message_bubbles():
            if hasattr(box, "delete_button"):
                box.delete_button.set_sensitive(self.status)
        for btn in self.message_suggestion_buttons_array + self.message_suggestion_buttons_array_placeholder:
            btn.set_visible(False)
        self.button_clear.set_visible(False)
        self.button_continue.set_visible(False)
        self.regenerate_message_button.set_visible(False)
        self.chat_stop_button.set_visible(False)
        if self.status:
            if self.chat != []:
                self.button_clear.set_visible(True)
                if (
                    self.chat[-1]["User"] in ["Assistant", "Console"]
                    or self.last_error_box is not None
                ):
                    self.regenerate_message_button.set_visible(True)
                elif self.chat[-1]["User"] in ["Assistant", "Console", "User"]:
                    self.button_continue.set_visible(True)
        else:
            for btn in self.message_suggestion_buttons_array + self.message_suggestion_buttons_array_placeholder:
                btn.set_visible(False)
            self.button_clear.set_visible(False)
            self.button_continue.set_visible(False)
            self.regenerate_message_button.set_visible(False)
            self.chat_stop_button.set_visible(True)
        GLib.idle_add(self.scrolled_chat)

    def _add_drag_and_drop(self):
        drop_target = Gtk.DropTarget.new(GObject.TYPE_STRING, Gdk.DragAction.COPY)
        drop_target.connect("drop", self._on_drop)
        self.history_block.add_controller(drop_target)
        drop_target = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop_target.connect("drop", self._on_drop)
        self.history_block.add_controller(drop_target)

    def _on_drop(self, drop_target, value, x, y):
        """Handle drop event and emit files-dropped signal for the window to process."""
        self.emit("files-dropped", value)
        return True

    def _get_parent_window(self):
        """Get the parent Gtk.Window for transient dialogs."""
        if isinstance(self.window, Gtk.Window):
            return self.window
        if hasattr(self.window, 'window'):
            return self.window.window
        return None

    def _on_hide_warning_clicked(self, gesture, n_press, x, y, box):
        """Show a dialog asking the user if they want to hide the chat warning."""
        dialog = Adw.MessageDialog(
            transient_for=self._get_parent_window(),
            heading=_("Hide warning?"),
            body=_("Do you want to hide the warning at the top of the chat? You can re-enable it from the settings."),
            close_response="cancel",
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("hide", _("Hide"))
        dialog.set_response_appearance("hide", Adw.ResponseAppearance.SUGGESTED)
        dialog.connect("response", self._on_hide_warning_response, box)
        dialog.present()

    def _on_hide_warning_response(self, dialog, response, box):
        """Handle the response to the hide warning dialog."""
        if response == "hide":
            self.controller.settings.set_boolean("hide-warning", True)
            self.controller.newelle_settings.hide_warning = True
            # Reload the chat to reflect the new hide_warning setting
            self.show_chat()
        dialog.destroy()

    def send_bot_response(self, button):
        self.window.send_bot_response(button)

    def build_offers(self):
        """Build offers buttons, called by update_settings to update the number of buttons"""
        for text in range(self.offers):
            button = self._create_offer_button(text)
            self.offers_entry_block.append(button)
            self.message_suggestion_buttons_array.append(button)
        if self.empty_chat_placeholder is not None:
            self._build_placeholder_offers()

    def _create_offer_button(self, text):
        button = Gtk.Button(css_classes=["flat"], margin_start=6, margin_end=6)
        label = Gtk.Label(label=str(text), wrap=True, wrap_mode=Pango.WrapMode.CHAR, ellipsize=Pango.EllipsizeMode.END)
        button.set_child(label)
        button.connect("clicked", self.send_bot_response)
        button.set_visible(False)
        return button

    def _build_placeholder_offers(self):
        for text in range(self.offers):
            button_placeholder = Gtk.Button(css_classes=["card", "placeholder-suggestion"])
            label = Gtk.Label(
                label=str(text),
                xalign=0,
                wrap=True,
                wrap_mode=Pango.WrapMode.WORD_CHAR,
                lines=2,
                ellipsize=Pango.EllipsizeMode.END,
            )
            button_placeholder.set_child(label)
            button_placeholder.connect("clicked", self.send_bot_response)
            button_placeholder.set_visible(False)
            self.offers_entry_block_placeholder.append(button_placeholder)
            self.message_suggestion_buttons_array_placeholder.append(button_placeholder)
    
    def _build_buttons(self):
        # Stop chat button
        self.chat_stop_button = Gtk.Button(css_classes=["flat"])
        icon = Gtk.Image.new_from_gicon(Gio.ThemedIcon(name="media-playback-stop"))
        icon.set_icon_size(Gtk.IconSize.INHERIT)
        box = Gtk.Box(halign=Gtk.Align.CENTER)
        box.append(icon)
        label = Gtk.Label(label=_(" Stop"))
        box.append(label)
        self.chat_stop_button.set_child(box)
        self.chat_stop_button.connect("clicked", lambda btn: self.emit("stop-requested"))
        self.chat_stop_button.set_visible(False)

        self.chat_controls_entry_block.append(self.chat_stop_button)
        self.status = True
        # Clear chat button
        self.button_clear = Gtk.Button(css_classes=["flat"])
        icon = Gtk.Image.new_from_gicon(Gio.ThemedIcon(name="edit-clear-all-symbolic"))
        icon.set_icon_size(Gtk.IconSize.INHERIT)
        box = Gtk.Box(halign=Gtk.Align.CENTER)
        box.append(icon)
        label = Gtk.Label(label=_(" Clear"))
        box.append(label)
        self.button_clear.set_child(box)
        self.button_clear.connect("clicked", lambda btn: self.emit("clear-requested"))
        self.button_clear.set_visible(False)
        self.chat_controls_entry_block.append(self.button_clear)

        # Continue button
        self.button_continue = Gtk.Button(css_classes=["flat"])
        icon = Gtk.Image.new_from_gicon(
            Gio.ThemedIcon(name="media-seek-forward-symbolic")
        )
        icon.set_icon_size(Gtk.IconSize.INHERIT)
        box = Gtk.Box(halign=Gtk.Align.CENTER)
        box.append(icon)
        label = Gtk.Label(label=_(" Continue"))
        box.append(label)
        self.button_continue.set_child(box)
        self.button_continue.connect("clicked", lambda btn: self.emit("continue-requested"))
        self.button_continue.set_visible(False)
        self.chat_controls_entry_block.append(self.button_continue)

        # Regenerate message button
        self.regenerate_message_button = Gtk.Button(css_classes=["flat"])
        icon = Gtk.Image.new_from_gicon(Gio.ThemedIcon(name="view-refresh-symbolic"))
        icon.set_icon_size(Gtk.IconSize.INHERIT)
        box = Gtk.Box(halign=Gtk.Align.CENTER)
        box.append(icon)
        label = Gtk.Label(label=_(" Regenerate"))
        box.append(label)
        self.regenerate_message_button.set_child(box)
        self.regenerate_message_button.connect("clicked", lambda btn: self.emit("regenerate-requested"))
        self.regenerate_message_button.set_visible(False)
        self.chat_controls_entry_block.append(self.regenerate_message_button)

    def build_placeholder(self):
        tips = [
            {"title": _("Ask about a website"), "subtitle": _("Write #https://website.com in chat to ask information about a website"), "on_click": lambda : self.send_bot_response(Gtk.Button(label="#https://github.com/qwersyk/Newelle\nWhat is Newelle?"))},
            {"title": _("Check out our Extensions!"), "subtitle": _("We have a lot of extensions for different things. Check it out!"), "on_click": lambda: self.app.extension_action()},
            {"title": _("Chat with documents!"), "subtitle": _("Add your documents to your documents folder and chat using the information contained in them!"), "on_click": lambda : self.app.settings_action_paged("Memory")},
            {"title": _("Surf the web!"), "subtitle": _("Enable web search to allow the LLM to surf the web and provide up to date answers"), "on_click": lambda : self.app.settings_action_paged("Memory")},
            {"title": _("Mini Window"), "subtitle": _("Ask questions on the fly using the mini window mode"), "on_click": lambda : open_website("https://github.com/qwersyk/Newelle/?tab=readme-ov-file#mini-window-mode")},
            {"title": _("Text to Speech"), "subtitle": _("Newelle supports text-to-speech! Enable it in the settings"), "on_click": lambda : self.app.settings_action_paged("Voice")},
            {"title": _("Keyboard Shortcuts"), "subtitle": _("Control Newelle using Keyboard Shortcuts"), "on_click": lambda : self.app.on_shortcuts_action()},
            {"title": _("Prompt Control"), "subtitle": _("Newelle gives you 100% prompt control. Tune your prompts for your use."), "on_click": lambda : self.app.settings_action_paged("Prompts")},
            {"title": _("Thread Editing"), "subtitle": _("Check the programs and processes you run from Newelle"), "on_click": lambda : self.app.thread_editing_action()},
            {"title": _("Programmable Prompts"), "subtitle": _("You can add dynamic prompts to Newelle, with conditions and probabilities"), "on_click": lambda : open_website("https://github.com/qwersyk/Newelle/wiki/Prompt-variables")},
        ]
        self.tips_section = TipsCarousel(tips, 5)

        # Offers for placeholder
        self.offers_entry_block_placeholder = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=6,
            halign=Gtk.Align.FILL,
        )

        hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, halign=Gtk.Align.CENTER)
        application_logo = Gtk.Image(icon_name=SCHEMA_ID, pixel_size=96, margin_bottom=12, css_classes=["new-chat-logo"])
        hero.append(application_logo)
        title_label = Gtk.Label(label=_("New Chat"), css_classes=["title-1"], wrap=True, justify=Gtk.Justification.CENTER)
        hero.append(title_label)
        subtitle_label = Gtk.Label(
            label=_("Ask anything to start a new conversation"),
            css_classes=["dim-label"],
            wrap=True,
            justify=Gtk.Justification.CENTER,
        )
        hero.append(subtitle_label)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        content.append(hero)
        content.append(self.offers_entry_block_placeholder)
        content.append(self.tips_section)

        clamp = Adw.Clamp(
            maximum_size=520,
            tightening_threshold=360,
            valign=Gtk.Align.CENTER,
            vexpand=True,
            margin_top=24,
            margin_bottom=24,
            margin_start=18,
            margin_end=18,
            child=content,
        )

        # Use a scrolled window for the placeholder to ensure everything is reachable
        self.empty_chat_placeholder = Gtk.ScrolledWindow(hexpand=True, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.empty_chat_placeholder.set_child(clamp)

    def _finalize_message_display(self, generation_finished=True):
        """Update UI state after message display.

        A model turn can finish rendering while its tool calls are still
        running.  In that case the overall generation is still active and the
        stop controls must remain visible until the tool chain has completed.
        """
        GLib.idle_add(self.update_button_text)
        if generation_finished:
            self.status = True
            self.chat_stop_button.set_visible(False)
    
    # Message display functions 
    def show_message(
        self,
        message_label,
        restore=False,
        id_message=-1,
        is_user=False,
        return_widget=False,
        newelle_error=False,
        prompt: str | None = None,
    ):
        """Show a message in the chat."""
        if id_message == -1:
            id_message = len(self.chat)
        self.hide_placeholder()
        # Handle empty/whitespace messages
        if message_label == " " * len(message_label) and not is_user:
            if not restore:
                self.chat.append({"User": "Assistant", "Message": message_label, "Profile": self.controller.newelle_settings.current_profile})
                self.add_prompt(prompt)
                self._finalize_message_display()
            GLib.idle_add(self.scrolled_chat)
            if not restore:
                self.controller.schedule_save()
            return None

        # Handle error messages
        if newelle_error:
            if not restore:
                self._finalize_message_display()
            self.last_error_box = self.add_message(
                "Error",
                Gtk.Label(
                    label=markwon_to_pango(message_label),
                    use_markup=True,
                    wrap=True,
                    margin_top=10,
                    margin_end=10,
                    margin_bottom=10,
                    margin_start=10,
                    selectable=True
                ),
            )
            GLib.idle_add(self.scrolled_chat)
            self.controller.schedule_save()
            return None

        # Initialize message UUID for assistant messages
        msg_uuid = 0
        if not is_user:
            if not restore:
                msg_uuid = int(uuid.uuid4())
                self.chat.append({"User": "Assistant", "Message": message_label, "UUID": msg_uuid, "Profile": self.controller.newelle_settings.current_profile})
                self.add_prompt(prompt)
            else:
                msg_uuid = self.chat[id_message].get("UUID", 0)

        tool_group = self.get_compact_tool_group(
            id_message,
            message_label,
            is_user=is_user,
        )

        # Create Message widget
        # Note: Message widget acts as the 'box' that was previously built manually
        message_widget = Message(
            message_label, 
            is_user, 
            self, 
            id_message=id_message, 
            chunk_uuid=msg_uuid, 
            restore=restore,
            tool_group=tool_group,
        )

        if not is_user and self.controller.newelle_settings.compact_mode:
            # Queue after Message's render idle so continuation rows can be
            # pruned even when this widget is returned for lazy insertion.
            GLib.idle_add(self.prune_compact_message_row, message_widget)

        if return_widget:
            return message_widget
            
        profile = self.chat[id_message].get("Profile", self.controller.newelle_settings.current_profile) if not is_user else None
        self.add_message("User" if is_user else "Assistant", message_widget, id_message=id_message, editable=True, profile_name=profile)

        if not restore:
            self._finalize_message_display()
            self.controller.schedule_save()
            
        return None

    def _add_skill_message(self, id_message):
        """Display a skill activation as an Assistant message with SkillWidget."""
        skill_name = self.chat[id_message].get("skill_name", "")
        skill = None
        if hasattr(self.controller, "skill_manager"):
            skill = self.controller.skill_manager.skills.get(skill_name)
        if skill is not None:
            resource_count = len(self.controller.skill_manager._list_resources(skill.base_dir))
            widget = SkillWidget(skill.name, skill.description, resource_count)
        else:
            widget = SkillWidget(skill_name, "", 0)
        profile = self.chat[id_message].get("Profile", self.controller.newelle_settings.current_profile)
        self.add_message("Assistant", widget, id_message=id_message, editable=True, profile_name=profile)

    def _make_avatar(self, profile_name=None, size=36):
        """Build the assistant's profile avatar (profile picture, initials fallback)."""
        name = profile_name or self.controller.newelle_settings.current_profile
        profile_settings = self.controller.newelle_settings.profile_settings or {}
        picture = profile_settings.get(name, {}).get("picture") if isinstance(profile_settings, dict) else None
        if picture and isinstance(picture, str) and os.path.exists(picture):
            try:
                return Adw.Avatar(
                    custom_image=Gdk.Texture.new_from_filename(picture),
                    text=name,
                    show_initials=True,
                    size=size,
                )
            except Exception:
                pass
        return Adw.Avatar(text=name, show_initials=True, size=size)

    def _is_continuation(self, user_type, id_message, profile_name=None):
        """True when the previous real chat entry is the same sender, so consecutive
        messages can be grouped (avatar/name hidden)."""
        if id_message is None or id_message <= 0 or id_message > len(self.chat):
            return False

        def side(u):
            if u in ("Assistant", "Command"):
                return "assistant"
            if u in ("User", "File", "Folder"):
                return "user"
            return None

        cur_side = side(user_type)
        if cur_side is None:
            return False
        # Walk back past Console/tool-output entries and hidden empty assistant
        # protocol rows. Empty rows are retained in stored history for tool
        # context, but must not suppress the first visible assistant header.
        j = id_message - 1
        while j >= 0:
            entry = self.chat[j]
            if entry.get("User") == "Console" or entry.get("ToolContext"):
                j -= 1
                continue
            if entry.get("User") == "Assistant" and not str(
                entry.get("Message", "")
            ).strip():
                j -= 1
                continue
            break
        if j < 0:
            return False
        prev = self.chat[j]
        if side(prev.get("User")) != cur_side:
            return False
        if cur_side == "assistant":
            cur_p = profile_name
            prev_p = prev.get("Profile")
            if cur_p and prev_p and cur_p != prev_p:
                return False
        return True

    def _set_tray_visible(self, toolbar, visible: bool):
        """Set the visibility of the action toolbar/tray while keeping it allocated."""
        if visible:
            toolbar.set_opacity(1.0)
            toolbar.set_can_target(True)
        else:
            toolbar.set_opacity(0.0)
            toolbar.set_can_target(False)

    def _wire_row_hover(self, row, toolbar):
        """Reveal the action toolbar on hover; keep it visible while editing."""
        ev = Gtk.EventControllerMotion.new()

        def _on_enter(_x, _y, _d):
            self._set_tray_visible(toolbar, True)

        def _on_leave(_d):
            if toolbar.get_visible_child_name() != "apply":
                self._set_tray_visible(toolbar, False)

        ev.connect("enter", _on_enter)
        ev.connect("leave", _on_leave)
        row.add_controller(ev)

    def _arrange_message(self, user_type, bubble, profile_name=None):
        """Lay a bubble out as a chat row."""
        toolbar = getattr(bubble, "action_toolbar", None)
        continuation = getattr(bubble, "is_continuation", False)

        # Assistant side: avatar + name + plain bubble (hidden on continuation)
        if user_type in ("Assistant", "Command"):
            inner = Gtk.Box(
                orientation=Gtk.Orientation.HORIZONTAL,
                spacing=10,
                margin_top=2 if continuation else 8,
                margin_bottom=8,
                margin_start=8,
                margin_end=8,
                halign=Gtk.Align.FILL,
            )
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True, halign=Gtk.Align.FILL)
            avatar = self._make_avatar(profile_name)
            avatar.set_valign(Gtk.Align.START)
            spacer = Gtk.Box()
            spacer.set_size_request(36, 1)
            name = profile_name or self.controller.newelle_settings.current_profile
            label = Gtk.Label(label=name, halign=Gtk.Align.START, xalign=0,
                              css_classes=["bubble-sender"])
            avatar.set_visible(not continuation)
            label.set_visible(not continuation)
            spacer.set_visible(continuation)
            inner.append(avatar)
            inner.append(spacer)
            # Keep message actions in the sender/header line.  This gives the
            # toolbar a dedicated horizontal slot without adding a vertical
            # band above message content or overlaying controls in the bubble.
            header = Gtk.Box(
                orientation=Gtk.Orientation.HORIZONTAL,
                hexpand=True,
                halign=Gtk.Align.FILL,
            )
            header.append(label)
            if toolbar is not None:
                toolbar.set_halign(Gtk.Align.END)
                toolbar.set_valign(Gtk.Align.CENTER)
                toolbar.set_margin_end(8)
                header.append(toolbar)
            col.append(header)
            col.append(bubble)
            bubble.sender_widgets = (inner, avatar, spacer, label)
            inner.append(col)
            if toolbar is not None:
                self._wire_row_hover(inner, toolbar)
            return inner

        if user_type in ("User", "File", "Folder"):
            row = Gtk.Box(
                orientation=Gtk.Orientation.HORIZONTAL,
                margin_top=8,
                margin_bottom=8,
                margin_start=8,
                margin_end=8,
                halign=Gtk.Align.FILL,
            )
            group = Gtk.Box(
                orientation=Gtk.Orientation.HORIZONTAL,
                spacing=4,
                halign=Gtk.Align.END,
            )
            bubble.set_halign(Gtk.Align.END)
            if toolbar is not None:
                toolbar.set_valign(Gtk.Align.CENTER)
                group.append(toolbar)
                self._wire_row_hover(row, toolbar)
            group.append(bubble)
            row.append(group)
            return row

        # Status (Done/Error): left-aligned bubble, no avatar
        bubble.set_halign(Gtk.Align.START)
        bubble.set_margin_start(8)
        bubble.set_margin_end(8)
        return bubble

    def add_message(self, user, message=None, id_message=None, editable=False, profile_name=None):
        """Add a message to the chat and return the box

        Args:
            user (): if the message is send by a user
            message (): message label
            id_message (): id of the message
            editable (): if the message is editable
        Returns:
           message box
        """
        box = Gtk.Box(
            css_classes=["bubble"],
            margin_top=6,
            margin_start=0,
            margin_bottom=6,
            margin_end=0,
            halign=Gtk.Align.FILL,
        )
        if id_message is None and user in ("User", "Assistant", "Command", "File", "Folder"):
            id_message = len(self.chat) - 1
        self._track_message_box(box, id_message, user, profile_name)
        self.messages_box.append(box)
        # Group consecutive messages from the same sender (hide avatar/name)
        box.is_continuation = self._is_continuation(user, id_message, profile_name)

        # Update lazy_loaded_end when a message is displayed beyond the current range
        if self.lazy_load_enabled and id_message is not None:
            if id_message >= self.lazy_loaded_end:
                self.lazy_loaded_end = id_message + 1

        # Create overlay for branch button positioning
        overlay = Gtk.Overlay(hexpand=True, vexpand=True)
        box.append(overlay)

        # Create content box to hold message content (horizontal layout)
        content_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, hexpand=True, vexpand=True)
        overlay.set_child(content_box)

        # Create edit controls
        if editable:
            apply_edit_stack = self.build_edit_box(box, str(id_message), user == "Assistant")
            evk = Gtk.GestureClick.new()
            evk.connect("pressed", self.edit_message, box, apply_edit_stack)
            evk.set_name(str(id_message))
            box.message_controls.append(evk)
            evk.set_button(3)
            box.add_controller(evk)

            self._set_tray_visible(apply_edit_stack, False)
            apply_edit_stack.add_css_class("message-actions")
            # Placed in the row (and hover-wired) by _arrange_message.
            box.action_toolbar = apply_edit_stack

        if user == "User":
            box.set_css_classes(["bubble", "user"])
        if user == "Assistant" or user=="Command":
            # Assistant messages are plain text (no bubble)
            box.set_css_classes([])
        if user == "Done":
            box.set_css_classes(["bubble", "done"])
        if user == "Error":
            box.set_css_classes(["bubble", "failed"])
        if user == "File":
            box.set_css_classes(["bubble", "file"])
        if user == "Folder":
            box.set_css_classes(["bubble", "folder"])
        if user == "WarningNoVirtual":
            icon = Gtk.Image.new_from_gicon(Gio.ThemedIcon(name="dialog-warning"))
            icon.set_icon_size(Gtk.IconSize.LARGE)
            icon.set_properties(
                margin_top=10, margin_start=20, margin_bottom=10, margin_end=10
            )
            box_warning = Gtk.Box(
                halign=Gtk.Align.CENTER,
                orientation=Gtk.Orientation.HORIZONTAL,
                css_classes=["warning", "heading"],
                tooltip_text=_("Click to hide this warning"),
            )
            box_warning.set_cursor(Gdk.Cursor.new_from_name("pointer", None))
            box_warning.append(icon)

            label = Gtk.Label(
                label=_(
                    "The neural network has access to your computer and any data in this chat and can run commands, be careful, we are not responsible for the neural network. Do not share any sensitive information."
                ),
                margin_top=10,
                margin_start=10,
                margin_bottom=10,
                margin_end=10,
                wrap=True,
                wrap_mode=Pango.WrapMode.WORD_CHAR,
            )
            box_warning.append(label)

            click_gesture = Gtk.GestureClick.new()
            click_gesture.connect("pressed", self._on_hide_warning_clicked, box)
            box_warning.add_controller(click_gesture)

            content_box.append(box_warning)
            box.set_halign(Gtk.Align.CENTER)
            box.set_css_classes(["bubble", "message-warning"])
            box.set_margin_start(40)
            box.set_margin_end(40)
        elif user == "Disclaimer":
            icon = Gtk.Image.new_from_gicon(Gio.ThemedIcon(name="user-info-symbolic"))
            icon.set_icon_size(Gtk.IconSize.LARGE)
            icon.set_properties(
                margin_top=10, margin_start=20, margin_bottom=10, margin_end=10
            )
            box_warning = Gtk.Box(
                halign=Gtk.Align.CENTER,
                orientation=Gtk.Orientation.HORIZONTAL,
                css_classes=["heading"],
                tooltip_text=_("Click to hide this warning"),
            )
            box_warning.set_cursor(Gdk.Cursor.new_from_name("pointer", None))
            box_warning.append(icon)

            label = Gtk.Label(
                label=_(
                    "The neural network has access to any data in this chat, be careful, we are not responsible for the neural network. Do not share any sensitive information."
                ),
                margin_top=10,
                margin_start=10,
                margin_bottom=10,
                margin_end=10,
                wrap=True,
                wrap_mode=Pango.WrapMode.WORD_CHAR,
            )
            box_warning.append(label)

            click_gesture = Gtk.GestureClick.new()
            click_gesture.connect("pressed", self._on_hide_warning_clicked, box)
            box_warning.add_controller(click_gesture)

            content_box.append(box_warning)
            box.set_halign(Gtk.Align.CENTER)
            box.set_css_classes(["bubble"])
            box.set_margin_start(40)
            box.set_margin_end(40)
        elif message is not None:
            content_box.append(message)
        # Lay the bubble out as a chat row (warnings stay as centered bare bubbles)
        if user in ("User", "Assistant", "Command", "Done", "Error", "File", "Folder"):
            self.chat_list_block.append(self._arrange_message(user, box, profile_name))
        else:
            self.chat_list_block.append(box)
        return box

    def build_edit_box(self, box, id, has_prompt: bool = True):
        """Build the floating action toolbar for a message.

        Returns a Gtk.Stack showing the action buttons ("edit") normally and
        apply/cancel ("apply") while the message is being edited.
        """
        apply_edit_stack = Gtk.Stack()
        # Size to the visible child so the toolbar shrinks to the apply/cancel
        # buttons while editing instead of keeping the full action-row width.
        apply_edit_stack.set_hhomogeneous(False)
        apply_edit_stack.set_vhomogeneous(False)

        # Apply / cancel (shown while editing)
        apply_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        apply_button = Gtk.Button(
            icon_name="check-plain-symbolic",
            css_classes=["flat", "success"],
            valign=Gtk.Align.CENTER,
            name=id,
        )
        apply_button.set_tooltip_text(_("Apply"))
        apply_button.connect("clicked", self.apply_edit_message, box, apply_edit_stack)
        cancel_button = Gtk.Button(
            icon_name="circle-crossed-symbolic",
            css_classes=["flat", "destructive-action"],
            valign=Gtk.Align.CENTER,
            name=id,
        )
        cancel_button.set_tooltip_text(_("Cancel"))
        cancel_button.connect("clicked", self.cancel_edit_message, box, apply_edit_stack)
        apply_box.append(apply_button)
        apply_box.append(cancel_button)

        # Action buttons (shown on hover) - single horizontal row
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        edit_button = Gtk.Button(
            icon_name="document-edit-symbolic",
            css_classes=["flat", "success"],
            valign=Gtk.Align.CENTER,
            name=id,
        )
        edit_button.set_tooltip_text(_("Edit"))
        edit_button.connect("clicked", self.edit_message, None, None, None, box, apply_edit_stack)
        copy_button = Gtk.Button(
            icon_name="edit-copy-symbolic",
            css_classes=["flat", "accent"],
            valign=Gtk.Align.CENTER,
        )
        copy_button.set_tooltip_text(_("Copy"))
        copy_button.connect("clicked", lambda btn: self.copy_message(btn, box.message_index))
        actions.append(edit_button)
        actions.append(copy_button)
        if box.message_user not in ("File", "Folder"):
            # Those messages only contain a path, there is no text to read
            speak_button = Gtk.Button(
                icon_name="audio-speakers-symbolic",
                css_classes=["flat", "accent"],
                valign=Gtk.Align.CENTER,
            )
            speak_button.set_tooltip_text(_("Read aloud"))
            speak_button.connect("clicked", lambda btn: self.read_message_aloud(box))
            box.speak_button = speak_button
            actions.append(speak_button)
        if has_prompt:
            info_button = Gtk.Button(
                icon_name="question-round-outline-symbolic",
                css_classes=["flat"],
                valign=Gtk.Align.CENTER,
            )
            info_button.set_tooltip_text(_("Show prompt"))
            info_button.connect("clicked", lambda btn: self.show_prompt(btn, box.message_index))
            actions.append(info_button)
        branch_button = Gtk.Button(
            icon_name="branch-symbolic",
            css_classes=["flat", "warning"],
            valign=Gtk.Align.CENTER,
            name=id,
        )
        branch_button.set_tooltip_text(_("Branch chat"))
        branch_button.connect("clicked", lambda btn: self.emit("branch-requested", box.message_index))
        actions.append(branch_button)
        remove_button = Gtk.Button(
            icon_name="user-trash-symbolic",
            css_classes=["flat", "destructive-action"],
            valign=Gtk.Align.CENTER,
            name=id,
        )
        remove_button.set_tooltip_text(_("Delete"))
        remove_button.connect("clicked", self.delete_message, box)
        box.delete_button = remove_button
        remove_button.set_sensitive(self.status)
        box.message_controls.extend((apply_button, cancel_button, edit_button, branch_button, remove_button))
        actions.append(remove_button)

        apply_edit_stack.add_named(apply_box, "apply")
        apply_edit_stack.add_named(actions, "edit")
        apply_edit_stack.set_visible_child_name("edit")
        return apply_edit_stack



    def apply_edit_message(self, gesture, box: Gtk.Box, apply_edit_stack: Gtk.Stack):
        """Apply edit for a message

        Args:
            gesture (): widget with the id of the message to edit as name
            box: box of the message
            apply_edit_stack: stack with the edit controls
        """
        if not self.status:
            return
        entry = self.edit_entries[box.message_index]
        # Delete message
        if entry.get_text() == "":
            self.delete_message(gesture, box)
            return

        self.focus_input()
        overlay = box.get_first_child()
        if overlay is None:
            return
        content_box = overlay.get_child()
        if content_box is None:
            return

        apply_edit_stack.set_visible_child_name("edit")
        self.chat[int(gesture.get_name())]["Message"] = entry.get_text()
        self._tool_call_cache.clear()
        self._tool_chain_starts.clear()
        self.controller.schedule_save()
        content_box.remove(entry)
        content_box.append(
            self.show_message(
                entry.get_text(),
                restore=True,
                id_message=int(gesture.get_name()),
                is_user=self.chat[int(gesture.get_name())]["User"] == "User",
                return_widget=True,
            )
        )
        box.editing_message = None
        del self.edit_entries[int(gesture.get_name())]
        # Editing a compacted message invalidates the saved checkpoint.
        self.refresh_compaction_marker()


    def cancel_edit_message(self, gesture, box: Gtk.Box, apply_edit_stack: Gtk.Stack):
        """Restore the old message

        Args:
            gesture (): widget with the id of the message to edit as name
            box: box of the message
            apply_edit_stack: stack with the edit controls
        """
        entry = self.edit_entries[int(gesture.get_name())]
        self.focus_input()

        overlay = box.get_first_child()
        if overlay is None:
            return
        content_box = overlay.get_child()
        if content_box is None:
            return

        apply_edit_stack.set_visible_child_name("edit")
        content_box.remove(entry)
        old_message = getattr(box, "editing_message", None)
        if old_message is not None:
            content_box.append(old_message)
        else:
            content_box.append(
                self.show_message(
                    self.chat[box.message_index]["Message"],
                    restore=True,
                    id_message=box.message_index,
                    is_user=self.chat[box.message_index]["User"] == "User",
                    return_widget=True,
                )
            )
        box.editing_message = None
        del self.edit_entries[int(gesture.get_name())]

    @staticmethod
    def _track_message_box(box, index, user, profile):
        box.message_index = index
        box.message_user = user
        box.message_profile = profile
        box.message_controls = []
        box.speech_request = None

    def _message_bubbles(self):
        """Find message wrappers in bookkeeping and the live ListBox."""
        roots = list(self.messages_box)
        row = self.chat_list_block.get_first_child()
        while row is not None:
            roots.append(row)
            row = row.get_next_sibling()
        seen = set()
        while roots:
            widget = roots.pop()
            if widget in seen:
                continue
            # Retain wrappers: GTK may recreate intermediate Python objects,
            # whose recycled ids could otherwise skip a different subtree.
            seen.add(widget)
            if hasattr(widget, "message_index"):
                yield widget
                continue
            child = widget.get_first_child()
            while child is not None:
                roots.append(child)
                child = child.get_next_sibling()

    def _reconcile_deleted_tool_groups(self, messages, removed, regroup=True):
        """Transfer live expanders and regroup surviving slots without restoring tools."""
        for message in removed:
            # Invalidate any queued initial render of a now-deleted message.
            message._render_serial += 1
            group = message.tool_calls_group
            if group is not None:
                for slot in message._tool_slots_in_order():
                    group.remove_slot(slot)
                for widget in list(message._compact_moved_widgets):
                    group.remove_auxiliary_widget(widget)
                message._compact_moved_widgets.clear()

        if not regroup:
            # Truncating the tail leaves all surviving indices and chains
            # intact. Keep their widgets instead of reparsing those chains.
            removed = set(removed)
            self._compact_tool_groups = {
                start: group for start, group in self._compact_tool_groups.items()
                if group.owner_message not in removed
            }
            self._active_compact_tool_group = next(
                reversed(self._compact_tool_groups.values()), None
            )
            return

        survivors = [message for message in messages if message not in removed]
        groups = {}
        for message in sorted(survivors, key=lambda item: item.id_message):
            group = message.tool_calls_group
            if group is None:
                continue
            owner = getattr(group, "owner_message", None)
            if owner in removed:
                parent = group.get_parent()
                if parent is not None:
                    parent.remove(group)
                group.owner_message = message
            if self.controller.newelle_settings.compact_mode:
                key = self._tool_chain_start(message.id_message)
                target = groups.setdefault(key, group)
                if target is not group:
                    message._restore_intermediate_widgets()
                    message.attach_tool_group(target)
                message._attach_compact_tool_group()
            else:
                groups[message.id_message] = group
        self._compact_tool_groups = groups
        self._active_compact_tool_group = next(reversed(groups.values()), None)
        if self.controller.newelle_settings.compact_mode:
            for message in survivors:
                self.prune_compact_message_row(message)

    def remove_chat_suffix(self, start):
        """Remove a response and its live row without rebuilding older messages."""
        if not 0 <= start <= len(self.chat):
            return

        self._deletion_generation += 1
        generation = self._deletion_generation
        self._deletion_scroll_pending = True
        if self._scroll_to_bottom_source_id is not None:
            GLib.source_remove(self._scroll_to_bottom_source_id)
            self._scroll_to_bottom_source_id = None

        bubbles = list(self._message_bubbles())
        rows = {
            bubble.get_ancestor(Gtk.ListBoxRow) for bubble in bubbles
            if bubble.message_index is not None and bubble.message_index >= start
        }
        if self.last_error_box is not None:
            rows.add(self.last_error_box.get_ancestor(Gtk.ListBoxRow))

        messages = list(self._message_widgets())
        removed = [message for message in messages if message.id_message >= start]
        rows.update(message.get_ancestor(Gtk.ListBoxRow) for message in removed)
        rows.discard(None)
        for message in removed:
            message.cancel_streaming()
        self._reconcile_deleted_tool_groups(messages, removed, regroup=False)

        del self.chat[start:]
        self._tool_call_cache.clear()
        self._tool_chain_starts.clear()
        self.edit_entries = {i: entry for i, entry in self.edit_entries.items() if i < start}
        self.lazy_loaded_start = min(self.lazy_loaded_start, start)
        self.lazy_loaded_end = min(self.lazy_loaded_end, start)
        if self._pending_load_range is not None:
            self._pending_load_range[:] = [min(i, start) for i in self._pending_load_range]
        self.messages_box[:] = [box for box in self.messages_box
                                if box.get_ancestor(Gtk.ListBoxRow) not in rows]
        for row in rows:
            self._compact_hidden_rows.discard(row)
            self.chat_list_block.remove(row)
        self.last_error_box = None
        self.refresh_compaction_marker()
        if not self.chat:
            self.show_placeholder()

        # Ignore adjustment changes until GTK has allocated the shorter list.
        # A tail removal does not move surviving rows, so a paused viewport
        # needs no repositioning; an actively followed chat stays at the bottom.
        first_frame = True

        def finish_removal(_widget, _clock):
            nonlocal first_frame
            if generation != self._deletion_generation:
                return GLib.SOURCE_REMOVE
            if first_frame:
                first_frame = False
                return GLib.SOURCE_CONTINUE
            self._deletion_scroll_pending = False
            self._last_scroll_value = self.chat_scroll.get_vadjustment().get_value()
            self.scrolled_chat()
            return GLib.SOURCE_REMOVE

        if self.get_mapped():
            self.chat_list_block.add_tick_callback(finish_removal)
        else:
            self._deletion_scroll_pending = False

    def delete_message(self, gesture, box):
        """Remove one record and its Console results without rebuilding the chat."""
        if not self.status:
            return
        if box.speech_request is not None:
            box.speech_request.tts.stop()
        idx = box.message_index
        if idx is None or not 0 <= idx < len(self.chat):
            return
        end = idx + 1
        # Tool images/context are stored as synthetic ToolContext user entries
        # right after their Console result; leaving them behind would send
        # orphaned user messages to the model.
        while end < len(self.chat) and (
            self.chat[end].get("User") == "Console" or self.chat[end].get("ToolContext")
        ):
            end += 1
        count = end - idx

        def reindex(index):
            if index is None or index < idx:
                return index
            return index - count if index >= end else idx

        bubbles = list(self._message_bubbles())
        messages = list(self._message_widgets())
        removed_messages = [m for m in messages if idx <= m.id_message < end]
        removed_rows = {
            bubble.get_ancestor(Gtk.ListBoxRow)
            for bubble in bubbles
            if bubble.message_index is not None and idx <= bubble.message_index < end
        }
        removed_rows.discard(None)

        adjustment = self.chat_scroll.get_vadjustment()
        old_value = adjustment.get_value()
        anchor = None
        offset = 0
        row = self.chat_list_block.get_first_child()
        while row is not None:
            if row not in removed_rows and row.get_visible():
                valid, bounds = row.compute_bounds(self.chat_list_block)
                if valid and bounds.get_y() + bounds.get_height() > old_value:
                    anchor = row
                    offset = bounds.get_y() - old_value
                    break
            row = row.get_next_sibling()
        self._pause_auto_scroll()
        self._deletion_generation += 1
        deletion_generation = self._deletion_generation
        self._deletion_scroll_pending = True

        del self.chat[idx:end]
        self._tool_call_cache.clear()
        self._tool_chain_starts.clear()
        self.edit_entries = {reindex(i): entry for i, entry in self.edit_entries.items()
                             if not idx <= i < end}
        self.lazy_loaded_start = reindex(self.lazy_loaded_start)
        self.lazy_loaded_end = reindex(self.lazy_loaded_end)
        if self._pending_load_range is not None:
            self._pending_load_range[:] = [reindex(i) for i in self._pending_load_range]

        for bubble in bubbles:
            index = bubble.message_index
            if index is None:
                continue
            if idx <= index < end:
                continue
            bubble.message_index = reindex(index)
            for control in bubble.message_controls:
                control.set_name(str(bubble.message_index))
            continuation = self._is_continuation(
                bubble.message_user, bubble.message_index, bubble.message_profile)
            if continuation != bubble.is_continuation:
                bubble.is_continuation = continuation
                if hasattr(bubble, "sender_widgets"):
                    inner, avatar, spacer, label = bubble.sender_widgets
                    inner.set_margin_top(2 if continuation else 8)
                    avatar.set_visible(not continuation)
                    label.set_visible(not continuation)
                    spacer.set_visible(continuation)
        for message in messages:
            if message not in removed_messages:
                message.reindex_after_deletion(idx, end)
        self._reconcile_deleted_tool_groups(messages, removed_messages)

        for row in removed_rows:
            self._compact_hidden_rows.discard(row)
            self.messages_box[:] = [item for item in self.messages_box
                                    if item is not row and item.get_ancestor(Gtk.ListBoxRow) is not row]
            self.chat_list_block.remove(row)
        self.controller.schedule_save()
        if not self.chat:
            self.show_placeholder()
        self.update_button_text()
        self.refresh_compaction_marker()

        # Tick callbacks precede layout. Wait one frame for GTK to allocate
        # the shortened history before restoring the surviving row's offset.
        first_frame = True

        def restore_scroll(_widget, _clock):
            nonlocal first_frame
            if deletion_generation != self._deletion_generation:
                return GLib.SOURCE_REMOVE
            if first_frame:
                first_frame = False
                return GLib.SOURCE_CONTINUE
            value = old_value
            if anchor is not None and anchor.get_parent() is self.chat_list_block:
                valid, bounds = anchor.compute_bounds(self.chat_list_block)
                if valid:
                    value = bounds.get_y() - offset
            self._programmatic_scroll = True
            adjustment.set_value(max(adjustment.get_lower(), min(
                value, adjustment.get_upper() - adjustment.get_page_size())))
            self._last_scroll_value = adjustment.get_value()
            self._programmatic_scroll = False
            self._deletion_scroll_pending = False
            return GLib.SOURCE_REMOVE

        if self.chat:
            self.chat_list_block.add_tick_callback(restore_scroll)
        else:
            self._deletion_scroll_pending = False

    def add_prompt(self, prompt):
        """Store prompt text on the most recently appended chat entry."""
        if prompt is not None and self.chat:
            self.chat[-1]["Prompt"] = prompt

    def show_prompt(self, button, id):
        """Show the token, cache and cost details of the prompt of a message

        Args:
            id (): id of the message whose prompt is shown
        """
        from .prompt_details import PromptDetailsDialog

        dialog = PromptDetailsDialog(
            self.chat[id],
            self.controller.settings,
            on_open_usage=lambda: self.app.settings_action_paged("Usage"),
        )
        dialog.present(self.get_root())

    def copy_message(self, button, id):
        """Copy a message

        Args:
            id (): id of the message to copy
        """
        display = Gdk.Display.get_default()
        if display is None or len(self.chat) <= id:
            return
        clipboard = display.get_clipboard()
        clipboard.set_content(
            Gdk.ContentProvider.new_for_value(self.chat[id]["Message"])
        )
        button.set_icon_name("object-select-symbolic")
        GLib.timeout_add(2000, lambda: button.set_icon_name("edit-copy-symbolic"))

    def read_message_aloud(self, box):
        """Read a message aloud with the TTS program, pressing the button again stops it

        Args:
            box: box of the message
        """
        speech = box.speech_request
        if speech is not None:
            # Drops the request even if its audio has not been generated yet
            speech.tts.stop()
            box.speak_button.set_sensitive(False)
            return

        index = box.message_index
        if index is None or not 0 <= index < len(self.chat):
            return
        message = clean_message_tts(
            self.chat[index]["Message"],
            quoted_only=self.controller.newelle_settings.tts_quoted_only,
        )
        if not message.strip():
            self.window.notification_block.add_toast(
                Adw.Toast(title=_("This message has nothing to read aloud"), timeout=2)
            )
            return

        # Only one message of the chat is read at a time
        if self._speech_request is not None:
            self._speech_request.tts.stop()
            self._end_speech(self._speech_request)

        tts = self.controller.handlers.tts
        speech = SpeechRequest(box, tts)

        def on_start():
            # The signal is emitted by the thread running the playback
            if threading.current_thread() is speech.thread:
                GLib.idle_add(self._set_speech_playing, speech)

        token = tts.connect("start", on_start)
        box.speech_request = speech
        self._speech_request = speech
        button = box.speak_button
        button.set_tooltip_text(_("Stop"))
        if tts.streaming_enabled():
            button.set_icon_name("media-playback-stop-symbolic")
        else:
            # The audio is generated completely before the playback starts
            button.set_child(Gtk.Spinner(spinning=True))

        def play():
            error = None
            try:
                tts.play(message)
            except Exception as e:
                traceback.print_exc()
                error = e
            finally:
                tts.disconnect(token)
            GLib.idle_add(self._on_speech_finished, speech, error)

        speech.thread = threading.Thread(target=play, daemon=True)
        speech.thread.start()

    def _set_speech_playing(self, speech):
        box = speech.box
        if box.speech_request is speech:
            box.speak_button.set_child(None)
            box.speak_button.set_icon_name("media-playback-stop-symbolic")
        return GLib.SOURCE_REMOVE

    def _end_speech(self, speech):
        """Restore the read aloud button of a request that ended or was replaced"""
        box = speech.box
        if box.speech_request is speech:
            box.speech_request = None
            box.speak_button.set_child(None)
            box.speak_button.set_icon_name("audio-speakers-symbolic")
            box.speak_button.set_tooltip_text(_("Read aloud"))
            box.speak_button.set_sensitive(True)
        if self._speech_request is speech:
            self._speech_request = None

    def _on_speech_finished(self, speech, error):
        if error is not None and speech.box.speech_request is speech:
            self.window.notification_block.add_toast(
                Adw.Toast(title=_("Could not read the message aloud"), timeout=2)
            )
        self._end_speech(speech)
        return GLib.SOURCE_REMOVE

    def edit_message(
        self, gesture, data, x, y, box: Gtk.Box, apply_edit_stack: Gtk.Stack
    ):
        """Edit message on right click or button click

        Args:
            gesture (): widget with the id of the message to edit as name
            data (): ignored
            x (): ignored
            y (): ignored
            box: box of the message
            apply_edit_stack: stack with the edit controls

        Returns:

        """
        if not self.status:
            self.window.notification_block.add_toast(
                Adw.Toast(
                    title=_("You can't edit a message while the program is running."),
                    timeout=2,
                )
            )
            return False

        overlay = box.get_first_child()
        if overlay is None:
            return
        content_box = overlay.get_child()
        if content_box is None:
            return

        old_message = content_box.get_last_child()
        if old_message is None:
            return

        entry = MultilineEntry(not self.controller.newelle_settings.send_on_enter)
        self.edit_entries[int(gesture.get_name())] = entry
        # Infer size from the size of the old message
        wmax = old_message.get_size(Gtk.Orientation.HORIZONTAL)
        hmax = old_message.get_size(Gtk.Orientation.VERTICAL)
        # Create the entry to edit the message
        entry.set_text(self.chat[int(gesture.get_name())]["Message"])
        entry.set_margin_end(10)
        entry.set_margin_top(10)
        entry.set_margin_start(10)
        entry.set_margin_bottom(10)
        # Size the editor to the old message, minus the entry's own margins
        # (10px each side) so it fits the original area without overflowing.
        # Enforce a minimum so short messages still give a usable editor.
        entry.set_size_request(max(400, wmax - 20), max(60, hmax - 20))
        # Change the stack to edit controls and reveal the floating toolbar
        apply_edit_stack.set_visible_child_name("apply")
        self._set_tray_visible(apply_edit_stack, True)
        entry.set_on_enter(
            lambda entry: self.apply_edit_message(gesture, box, apply_edit_stack)
        )
        box.editing_message = old_message if isinstance(old_message, Message) else None
        content_box.remove(old_message)
        content_box.append(entry)

    def _wrap_message_box(self, user_type: str, content_box, id_message: int, editable: bool, profile_name=None):
        """Wrap a content box in the message wrapper (same logic as add_message)"""
        wrapper_box = Gtk.Box(
            css_classes=["bubble"],
            margin_top=6,
            margin_start=0,
            margin_bottom=6,
            margin_end=0,
            halign=Gtk.Align.FILL,
        )
        self._track_message_box(wrapper_box, id_message, user_type, profile_name)
        # Group consecutive messages from the same sender (hide avatar/name)
        wrapper_box.is_continuation = self._is_continuation(user_type, id_message, profile_name)

        # Create overlay for branch button positioning
        overlay = Gtk.Overlay(hexpand=True, vexpand=True)
        wrapper_box.append(overlay)

        # Create content box to hold message content (horizontal layout)
        inner_content_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, hexpand=True, vexpand=True)
        overlay.set_child(inner_content_box)

        # Create edit controls if editable
        if editable:
            apply_edit_stack = self.build_edit_box(wrapper_box, str(id_message))
            evk = Gtk.GestureClick.new()
            evk.connect("pressed", self.edit_message, wrapper_box, apply_edit_stack)
            evk.set_name(str(id_message))
            wrapper_box.message_controls.append(evk)
            evk.set_button(3)
            wrapper_box.add_controller(evk)

            self._set_tray_visible(apply_edit_stack, False)
            apply_edit_stack.add_css_class("message-actions")
            # Placed in the row (and hover-wired) by _arrange_message.
            wrapper_box.action_toolbar = apply_edit_stack

        # Sender name removed; bubbles are identified by the avatar added below.
        if user_type == "User":
            wrapper_box.set_css_classes(["bubble", "user"])
        elif user_type == "Assistant":
            # Assistant messages are plain text (no bubble)
            wrapper_box.set_css_classes([])
        elif user_type == "File":
            wrapper_box.set_css_classes(["bubble", "file"])
        elif user_type == "Folder":
            wrapper_box.set_css_classes(["bubble", "folder"])

        # Add content
        inner_content_box.append(content_box)

        return self._arrange_message(user_type, wrapper_box, profile_name)
    def _load_message_range(self, start_idx: int, end_idx: int):
        """Load messages in the specified range (start_idx inclusive, end_idx exclusive)"""
        for i in range(start_idx, end_idx):
            # Synthetic tool context belongs to the model, not the user UI.
            if self.chat[i].get("ToolContext"):
                continue
            if self.chat[i]["User"] == "User":
                self.show_message(
                    self.chat[i]["Message"], True, id_message=i, is_user=True
                )
            elif self.chat[i]["User"] == "Assistant":
                self.show_message(self.chat[i]["Message"], True, id_message=i)
            elif self.chat[i]["User"] == "Console" and self.chat[i].get("skill_name"):
                self._add_skill_message(i)
            elif self.chat[i]["User"] == "Command":
                text = self.chat[i]["Message"]
                if text.startswith("/"):
                    parts = text[1:].split(" ", 1)
                    if parts:
                        cmd_name = parts[0].lower()
                        args_str = parts[1] if len(parts) > 1 else ""
                        cmd = self.controller.get_command(cmd_name)
                        if cmd:
                            kwargs = {}
                            if args_str and "properties" in cmd.schema:
                                for param_name in cmd.schema.get("properties", {}):
                                    if cmd.schema["properties"][param_name]["type"] == "string":
                                        kwargs[param_name] = args_str.strip()
                                        break
                            kwargs["msg_uuid"] = self.chat[i].get("UUID")
                            kwargs["chat_id"] = self.chat_id
                            result = cmd.restore(**kwargs)
                            if result and result.widget is not None:
                                self.add_message("Command", result.widget, id_message=i, editable=True)
            elif self.chat[i]["User"] in ["File", "Folder"]:
                self.add_message(
                    self.chat[i]["User"],
                    self.get_file_button(
                        self.chat[i]["Message"][1 : len(self.chat[i]["Message"])]
                    ),
                    id_message=i,
                )
    
    def _on_scroll_changed(self, adjustment):
        """Track user scroll intent and trigger lazy loading of messages."""
        if self._loading_cancelled or self._deletion_scroll_pending:
            return
        value = adjustment.get_value()
        at_bottom = self._is_at_bottom(adjustment)
        moved_up = (
            self._last_scroll_value is not None
            and value < self._last_scroll_value - _USER_SCROLL_PAUSE_PX
        )
        if self._programmatic_scroll:
            self._last_scroll_value = value
        elif moved_up and (not at_bottom or not self._follow_new_content):
            self._pause_auto_scroll()
        elif at_bottom:
            self._follow_new_content = True
        self._last_scroll_value = value

        if self._deletion_scroll_pending or not self.lazy_load_enabled or self.lazy_loading_in_progress:
            return
        
        if len(self.chat) <= self.lazy_load_batch_size:
            return  # No lazy loading needed for short chats
        
        lower = adjustment.get_lower()
        upper = adjustment.get_upper()
        page_size = adjustment.get_page_size()
        
        # Calculate scroll position (0 = top, 1 = bottom)
        if upper - lower - page_size <= 0:
            return
        
        scroll_position = (value - lower) / (upper - lower - page_size)
        
        # Load older messages when scrolling near the top
        if (not self._follow_new_content
                and scroll_position < self.lazy_load_threshold
                and self.lazy_loaded_start > 0):
            self._load_older_messages()
        
        # Load newer messages when scrolling near the bottom (shouldn't happen often since we start at bottom)
        if scroll_position > (1 - self.lazy_load_threshold) and self.lazy_loaded_end < len(self.chat):
            self._load_newer_messages()

    def _load_older_messages(self):
        """Load older messages (lower indices) when user scrolls up"""
        if self.lazy_loading_in_progress or self.lazy_loaded_start <= 0:
            return
        
        self.lazy_loading_in_progress = True
        
        # Calculate how many messages to load
        load_count = min(self.lazy_load_batch_size, self.lazy_loaded_start)
        new_start = max(0, self.lazy_loaded_start - load_count)
        
        # Store current scroll position to restore it after loading
        adjustment = self.chat_scroll.get_vadjustment()
        current_value = adjustment.get_value()
        current_upper = adjustment.get_upper()
        
        # Insert after any preamble rows (warning/disclaimer) that were added
        insert_position = self._preamble_row_count
        
        # Load messages and create widgets
        new_messages_box_items = []
        new_rows = []
        
        for i in range(new_start, self.lazy_loaded_start):
            if self.chat[i].get("ToolContext"):
                continue
            # Create message content box using show_message with return_widget=True
            if self.chat[i]["User"] == "User":
                content_box = self.show_message(
                    self.chat[i]["Message"], True, id_message=i, is_user=True, return_widget=True
                )
            elif self.chat[i]["User"] == "Assistant":
                content_box = self.show_message(
                    self.chat[i]["Message"], True, id_message=i, return_widget=True
                )
            elif self.chat[i]["User"] == "Console" and self.chat[i].get("skill_name"):
                skill_name = self.chat[i].get("skill_name", "")
                skill = None
                if hasattr(self.controller, "skill_manager"):
                    skill = self.controller.skill_manager.skills.get(skill_name)
                if skill is not None:
                    resource_count = len(self.controller.skill_manager._list_resources(skill.base_dir))
                    content_box = SkillWidget(skill.name, skill.description, resource_count)
                else:
                    content_box = SkillWidget(skill_name, "", 0)
                profile = self.chat[i].get("Profile", self.controller.newelle_settings.current_profile)
                wrapper_box = self._wrap_message_box("Assistant", content_box, i, editable=True, profile_name=profile)
                new_messages_box_items.append(wrapper_box)
                row = Gtk.ListBoxRow()
                row.set_child(wrapper_box)
                new_rows.append(row)
                continue
            elif self.chat[i]["User"] == "Command":
                previous_count = len(self.messages_box)
                self._load_message_range(i, i + 1)
                for wrapper in self.messages_box[previous_count:]:
                    row = wrapper.get_ancestor(Gtk.ListBoxRow)
                    if row is not None:
                        self.chat_list_block.remove(row)
                        new_rows.append(row)
                        new_messages_box_items.append(wrapper)
                del self.messages_box[previous_count:]
                continue
            elif self.chat[i]["User"] in ["File", "Folder"]:
                # For file/folder messages, create the wrapper box manually
                content_box = self._create_file_message_wrapper(i)
            else:
                continue
            
            if content_box is None:
                continue
            
            # Wrap in the message box (same as add_message does)
            profile = self.chat[i].get("Profile") if self.chat[i]["User"] == "Assistant" else None
            wrapper_box = self._wrap_message_box(
                self.chat[i]["User"], content_box, i, editable=True, profile_name=profile
            )
            
            new_messages_box_items.append(wrapper_box)
            row = Gtk.ListBoxRow()
            row.set_child(wrapper_box)
            new_rows.append(row)
        
        # Insert rows at the correct position
        for idx, row in enumerate(new_rows):
            self.chat_list_block.insert(row, insert_position + idx)
        
        # Prepend to messages_box to maintain order
        for box in reversed(new_messages_box_items):
            self.messages_box.insert(0, box)
        
        self.lazy_loaded_start = new_start
        self.refresh_compaction_marker()
        
        # Restore scroll position (adjust for new content height)
        deletion_generation = self._deletion_generation

        def restore_prepend_scroll():
            if deletion_generation == self._deletion_generation:
                self._restore_scroll_position(current_value, current_upper)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(restore_prepend_scroll)
        self.lazy_loading_in_progress = False
    
    def _load_newer_messages(self):
        """Load newer messages (higher indices) when user scrolls down"""
        if self.lazy_loading_in_progress or self.lazy_loaded_end >= len(self.chat):
            return
        
        self.lazy_loading_in_progress = True
        
        # Calculate how many messages to load
        load_count = min(self.lazy_load_batch_size, len(self.chat) - self.lazy_loaded_end)
        new_end = min(len(self.chat), self.lazy_loaded_end + load_count)
        
        # Load messages and append to list
        self._load_message_range(self.lazy_loaded_end, new_end)
        
        self.lazy_loaded_end = new_end
        self.lazy_loading_in_progress = False 
    # File button
    def get_file_button(self, path):
        """Get the button for the file

        Args:
            path (): path of the file

        Returns:
           the button for the file
        """
        if path[0:2] == "./":
            path = self.window.main_path + path[1 : len(path)]
        path = os.path.expanduser(os.path.normpath(path))
        button = Gtk.Button(
            css_classes=["flat"],
            margin_top=5,
            margin_start=5,
            margin_bottom=5,
            margin_end=5,
        )
        button.connect("clicked", self.run_file_on_button_click)
        button.set_name(path)
        box = Gtk.Box()
        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        file_name = path.split("/")[-1]
        if os.path.exists(path):
            if os.path.isdir(path):
                name = "folder"
            else:
                if file_name[len(file_name) - 4 : len(file_name)] in [".png", ".jpg"]:
                    name = "image-x-generic"
                else:
                    name = "text-x-generic"
        else:
            name = "image-missing"
        icon = Gtk.Image(icon_name=name)
        icon.set_css_classes(["newelle-icon-large"])
        box.append(icon)
        box.append(vbox)
        vbox.set_size_request(250, -1)
        vbox.append(
            Gtk.Label(
                label=path.split("/")[-1],
                css_classes=["title-3"],
                halign=Gtk.Align.START,
                wrap=True,
                wrap_mode=Pango.WrapMode.WORD_CHAR,
            )
        )
        vbox.append(
            Gtk.Label(
                label="/".join(path.split("/")[0:-1]),
                halign=Gtk.Align.START,
                wrap=True,
                wrap_mode=Pango.WrapMode.WORD_CHAR,
            )
        )
        button.set_child(box)
        return button

    def run_file_on_button_click(self, button, *a):
        """Opens the file when the file button is clicked

        Args:
            button ():
            *a:
        """
        file_path = os.path.expanduser(button.get_name())
        if not os.path.isabs(file_path):
            file_path = os.path.join(os.path.expanduser(self.window.main_path), file_path)
        file_path = os.path.normpath(file_path)

        if os.path.exists(file_path):
            if os.path.isdir(file_path):
                self.window.window.ui_controller.new_explorer_tab(file_path, False)
            else:
                subprocess.run(["xdg-open", file_path])
        else:
            self.window.notification_block.add_toast(
                Adw.Toast(title=_("File not found"), timeout=2)
            )

    def _restore_scroll_position(self, old_value: float, old_upper: float):
        """Restore scroll position after loading older messages"""
        adjustment = self.chat_scroll.get_vadjustment()
        new_upper = adjustment.get_upper()
        new_lower = adjustment.get_lower()
        page_size = adjustment.get_page_size()
        
        # Calculate the difference in content height
        height_diff = new_upper - old_upper
        
        # Adjust scroll position to maintain visual position
        new_value = old_value + height_diff
        new_value = max(new_lower, min(new_value, new_upper - page_size))
        
        adjustment.set_value(new_value)

    def _create_file_message_wrapper(self, message_idx: int):
        """Create a file/folder message wrapper box"""
        return self.get_file_button(
            self.chat[message_idx]["Message"][1 : len(self.chat[message_idx]["Message"])]
        )

    def refresh_compaction_marker(self):
        """Place the context compaction divider after the last compacted message."""
        row = self._compaction_marker_row
        if row is not None and row.get_parent() is not self.chat_list_block:
            row = self._compaction_marker_row = None
        marker = self.controller.get_compaction_marker(self.chat_id) if self.chat else None
        # The boundary is not loaded yet; lazy loading refreshes the marker.
        if marker is None or self.lazy_loaded_start > marker[0] + 1:
            if row is not None:
                self.chat_list_block.remove(row)
                self._compaction_marker_row = None
            return GLib.SOURCE_REMOVE
        boundary, summary = marker

        anchor = None
        anchor_index = -1
        for bubble in self._message_bubbles():
            index = bubble.message_index
            if index is None or not anchor_index < index <= boundary:
                continue
            candidate = bubble.get_ancestor(Gtk.ListBoxRow)
            if candidate is not None and candidate is not row and candidate.get_parent() is self.chat_list_block:
                anchor, anchor_index = candidate, index

        if row is not None:
            in_place = (row.get_prev_sibling() is anchor if anchor is not None
                        else row.get_index() == self._preamble_row_count)
            if in_place:
                row.get_child().set_summary(summary)
                return GLib.SOURCE_REMOVE
            self.chat_list_block.remove(row)

        position = anchor.get_index() + 1 if anchor is not None else self._preamble_row_count
        row = Gtk.ListBoxRow(activatable=False, selectable=False, focusable=False)
        row.set_child(CompactionMarkerWidget(summary))
        self.chat_list_block.insert(row, position)
        self._compaction_marker_row = row
        return GLib.SOURCE_REMOVE

    def show_chat(self):
        """Reload the newest batch, leaving older messages available on scroll."""
        self._clear_messages()
        self.last_error_box = None
        # Groups contain live Message/slot widgets, so never reuse them across
        # a full rebuild (for example after stopping or restoring a chat).
        self._compact_tool_groups = {}
        self._active_compact_tool_group = None
        self._compact_hidden_rows = set()
        if len(self.chat) == 0:
            self.show_placeholder()
        else:
            self.hide_placeholder()
        self._follow_new_content = True
        self.populate_chat()

    def update_history(self, chat):
        self.chat = chat

    def populate_suggestions(self, suggestions):
        """Update the UI with the generated suggestions"""
        if not self.status:
            return
        i = 0
        offers_count = self.controller.newelle_settings.offers
        # Convert to tuple to remove duplicates
        for suggestion in tuple(suggestions):
            if i + 1 > offers_count:
                break
            else:
                message = suggestion.replace("\n", "")
                if i < len(self.message_suggestion_buttons_array):
                    btn = self.message_suggestion_buttons_array[i]
                    btn.get_child().set_label(message)
                    btn.set_visible(True)
                if i < len(self.message_suggestion_buttons_array_placeholder):
                    btn_placeholder = self.message_suggestion_buttons_array_placeholder[i]
                    btn_placeholder.get_child().set_label(message)
                    btn_placeholder.set_visible(True)
                GLib.idle_add(self.scrolled_chat)
            i += 1
        self.chat_stop_button.set_visible(False)

    def has_suggestions(self):
        """Check if any suggestions are currently visible"""
        for btn in self.message_suggestion_buttons_array + self.message_suggestion_buttons_array_placeholder:
            if btn.get_visible():
                return True
        return False
        GLib.idle_add(self.scrolled_chat)

    def update_chat(self, chat, chat_id):
        """Update the chat history to display a different chat.
        
        Args:
            chat: The new chat data
            chat_id: The new chat ID
        """
        # Clear existing messages
        self._clear_messages()
        self.chat_id = chat_id
        self._follow_new_content = True
        # Repopulate with new chat
        self.populate_chat()
        # Update the stack to show history or placeholder
        if chat:
            self.hide_placeholder()
        else:
            self.show_placeholder()
    
    def _clear_messages(self):
        """Clear all message widgets from the chat list."""
        self.cancel_loading()
        self.chat_list_block.remove_all()
        self._compaction_marker_row = None
        self.messages_box = []
        self.edit_entries = {}
        self._compact_hidden_rows = set()
        self.lazy_loaded_start = 0
        self.lazy_loaded_end = 0

    @property
    def chat(self):
        return self.controller.chats.get(self.chat_id, {}).get("chat", [])

    @chat.setter
    def chat(self, value):
        if self.chat_id in self.controller.chats:
            self.controller.chats[self.chat_id]["chat"] = value
    
    @property
    def app(self):
        """Get the application instance, works with both MainWindow and ChatTab parent"""
        # If window is ChatTab, go through window.window to get MainWindow
        if hasattr(self.window, 'window'):
            return self.window.window.app
        return self.window.app
