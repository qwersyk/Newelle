"""Run streaming speech recognition independently of microphone capture."""

import asyncio
import base64
import json
import logging
import queue
import threading
import time


logger = logging.getLogger(__name__)


class LiveTranscription:
    """Own one provider session. Capture threads never wait for the provider."""

    def __init__(self, stt, sample_rate, on_partial):
        self._chunks = queue.Queue(maxsize=512)
        self._input_ended = threading.Event()
        self._input_consumed = threading.Event()
        self._cancelled = threading.Event()
        self._worker = None
        self._result = None
        self.stt = stt
        self._thread = threading.Thread(
            target=lambda: asyncio.run(self._run(stt, sample_rate, on_partial)),
            name="live-transcription",
            daemon=True,
        )
        self._thread.start()

    @classmethod
    def start(cls, stt, sample_rate, on_partial, *, direct_audio=False):
        if direct_audio or stt is None or not stt.live_transcription_enabled() or not stt.is_installed():
            return None
        return cls(stt, sample_rate, on_partial)

    def feed(self, data):
        if self._cancelled.is_set() or self._input_ended.is_set() or not self._thread.is_alive():
            return
        try:
            self._chunks.put_nowait(data)
        except queue.Full:
            self.cancel()

    def end_input(self):
        self._input_ended.set()

    def result(self, is_current=lambda: True):
        """Wait for the final transcript on a processing thread."""
        self.end_input()
        timeout = getattr(self.stt, "live_transcription_timeout", 8)
        deadline = time.monotonic() + timeout
        while self._thread.is_alive():
            if not is_current() or time.monotonic() >= deadline:
                self.cancel()
                return None
            self._thread.join(0.05)
        if is_current() and not self._cancelled.is_set():
            return self._result
        return None

    def cancel(self):
        self._cancelled.set()
        worker = self._worker
        if worker is not None:
            loop, task = worker
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass  # The session already closed.

    async def _audio(self):
        while not self._cancelled.is_set():
            ended = self._input_ended.is_set()
            try:
                yield self._chunks.get_nowait()
            except queue.Empty:
                if ended:
                    self._input_consumed.set()
                    return
                await asyncio.sleep(0.02)

    async def _run(self, stt, sample_rate, on_partial):
        self._worker = asyncio.get_running_loop(), asyncio.current_task()

        def partial(text):
            if not self._cancelled.is_set():
                on_partial(self, text)

        async def expire_after_capture():
            while not self._input_ended.is_set():
                await asyncio.sleep(0.1)
            await asyncio.sleep(getattr(stt, "live_transcription_timeout", 8))
            self.cancel()

        watchdog = asyncio.create_task(expire_after_capture())
        try:
            if self._cancelled.is_set():
                return
            text = await stt.transcribe_stream(self._audio(), sample_rate, partial)
            if text and self._input_consumed.is_set():
                self._result = text.strip() or None
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning("Live transcription failed (%s). Falling back to file recognition.", type(exc).__name__)
        finally:
            self._worker = None
            watchdog.cancel()


async def resample_pcm(chunks, sample_rate, target_rate):
    if sample_rate == target_rate:
        async for data in chunks:
            yield data
        return

    from audioop import ratecv

    state = None
    async for data in chunks:
        data, state = ratecv(data, 2, 1, sample_rate, target_rate, state)
        if data:
            yield data


async def transcription_events(socket):
    async for raw in socket:
        event = json.loads(raw)
        if event.get("type") == "error" or event.get("type", "").endswith(".failed"):
            raise RuntimeError("Provider rejected live transcription")
        yield event


async def transcribe_websocket(
    url, api_key, session, chunks, receive_transcript, *, append_event, end_event,
    wait_for_created=False,
):
    from websockets.asyncio.client import connect

    async with connect(
        url, additional_headers={"Authorization": f"Bearer {api_key}"},
        open_timeout=5, close_timeout=1,
    ) as socket:
        events = transcription_events(socket)
        async with asyncio.timeout(5):
            if wait_for_created:
                async for event in events:
                    if event["type"] == "session.created":
                        break
                else:
                    raise ConnectionError("Live transcription session did not start")
            await socket.send(json.dumps({"type": "session.update", "session": session}))
            async for event in events:
                if event["type"] == "session.updated":
                    break
            else:
                raise ConnectionError("Live transcription session was not configured")

        async def send_audio():
            async for data in chunks:
                await socket.send(json.dumps({
                    "type": append_event, "audio": base64.b64encode(data).decode("ascii"),
                }))
                # WebSocket sends can complete without yielding to the receiver.
                await asyncio.sleep(0)
            await socket.send(json.dumps(end_event))

        async with asyncio.TaskGroup() as tasks:
            sender = tasks.create_task(send_audio())
            transcript = await receive_transcript(events)
            await sender
        return transcript
