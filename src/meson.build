pkgdatadir = join_paths(get_option('prefix'), get_option('datadir'), meson.project_name())
moduledir = join_paths(pkgdatadir, 'newelle')
gnome = import('gnome')

gnome.compile_resources('newelle',
  'newelle.gresource.xml',
  gresource_bundle: true,
  install: true,
  install_dir: pkgdatadir,
)

python = import('python')
conf = configuration_data() 
conf.set('PYTHON', python.find_installation('python3').path())
profile = get_option('profile')
version_full = meson.project_version()
if profile == 'development'
  version_full += '-' + run_command('git', 'rev-parse', '--short', 'HEAD').stdout().strip()
endif
conf.set('VERSION', version_full)
conf.set('localedir', join_paths(get_option('prefix'), get_option('localedir')))
conf.set('pkgdatadir', pkgdatadir)

configure_file(
  input: 'newelle.in',
  output: 'newelle',
  configuration: conf,
  install: true,
  install_dir: get_option('bindir'),
  install_mode: 'r-xr--r--'
)

newelle_sources = [
  '__init__.py',
  'main.py',
  'constants.py',
  'window.py',
  'extensions.py',
  'controller.py',
  'workspaces.py',
  'ui_controller.py',
  'tools.py',
  'skills.py',
  'modes.py',
  'subagents.py',
  'subagent_runtime.py'
]

integrations_sources = [
  'integrations/__init__.py',
  'integrations/website_reader.py',
  'integrations/websearch.py',
  'integrations/mermaid.py',
  'integrations/mcp.py',
  'integrations/mcp_oauth.py',
  'integrations/default_tools.py',
  'integrations/skills.py',
  'integrations/skill_editor.py',
  'integrations/agent_tools.py',
  'integrations/file_editing.py',
  'integrations/todo_list.py'
]

ui_sources = [
  'ui/__init__.py',
  'ui/profile.py',
  'ui/workspaces.py',
  'ui/extension.py',
  'ui/extensions_catalog.py',
  'ui/settings.py',
  'ui/settings_search.py',
  'ui/presentation.py',
  'ui/thread_editing.py',
  'ui/scheduled_tasks.py',
  'ui/downloads.py',
  'ui/dependency_manager.py',
  'ui/screenrecorder.py',
  'ui/shortcuts.py',
  'ui/mini_window.py',
  'ui/voice_mode.py',
  'ui/explorer.py',
  'ui/stdout_monitor.py',
  'ui/model_library.py',
  'ui/mcp_catalog.py',
  'ui/skills_catalog.py',
  'ui/skill_creator.py',
  'ui/subagents.py',
  'ui/extra_settings.py',
  'ui/interfaces.py',
  'ui/build_dependency_warning.py',
  'ui/usage.py',
]

widgets_sources = [
  'ui/widgets/runtime_installer.py',
  'ui/widgets/__init__.py',
  'ui/widgets/multiline.py',
  'ui/widgets/profilerow.py',
  'ui/widgets/barchart.py',
  'ui/widgets/comborow.py',
  'ui/widgets/copybox.py',
  'ui/widgets/command_session_action.py',
  'ui/widgets/file.py',
  'ui/widgets/file_read.py',
  'ui/widgets/file_edit.py',
  'ui/widgets/file_permission_confirm.py',
  'ui/widgets/glob.py',
  'ui/widgets/grep.py',
  'ui/widgets/list_directory.py',
  'ui/widgets/context_indicator.py',
  'ui/widgets/usage_chart.py',
  'ui/widgets/prompt_details.py',
  'ui/widgets/folderrow.py',
  'ui/widgets/latex.py',
  'ui/widgets/mermaid.py',
  'ui/widgets/terminal_dialog.py',
  'ui/widgets/markuptextview.py',
  'ui/widgets/website.py',
  'ui/widgets/sources.py',
  'ui/widgets/websearch.py',
  'ui/widgets/thinking.py',
  'ui/widgets/documents_reader.py',
  'ui/widgets/tipscarousel.py',
  'ui/widgets/browser.py',
  'ui/widgets/code_editor.py',
  'ui/widgets/tool.py',
  'ui/widgets/skill.py',
  'ui/widgets/compaction_marker.py',
  'ui/widgets/skill_editor_mini_app.py',
  'ui/widgets/memory_mini_app.py',
  'ui/widgets/subagent.py',
  'ui/widgets/scheduled_task.py',
  'ui/widgets/status.py',
  'ui/widgets/message.py',
  'ui/widgets/chatrow.py',
  'ui/widgets/chat_history.py',
  'ui/widgets/chat_tab.py',
  'ui/widgets/mode_switcher.py',
  'ui/widgets/mode_editor.py',
  'ui/widgets/call.py',
  'ui/widgets/question.py',
  'ui/widgets/image_generator.py',
  'ui/widgets/image_generator_mini_app.py',
]

handler_sources = [
  'handlers/__init__.py',
  'handlers/handler.py',
  'handlers/llama_cpp_installer.py',
  'handlers/extra_settings.py',
  'handlers/descriptors.py',
]

llm_sources = [
  'handlers/llm/__init__.py',
  'handlers/llm/llm.py',
  'handlers/llm/claude_handler.py',
  'handlers/llm/custom_handler.py',
  'handlers/llm/g4f_handler.py',
  'handlers/llm/gemini_handler.py',
  'handlers/llm/gpt3any_handler.py',
  'handlers/llm/groq_handler.py',
  'handlers/llm/mistral_handler.py',
  'handlers/llm/newelle_handler.py',
  'handlers/llm/ollama_handler.py',
  'handlers/llm/ollama_cloud_handler.py',
  'handlers/llm/openai_handler.py',
  'handlers/llm/openrouter_handler.py',
  'handlers/llm/deepseek_handler.py',
  'handlers/llm/llama_cpp_handler.py',
  ]

tts_sources = [
  'handlers/tts/__init__.py',
  'handlers/tts/tts.py',
  'handlers/tts/gtts_handler.py',
  'handlers/tts/espeak_handler.py',
  'handlers/tts/elevenlabs_handler.py',
  'handlers/tts/custom_handler.py',
  'handlers/tts/kokoro_handler.py',
  'handlers/tts/openai_tts_handler.py',
  'handlers/tts/custom_openai_tts.py',
  'handlers/tts/groq_tts_handler.py',
  'handlers/tts/edge_handler.py',
  'handlers/tts/mistral_tts_handler.py',
]

stt_sources = [  
  'handlers/stt/__init__.py',
  'handlers/stt/stt.py',
  'handlers/stt/googlesr_handler.py',
  'handlers/stt/groqsr_handler.py',
  'handlers/stt/openaisr_handler.py',
  'handlers/stt/sphinx_handler.py',
  'handlers/stt/witai_handler.py',
  'handlers/stt/whisper_handler.py',
  'handlers/stt/whispercpp_handler.py',
  'handlers/stt/custom_handler.py',
  'handlers/stt/vosk_handler.py',
  'handlers/stt/openwakeword_handler.py',
  'handlers/stt/mistral_stt_handler.py',
]

embedding_sources = [  
  'handlers/embeddings/__init__.py',
  'handlers/embeddings/embedding.py',
  'handlers/embeddings/wordllama_handler.py',
  'handlers/embeddings/openai_handler.py',
  'handlers/embeddings/gemini_handler.py',
  'handlers/embeddings/ollama_handler.py',
  'handlers/embeddings/model2vec.py',
  'handlers/embeddings/llama_cpp_handler.py',
]

memory_sources = [  
  'handlers/memory/__init__.py',
  'handlers/memory/memory_handler.py',
  'handlers/memory/user_summary_handler.py',
  'handlers/memory/llamaindex_memory_handler.py',
  'handlers/memory/agentic_memory_handler.py',
  'handlers/memory/memory_store.py',
  'handlers/memory/long_term_memory_handler.py',
]

rag_sources = [  
  'handlers/rag/__init__.py',
  'handlers/rag/rag_handler.py',
  'handlers/rag/llamaindex_handler.py',
]

websearch_sources = [
  'handlers/websearch/__init__.py',
  'handlers/websearch/websearch.py',
  'handlers/websearch/searxng.py',
  'handlers/websearch/duckduckgo_handler.py',
  'handlers/websearch/tavily.py',
  'handlers/websearch/tinyfish_handler.py',
  'handlers/websearch/deepseek_handler.py',
  'handlers/websearch/outcrawl_handler.py',
  ]

image_generator_sources = [
  'handlers/image_generator/__init__.py',
  'handlers/image_generator/image_generator.py',
  'handlers/image_generator/pollinations_handler.py',
  'handlers/image_generator/stablediffusion_cpp_handler.py',
  'handlers/image_generator/openai_image_handler.py',
  'handlers/image_generator/openrouter_image_handler.py',
  ]

interface_sources = [
  'handlers/interfaces/__init__.py',
  'handlers/interfaces/interface.py',
  'handlers/interfaces/chat_interface.py',
  'handlers/interfaces/api_handler.py',
  'handlers/interfaces/gui_api_handler.py',
  'handlers/interfaces/telegram_handler.py',
  'handlers/interfaces/mcp_interface.py',
]

utility_sources = [
  'utility/runtime_installer.py',
  'utility/screenshot.py',
  'utility/__init__.py',
  'utility/media.py',
  'utility/pip.py',
  'utility/replacehelper.py',
  'utility/strings.py',
  'utility/system.py',
  'utility/util.py',
  'utility/profile_settings.py',
  'utility/audio_recorder.py',
  'utility/audio_input.py',
  'utility/live_transcription.py',
  'utility/message_chunk.py',
  'utility/model_icons.py',
  'utility/website_scraper.py',
  'utility/stdout_capture.py',
  'utility/wakeword_detector.py',
  'utility/vad.py',
  'utility/force_sync.py',
  'utility/file_search.py',
  'utility/context_manager.py',
  'utility/usage_tracker.py',
  'utility/source_attribution.py',
  'utility/command_permissions.py',
  'utility/command_runner.py',
  'utility/command_sessions.py',
  'utility/background_process.py',
  'utility/build_process.py',
  'utility/download_manager.py',
  'utility/dependency_manager.py',
  'utility/dependencies.py',
  'utility/huggingface_download.py',
  'utility/tool_call_group.py',
  'utility/build_dependencies.py',
  'utility/mcp_config.py',
]

install_data(newelle_sources, install_dir: moduledir)
install_data(ui_sources, install_dir: moduledir / 'ui')
install_data(widgets_sources, install_dir: moduledir / 'ui' / 'widgets')
install_data(handler_sources, install_dir: moduledir / 'handlers')
install_data(llm_sources, install_dir: moduledir / 'handlers' / 'llm')
install_data(tts_sources, install_dir: moduledir / 'handlers' / 'tts')
install_data(stt_sources, install_dir: moduledir / 'handlers' / 'stt')
install_data(memory_sources, install_dir: moduledir / 'handlers' / 'memory')
install_data(rag_sources, install_dir: moduledir / 'handlers' / 'rag')
install_data(embedding_sources, install_dir: moduledir / 'handlers' / 'embeddings')
install_data(memory_sources, install_dir: moduledir / 'handlers' / 'memory')
install_data(rag_sources, install_dir: moduledir / 'handlers' / 'rag')
install_data(websearch_sources, install_dir: moduledir / 'handlers' / 'websearch')
install_data(interface_sources, install_dir: moduledir / 'handlers' / 'interfaces')
install_data(utility_sources, install_dir: moduledir / 'utility')
install_data(integrations_sources, install_dir: moduledir / 'integrations')
install_data(image_generator_sources, install_dir: moduledir / 'handlers' / 'image_generator')
