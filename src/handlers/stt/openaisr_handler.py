from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .stt import STTHandler
from ...utility.live_transcription import resample_pcm, transcribe_websocket

class OpenAISRHandler(STTHandler):
    key = "openai_sr"

    @staticmethod
    def get_extra_requirements() -> list:
        return ["openai", "websockets"]

    def supports_live_transcription(self) -> bool:
        return True

    def get_extra_settings(self) -> list:
        return super().get_extra_settings() + [
            {
                "key": "endpoint",
                "title": _("API Endpoint"),
                "description": _("Endpoint for OpenAI requests"),
                "type": "entry",
                "default": "https://api.openai.com/v1/"
            },
            {
                "key": "api",
                "title": _("API Key"),
                "description": _("API Key for OpenAI"),
                "type": "entry",
                "default": "",
                "password": True,
            },
            {
                "key": "model",
                "title": _("Whisper Model"),
                "description": _("Name of the OpenAI model"),
                "type": "entry",
                "default": "whisper-1",
            },
            {
                "key": "language",
                "title": _("Language"),
                "description": _("Optional: Specify the language for transcription. Use ISO 639-1 language codes (e.g. \"en\" for English, \"fr\" for French, etc.). "),
                "type": "entry",
                "default": "",
            }
        ]

    async def transcribe_stream(self, chunks, sample_rate, on_partial):
        endpoint = self.get_setting("endpoint") or "https://api.openai.com/v1/"
        parsed = urlsplit(endpoint)
        scheme = {"https": "wss", "wss": "wss", "http": "ws", "ws": "ws"}.get(
            parsed.scheme, "wss"
        )
        base_path = parsed.path.rstrip("/")
        if not base_path.endswith("/v1"):
            base_path += "/v1"
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        query["intent"] = "transcription"
        url = urlunsplit((
            scheme, parsed.netloc, base_path + "/realtime", urlencode(query), ""
        ))
        model = "gpt-live-transcribe"
        session = {
            "type": "transcription",
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": 24000},
                    "transcription": {"model": model},
                    "turn_detection": None,
                }
            },
        }
        language = self.get_setting("language")
        if language:
            session["audio"]["input"]["transcription"]["languages"] = [language]

        async def receive_transcript(events):
            parts = []
            async for event in events:
                event_type = event.get("type")
                if event_type == "conversation.item.input_audio_transcription.delta":
                    parts.append(event.get("delta", ""))
                    on_partial("".join(parts))
                elif event_type == "conversation.item.input_audio_transcription.completed":
                    return event.get("transcript", "")
            raise ConnectionError("OpenAI transcription was not completed")

        return await transcribe_websocket(
            url, self.get_setting("api"), session,
            resample_pcm(chunks, sample_rate, 24000), receive_transcript,
            append_event="input_audio_buffer.append",
            end_event={"type": "input_audio_buffer.commit"},
            wait_for_created=True,
        )

    def recognize_file(self, path) -> str | None:
        import openai
        key = self.get_setting("api")
        model = self.get_setting("model")
        language = str(self.get_setting("language"))
        if language == "":
            language = openai.NOT_GIVEN
        client = openai.Client(api_key=key, base_url=self.get_setting("endpoint"))
        with open(path, "rb") as audio_file:
           transcription = client.audio.transcriptions.create(
                file=(path, audio_file.read()),
                model=model,
                language=language
            )
        return transcription.text
