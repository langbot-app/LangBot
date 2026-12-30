"""Loopback-only, fixed-model embedding service for isolated LangBot and PowerContext."""

import hashlib
import json
import pathlib
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import onnxruntime as ort
from chromadb.utils.embedding_functions.onnx_mini_lm_l6_v2 import ONNXMiniLM_L6_V2

root = pathlib.Path.cwd()


def serve():
    model = ONNXMiniLM_L6_V2(preferred_providers=['CPUExecutionProvider'])
    assert (model.DOWNLOAD_PATH / 'onnx/model.onnx').is_file()
    options = ort.SessionOptions()
    options.intra_op_num_threads = 4
    options.inter_op_num_threads = 1
    options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    model.model = ort.InferenceSession(
        str(model.DOWNLOAD_PATH / 'onnx/model.onnx'), sess_options=options, providers=['CPUExecutionProvider']
    )
    probe = model(['local embedding self-check', 'local embedding self-check'])
    assert len(probe[0]) == 384 and np.allclose(probe[0], probe[1]) and abs(np.linalg.norm(probe[0]) - 1) < 1e-5
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            started = time.perf_counter()
            try:
                if self.path not in ('/ltm/v1/embeddings', '/pc/v1/embeddings'):
                    raise ValueError('Unknown endpoint')
                length = int(self.headers.get('Content-Length', 0))
                if not 0 < length <= 2**20:
                    raise ValueError('Invalid request size')
                body = json.loads(self.rfile.read(length))
                if body.get('model') != 'all-MiniLM-L6-v2':
                    raise ValueError('Unsupported model')
                texts = body.get('input')
                if isinstance(texts, str):
                    texts = [texts]
                if (
                    not isinstance(texts, list)
                    or not 0 < len(texts) <= 256
                    or not all(isinstance(x, str) for x in texts)
                ):
                    raise ValueError('Invalid input')
                with lock:
                    vectors = model(texts)
                response = {
                    'object': 'list',
                    'model': 'all-MiniLM-L6-v2',
                    'data': [
                        {'object': 'embedding', 'index': i, 'embedding': v.tolist()} for i, v in enumerate(vectors)
                    ],
                }
                with (root / 'embedding-calls.jsonl').open('a') as f:
                    f.write(
                        json.dumps(
                            {
                                'time': time.time(),
                                'client': self.path.split('/')[1],
                                'sha256': [hashlib.sha256(t.encode()).hexdigest() for t in texts],
                                'norms': [round(float(np.linalg.norm(v)), 5) for v in vectors],
                                'dimensions': len(vectors[0]),
                                'texts': len(texts),
                                'seconds': time.perf_counter() - started,
                            }
                        )
                        + '\n'
                    )
                self.send_response(200)
            except Exception as e:
                print('embedding failed', type(e).__name__, flush=True)
                response = {'error': {'message': 'invalid embedding request', 'type': 'embedding_error'}}
                self.send_response(400)
            payload = json.dumps(response).encode()
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    print('Local ONNX ready: dimension=384, normalized=true, intra_threads=4, inter_threads=1', flush=True)
    ThreadingHTTPServer(('127.0.0.1', 15989), Handler).serve_forever()


if __name__ == '__main__':
    serve()
