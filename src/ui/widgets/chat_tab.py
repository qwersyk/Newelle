"""
ChatTab - A self-contained chat tab widget for multi-tab parallel chat support.

Each ChatTab owns its own:
- ChatHistory instance
- Input box (attach, record, text entry, send button)
- Streaming state (stream_number, status, streaming_lock, etc.)
- Message sending and generation lifecycle
"""

from dataclasses import dataclass
import threading
import re
import gettext
import subprocess
import base64
import os

from gi.repository import Gtk, Adw, Gio, Gdk, GObject, GLib, GdkPixbuf, Pango

from .chat_history import ChatHistory
from .multiline import MultilineEntry
from .mode_switcher import ModeButton
from .context_indicator import ContextIndicator
from .documents_reader import DocumentReaderWidget
from .message import Message
from .. import apply_css_to_widget
from ..shortcuts import QUEUE_MESSAGE_MODIFIERS, STEER_MESSAGE_MODIFIERS
from ...utility.strings import (
    clean_message_tts,
    convert_think_codeblocks,
    remove_markdown,
    remove_emoji,
)
from ...utility.system import is_flatpak
from ...utility.media import extract_supported_files, file_matches_patterns
from ...tools import Command

_ = gettext.gettext

_STREAM_REVEAL_INTERVAL_MS = 30
_STREAM_REVEAL_TARGET_FRAMES = 4
_STREAM_REVEAL_MAX_CHARS = 48


@dataclass(eq=False, frozen=True)
class PendingMessage:
    message: str
    preview: str
    attachment_name: str
    steer: bool


class ChatTab(Gtk.Box):
    """A self-contained chat tab with its own chat history, input, and streaming state."""

    __gsignals__ = {
        "chat-name-changed": (GObject.SignalFlags.RUN_LAST, None, (str,)),
        "generation-started": (GObject.SignalFlags.RUN_LAST, None, ()),
        "generation-stopped": (GObject.SignalFlags.RUN_LAST, None, ()),
    }

    def __init__(self, window, chat_id: int, defer_history: bool = False):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, vexpand=True, hexpand=True)
        
        self.window = window
        self._chat_id = chat_id
        self.controller = window.controller
        self.tab_page = None  # Will be set after tab is added to TabView
        self._history_needs_population = defer_history
        
        # Streaming state - isolated per tab
        self.stream_number_variable = 0
        self.stream_tools = False
        self.streaming_pending = False
        self.streaming_lock = threading.Lock()
        self.streamed_content = ""
        self._stream_target_content = ""
        self._stream_reveal_source_id = None
        self._stream_reveal_generation = None
        self.is_thinking = False
        self.thinking_text = ""
        self.main_text = ""
        self.current_streaming_message = None
        self.streaming_box = None
        
        # Generation state
        self._response_start_index = None
        self._response_in_progress = False
        self._applied_steering = []
        self.active_tool_results = []
        self.auto_run_times = 0
        self.tool_call_count = 0
        self.last_generation_time = None
        self.last_token_num = None
        self.last_time_to_first_token = None
        self.last_time_to_first_token_no_thinking = None
        self.last_prompt_details = {}
        
        # Recording state
        self.recording = False
        self.video_recorder = None
        
        # Attachment state
        self.attached_image_data = None
        self._editing_draft_id = None
        self._restoring_draft = False
        
        # Error tracking
        self.last_error_box = None
        
        self.suggestions_timer_id = None
        self.connect("map", self._on_map)

        # Build UI
        self._build_ui()
        self.restore_composer_draft(self.controller.workspace_storage.drafts.get(chat_id, {}))
        
    def _setup_chat_history(self, chat_history):
        """Connect signals for a ChatHistory object."""
        chat_history.connect("focus-input", lambda _: self.focus_input())
        chat_history.connect("branch-requested", self._on_branch_requested)
        chat_history.connect("clear-requested", self._on_clear_requested)
        chat_history.connect("continue-requested", self._on_continue_requested)
        chat_history.connect("regenerate-requested", self._on_regenerate_requested)
        chat_history.connect("stop-requested", self._on_stop_requested)
        chat_history.connect("files-dropped", self._on_files_dropped)

    def _build_ui(self):
        """Build the tab UI with chat history and input box."""
        # Notification overlay for toasts
        self.notification_block = Adw.ToastOverlay()
        self.append(self.notification_block)
        
        # History stack for transitions
        self.history_stack = Gtk.Stack(
            transition_type=Gtk.StackTransitionType.CROSSFADE,
            transition_duration=250
        )
        self.notification_block.set_child(self.history_stack)
        
        # Initial chat history
        self.chat_history = ChatHistory(self, self.chat, self._chat_id)
        self._setup_chat_history(self.chat_history)
        if not self._history_needs_population:
            self.chat_history.populate_chat()
        
        self.history_stack.add_child(self.chat_history)
        
        # Separator
        self.append(Gtk.Separator())
        
        # Input box
        self._build_input_box()
        
    def _build_input_box(self):
        """Build the stacked-card input box.

        Two layouts share the same widgets:
        - normal: text on top, controls in a row below it;
        - compact: a single row where an options button and the mic/send
          buttons float over the bottom-right corner of the text entry.
        """
        self.input_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            halign=Gtk.Align.FILL,
            margin_start=6,
            margin_end=6,
            margin_top=6,
            margin_bottom=6,
            spacing=6,
        )
        # Frame the whole composer as a single rounded card. We reuse Adwaita's
        # `card` class for the themed surface + border, then round the corners.
        # The inner MultilineEntry has its own .card/.frame stripped so it
        # blends into this outer card instead of drawing a second frame.
        self.input_box.add_css_class("card")
        self.input_box.add_css_class("input-card")
        apply_css_to_widget(self.input_box, """
            .card.input-card {
                border-radius: 14px;
                padding: 6px 10px;
            }
            /* Ensure the inner text view inherits the card background. */
            .input-card scrolledwindow,
            .input-card text {
                background-color: transparent;
            }
        """)
        self.input_box.set_valign(Gtk.Align.CENTER)

        self.wakeword_feedback_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=7,
            visible=False,
        )
        self.wakeword_feedback_box.add_css_class("wakeword-feedback")
        apply_css_to_widget(self.wakeword_feedback_box, """
            .wakeword-feedback {
                background-color: alpha(@success_bg_color, 0.13);
                border-radius: 8px;
                padding: 6px 9px;
            }
            .wakeword-feedback image,
            .wakeword-feedback label {
                color: @success_color;
            }
            .wakeword-feedback label {
                font-size: 0.88em;
                font-weight: 600;
            }
        """)
        self.wakeword_feedback_box.append(
            Gtk.Image(icon_name="audio-input-microphone-symbolic")
        )
        self.wakeword_feedback_label = Gtk.Label(label=_("Wakeword detected"), xalign=0)
        self.wakeword_feedback_box.append(self.wakeword_feedback_label)
        self.input_box.append(self.wakeword_feedback_box)
        self._wakeword_feedback_source_id = None
        self._wakeword_awaiting_request = False

        self.live_transcript_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=5,
            hexpand=True,
            halign=Gtk.Align.FILL,
            visible=False,
        )
        self.live_transcript_box.add_css_class("live-transcript-preview")
        apply_css_to_widget(self.live_transcript_box, """
            .live-transcript-preview {
                background-color: alpha(@accent_bg_color, 0.08);
                border-left: 3px solid @accent_color;
                border-radius: 8px;
                padding: 7px 10px;
            }
            .live-transcript-heading {
                color: @accent_color;
                font-size: 0.82em;
                font-weight: 700;
            }
            .live-transcript-heading image {
                color: @accent_color;
            }
            .live-transcript-copy {
                color: @theme_fg_color;
            }
        """)
        transcript_heading = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=6,
        )
        transcript_heading.add_css_class("live-transcript-heading")
        transcript_heading.append(Gtk.Image(icon_name="audio-input-microphone-symbolic"))
        transcript_heading.append(Gtk.Label(label=_("Live transcript")))
        self.live_transcript_box.append(transcript_heading)
        self.live_transcript = Gtk.Label(
            xalign=0,
            valign=Gtk.Align.START,
            hexpand=True,
            halign=Gtk.Align.FILL,
            wrap=True,
            wrap_mode=Pango.WrapMode.WORD_CHAR,
            lines=3,
            ellipsize=Pango.EllipsizeMode.END,
            selectable=True,
            css_classes=["live-transcript-copy"],
        )
        self.live_transcript_box.append(self.live_transcript)
        self.input_box.append(self.live_transcript_box)

        # --- Text entry ---
        self.input_panel = MultilineEntry(not self.controller.newelle_settings.send_on_enter)
        self.input_panel.set_on_image_pasted(self.image_pasted)
        # The outer card frames the entry; drop the inner MultilineEntry chrome.
        self.input_panel.remove_css_class("card")
        self.input_panel.remove_css_class("frame")
        self.input_panel.set_placeholder(_("Send a message..."))

        # --- Controls shared by both layouts ---
        self._input_layout_compact = None
        self._actions_row = None
        self._compact_overlay = None
        self._build_input_action_widgets()

        # --- Layout (compact overlays the buttons on the text entry) ---
        self.set_compact_input(self.controller.newelle_settings.compact_input_bar)

        self._update_attach_visibility()

        self.input_panel.set_on_enter(self.on_entry_activate)
        self.send_button.connect("clicked", self.on_entry_button_clicked)

        self._build_command_popover()
        self.input_panel.input_panel.get_buffer().connect("changed", self._on_input_changed)

        key_ctrl = Gtk.EventControllerKey.new()
        key_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_ctrl.connect("key-pressed", self._on_composer_key_pressed)
        self.input_panel.input_panel.add_controller(key_ctrl)

        # SHIFT+TAB cycles through Modes while focused in the input box.
        mode_key_ctrl = Gtk.EventControllerKey.new()
        mode_key_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        mode_key_ctrl.connect("key-pressed", self._on_mode_cycle_key_pressed)
        self.input_panel.input_panel.add_controller(mode_key_ctrl)

        self.append(self.input_box)

        # Populate the thinking control from the current model's capabilities.
        self._populate_thinking_control()
        self._update_send_controls()

    def _build_input_action_widgets(self):
        """Create the input controls used by the normal and compact layouts."""
        self.attach_button = Gtk.Button(
            css_classes=["flat", "circular"], icon_name="attach-symbolic",
            tooltip_text=_("Attach file"),
        )
        self.attach_button.connect("clicked", self.attach_file)

        self.attached_image = Gtk.Image(visible=False)
        self.attached_image.set_size_request(36, 36)
        self.attachment_mode = Gtk.DropDown.new_from_strings([
            _("Automatic"), _("Send to model"), _("Use RAG"),
        ])
        self.attachment_mode.set_tooltip_text(_("How to process this document"))
        self.attachment_mode.set_visible(False)
        self.attachment_mode.connect("notify::selected", lambda *_: self.remember_draft())

        self.drafts_button = Gtk.MenuButton(
            css_classes=["flat", "circular"], icon_name="document-edit-symbolic",
            tooltip_text=_("Message drafts"),
        )
        self.drafts_popover = Gtk.Popover()
        self.drafts_button.set_popover(self.drafts_popover)
        self.drafts_popover.connect("notify::visible", self._on_drafts_visible)
        self._draft_save_button = None
        self._update_drafts_button()

        self.screen_record_button = Gtk.Button(
            icon_name="media-record-symbolic",
            css_classes=["flat", "circular"],
            tooltip_text=_("Screen recording"),
        )
        self.screen_record_button.connect("clicked", self.start_screen_recording)
        if not self.vision_model.supports_video_vision():
            self.screen_record_button.set_visible(False)

        # Quick toggles popover button
        self._build_quick_toggles()

        # Mode switcher (built only if the controller has a mode manager).
        self.mode_button = None
        if getattr(self.controller, "mode_manager", None) is not None:
            self.mode_button = ModeButton(self.controller, self.window)

        # Thinking-effort control (auto-hidden unless the model opts in).
        self.thinking_button = self._build_thinking_control()

        self.mic_button = Gtk.Button(
            css_classes=["flat", "circular"],
            icon_name="audio-input-microphone-symbolic",
            width_request=36,
            height_request=36,
            tooltip_text=_("Record"),
        )
        self.mic_button.set_vexpand(False)
        self.mic_button.set_valign(Gtk.Align.CENTER)
        self.mic_button.connect("clicked", self.start_recording)
        self.recording_button = self.mic_button

        self.send_button = Gtk.Button(
            css_classes=["suggested-action"],
            icon_name="go-next-symbolic",
            width_request=36,
            height_request=36,
            tooltip_text=_("Send"),
        )
        self.send_button.set_vexpand(False)
        self.send_button.set_valign(Gtk.Align.CENTER)

        steer_label = _("Steer the response at the next model request")
        self.steer_button = Gtk.Button(
            css_classes=["flat", "circular"],
            icon_name="go-jump-symbolic",
            tooltip_text=_("{action} ({shortcut})").format(
                action=steer_label,
                shortcut=Gtk.accelerator_get_label(Gdk.KEY_Return, STEER_MESSAGE_MODIFIERS),
            ),
            visible=False,
        )
        self.steer_button.update_property([Gtk.AccessibleProperty.LABEL], [steer_label])
        self.steer_button.connect("clicked", self._on_steer_clicked)
        self.pending_button = Gtk.MenuButton(
            css_classes=["flat", "circular", "accent"],
            icon_name="view-list-ordered-symbolic",
            visible=False,
        )
        self.pending_popover = Gtk.Popover()
        self.pending_button.set_popover(self.pending_popover)
        self.pending_popover.connect("notify::visible", self._on_pending_visible)
        self._update_pending_button()

        # Context usage indicator (pie-chart ring).
        self.context_indicator = ContextIndicator()
        self.context_indicator.set_valign(Gtk.Align.CENTER)

    def set_compact_input(self, compact: bool):
        """Switch the input bar between the normal and the compact layout.

        The text entry and every control keep their state (typed text,
        attachment, recording...) because the same widgets are reparented.
        """
        if self._input_layout_compact == compact:
            return
        self._teardown_input_layout()
        if compact:
            self._build_compact_input_layout()
        else:
            self._build_normal_input_layout()
        self._input_layout_compact = compact

    @staticmethod
    def _detach_from_parent(widget):
        """Unparent a widget so it can be moved into another container."""
        parent = widget.get_parent()
        if parent is None:
            return
        if isinstance(parent, Gtk.Overlay):
            parent.remove_overlay(widget)
        else:
            parent.remove(widget)

    def _teardown_input_layout(self):
        """Remove the current layout, keeping the shared widgets alive."""
        if self._input_layout_compact is not None:
            if self._input_layout_compact:
                # Free the text entry from the overlay before discarding it.
                self._compact_overlay.set_child(None)
                self.input_box.remove(self._compact_overlay)
                self._compact_overlay = None
            else:
                self.input_box.remove(self.input_panel)
                self.input_box.remove(self._actions_row)
                self._actions_row = None
        # Always detach the shared widgets: on the first layout build they
        # still sit in their creation-time containers. Popovers wrap their
        # child in an internal container and offer no remove(), so their
        # content is detached first.
        self.quick_toggles_popover.set_child(None)
        if getattr(self, "compact_options_popover", None) is not None:
            self.compact_options_popover.set_child(None)
        for widget in (
            self.attach_button, self.attached_image, self.attachment_mode, self.screen_record_button,
            self.quick_toggles, self.quick_toggles_box, self.mode_button,
            self.thinking_button, self.mic_button, self.send_button,
            self.drafts_button, self.pending_button, self.steer_button,
            self.context_indicator, getattr(self, "compact_options_button", None),
        ):
            if widget is not None:
                self._detach_from_parent(widget)

    def _build_normal_input_layout(self):
        """Classic layout: text on top, controls in a row below it."""
        # Undo the compact layout's text view and button adjustments.
        self.input_panel.input_panel.set_bottom_margin(0)
        self.mic_button.set_size_request(36, 36)
        self.send_button.set_size_request(36, 36)
        self.drafts_button.set_size_request(36, 36)
        self.pending_button.set_size_request(36, 36)
        self.steer_button.set_size_request(36, 36)
        # The quick toggles go back into their own popover button.
        self.quick_toggles_popover.set_child(self.quick_toggles_box)

        actions_row = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=4,
            margin_start=2,
            margin_end=2,
        )

        # Left cluster order: attach / screen record / quick toggles / mode / effort
        left_cluster = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        left_cluster.append(self.attach_button)
        left_cluster.append(self.attached_image)
        left_cluster.append(self.attachment_mode)
        left_cluster.append(self.screen_record_button)
        left_cluster.append(self.quick_toggles)
        if self.mode_button is not None:
            left_cluster.append(self.mode_button)
        left_cluster.append(self.thinking_button)
        actions_row.append(left_cluster)

        # Right cluster (pushed to the end)
        actions_row.append(Gtk.Box(hexpand=True))
        right_cluster = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        right_cluster.append(self.drafts_button)
        right_cluster.append(self.pending_button)
        right_cluster.append(self.mic_button)
        right_cluster.append(self.steer_button)
        right_cluster.append(self.send_button)
        right_cluster.append(self.context_indicator)
        actions_row.append(right_cluster)

        self._actions_row = actions_row
        self.input_box.append(self.input_panel)
        self.input_box.append(actions_row)

    def _build_compact_input_layout(self):
        """Float the composer actions over the bottom right of the text entry."""
        # Reserve the bottom of the text view so no text runs under the
        # overlay buttons; this replaces the height of the actions row.
        self.input_panel.input_panel.set_bottom_margin(30)
        self.mic_button.set_size_request(28, 28)
        self.send_button.set_size_request(28, 28)
        self.drafts_button.set_size_request(28, 28)
        self.pending_button.set_size_request(28, 28)
        self.steer_button.set_size_request(28, 28)

        self._ensure_compact_options()
        self._populate_compact_options()

        overlay = Gtk.Overlay()
        overlay.set_child(self.input_panel)

        right_cluster = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=2,
            halign=Gtk.Align.END,
            valign=Gtk.Align.END,
            margin_end=2,
            margin_bottom=2,
        )
        right_cluster.append(self.compact_options_button)
        right_cluster.append(self.drafts_button)
        right_cluster.append(self.pending_button)
        right_cluster.append(self.mic_button)
        right_cluster.append(self.steer_button)
        right_cluster.append(self.send_button)
        overlay.add_overlay(right_cluster)

        self._compact_overlay = overlay
        self.input_box.append(overlay)

    def _ensure_compact_options(self):
        """Create the compact-layout options popover button (once)."""
        if getattr(self, "compact_options_button", None) is not None:
            return
        self.compact_options_button = Gtk.MenuButton(
            css_classes=["flat", "circular"],
            icon_name="controls-big-symbolic",
            tooltip_text=_("Input options"),
        )
        self.compact_options_button.set_valign(Gtk.Align.CENTER)
        self.compact_options_popover = Gtk.Popover()
        self.compact_options_button.set_popover(self.compact_options_popover)
        # Apply the quick toggles when the popover is closed, like the
        # standalone quick toggles popover does.
        self.compact_options_popover.connect("closed", self._update_toggles)
        # Rows are synced with the buttons' visibility every time it opens.
        self.compact_options_popover.connect(
            "notify::visible", self._sync_compact_options_rows
        )
        self.compact_options_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=10
        )
        self.compact_options_box.set_margin_start(10)
        self.compact_options_box.set_margin_end(10)
        self.compact_options_box.set_margin_top(10)
        self.compact_options_box.set_margin_bottom(10)
        self.compact_options_box.set_size_request(280, -1)
        self.compact_options_popover.set_child(self.compact_options_box)
        self._compact_attach_row = None
        self._compact_record_row = None

    def _populate_compact_options(self):
        """Fill the compact options popover with the controls hidden from the bar."""
        box = self.compact_options_box
        child = box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt

        # Attach + attachment preview
        attach_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        attach_row.append(self.attach_button)
        attach_row.append(Gtk.Label(
            label=_("Attach file"), hexpand=True, xalign=0,
        ))
        attach_row.append(self.attached_image)
        box.append(attach_row)
        box.append(self.attachment_mode)
        self._compact_attach_row = attach_row

        # Screen recording
        record_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        record_row.append(self.screen_record_button)
        record_row.append(Gtk.Label(
            label=_("Screen recording"), hexpand=True, xalign=0,
        ))
        box.append(record_row)
        self._compact_record_row = record_row

        box.append(Gtk.Separator())

        # Quick toggles embedded directly, with no nested popover.
        box.append(self.quick_toggles_box)

        if self.mode_button is not None:
            box.append(Gtk.Separator())
            box.append(self.mode_button)
        box.append(self.thinking_button)

        self._sync_compact_options_rows()

    def _sync_compact_options_rows(self, *args):
        """Show the attach/record rows only when their buttons are visible."""
        if getattr(self, "compact_options_button", None) is None:
            return
        if self._compact_attach_row is not None:
            self._compact_attach_row.set_visible(self.attach_button.get_visible())
        if self._compact_record_row is not None:
            self._compact_record_row.set_visible(self.screen_record_button.get_visible())

    def _build_command_popover(self):
        """Build the slash-command hints popover attached to the input panel."""
        self._cmd_popover = Gtk.Popover()
        self._cmd_popover.set_parent(self.input_panel)
        self._cmd_popover.set_position(Gtk.PositionType.TOP)
        self._cmd_popover.set_autohide(False)
        self._cmd_popover.set_has_arrow(False)

        self._cmd_list = Gtk.ListBox()
        self._cmd_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._cmd_list.add_css_class("navigation-sidebar")
        self._cmd_list.connect("row-activated", self._on_command_selected)

        scroll = Gtk.ScrolledWindow(
            max_content_height=220,
            propagate_natural_height=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER,
        )
        scroll.set_child(self._cmd_list)
        scroll.set_size_request(300, -1)
        self._cmd_popover.set_child(scroll)
        self._cmd_selected_index = -1

    def _on_composer_key_pressed(self, controller, keyval, keycode, state):
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            modifiers = state & Gtk.accelerator_get_default_mod_mask()
            if modifiers in (QUEUE_MESSAGE_MODIFIERS, STEER_MESSAGE_MODIFIERS):
                if self._response_in_progress:
                    self.on_entry_activate(
                        self.input_panel, steer=modifiers == STEER_MESSAGE_MODIFIERS,
                        allow_commands=False,
                    )
                # Keep these chords from falling through to the normal send handler.
                return True

        if not self._cmd_popover.get_visible():
            return False

        if keyval == Gdk.KEY_Up:
            self._move_cmd_selection(-1)
            return True
        elif keyval == Gdk.KEY_Down:
            self._move_cmd_selection(1)
            return True
        elif keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            selected = self._cmd_list.get_selected_row()
            if selected is None:
                selected = self._cmd_list.get_row_at_index(0)
            if selected is not None:
                self._on_command_selected(self._cmd_list, selected)
                return True
            
        return False

    def _on_mode_cycle_key_pressed(self, controller, keyval, keycode, state):
        # CTRL+M cycles to the next Mode (forward), wrapping around.
        if keyval == Gdk.KEY_m and (state & Gdk.ModifierType.CONTROL_MASK):
            self._cycle_mode()
            return True
        return False

    def _cycle_mode(self):
        """Switch to the next Mode and refresh the mode button + settings."""
        mm = getattr(self.controller, "mode_manager", None)
        if mm is None:
            return
        name = mm.cycle_mode()
        # Propagate skill overrides and reload prompt/tool mode settings.
        active = mm.get_active_mode()
        self.controller.skill_manager.set_mode_overrides(active.get("skills", {}))
        self.controller.update_settings()
        if self.mode_button is not None:
            self.mode_button.refresh()
        self.notification_block.add_toast(
            Adw.Toast.new(_("Mode: {0}").format(name))
        )

    def _move_cmd_selection(self, step):
        selected = self._cmd_list.get_selected_row()
        current_index = selected.get_index() if selected else (-1 if step > 0 else 0)
        
        count = 0
        while self._cmd_list.get_row_at_index(count) is not None:
            count += 1
            
        if count == 0:
            return
            
        new_index = max(0, min(current_index + step, count - 1))
        row = self._cmd_list.get_row_at_index(new_index)
        if row is not None:
            self._cmd_list.select_row(row)

    def _on_input_changed(self, buffer):
        self.remember_draft()
        text = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False)
        self._update_steer_sensitivity()
        if text.startswith("/"):
            query = text[1:].split(" ", 1)[0].lower()
            self._show_command_hints(query)
        else:
            self._cmd_popover.popdown()

    def _show_command_hints(self, query):
        while True:
            row = self._cmd_list.get_row_at_index(0)
            if row is None:
                break
            self._cmd_list.remove(row)

        commands = self.controller.get_commands()
        matches = [c for c in commands if query == "" or query in c.name.lower() or query in c.description.lower()]

        if not matches:
            self._cmd_popover.popdown()
            return

        for cmd in matches:
            row = Gtk.ListBoxRow()
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10, margin_top=4, margin_bottom=4, margin_start=8, margin_end=8)
            icon = Gtk.Image(icon_name=cmd.icon_name, pixel_size=18)
            icon.add_css_class("dim-label")
            box.append(icon)

            text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
            name_label = Gtk.Label(label="/" + cmd.name, halign=Gtk.Align.START, xalign=0)
            name_label.add_css_class("heading")
            name_label.add_css_class("caption")
            text_box.append(name_label)

            desc_label = Gtk.Label(label=cmd.description, halign=Gtk.Align.START, xalign=0, ellipsize=2)
            desc_label.add_css_class("dim-label")
            desc_label.add_css_class("caption")
            text_box.append(desc_label)

            box.append(text_box)
            row.set_child(box)
            row.cmd_data = cmd
            self._cmd_list.append(row)

        first_row = self._cmd_list.get_row_at_index(0)
        if first_row is not None:
            self._cmd_list.select_row(first_row)

        self._cmd_popover.popup()

    def _on_command_selected(self, listbox, row):
        if row is None:
            return
        if not self.status or self._response_in_progress:
            self._cmd_popover.popdown()
            self.notification_block.add_toast(Adw.Toast(title=_("Wait for the current response before running a command")))
            return
        cmd = row.cmd_data
        full_text = self.input_panel.get_text()
        parts = full_text.split(" ", 1)
        args_str = parts[1] if len(parts) > 1 else ""

        required_args = cmd.schema.get("required", [])
        if required_args and not args_str.strip():
            self.input_panel.set_text(f"/{cmd.name} ")
            buffer = self.input_panel.input_panel.get_buffer()
            buffer.place_cursor(buffer.get_end_iter())
            self.input_panel.grab_focus()
            return

        self._cmd_popover.popdown()
        self.input_panel.set_text("")
        self._execute_command(cmd, args_str)

    def _execute_command(self, cmd, args_str=""):
        kwargs = {}
        if args_str:
            if "properties" in cmd.schema:
                for param_name in cmd.schema.get("properties", {}):
                    if cmd.schema["properties"][param_name]["type"] == "string":
                        kwargs[param_name] = args_str.strip()
                        break
        import uuid
        msg_uuid = int(uuid.uuid4())
        kwargs['msg_uuid'] = msg_uuid
        kwargs['chat_id'] = self._chat_id
        if cmd.name == "compact":
            if not self.status:
                self.notification_block.add_toast(Adw.Toast(title=_("Wait for the current operation to finish before compacting")))
                return
            self.status = False
            compacting_history = self.chat_history
            self.send_button_start_spinner()
            self.notification_block.add_toast(Adw.Toast(title=_("Compacting conversation…")))

            def finish_compaction(output, trim_result):
                compacting_history.status = True
                compacting_history.refresh_compaction_marker()
                if self._chat_id == kwargs['chat_id']:
                    self.remove_send_button_spinner()
                    if trim_result is not None:
                        self.context_indicator.update_stats(trim_result)
                self.notification_block.add_toast(Adw.Toast(title=output))
                return False

            def compact_in_background():
                trim_result = None
                try:
                    result = cmd.execute(**kwargs)
                    output = result.get_output()
                    trim_result = getattr(result, "trim_result", None)
                except Exception as exc:  # noqa: BLE001 -- Report background provider failures on the GTK thread.
                    output = _("Could not compact the conversation: {error}").format(error=exc)
                GLib.idle_add(finish_compaction, output, trim_result)

            threading.Thread(target=compact_in_background).start()
            return
        result = cmd.execute(**kwargs)
        if result is not None and result.widget is not None:
            display_text = f"/{cmd.name} {args_str}".strip()
            self.chat.append({"User": "Command", "Message": display_text, "UUID": msg_uuid})
            self.chat_history.hide_placeholder()
            self.chat_history.add_message("Command", result.widget, id_message=len(self.chat) - 1, editable=True)
            self.chat_history._finalize_message_display()
            GLib.idle_add(self.chat_history.scrolled_chat)
            def async_get_output():
                if result.get_output() is not None:
                    self.chat.append({"User": "Console", "Message": result.get_output()})
            thread = threading.Thread(target=async_get_output)
            thread.start()

    def _build_quick_toggles(self):
        """Build quick toggle buttons for settings (a popover MenuButton).

        The switches live in their own box (``quick_toggles_box``) so the
        compact layout can embed them directly in its options popover.
        """
        self.quick_toggles = Gtk.MenuButton(
            css_classes=["flat", "circular"], icon_name="controls-big",
            tooltip_text=_("Quick toggles"),
        )
        self.quick_toggles_popover = Gtk.Popover()
        entries = [
            {"setting_name": "rag-on", "title": _("Local Documents")},
            {"setting_name": "memory-on", "title": _("Long Term Memory")},
            {"setting_name": "tts-on", "title": _("TTS")},
            {"setting_name": "websearch-on", "title": _("Web search")},
        ]
        
        # Only add virtualization option if running in Flatpak
        if is_flatpak():
            entries.append({"setting_name": "virtualization", "title": _("Virtualization")})
        
        container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        container.set_margin_start(12)
        container.set_margin_end(12)
        container.set_margin_top(6)
        container.set_margin_bottom(6)
        
        for entry in entries:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            label = Gtk.Label(label=entry["title"], xalign=0, hexpand=True)
            row.append(label)
            
            switch = Gtk.Switch()
            switch.set_active(self.controller.settings.get_boolean(entry["setting_name"]))
            
            def on_switch_toggled(switch, _, setting_name=entry["setting_name"]):
                self.controller.settings.set_boolean(setting_name, switch.get_active())
            
            switch.connect("notify::active", on_switch_toggled)
            row.append(switch)
            container.append(row)
        
        self.quick_toggles_box = container
        self.quick_toggles_popover.set_child(container)
        self.quick_toggles.set_popover(self.quick_toggles_popover)
        self.quick_toggles_popover.connect("closed", self._update_toggles)
        
    def _update_toggles(self, *_):
        """Update settings when quick toggles popover is closed."""
        self.controller.update_settings()

    def _build_thinking_control(self):
        """Build the thinking-effort MenuButton (hidden unless the model opts in).

        The popover lists the levels returned by ``model.get_thinking_modes()``;
        selecting one calls ``model.set_thinking_mode()`` and reloads settings.
        Hidden entirely when the handler returns ``None``.
        """
        button = Gtk.MenuButton(css_classes=["flat"], valign=Gtk.Align.CENTER)
        button.set_visible(False)
        button.connect("notify::visible", lambda *_: None)
        self._thinking_popover = Gtk.Popover()
        button.set_popover(self._thinking_popover)
        self._thinking_label = Gtk.Label(label="")
        self._thinking_arrow = Gtk.Image(icon_name="pan-down-symbolic")
        self._thinking_arrow.add_css_class("dim-label")
        _box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        _box.append(Gtk.Image(icon_name="brain-augemnted-symbolic", pixel_size=16))
        _box.append(self._thinking_label)
        _box.append(self._thinking_arrow)
        button.set_child(_box)
        return button

    def _populate_thinking_control(self):
        """Rebuild the thinking control from the current model's capabilities."""
        model = self.model
        modes = model.get_thinking_modes() if hasattr(model, "get_thinking_modes") else None
        if not modes:
            self.thinking_button.set_visible(False)
            self._thinking_popover.set_child(None)
            return

        current = model.get_thinking_mode()
        # Label: show the label of the current value, fallback to the value.
        label = next((lbl for val, lbl in modes if val == current), modes[0][1])
        self._thinking_label.set_label(label)
        self.thinking_button.set_visible(True)

        list_box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        list_box.add_css_class("boxed-list")
        list_box.set_size_request(220, -1)
        for value, lbl in modes:
            row = Adw.ActionRow(title=lbl, activatable=True)
            if value == current:
                row.add_suffix(Gtk.Image(icon_name="object-select-symbolic"))
            row.connect("activated", lambda _r, v=value: self._on_thinking_selected(v))
            list_box.append(row)
        self._thinking_popover.set_child(list_box)

    def _on_thinking_selected(self, value: str):
        try:
            self.model.set_thinking_mode(value)
        except Exception as e:
            print("Thinking mode error:", e)
        self.controller.update_settings()
        self._thinking_popover.popdown()
        self._populate_thinking_control()

    def refresh_mode_and_thinking(self):
        """Refresh the mode switcher label and the thinking control.

        Called on LLM change and after mode edits so the controls reflect the
        current state.
        """
        if self.mode_button is not None:
            self.mode_button.refresh()
        self._populate_thinking_control()
        
    def _update_attach_visibility(self):
        """Update attach button visibility based on model capabilities."""
        model = self.model
        vision_model = self.vision_model
        rag_handler = self.window.rag_handler
        
        if (
            not vision_model.supports_vision()
            and not vision_model.supports_video_vision()
            and (
                len(model.get_supported_files())
                + (len(rag_handler.get_supported_files()) if rag_handler is not None else 0)
                == 0
            )
        ):
            self.attach_button.set_visible(False)
        else:
            self.attach_button.set_visible(True)

    # Message drafts
    def get_composer_draft(self):
        return {
            "text": "" if self.input_panel.placeholding else self.input_panel.get_text(),
            "attachment": self.attached_image_data,
            "attachment_mode": self.attachment_mode.get_selected(),
            "editing_draft_id": self._editing_draft_id,
        }

    def remember_draft(self):
        """Keep unfinished input with its chat, including a reopened saved draft."""
        if self._restoring_draft:
            return
        draft = self.get_composer_draft()
        has_content = bool(draft["text"].strip() or draft["attachment"])
        with self.controller.workspace_lock:
            if has_content and self._chat_id in self.controller.chats:
                self.controller.workspace_storage.drafts[self._chat_id] = draft
            else:
                self.controller.workspace_storage.drafts.pop(self._chat_id, None)
        if self._draft_save_button is not None:
            self._draft_save_button.set_sensitive(has_content)

    def restore_composer_draft(self, draft):
        self._restoring_draft = True
        try:
            if self.attached_image_data is not None:
                self.delete_attachment(self.attach_button)
            self._editing_draft_id = draft.get("editing_draft_id", draft.get("id"))
            text = draft.get("text", "")
            if text or self.input_panel.input_panel.has_focus():
                self.input_panel.set_text(text)
            else:
                self.input_panel.placeholding = True
                self.input_panel.set_text(self.input_panel.placeholder, False)
            attachment = draft.get("attachment")
            if attachment:
                if attachment.startswith("data:"):
                    self.add_file(file_data=base64.b64decode(attachment.split(",", 1)[1]))
                else:
                    self.add_file(file_path=attachment)
                self.attachment_mode.set_selected(draft.get("attachment_mode", 0))
        finally:
            self._restoring_draft = False
        self.remember_draft()
        self._update_drafts_button()

    def _update_drafts_button(self):
        count = len(self.controller.chats.get(self._chat_id, {}).get("drafts", []))
        self.drafts_button.set_tooltip_text(
            _("Message drafts ({count})").format(count=count) if count else _("Message drafts")
        )
        if count:
            self.drafts_button.add_css_class("accent")
        else:
            self.drafts_button.remove_css_class("accent")

    def _on_drafts_visible(self, *_args):
        if self.drafts_popover.get_visible():
            self._populate_drafts()

    def _populate_drafts(self):
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=10,
            margin_start=10, margin_end=10, margin_top=10, margin_bottom=10,
        )
        box.append(Gtk.Label(label=_("Message drafts"), xalign=0, css_classes=["heading"]))
        self._draft_save_button = Gtk.Button(
            label=_("Save draft"), css_classes=["suggested-action"],
        )
        self._draft_save_button.connect("clicked", self._on_save_draft)
        draft = self.get_composer_draft()
        self._draft_save_button.set_sensitive(bool(draft["text"].strip() or draft["attachment"]))
        box.append(self._draft_save_button)

        drafts = self.controller.chats.get(self._chat_id, {}).get("drafts", [])
        if drafts:
            rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list"])
            for draft in reversed(drafts):
                attachment = draft.get("attachment")
                subtitle = ""
                if attachment:
                    subtitle = (
                        _("Image attachment") if attachment.startswith("data:")
                        else os.path.basename(attachment)
                    )
                row = Adw.ActionRow(
                    title=" ".join(draft["text"].split())[:160] or _("Attachment"),
                    subtitle=subtitle, use_markup=False, title_lines=2, subtitle_lines=1,
                    activatable=True,
                )
                row.connect("activated", self._on_use_draft, draft["id"])
                edit = Gtk.Button(
                    icon_name="document-edit-symbolic", css_classes=["flat"],
                    valign=Gtk.Align.CENTER, tooltip_text=_("Edit draft"),
                )
                edit.connect("clicked", self._on_use_draft, draft["id"])
                row.add_suffix(edit)
                delete = Gtk.Button(
                    icon_name="user-trash-symbolic", css_classes=["flat"],
                    valign=Gtk.Align.CENTER, tooltip_text=_("Delete draft"),
                )
                delete.connect("clicked", self._on_delete_draft, draft["id"])
                row.add_suffix(delete)
                rows.append(row)
            scroll = Gtk.ScrolledWindow(
                hscrollbar_policy=Gtk.PolicyType.NEVER, max_content_height=300,
                propagate_natural_height=True, min_content_width=280,
            )
            scroll.set_child(rows)
            box.append(scroll)
        else:
            box.append(Gtk.Label(label=_("No saved drafts"), css_classes=["dim-label"]))
        self.drafts_popover.set_child(box)
        self._update_drafts_button()

    def _on_save_draft(self, *_args):
        draft_id = self.controller.save_message_draft(
            self._chat_id, self.get_composer_draft(), self._editing_draft_id,
        )
        if draft_id is None:
            return
        self.restore_composer_draft({})
        self.controller.schedule_save()
        self.drafts_popover.popdown()
        self.notification_block.add_toast(Adw.Toast(title=_("Draft saved")))
        self.focus_input()

    def _on_use_draft(self, _widget, draft_id):
        drafts = self.controller.chats.get(self._chat_id, {}).get("drafts", [])
        draft = next((item for item in drafts if item["id"] == draft_id), None)
        if draft is None:
            return
        if self._editing_draft_id != draft_id:
            # Save existing input before replacing it with another draft.
            self.controller.save_message_draft(
                self._chat_id, self.get_composer_draft(), self._editing_draft_id,
            )
            self.restore_composer_draft(draft)
            self.controller.schedule_save()
        self.drafts_popover.popdown()
        self.focus_input()

    def _on_delete_draft(self, _widget, draft_id):
        if self._editing_draft_id == draft_id:
            self._editing_draft_id = None
            self.remember_draft()
        self.controller.delete_message_draft(self._chat_id, draft_id)
        self._populate_drafts()

    # Pending messages
    @property
    def _pending_messages(self):
        return self.controller.workspace_storage.pending_messages.get(self._chat_id, [])

    def _update_pending_button(self):
        count = len(self._pending_messages)
        if not count:
            self.pending_popover.popdown()
        self.pending_button.set_visible(bool(count))
        label = _("Pending messages ({count})").format(count=count)
        self.pending_button.set_tooltip_text(label)
        self.pending_button.update_property([Gtk.AccessibleProperty.LABEL], [label])
        if count and self.pending_popover.get_visible():
            self._populate_pending_messages()

    def _on_pending_visible(self, *_args):
        if self.pending_popover.get_visible():
            self._populate_pending_messages()

    def _populate_pending_messages(self):
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=10,
            margin_start=10, margin_end=10, margin_top=10, margin_bottom=10,
        )
        box.append(Gtk.Label(label=_("Pending messages"), xalign=0, css_classes=["heading"]))
        rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list"])
        for pending in sorted(self._pending_messages, key=lambda item: not item.steer):
            kind = _("Steering") if pending.steer else _("Queued")
            subtitle = f"{kind} · {pending.attachment_name}" if pending.attachment_name else kind
            row = Adw.ActionRow(
                title=pending.preview or _("Attachment"), subtitle=subtitle,
                use_markup=False, title_lines=2, subtitle_lines=1,
            )
            remove = Gtk.Button(
                icon_name="list-remove-symbolic", css_classes=["flat"],
                valign=Gtk.Align.CENTER, tooltip_text=_("Remove pending message"),
            )
            remove.connect("clicked", self._remove_pending_message, pending)
            row.add_suffix(remove)
            rows.append(row)
        box.append(Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER, max_content_height=260,
            propagate_natural_height=True, width_request=280, child=rows,
        ))
        if self.status and not self._response_in_progress:
            resume = Gtk.Button(label=_("Send next pending message"), css_classes=["suggested-action"])
            resume.connect("clicked", lambda *_: self._send_next_pending())
            box.append(resume)
        self.pending_popover.set_child(box)

    def _remove_pending_message(self, _button, pending):
        messages = self._pending_messages
        if pending in messages:
            messages.remove(pending)
            if not messages:
                self.controller.workspace_storage.pending_messages.pop(self._chat_id, None)
        self._update_pending_button()

    def _send_next_pending(self, steering_only=False):
        """Take the next pending message at a generation boundary."""
        if self.controller.workspace_switching or self._chat_id not in self.controller.chats:
            return False
        if not steering_only and (not self.status or self._response_in_progress):
            return False
        messages = self._pending_messages
        pending = next((item for item in messages if item.steer), None)
        if pending is None:
            if steering_only or not messages:
                return False
            pending = messages[0]
        self._remove_pending_message(None, pending)
        self._append_user_message(pending.message, store_profile=False)
        if steering_only:
            self._applied_steering.append(pending)
        else:
            self.pending_popover.popdown()
            self.send_message()
        return True

    def _update_steer_sensitivity(self):
        entry = self.input_panel
        has_text = not entry.placeholding and bool(entry.get_text().strip())
        self.steer_button.set_sensitive(has_text or self.attached_image_data is not None)

    def _update_send_controls(self):
        generating = self._response_in_progress
        self.send_button.set_icon_name("list-add-symbolic" if generating else "go-next-symbolic")
        label = _("Queue message") if generating else _("Send")
        tooltip = label
        if generating:
            tooltip = _("{action} ({shortcut})").format(
                action=label,
                shortcut=Gtk.accelerator_get_label(Gdk.KEY_Return, QUEUE_MESSAGE_MODIFIERS),
            )
        self.send_button.set_tooltip_text(tooltip)
        self.send_button.update_property([Gtk.AccessibleProperty.LABEL], [label])
        self.steer_button.set_visible(generating)
        self._update_steer_sensitivity()
        self._update_pending_button()

    # Properties
    @property
    def chat_id(self) -> int:
        """Get the chat ID for this tab."""
        return self._chat_id
    
    @property
    def chat(self) -> list:
        """Get the chat data for this tab."""
        if self._chat_id in self.controller.chats:
            return self.controller.chats[self._chat_id]["chat"]
        return []

    @chat.setter
    def chat(self, value: list):
        """Set the chat data for this tab."""
        if self._chat_id in self.controller.chats:
            self.controller.chats[self._chat_id]["chat"] = value

    @property
    def chat_name(self) -> str:
        """Get the chat name for this tab."""
        if self._chat_id in self.controller.chats:
            return self.controller.chats[self._chat_id].get("name", _("New Chat"))
        return _("New Chat")
    
    @property
    def status(self) -> bool:
        """Get the generation status (True = ready, False = generating)."""
        return self.chat_history.status
    
    @status.setter
    def status(self, value: bool):
        """Set the generation status."""
        self.chat_history.status = value
        
    @property
    def model(self):
        """Get the LLM model from handlers."""
        return self.controller.handlers.llm

    @property
    def vision_model(self):
        """Get the LLM configured for image and video chats."""
        return self.controller.get_vision_model()
    
    @property
    def tts(self):
        """Get the TTS handler."""
        return self.controller.handlers.tts
    
    @property
    def tts_enabled(self) -> bool:
        """Check if TTS is enabled."""
        return self.controller.newelle_settings.tts_enabled
    
    @property
    def rag_handler(self):
        """Get the RAG handler."""
        return self.window.rag_handler
    
    # Tab management
    def set_tab_page(self, tab_page: Adw.TabPage):
        """Set the tab page reference."""
        self.tab_page = tab_page
        self._update_tab_title()
        
    def _update_tab_title(self):
        """Update the tab title to reflect the chat name."""
        if self.tab_page:
            self.tab_page.set_title(self.chat_name)
            
    def update_tab_indicator(self):
        """Update tab indicator to show generation status."""
        if self.tab_page:
            if not self.status:
                # Generating - show loading indicator
                self.tab_page.set_loading(True)
            else:
                self.tab_page.set_loading(False)
    
    def switch_to_chat(self, chat_id: int):
        """Switch this tab to display a different chat with animation.
        
        Args:
            chat_id: The ID of the chat to switch to
        """
        if not self.status or chat_id == self._chat_id:
            # Cannot switch while generating
            return

        self.remember_draft()
        self.drafts_popover.popdown()
        self.pending_popover.popdown()
        old_history = self.chat_history
        old_history.cancel_loading()
        
        # Determine direction based on chat IDs
        # If new ID > old ID, we are moving down the list (slide up)
        # If new ID < old ID, we are moving up the list (slide down)
        # Note: This assumes chat IDs are chronological or sorted in some way
        
        # Determine if we should reverse the direction based on settings
        reverse_order = self.controller.newelle_settings.reverse_order
        
        if chat_id > self._chat_id:
            # Moving to a newer chat (or older if reversed)
            transition = Gtk.StackTransitionType.SLIDE_UP if not reverse_order else Gtk.StackTransitionType.SLIDE_DOWN
        else:
            # Moving to an older chat (or newer if reversed)
            transition = Gtk.StackTransitionType.SLIDE_DOWN if not reverse_order else Gtk.StackTransitionType.SLIDE_UP
            
        self.history_stack.set_transition_type(transition)
        self.history_stack.set_transition_duration(300)
        
        # Update internal chat_id
        self._response_start_index = None
        self._chat_id = chat_id
        self.restore_composer_draft(self.controller.workspace_storage.drafts.get(chat_id, {}))
        
        # Update tab title
        self._update_tab_title()
        
        # Create new chat history
        self.chat_history = ChatHistory(self, self.chat, self._chat_id)
        self._setup_chat_history(self.chat_history)
        self._update_send_controls()
        self._history_needs_population = False
        self.chat_history.populate_chat()
        
        # Add to stack and switch
        self.history_stack.add_child(self.chat_history)
        self.history_stack.set_visible_child(self.chat_history)
        
        self.start_suggestions_timer()

        # Remove old history after animation
        def remove_old():
            self.history_stack.remove(old_history)
            return False
            
        GLib.timeout_add(550, remove_old)
                
    # Input handling
    def focus_input(self):
        """Focus the input panel."""
        self.input_panel.input_panel.grab_focus()

    def focus_history(self):
        """Focus the chat history so keyboard scrolling works."""
        self.chat_history.focus_history()

    def on_entry_button_clicked(self, *a):
        """Handle send button click."""
        self.on_entry_activate(self.input_panel)

    def _on_steer_clicked(self, _button):
        if self._response_in_progress:
            self.on_entry_activate(self.input_panel, steer=True)

    def submit_voice_message(self, text, *, steer=None, allow_commands=True):
        """Submit voice text, using the configured action during a reply."""
        self.input_panel.set_text(text)
        if steer is None:
            steer = self.controller.settings.get_string("voice-message-action") == "steer"
        return self.on_entry_activate(
            self.input_panel, steer=self._response_in_progress and steer,
            allow_commands=allow_commands,
        )

    def on_entry_activate(self, entry, steer=False, *, allow_commands=True):
        """Send the input, or keep it pending while a response is in progress."""
        self.ensure_history_populated()
        text = "" if entry.placeholding else entry.get_text()

        if allow_commands and not steer and text.startswith("/") and self._cmd_popover.get_visible():
            selected = self._cmd_list.get_selected_row()
            if selected is None:
                selected = self._cmd_list.get_row_at_index(0)
            if selected is not None:
                self._on_command_selected(self._cmd_list, selected)
                return False

        if not self.status and not self._response_in_progress:
            self.notification_block.add_toast(
                Adw.Toast(
                    title=_("The message cannot be sent until the program is finished"),
                    timeout=2,
                )
            )
            return False
        
        if self.attached_image_data is not None and self.attachment_mode.get_visible():
            mode = self.attachment_mode.get_selected()
            rag = self.controller.handlers.rag
            if mode == 1 and not file_matches_patterns(self.attached_image_data, self.model.get_supported_files()):
                self.notification_block.add_toast(Adw.Toast(title=_("The selected model does not support this file type")))
                return False
            if mode == 2 and (rag is None or not file_matches_patterns(self.attached_image_data, rag.get_supported_files_reading())):
                self.notification_block.add_toast(Adw.Toast(title=_("The selected RAG provider does not support this file type")))
                return False

        attachment = self.attached_image_data
        if not text.strip() and attachment is None:
            return True
        message = text
        attachment_name = ""
        if attachment is not None:
            if attachment.lower().endswith((".png", ".jpg", ".jpeg", ".webp")) or attachment.startswith("data:image/"):
                lang = "image"
            elif attachment.lower().endswith((".mp4", ".mkv", ".webm", ".avi", ".mov")):
                lang = "video"
            else:
                lang = ("file", "file_direct", "file_rag")[self.attachment_mode.get_selected()]
            message = f"```{lang}\n{attachment}\n```\n{text}"
            attachment_name = _("Image attachment") if attachment.startswith("data:") else os.path.basename(attachment)

        draft_id = self._editing_draft_id
        self.restore_composer_draft({})
        if draft_id is not None:
            self.controller.delete_message_draft(self._chat_id, draft_id)
            self._update_drafts_button()

        if self._response_in_progress:
            pending = PendingMessage(message, " ".join(text.split())[:160], attachment_name, steer)
            self.controller.workspace_storage.pending_messages.setdefault(self._chat_id, []).append(pending)
            self._update_pending_button()
            self.focus_input()
            return True

        self._append_user_message(message)
        self.send_message()
        return True

    def _append_user_message(self, message, store_profile=True):
        self.ensure_history_populated()
        self.chat.append({"User": "User", "Message": message})
        self.chat_history.show_message(message, True, id_message=len(self.chat) - 1, is_user=True)
        if store_profile and self._chat_id in self.controller.chats:
            self.controller.chats[self._chat_id]["profile"] = self.window.current_profile
        self._name_chat_from_first_message()
        self.save_chat()
        GLib.timeout_add(200, self.chat_history.scrolled_chat)
        
    def send_button_start_spinner(self):
        """Show a spinner for operations outside the response composer."""
        if self._response_in_progress:
            return
        spinner = Gtk.Spinner(spinning=True)
        self.send_button.set_child(spinner)
        
    def remove_send_button_spinner(self):
        """Remove spinner from send button."""
        self.send_button.set_child(None)
        self._update_send_controls()
        
    # Message sending and streaming
    def send_message(self, manual=True, expected_generation=None):
        """Queue generation startup on GTK's thread, including from tool workers."""
        generation = self.stream_number_variable if expected_generation is None else expected_generation
        if threading.current_thread() is threading.main_thread():
            self._start_generation(manual, generation, self._chat_id)
        else:
            GLib.idle_add(self._start_generation, manual, generation, self._chat_id)

    def _start_generation(self, manual, expected_generation, origin_chat_id):
        """Start only if Stop or a newer request has not invalidated this one."""
        if (
            self.stream_number_variable != expected_generation
            or self._chat_id != origin_chat_id
        ):
            return GLib.SOURCE_REMOVE
        # The tab can be parked in a cached workspace while its request is
        # still running.  Check the chat itself instead of the currently
        # selected workspace so switching workspaces does not orphan it.
        if self.controller.workspace_switching or self.chat_id not in self.controller.chats:
            return GLib.SOURCE_REMOVE
        self.ensure_history_populated()
        if manual:
            self.auto_run_times = 0
            self.tool_call_count = 0
        elif self._response_in_progress:
            self._send_next_pending(steering_only=True)
        # Keep the boundary across automatic tool continuations, including
        # turns whose streaming widget has already been finalized.
        if manual or self._response_start_index is None:
            self._response_start_index = len(self.chat)
        self._response_in_progress = True
        
        if manual or not hasattr(self, "_audio_cancel_event"):
            self._audio_cancel_event = threading.Event()
        audio_cancel_event = self._audio_cancel_event
        self.stream_number_variable += 1
        stream_number_variable = self.stream_number_variable
        self.chat_history.set_generating(True)
        self._update_send_controls()
        self.streamed_message = ""
        self.curr_label = ""
        self.streaming_label = None
        self.stream_thinking = False
        with self.streaming_lock:
            self.streamed_content = ""
            self._stream_target_content = ""
            self.streaming_pending = False
        chat = self.chat

        def run_generation():
            # Model selection can scan the history for attachments; keep it
            # off GTK's thread along with the actual provider request.
            def is_current():
                return (
                    not audio_cancel_event.is_set()
                    and self._chat_id == origin_chat_id
                    and self.stream_number_variable == stream_number_variable
                )

            terminal_event = ("done", None)
            try:
                model = self.controller.get_model_for_chat(chat)
                if not is_current():
                    return
                GLib.idle_add(self._generation_started, stream_number_variable, manual, model)
                for status, data in self.controller.generate_response(
                    stream_number_variable, self.update_message,
                    chat_id=origin_chat_id, is_current=is_current,
                ):
                    if not is_current():
                        break
                    if status in ("finished", "error", "done"):
                        terminal_event = (status, data)
                    else:
                        GLib.idle_add(self._handle_generation_event, status, data, stream_number_variable)
            except Exception as exc:
                terminal_event = ("error", str(exc))
            # The provider's workspace context has unwound before the next request starts.
            if is_current():
                GLib.idle_add(self._handle_generation_event, *terminal_event, stream_number_variable)
        
        threading.Thread(target=run_generation).start()
        return GLib.SOURCE_REMOVE

    def _generation_started(self, stream_number_variable, manual, model):
        if self.stream_number_variable != stream_number_variable:
            return GLib.SOURCE_REMOVE
        self.active_generation_model = model
        self.emit("generation-started")
        self.update_tab_indicator()
        self.chat_history.begin_streaming_scroll(manual)
        if model.stream_enabled():
            self.create_streaming_message_label(stream_number_variable)
        return GLib.SOURCE_REMOVE

    def _handle_generation_event(self, status, data, stream_number_variable):
        """Apply queued provider events only while their generation is current."""
        if self.stream_number_variable != stream_number_variable:
            return GLib.SOURCE_REMOVE
        if status == 'reload_chat':
            self.current_streaming_message = None
            self.streaming_box = None
            self.show_chat()
            if self.active_generation_model.stream_enabled():
                self.create_streaming_message_label(stream_number_variable)
        elif status == 'reload_message':
            self.reload_message(data)
        elif status in ('error', 'done'):
            self._cancel_stream_reveal()
            self.current_streaming_message = None
            self.streaming_box = None
            self.show_chat()
            if status == 'error':
                self.chat_history.show_message(data, newelle_error=True)
            self._reset_generation_state()
        elif status == 'finished':
            self._handle_generation_finished(data, stream_number_variable)
        return GLib.SOURCE_REMOVE
        
    def _handle_generation_finished(self, data, stream_number_variable):
        """Handle completion of one model turn in the generation chain."""
        if self.stream_number_variable != stream_number_variable:
            return GLib.SOURCE_REMOVE
        self._cancel_stream_reveal()
        message_label = data['message']
        prompts = data['prompts']
        response_metadata = data.get('response_metadata')
        response_usage = data.get('usage')
        self.last_generation_time = data['time']
        self.last_token_num = (data['input_tokens'], data['output_tokens'])
        self.last_time_to_first_token = data.get('time_to_first_token')
        self.last_time_to_first_token_no_thinking = data.get('time_to_first_token_no_thinking')
        self.last_prompt_details = {
            "PromptSections": data.get('prompt_sections'),
            "LLMProvider": data.get('provider'),
            "LLMModel": data.get('model'),
        }
        trim_result = data.get('trim_result')
        if trim_result is not None and hasattr(self, 'context_indicator'):
            self.context_indicator.update_stats(trim_result)
        if trim_result is not None:
            # Automatic compaction happens while trimming the request.
            self.chat_history.refresh_compaction_marker()
        
        message_widget = self.current_streaming_message
        assistant_index = len(self.chat)
        if message_widget is None:
            message_widget = self.chat_history.show_message(
                message_label, return_widget=True, prompt="\n".join(prompts),
            )
            if message_widget is not None:
                self.chat_history.add_message(
                    "Assistant", message_widget, id_message=assistant_index, editable=True,
                    profile_name=self.controller.newelle_settings.current_profile,
                )
        else:
            self.chat.append({
                "User": "Assistant",
                "Message": message_label,
                "UUID": message_widget.chunk_uuid,
                "Profile": self.controller.chats.get(self._chat_id, {}).get(
                    "profile", self.controller.newelle_settings.current_profile
                ),
                "Prompt": "\n".join(prompts),
            })
            message_widget.update_content(message_label, is_streaming=False)

        assistant_entry = self.chat[assistant_index]
        if response_metadata is not None:
            assistant_entry["OpenAIResponse"] = response_metadata
        if response_usage is not None:
            assistant_entry["LLMUsage"] = dict(response_usage)
        self._apply_prompt_metadata(assistant_entry)
        self.current_streaming_message = None
        self.streaming_box = None

        if message_widget is not None:
            message_widget.native_tool_scope = data.get('native_tool_scope')
            message_widget.finish_streaming()
            if self.chat_history.finish_compact_message(message_widget):
                self.chat_history.remove_message_widget(message_widget)
            GLib.idle_add(self.chat_history.prune_compact_message_row, message_widget)

        self.save_chat()
        threads = message_widget.state["running_threads"] if message_widget is not None else []
        if not threads:
            self._finish_generation_chain(message_label, stream_number_variable)
            return

        parallel = self.controller.newelle_settings.parallel_tool_execution

        def continue_generation():
            if self.stream_number_variable != stream_number_variable:
                return GLib.SOURCE_REMOVE
            if message_widget.state["should_continue"]:
                self.send_message(manual=False, expected_generation=stream_number_variable)
            else:
                self._finish_generation_chain(message_label, stream_number_variable)
            return GLib.SOURCE_REMOVE

        def wait_and_continue():
            for thread in threads:
                if self.stream_number_variable != stream_number_variable:
                    return
                if not parallel and thread.ident is None:
                    thread.start()
                thread.join()
            # Tool history commits and continuation decisions share the GTK queue.
            GLib.idle_add(continue_generation)

        threading.Thread(target=wait_and_continue).start()

    def _finish_generation_chain(self, message_label, stream_number_variable):
        """Mark the full response chain done after all tool continuations."""
        if self.stream_number_variable != stream_number_variable:
            return GLib.SOURCE_REMOVE

        self._reset_generation_state()

        # Tool calls can add multiple assistant, console, and context messages
        # to the first response. Count actual user turns instead of entries.
        if self.controller.newelle_settings.auto_generate_name and sum(
            message.get("User") == "User" and not message.get("ToolContext")
            for message in self.chat
        ) == 1:
            GLib.idle_add(self.generate_chat_name)
        
        # TTS
        tts_thread = None
        if self.tts_enabled:
            message = clean_message_tts(
                message_label,
                quoted_only=self.controller.newelle_settings.tts_quoted_only,
            )
            if message.strip() and not message.isspace():
                tts_thread = threading.Thread(
                    target=self.tts.play, args=(message,)
                )
                tts_thread.start()
        
        if self._send_next_pending():
            return GLib.SOURCE_REMOVE

        self.generate_suggestions()

        # Wait for TTS to finish before restarting recording
        def restart_recording():
            if not self.window.automatic_stt_status:
                return
            if tts_thread is not None:
                tts_thread.join()
            GLib.idle_add(self.start_recording, self.recording_button)
        
        if self.controller.newelle_settings.automatic_stt:
            threading.Thread(target=restart_recording).start()

        return GLib.SOURCE_REMOVE

    def _reset_generation_state(self):
        self._response_in_progress = False
        self._response_start_index = None
        self._applied_steering.clear()
        self.chat_history.set_generating(False)
        self.remove_send_button_spinner()
        self.update_tab_indicator()
        self.emit("generation-stopped")
            
    def create_streaming_message_label(self, stream_number_variable):
        """Create a label for message streaming."""
        if self.stream_number_variable != stream_number_variable:
            return GLib.SOURCE_REMOVE
        self._cancel_stream_reveal()
        self._stream_reveal_generation = stream_number_variable
        
        next_message_id = len(self.chat)
        tool_group = self.chat_history.get_compact_tool_group(
            next_message_id,
            streaming=True,
        )
        self.current_streaming_message = Message(
            "",
            is_user=False,
            parent_window=self,
            id_message=next_message_id,
            tool_group=tool_group,
        )
        self.streaming_box = self.chat_history.add_message(
            "Assistant",
            self.current_streaming_message,
            id_message=next_message_id,
            editable=True,
        )
        self.streaming_box.set_overflow(Gtk.Overflow.VISIBLE)

        with self.streaming_lock:
            has_pending_text = bool(self._stream_target_content)
        if has_pending_text:
            self._start_stream_reveal(stream_number_variable)
        
    def update_message(self, message, stream_number_variable, *args):
        """Update message label when streaming (thread-safe)."""
        if self.stream_number_variable != stream_number_variable:
            return

        with self.streaming_lock:
            self._stream_target_content = message
            if self.streaming_pending:
                return
            self.streaming_pending = True
        GLib.idle_add(self._queue_stream_reveal, stream_number_variable)

    def _queue_stream_reveal(self, stream_number_variable):
        """Coalesce producer updates and start the main-thread reveal loop."""
        if self.stream_number_variable != stream_number_variable:
            with self.streaming_lock:
                self.streaming_pending = False
            return GLib.SOURCE_REMOVE

        self._start_stream_reveal(stream_number_variable)
        return GLib.SOURCE_REMOVE

    def _start_stream_reveal(self, stream_number_variable):
        if (
            self._stream_reveal_source_id is not None
            and self._stream_reveal_generation == stream_number_variable
        ):
            return

        self._cancel_stream_reveal()
        self._stream_reveal_generation = stream_number_variable
        with self.streaming_lock:
            self.streaming_pending = True
        self._stream_reveal_source_id = GLib.timeout_add(
            _STREAM_REVEAL_INTERVAL_MS,
            self._reveal_streaming_text,
            stream_number_variable,
        )

    def _reveal_streaming_text(self, stream_number_variable):
        """Reveal a small, adaptive slice of the latest streamed response."""
        if self.stream_number_variable != stream_number_variable:
            with self.streaming_lock:
                self.streaming_pending = False
            self._stream_reveal_source_id = None
            return GLib.SOURCE_REMOVE

        if self.current_streaming_message is None:
            return GLib.SOURCE_CONTINUE

        with self.streaming_lock:
            target_content = self._stream_target_content
            visible_content = self.streamed_content
            if target_content == visible_content:
                self.streaming_pending = False
                self._stream_reveal_source_id = None
                return GLib.SOURCE_REMOVE

        settings = Gtk.Settings.get_default()
        animations_enabled = (
            settings is None
            or settings.get_property("gtk-enable-animations")
        )

        if not animations_enabled or not self.get_mapped():
            next_content = target_content
        elif target_content.startswith(visible_content):
            remaining = len(target_content) - len(visible_content)
            reveal_count = max(
                1,
                min(
                    _STREAM_REVEAL_MAX_CHARS,
                    (remaining + _STREAM_REVEAL_TARGET_FRAMES - 1)
                    // _STREAM_REVEAL_TARGET_FRAMES,
                ),
            )
            next_content = target_content[:len(visible_content) + reveal_count]
        else:
            # Some handlers revise earlier output instead of only appending.
            # Apply those corrections atomically so the displayed text stays valid.
            next_content = target_content

        with self.streaming_lock:
            self.streamed_content = next_content

        if self.current_streaming_message is not None:
            self.current_streaming_message.update_content(
                next_content,
                is_streaming=True,
            )
            self.chat_history.scrolled_chat()

        return GLib.SOURCE_CONTINUE

    def _cancel_stream_reveal(self):
        if self._stream_reveal_source_id is not None:
            GLib.source_remove(self._stream_reveal_source_id)
            self._stream_reveal_source_id = None
        self._stream_reveal_generation = None
        with self.streaming_lock:
            self.streaming_pending = False
    
    def add_reading_widget(self, documents):
        """Add document reading widget during streaming."""
        d = [doc.replace("file:", "") for doc in documents if doc.startswith("file:")]
        documents = d
        model = getattr(self, "active_generation_model", self.model)
        if model.stream_enabled() and hasattr(self, "current_streaming_message"):
            if self.current_streaming_message is not None:
                self.reading = DocumentReaderWidget()
                for document in documents:
                    self.reading.add_document(document)
                self.current_streaming_message.append(self.reading)
            
    def remove_reading_widget(self):
        """Remove document reading widget."""
        try:
            if hasattr(self, "reading") and hasattr(self, "current_streaming_message"):
                if self.current_streaming_message is not None and self.reading is not None:
                    parent = self.reading.get_parent()
                    if parent == self.current_streaming_message:
                        self.current_streaming_message.remove(self.reading)
                    self.reading = None
        except (AttributeError, TypeError, RuntimeError):
            pass
            
    def add_prompt(self, prompt: str | None):
        """Add prompt metadata to the last message."""
        if prompt is None:
            return
        self.chat[-1]["Prompt"] = prompt
        self._apply_prompt_metadata(self.chat[-1])

    def _apply_prompt_metadata(self, entry: dict):
        """Store the statistics of the last generation on a chat entry."""
        if self.last_generation_time is not None:
            entry["enlapsed"] = self.last_generation_time
        if self.last_token_num is not None:
            entry["InputTokens"] = self.last_token_num[0]
            entry["OutputTokens"] = self.last_token_num[1]
        if self.last_time_to_first_token is not None:
            entry["TimeToFirstToken"] = self.last_time_to_first_token
        if self.last_time_to_first_token_no_thinking is not None:
            entry["TimeToFirstTokenNoThinking"] = self.last_time_to_first_token_no_thinking
        for key, value in self.last_prompt_details.items():
            if value:
                entry[key] = value
        
    def reload_message(self, message_id: int):
        """Reload a message in the chat history."""
        if message_id < 0 or message_id >= len(self.chat):
            return
        if self.chat[message_id]["User"] == "Console":
            return

        self.chat_history._tool_call_cache.clear()
        self.chat_history._tool_chain_starts.clear()
        message_box = next((box for box in self.chat_history._message_bubbles()
                            if box.message_index == message_id), None)
        if message_box is None or message_id in self.chat_history.edit_entries:
            return

        overlay = message_box.get_first_child()
        if overlay is None:
            return
        content_box = overlay.get_child()
        if content_box is None:
            return
        old_label = content_box.get_last_child()
        if old_label is not None:
            if isinstance(old_label, Message):
                old_label.cancel_streaming()
            content_box.remove(old_label)
            replacement = self.chat_history.show_message(
                self.chat[message_id]["Message"],
                id_message=message_id,
                is_user=self.chat[message_id]["User"] == "User",
                return_widget=True,
                restore=True
            )
            if replacement is not None:
                content_box.append(replacement)
            
    # Chat management
    def show_chat(self):
        """Reload and display the chat."""
        self.stream_tools = False
        self.last_error_box = None
        if self._history_needs_population:
            return
        self.chat_history.show_chat()
        
    def save_chat(self):
        """Save the chat to disk."""
        self.controller.schedule_save()
        
    def clear_chat(self):
        """Clear the current chat."""
        if not self.status or self._response_in_progress:
            return
        self.notification_block.add_toast(
            Adw.Toast(title=_("Chat is cleared"), timeout=2)
        )
        for tool_result in self.active_tool_results:
            tool_result.cancel()
        self.active_tool_results = []
        self._response_start_index = None
        self._response_in_progress = False
        self._applied_steering.clear()
        self.controller.workspace_storage.pending_messages.pop(self._chat_id, None)
        self._update_send_controls()
        self.controller.cleanup_owner_sessions(self._chat_id)
        self.chat.clear()
        self.show_chat()
        self.stream_number_variable += 1
        GLib.idle_add(self.chat_history.update_button_text)
        
    def stop_chat(self):
        """Stop the current generation."""
        response_start = self._response_start_index if self._response_in_progress else None
        if self.current_streaming_message is not None and response_start is None:
            response_start = self._response_start_index
            if response_start is None:
                response_start = self.current_streaming_message.id_message
        if hasattr(self, "_audio_cancel_event"):
            self._audio_cancel_event.set()
        self.stream_number_variable += 1
        self._cancel_stream_reveal()
        self.focus_input()
        # Requests use a workspace-local handler snapshot.  Stop that model as
        # well as the foreground handler so switching workspaces cannot leave
        # a hidden tab's provider running in the background.
        stop_request = getattr(self.controller, "stop_workspace_request", None)
        if stop_request is not None:
            stop_request(self.chat_id)
        getattr(self, "active_generation_model", self.model).stop()
        for tool_result in tuple(self.active_tool_results):
            tool_result.cancel()
        self.active_tool_results = []
        self.status = True

        if response_start is not None:
            # Remove the entire interrupted response, even if an earlier
            # iteration was committed before its tools or continuation ran.
            self.chat_history.remove_chat_suffix(min(response_start, len(self.chat)))
            if self._applied_steering:
                messages = self.controller.workspace_storage.pending_messages.setdefault(self._chat_id, [])
                messages[:0] = self._applied_steering
            threading.Thread(target=self.save_chat).start()
        self.current_streaming_message = None
        self.streaming_box = None

        toast = Adw.Toast(title=_("The message generation was stopped"), timeout=2)
        toast.connect("dismissed", self._on_stop_toast_dismissed)
        self.notification_block.add_toast(toast)
        self._reset_generation_state()

    def _on_stop_toast_dismissed(self, _toast):
        """Keep toast focus restoration from scrolling to an old chat row."""
        root = self.get_root()
        if root is None or not self.get_mapped():
            return
        focus = root.get_focus()
        if focus is None or (
            focus.is_ancestor(self.notification_block)
            and not focus.is_ancestor(self.history_stack)
        ):
            self.focus_input()
        
    def continue_message(self):
        """Continue the last message."""
        if not self.status or self._response_in_progress:
            return
        if not self.chat or self.chat[-1]["User"] not in ["Assistant", "Console", "User"]:
            self.notification_block.add_toast(
                Adw.Toast(title=_("You can no longer continue the message."), timeout=2)
            )
        else:
            self.send_message()
            
    def regenerate_message(self):
        """Regenerate the last message."""
        if not self.status:
            return
        if not self.chat or (
            self.chat[-1]["User"] not in ("Assistant", "Console")
            and not self.chat[-1].get("ToolContext")
            and self.chat_history.last_error_box is None
        ):
            self.notification_block.add_toast(
                Adw.Toast(title=_("You can no longer regenerate the message."), timeout=2)
            )
            return

        start = len(self.chat)
        while start > 0:
            entry = self.chat[start - 1]
            if entry["User"] not in ("Assistant", "Console") and not entry.get("ToolContext"):
                break
            start -= 1

        if hasattr(self, "_audio_cancel_event"):
            self._audio_cancel_event.set()
        self.stream_number_variable += 1
        self._cancel_stream_reveal()
        self.focus_input()
        # Mark busy before starting the worker so repeated clicks cannot
        # launch two retries against the same conversation.
        self.chat_history.set_generating(True)
        self.chat_history.remove_chat_suffix(start)
        self._response_start_index = start
        self._response_in_progress = True
        self.current_streaming_message = None
        self.streaming_box = None
        self.last_error_box = None
        self.stream_tools = False
        self._update_send_controls()
        generation = self.stream_number_variable
        chat_id = self._chat_id

        def regenerate():
            self.save_chat()
            if self.stream_number_variable == generation and self._chat_id == chat_id:
                self.send_message(expected_generation=generation)

        threading.Thread(target=regenerate).start()
            
    def _name_chat_from_first_message(self):
        """Title a chat that still has its default name with its first message."""
        if not self.controller.name_chat_from_first_message(self._chat_id):
            return
        self._update_tab_title()
        self.emit("chat-name-changed", self.chat_name)

    def generate_chat_name(self):
        """Generate a name for the chat based on content."""
        def generate():
            name = self.window.secondary_model.generate_chat_name(
                self.controller.newelle_settings.prompts["generate_name_prompt"],
                self.controller.get_history(chat=self.chat, include_last_message=True)
            )
            if name:
                name = name.strip().strip('"').strip("'")
                name = remove_markdown(name)
                if self._chat_id in self.controller.chats:
                    self.controller.rename_chat(self._chat_id, name)
                    GLib.idle_add(self._update_tab_title)
                    GLib.idle_add(self.window.update_history)
                    GLib.idle_add(self.emit,"chat-name-changed", name)

        threading.Thread(target=generate).start()
        
    # Signal handlers from ChatHistory
    def _on_branch_requested(self, chat_history, message_id: int):
        """Handle branch request from chat history."""
        self.window.create_branch(message_id, self._chat_id)
        
    def _on_clear_requested(self, chat_history):
        """Handle clear request from chat history."""
        self.clear_chat()
        
    def _on_continue_requested(self, chat_history):
        """Handle continue request from chat history."""
        self.continue_message()
        
    def _on_regenerate_requested(self, chat_history):
        """Handle regenerate request from chat history."""
        self.regenerate_message()
        
    def _on_stop_requested(self, chat_history):
        """Handle stop request from chat history."""
        self.stop_chat()
        
    def _on_files_dropped(self, chat_history, data):
        """Handle files dropped on chat history."""
        self.window.handle_file_drag(None, data, 0, 0)
        
    # File attachment
    def attach_file(self, button):
        """Open file chooser to attach a file."""
        self.window.attach_file(button)
        
    def image_pasted(self, image):
        """Handle image pasted into input."""
        self.window.image_pasted(image)
        
    def delete_attachment(self, button):
        """Delete the current attachment."""
        self.attached_image_data = None
        self.attach_button.set_icon_name("attach-symbolic")
        self.attach_button.set_css_classes(["circular", "flat"])
        self.attach_button.disconnect_by_func(self.delete_attachment)
        self.attach_button.connect("clicked", self.attach_file)
        self.attached_image.set_visible(False)
        self.attachment_mode.set_visible(False)
        self.attachment_mode.set_selected(0)
        self.screen_record_button.set_visible(self.vision_model.supports_video_vision())
        self.remember_draft()
        self._update_steer_sensitivity()
        
    def add_file(self, file_path=None, file_data=None):
        """Add a file attachment and update the UI, also generates thumbnail for videos

        Args:
            file_path (): file path for the file
            file_data (): file data for the file
        """
        self.attachment_mode.set_visible(False)
        self.attachment_mode.set_selected(0)
        if file_path is not None:
            if file_path.lower().endswith((".mp4", ".mkv", ".webm", ".avi", ".mov")):
                cmd = [
                    "ffmpeg",
                    "-i",
                    file_path,
                    "-vframes",
                    "1",
                    "-f",
                    "image2pipe",
                    "-vcodec",
                    "png",
                    "-",
                ]
                frame_data = subprocess.run(cmd, capture_output=True).stdout

                if frame_data:
                    try:
                        texture = Gdk.Texture.new_from_bytes(GLib.Bytes.new(frame_data))
                        self.attached_image.set_from_paintable(texture)
                    except Exception:
                        try:
                            loader = GdkPixbuf.PixbufLoader()
                            loader.write(frame_data)
                            loader.close()
                            self.attached_image.set_from_pixbuf(loader.get_pixbuf())
                        except Exception:
                            self.attached_image.set_from_icon_name("video-x-generic")
                else:
                    self.attached_image.set_from_icon_name("video-x-generic")
            elif file_path.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
                self.attached_image.set_from_file(file_path)
            else:
                self.attached_image.set_from_icon_name("text-x-generic")
                self.attachment_mode.set_visible(True)

            self.attached_image_data = file_path
            self.attached_image.set_visible(True)
        elif file_data is not None:
            base64_image = base64.b64encode(file_data).decode("utf-8")
            mime_type = "image/png" if file_data[:8] == b'\x89PNG\r\n\x1a\n' else "image/jpeg"
            self.attached_image_data = f"data:{mime_type};base64,{base64_image}"
            try:
                texture = Gdk.Texture.new_from_bytes(GLib.Bytes.new(file_data))
                self.attached_image.set_from_paintable(texture)
            except Exception:
                try:
                    loader = GdkPixbuf.PixbufLoader()
                    loader.write(file_data)
                    loader.close()
                    self.attached_image.set_from_pixbuf(loader.get_pixbuf())
                except Exception:
                    pass
            self.attached_image.set_visible(True)

        self.attach_button.set_icon_name("user-trash-symbolic")
        self.attach_button.set_css_classes(["destructive-action", "circular"])
        self.attach_button.connect("clicked", self.delete_attachment)
        # Disconnect the attach_file handler - we need to get the handler ID
        # The attach_file was connected in _build_ui, so we need to disconnect it here
        # Since we can't directly disconnect by func in this case, we'll rebuild the button state
        self.attach_button.disconnect_by_func(self.attach_file)
        self.screen_record_button.set_visible(False)
        self.remember_draft()
        self._update_steer_sensitivity()
        
    # Recording
    def show_live_transcript(self, text):
        self.live_transcript.set_label(text)
        self.live_transcript.set_tooltip_text(text or None)
        self.live_transcript_box.set_visible(bool(text))

    def show_wakeword_detected(self):
        """Show a durable in-chat acknowledgement that Newelle was called."""
        if self._wakeword_awaiting_request:
            return GLib.SOURCE_REMOVE
        if self._wakeword_feedback_source_id is not None:
            GLib.source_remove(self._wakeword_feedback_source_id)
        self.wakeword_feedback_label.set_label(_("Wakeword detected"))
        self.wakeword_feedback_box.set_visible(True)
        self._wakeword_feedback_source_id = GLib.timeout_add_seconds(
            4, self._hide_wakeword_detected
        )
        return GLib.SOURCE_REMOVE

    def show_wakeword_listening(self, active):
        """Keep the acknowledgement visible while the request is awaited."""
        self._wakeword_awaiting_request = active
        if self._wakeword_feedback_source_id is not None:
            GLib.source_remove(self._wakeword_feedback_source_id)
            self._wakeword_feedback_source_id = None
        if active:
            self.wakeword_feedback_label.set_label(_("Listening… say your request"))
        self.wakeword_feedback_box.set_visible(active)
        return GLib.SOURCE_REMOVE

    def _hide_wakeword_detected(self):
        self._wakeword_feedback_source_id = None
        self.wakeword_feedback_box.set_visible(False)
        return GLib.SOURCE_REMOVE

    def submit_voice_transcript(self, transcript):
        """Submit a recognized recording while retaining any typed draft."""
        draft = "" if self.input_panel.placeholding else self.input_panel.get_text()
        self.input_panel.set_text("\n".join(part for part in (draft, transcript) if part))
        return self.on_entry_activate(self.input_panel)

    def start_recording(self, button):
        """Start voice recording."""
        try:
            button.disconnect_by_func(self.start_recording)
        except TypeError:
            # Handler was not connected to this function
            pass
        self.window.start_recording(button, self)

    def set_mic_warning(self):
        """Set mic button to warning state (yellow) when speech is detected."""
        self.mic_button.add_css_class("warning")

    def set_mic_transcribing(self):
        """Set mic button to transcribing state (spinner)."""
        self.mic_button.remove_css_class("warning")
        spinner = Gtk.Spinner(spinning=True)
        self.mic_button.set_child(spinner)

    def set_mic_normal(self):
        """Reset mic button to normal state."""
        self.mic_button.remove_css_class("warning")
        self.mic_button.set_child(None)
        self.mic_button.set_icon_name("audio-input-microphone-symbolic")
        
    def start_screen_recording(self, button):
        """Start screen recording."""
        self.window.start_screen_recording(button, self)
        
    # Bot response (for suggestions)
    def send_bot_response(self, button):
        """Send a bot response suggestion."""
        if not self.status or self._response_in_progress:
            return
        text = button.get_child().get_label()
        self._append_user_message(text)
        self.send_message()

    # Suggestions
    def _on_map(self, widget):
        """Handle map event (when tab is shown)."""
        # Restoring a workspace briefly selects intermediate pages. Wait
        # until the final selection is known before restoring any messages.
        GLib.idle_add(self._populate_visible_history)
        self.start_suggestions_timer()

    def _populate_visible_history(self):
        if self.get_mapped() and self.window.get_active_chat_tab() is self:
            self.ensure_history_populated()
        return GLib.SOURCE_REMOVE

    def ensure_history_populated(self):
        """Restore background tabs only when selected or used for a request."""
        if self._history_needs_population:
            self._history_needs_population = False
            self.chat_history.populate_chat()

    def start_suggestions_timer(self):
        """Start timer to generate suggestions if tab remains active."""
        if self.suggestions_timer_id is not None:
            GLib.source_remove(self.suggestions_timer_id)
        self.suggestions_timer_id = GLib.timeout_add(2000, self._on_suggestions_timer)

    def _on_suggestions_timer(self):
        """Timer callback to generate suggestions."""
        self.suggestions_timer_id = None
        # Check if tab is active (mapped and selected)
        if self.window.get_active_chat_tab() == self and self.get_mapped():
             self.generate_suggestions()
        return False

    def generate_suggestions(self):
        """Create the suggestions and update the UI when it's finished"""
        if not self.status or self.chat_history.has_suggestions(): # Don't generate if currently generating a message or suggestions are already shown
             return

        def generate():
            try:
                suggestions = self.controller.handlers.secondary_llm.get_suggestions(
                    self.controller.newelle_settings.prompts["get_suggestions_prompt"],
                    self.controller.newelle_settings.offers,
                    self.controller.get_history(chat=self.chat_history.chat)
                )
                GLib.idle_add(self.chat_history.populate_suggestions, suggestions)
            except Exception as e:
                print(e)
                pass
        
        threading.Thread(target=generate).start()

    @property 
    def main_path(self):
        return self.window.main_path
