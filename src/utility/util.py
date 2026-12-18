import base64
import fnmatch
import gettext
import hashlib
import json
import os
import re
import time

from .media import (
    extract_image,
    extract_audio,
    get_file_base64,
    get_image_base64,
    get_user_message_context_ranges,
    prepare_file_message,
    prepare_audio_message,
    save_api_attachment,
    video_frame_content,
)

_ = gettext.gettext


class LLMResponse(str):
    """Generated text with optional JSON-safe provider state and usage.

    Usage contains provider-reported counts such as input_tokens, output_tokens,
    cache_read_tokens and cache_write_tokens. Input totals include cached tokens;
    output totals include reasoning tokens, when reported separately by providers.
    Cache and reasoning counts are breakdowns, not additions to those totals.
    Omit unknown counts; zero means
    a measured zero. Read attributes before string operations, which return
    plain strings. Streaming handlers attach usage to their final return value.
    """

    def __new__(cls, value: str, response_metadata: dict | None = None, *, usage: dict | None = None):
        result = super().__new__(cls, value)
        result.response_metadata = response_metadata
        result.usage = dict(usage) if usage is not None else None
        return result


# Keep legacy imports, positional construction and persisted references working.
_ResponseText = LLMResponse


def _normalize_arguments_for_id(arguments) -> str:
    """Produce a stable string form of tool arguments for hashing.

    Accepts dict/list/str/None. Strings are parsed as JSON when possible so a
    serialized and a structured form of the same payload hash identically.
    """
    if arguments is None:
        return ""
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (json.JSONDecodeError, ValueError):
            return arguments
    try:
        return json.dumps(arguments, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        return repr(arguments)


def _make_tool_call_id(name: str, arguments, occurrence_index: int = 0) -> str:
    """Generate a deterministic OpenAI-style ``call_<hex>`` id.

    Used as a fallback when a tool call lacks an explicit id. Because it is a
    pure function of (name, arguments, occurrence index), re-parsing the same
    content always yields the same id — so a previously stored
    ``[Tool: …, ID: X]`` console row keeps matching the assistant tool call
    derived from the same JSON block on the next round-trip.
    """
    payload = f"{name or ''}|{_normalize_arguments_for_id(arguments)}|{occurrence_index}".encode()
    return "call_" + hashlib.sha1(payload).hexdigest()[:24]


def _coerce_explicit_id(value) -> str | None:
    """Return ``value`` stripped if it is a non-empty string, else ``None``."""
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


_NATIVE_TOOL_JSON_BLOCK_RE = re.compile(r'```json\s*(.*?)\s*```', re.DOTALL)
_NATIVE_TOOL_CONSOLE_FULL_RE = re.compile(r"^\[Tool:\s*(.*?),\s*ID:\s*(.*?)\]\n(.*)", re.DOTALL)


def parse_tool_console_message(message: str) -> tuple[str, str, str] | None:
    """Parse a ``[Tool: <name>, ID: <id>]\\n<content>`` Console row.

    Returns ``(name, id, content)`` or ``None`` when the row is not a tool
    response. Used by handler-side history converters so the parsing rule
    stays in lockstep with what :func:`convert_messages_openai_to_newelle`
    and :func:`convert_history_newelle` write.
    """
    if not isinstance(message, str):
        return None
    match = _NATIVE_TOOL_CONSOLE_FULL_RE.match(message)
    if not match:
        return None
    return match.group(1), match.group(2), match.group(3)


def parse_assistant_native_tool_calls(
    assistant_message: str,
    following_console_msgs: list[tuple[int, dict]],
    arguments_as_json_string: bool = True,
) -> tuple[str, list[dict], set[int]] | None:
    """Extract OpenAI-style ``tool_calls`` from a Newelle assistant message.

    The id for each tool call is resolved with this precedence (matching
    :func:`convert_history_openai`):

    1. An explicit ``id`` embedded in the assistant ``\\`\\`\\`json`` block.
       This preserves provider IDs when parallel calls to the same tool finish
       in a different order.
    2. The id of the first not-yet-used Console row whose tool name matches,
       retained as a compatibility fallback for older messages without IDs.
    3. A deterministic ``call_<hash>`` derived from
       ``(name, arguments, occurrence_index)``.

    Args:
        assistant_message: Raw text of the Newelle ``Assistant`` row.
        following_console_msgs: ``(history_index, message_dict)`` pairs for
            ``Console`` rows that appear after the assistant message in the
            same Newelle history; only those with a ``[Tool: …, ID: …]``
            prefix participate in name matching.
        arguments_as_json_string: When ``True`` (OpenAI format) the
            ``function.arguments`` field is JSON-serialized; when ``False``
            (Ollama native format) it is left as a Python dict.

    Returns:
        ``(text_part, tool_calls, used_console_indices)`` if at least one
        valid tool call was extracted, else ``None``. ``text_part`` is the
        assistant prose that precedes the first JSON block, stripped.
    """
    if "```json" not in assistant_message:
        return None
    json_blocks = list(_NATIVE_TOOL_JSON_BLOCK_RE.finditer(assistant_message))
    if not json_blocks:
        return None

    text_part = assistant_message[:assistant_message.find("```json")].strip()
    used_console: set[int] = set()
    tool_calls: list[dict] = []

    for block_index, block in enumerate(json_blocks):
        try:
            tool_data = json.loads(block.group(1).strip())
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(tool_data, dict):
            continue

        tool_name = tool_data.get("name", tool_data.get("tool"))
        if not isinstance(tool_name, str) or not tool_name:
            continue
        tool_args = tool_data.get("arguments", {})

        tool_id = _coerce_explicit_id(tool_data.get("id"))
        if tool_id is not None:
            for ci, cm in following_console_msgs:
                if ci in used_console:
                    continue
                parsed = parse_tool_console_message(cm.get("Message", ""))
                if parsed is not None and parsed[1] == tool_id:
                    used_console.add(ci)
                    break
        else:
            for ci, cm in following_console_msgs:
                if ci in used_console:
                    continue
                parsed = parse_tool_console_message(cm.get("Message", ""))
                if parsed is not None and parsed[0] == tool_name:
                    tool_id = parsed[1]
                    used_console.add(ci)
                    break
        if tool_id is None:
            tool_id = _make_tool_call_id(tool_name or "", tool_args, block_index)

        if arguments_as_json_string:
            args_value = tool_args if isinstance(tool_args, str) else json.dumps(tool_args)
        else:
            args_value = tool_args

        tool_calls.append({
            "id": tool_id,
            "type": "function",
            "function": {
                "name": tool_name,
                "arguments": args_value,
            },
        })

    if not tool_calls:
        return None
    return text_part, tool_calls, used_console


def convert_messages_openai_to_newelle(messages: list) -> tuple[str, list[dict], list[str]]:
    """Convert OpenAI format messages to Newelle format.

    Args:
        messages (list): List of messages with "role" and "content" keys or attributes.

    Returns:
        tuple of (last_user_message, history, system_prompt)
    """
    system_prompt = []
    history = []
    last_user_message = ""

    def _tool_calls_function_dict(tc):
        """Normalize a tool_calls entry to a function dict."""
        if isinstance(tc, dict):
            fn = tc.get("function") or {}
        else:
            fn = getattr(tc, "function", None)
        if fn is None:
            return {}
        if isinstance(fn, dict):
            return fn
        if hasattr(fn, "model_dump"):
            return fn.model_dump()
        return vars(fn) if hasattr(fn, "__dict__") else {}

    for msg_index, msg in enumerate(messages):
        if isinstance(msg, dict):
            role = msg.get("role", "user")
            content = msg.get("content")
            tool_calls = msg.get("tool_calls")
            tool_call_id = msg.get("tool_call_id")
            name = msg.get("name")
        else:
            role = getattr(msg, "role", "user")
            content = getattr(msg, "content", None)
            tool_calls = getattr(msg, "tool_calls", None)
            tool_call_id = getattr(msg, "tool_call_id", None)
            name = getattr(msg, "name", None)
        if content is None:
            content = ""
        if isinstance(content, list):
            parts = []
            for item in content:
                if not isinstance(item, dict):
                    raise TypeError(_("Content parts must be objects"))
                kind = item.get("type")
                if kind in ("text", "input_text"):
                    if not isinstance(item.get("text"), str):
                        raise ValueError(_("Text content must be a string"))
                    parts.append(item["text"])
                elif role == "user" and kind in ("image_url", "video_url", "input_image"):
                    value = item.get("image_url" if kind == "input_image" else kind)
                    url = value.get("url") if isinstance(value, dict) else value
                    if not isinstance(url, str):
                        raise ValueError(_("Attachment URL is required"))
                    lang = "video" if kind == "video_url" else "image"
                    path = save_api_attachment(url, lang, remote=True)
                    parts.append(f"```{lang}\n{path}\n```")
                elif role == "user" and kind in ("file", "input_file"):
                    file = item.get("file", {}) if kind == "file" else item
                    if not isinstance(file, dict):
                        raise ValueError(_("File content must be an object"))
                    data = file.get("file_data") or file.get("file_url")
                    if not isinstance(data, str):
                        raise ValueError(_("File inputs require file_data or file_url; file IDs are not supported"))
                    processing = file.get("processing", "auto")
                    if processing not in ("auto", "direct", "rag"):
                        raise ValueError(_("File processing must be auto, direct or rag"))
                    path = save_api_attachment(data, file.get("filename") or "attachment", remote=bool(file.get("file_url")))
                    lang = {"auto": "file", "direct": "file_direct", "rag": "file_rag"}[processing]
                    parts.append(f"```{lang}\n{path}\n```")
                else:
                    raise ValueError(_("Unsupported content part: {0}").format(kind))
            content = "\n".join(parts)

        if role == "system":
            system_prompt.append(content)
        elif role == "tool":
            tool_name = name or "unknown"
            tid = _coerce_explicit_id(tool_call_id)
            if tid is None:
                tid = _make_tool_call_id(
                    tool_name,
                    content if isinstance(content, str) else "",
                    msg_index,
                )
            history.append({
                "User": "Console",
                "Message": f"[Tool: {tool_name}, ID: {tid}]\n{content}",
            })
        elif role == "assistant" and tool_calls:
            parts = [] 
            if content:
                parts.append(content)
            for tc_index, tc in enumerate(tool_calls):
                fn = _tool_calls_function_dict(tc)
                tool_data = {
                    "name": fn.get("name", ""),
                    "arguments": fn.get("arguments", {}),
                }
                if isinstance(tool_data["arguments"], str):
                    try:
                        tool_data["arguments"] = json.loads(tool_data["arguments"])
                    except json.JSONDecodeError:
                        pass
                if isinstance(tc, dict):
                    raw_tc_id = tc.get("id")
                else:
                    raw_tc_id = getattr(tc, "id", None)
                tc_id = _coerce_explicit_id(raw_tc_id)
                if tc_id is None:
                    tc_id = _make_tool_call_id(
                        tool_data["name"], tool_data["arguments"], tc_index
                    )
                tool_data["id"] = tc_id
                parts.append(f"```json\n{json.dumps(tool_data)}\n```")
            history.append({"User": "Assistant", "Message": "\n".join(parts)})
        elif role == "user":
            last_user_message = content
            history.append({"User": "User", "Message": content})
        elif role == "assistant":
            history.append({"User": "Assistant", "Message": content})

    return last_user_message, history, system_prompt


def parse_tool_calls_from_assistant_content(text: str) -> tuple[str | None, list[dict]]:
    """Pull ``tool_calls`` out of assistant text that uses fenced ```json blocks (Newelle native).

    Recognizes JSON objects with a ``tool`` key or ``name`` plus ``arguments``, matching
    :meth:`OpenAIHandler.generate_text` output.

    Returns:
        (content, tool_calls) where ``tool_calls`` is OpenAI chat.completion message format:
        each item has ``id``, ``type``, ``function`` with ``name`` and JSON-string ``arguments``.
        Fenced blocks that are valid tool calls are removed from ``content``.
    """
    if not text:
        return "", []

    pattern = re.compile(r"```json\s*(.*?)\s*```", re.DOTALL)
    tool_calls: list[dict] = []
    parts: list[str] = []
    last = 0
    occurrence_index = 0

    for m in pattern.finditer(text):
        parts.append(text[last:m.start()])
        inner = m.group(1).strip()
        try:
            obj = json.loads(inner)
        except json.JSONDecodeError:
            parts.append(m.group(0))
            last = m.end()
            continue

        tool_name = None
        arguments = {}
        if isinstance(obj, dict):
            if "tool" in obj:
                tool_name = obj.get("tool")
                arguments = obj.get("arguments", {})
            elif "name" in obj:
                tool_name = obj.get("name")
                arguments = obj.get("arguments", {})

        if tool_name and isinstance(tool_name, str):
            args_str = arguments if isinstance(arguments, str) else json.dumps(arguments)
            raw_id = obj.get("id") if isinstance(obj, dict) else None
            call_id = _coerce_explicit_id(raw_id)
            if call_id is None:
                call_id = _make_tool_call_id(tool_name, arguments, occurrence_index)
            tool_calls.append({
                "id": call_id,
                "type": "function",
                "function": {
                    "name": tool_name,
                    "arguments": args_str,
                },
            })
            occurrence_index += 1
            last = m.end()
            continue

        parts.append(m.group(0))
        last = m.end()

    parts.append(text[last:])
    merged = "".join(parts).strip()

    if tool_calls:
        content_out = merged if merged else None
    else:
        content_out = merged

    return content_out, tool_calls


def extract_tools_from_prompts(prompts: list[str], remove_tool_prompt: bool = True) -> tuple[list[dict] | None, list[str]]:
    """Extract tools JSON wrapped in <tools> tags from prompts and return the parsed JSON and prompts without the JSON."""
    new_prompts = []
    tools_json = None
    for prompt in prompts:
        if "<tools>" in prompt and "</tools>" in prompt:
            start_index = prompt.find("<tools>")
            end_index = prompt.find("</tools>") + len("</tools>")
            tools_str = prompt[start_index + len("<tools>"):prompt.find("</tools>")].strip()
            try:
                extracted = json.loads(tools_str)
                tools_json = []
                for tool in extracted:
                    if "parameters" in tool:
                        tools_json.append({"type": "function", "function": {
                            "name": tool["name"],
                            "description": tool.get("description", ""),
                            "parameters": tool["parameters"],
                            **({"strict": tool["strict"]} if "strict" in tool else {}),
                        }})
                    else:
                        tools_json.append({"type": "function", "function": {
                            "name": tool["name"],
                            "description": tool.get("description", ""),
                            "parameters": {"type": "object", "properties": {}}
                        }})
            except json.JSONDecodeError as e:
                print("Failed to decode tools from prompt:", e)
            if remove_tool_prompt:
                new_prompt = prompt[:start_index] + prompt[end_index:]
                if new_prompt.strip():
                    new_prompts.append(new_prompt.strip())
            else:
                new_prompts.append(prompt)
        else:
            if prompt.strip():
                new_prompts.append(prompt)
    return tools_json, new_prompts

def convert_history_openai(history: list, prompts: list, vision_support : bool = False, native_tool_calling: bool = True, keep_reasoning_content: bool = True, supported_files: list | None = None, video_support: bool = False, video_mode: str = "native", audio_support: bool = False):
    """Converts Newelle history into OpenAI format

    Args:
        history (list): Newelle history 
        prompts (list): list of prompts 
        vision_support (bool): True if vision support
        keep_reasoning_content (bool): If to extract and keep reasoning_content variable
        supported_files (list): Filename patterns accepted as file inputs
        video_support (bool): Whether to encode video attachments
        video_mode (str): "native" for video_url, "frames" for image sampling

    Returns:
       history in openai format 
    """
    result = []
    if len(prompts) > 0:
        result.append({"role": "system", "content": "\n".join(prompts)})
    
    for msg_idx, message in enumerate(history):
        if message.get("User") == "User":
            message = {**message, "Message": prepare_audio_message(message.get("Message", ""), audio_support)}
        audio_path, audio_caption = extract_audio(message.get("Message", ""))
        if audio_path and audio_support and message.get("User") == "User":
            with open(audio_path, "rb") as recording:
                data = base64.b64encode(recording.read()).decode("ascii")
            content = [{"type": "input_audio", "input_audio": {"data": data, "format": "wav"}}]
            if audio_caption.strip():
                content.insert(0, {"type": "text", "text": audio_caption})
            result.append({"role": "user", "content": content})
            continue
        if message.get("User") == "User":
            message = {**message, "Message": prepare_file_message(message["Message"])}
        if message["User"] == "Console":
            parsed = parse_tool_console_message(message["Message"]) if native_tool_calling else None
            if parsed is not None:
                tool_name, tool_id, tool_content = parsed
                result.append({
                    "role": "tool",
                    "name": tool_name,
                    "tool_call_id": tool_id,
                    "content": tool_content,
                })
            else:
                result.append({
                    "role": "user",
                    "content": "Console: " + message["Message"],
                })
        else:
            if native_tool_calling and message["User"] == "Assistant":
                console_msgs = [(i, m) for i, m in enumerate(history[msg_idx + 1:], msg_idx + 1) if m["User"] == "Console"]
                parsed_calls = parse_assistant_native_tool_calls(
                    message["Message"], console_msgs, arguments_as_json_string=True
                )
                if parsed_calls is not None:
                    text_part, tool_calls, _ = parsed_calls
                    ast_msg: dict = {"role": "assistant", "content": text_part or ""}
                    ast_msg["tool_calls"] = tool_calls
                    if "Reasoning" in message and message["Reasoning"] is not None and keep_reasoning_content:
                        ast_msg["reasoning_content"] = message["Reasoning"]
                        print(ast_msg)
                    result.append(ast_msg)
                    continue

            if message["User"] == "User" and (supported_files or video_support):
                content = []
                text = message["Message"]
                cursor = 0
                context_ranges = get_user_message_context_ranges(text)
                # Match all fenced blocks so attachment-like text inside an
                # ordinary code block remains untouched.
                for block in re.finditer(r"```(\w*)[^\S\n]*\n(.*?)\n```", text, re.DOTALL):
                    if any(start <= block.start() < end for start, end in context_ranges):
                        continue
                    lang, body = block.group(1).lower(), block.group(2)
                    enabled = (lang == "image" and vision_support) or (lang == "video" and video_support) or (lang == "file" and supported_files)
                    if not enabled:
                        continue
                    attachments = []
                    for path in body.splitlines():
                        path = path.strip()
                        if not path or path.startswith("#"):
                            continue
                        if lang == "image":
                            attachments.append({"type": "image_url", "image_url": {"url": get_image_base64(path)}})
                        elif lang == "video":
                            if video_mode == "frames":
                                attachments.extend(video_frame_content(path))
                            else:
                                url = path if path.startswith(("https://", "http://")) else get_file_base64(path)
                                attachments.append({"type": "video_url", "video_url": {"url": url}})
                        elif any(fnmatch.fnmatch(path.lower(), pattern.lower()) for pattern in supported_files):
                            attachments.append({"type": "file", "file": {"filename": os.path.basename(path), "file_data": get_file_base64(path)}})
                        else:
                            attachments.append({"type": "text", "text": f"```file\n{path}\n```"})
                    if not attachments:
                        continue
                    if block.start() > cursor:
                        content.append({"type": "text", "text": text[cursor:block.start()]})
                    content.extend(attachments)
                    cursor = block.end()
                if content:
                    if cursor < len(text):
                        content.append({"type": "text", "text": text[cursor:]})
                    result.append({"role": "user", "content": content})
                    continue

            image, text = extract_image(message["Message"])
            if vision_support and image is not None and message["User"] == "User":
                image = get_image_base64(image)
                result.append({
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": text
                        },
                        {
                            "type": "image_url",
                            "image_url": {"url": image}
                        }
                    ],
                })
            else:
                m = {
                    "role": "user" if message["User"] == "User" else "assistant",
                    "content": message["Message"]
                }
                if "Reasoning" in message and message["Reasoning"] and keep_reasoning_content:
                    m["reasoning_content"] = message["Reasoning"]

                result.append(m)
    return aggregate_messages(result, "openai")

def aggregate_messages(messages: list, format="newelle"):
    """Aggregate multiple consecutive messages from the same role into a single message.

    Args:
        messages (list): List of messages to aggregate.
        format (str): Message format ("newelle" or "openai").

    Returns:
        list: Aggregated messages.
    """
    if not messages:
        return []

    # Format configuration
    formats = {
        "newelle": {"role": "User", "content": "Message"},
        "openai": {"role": "role", "content": "content"}
    }
    blacklist_roles = ["Console", "tool"]

    if format not in formats:
        return messages

    role_key = formats[format]["role"]
    content_key = formats[format]["content"]

    aggregated_messages = []
    current_message = None

    for message in messages:
        if current_message is None:
            current_message = message.copy()
            continue

        if current_message[role_key] in blacklist_roles or message[role_key] in blacklist_roles:
            aggregated_messages.append(current_message)
            current_message = message.copy()
            continue

        structured_openai_message = (
            format == "openai"
            and (
                current_message.get("tool_calls")
                or message.get("tool_calls")
                or current_message.get("function_call")
                or message.get("function_call")
            )
        )

        if (
            current_message[role_key] == message[role_key]
            and not structured_openai_message
        ):
            content1 = current_message[content_key]
            content2 = message[content_key]

            if isinstance(content1, list) or isinstance(content2, list):
                c1 = content1 if isinstance(content1, list) else [{"type": "text", "text": str(content1)}]
                c2 = content2 if isinstance(content2, list) else [{"type": "text", "text": str(content2)}]
                current_message[content_key] = c1 + c2
            else:
                current_message[content_key] = str(content1) + "\n" + str(content2)
        else:
            aggregated_messages.append(current_message)
            current_message = message.copy()

    if current_message:
        aggregated_messages.append(current_message)

    return aggregated_messages


VOID_TOOL_RESULT_PLACEHOLDER = "Tool executed successfully"


def _tool_call_dict_id(tc: object) -> str:
    if isinstance(tc, dict):
        tid = tc.get("id")
    else:
        tid = getattr(tc, "id", None)
    return tid if isinstance(tid, str) else ""


def _tool_call_dict_name(tc: object) -> str:
    fn = tc.get("function") if isinstance(tc, dict) else getattr(tc, "function", None)
    if fn is None:
        return ""
    if isinstance(fn, dict):
        return str(fn.get("name", "") or "")
    return str(getattr(fn, "name", "") or "")


def _tool_call_dict_arguments(tc: object):
    fn = tc.get("function") if isinstance(tc, dict) else getattr(tc, "function", None)
    if fn is None:
        return {}
    if isinstance(fn, dict):
        return fn.get("arguments", {})
    return getattr(fn, "arguments", {})


def _ensure_tool_call_id(tc: object, occurrence_index: int) -> str:
    """Return the tool call's id, deriving and writing back a deterministic
    fallback when it is missing or empty.

    Mutates ``tc`` in place when it is a dict so the assistant message we hand
    off to the API has a usable id matching the synthesized ``role: tool`` row.
    """
    existing = _coerce_explicit_id(_tool_call_dict_id(tc))
    if existing is not None:
        return existing
    new_id = _make_tool_call_id(
        _tool_call_dict_name(tc), _tool_call_dict_arguments(tc), occurrence_index
    )
    if isinstance(tc, dict):
        tc["id"] = new_id
    return new_id


def _orphan_tool_message_as_user(message: dict) -> dict:
    """Preserve an unpaired tool result without sending an invalid tool role."""
    name = str(message.get("name", "") or "").strip()
    call_id = str(message.get("tool_call_id", "") or "").strip()
    details = ", ".join(
        detail
        for detail in (
            f"tool: {name}" if name else "",
            f"ID: {call_id}" if call_id else "",
        )
        if detail
    )
    header = "Console tool result"
    if details:
        header += f" ({details})"

    content = message.get("content", "")
    if not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False, default=str)
    return {"role": "user", "content": f"{header}:\n{content}"}


def _sanitize_tool_message_sequence(messages: list) -> list:
    """Downgrade tool rows that do not answer the active assistant call set."""
    out = []
    pending_ids: list[str] | None = None

    for message in messages:
        role = message.get("role") if isinstance(message, dict) else None
        tool_calls = message.get("tool_calls") if isinstance(message, dict) else None

        if role == "assistant" and tool_calls:
            pending_ids = [
                _ensure_tool_call_id(tool_call, index)
                for index, tool_call in enumerate(tool_calls)
            ]
            out.append(message)
            continue

        if role == "tool":
            call_id = message.get("tool_call_id")
            call_id = call_id if isinstance(call_id, str) else str(call_id or "")
            if pending_ids is not None and call_id in pending_ids:
                pending_ids.remove(call_id)
                out.append(message)
            else:
                out.append(_orphan_tool_message_as_user(message))
            continue

        pending_ids = None
        out.append(message)

    return out


def balance_native_tool_call_responses(messages: list) -> list:
    """Return a valid assistant/tool sequence for OpenAI-compatible APIs.

    Display-only tools may omit console output (no ``[Tool: …]`` row in history). Several
    APIs then reject the turn (e.g. mismatched function call / response counts). Missing
    replies use ``VOID_TOOL_RESULT_PLACEHOLDER`` in the tool message ``content`` field.

    Assistant ``tool_calls`` lacking an id are backfilled with a deterministic
    ``call_<hash>`` so the synthesized tool reply can reference a stable id.

    Tool context can be stored between parallel tool results in Newelle history.
    Matching results are moved next to their assistant call, as required by the
    Chat Completions protocol. Results whose assistant call was removed by context
    trimming are retained as user-visible console context instead of an invalid
    orphan ``role: tool`` message.
    """
    if not messages:
        return messages
    out: list = []
    i = 0
    n = len(messages)
    while i < n:
        msg = messages[i]
        tcs = msg.get("tool_calls") if isinstance(msg, dict) else None
        if isinstance(msg, dict) and msg.get("role") == "assistant" and tcs:
            out.append(msg)
            expected = [
                (_ensure_tool_call_id(tc, idx), _tool_call_dict_name(tc))
                for idx, tc in enumerate(tcs)
            ]
            # A tool can add user context before a parallel sibling finishes.
            # Search the remainder of this assistant turn, but never steal a
            # result from a later assistant message.
            j = i + 1
            while j < n:
                following = messages[j]
                if (
                    isinstance(following, dict)
                    and following.get("role") == "assistant"
                ):
                    break
                j += 1
            following_tools = [
                (index, messages[index])
                for index in range(i + 1, j)
                if (
                    isinstance(messages[index], dict)
                    and messages[index].get("role") == "tool"
                )
            ]
            matched = [False] * len(following_tools)
            for eid, ename in expected:
                found: int | None = None
                for fi, (_message_index, fm) in enumerate(following_tools):
                    if matched[fi]:
                        continue
                    rid = fm.get("tool_call_id")
                    rid_s = rid if isinstance(rid, str) else ("" if rid is None else str(rid))
                    if rid_s == eid:
                        found = fi
                        break
                if found is not None:
                    matched[found] = True
                    out.append(following_tools[found][1])
                else:
                    row = {"role": "tool", "tool_call_id": eid, "content": VOID_TOOL_RESULT_PLACEHOLDER}
                    if ename:
                        row["name"] = ename
                    out.append(row)
            matched_indices = {
                message_index
                for is_matched, (message_index, _message) in zip(
                    matched, following_tools
                )
                if is_matched
            }
            out.extend(
                messages[index]
                for index in range(i + 1, j)
                if index not in matched_indices
            )
            i = j
        else:
            out.append(msg)
            i += 1
    return _sanitize_tool_message_sequence(out)


def embed_image(text: str, image: str):
    """
    Inverse helper of extract_image.
    Combines text and image URL into a single Newelle message string.
    
    Adjust this function so that the resulting string, when passed to
    extract_image, returns the original (image, text) pair.
    """
    # For this example, we simply prepend the image marker.
    if image:
        # You might want to choose a format that matches your original extraction logic.
        return f"[image:{image}]\n{text}" if text else f"[image:{image}]"
    return text

def convert_history_newelle(openai_history: list, vision_support: bool = False):
    """
    Converts OpenAI history back into Newelle format.
    
    Args:
        openai_history (list): List of messages in OpenAI format.
        vision_support (bool): True if vision support is enabled.
    
    Returns:
        tuple: A tuple (newelle_history, prompts) where newelle_history is a list
               of dictionaries with keys "User" and "Message", and prompts is a list of prompt strings.
    """
    newelle_history = []
    prompts = []
    
    # If the first message is a system message, extract prompts from it.
    if openai_history and openai_history[0].get("role") == "system":
        prompts = openai_history[0].get("content", "").split("\n")
        openai_history = openai_history[1:]
    
    for msg_index, message in enumerate(openai_history):
        role = message.get("role")
        content = message.get("content")
        tool_calls = message.get("tool_calls")
        
        if role == "tool":
            tool_name = message.get("name", "unknown")
            tool_id = _coerce_explicit_id(message.get("tool_call_id"))
            if tool_id is None:
                tool_id = _make_tool_call_id(
                    tool_name,
                    content if isinstance(content, str) else "",
                    msg_index,
                )
            newelle_history.append({
                "User": "Console",
                "Message": f"[Tool: {tool_name}, ID: {tool_id}]\n{content or ''}"
            })
        elif role == "assistant" and tool_calls:
            parts = []
            if content:
                parts.append(content)
            for tc_index, tc in enumerate(tool_calls):
                fn = tc.get("function", {})
                tool_data = {
                    "name": fn.get("name", ""),
                    "arguments": fn.get("arguments", {}),
                }
                if isinstance(tool_data["arguments"], str):
                    try:
                        tool_data["arguments"] = json.loads(tool_data["arguments"])
                    except (json.JSONDecodeError, ValueError):
                        pass
                tc_id = _coerce_explicit_id(tc.get("id"))
                if tc_id is None:
                    tc_id = _make_tool_call_id(
                        tool_data["name"], tool_data["arguments"], tc_index
                    )
                tool_data["id"] = tc_id
                parts.append(f"```json\n{json.dumps(tool_data)}\n```")
            newelle_history.append({
                "User": "Assistant",
                "Message": "\n".join(parts)
            })
        elif vision_support and isinstance(content, list):
            text = None
            image = None
            for part in content:
                if part.get("type") == "text":
                    text = part.get("text")
                elif part.get("type") == "image_url":
                    image = part.get("image_url", {}).get("url")
            combined_message = embed_image(text, image)
            newelle_history.append({
                "User": "User",
                "Message": combined_message
            })
        elif isinstance(content, str) and content.startswith("Console: "):
            newelle_history.append({
                "User": "Console",
                "Message": content[len("Console: "):]
            })
        elif role == "user":
            newelle_history.append({
                "User": "User",
                "Message": content
            })
        elif role == "assistant":
            newelle_history.append({
                "User": "Assistant",
                "Message": content
            })
        else:
            newelle_history.append({
                "User": role,
                "Message": content
            })
                
    return newelle_history, prompts

def get_streaming_extra_setting():
            """Return extra setting for handler to stream messages

            Returns:
               extra setting for handler to stream messages 
            """
            return {
                "key": "streaming",
                "title": _("Message Streaming"),
                "description": _("Gradually stream message output"),
                "type": "toggle",
                "default": True
            }

def override_prompts(override_setting, PROMPTS):
    """Override prompts

    Args:
        override_setting (): the prompts edited by the user  
        PROMPTS (): the prompts constant

    Returns:
        
    """
    prompt_list = {}
    for prompt in PROMPTS:
        if prompt in override_setting:
            prompt_list[prompt] = override_setting[prompt]
        else:
            prompt_list[prompt] = PROMPTS[prompt]
    return prompt_list


class PerformanceMonitor:
    def __init__(self) -> None:
        self.times = []
        self.names = []

    def add(self, name):
        self.times.append(time.time())
        self.names.append(name)

    def print_differences(self):
        for i in range(len(self.times) - 1):
            print(self.names[i], self.times[i + 1] - self.times[i])
