"""Private CPU MiniLM embedding endpoint used by the public RAG workload."""

import argparse
from http.server import ThreadingHTTPServer
from pathlib import Path
from tools.capabilities.vdb_benchmark_minilm import MiniLM, handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--assets', type=Path, required=True)
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--threads', type=int, choices=range(1, 5), default=1)
    args = parser.parse_args()
    model = MiniLM(args.assets, args.threads)
    model.embed(['warm the ONNX model before opening the port'])
    with ThreadingHTTPServer(('127.0.0.1', args.port), handler(model)) as server:
        server.serve_forever()


if __name__ == '__main__':
    main()
