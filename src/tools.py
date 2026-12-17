from typing import Any, Callable, Dict, List, Optional
import copy
import gettext
import hashlib
import inspect
import re
import threading
import json
from gi.repository import GLib

from .utility.message_chunk import normalize_tool_arguments
from .utility.util import parse_tool_console_message

_ = gettext.gettext
TOOL_SEARCH = "tool_search"
CALL_TOOL = "call_tool"
# Names owned by Newelle's tool discovery meta-tools, whatever a server exposes.
RESERVED_TOOL_NAMES = frozenset((TOOL_SEARCH, CALL_TOOL))
# Longest tool name accepted by the LLM providers Newelle supports.
MAX_QUALIFIED_TOOL_NAME = 64


class InteractionOption:
    def __init__(self, title:str, callback) -> None:
        self.title = title 
        self.callback = callback 

class ToolResult:
    """
    Result returned by a tool execution.
    
    Attributes:
        output (Any): The textual/data output to be returned to the LLM (and displayed in Console).
        widget (Any): Optional GTK Widget to be displayed in the chat UI.
        requires_interaction (bool): Flag indicating if this tool requires user interaction.
        context_messages (list[str]): Additional messages to add to the model context.
    """
    output: Any = None
    widget: Any = None
    is_cancelled: bool = False
    requires_interaction: bool = False
    interaction_options : list
    display_text : str | None 
    context_messages: list[str]
    output_semaphore : threading.Semaphore

    def __init__(
        self,
        output=None,
        widget=None,
        requires_interaction=False,
        interaction_options: list=[],
        display_text: str | None = None,
        context_messages: list[str] | None = None,
        stop_generation: bool = False,
        cancel_callback: Callable[[], None] | None = None,
    ) -> None:
        self.output = output 
        self.widget = widget
        self.display_text = display_text
        self.context_messages = list(context_messages or [])
        # Tools such as ``send_message_to_main`` finish the current agent turn
        # instead of asking the model for another tool-follow-up response.
        self.stop_generation = bool(stop_generation)
        self.cancel_callback = cancel_callback
        self.is_cancelled = False
        self.requires_interaction = requires_interaction
        self.output_semaphore = threading.Semaphore()
        self.output_semaphore.acquire()
        self.interaction_options = interaction_options

    def get_output(self):
        self.output_semaphore.acquire()
        self.output_semaphore.release()
        return self.output

    def cancel(self):
        self.is_cancelled = True
        if self.cancel_callback is not None:
            try:
                self.cancel_callback()
            finally:
                self.cancel_callback = None
        self.set_output(None)

    def set_cancel_callback(self, callback: Callable[[], None] | None):
        self.cancel_callback = callback

    def set_widget(self, widget):
        self.widget = widget
    
    def set_output(self, output):
        self.output = output
        try:
            self.output_semaphore.release()
        except ValueError:
            # Semaphore already released
            pass
    
    def set_display_text(self, text:str|None):
        self.display_text = text

    def set_context_messages(self, messages: list[str]):
        self.context_messages = list(messages)

    def get_context_messages(self) -> list[str]:
        return list(self.context_messages)

    def set_intreaction_options(self, interaction_options : list = []):
        self.interaction_options = interaction_options


class Command:
    """Represents a slash command that can be executed from the chat input."""
    
    def __init__(
        self,
        name: str,
        description: str,
        func: Callable,
        icon_name: str = None,
        schema: Dict[str, Any] = None,
        restore_func: Callable = None,
    ):
        self.name = name
        self.description = description
        self.func = func
        self.icon_name = icon_name or "applications-utilities-symbolic"
        self.schema = schema or self._generate_schema_from_func(func)
        self.command = name.lower()
        self.restore_func = restore_func

    def _generate_schema_from_func(self, func: Callable) -> Dict[str, Any]:
        sig = inspect.signature(func)
        params = {}
        required = []
        for name, param in sig.parameters.items():
            if name == "self" or name == "msg_uuid" or name == "tool_uuid" or name == "chat_id":
                continue
            param_type = "string"
            if param.annotation == int:
                param_type = "integer"
            elif param.annotation == bool:
                param_type = "boolean"
            elif param.annotation == float:
                param_type = "number"
            elif param.annotation == list:
                param_type = "array"
            elif param.annotation == dict:
                param_type = "object"
            
            params[name] = {"type": param_type}
            if param.default == inspect.Parameter.empty:
                required.append(name)
        
        return {
            "type": "object",
            "properties": params,
            "required": required
        }

    def execute(self, **kwargs):
        sig = inspect.signature(self.func)
        for param in ['msg_uuid', 'tool_uuid', 'chat_id']:
            if param not in sig.parameters and 'kwargs' not in str(sig.parameters):
                kwargs.pop(param, None)
        return self.func(**kwargs)

    def restore(self, **kwargs):
        func_to_call = self.restore_func if self.restore_func is not None else self.func
        sig = inspect.signature(func_to_call)
        for param in ['msg_uuid', 'tool_uuid', 'chat_id']:
            if param not in sig.parameters and 'kwargs' not in str(sig.parameters):
                kwargs.pop(param, None)
        return func_to_call(**kwargs)

class Tool:
    def __init__(self, name: str, description: str, func: Callable, schema: Dict[str, Any] | Callable[[], Dict[str, Any]] = None, run_on_main_thread: bool = False, title: str = None, prompt_editable: bool = True, restore_func: Callable = None, default_on: bool = True, tools_group: str = None, icon_name: str = None, default_lazy_load: bool = False, namespace: str | None = None):
        self.name = name
        self.description = description
        self.func = func
        self._schema = schema if schema is not None else self._generate_schema_from_func(func)
        self.run_on_main_thread = run_on_main_thread
        self.title = title or name.replace("_", " ").title()
        self.prompt_editable = prompt_editable
        self.restore_func = restore_func
        self.default_on = default_on
        self.tools_group = tools_group
        self.icon_name = icon_name
        self.default_lazy_load = default_lazy_load
        # Namespace of a tool contributed by an external server (e.g. an MCP
        # server). Such tools are guests in the registry: they never replace
        # a native tool and, when their name is already taken, they are
        # registered as "<namespace>__<name>".
        self.namespace = namespace

    @property
    def schema(self) -> Dict[str, Any]:
        """Return the current schema, resolving dynamic schema factories."""
        schema = self._schema() if callable(self._schema) else self._schema
        if not isinstance(schema, dict):
            raise TypeError(f"Schema for tool '{self.name}' must be a dictionary")
        return schema

    @schema.setter
    def schema(self, value):
        self._schema = value

    def restore(self, **kwargs):
        if self.restore_func is not None:
            # Filter out internal parameters if restore_func doesn't accept them
            sig = inspect.signature(self.restore_func)
            for param in ['msg_uuid', 'tool_uuid', 'chat_id']:
                if param not in sig.parameters and 'kwargs' not in str(sig.parameters):
                    kwargs.pop(param, None)
            return self.restore_func(**kwargs)
        t = ToolResult()
        t.set_output(None)
        return t

    def _generate_schema_from_func(self, func: Callable) -> Dict[str, Any]:
        # Basic schema generation (can be improved)
        sig = inspect.signature(func)
        params = {}
        required = []
        for name, param in sig.parameters.items():
            if name == "self" or name in ("msg_uuid", "tool_uuid", "chat_id"):
                # Internal parameters are injected by the framework, never provided by the LLM
                continue
            param_type = "string"
            if param.annotation == int:
                param_type = "integer"
            elif param.annotation == bool:
                param_type = "boolean"
            elif param.annotation == float:
                param_type = "number"
            elif param.annotation == list:
                param_type = "array"
            elif param.annotation == dict:
                param_type = "object"
            
            params[name] = {"type": param_type}
            if param.default == inspect.Parameter.empty:
                required.append(name)
        
        return {
            "type": "object",
            "properties": params,
            "required": required
        }

    def execute(self, **kwargs):
        sig = inspect.signature(self.func)
        # Filter out internal parameters if function doesn't accept them
        for param in ['msg_uuid', 'tool_uuid', 'chat_id']:
            if param not in sig.parameters:
                kwargs.pop(param, None)
        return self.func(**kwargs)

class ToolRegistry:
    def __init__(self):
        self._tools: Dict[str, Tool] = {}

    def register_tool(self, tool: Tool) -> str:
        """Register *tool* and return the name it is registered under.

        Native tools (``namespace is None``) own their name: a later native
        tool replaces an earlier one with the same name. Tools contributed by
        an external server (``namespace`` set, e.g. MCP) are guests instead:
        they never replace another tool. When their name is taken, or is
        reserved for Newelle's own meta-tools, they are registered as
        ``<namespace>__<name>`` so that both stay available. The outcome does
        not depend on the registration order: a native tool registered later
        takes its name back and the guest is renamed.
        """
        name = tool.name
        holder = self._tools.get(name)
        if tool.namespace is None:
            if holder is not None and holder.namespace is not None:
                del self._tools[name]
                self._register_qualified(holder)
            self._tools[name] = tool
            return name
        if holder is None and name not in RESERVED_TOOL_NAMES:
            self._tools[name] = tool
            return name
        return self._register_qualified(tool)

    def _register_qualified(self, tool: Tool) -> str:
        """Store a guest tool under a unique ``<namespace>__<name>``."""
        name = self._qualified_name(tool)
        guest = copy.copy(tool)
        guest.name = name
        self._tools[name] = guest
        print(
            f"Tool '{tool.name}' from '{tool.namespace}' is registered as "
            f"'{name}' because its name is already in use"
        )
        return name

    def _qualified_name(self, tool: Tool) -> str:
        prefix = re.sub(r"[^A-Za-z0-9]+", "_", tool.namespace or "").strip("_")[:24] or "mcp"
        base = f"{prefix}__{tool.name}"
        if len(base) > MAX_QUALIFIED_TOOL_NAME:
            # Shorten the tool name and keep a digest, so long names sharing
            # a prefix stay distinguishable.
            digest = hashlib.sha1(tool.name.encode("utf-8")).hexdigest()[:6]
            room = MAX_QUALIFIED_TOOL_NAME - len(prefix) - len("___") - len(digest)
            base = f"{prefix}__{tool.name[:room]}_{digest}"
        candidate = base
        index = 2
        while candidate in self._tools or candidate in RESERVED_TOOL_NAMES:
            suffix = f"_{index}"
            candidate = base[:MAX_QUALIFIED_TOOL_NAME - len(suffix)] + suffix
            index += 1
        return candidate

    def remove_tool(self, tool_name):
        del self._tools[tool_name]

    def get_tool(self, name: str) -> Optional[Tool]:
        return self._tools.get(name)

    def get_all_tools(self) -> List[Tool]:
        return list(self._tools.values())

    def execute_tool(self, name: str, arguments: Dict[str, Any]) -> Any:
        tool = self.get_tool(name)
        if not tool:
            raise ValueError(f"Tool '{name}' not found")
        return tool.execute(**normalize_tool_arguments(arguments))
    
    def get_tool_schema(self, tool_name: str) -> str:
        """Return the full JSON schema definition for a single tool.

        Args:
            tool_name: Name of the tool to look up.

        Returns:
            JSON string with the tool's name, description and parameters,
            or an error message if the tool is not found.
        """
        tool_obj = self._tools.get(tool_name)
        if not tool_obj:
            return json.dumps({"error": f"Tool '{tool_name}' not found"})
        tool_def = {
            "name": tool_obj.name,
            "description": tool_obj.description,
            "parameters": tool_obj.schema,
        }
        return json.dumps(tool_def, indent=2)

    def is_lazy_tool(
        self,
        tool_name: str,
        tools_settings: dict = None,
        expanded_tools: set = None,
    ) -> bool:
        """Whether a tool should be emitted in compact (parameter-less) form.

        Single source of truth shared by ``get_tools_prompt`` and the redirect
        guard so they never drift. A tool is lazy when its ``default_lazy_load``
        (or a per-tool ``lazy_load`` override) is set, **unless** its schema has
        already been discovered (it is in ``expanded_tools``). Returns ``False``
        for unknown tools.
        """
        tool_obj = self._tools.get(tool_name)
        if tool_obj is None:
            return False
        if expanded_tools and tool_name in expanded_tools:
            return False
        is_lazy = tool_obj.default_lazy_load
        if tools_settings and tool_name in tools_settings and "lazy_load" in tools_settings[tool_name]:
            is_lazy = tools_settings[tool_name]["lazy_load"]
        return is_lazy

    @staticmethod
    def _schema_has_parameters(schema) -> bool:
        """True if a tool's JSON schema declares at least one property."""
        if not isinstance(schema, dict):
            return False
        props = schema.get("properties")
        return isinstance(props, dict) and len(props) > 0

    def maybe_redirect_lazy_tool(
        self,
        tool_name: str,
        tools_settings: dict,
        expanded_tools: set,
    ) -> Optional[ToolResult]:
        """Intercept a direct call to a not-yet-discovered lazy tool.

        Returns a ``ToolResult`` carrying the tool's full schema and an
        instruction to call again, **without** executing the tool, when the call
        would otherwise run with unknown/guessed arguments. This makes lazy
        loading robust when the model skips ``tool_search``.

        Returns ``None`` (proceed normally) when the tool is unknown, is not
        lazy, has already been expanded, has a ``custom_prompt`` override, or
        genuinely has no parameters.
        """
        tool_obj = self._tools.get(tool_name)
        if tool_obj is None:
            return None
        # A custom prompt already gives the model its own definition; don't fight it.
        if tools_settings and tool_name in tools_settings and tools_settings[tool_name].get("custom_prompt"):
            return None
        if not self.is_lazy_tool(tool_name, tools_settings, expanded_tools):
            return None
        if not self._schema_has_parameters(tool_obj.schema):
            return None

        # Mark expanded so every downstream emission treats it as full from now on.
        expanded_tools.add(tool_name)

        message = (
            f"The tool '{tool_name}' was called before its parameter schema was "
            f"retrieved, so the provided arguments could not be trusted. Here is "
            f"its full definition:\n\n{self.get_tool_schema(tool_name)}\n\n"
            f"Read the parameters above and call '{tool_name}' again, this time "
            f"with the correct arguments exactly as specified. Do not guess."
        )
        result = ToolResult()
        result.set_output(message)
        return result

    def get_tools_prompt(self, enabled_tools_dict: dict[str, bool] = None, tools_settings: dict = None, expanded_tools: set = None) -> str:
        """
        Generates the system prompt instructions for using the available tools.

        Tools with lazy loading enabled (per-tool setting or default_lazy_load)
        are emitted in compact form (name + description only, no parameters).
        The LLM should call ``tool_search`` to retrieve the full schema before
        invoking a compact tool.

        Args:
            enabled_tools_dict: Dictionary mapping tool names to boolean enabled state.
                                If None, all registered tools are considered enabled.
            tools_settings: Dictionary containing tool settings (including custom prompts
                            and per-tool lazy_load overrides).
            expanded_tools: Optional set of tool names whose schema has already been
                                fetched via ``tool_search``. These are always emitted with
                                their full parameters for legacy text-mode discovery.
        """
        
        available_tools = []
        for tool_name, tool_obj in self._tools.items():
            is_enabled = tool_obj.default_on
            if enabled_tools_dict is not None:
                is_enabled = enabled_tools_dict.get(tool_name, tool_obj.default_on)
            
            if is_enabled:
                tool_def = None
                if tools_settings and tool_name in tools_settings and tools_settings[tool_name].get("custom_prompt"):
                     try:
                         tool_def = json.loads(tools_settings[tool_name]["custom_prompt"])
                     except:
                         pass

                if not tool_def:
                    is_lazy = self.is_lazy_tool(tool_name, tools_settings, expanded_tools)

                    if is_lazy:
                        tool_def = {
                            "name": tool_obj.name,
                            "description": (
                                f"{tool_obj.description}\n\n"
                                f"(compact tool: parameters hidden — call tool_search(\"{tool_obj.name}\") "
                                f"to retrieve its schema before invoking this tool)"
                            ),
                        }
                    else:
                        tool_def = {
                            "name": tool_obj.name,
                            "description": tool_obj.description,
                            "parameters": tool_obj.schema,
                        }
                available_tools.append(tool_def)
        
        if not available_tools:
            return ""

        tools_json = json.dumps(available_tools, indent=2)
        return f"<tools>\n{tools_json}\n</tools>"

    def expand_tool_in_prompts(self, prompts: list[str], tool_name: str) -> list[str]:
        """Expand a compact (lazy) tool into its full schema inside a ``<tools>`` block.

        Used after the LLM calls ``tool_search`` so that, on the next turn, the
        requested tool carries its real parameters (needed for native tool calling,
        where the compact form would otherwise reach the API parameter-less).
        Prompts without a ``<tools>`` block, or tools that already expose parameters,
        are left untouched.

        Args:
            prompts: The system prompt strings, one of which contains a ``<tools>`` block.
            tool_name: The tool whose compact definition should be expanded.

        Returns:
            A new list of prompts with the tool expanded where applicable.
        """
        tool_obj = self._tools.get(tool_name)
        if tool_obj is None:
            return prompts
        full_def = {
            "name": tool_obj.name,
            "description": tool_obj.description,
            "parameters": tool_obj.schema,
        }
        new_prompts = []
        for prompt in prompts:
            if "<tools>" in prompt and "</tools>" in prompt:
                start = prompt.find("<tools>")
                end = prompt.find("</tools>") + len("</tools>")
                block_str = prompt[start + len("<tools>"):prompt.find("</tools>")].strip()
                try:
                    tools = json.loads(block_str)
                    changed = False
                    for i, tool_def in enumerate(tools):
                        if tool_def.get("name") == tool_name and "parameters" not in tool_def:
                            tools[i] = full_def
                            changed = True
                    if changed:
                        new_block = f"<tools>\n{json.dumps(tools, indent=2)}\n</tools>"
                        prompt = prompt[:start] + new_block + prompt[end:]
                except json.JSONDecodeError:
                    pass
            new_prompts.append(prompt)
        return new_prompts


class NativeToolScope:
    """The enabled tools and stable native declarations for a request."""

    def __init__(self, registry: ToolRegistry, enabled_names, tool_settings: dict):
        self.tools = {
            tool.name: tool for tool in registry.get_all_tools()
            if tool.name in enabled_names and tool.name not in (TOOL_SEARCH, CALL_TOOL)
        }
        self.direct_definitions = {}
        self.deferred = set()
        self._known_schemas = set()
        for name, tool in self.tools.items():
            if registry.is_lazy_tool(name, tool_settings):
                self.deferred.add(name)
                continue
            definition = self._definition(tool)
            override = tool_settings.get(name, {}).get("custom_prompt")
            if override:
                try:
                    custom = json.loads(override)
                    if isinstance(custom, dict):
                        definition = {**definition, **custom, "name": name}
                except (ValueError, TypeError):
                    pass
            self.direct_definitions[name] = definition

    @staticmethod
    def _definition(tool: Tool) -> dict:
        return {"name": tool.name, "description": tool.description, "parameters": tool.schema}

    def set_request_history(self, history):
        """Track schemas in the context sent to the model, including prior fallbacks."""
        self._known_schemas.clear()
        for entry in history:
            if entry.get("User") != "Console":
                continue
            reply = parse_tool_console_message(entry.get("Message", ""))
            if reply is None or reply[0] not in (TOOL_SEARCH, CALL_TOOL):
                continue
            try:
                content = json.loads(reply[2])
            except (ValueError, RecursionError):
                continue
            if not isinstance(content, dict):
                continue
            schema = content if reply[0] == TOOL_SEARCH else content.get("schema")
            if isinstance(schema, dict) and isinstance(schema.get("parameters"), dict):
                target = schema.get("name")
                if isinstance(target, str) and target in self.tools:
                    self._known_schemas.add(target)

    def fallback_schema(self, name: str, arguments: dict) -> dict | None:
        """Get the schema to include when a wrapper call skips discovery."""
        if name != CALL_TOOL or not self.deferred:
            return None
        target = arguments.get("tool_name")
        if isinstance(target, str) and target in self.tools and target not in self._known_schemas:
            return self._definition(self.tools[target])
        return None

    @staticmethod
    def format_output(output, schema: dict | None):
        if schema is None:
            return output
        return json.dumps({"schema": schema, "result": output}, ensure_ascii=False, default=str)

    def get_prompt(self) -> str:
        definitions = [self.direct_definitions[name] for name in sorted(self.direct_definitions)]
        if self.deferred:
            catalog = "\n".join(f"- {name}: {self.tools[name].description}" for name in sorted(self.deferred))
            name_property = {"type": "string", "description": "Exact name of an available tool."}
            definitions.extend([
                {
                    "name": TOOL_SEARCH,
                    "description": "Return the parameter schema for one available tool. Deferred tools:\n" + catalog,
                    "parameters": {"type": "object", "properties": {"tool_name": name_property}, "required": ["tool_name"]},
                },
                {
                    "name": CALL_TOOL,
                    "description": (
                        "Run a deferred tool. First call tool_search with its exact name. Then call "
                        "call_tool with that name and the arguments object described by the returned schema. "
                        "If you skip discovery, the result also includes the schema. "
                        'For example, if weather takes city, use {"tool_name":"weather",'
                        '"arguments":{"city":"Rome"}}. Call tools that already have a native definition directly.'
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "tool_name": name_property,
                            "arguments": {"type": "object", "additionalProperties": True},
                        },
                        "required": ["tool_name", "arguments"],
                        "additionalProperties": False,
                    },
                    "strict": False,
                },
            ])
        if not definitions:
            return ""
        # Keep user-defined descriptions from accidentally closing the catalog block.
        catalog_json = json.dumps(definitions, indent=2).replace("</tools>", r"<\/tools>")
        return f"<tools>\n{catalog_json}\n</tools>"

    def resolve(self, name: str, arguments: dict, *, fallback_schema: dict | None = None) -> tuple[Tool, dict]:
        """Resolve a provider call before dispatch, keeping its wire name separate."""
        if not isinstance(name, str):
            raise ValueError("Tool name must be a string")
        if not isinstance(arguments, dict):
            raise ValueError("Tool arguments must be a JSON object")
        if name in (TOOL_SEARCH, CALL_TOOL):
            if not self.deferred:
                raise ValueError(f"Tool '{name}' is not available")
            allowed_fields = {"tool_name", "arguments"} if name == CALL_TOOL else {"tool_name"}
            if arguments.keys() - allowed_fields:
                raise ValueError(f"Unexpected arguments for '{name}'")
            target = arguments.get("tool_name")
            if not isinstance(target, str) or target not in self.tools:
                raise ValueError("tool_name must be the name of an available tool")
            tool = self.tools[target]
            if name == TOOL_SEARCH:
                definition = self.direct_definitions.get(target) or self._definition(tool)

                def return_schema():
                    result = ToolResult()
                    result.set_output(json.dumps(definition, ensure_ascii=False))
                    return result

                return Tool(TOOL_SEARCH, "", return_schema, title=_("Tool Search")), {}

            payload = arguments.get("arguments")
            if not isinstance(payload, dict):
                raise ValueError("arguments must be a JSON object")
            parameters = fallback_schema["parameters"] if fallback_schema is not None else tool.schema
            self._validate_arguments(parameters, payload)
            return tool, payload

        if name in self.deferred:
            raise ValueError(f"Use tool_search and then call_tool to call '{name}'")
        if name not in self.tools:
            raise ValueError(f"Tool '{name}' is not available")
        return self.tools[name], arguments

    @staticmethod
    def _validate_arguments(schema: dict, arguments: dict):
        from jsonschema.validators import Draft202012Validator, validator_for
        from referencing import Registry

        for field in ("msg_uuid", "tool_uuid", "chat_id"):
            if field in arguments:
                raise ValueError(f"arguments.{field} is managed by Newelle")
        validator = validator_for(schema, default=Draft202012Validator)
        # Only resolve references supplied by the tool schema itself.
        error = next(validator(schema, registry=Registry()).iter_errors(arguments), None)
        if error is not None:
            path = "arguments" + error.json_path[1:]
            raise ValueError(f"{path}: {error.message}")


def tool(name: str, description: str, run_on_main_thread: bool = False, title: str = None, prompt_editable: bool = True, restore_func: Callable = None, default_on: bool = True, tools_group: str = None, icon_name: str = None):
    """Decorator to register a function as a tool."""
    def decorator(func):
        t = Tool(name, description, func, run_on_main_thread=run_on_main_thread, title=title, prompt_editable=prompt_editable, restore_func=restore_func, default_on=default_on, tools_group=tools_group, icon_name=icon_name)
        return t
    return decorator

def create_io_tool(name: str, description: str, func: Callable, title: str = None, create_separate_process=False, default_on: bool = True, tools_group: str = None, icon_name: str = None, default_lazy_load: bool = False) -> Tool:
    def wrapper(**kwargs):
        result = ToolResult()
        def th():
            result.set_output(func(**kwargs))
        t = threading.Thread(target=th)
        GLib.idle_add(t.start)
        return result

    t = Tool(name, description, wrapper, title=title, default_on=default_on, tools_group=tools_group, icon_name=icon_name, restore_func=None, default_lazy_load=default_lazy_load)
    schema = t._generate_schema_from_func(func)
    t.schema = schema
    return t
