import json
from .stt import STTHandler
from ...utility.live_transcription import resample_pcm


class VoskHandler(STTHandler): 
    key = "vosk"

    def supports_live_transcription(self) -> bool:
        return True

    @staticmethod
    def get_extra_requirements() -> list:
        return ["vosk", "speechrecognition"]

    def get_extra_settings(self) -> list:
        return super().get_extra_settings() + [
            {
                "key": "path",
                "title": _("Model Path"),
                "description": _("Absolute path to the VOSK model (unzipped)"),
                "type": "entry",
                "website": "https://alphacephei.com/vosk/models",
                "default": ""
            },
        ]

    async def transcribe_stream(self, chunks, sample_rate, on_partial):
        from vosk import KaldiRecognizer, Model

        model_path = self.get_setting("path")
        if not model_path:
            raise ValueError("Set a Vosk model path before using live transcription")
        recognizer = KaldiRecognizer(Model(model_path), 16000)
        transcript = ""
        async for data in resample_pcm(chunks, sample_rate, 16000):
            if recognizer.AcceptWaveform(data):
                segment = json.loads(recognizer.Result()).get("text", "")
                if segment:
                    transcript = (transcript + " " + segment).strip()
                    on_partial(transcript)
            else:
                partial = json.loads(recognizer.PartialResult()).get("partial", "")
                on_partial((transcript + " " + partial).strip())

        final_segment = json.loads(recognizer.FinalResult()).get("text", "")
        return (transcript + " " + final_segment).strip()

    def recognize_file(self, path):
        import speech_recognition as sr
        from vosk import Model
        r = sr.Recognizer()
        with sr.AudioFile(path) as source:
            audio = r.record(source)
        path = self.get_setting("path")
        r.vosk_model = Model(path)
        try:
            res = json.loads(r.recognize_vosk(audio))["text"]
        except sr.UnknownValueError:
            return None
        except Exception as e:
            print(e)
            return None
        return res
