from abc import abstractmethod
import gettext

from ...utility.pip import find_module
from ..extra_settings import ExtraSettings
from ..handler import Handler

_ = gettext.gettext


class STTHandler(Handler):
    """Every STT Handler should extend this class"""
    key = ""
    schema_key = "stt-settings"

    def set_secondary_settings(self, secondary: bool):
        """Set the secondary settings for the STT"""
        if secondary:
            self.schema_key = "stt-secondary-settings"
        else:
            self.schema_key = "stt-settings"

    def is_secondary(self) -> bool:
        """Return if the STT is a secondary one"""
        return self.schema_key == "stt-secondary-settings"

    def is_installed(self) -> bool:
        """If the handler is installed"""
        for module in self.get_extra_requirements():
            if module == "speechrecognition":
                module = "speech_recognition"
            if find_module(module) is None:
                return False
        return True

    def supports_live_transcription(self) -> bool:
        """Whether this provider can transcribe audio as it arrives."""
        return False

    def live_transcription_enabled(self) -> bool:
        return (
            not self.is_secondary()
            and self.supports_live_transcription()
            and self.get_setting("live-transcription", False, False) is True
        )

    async def transcribe_stream(self, chunks, sample_rate: int, on_partial) -> str | None:
        """Read async mono PCM16LE chunks, report full previews, and return the final text."""
        raise NotImplementedError

    @abstractmethod
    def recognize_file(self, path) -> str | None:
        """Recognize a given audio file"""
        pass

    def get_extra_settings(self) -> list:
        if not self.is_secondary() and self.supports_live_transcription():
            return [
                ExtraSettings.ToggleSetting(
                    "live-transcription", _("Live transcription"),
                    _("Show words as you speak by transcribing during recording"),
                    False,
                )
            ]
        return []
