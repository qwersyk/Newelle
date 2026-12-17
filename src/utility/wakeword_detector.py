"""Wakeword Detection System using Silero VAD

This module provides continuous wakeword detection by:
1. Listening to microphone continuously
2. Using pysilero-vad to detect voice activity
3. Transcribing speech segments using existing STT handler
4. Checking for wakeword and triggering callback

When secondary STT is enabled:
1. Records the full speech segment
2. Takes the first N seconds (default 2s) and uses secondary STT to transcribe
3. Checks for wakeword in the secondary transcription
4. If wakeword detected, uses the normal STT to transcribe the full audio

Wakewords match whole words, ignoring case, accents and punctuation, so "hi"
does not trigger on "this" and "Hey, Newelle!" matches "hey newelle".

When the wakeword is said without a request, the detector plays a short sound,
tells the UI it is listening, and treats the next sentence as the request.

When TTS interruption is enabled, a wakeword (or a stop word, which needs a
transcription) heard while TTS is playing stops the playback.

While paused (e.g. another part of the app records the microphone) the
detector keeps its stream open but ignores everything it hears.
"""

import difflib
import math
import os
import re
import threading
import time
import unicodedata
import uuid
import wave
from collections import deque
from gi.repository import GLib

try:
    import pyaudio
    import array
    DEPENDENCIES_AVAILABLE = True
except ImportError:
    DEPENDENCIES_AVAILABLE = False

from .vad import VoiceActivityDetector


_WORD_RE = re.compile(r"[^\W_]+")
_EDGE_PUNCTUATION = " \t\r\n,.;:!?\u00a1\u00bf-\u2013\u2014\u2026\"'\u00ab\u00bb()[]"
# STT engines often misspell names. Only long wakewords are matched loosely,
# since short ones would collide with common words.
FUZZY_MIN_LENGTH = 6
FUZZY_MIN_RATIO = 0.85


def normalize_text(text):
    """Lowercase text and drop accents and punctuation."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[\W_]+", " ", text.lower()).strip()


def _tokenize(text):
    return [(normalize_text(m.group()), m.start(), m.end()) for m in _WORD_RE.finditer(text or "")]


def _match_length(tokens, index, wakeword_tokens, fuzzy):
    """Return how many tokens starting at index form the wakeword, or 0."""
    joined = "".join(wakeword_tokens)
    n = len(wakeword_tokens)
    remaining = len(tokens) - index
    # Comparing without spaces also accepts words the STT split or merged
    for size in range(1, min(n + 1, remaining) + 1):
        if "".join(t[0] for t in tokens[index:index + size]) == joined:
            return size
    if fuzzy and len(joined) >= FUZZY_MIN_LENGTH:
        for size in (n, n - 1, n + 1):
            if size < 1 or size > remaining:
                continue
            candidate = "".join(t[0] for t in tokens[index:index + size])
            if (candidate[:1] == joined[:1]
                    and difflib.SequenceMatcher(None, candidate, joined).ratio() >= FUZZY_MIN_RATIO):
                return size
    return 0


def find_wakeword(text, wakewords, fuzzy=True):
    """Return the (start, end) character span of a wakeword in text, or None.

    The earliest match wins, and wakewords right next to it are included in
    the span ("hello newelle" with both configured).
    """
    tokens = _tokenize(text)
    keys = [w.split() for w in wakewords if w and w.split()]
    if not tokens or not keys:
        return None
    match = None
    for allow_fuzzy in ((False, True) if fuzzy else (False,)):
        for index in range(len(tokens)):
            size = max(_match_length(tokens, index, key, allow_fuzzy) for key in keys)
            if size:
                match = [index, index + size]
                break
        if match:
            break
    if match is None:
        return None
    start, end = match
    changed = True
    while changed:
        changed = False
        if end < len(tokens):
            size = max(_match_length(tokens, end, key, False) for key in keys)
            if size:
                end += size
                changed = True
        for key in keys:
            for size in range(1, min(len(key) + 1, start) + 1):
                if _match_length(tokens, start - size, key, False) == size:
                    start -= size
                    changed = True
                    break
    return tokens[start][1], tokens[end - 1][2]


def extract_command(text, span):
    """Remove the wakeword span from text, keeping the original casing."""
    start, end = span
    before = text[:start].rstrip(_EDGE_PUNCTUATION)
    after = text[end:].lstrip(_EDGE_PUNCTUATION)
    command = f"{before} {after}" if before and after else (before or after)
    return command.strip() if normalize_text(command) else ""

class WakewordDetector:
    """Continuous wakeword detector using Silero VAD and STT"""

    # Check an ongoing speech segment periodically instead of waiting for
    # silence. This lets the UI acknowledge the wakeword while the user is
    # still speaking the command.
    ONGOING_CHECK_INTERVAL = 1.0
    # How long to wait for the request after the wakeword was said alone
    COMMAND_WAIT_TIMEOUT = 8.0
    # Segments with less voiced audio than this are clicks or coughs
    MIN_VOICED_DURATION = 0.15
    # Continuous noise (e.g. a TV) must not keep a segment open forever
    MAX_SEGMENT_DURATION = 30.0
    # Silence kept at the end of a segment so word endings are not cut
    TRAILING_SILENCE_KEPT = 0.2

    def __init__(self, stt_handler, wakeword, vad_aggressiveness=1,
                 pre_buffer_duration=0.5, silence_duration=0.5, energy_threshold=500, callback=None,
                 on_speech_started=None, on_transcribing=None, on_transcribing_done=None,
                 secondary_stt_handler=None, wakeword_handler=None, secondary_stt_check_duration=2.0, audio_callback=None,
                 activation_callback=None, on_wakeword_recognized=None,
                 tts_interrupt_callback=None, is_tts_playing=None, stop_words="",
                 on_awaiting_command=None, feedback_sound=True):
        """Initialize wakeword detector

        Args:
            stt_handler: STTHandler instance for transcription
            wakeword: Word or phrase to detect (case-insensitive)
            vad_aggressiveness: Kept for compatibility (not used by Silero VAD)
            pre_buffer_duration: Seconds of audio to capture before speech (0.1-2.0)
            silence_duration: Seconds of silence to end speech segment (0.5-5.0)
            energy_threshold: Audio energy threshold to filter noise (0-1000)
            callback: Function to call when wakeword detected (receives command text)
            on_speech_started: Callback when speech detection starts
            on_transcribing: Callback when transcription starts
            on_transcribing_done: Callback when transcription completes
            secondary_stt_handler: Optional secondary STTHandler for quick wakeword check (secondary-stt mode)
            wakeword_handler: Optional specialized wakeword detection handler (openwakeword mode)
            secondary_stt_check_duration: Seconds of audio to check with secondary STT (default 2.0)
            activation_callback: Optional main-loop callback returning True if voice mode handles the wakeword
            on_wakeword_recognized: Optional main-loop callback fired as soon as an ongoing utterance contains a wakeword
            tts_interrupt_callback: Optional main-loop callback that stops the TTS playback. Enables TTS interruption
            is_tts_playing: Callable returning True while TTS is playing
            stop_words: Comma-separated words that stop the TTS playback without the wakeword
            on_awaiting_command: Optional main-loop callback receiving True when the wakeword was said
                alone and the next sentence is awaited as the request, and False when that wait ends
            feedback_sound: Play a short sound when waiting for the request and when the wait times out
        """
        if not DEPENDENCIES_AVAILABLE:
            raise ImportError("pysilero-vad, pyaudio, or numpy not available")

        self.stt_handler = stt_handler
        self.secondary_stt_handler = secondary_stt_handler
        self.wakeword_handler = wakeword_handler
        self.secondary_stt_check_duration = secondary_stt_check_duration
        self.wakewords = self._parse_wakewords(wakeword)
        self.vad_aggressiveness = vad_aggressiveness  # Kept for compatibility
        self.pre_buffer_duration = pre_buffer_duration
        self.silence_duration = silence_duration
        self.energy_threshold = energy_threshold
        self.callback = callback
        self.on_speech_started = on_speech_started
        self.audio_callback = audio_callback
        self.activation_callback = activation_callback
        self.on_wakeword_recognized = on_wakeword_recognized
        self.on_transcribing = on_transcribing
        self.on_transcribing_done = on_transcribing_done
        self.tts_interrupt_callback = tts_interrupt_callback
        self.is_tts_playing = is_tts_playing
        self.stop_words = self._parse_wakewords(stop_words)
        self.on_awaiting_command = on_awaiting_command
        self.feedback_sound = feedback_sound

        # Audio settings
        self.sample_rate = 16000  # Silero VAD works at 16kHz
        self.channels = 1

        # Noise reduction settings
        # Minimum speech frames: consecutive speech frames required to start detecting
        self.min_speech_frames = 1  # Require ~32ms of continuous speech (512 samples / 16000Hz)
        # Minimum speech ratio: percentage of frames that must be speech in a segment
        self.min_speech_ratio = 0.2  # 20% of frames must be speech (less strict for faster response)

        # State
        self.running = False
        self.thread = None
        self.audio = None
        self.stream = None
        self.vad = None
        self.chunk_size = None  # Will be set by VAD
        self._capture_stopped = threading.Event()
        self._capture_stopped.set()
        self._state_lock = threading.Lock()
        self._segment_interrupted = False
        self._segment_wakeword_detected = False
        self._interrupt_checked_frames = 0
        self._interrupt_check_thread = None
        # Only touched by the detection thread
        self._awaiting_command = False
        self._command_deadline = None
        self._segment_is_follow_up = False
        self._feedback_tones = {}
        self._paused = False

    def is_running(self):
        """Check if detector is running"""
        return self.running

    def is_stopped(self):
        """Return whether the detector worker released native audio resources."""
        return self._capture_stopped.is_set()

    def _parse_wakewords(self, wakeword_string):
        """Parse comma-separated wakewords into a list

        Args:
            wakeword_string: Comma-separated string of wakewords

        Returns:
            List of normalized wakewords (see normalize_text)
        """
        if not wakeword_string:
            return []
        return [w for w in (normalize_text(part) for part in wakeword_string.split(',')) if w]

    def set_wakeword(self, word):
        """Update wakeword at runtime"""
        self.wakewords = self._parse_wakewords(word)

    def set_pre_buffer_duration(self, duration):
        """Update pre-buffer duration at runtime"""
        self.pre_buffer_duration = duration

    def set_silence_duration(self, duration):
        """Update silence duration at runtime"""
        self.silence_duration = duration

    def set_energy_threshold(self, threshold):
        """Update energy threshold at runtime"""
        self.energy_threshold = threshold

    def set_stt_handler(self, stt_handler):
        """Update STT handler at runtime"""
        self.stt_handler = stt_handler

    def set_secondary_stt_handler(self, secondary_stt_handler):
        """Update secondary STT handler at runtime"""
        self.secondary_stt_handler = secondary_stt_handler

    def set_wakeword_handler(self, wakeword_handler):
        """Update wakeword handler at runtime"""
        self.wakeword_handler = wakeword_handler

    def set_secondary_stt_check_duration(self, duration):
        """Update secondary STT check duration at runtime"""
        self.secondary_stt_check_duration = duration

    def set_stop_words(self, words):
        """Update TTS stop words at runtime"""
        self.stop_words = self._parse_wakewords(words)

    def set_paused(self, paused):
        """Ignore the microphone while paused. Safe to call from any thread."""
        paused = bool(paused)
        if paused != self._paused:
            self._paused = paused
            print(f"WakewordDetector: {'Paused' if paused else 'Resumed'}")

    def is_paused(self):
        return self._paused

    def _listening(self):
        """Return False once results of the current audio must be discarded."""
        return self.running and not self._paused

    def set_feedback_sound(self, enabled):
        """Enable or disable the listening sounds at runtime"""
        self.feedback_sound = enabled

    def _handler_wakewords(self):
        """Wakewords to strip from transcriptions in wakeword model mode."""
        if self.wakeword_handler is None:
            return []
        try:
            return self._parse_wakewords(self.wakeword_handler.get_setting("wakeword") or "")
        except Exception:
            return []

    def _extract_command(self, transcript, trust_detection):
        """Return the request in transcript without the wakeword.

        trust_detection: the wakeword was already detected on this audio, so a
        transcript without it is still a request, unless it is so short that
        it is more likely the wakeword misheard by the STT.
        """
        transcript = (transcript or "").strip()
        wakewords = self.wakewords + self._handler_wakewords()
        span = find_wakeword(transcript, wakewords)
        if span is not None:
            return extract_command(transcript, span)
        if not trust_detection:
            return ""
        longest = max((len(w.split()) for w in wakewords), default=1)
        if len(_tokenize(transcript)) <= longest:
            return ""
        return transcript

    def _tts_playing(self):
        """Return True while TTS is playing, whether or not it can be interrupted"""
        if self.is_tts_playing is None:
            return False
        try:
            return bool(self.is_tts_playing())
        except Exception:
            return False

    def _tts_interrupt_active(self):
        """Return True if TTS interruption is enabled and TTS is playing"""
        if self.tts_interrupt_callback is None or self.is_tts_playing is None:
            return False
        try:
            return bool(self.is_tts_playing())
        except Exception:
            return False

    def _interrupt_tts(self):
        """Stop the TTS playback, at most once per speech segment"""
        if self._segment_interrupted:
            return
        self._segment_interrupted = True
        print("WakewordDetector: Interrupting TTS")
        GLib.idle_add(self.tts_interrupt_callback)

    def _notify_wakeword_recognized(self):
        """Notify the UI once for the current speech segment."""
        if self._segment_wakeword_detected or not self._listening():
            return
        self._segment_wakeword_detected = True
        print("WakewordDetector: Wakeword recognized")
        if self.on_wakeword_recognized:
            GLib.idle_add(self.on_wakeword_recognized)

    def _detect_ongoing(self, temp_file):
        """Return whether ongoing audio contains a wakeword and/or stop word."""
        if self.wakeword_handler is not None:
            result = self._transcribe_audio_wakeword(temp_file)
            return bool(result and result.strip()), False
        if self.secondary_stt_handler is None:
            return False, False
        text = self._transcribe_audio_secondary(temp_file) or ""
        return (
            find_wakeword(text, self.wakewords) is not None,
            find_wakeword(text, self.stop_words, fuzzy=False) is not None,
        )

    def _maybe_start_interrupt_check(self, frames):
        """Check the ongoing speech segment for a wakeword in the background."""
        if self.wakeword_handler is None and self.secondary_stt_handler is None:
            return
        # The request after a lone wakeword needs no wakeword check
        if self._segment_is_follow_up and not self._tts_interrupt_active():
            return
        thread = self._interrupt_check_thread
        if thread is not None and thread.is_alive():
            return
        frames_per_second = self.sample_rate / self.chunk_size
        if len(frames) - self._interrupt_checked_frames < frames_per_second * self.ONGOING_CHECK_INTERVAL:
            return
        self._interrupt_checked_frames = len(frames)
        window = max(1, int(self.secondary_stt_check_duration * frames_per_second))
        thread = threading.Thread(target=self._run_interrupt_check, args=(frames[-window:],), daemon=True)
        self._interrupt_check_thread = thread
        thread.start()

    def _run_interrupt_check(self, frames):
        temp_file = None
        try:
            cache_dir = os.path.join(GLib.get_user_cache_dir(), "newelle", "wakeword")
            os.makedirs(cache_dir, exist_ok=True)
            temp_file = os.path.join(cache_dir, f"interrupt_{uuid.uuid4().hex}.wav")
            if not self._save_to_wav(frames, temp_file):
                return
            wakeword_detected, stop_word_detected = self._detect_ongoing(temp_file)
            if not self._listening():
                return
            if wakeword_detected:
                self._notify_wakeword_recognized()
            if self._tts_interrupt_active() and (wakeword_detected or stop_word_detected):
                self._interrupt_tts()
        except Exception as e:
            print(f"WakewordDetector: Interrupt check error: {e}")
        finally:
            if temp_file and os.path.exists(temp_file):
                try:
                    os.remove(temp_file)
                except Exception as e:
                    print(f"WakewordDetector: Error removing temp file: {e}")

    def _calculate_rms_energy(self, frame):
        """Calculate RMS (root mean square) energy of audio frame

        Args:
            frame: Audio frame bytes

        Returns:
            RMS energy value (0-32767 for 16-bit audio)
        """
        try:
            # Convert bytes to array of 16-bit integers
            audio_data = array.array('h', frame)
            if len(audio_data) == 0:
                return 0

            # Calculate RMS
            sum_squares = sum(x * x for x in audio_data)
            rms = (sum_squares / len(audio_data)) ** 0.5
            return rms
        except:
            return 0

    def _init_audio(self):
        """Initialize PyAudio and unified VAD"""
        self.audio = pyaudio.PyAudio()

        # Initialize unified VAD and get required chunk size
        self.vad = VoiceActivityDetector(sample_rate=self.sample_rate)
        self.chunk_size = self.vad.chunk_samples()

        # Try to find a working input device
        device_index = None
        try:
            # Try default input device
            self.stream = self.audio.open(
                format=pyaudio.paInt16,
                channels=self.channels,
                rate=self.sample_rate,
                input=True,
                frames_per_buffer=self.chunk_size,
                input_device_index=device_index
            )
            self.stream.start_stream()
            print(f"WakewordDetector: Using default audio device (sample_rate={self.sample_rate}, chunk_size={self.chunk_size})")
        except Exception as e:
            print(f"WakewordDetector: Error opening audio stream: {e}")
            raise

    def _cleanup_audio(self):
        """Cleanup audio resources"""
        if self.stream is not None:
            try:
                self.stream.stop_stream()
            except:
                pass
            try:
                self.stream.close()
            except:
                pass
            self.stream = None

        if self.audio is not None:
            try:
                self.audio.terminate()
            except:
                pass
            self.audio = None

    def _save_to_wav(self, frames, filename):
        """Save audio frames to WAV file

        Args:
            frames: List of audio frames
            filename: Output filename

        Returns:
            True if successful
        """
        try:
            with wave.open(filename, 'wb') as wf:
                wf.setnchannels(self.channels)
                wf.setsampwidth(pyaudio.get_sample_size(pyaudio.paInt16))
                wf.setframerate(self.sample_rate)
                wf.writeframes(b''.join(frames))
            return True
        except Exception as e:
            print(f"WakewordDetector: Error saving WAV: {e}")
            return False

    def _transcribe_audio(self, temp_file):
        """Transcribe audio file using STT handler

        Args:
            temp_file: Path to WAV file

        Returns:
            Transcribed text or None
        """
        print("recognizing")
        try:
            result = self.stt_handler.recognize_file(temp_file)
            return result
        except Exception as e:
            print(f"WakewordDetector: Transcription error: {e}")
            return None

    def _transcribe_audio_secondary(self, temp_file):
        """Transcribe audio file using secondary STT handler

        Args:
            temp_file: Path to WAV file

        Returns:
            Transcribed text or None
        """
        print("recognizing with secondary STT")
        try:
            result = self.secondary_stt_handler.recognize_file(temp_file)
            return result
        except Exception as e:
            print(f"WakewordDetector: Secondary transcription error: {e}")
            return None

    def _transcribe_audio_wakeword(self, temp_file):
        """Transcribe audio file using wakeword handler

        Args:
            temp_file: Path to WAV file

        Returns:
            Detected wakewords or None
        """
        print("recognizing with wakeword handler")
        try:
            result = self.wakeword_handler.recognize_file(temp_file)
            return result
        except Exception as e:
            print(f"WakewordDetector: Wakeword handler error: {e}")
            return None

    def _activate_voice_mode(self):
        """Let the main loop check focus before deciding how to handle the wakeword."""
        if self.activation_callback is None:
            return False

        finished = threading.Event()
        handled = False

        def activate():
            nonlocal handled
            try:
                if self.running:
                    handled = self.activation_callback()
            finally:
                finished.set()
            return GLib.SOURCE_REMOVE

        GLib.idle_add(activate)
        # Stopping the detector must also unblock it when GTK is shutting down.
        while self.running:
            if finished.wait(0.05):
                return handled or not self.running
        return True

    def _get_feedback_tone(self, kind):
        """Return a short two-note chime: rising for "listen", falling for "cancel"."""
        tone = self._feedback_tones.get(kind)
        if tone is not None:
            return tone
        notes = (660.0, 990.0) if kind == "listen" else (660.0, 440.0)
        rate = self.sample_rate
        note_samples = int(rate * 0.09)
        fade = int(rate * 0.012)
        samples = array.array('h')
        for frequency in notes:
            for i in range(note_samples):
                envelope = min(1.0, i / fade, (note_samples - 1 - i) / fade)
                samples.append(int(32767 * 0.22 * envelope * math.sin(2 * math.pi * frequency * i / rate)))
        tone = samples.tobytes()
        self._feedback_tones[kind] = tone
        return tone

    def _play_feedback(self, kind):
        """Play a feedback sound on the detector thread, then drop the audio it recorded."""
        if not self.feedback_sound or self.audio is None or not self._listening():
            return
        stream = None
        try:
            stream = self.audio.open(format=pyaudio.paInt16, channels=1,
                                     rate=self.sample_rate, output=True)
            stream.write(self._get_feedback_tone(kind))
            # stop_stream() returns once the buffered sound has been played
            stream.stop_stream()
        except Exception as e:
            print(f"WakewordDetector: Error playing feedback sound: {e}")
        finally:
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
        self._drain_input()

    def _drain_input(self):
        """Discard microphone audio buffered while the detector was busy."""
        try:
            available = self.stream.get_read_available()
            if available > 0:
                self.stream.read(available, exception_on_overflow=False)
        except Exception:
            pass

    def _start_command_wait(self):
        """The wakeword was said alone: give feedback and await the request."""
        print(f"WakewordDetector: Wakeword without a request, waiting {self.COMMAND_WAIT_TIMEOUT}s for it")
        self._awaiting_command = True
        if self.on_awaiting_command:
            GLib.idle_add(self.on_awaiting_command, True)
        self._play_feedback("listen")
        # Count from the end of the sound, which is when the user can speak
        self._command_deadline = time.monotonic() + self.COMMAND_WAIT_TIMEOUT

    def _end_command_wait(self, timed_out=False):
        if not self._awaiting_command:
            return
        self._awaiting_command = False
        self._command_deadline = None
        if self.on_awaiting_command:
            GLib.idle_add(self.on_awaiting_command, False)
        if timed_out:
            print("WakewordDetector: No request heard, listening for the wakeword again")
            self._play_feedback("cancel")

    def _check_command_timeout(self):
        if self._command_deadline is not None and time.monotonic() > self._command_deadline:
            self._end_command_wait(timed_out=True)

    def _process_follow_up(self, temp_file_path):
        """Handle the sentence spoken after a lone wakeword as the request."""
        if self._tts_playing():
            # The microphone may be hearing the voice reply, not the user
            print("WakewordDetector: Ignoring speech while TTS is playing, still waiting for the request")
            return
        if not self._listening():
            return
        if self.audio_callback:
            self._end_command_wait()
            self.audio_callback(temp_file_path)
            return
        transcript = self._transcribe_audio(temp_file_path) or ""
        if not self._listening():
            return
        span = find_wakeword(transcript, self.wakewords + self._handler_wakewords())
        if span is not None:
            command = extract_command(transcript, span)
        else:
            command = transcript.strip() if normalize_text(transcript) else ""
        if command:
            print(f"WakewordDetector: Request after wakeword: '{command}'")
            self._end_command_wait()
            if self.callback:
                GLib.idle_add(self.callback, command)
        elif span is not None:
            self._notify_wakeword_recognized()
            self._start_command_wait()
        else:
            print("WakewordDetector: Nothing understood, still waiting for the request")

    def _process_speech(self, frames):
        """Process detected speech segment

        Args:
            frames: List of audio frames
        """
        if not frames:
            return

        # The background check shares the STT handlers with this method
        check_thread = self._interrupt_check_thread
        if check_thread is not None:
            check_thread.join()
            self._interrupt_check_thread = None
        tts_playing = self._tts_interrupt_active()

        temp_file_path = None
        temp_file_secondary = None
        try:
            if self.on_transcribing:
                GLib.idle_add(self.on_transcribing)

            wakeword_cache_dir = os.path.join(GLib.get_user_cache_dir(), "newelle", "wakeword")
            os.makedirs(wakeword_cache_dir, exist_ok=True)
            temp_file_path = os.path.join(wakeword_cache_dir, f"speech_{uuid.uuid4().hex}.wav")
            if not self._save_to_wav(frames, temp_file_path):
                return

            if self._segment_is_follow_up:
                self._process_follow_up(temp_file_path)
                return

            detected = False
            # Full transcript of the segment from the primary STT, if already known
            transcript = None
            # Secondary transcript, when it covers the whole segment
            secondary_full = None
            heard = ""
            if self.wakeword_handler is not None:
                # The ongoing check may already have found it
                detected = self._segment_wakeword_detected
                if not detected:
                    print("WakewordDetector: Checking with wakeword handler")
                    result = self._transcribe_audio_wakeword(temp_file_path)
                    detected = bool(result and result.strip())
                    if detected:
                        print(f"WakewordDetector: Wakeword handler detected: '{result}'")
            elif self.secondary_stt_handler is not None:
                check_frames_count = max(1, int(self.secondary_stt_check_duration * self.sample_rate / self.chunk_size))
                # Checks of the ongoing segment also cover wakewords said
                # after the first seconds
                detected = self._segment_wakeword_detected
                if not detected:
                    temp_file_secondary = os.path.join(wakeword_cache_dir, f"secondary_{uuid.uuid4().hex}.wav")
                    if self._save_to_wav(frames[:check_frames_count], temp_file_secondary):
                        print(f"WakewordDetector: Checking first {self.secondary_stt_check_duration}s with secondary STT")
                        heard = self._transcribe_audio_secondary(temp_file_secondary) or ""
                        detected = find_wakeword(heard, self.wakewords) is not None
                        if len(frames) <= check_frames_count:
                            secondary_full = heard
                    else:
                        transcript = heard = self._transcribe_audio(temp_file_path) or ""
                        detected = find_wakeword(transcript, self.wakewords) is not None
            else:
                transcript = heard = self._transcribe_audio(temp_file_path) or ""
                detected = find_wakeword(transcript, self.wakewords) is not None

            if not self._listening():
                print("WakewordDetector: Paused while processing, discarding speech")
                return
            if not detected:
                if tts_playing and find_wakeword(heard, self.stop_words, fuzzy=False):
                    self._interrupt_tts()
                else:
                    print(f"WakewordDetector: Speech detected but no wakeword found. Transcription: '{heard}'")
                return

            self._notify_wakeword_recognized()
            if tts_playing:
                self._interrupt_tts()
            if self._activate_voice_mode():
                return

            if self.audio_callback:
                known = transcript if transcript is not None else secondary_full
                if known is not None and not self._extract_command(known, True):
                    self._start_command_wait()
                    return
                self.audio_callback(temp_file_path)
                return

            if transcript is None:
                print("WakewordDetector: Wakeword found, transcribing full audio with primary STT")
                transcript = self._transcribe_audio(temp_file_path) or ""
            if not self._listening():
                print("WakewordDetector: Paused while processing, discarding speech")
                return
            command = self._extract_command(transcript, True)
            if command:
                print(f"WakewordDetector: Wakeword detected! Command: '{command}'")
                if self.callback:
                    GLib.idle_add(self.callback, command)
            else:
                self._start_command_wait()

        except Exception as e:
            print(f"WakewordDetector: Error processing speech: {e}")
            import traceback
            traceback.print_exc()
        finally:
            if self.on_transcribing_done:
                GLib.idle_add(self.on_transcribing_done)
            for temp_file in [temp_file_path, temp_file_secondary]:
                if temp_file and os.path.exists(temp_file):
                    try:
                        os.remove(temp_file)
                    except Exception as e:
                        print(f"WakewordDetector: Error removing temp file: {e}")

    def _finish_segment(self, frames, silence_frames, voiced_frames):
        """Trim the trailing silence of a segment and process it."""
        frames_per_second = self.sample_rate / self.chunk_size
        trim = max(0, silence_frames - int(self.TRAILING_SILENCE_KEPT * frames_per_second))
        if trim:
            frames = frames[:len(frames) - trim]
        voiced = voiced_frames / frames_per_second
        if voiced < self.MIN_VOICED_DURATION:
            print(f"WakewordDetector: Ignoring short noise ({voiced:.2f}s of voice)")
            if self.on_transcribing_done:
                GLib.idle_add(self.on_transcribing_done)
            return
        print(f"WakewordDetector: Speech ended, processing... ({voiced:.2f}s of voice, {len(frames) / frames_per_second:.2f}s total)")
        self._process_speech(frames)

    def _detection_loop(self):
        """Main detection loop (runs in daemon thread)"""
        try:
            self._init_audio()
            frames_per_second = self.sample_rate / self.chunk_size

            # Pre-buffer to capture audio before speech starts
            pre_buffer = deque(maxlen=max(1, int(self.pre_buffer_duration * frames_per_second)))
            silence_threshold = max(1, int(self.silence_duration * frames_per_second))
            max_segment_frames = int(self.MAX_SEGMENT_DURATION * frames_per_second)

            in_speech = False
            silence_frames = 0
            speech_frames = []
            consecutive_speech_frames = 0
            voiced_frames = 0

            wakewords_str = ', '.join(f"'{w}'" for w in self.wakewords)
            print(f"WakewordDetector: Starting detection loop for {wakewords_str}")
            print(f"WakewordDetector: Energy threshold={self.energy_threshold}, min speech frames={self.min_speech_frames}")

            while self.running:
                try:
                    if self.stream is None or not self.stream.is_active():
                        print("WakewordDetector: Stream not active, attempting to reinitialize...")
                        self._cleanup_audio()
                        time.sleep(0.5)
                        if not self.running:
                            break
                        self._init_audio()
                        continue

                    frame = self.stream.read(self.chunk_size, exception_on_overflow=False)
                    if not frame:
                        continue

                    if self._paused:
                        # Keep reading so no stale audio is buffered on resume
                        if in_speech:
                            print("WakewordDetector: Paused, dropping current speech")
                            if self.on_transcribing_done:
                                GLib.idle_add(self.on_transcribing_done)
                        in_speech = False
                        speech_frames = []
                        silence_frames = 0
                        consecutive_speech_frames = 0
                        voiced_frames = 0
                        pre_buffer.clear()
                        self._end_command_wait()
                        continue

                    if not in_speech:
                        self._check_command_timeout()

                    # Low-energy frames are noise or pauses, skip the VAD for them
                    low_energy = self._calculate_rms_energy(frame) < self.energy_threshold
                    if low_energy:
                        is_speech = False
                    else:
                        try:
                            is_speech = self.vad.get_speech_probability(frame) >= 0.5
                        except Exception as vad_error:
                            print(f"WakewordDetector: VAD error: {vad_error}")
                            continue

                    if not in_speech:
                        pre_buffer.append(frame)
                        if not is_speech:
                            consecutive_speech_frames = 0 if low_energy else max(0, consecutive_speech_frames - 1)
                            continue
                        consecutive_speech_frames += 1
                        if consecutive_speech_frames < self.min_speech_frames:
                            continue
                        in_speech = True
                        speech_frames = list(pre_buffer)
                        voiced_frames = consecutive_speech_frames
                        silence_frames = 0
                        self._segment_interrupted = False
                        self._segment_wakeword_detected = False
                        self._segment_is_follow_up = self._awaiting_command
                        self._interrupt_checked_frames = 0
                        print("WakewordDetector: Speech started" + (" (request after wakeword)" if self._segment_is_follow_up else ""))
                        if self.on_speech_started:
                            GLib.idle_add(self.on_speech_started)
                        continue

                    # Pauses are kept so the STT gets the words as spoken
                    speech_frames.append(frame)
                    if is_speech:
                        voiced_frames += 1
                        silence_frames = 0
                        self._maybe_start_interrupt_check(speech_frames)
                    else:
                        silence_frames += 1

                    if silence_frames >= silence_threshold or len(speech_frames) >= max_segment_frames:
                        self._finish_segment(speech_frames, silence_frames, voiced_frames)
                        in_speech = False
                        speech_frames = []
                        silence_frames = 0
                        consecutive_speech_frames = 0
                        voiced_frames = 0
                        pre_buffer.clear()

                except OSError as e:
                    print(f"WakewordDetector: Audio I/O error: {e}")
                    if not self.running:
                        break
                    # Try to reinitialize audio
                    try:
                        self._cleanup_audio()
                        time.sleep(1.0)
                        if not self.running:
                            break
                        self._init_audio()
                    except:
                        time.sleep(0.5)
                except Exception as e:
                    print(f"WakewordDetector: Error in detection loop: {type(e).__name__}: {e}")
                    import traceback
                    traceback.print_exc()
                    if not self.running:
                        break
                    time.sleep(0.1)

        except Exception as e:
            print(f"WakewordDetector: Fatal error in detection loop: {e}")
        finally:
            self._end_command_wait()
            self._cleanup_audio()
            with self._state_lock:
                self.running = False
                self._capture_stopped.set()
                if self.thread is threading.current_thread():
                    self.thread = None
            print("WakewordDetector: Detection loop stopped")
    def start(self):
        """Start continuous listening in daemon thread"""
        with self._state_lock:
            if self.running or not self._capture_stopped.is_set():
                print("WakewordDetector: Already running or stopping")
                return False
            self.running = True
            self._capture_stopped.clear()
            self.thread = threading.Thread(
                target=self._detection_loop,
                daemon=True,
            )
            thread = self.thread
        try:
            thread.start()
        except Exception:
            with self._state_lock:
                self.running = False
                self.thread = None
                self._capture_stopped.set()
            raise
        print("WakewordDetector: Started")
        return True

    def stop(self):
        """Stop listening"""
        with self._state_lock:
            if self._capture_stopped.is_set():
                self.running = False
                return False
            self.running = False

        # Do not close the stream here.  read() may still be executing on the
        # detector thread; that thread owns all native teardown in finally.
        print("WakewordDetector: Stop requested")
        return True
