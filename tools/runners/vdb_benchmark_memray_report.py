"""Summarize owned Core native allocations without exporting raw traces."""

import argparse
import json
from pathlib import Path
from tools.capabilities.vdb_benchmark_memray_report import summarize


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, required=True, help='Owned Memray native trace')
    parser.add_argument('--output', type=Path, required=True, help='New JSON file outside the checkout')
    args = parser.parse_args()
    try:
        from memray import FileReader
    except ImportError:
        parser.error('install the optional QA dependency memray before reading a trace')
    reader = FileReader(str(args.input))
    if not reader.metadata.has_native_traces:
        parser.error('capture the Core trace with Memray --native for stack attribution')
    report = summarize(
        reader.get_high_watermark_allocation_records(),
        expected_peak_bytes=reader.metadata.peak_memory,
    )
    with args.output.open('x', encoding='utf-8') as output:
        json.dump(report, output, indent=2)
        output.write('\n')


if __name__ == '__main__':
    main()
