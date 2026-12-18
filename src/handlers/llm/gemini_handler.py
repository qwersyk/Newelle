import json 
import threading
import base64
import re
from typing import Callable, Any
import os 
import uuid 
import time 

from .llm import LLMHandler, LLMResponse, cached_client
from ...utility.media import extract_image, extract_video, extract_file, extract_audio
from ...utility.pip import find_module
from ...utility.system import open_website
from ...utility import extract_tools_from_prompts, VOID_TOOL_RESULT_PLACEHOLDER
from ...handlers import ExtraSettings, ErrorSeverity
from ...tools import CALL_TOOL


def balance_gemini_native_tool_responses(contents: list) -> list:
    """Insert placeholder ``function_response`` parts for model ``function_call`` parts with no user reply.

    Uses ``VOID_TOOL_RESULT_PLACEHOLDER`` so the model sees a non-empty acknowledgment for display-only tools.
    """
    if not contents:
        return contents
    from google.genai import types

    result = list(contents)
    i = 0
    while i < len(result):
        c = result[i]
        if getattr(c, "role", None) != "model":
            i += 1
            continue
        parts = list(getattr(c, "parts", None) or [])
        calls = []
        for p in parts:
            fc = getattr(p, "function_call", None)
            if fc is not None:
                n = getattr(fc, "name", None)
                if n:
                    calls.append((str(n), getattr(fc, "id", None)))
        if not calls:
            i += 1
            continue
        if i + 1 < len(result) and getattr(result[i + 1], "role", None) == "user":
            # Parallel tools can emit context messages between their results.
            # Collect the responses in the call order before the extra context.
            end = i + 1
            uparts = []
            while end < len(result) and getattr(result[end], "role", None) == "user":
                uparts.extend(getattr(result[end], "parts", None) or [])
                end += 1
            matched = [False] * len(uparts)
            responses = []
            for fname, call_id in calls:
                found = None
                for pi, p in enumerate(uparts):
                    if matched[pi]:
                        continue
                    fr = getattr(p, "function_response", None)
                    if fr is not None and (
                        getattr(fr, "id", None) == call_id if call_id else fr.name == fname
                    ):
                        found = pi
                        break
                if found is not None:
                    matched[found] = True
                    responses.append(uparts[found])
                else:
                    responses.append(
                        types.Part.from_function_response(
                            name=fname, id=call_id, response={"result": VOID_TOOL_RESULT_PLACEHOLDER}
                        )
                    )
            result[i + 1:end] = [types.Content(
                role="user",
                parts=responses + [part for index, part in enumerate(uparts) if not matched[index]],
            )]
        else:
            filler = [
                types.Part.from_function_response(name=name, id=call_id, response={"result": VOID_TOOL_RESULT_PLACEHOLDER})
                for name, call_id in calls
            ]
            result.insert(i + 1, types.Content(role="user", parts=filler))
            i += 1
        i += 1
    return result


class GeminiHandler(LLMHandler):
    supports_native_tool_calling = True
    key = "gemini"
    
    """
    Official Google Gemini APIs, they support history and system prompts
    """

    default_models = [("Gemini 2.0 Flash","gemini-2.0-flash"), ("Gemini 2.5 Flash", "gemini-2.5-flash")]
    
    def __init__(self, settings, path):
        super().__init__(settings, path)
        self.cache = {}
        if self.get_setting("models", False) is None or len(self.get_setting("models", False)) == 0:
            self.models = self.default_models 
            self.fix_models_format()
            threading.Thread(target=self.get_models).start()
        else:
            self.models = json.loads(self.get_setting("models", False))
            self.fix_models_format()

    def get_models_list(self):
        return self.models

    def stream_enabled(self) -> bool:
        return True
    
    def fix_models_format(self):
        m = tuple()
        for model in self.models:
            m += ((model[0], model[1]),)
        self.models = m

    def get_supported_files(self) -> list[str]:
        return ["*"]

    @staticmethod
    def _get_genai_client(api):
        from google import genai
        return cached_client(("genai", api), lambda: genai.Client(api_key=api))

    def get_models(self, manual=False):
        if self.is_installed():
            try:
                api = self.get_setting("apikey", False)
                if api is None:
                    return
                client = self._get_genai_client(api)
                
                models = client.models.list()
                result = tuple()
                for model in models:
                    if "embedding" in model.display_name.lower() or "legacy" in model.display_name.lower():
                        continue
                    result += ((model.display_name, model.name,),)
                self.models = result
                self.set_setting("models", json.dumps(result))
                self.settings_update()
            except Exception as e:
                if manual:
                    self.throw("Error getting " + self.key + " models: " + str(e), ErrorSeverity.WARNING)
                print("Error getting " + self.key + " models: " + str(e))
    
    @staticmethod
    def get_extra_requirements() -> list:
        return ["google-genai"]

    def supports_audio(self) -> bool:
        return True

    def supports_vision(self) -> bool:
        return True
    
    def supports_video_vision(self) -> bool:
        return True

    def is_installed(self) -> bool:
        try:
            from google import genai
            return True
        except Exception as e:
            return False

    def get_extra_settings(self) -> list:
        r = [
            ExtraSettings.EntrySetting("apikey", _("API Key (required)"), _("API key got from ai.google.dev"), "", password=True), 
            ExtraSettings.ComboSetting(
                "model",
                _("Model"),
                _("AI Model to use"),
                self.models,
                self.models[0][1],
                refresh=lambda button: threading.Thread(
                    target=self.get_models, daemon=True
                ).start(),
            ),
            ExtraSettings.ToggleSetting("system_prompt", _("Enable System Prompt"), _("Some models don't support system prompt (or developers instructions), disable it if you get errors about it"), True, update_settings=True),
        ]

        if not (self.get_setting("system_prompt", False) is None or self.get_setting("system_prompt", False)):
            r+= [ExtraSettings.ToggleSetting("force_system_prompt", _("Inject system prompt"), _("Even if the model doesn't support system prompts, put the prompts on top of the user message"), True)]
        r += [
            ExtraSettings.NestedSetting("think", _("Thinking Settings"), _("Settings about thinking models"), [
                ExtraSettings.ToggleSetting("thinking", _("Enable Thinking"), _("Show thinking, disable it if your model does not support it"), True),
                ExtraSettings.ToggleSetting("enable_thinking_budget", _("Enable Thinking Budget"), _("If to enable thinking budget"), False),
                ExtraSettings.ScaleSetting("thinking_budget", _("Thinking Budget"), _("How much time to spend thinking"), 8000, 0, 24576, 0),
            ])
        ]
        r += [
            ExtraSettings.ToggleSetting("img_output", _("Image Output"), _("Enable image output, only supported by gemini-2.0-flash-exp"), False), 
            ExtraSettings.ToggleSetting(
                "streaming",
                _("Message Streaming"),
                _("Gradually stream message output"),
                True
            ),
            ExtraSettings.ToggleSetting(
                "safety",
                _("Enable safety settings"),
                _("Enable google safety settings to avoid generating harmful content"),
                True
            ),
            ExtraSettings.ToggleSetting(
                "native_tool_calling",
                _("Native Tool Calling"),
                _("Enable native tool calling (Will use Gemini's tool calling API instead of Newelle's text-based format. Disable only if you have issues with tool calling)"),
                True
            ),
            ExtraSettings.ButtonSetting(
                "privacy",
                _("Privacy Policy"),
                _("Open privacy policy website"),
                lambda button: open_website("https://ai.google.dev/gemini-api/terms"), None, "internet-symbolic"
            ),
            ExtraSettings.ToggleSetting("advanced_params", _("Advanced Parameters"), _("Enable advanced parameters"), False, update_settings=True),
        ]
        if self.get_setting("advanced_params", False):
            r += [
                ExtraSettings.ScaleSetting("temperature", _("Temperature"), _("Creativity allowed in the responses"), 1, 0, 2, 2),
                ExtraSettings.ScaleSetting("top_p", _("Top P"), _("Probability of the top tokens to keep"), 1, 0, 1, 2),
                ExtraSettings.ScaleSetting("max_tokens", _("Max Tokens"), _("Maximum number of tokens to generate"), 8192, 0, 65536, 0),
            ]
        return r

    @staticmethod
    def _sanitize_schema(schema: dict) -> dict:
        """Recursively sanitize a JSON Schema dict to satisfy Gemini's strict validator.

        - ``array`` types must have an ``items`` field → default to ``{"type": "string"}``
        - Strip keys that Gemini does not support: ``$schema``, ``additionalProperties``,
          ``default``, ``$defs``, ``$ref``, ``examples``.
        - Convert ``const`` to ``enum``.
        - Convert list-based ``type`` (e.g. ``["string", "null"]``) to single type and ``nullable``.
        - Strip ``anyOf`` / ``oneOf`` / ``allOf`` on objects that define ``properties``, as
          Gemini rejects sibling conditional schemas alongside properties.
        - Handle union types (e.g. ``anyOf`` / ``oneOf`` / ``allOf`` without properties) by
          filtering empty schemas and converting to supported Gemini structures.
        - Enforce Gemini's strict rules on ``required``: only allowed on ``object`` types, and
          every property in ``required`` must exist in ``properties``.
        """
        if not isinstance(schema, dict):
            return schema

        UNSUPPORTED_KEYS = {"$schema", "additionalProperties", "default", "$defs", "$ref", "examples"}
        result = {k: v for k, v in schema.items() if k not in UNSUPPORTED_KEYS}

        # Convert 'const' to 'enum' (OpenAPI 3.0 / Gemini compatible)
        if "const" in result:
            const_val = result.pop("const")
            if "enum" not in result:
                result["enum"] = [const_val]

        # Handle list-based types, e.g. ["string", "null"]
        if isinstance(result.get("type"), list):
            types_list = [t for t in result["type"] if t != "null"]
            if "null" in result["type"]:
                result["nullable"] = True
            if types_list:
                result["type"] = types_list[0]
            else:
                result.pop("type", None)

        # Fix array missing items
        if result.get("type") == "array" and "items" not in result:
            result["items"] = {"type": "string"}

        # Recurse into items
        if "items" in result:
            result["items"] = GeminiHandler._sanitize_schema(result["items"])

        # Recurse into properties
        has_properties = False
        if "properties" in result and isinstance(result["properties"], dict):
            sanitized_props = {}
            for k, v in result["properties"].items():
                if isinstance(v, dict):
                    sanitized_props[k] = GeminiHandler._sanitize_schema(v)
                else:
                    sanitized_props[k] = v
            result["properties"] = sanitized_props
            has_properties = True
            result["type"] = "object"

        # If the object has properties, strip anyOf / oneOf / allOf constraint lists
        # (e.g. anyOf containing alternative required sets), which Gemini does not support alongside properties.
        if has_properties:
            for key in ("anyOf", "oneOf", "allOf"):
                result.pop(key, None)
        else:
            # Recurse into anyOf / oneOf / allOf for union types
            union_schemas = []
            for key in ("anyOf", "oneOf", "allOf"):
                if key in result:
                    raw_val = result.pop(key)
                    if isinstance(raw_val, list):
                        for s in raw_val:
                            if isinstance(s, dict):
                                clean_s = GeminiHandler._sanitize_schema(s)
                                if clean_s and (clean_s.get("type") or clean_s.get("properties") or clean_s.get("anyOf")):
                                    union_schemas.append(clean_s)
            if union_schemas:
                non_null = [s for s in union_schemas if s.get("type") != "null"]
                if len(non_null) < len(union_schemas):
                    result["nullable"] = True
                if len(non_null) == 1:
                    result.update(non_null[0])
                elif non_null:
                    result["anyOf"] = non_null
                elif union_schemas:
                    result["anyOf"] = union_schemas

        # Enforce Gemini required rules:
        # 1. required is only allowed for OBJECT type
        # 2. Every item in required must be defined in properties
        if "required" in result:
            if result.get("type") == "object" and isinstance(result.get("properties"), dict):
                result["required"] = [
                    prop for prop in result["required"]
                    if isinstance(prop, str) and prop in result["properties"]
                ]
                if not result["required"]:
                    result.pop("required", None)
            else:
                result.pop("required", None)

        return result

    def _openai_tools_to_gemini(self, tools_list: list) -> object:
        """Convert OpenAI-format tools list to a Gemini Tool object."""
        from google.genai import types
        declarations = []
        for tool in tools_list:
            fn = tool.get("function", {})
            params = fn.get("parameters", {})
            if fn.get("name") == CALL_TOOL and fn.get("strict") is False:
                # The generic arguments object must accept arbitrary keys.
                declarations.append(types.FunctionDeclaration(
                    name=CALL_TOOL, description=fn["description"], parameters_json_schema=params
                ))
                continue
            sanitized = self._sanitize_schema(params) if params else None
            if sanitized and sanitized.get("type") == "object" and not sanitized.get("properties"):
                sanitized = None
            decl = types.FunctionDeclaration(
                name=fn.get("name", ""),
                description=fn.get("description", ""),
                parameters=sanitized if sanitized else None,
            )
            declarations.append(decl)
        return types.Tool(function_declarations=declarations)

    def _requires_thought_signature(self) -> bool:
        """Return True if the configured model enforces thought_signature validation on function calls."""
        model_name = str(self.get_setting("model") or "").lower()
        return "gemini-3" in model_name or "gemini-2.5" in model_name or bool(self.get_setting("thinking"))

    def __convert_history(self, history: list, native_tool_calling: bool = False):
        from google.genai import types
        result = []
        requires_sig = self._requires_thought_signature()

        for message in history:
            if message["User"] == "Console":
                last_turn = result[-1] if result else None
                previous = next((turn for turn in reversed(result) if turn.role == "model"), None)
                can_attach_response = previous is not None and any(
                    getattr(p, "function_call", None) is not None for p in previous.parts
                )

                if native_tool_calling and can_attach_response:
                    # Try to parse [Tool: <name>, ID: <id>]\n<result>
                    match = re.match(r"^\[Tool:\s*(.*?),\s*ID:\s*(.*?)\]\n(.*)", message["Message"], re.DOTALL)
                    if match:
                        tool_name = match.group(1).strip()
                        tool_result = match.group(3)
                        # Older Gemini calls have no provider ID. In that case
                        # Newelle's Console ID is only for local history.
                        call_id = match.group(2).strip()
                        if not any(
                            getattr(getattr(part, "function_call", None), "id", None) == call_id
                            for part in (previous.parts if previous else [])
                        ):
                            call_id = None
                        fr_part = types.Part.from_function_response(
                            name=tool_name,
                            id=call_id,
                            response={"result": tool_result}
                        )
                        if last_turn is not None and getattr(last_turn, "role", None) == "user":
                            last_turn.parts.append(fr_part)
                        else:
                            result.append(
                                types.Content(
                                    role="user",
                                    parts=[fr_part]
                                )
                            )
                        continue

                # Fallback: plain console message
                result.append(
                    types.Content(
                        role="user",
                        parts=[
                            types.Part.from_text(text="Console: " + message["Message"])
                        ]
                    )
                )

            elif message["User"] == "Assistant" and native_tool_calling and "```json" in message["Message"]:
                # Convert assistant tool call blocks into function_call parts
                json_blocks = list(re.finditer(r'```json\s*(.*?)\s*```', message["Message"], re.DOTALL))
                parts = []
                has_invalid_missing_sig = False
                first_sig_bytes = None

                if json_blocks:
                    text_before = message["Message"][:message["Message"].find("```json")].strip()
                    if text_before:
                        parts.append(types.Part.from_text(text=text_before))

                    parsed_blocks = []
                    for block in json_blocks:
                        try:
                            tool_data = json.loads(block.group(1).strip())
                            tool_name = tool_data.get("name", tool_data.get("tool", ""))
                            tool_args = tool_data.get("arguments", {})
                            sig_data = tool_data.get("thought_signature")
                            sig_bytes = None
                            if sig_data is not None:
                                if isinstance(sig_data, (bytes, bytearray)):
                                    sig_bytes = bytes(sig_data)
                                elif isinstance(sig_data, str) and sig_data.strip():
                                    try:
                                        sig_bytes = base64.b64decode(sig_data.strip())
                                    except Exception:
                                        sig_bytes = sig_data.encode("utf-8")
                            if sig_bytes and first_sig_bytes is None:
                                first_sig_bytes = sig_bytes
                            parsed_blocks.append((tool_name, tool_args, sig_bytes, tool_data.get("id")))
                        except Exception:
                            pass

                    # For models requiring thought_signature, if no block has a signature,
                    # sending function_call parts will cause 400 INVALID_ARGUMENT.
                    # In that case, fall back to plain text for this turn.
                    if requires_sig and not first_sig_bytes:
                        has_invalid_missing_sig = True

                    if not has_invalid_missing_sig:
                        for tool_name, tool_args, sig_bytes, call_id in parsed_blocks:
                            effective_sig = sig_bytes or first_sig_bytes
                            fc_part = types.Part(
                                function_call=types.FunctionCall(
                                    name=tool_name,
                                    id=call_id,
                                    args=tool_args if isinstance(tool_args, dict) else {},
                                ),
                                thought_signature=effective_sig,
                            )
                            parts.append(fc_part)

                if parts and not has_invalid_missing_sig:
                    result.append(types.Content(role="model", parts=parts))
                    continue

                # Fall through to normal assistant message if parsing failed or missing required signature
                img, text = self.get_gemini_image(message["Message"])
                result.append(
                    types.Content(
                        role="model",
                        parts=[types.Part.from_text(text=text)] if img is None else [types.Part.from_text(text=text), types.Part.from_uri(file_uri=img.uri, mime_type=img.mime_type)]
                    )
                )

            else: 
                img, text = self.get_gemini_image(message["Message"]) 
                result.append(
                    types.Content(
                        role="user" if message["User"] == "User" else "model",
                        parts=[types.Part.from_text(text=text)] if img is None else [types.Part.from_text(text=text), types.Part.from_uri(file_uri=img.uri, mime_type=img.mime_type)]
                    )
                )
        return result

    def add_image_to_history(self, history: list, image: object) -> list:
        history.append({
            "role": "user",
            "parts": [image]
        })
        return history
    
    def get_gemini_image(self, message: str) -> tuple[object, str]:
        client = self._get_genai_client(self.get_setting("apikey"))
        img = None
        image, text = extract_audio(message)
        if image is None:
            image, text = extract_image(message)
        if image is None:
            image, text = extract_video(message)
            if image is None:
                image, text = extract_file(message)
        if image is not None:
            if image.startswith("data:image/jpeg;base64,"):
                image = image[len("data:image/jpeg;base64,"):]
                raw_data = base64.b64decode(image)
                with open("/tmp/image.jpg", "wb") as f:
                    f.write(raw_data)
                image_path = "/tmp/image.jpg"
            else:
                image_path = image
            if image in self.cache:
                img = self.cache[image]
            else:
                img = client.files.upload(file=image_path)
                
                self.cache[image] = img
        else:
            text = message
        self.wait_for_video(img, client)
        return img, text
   
    def wait_for_video(self, video_file, client):
        if video_file is None:
            return
        while video_file.state == "PROCESSING":
            time.sleep(2)
            video_file = client.files.get(name=video_file.name)

        if video_file.state == "FAILED":
          raise ValueError(video_file.state)
    
    @staticmethod
    def save_binary_file(file_name, data):
        f = open(file_name, "wb")
        f.write(data)
        f.close()
   
    def generate_file_name(self, extension):
        image_dir = os.path.join(self.path, "images")
        if not os.path.exists(image_dir):
            os.makedirs(image_dir)
        return os.path.join(image_dir, str(uuid.uuid4()) + extension)

    def generate_text(self, prompt: str, history: list[dict[str, str]] = [], system_prompt: list[str] = []) -> str:
        return self.generate_text_stream(prompt, history, system_prompt) 
    
    def generate_text_stream(self, prompt: str, history: list[dict[str, str]] = [], system_prompt: list[str] = [], on_update: Callable[[str], Any] = lambda _: None , extra_args: list = []) -> str:
        from google.genai.types import HarmCategory, HarmBlockThreshold, GenerateContentConfig, Part 
        from google.genai import types

        # --- Native tool calling ---
        native_tool_calling = self.get_setting("native_tool_calling", False, True)
        gemini_tools = None
        if native_tool_calling:
            tools_list, system_prompt = extract_tools_from_prompts(system_prompt)
            if tools_list:
                gemini_tools = self._openai_tools_to_gemini(tools_list)

        if self.get_setting("safety"):
            safety = None
        else:
            safety = [
                types.SafetySetting(category=types.HarmCategory.HARM_CATEGORY_HARASSMENT, threshold=HarmBlockThreshold.BLOCK_NONE),
                types.SafetySetting(category=types.HarmCategory.HARM_CATEGORY_HATE_SPEECH, threshold=HarmBlockThreshold.BLOCK_NONE),
                types.SafetySetting(category=types.HarmCategory.HARM_CATEGORY_CIVIC_INTEGRITY, threshold=HarmBlockThreshold.BLOCK_NONE),
                types.SafetySetting(category=types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT, threshold=HarmBlockThreshold.BLOCK_NONE),
                types.SafetySetting(category=types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT, threshold=HarmBlockThreshold.BLOCK_NONE),
            ] 
        client = self._get_genai_client(self.get_setting("apikey"))
        instructions = "\n".join(system_prompt)
        append_instructions = None
        if not self.get_setting("system_prompt"): 
            instructions = None
            if self.get_setting("force_system_prompt"):
                append_instructions = "\n".join([p.replace("```", "\\\\\\```") for p in system_prompt])
        if not self.get_setting("advanced_params"):
            generate_content_config = GenerateContentConfig( system_instruction=instructions, 
                                                            safety_settings=safety, response_modalities=["text"] + ["image"] if self.get_setting("img_output") else ["text"])
        else:
            generate_content_config = GenerateContentConfig(system_instruction=instructions if not self.get_setting("img_output") else None, safety_settings=safety, response_modalities=["text"] + ["image"] if self.get_setting("img_output") else ["text"],
                top_p=self.get_setting("top-p"),
                temperature=self.get_setting("temperature"),
                frequency_penalty=self.get_setting("frequency-penalty"),
                max_output_tokens=int(self.get_setting("max_tokens")),
            )
        if self.get_setting("thinking"):
            generate_content_config.thinking_config = types.ThinkingConfig(
                  include_thoughts=True
                )
        if self.get_setting("enable_thinking_budget"):
            generate_content_config.thinking_config = types.ThinkingConfig(
                thinking_budget=int(self.get_setting("thinking_budget")),
                include_thoughts=self.get_setting("thinking")
            )

        # Attach tools to config if available
        if gemini_tools is not None:
            generate_content_config.tools = [gemini_tools]

        role = "Console" if native_tool_calling and prompt.startswith("[Tool:") else "User"
        history.append({"User": role, "Message": prompt})
        if append_instructions is not None:
            history.insert(0,{"User": "User", "Message": append_instructions})
        converted_history = self.__convert_history(history, native_tool_calling=native_tool_calling)
        if native_tool_calling:
            converted_history = balance_gemini_native_tool_responses(converted_history)
        try: 
            response = client.models.generate_content_stream(
                contents=converted_history,
                config=generate_content_config,
                model=self.get_setting("model"),
            )
            full_message = ""
            thoughts = ""
            thinking = False
            # Collect function calls from all chunks
            pending_function_calls = []
            current_thought_signature = None
            usage = {}

            for chunk in response:
                metadata = getattr(chunk, "usage_metadata", None)
                # Streaming usage is cumulative, so retain the latest reported counts.
                for source, target in {
                    "prompt_token_count": "input_tokens",
                    "candidates_token_count": "output_tokens",
                    "total_token_count": "total_tokens",
                    "cached_content_token_count": "cache_read_tokens",
                    "thoughts_token_count": "reasoning_tokens",
                    "tool_use_prompt_token_count": "tool_input_tokens",
                }.items():
                    value = getattr(metadata, source, None)
                    if value is not None:
                        usage[target] = value
                if not chunk.candidates or not chunk.candidates[0].content or not chunk.candidates[0].content.parts:
                    continue
                for part in chunk.candidates[0].content.parts:
                    part_sig = getattr(part, "thought_signature", None)
                    if part_sig is not None:
                        current_thought_signature = part_sig
                    if part.inline_data:
                        args = (full_message.strip(), ) + tuple(extra_args)
                        on_update(*args)
                        file_name = self.generate_file_name(".png") 
                        self.save_binary_file(
                            file_name, part.inline_data.data
                        )
                        full_message += "\n```image\n" + file_name + "\n```\n"
                    elif native_tool_calling and part.function_call is not None:
                        fc = part.function_call
                        fc_sig = getattr(part, "thought_signature", None) or current_thought_signature
                        pending_function_calls.append({
                            "call": fc,
                            "thought_signature": fc_sig,
                        })
                    elif not part.text:
                        continue
                    elif part.thought:
                        thoughts += part.text
                        if not thinking:
                            full_message += "<think> " + thoughts
                        thinking = True
                        full_message += part.text
                        args = (full_message.strip(), ) + tuple(extra_args)
                        on_update(*args)
                    else:
                        if thinking:
                            thinking = False 
                            full_message += "</think>\n"
                        full_message += part.text
                        args = (full_message.strip(), ) + tuple(extra_args)
                        on_update(*args)

            # After streaming, serialize any function calls as JSON code blocks
            if pending_function_calls:
                if thinking:
                    full_message += "</think>\n"
                for item in pending_function_calls:
                    fc = item["call"]
                    sig = item.get("thought_signature") or current_thought_signature
                    tool_call_dict = {
                        "tool": fc.name,
                        "arguments": dict(fc.args) if fc.args else {},
                    }
                    # Some Gemini models omit IDs. Repeated calls to the
                    # same wrapper still need distinct IDs in local history.
                    tool_call_dict["id"] = getattr(fc, "id", None) or f"call_{uuid.uuid4().hex}"
                    if sig is not None:
                        if isinstance(sig, (bytes, bytearray, memoryview)):
                            tool_call_dict["thought_signature"] = base64.b64encode(bytes(sig)).decode("ascii")
                        elif isinstance(sig, str):
                            tool_call_dict["thought_signature"] = sig
                    full_message += "\n```json\n" + json.dumps(tool_call_dict) + "\n```\n"

            # Gemini reports generated thoughts separately from candidate output.
            if "output_tokens" in usage and "reasoning_tokens" in usage:
                usage["output_tokens"] += usage["reasoning_tokens"]
            return LLMResponse(full_message.strip(), usage=usage or None)
        except Exception as e:
            raise Exception("Message blocked: " + str(e))
