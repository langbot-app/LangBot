"""Required suites select explicit markers and enforce execution, not case counts."""

import pytest


PR_BROWSER_FEATURES = ('dispatch', 'knowledge', 'models')


# These are behavior obligations, independent of file names and parametrization.
REQUIRED_CONTRACTS = {
    'p0_permissions': {
        'permission_lifecycle',
        'permission_legacy',
        'permission_transport',
        'permission_inflight',
        'permission_key_revocation',
        'permission_workspace_isolation',
        'permission_reinstall',
    },
    'p0_image': {'legacy_image_upgrade', 'image_fresh_defaults'},
    'sdk_core': {
        'execution_routing',
        'rag_file_transfer',
        'rag_cancellation',
        'artifact_workspace_routing',
        'artifact_workspace_live',
    },
    'network_plugin': {'registered_runner_file_delivery'},
    'runner_files': {'chat_and_cancel', 'direct_and_cancel', 'private_publication', 'publication_denied'},
    'artifact_persistence': {'uploaded_artifact_postgres_minio'},
    'artifact_mixed': {'mixed_media_runner_lifecycle'},
    'skill_network': {'two_core_skill_network'},
    'skill_persistence': {
        'skill_publication_recovery',
        'persistent_media_isolation',
        'sqlite_database',
        'postgres_database',
        'postgres_minio',
        'skill_content_rls',
        'two_core_cache_recovery',
        'legacy_skill_import',
        'legacy_asset_import',
        'migration_fencing',
    },
    'session_summary': {
        'reader_dependencies',
        'reader_sql',
        'reader_http',
        'reader_scale',
        'summary_accounting',
        'summary_fact_equivalence',
        'summary_snapshot',
        'summary_atomicity',
        'summary_backfill',
        'summary_retention',
        'summary_postgres',
        'summary_schema',
    },
    'postgres': {
        'differential_run_ledger',
        'differential_claims',
        'differential_host_scopes',
        'differential_daily_quota',
        'admission_isolation',
        'rag_cutover',
        'rag_identity',
        'rag_recovery',
        'migration_history',
        'migration_fresh_schema',
        'runner_timestamps',
        'monitoring_sessions',
    },
    'local_agent': {
        'agent_image_selection',
        'agent_pdf_fallback',
        'agent_platform_tools',
        'agent_ledger',
        'agent_tools',
        'agent_rag',
        'agent_compaction',
        'agent_multi_turn',
        'agent_box',
        'shared_provider_concurrency',
    },
    'shared_provider_concurrency': {'shared_provider_concurrency'},
    'security': {'debug_exec_absent', 'debug_route_absent'},
    'agent_team_journey': {'team_board', 'team_project_memory_ltm'},
    'historical_escapes': {
        'escape_3517',
        'escape_3728',
        'escape_2850_dify',
        'escape_2850_coze',
        'escape_2850_tbox',
        'escape_2720',
        'escape_2890',
    },
    'browser_pr': {'browser_' + name for name in PR_BROWSER_FEATURES},
    'daily_browser': {
        'browser_' + name
        for name in (
            'console',
            'workspace',
            'extensions',
            'bot',
            'media',
            'pluginpages',
            'editors',
            'sequences',
            'commands',
            'devices',
            'authenticator',
            'sandbox',
            'spaceinit',
            'connected',
            'accounts',
            'registration',
            'platform',
            'catalog',
            'chatmigration',
            'discovery',
            'restore',
            'sharing',
            'survey',
            'assistant',
            *PR_BROWSER_FEATURES,
        )
    },
    'daily_public': {
        'browser_revoke',
        'copy_person_sync',
        'copy_group_sync',
        'copy_person_callback',
        'copy_group_callback',
        'copy_member_sync',
        'copy_member_callback',
    },
    'daily_postgres': {
        'media_metadata',
        'media_published_migrations',
        'url_catalog',
        'bot_policy_migration',
        'runner_config_migration',
        'url_rollback_cancel',
        'url_rollback_disconnect',
        'url_rollback_error',
    },
    'daily_semantic': {
        'semantic_agent_handoff_claims',
        'semantic_agent_handoff_outcomes',
        'semantic_agent_handoff_receipts',
        'semantic_agent_handoff_recovery',
        'semantic_artifact_handoff_recovery',
        'semantic_artifact_shared_retention',
        'semantic_artifact_workflow_delivery',
        'semantic_bot_routing',
        'semantic_committed_provider',
        'semantic_context_window',
        'semantic_cutover_activation',
        'semantic_cutover_equivalence',
        'semantic_cutover_history',
        'semantic_cutover_partial',
        'semantic_cutover_query',
        'semantic_debug_reset',
        'semantic_delegation_equivalence',
        'semantic_delegation_history',
        'semantic_delegation_reply',
        'semantic_delegation_restart',
        'semantic_delegation_siblings',
        'semantic_dialog_feedback',
        'semantic_dialog_pagination',
        'semantic_document_agent_citations',
        'semantic_document_restore_search',
        'semantic_document_staged_write',
        'semantic_feedback_equivalence',
        'semantic_feedback_history',
        'semantic_index_delete_ack',
        'semantic_index_edit_equivalence',
        'semantic_index_history',
        'semantic_index_interrupted_upload',
        'semantic_index_stale_delete',
        'semantic_knowledge_read',
        'semantic_knowledge_rerank',
        'semantic_knowledge_revisions',
        'semantic_knowledge_search',
        'semantic_library_replacement',
        'semantic_library_retrieval_settings',
        'semantic_library_vector_rebuild',
        'semantic_loop_branches',
        'semantic_mcp_delivery',
        'semantic_memory_scopes',
        'semantic_message_windows',
        'semantic_metamorphic_session_partition',
        'semantic_metamorphic_session_rebuild',
        'semantic_metamorphic_session_replay',
        'semantic_model_attachments',
        'semantic_model_move',
        'semantic_model_retirement',
        'semantic_model_retrieval',
        'semantic_model_usage_buckets',
        'semantic_monitoring_feedback',
        'semantic_monitoring_session_equivalence',
        'semantic_monitoring_session_history',
        'semantic_monitoring_session_receipts',
        'semantic_monitoring_session_retention',
        'semantic_monitoring_session_search',
        'semantic_monitoring_traffic',
        'semantic_parallel_delivery',
        'semantic_provider_cascade',
        'semantic_provider_defaults',
        'semantic_provider_revisions',
        'semantic_question_recovery',
        'semantic_reporting_export_partitions',
        'semantic_reporting_usage_windows',
        'semantic_reporting_workflow_usage',
        'semantic_rerank_order',
        'semantic_resume_checkpoint',
        'semantic_resume_equivalence',
        'semantic_resume_history',
        'semantic_retry_equivalence',
        'semantic_retry_history',
        'semantic_retry_turns',
        'semantic_rewrite_top_k',
        'semantic_routing_equivalence',
        'semantic_routing_history',
        'semantic_schedule_dst',
        'semantic_schedule_history',
        'semantic_schedule_misfire',
        'semantic_schedule_revisions',
        'semantic_schedule_timezone_equivalence',
        'semantic_search_probe',
        'semantic_search_recovery',
        'semantic_search_switch',
        'semantic_shared_equivalence',
        'semantic_shared_history',
        'semantic_skill_edit_equivalence',
        'semantic_skill_history',
        'semantic_skill_preview',
        'semantic_skill_selection',
        'semantic_skill_sequences',
        'semantic_steering_recovery',
        'semantic_stream_equivalence',
        'semantic_stream_history',
        'semantic_stream_truncation',
        'semantic_survey_milestones',
        'semantic_survey_retries',
        'semantic_table_paging',
        'semantic_task_dispatch',
        'semantic_task_history',
        'semantic_task_link',
        'semantic_task_publication',
        'semantic_task_publication_equivalence',
        'semantic_tool_termination',
        'semantic_transform_inputs',
        'semantic_wait_interleaving',
        'semantic_wait_memory_expiry',
        'semantic_wait_retention',
        'semantic_workflow_cadence',
        'semantic_workflow_fanout',
        'semantic_workflow_model_history',
        'semantic_workflow_pins',
        'semantic_workflow_reactivation',
        'semantic_workflow_receipts',
        'semantic_workflow_revisions',
        'semantic_workflow_routing',
        'semantic_workflow_row_import',
        'semantic_workflow_selection',
        'semantic_workspace_chat_bindings',
        'semantic_workspace_chat_editors',
        'semantic_workspace_chat_replacement',
    },
    'daily_journey': {
        'async_recovery',
        'async_cancel',
        'async_unknown',
        'async_retry',
        'async_timeout_status',
        'async_gateway_timeout',
        'async_gateway_error',
        'async_server_error',
        'async_reset',
        'async_broken_pipe',
        'async_httpx_connect',
        'async_requests_read_timeout',
        'async_read_timeout',
        'async_requests_connect_timeout',
        'upgrade_journey',
        'rag_quality',
        'rag_revision_fallback',
        'knowledge_lookup_modes',
        'async_unavailable',
        'async_edit',
        'async_pause',
        'async_exhausted',
        'async_cancel_unsent',
        'async_unclassified',
        'platform_delivery_legacy',
        'platform_delivery_omni',
    },
    'external_runner_protocol': {
        f'schedule_{runner}_{turn}'
        for runner in ('dify', 'coze', 'n8n')
        for turn in ('new', 'history', 'group_history', 'person_new', 'member_isolation')
    },
    'compiled_cli': {'cli_http'},
    'plugin_identity': {'dify_identity', 'n8n_identity', 'coze_identity', 'tbox_identity'},
    'seekdb': {'vector_round_trip', 'hybrid_relevance'},
}


def pytest_addoption(parser):
    parser.addoption('--required-suite', choices=tuple(REQUIRED_CONTRACTS), help='Run a mandatory dependency suite')


def pytest_configure(config):
    suite = config.getoption('--required-suite')
    if suite:
        if config.option.markexpr or config.option.keyword or config.option.deselect:
            raise pytest.UsageError('--required-suite cannot be combined with -m, -k or --deselect')
        config.option.markexpr = suite
        config.pluginmanager.register(RequiredSuite(suite), 'required-suite-policy')


class RequiredSuite:
    def __init__(self, suite):
        self.suite = suite
        self.items = {}
        self.passed = set()
        self.unsuccessful = set()

    def pytest_collection_finish(self, session):
        for item in session.items:
            self.items[item.nodeid] = {mark.args[0] for mark in item.iter_markers('contract')}
        covered = set().union(*self.items.values())
        missing = REQUIRED_CONTRACTS[self.suite] - covered
        if missing:
            raise pytest.UsageError(f'Required suite {self.suite} is missing contracts: {sorted(missing)}')

    def pytest_runtest_logreport(self, report):
        if report.nodeid not in self.items:
            return
        if report.failed or report.skipped or hasattr(report, 'wasxfail'):
            self.unsuccessful.add(report.nodeid)
        if report.when == 'call' and report.passed:
            self.passed.add(report.nodeid)

    def pytest_sessionfinish(self, session, exitstatus):
        if session.config.option.collectonly:
            return
        incomplete = set(self.items) - self.passed
        if exitstatus == 0 and (incomplete or self.unsuccessful or not self.items):
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
        reporter = session.config.pluginmanager.get_plugin('terminalreporter')
        if reporter and (incomplete or self.unsuccessful):
            reporter.write_sep('=', f'Required suite {self.suite}: all selected cases must pass without skips/xfails')
            for nodeid in sorted(incomplete | self.unsuccessful):
                reporter.write_line(nodeid)
