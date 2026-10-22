# Tool injection audit (142 registered tool names)

Static registration/signature audit, not live-service verification. Full raw signatures below; unified adapters receive `(arguments, ctx)`. Remote tools have no local business handler.

| Tool | Handler signature | Injection / route | Status |
| --- | --- | --- | --- |
| ask_user_question | `arguments, ctx` | `framework unified ctx adapter` | Adapter/route present |
| close_tool_packages | `arguments, ctx` | `framework unified ctx adapter` | Adapter/route present |
| cocoder_workspace_state | `user_id: str, conversation_id: str, redis_client: Any=None` | `_u_cocoder_workspace_state` | Adapter/route present |
| conversation_subscription | `— (unified only)` | `_u_conversation_subscription` | Adapter/route present |
| create_task | `user_id: str, access_token: str, *, project_id: str, title: str, note: str='', files: Optional[List[Dict[str, Any]]]=None, parent_task_id: Optional[str]=None, existing_child_id: Optional[str]=None, start_datetime: Optional[str]=None, end_datetime: Optional[str]=None, priority: Optional[str]=None, task_type: str='task', relpos_x: Optional[float]=None, relpos_y: Optional[float]=None, unorganized: bool=False` | `_u_create_task` | Adapter/route present |
| delete_task | `user_id: str, access_token: str, *, task_id: str` | `_u_delete_task` | Adapter/route present |
| doc_attach_file_from_url | `doc_id: str, source_url: str, *, base_url: str, auth_header: str, filename: Optional[str]=None, as_image: bool=False, alt: Optional[str]=None, width: Optional[int]=None, caption: Optional[str]=None, crop: Optional[List[float]]=None` | `_u_doc_attach_file_from_url` | Adapter/route present |
| doc_create_folder | `name: str, parent_id: Optional[str]=None, *, base_url: str, auth_header: str` | `_u_doc_create_folder` | Adapter/route present |
| doc_create_from_md | `parent_id: str, title: str, initial_content_from_md: str='', *, base_url: str, auth_header: str, owner_id: str=''` | `_u_doc_create_from_md` | Adapter/route present |
| doc_create_subdoc | `parent_id: str, subdoc_type: str, name: Optional[str]=None, *, base_url: str, auth_header: str` | `_u_doc_create_subdoc` | Adapter/route present |
| doc_delete | `item_ids: List[str], *, base_url: str, auth_header: str` | `_u_doc_delete` | Adapter/route present |
| doc_edit_as_md | `doc_id: str, new_string: str, *, base_url: str, auth_header: str, owner_id: str='', old_string: Optional[str]=None, prefix: Optional[str]=None, suffix: Optional[str]=None, replace_all: bool=False, export_timeout_ms: int=30000, import_timeout_ms: int=45000, expected_content_hash: Optional[str]=None` | `_u_doc_edit_as_md` | Adapter/route present |
| doc_get_tree | `root_id: Optional[str]=None, depth: Optional[int]=None, *, base_url: str, auth_header: str` | `_u_doc_get_tree` | Adapter/route present |
| doc_manage_subdoc | `subdoc_id: str, action: str, *, base_url: str, auth_header: str` | `_u_doc_manage_subdoc` | Adapter/route present |
| doc_move | `item_id: str, parent_id: str, *, base_url: str, auth_header: str` | `_u_doc_move` | Adapter/route present |
| doc_paper_bake_html | `doc_id: str, *, base_url: str, auth_header: str, force_refresh: bool=False` | `_u_doc_paper_bake_html` | Adapter/route present |
| doc_paper_create_exp_subdoc | `paper_doc_id: str, *, base_url: str, auth_header: str` | `_u_doc_paper_create_exp_subdoc` | Adapter/route present |
| doc_paper_create_note_subdoc | `paper_doc_id: str, *, base_url: str, auth_header: str` | `_u_doc_paper_create_note_subdoc` | Adapter/route present |
| doc_paper_get_sections | `doc_id: str, *, base_url: str, auth_header: str` | `_u_doc_paper_get_sections` | Adapter/route present |
| doc_paper_import_from_arxiv | `arxiv_id: str, *, base_url: str, auth_header: str, parent_id: Optional[str]=None, title: Optional[str]=None, try_bake_html: bool=True` | `_u_doc_paper_import_from_arxiv` | Adapter/route present |
| doc_paper_import_from_pdf_url | `source_pdf_url: str, *, base_url: str, auth_header: str, parent_id: Optional[str]=None, title: Optional[str]=None, try_bake_html: bool=True` | `_u_doc_paper_import_from_pdf_url` | Adapter/route present |
| doc_paper_read | `doc_id: str, *, base_url: str, auth_header: str, section_id: Optional[str]=None, outline_index: Optional[int]=None, section_path: Optional[List[str]]=None, max_chars: int=24000, output: str='text'` | `_u_doc_paper_read` | Adapter/route present |
| doc_read | `doc_id: str, *, base_url: str, auth_header: str, timeout_ms: int=30000, headless: bool=True` | `_u_doc_read` | Adapter/route present |
| doc_search | `query: str, mode: str='both', root_id: Optional[str]=None, max_results: int=20, *, base_url: str, auth_header: str` | `_u_doc_search` | Adapter/route present |
| doc_transcription_create | `title: str, parent_id: str='', *, base_url: str, auth_header: str` | `_u_doc_transcription_create` | Adapter/route present |
| doc_transcription_read | `doc_id: str, *, base_url: str, auth_header: str, max_chars: int=24000, output: str='text'` | `_u_doc_transcription_read` | Adapter/route present |
| doc_transcription_write | `doc_id: str, entries: list[Dict[str, Any]], *, base_url: str, auth_header: str, mode: str='replace', metadata: Dict[str, Any]  /  None=None` | `_u_doc_transcription_write` | Adapter/route present |
| doc_update_meta | `item_id: str, *, title: Optional[str]=None, base_url: str, auth_header: str` | `_u_doc_update_meta` | Adapter/route present |
| doc_write_as_md | `doc_id: str, markdown: str, *, base_url: str, auth_header: str, owner_id: str=''` | `_u_doc_write_as_md` | Adapter/route present |
| fetch_url | `url: str  /  None=None, urls: list[str]  /  None=None, *, timeout: float  /  None=None, use_proxy: bool  /  None=None, _user_id: str  /  None=None, **kwargs: Any` | `_u_fetch_url` | Adapter/route present |
| fetch_url_rendered | `items: list[dict[str, Any]]  /  None=None, *, summarize: bool  /  None=None, goal: str='', use_browser: bool  /  None=None, headless: bool  /  None=None, max_text_chars: int  /  None=None, oversize_policy: str  /  None=None, head_keep_chars: int  /  None=None, tail_keep_chars: int  /  None=None, max_full_chars: int  /  None=None, flowdoc_parent_id: str  /  None=None, use_proxy: bool  /  None=None, api_key: str  /  None=None, model: str  /  None=None, litellm_api_base: str  /  None=None, summarizer_model_id: str  /  None=None, _flowdoc_base_url: str  /  None=None, _flowdoc_auth_header: str  /  None=None, stream_sink: Callable[[Dict[str, Any]], None]  /  None=None` | `_u_fetch_url_rendered` | Adapter/route present |
| flowbase_app_create | `*, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str]=None, auth_header: Optional[str]=None, **_ignored: Any` | `_u_flowbase` | Adapter/route present |
| flowbase_app_delete | `*, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str]=None, auth_header: Optional[str]=None, **_ignored: Any` | `_u_flowbase` | Adapter/route present |
| flowbase_app_edit | `*, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str]=None, auth_header: Optional[str]=None, **_ignored: Any` | `_u_flowbase` | Adapter/route present |
| flowbase_app_read | `*, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str]=None, auth_header: Optional[str]=None, **_ignored: Any` | `_u_flowbase` | Adapter/route present |
| flowbase_base_create | `*, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str]=None, auth_header: Optional[str]=None` | `_u_flowbase` | Adapter/route present |
| flowbase_content_list | `*, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str]=None, auth_header: Optional[str]=None` | `_u_flowbase` | Adapter/route present |
| flowbase_dashboard_create | `*, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str]=None, auth_header: Optional[str]=None, **_ignored: Any` | `_u_flowbase` | Adapter/route present |
| flowbase_dashboard_delete | `*, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str]=None, auth_header: Optional[str]=None, **_ignored: Any` | `_u_flowbase` | Adapter/route present |
| flowbase_dashboard_edit | `*, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str]=None, auth_header: Optional[str]=None, **_ignored: Any` | `_u_flowbase` | Adapter/route present |
| flowbase_dashboard_read | `*, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str]=None, auth_header: Optional[str]=None, **_ignored: Any` | `_u_flowbase` | Adapter/route present |
| flowbase_table_alter_schema | `*, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str]=None, auth_header: Optional[str]=None, **_ignored: Any` | `_u_flowbase` | Adapter/route present |
| flowbase_table_create | `*, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str]=None, auth_header: Optional[str]=None, **_ignored: Any` | `_u_flowbase` | Adapter/route present |
| flowbase_table_delete | `*, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str]=None, auth_header: Optional[str]=None, **_ignored: Any` | `_u_flowbase` | Adapter/route present |
| flowbase_table_rows_delete | `*, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str]=None, auth_header: Optional[str]=None, **_ignored: Any` | `_u_flowbase` | Adapter/route present |
| flowbase_table_rows_insert | `*, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str]=None, auth_header: Optional[str]=None, **_ignored: Any` | `_u_flowbase` | Adapter/route present |
| flowbase_table_rows_query | `*, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str]=None, auth_header: Optional[str]=None, **_ignored: Any` | `_u_flowbase` | Adapter/route present |
| flowbase_table_rows_update | `*, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str]=None, auth_header: Optional[str]=None, **_ignored: Any` | `_u_flowbase` | Adapter/route present |
| get_canvas_layout | `user_id: str, access_token: str, *, project_id: str, cursor: str  /  None=None, limit: int=30` | `_u_canvas_query` | FIXED: missing identity adapter |
| get_canvas_screenshot | `user_id: str, access_token: str, *, project_id: str, baseHash: str  /  None=None` | `_u_canvas_query` | FIXED: missing identity adapter |
| get_current_time | `` | `_u_get_current_time` | Adapter/route present |
| get_lunar_calendar | `solar_date: Optional[str]=None, lunar_year: Optional[int]=None, lunar_month: Optional[int]=None, lunar_day: Optional[int]=None, leap_month: Optional[bool]=None, festival: Optional[str]=None, festival_year: Optional[int]=None` | `_u_get_lunar_calendar` | Adapter/route present |
| get_moon_phase | `year: int, month: int, day: int` | `_u_get_moon_phase` | Adapter/route present |
| get_skill_detail_from_registry | `— (remote/unified only)` | `_u_skills_registry_dispatch` | Adapter/route present |
| get_task_detail | `user_id: str, access_token: str, task_id: str` | `_u_get_task_detail` | Adapter/route present |
| get_tasks | `user_id: str, access_token: str, year: Optional[int]=None, month: Optional[int]=None, day: Optional[int]=None, done: Optional[bool]=None, date_field: str='createddatetime'` | `_u_get_tasks` | Adapter/route present |
| get_visual | `visual_id: Any=None, rev: Any=None, requester_id: str='', **kwargs: Any` | `_u_get_visual` | Adapter/route present |
| get_weather | `city: Optional[str]=None, latitude: Optional[float]=None, longitude: Optional[float]=None, client_ip: Optional[str]=None, start_date: Optional[str]=None, end_date: Optional[str]=None, include_current: Optional[bool]=None, daily: Optional[bool]=None, hourly: Optional[bool]=None, daily_variables: Optional[str]=None, hourly_variables: Optional[str]=None` | `_u_get_weather` | Adapter/route present |
| github_api | `token: RedactedToken, args: Dict[str, Any]` | `_u_github_api` | Adapter/route present |
| github_issue | `token: RedactedToken, args: Dict[str, Any]` | `_u_github_issue` | Adapter/route present |
| github_pr | `token: RedactedToken, args: Dict[str, Any]` | `_u_github_pr` | Adapter/route present |
| github_release | `token: RedactedToken, args: Dict[str, Any]` | `_u_github_release` | Adapter/route present |
| github_repo | `token: RedactedToken, args: Dict[str, Any]` | `_u_github_repo` | Adapter/route present |
| github_ssh_key | `token: RedactedToken, args: Dict[str, Any]` | `_u_github_ssh_key` | Adapter/route present |
| install_global_skill | `— (remote/unified only)` | `_u_install_global_skill` | Adapter/route present |
| install_skill_on_executor | `— (remote/unified only)` | `executor router: trusted ctx` | Adapter/route present |
| invoke_skill | `— (remote/unified only)` | `_u_invoke_skill` | Adapter/route present |
| invoke_skill_on_executor | `— (remote/unified only)` | `executor router: trusted ctx` | Adapter/route present |
| list_conversations | `— (unified only)` | `_u_list_conversations` | Adapter/route present |
| list_flowtask_projects | `user_id: str, access_token: str, include_archived: bool=False` | `_u_list_flowtask_projects` | Adapter/route present |
| list_global_skills | `— (remote/unified only)` | `_u_list_global_skills` | Adapter/route present |
| list_hot_skills_on_registry | `— (remote/unified only)` | `_u_skills_registry_dispatch` | Adapter/route present |
| list_workspace_skills_on_executor | `— (remote/unified only)` | `_u_list_workspace_skills_on_executor` | Adapter/route present |
| local_browser_click | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_browser_handle_dialog | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_browser_hover | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_browser_navigate | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_browser_press_key | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_browser_query | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_browser_read | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_browser_screenshot | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_browser_scroll | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_browser_share_window | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_browser_tabs | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_browser_type | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_browser_unshare_window | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_browser_wait_cancel | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_browser_wait_change | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_browser_window_conversations | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_browser_windows | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_detect_run_summary | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_edit_file | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_exec_command | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_file_to_attachment_url | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_flowdrive_download | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_list_files | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_progress_test | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_read_file | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_search_files | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_stat_file | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_task_list | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_task_stop | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_task_wait | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_terminal_close | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_terminal_list | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_terminal_open | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_terminal_read | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_terminal_send | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_typer_test | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_url_to_workspace_file | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| local_write_file | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| memory_recall | `*, query: str='', url: str='', user_id: str, conversation_id: str, main_model_id: str, redis_client: Any, bound_agent_id_override: str=''` | `_u_memory_recall` | Adapter/route present |
| move_task | `user_id: str, access_token: str, *, task_id: str, parent_task_id: Optional[str]=None` | `_u_move_task` | Adapter/route present |
| move_task_to_project | `user_id: str, access_token: str, *, task_id: str, target_project_id: str` | `_u_move_task_to_project` | Adapter/route present |
| open_tool_packages | `arguments, ctx` | `framework unified ctx adapter` | Adapter/route present |
| preview_canvas_changes | `user_id: str, access_token: str, *, project_id: str, baseHash: str, operations: list[dict[str, Any]], placementIntent: str='nearby', projectHashes: dict[str, str]  /  None=None` | `_u_canvas_query` | FIXED: missing identity adapter |
| read_image | `*, url: str, question: str, user_id: str, conversation_id: str, main_model_id: str` | `_u_read_image` | Adapter/route present |
| request_conversation_access | `— (unified only)` | `_u_request_conversation_access` | Adapter/route present |
| resource_node_wechat_list_accounts | `— (remote handler)` | `resource-node router: trusted ctx` | Adapter/route present |
| resource_node_wechat_list_sessions | `— (remote handler)` | `resource-node router: trusted ctx` | Adapter/route present |
| resource_node_wechat_list_watches | `— (remote handler)` | `resource-node router: trusted ctx` | Adapter/route present |
| resource_node_wechat_read | `— (remote handler)` | `resource-node router: trusted ctx` | Adapter/route present |
| resource_node_wechat_resolve_image | `— (remote handler)` | `resource-node router: trusted ctx` | Adapter/route present |
| resource_node_wechat_resolve_link | `— (remote handler)` | `resource-node router: trusted ctx` | Adapter/route present |
| resource_node_wechat_send | `— (remote handler)` | `resource-node router: trusted ctx` | Adapter/route present |
| resource_node_wechat_unwatch | `— (remote handler)` | `resource-node router: trusted ctx` | Adapter/route present |
| resource_node_wechat_watch | `— (remote handler)` | `resource-node router: trusted ctx` | Adapter/route present |
| search_engine | `queries: list[str], results_per_query: int=10, search_mode: str=SEARCH_MODE_TENCENT_API, api_key: str  /  None=None, model: str  /  None=None, *, top_n: int=0, search_goal: str  /  None=None, search_engine: str  /  None=None, use_browser: bool  /  None=None, headless: bool  /  None=None, litellm_api_base: str  /  None=None, summarizer_model_id: str  /  None=None, **kwargs: Any` | `_u_search_engine` | Adapter/route present |
| search_skills_on_registry | `— (remote/unified only)` | `_u_skills_registry_dispatch` | Adapter/route present |
| select_default_executor_for_current_session | `device_id: str, user_id: str, conversation_id: str` | `_u_select_default_executor_for_current_session` | Adapter/route present |
| show_task_tree_in_project | `user_id: str, access_token: str, project_id: str, full_task_ids: bool=False, include_task_fields: Optional[List[str]]=None, hide_finished_subtrees: bool=False` | `_u_show_task_tree_in_project` | Adapter/route present |
| show_visual | `title: Any=None, mode: Any=None, code: Any=None, visual_id: Any=None, owner_id: str='', **kwargs: Any` | `_u_show_visual` | Adapter/route present |
| subagent_continue | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| subagent_find_sessions | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| subagent_get_session | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| subagent_start | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| subagent_stop | `— (remote handler)` | `executor router: trusted ctx` | Adapter/route present |
| sync_list_targets | `*, args: Dict[str, Any], base_url: Optional[str]=None, auth_header: Optional[str]=None, **_ignored: Any` | `_u_sync` | Adapter/route present |
| sync_overview | `*, args: Dict[str, Any], base_url: Optional[str]=None, auth_header: Optional[str]=None, **_ignored: Any` | `_u_sync` | Adapter/route present |
| sync_push | `*, args: Dict[str, Any], base_url: Optional[str]=None, auth_header: Optional[str]=None, **_ignored: Any` | `_u_sync` | Adapter/route present |
| transfer_skill_to_global | `— (remote/unified only)` | `executor router: trusted ctx` | Adapter/route present |
| update_task | `user_id: str, access_token: str, *, task_id: str, title: Any=_UNSET, note: Any=_UNSET, done: Any=_UNSET, completed_time: Any=_UNSET, doing: Any=_UNSET, acceptance_status: Any=_UNSET, priority: Any=_UNSET, start_datetime: Any=_UNSET, end_datetime: Any=_UNSET, relpos_x: Any=_UNSET, relpos_y: Any=_UNSET, files: Any=_UNSET, users: Any=_UNSET` | `_u_update_task` | Adapter/route present |
