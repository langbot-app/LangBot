"""Upload and score BEIR SciFact through an isolated LangBot Core."""

import argparse
import json
import os
from pathlib import Path
from tools.regression.vdb_benchmark_http import (
    CoreHTTP,
)
from tools.regression.vdb_benchmark_public import plan
from tools.regression.vdb_public_run import run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('validate', 'run'))
    parser.add_argument('--profile', required=True, type=Path)
    parser.add_argument('--assets', required=True, type=Path)
    parser.add_argument('--endpoint')
    parser.add_argument('--workspace')
    parser.add_argument('--token-env')
    parser.add_argument('--embedding-model')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--chroma-sqlite', type=Path)
    parser.add_argument('--provenance', type=Path)
    args = parser.parse_args()
    manifest, docs, queries = plan(args.profile, args.assets)
    if args.command == 'validate':
        print(json.dumps(manifest))
        return 0
    if not all((args.endpoint, args.workspace, args.token_env, args.embedding_model, args.output, args.chroma_sqlite)):
        parser.error('Disposable Core endpoint, workspace, token env, model, output and Chroma SQLite are required')
    api = CoreHTTP(
        args.endpoint, args.workspace, os.environ.get(args.token_env), manifest['profile']['request_timeout_seconds']
    )
    provenance = json.loads(args.provenance.read_text()) if args.provenance else None
    return (
        0 if run(manifest, docs, queries, api, args.embedding_model, args.output, args.chroma_sqlite, provenance) else 1
    )


if __name__ == '__main__':
    raise SystemExit(main())
