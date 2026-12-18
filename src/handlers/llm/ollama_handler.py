import threading 
import json 
import requests 
import os
from subprocess import Popen 
from typing import Any, Callable
import time
import uuid
from gettext import gettext as _
from gi.repository import GLib


from ..handler import ErrorSeverity

from .llm import LLMHandler, cached_client
from ...utility import get_streaming_extra_setting, extract_tools_from_prompts, convert_history_openai, balance_native_tool_call_responses, parse_assistant_native_tool_calls, parse_tool_console_message
from ...utility.system import can_escape_sandbox, get_spawn_command
from ...utility.media import extract_image
from ...handlers import ExtraSettings
from ...utility.download_manager import current_download_task

class OllamaHandler(LLMHandler):
    supports_native_tool_calling = True
    key = "ollama"
    default_models = (("qwen3.5:9b", "qwen3.5:9b"), )
    model_library = []
    # Url where to get the available models info
    library_url = "https://raw.githubusercontent.com/FrancescoCaracciolo/llm-library-scraper/refs/heads/main/ollama/available_models.json"
    # List of models to be included in the library by default
    pinned_models = ["qwen3.5:4b", "qwen3.5:9b", "gemma4:e2b", "gemma4:e4b"]

    def get_cache_path(self):
        cache_dir = self.path
        return os.path.join(cache_dir, "ollama_models.json")

    def __init__(self, settings, path):
        super().__init__(settings, path)
        models = self.get_setting("models", False)
        self.downloading = {}
        if self.get_setting("model-library", False) is not None:
            self.model_library = self.get_setting("model-library", False)
        if models is None or len(models) == 0:
            self.models = self.default_models
            lr = self.get_setting("last_request", False)
            if lr is None or time.time() - lr > 3600:
                self.set_setting("last_request", time.time())
                threading.Thread(target=self.get_models, args=()).start()
        else:
            self.models = json.loads(models)
        if self.get_setting("models-info", False) is not None:
            self.set_setting("model-info", None)
        
        cache_path = self.get_cache_path()
        if os.path.exists(cache_path):
            try:
                with open(cache_path, "r") as f:
                    self.models_info = json.load(f)
            except Exception as e:
                print(f"Error loading cached models info: {e}")
                self.models_info = {}
                threading.Thread(target=self.get_models_infomation, args=()).start()
        else:
            self.models_info = {}
            threading.Thread(target=self.get_models_infomation, args=()).start()

    def get_models_list(self):
        return self.models

    def _models_info_cache_is_fresh(self, max_age=24 * 3600) -> bool:
        try:
            return time.time() - os.path.getmtime(self.get_cache_path()) < max_age
        except OSError:
            return False

    def get_models_infomation(self):
        """Get information about models on ollama.com"""
        if self.is_installed(): 
            try:
                info = requests.get(self.library_url, timeout=30).json()
                cache_path = self.get_cache_path()
                with open(cache_path, "w") as f:
                    json.dump(info, f)
                self.models_info = info
                self.add_library_information()
                self.settings_update()
                print("Got models information")
            except Exception as e:
                print("Error getting ollama get_models_infomation" + str(e))
   
    def get_info_for_library(self, model):
        """Get information about a model in the library
        
        Args:
            model (): name of the model 
        
        Returns:
           dict - information to be added to the library 
        """
        if ":" in model:
            name = model.split(":")[0]
            tag = model.split(":")[1]
            if name in self.models_info:
                title = " ".join([name, tag])
                if self.models_info[name]["description"] is None:
                    description = ""
                else:
                    description = str(self.models_info[name]["description"])
                    description += "\nSize: " + "".join([t[1] for t in self.models_info[name]["tags"] if t[0] == tag])
                return {"key": model, "title": title, "description": description}
        return {"key": model, "title": model, "description": "User added model"}
        
    def get_display_tags(self, key):
        parts = key.split(":")
        family = parts[0]
        
        extra_tags = []
        if family in self.models_info:
            raw_info = self.models_info[family]
            if "tags" in raw_info:
                for t in raw_info["tags"]:
                    if len(parts) > 1 and t[0] == parts[1]:
                         if len(t) > 1:
                             extra_tags.append(t[1])
            
            if "categories" in raw_info:
                extra_tags.extend(raw_info["categories"])
            if "languages" in raw_info:
                 langs = raw_info["languages"]
                 if len(langs) > 3:
                     extra_tags.append(f"{len(langs)} languages")
                 else:
                     extra_tags.extend(langs)
        return extra_tags

    def fetch_models(self):
        from ...ui.model_library import LibraryModel
        from ...utility.model_icons import get_model_icon
        models = []
        unique_keys = set()
        
        pinned = self.pinned_models
        models_info = self.models_info
        model_library = self.model_library
        
        # Helper to create model object
        def create_model_obj(key, info_source=None, pinned=False):
            if key in unique_keys: return None
            
            # Default info
            title = key
            desc = ""
            
            if info_source:
                title = info_source.get("title", key)
                desc = info_source.get("description", "")
            else:
                 # Fallback to handler lookup
                 info = self.get_info_for_library(key)
                 title = info.get("title", key)
                 desc = info.get("description", "")
                 
            tags = self.get_display_tags(key)
            is_installed = self.model_installed(key)
            icon_name, icon_color = get_model_icon(key, tags)
            
            return LibraryModel(
                id=key,
                name=title,
                description=desc,
                tags=tags,
                is_installed=is_installed,
                is_pinned=pinned,
                icon_name=icon_name,
                icon_color=icon_color,
                can_offload=True,
            )

        # 1. Pinned Models
        for key in pinned:
            m = create_model_obj(key, pinned=True)
            if m:
                models.append(m)
                unique_keys.add(key)
                
        # 2. User Library (Custom models)
        for model in model_library:
            key = model["key"]
            m = create_model_obj(key, info_source=model)
            if m:
                models.append(m)
                unique_keys.add(key)

        # 3. All models from library JSON
        for family, info in models_info.items():
            tags = info.get("tags", [])
            for tag_data in tags:
                if len(tag_data) >= 1:
                    tag_name = tag_data[0]
                    if "q" in tag_name or "fp" in tag_name or "bf" in tag_name:
                        continue
                    full_key = f"{family}:{tag_name}"
                    
                    # We need to construct title/desc logic similar to handler if we want consistency,
                    # or rely on create_model_obj doing it via handler.
                    m = create_model_obj(full_key)
                    if m:
                        models.append(m)
                        unique_keys.add(full_key)
                        
        return models

    def add_library_information(self):
        """Get information about models added by the user or in the library"""
        if len(self.models_info) == 0:
            return
        new_library = []
        for model in self.pinned_models:
            new_library.append(self.get_info_for_library(model))
        for model in self.model_library:
            if model["key"] not in self.pinned_models:
                new_library.append(self.get_info_for_library(model["key"]))
        self.model_library = new_library
        self.set_setting("model-library", self.model_library)

    def get_models(self, manual = False):
        """Get the list of installed models in ollama"""
        if not self.is_installed():
            return
        if manual or not self._models_info_cache_is_fresh():
            threading.Thread(target=self.get_models_infomation, args=()).start()
        client = self.create_client()
        self.auto_serve(client)
        try:
            models = client.list()["models"]
        except Exception as e:
            if manual:
                self.throw("Can't get Ollama models: " + str(e), ErrorSeverity.WARNING)
            return
        res = tuple()
        for model in models:
            res += ((model.model, model.model), )
            if not self.model_in_library(model.model):
                self.model_library += [{"key": model.model, "title": model.model, "description": "User added model"}]
        self.models = res
        self.set_setting("models", json.dumps(self.models))
        self.set_setting("model-library", self.model_library)
        self.settings_update()

    def auto_serve(self, client):
        """Automatically runs ollama serve on the user system if it's not running and the setting is toggles

        Args:
            client (): ollama client 
        """
        if self.get_setting("serve") and can_escape_sandbox():
            try:
                client.ps()
            except Exception as e:
                Popen(get_spawn_command() + ["ollama", "serve"])
                time.sleep(1)

    def model_in_library(self, model) -> bool:
        for m in self.model_library:
            if m["key"] == model:
                return True
        return False

    @staticmethod
    def get_extra_requirements() -> list:
        return ["ollama"]

    def get_client_headers(self) -> dict[str, str]:
        """Headers passed to the Ollama Python client."""
        api_key = self.get_setting("api", False, "")
        if api_key is None or api_key.strip() == "":
            return {}
        return {"Authorization": "Bearer " + api_key.strip()}

    def create_client(self):
        from ollama import Client
        headers = self.get_client_headers()
        host = self.get_setting("endpoint")
        if len(headers) > 0:
            factory = lambda: Client(host=host, headers=headers)
        else:
            factory = lambda: Client(host=host)
        return cached_client(("ollama", host, tuple(sorted(headers.items()))), factory)

    def supports_vision(self) -> bool:
        return True

    def _uses_thinking_effort(self) -> bool:
        model = self.get_setting("model", False)
        if not model:
            model = self.models[0][1] if self.models else ""
        family = model.lower().rsplit("/", 1)[-1].split(":", 1)[0]
        return family == "gpt-oss" or family.startswith("gpt-oss-")

    def get_thinking_modes(self) -> list[tuple[str, str]] | None:
        modes = [("none", _("None"))]
        if self._uses_thinking_effort():
            return modes + [("low", _("Low")), ("medium", _("Medium")), ("high", _("High"))]
        return modes + [("enabled", _("Enabled"))]

    def get_thinking_mode(self) -> str:
        if not self.get_setting("thinking", False, True):
            return "none"
        if self._uses_thinking_effort():
            effort = self.get_setting("thinking_effort", False, "medium")
            return effort if effort in {"low", "medium", "high"} else "medium"
        return "enabled"

    def set_thinking_mode(self, value: str):
        if value not in {mode[0] for mode in self.get_thinking_modes() or ()}:
            return
        self.set_setting("thinking", value != "none")
        if self._uses_thinking_effort() and value != "none":
            self.set_setting("thinking_effort", value)

    def get_thinking_params(self) -> dict:
        mode = self.get_thinking_mode()
        if mode == "none":
            return {"think": False}
        return {"think": mode if self._uses_thinking_effort() else True}

    def get_thinking_settings(self) -> list:
        settings = [ExtraSettings.ToggleSetting(
            "thinking", _("Enable Thinking"),
            _("Allow thinking in the model, only some models are supported"),
            True, website="https://ollama.com/search?c=thinking", update_settings=True,
        )]
        if self._uses_thinking_effort() and self.get_setting("thinking", False, True):
            settings.append(ExtraSettings.ComboSetting(
                "thinking_effort",
                _("Reasoning Effort"),
                _("How much reasoning effort to allocate"),
                tuple((label, value) for value, label in self.get_thinking_modes() if value != "none"),
                "medium",
            ))
        return settings

    def get_extra_settings(self) -> list:
        default = self.models[0][1] if len(self.models) > 0 else ""
        settings = []
        if self.is_installed():
            settings.append(
                ExtraSettings.ButtonSetting(
                    "open_library",
                    _("Open model library"),
                    _("Open the model library to download or remove models"),
                    self.open_library,
                    label=_("Open Library")
                )
            )
        settings += [
            ExtraSettings.EntrySetting("api", _("API Key"), _("Ollama API key"), "", password=True),
            ExtraSettings.EntrySetting("endpoint", _("API Endpoint"), _("API base url, change this to use interference APIs"), "http://localhost:11434"),
            ExtraSettings.ToggleSetting("serve", _("Automatically Serve"), _("Automatically run ollama serve in background when needed if it's not running. You can kill it with killall ollama"), False),
            ExtraSettings.ToggleSetting("native_tool_calling", _("Native Tool Calling"), _("Enable native tool calling (Will use API's tool calling formatting instead of Newelle's. Disable only if you have issues with tool calling or the model you are using does not support it natively)"), True),
            ExtraSettings.ToggleSetting("custom_model", _("Custom Model"), _("Use a custom model"), False, update_settings=True),
        ]
        if not self.get_setting("custom_model", False):
            settings.append(
                ExtraSettings.ComboSetting(
                    "model",
                    _("Ollama Model"),
                    _("Name of the Ollama Model"),
                    self.models,
                    default,
                    update_settings=True,
                    refresh= lambda x: threading.Thread(
                        target=self.get_models, kwargs={"manual": True}, daemon=True
                    ).start(),
                )
            )
        else:
            settings.append(
                ExtraSettings.EntrySetting("model", _("Ollama Model"), _("Name of the Ollama Model"), default, update_settings=True)
            )
        settings += self.get_thinking_settings()
        settings.append(get_streaming_extra_setting())
        settings.append(ExtraSettings.ButtonSetting("update", _("Update Ollama"), _("Update Ollama"), lambda _x: self.install_in_background(_("Update Ollama")), _("Update Ollama")))
        return settings

    def get_duplication_settings(self) -> list[dict] | None:
        if self.key != "ollama":
            return None
        return [
            ExtraSettings.EntrySetting(
                "endpoint",
                _("API Endpoint"),
                _("API base URL for the Ollama instance"),
                self.get_setting("endpoint"),
            )
        ]

    def open_library(self, button):
        from ...ui.model_library import ModelLibraryWindow
        root = button.get_root()
        win = ModelLibraryWindow(self, root)
        win.present()
    
    def pull_model(self, model: str):
        """Check if a model given by the user is downloadable, then add it to the library

        Args:
            model: name of the model 
        """
        client = self.create_client()
        self.auto_serve(client)
        model = self.get_setting("extra_model_name")
        task = current_download_task()
        self.downloading[model] = 0.0
        try:
            stream = client.pull(model, stream=True)
            for chunk in stream:
                if chunk.completed is None:
                    continue
                self.downloading[model] = (
                    chunk.completed / chunk.total if chunk.total else 0.0
                )
                if task is not None:
                    task.update(
                        phase=_("Downloading {name}").format(name=model),
                        fraction=(
                            chunk.completed / chunk.total if chunk.total else None
                        ),
                        transferred_bytes=chunk.completed,
                        total_bytes=chunk.total if chunk.total else None,
                    )
        except Exception as e:
            print(e)
            raise
        finally:
            self.downloading.pop(model, None)
        self.get_models()
        if not self.model_in_library(model):
            self.model_library = [{"key": model, "title": model, "description": "User added model"}] + self.model_library
        self.add_library_information()
        self.set_setting("model_library", self.model_library)
        self.set_setting("extra_model_name", "")
        self.settings_update()
        return

    def model_installed(self, model: str) -> bool:
        """Check if a model is installed by the user

        Args:
            model: name of the model 

        Returns:
            True if the model is installed 
        """
        for mod in self.models:
            if model == mod[0]:
                return True 
        return False

    def load_model(self, model):
        if not self.is_installed():
            return
        client = self.create_client()
        self.auto_serve(client)
        start_time = time.time()
        client.generate(self.get_setting("model"), "test", options={"num_predict": 1})
        return True

    def get_model_library(self) -> list:
        """Create extra settings to download models from the mode library

        Returns:
           extra settings 
        """
        res = []
        for model in self.model_library:
            s = ExtraSettings.DownloadSetting(model["key"], model["title"], model["description"], self.model_installed(model["key"]), self.install_model, self.get_percentage) 
            if not self.model_installed(model["key"]) and model["key"] not in self.pinned_models:
                s["refresh"] = lambda x,m=model['key']: self.remove_model_from_library(m)
                s["refresh_icon"] = "minus-symbolic"
            res.append(s)
        return res

    def remove_model_from_library(self, model: str):
        """Remove a model from the library"""
        self.model_library = [x for x in self.model_library if x["key"] != model]
        self.set_setting("model_library", self.model_library)
        self.settings_update()

    def install_model(self, model: str):
        """Pulls/Deletes the model

        Args:
            model: model name 
        """
        client = self.create_client()
        self.auto_serve(client)
        
        if self.model_installed(model):
            client.delete(model)
            self.get_models()
            return
        try:
            stream = client.pull(model, stream=True)
            task = current_download_task()
            for chunk in stream:
                if chunk.completed is None:
                    continue
                self.downloading[model] = (
                    chunk.completed / chunk.total if chunk.total else 0.0
                )
                if task is not None:
                    task.update(
                        phase=_("Downloading {name}").format(name=model),
                        fraction=chunk.completed / chunk.total if chunk.total else None,
                        transferred_bytes=chunk.completed,
                        total_bytes=chunk.total if chunk.total else None,
                    )
        except Exception:
            self.settings_update()
            raise
        self.get_models()    
        return
    
    def get_percentage(self, model: str):
        """Get the percentage of a currently downloading model

        Args:
            model: name of the model 

        Returns:
           percentage as float 
        """
        if model in self.downloading:
            return self.downloading[model]
        return 0
    

    def convert_history(self, history: list, prompts: list | None = None) -> list:
        """Convert history into ollama format"""
        if prompts is None:
            prompts = self.prompts
        result = []
        result.append({"role": "system", "content": "\n".join(prompts)})
        native_tool_calling = self.get_setting("native_tool_calling", False, True)

        for i, message in enumerate(history):
            if message["User"] == "Console":
                parsed = parse_tool_console_message(message["Message"]) if native_tool_calling else None
                if parsed is not None:
                    tool_name, tool_id, tool_content = parsed
                    result.append({
                        "role": "tool",
                        "name": tool_name,
                        "tool_name": tool_name,
                        "tool_call_id": tool_id,
                        "content": tool_content,
                    })
                else:
                    result.append({
                        "role": "user",
                        "content": "Console: " + message["Message"]
                    })
            else:
                if native_tool_calling and message["User"] == "Assistant":
                    console_msgs = [(j, history[j]) for j in range(i + 1, len(history)) if history[j]["User"] == "Console"]
                    parsed_calls = parse_assistant_native_tool_calls(
                        message["Message"], console_msgs, arguments_as_json_string=False
                    )
                    if parsed_calls is not None:
                        text_part, tool_calls, _ = parsed_calls
                        ast_msg: dict = {"role": "assistant", "content": text_part or ""}
                        ast_msg["tool_calls"] = tool_calls
                        result.append(ast_msg)
                        continue

                image, text = extract_image(message["Message"])

                msg = {
                    "role": message["User"].lower() if message["User"] in {"Assistant", "User"} else "system",
                    "content": text
                }
                if message["User"] == "User" and image is not None:
                    if image.startswith("data:image/png;base64,"):
                        image = image[len("data:image/png;base64,"):]
                    elif image.startswith("data:image/jpeg;base64,"):
                        image = image[len("data:image/jpeg;base64,"):]
                    msg["images"] = [image]
                result.append(msg)
        return result
    
    def generate_text(self, prompt: str, history: list[dict[str, str]] = [], system_prompt: list[str] = []) -> str:
        native_tool_calling = self.get_setting("native_tool_calling", False, True)
        if native_tool_calling:
            tools_list, system_prompt = extract_tools_from_prompts(system_prompt)
        else:
            tools_list = None
            
        if prompt.startswith("[Tool"):
            user = "Console"
        else:
            user = "User"
        history.append({"User": user, "Message": prompt})
        messages = self.convert_history(history, system_prompt)
        if native_tool_calling:
            messages = balance_native_tool_call_responses(messages)
        client = self.create_client()

        self.auto_serve(client)
        try:
            kwargs = {
                "model": self.get_setting("model"),
                "messages": messages,
            }
            if tools_list:
                kwargs["tools"] = tools_list
            kwargs.update(self.get_thinking_params())
            response = client.chat(**kwargs)
            content = response["message"].get("content") or ""
            reasoning = response["message"].get("thinking")
            if reasoning:
                content = "<think>" + reasoning + "</think>" + content
            if "tool_calls" in response["message"] and response["message"]["tool_calls"]:
                 for tool in response["message"]["tool_calls"]:
                        tool_name = tool.function.name 
                        arguments = tool.function.arguments
                        call = "```json\n" + json.dumps({"tool": tool_name, "arguments": arguments, "id": uuid.uuid4().hex}) + "\n```\n"
                        content += call
            return content.strip()
        except Exception as e:
            raise e
    
    def generate_text_stream(self, prompt: str, history: list[dict[str, str]] = [], system_prompt: list[str] = [], on_update: Callable[[str], Any] = lambda _: None, extra_args: list = []) -> str:
        native_tool_calling = self.get_setting("native_tool_calling", False, True)
        if native_tool_calling:
            tools_list, system_prompt = extract_tools_from_prompts(system_prompt)
        else:
            tools_list = None
            
        if prompt.startswith("[Tool"):
            user = "Console"
        else:
            user = "User"
        history.append({"User": user, "Message": prompt})
        messages = self.convert_history(history, system_prompt)
        if native_tool_calling:
            messages = balance_native_tool_call_responses(messages)
        client = self.create_client()
        
        self.auto_serve(client)
        try:
            kwargs = {
                "model": self.get_setting("model"),
                "messages": messages,
                "stream": True,
            }
            kwargs.update(self.get_thinking_params())
            if tools_list:
                kwargs["tools"] = tools_list
            response = client.chat(**kwargs)
            full_message = ""
            prev_message = ""
            thinking = False
            for chunk in response:
                if chunk["message"].get("thinking"):
                    if not thinking:
                        full_message += "<think>"
                        thinking = True
                    full_message += chunk["message"]["thinking"]
                if chunk["message"].get("content"):
                    if thinking is True:
                        thinking = False
                        full_message += "</think>"
                    full_message += chunk["message"]["content"]
                if chunk["message"].get("tool_calls"):
                    if thinking:
                        thinking = False
                        full_message += "</think>"
                    for tool in chunk["message"]["tool_calls"]:
                        tool_name = tool.function.name 
                        arguments = tool.function.arguments
                        call = "```json\n" + json.dumps({"tool": tool_name, "arguments": arguments, "id": uuid.uuid4().hex}) + "\n```\n"
                        full_message += call
                visible_message = full_message.strip()
                if visible_message != prev_message:
                    on_update(visible_message, *extra_args)
                    prev_message = visible_message
            if thinking:
                full_message += "</think>"
            full_message = full_message.strip()
            if full_message != prev_message:
                on_update(full_message, *extra_args)
            return full_message
        except Exception as e:
            raise e
