"""Require positive evidence for the 16 reported regressions in the existing Daily JUnit reports."""

import argparse
from collections import defaultdict
from itertools import product
import os
from pathlib import Path
from xml.etree import ElementTree


def variants(name, *axes):
    return [f'{name}[{"-".join(values)}]' for values in product(*axes)]


ADAPTERS = ('legacy', 'omni')
BOOL = ('False', 'True')
# The expected names are independent of collection. A deleted parameter must not shrink the denominator.
REQUIRED = {
    'core': {
        '2582': [
            *variants('test_rejected_signature_answers_400_instead_of_none', ('dispatch', 'passive')),
            *variants(
                'test_unparsable_body_answers_400_instead_of_none', ('malformed', 'empty'), ('dispatch', 'passive')
            ),
            *variants('test_missing_from_user_answers_400_instead_of_none', ('dispatch', 'passive')),
        ],
        '2720': [
            *variants('test_line_webhook_ack_does_not_wait_for_listener', ADAPTERS),
            *variants('test_line_push_delivers_text_and_image', ADAPTERS),
        ],
        '2814': ['test_reset_starts_new_external_runner_conversation'],
        '2890': ['test_upload_media_preserves_server_url_across_retry'],
        '2999': variants('test_call_tool_serializes_mcp_content_elements', ('plugin', 'runner')),
        '3021': [
            'test_wecomcs_send_message_resolves_bare_external_userid_from_inbound_message',
            'test_wecomcs_send_message_bare_target_falls_back_to_single_account',
            'test_wecomcs_send_message_bare_target_is_rejected_when_ambiguous',
        ],
        '3060': variants(
            'test_preprocessor_expire_resets_seeded_runner_state', ('60-120-True',), ('person', 'group', 'group_member')
        ),
        '3274': [
            'test_remote_transport_survives_multiple_caller_reconnects',
            'test_remote_transport_staggered_concurrent_caller_reconnect_rebuilds_once',
        ],
        '3351': variants('test_lark_fetched_message_preserves_sdk_mentions', ('open_id', 'user_id', 'None')),
        '3435': [
            'test_forwarded_messages_keep_speakers_order_and_attachment_refs',
            'test_forward_in_quote_obeys_quote_setting',
        ],
        '3517': variants(
            'test_telegram_group_reply_session_and_access',
            ADAPTERS,
            ('ordinary-implicit', 'ordinary-explicit', 'forum-general', 'forum-topic'),
        ),
    },
    'local-agent': {
        '2712': [
            'test_non_streaming_call_sends_normalized_roles',
            'test_streaming_call_sends_normalized_roles',
            *variants(
                'test_runner_guidance_accepts_strict_system_order_through_tool_loop',
                ('empty', 'text', 'structured', 'few-shot'),
                BOOL,
                BOOL,
            ),
        ],
    },
    'runner': {'2850': variants('test_host_image_upload', ('inline', 'by-ref'), ('dify', 'coze', 'tbox'))},
    'protocol': {
        '3728': variants(
            'test_scheduled_conversation',
            tuple(
                f'{runner}{suffix}'
                for runner in ('dify', 'coze', 'n8n')
                for suffix in ('', '-history', '-person-new', '-group-history', '-member-isolation')
            ),
        )
    },
    'browser': {
        '2707': [
            'API key list hides revoked records while keeping active keys after reload',
            'deleting the last active API key shows the empty state after soft deletion and reload',
            'a failed revocation keeps the active API key visible',
        ],
        '3702': ['keeps same-named MCP and Skill links unique after sidebar reordering'],
    },
}


def evaluate(group, report):
    results = defaultdict(list)
    for case in ElementTree.parse(report).iter('testcase'):
        name = case.get('name', '')
        if group == 'browser':
            # Playwright prepends the describe block to nested titles.
            name = name.split(' › ')[-1]
        results[name].append(all(case.find(kind) is None for kind in ('failure', 'error', 'skipped')))
    return {issue: [name for name in names if results[name] != [True]] for issue, names in REQUIRED[group].items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('group', choices=REQUIRED)
    parser.add_argument('junit', type=Path)
    args = parser.parse_args()
    results = evaluate(args.group, args.junit)
    issues = [f'#{issue}' for issue, failures in results.items() if not failures]
    summary = f'Historical regressions ({args.group}) — {len(issues)}/{len(results)} verified: {", ".join(issues)}'
    print(summary)
    if target := os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(target, 'a', encoding='utf-8') as out:
            print(f'\n{summary}\n', file=out)
    missing = [f'#{issue} {name}' for issue, names in results.items() for name in names]
    if missing:
        raise SystemExit('Missing, duplicate or non-passing regression evidence: ' + ', '.join(missing))


if __name__ == '__main__':
    main()
