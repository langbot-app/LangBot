"""Measure bounded raw Artifact upload and RAG indexing on an owned local Core."""

import argparse
import os
from pathlib import Path
from tools.regression.vdb_benchmark_http import (
    CoreHTTP,
    checked_id,
)
from tools.regression.vdb_upload import load_profile, run


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('validate', 'run'))
    parser.add_argument('--profile', type=Path, required=True)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--endpoint')
    parser.add_argument('--workspace')
    parser.add_argument('--token-env')
    parser.add_argument('--embedding-model')
    parser.add_argument('--chroma-sqlite', type=Path)
    parser.add_argument('--public-corpus-manifest', type=Path)
    args = parser.parse_args(argv)
    try:
        profile = load_profile(args.profile)
        if args.command == 'validate':
            return 0
        if not all(
            (
                args.output,
                args.endpoint,
                args.workspace,
                args.token_env,
                args.embedding_model,
                args.chroma_sqlite,
                args.public_corpus_manifest,
            )
        ):
            parser.error(
                'run requires endpoint, workspace, token-env, embedding-model, chroma-sqlite, public-corpus-manifest and output'
            )
        api = CoreHTTP(args.endpoint, args.workspace, os.environ.get(args.token_env), 45)
        return (
            0
            if run(
                profile,
                api,
                checked_id(args.embedding_model),
                args.output,
                args.chroma_sqlite,
                args.public_corpus_manifest,
            )
            else 1
        )
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f'Upload-memory benchmark failed: {exc}\n')


if __name__ == '__main__':
    raise SystemExit(main())
