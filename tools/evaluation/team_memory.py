"""Frozen synthetic Agent Team project-memory calibration, scored without a judge.

Only the Writer gets the ordered history. Readers get a question in a fresh
card in its target project. Keep reference answers in the evaluator.
"""

from __future__ import annotations

import json
from pathlib import Path

from .locomo import digest


DATASET = Path(__file__).parent / 'datasets' / 'team_memory_v1.json'
DATASET_SHA256 = 'ee7a43974c80be5a1ed2cbd76944d50cb1c38517008fa38bbce354ee8cdef439'


def plan() -> dict:
    """Load all three cases in fixed order and detect drift in inputs or gold."""
    data = json.loads(DATASET.read_text(encoding='utf-8'))
    if digest(data) != DATASET_SHA256:
        raise ValueError('Team memory dataset differs from the pinned v1 fixture')
    references = data.pop('references')
    questions = [{**row, 'reference_answer': references[row['id']]} for row in data['questions']]
    return {
        **data,
        'questions': questions,
        'dataset_sha256': DATASET_SHA256,
        'question_set_sha256': digest(questions),
    }


def score(question: dict, answer: str) -> bool:
    """Require the entire code or UNKNOWN, preserving case and punctuation."""
    return isinstance(answer, str) and answer.strip() == question['reference_answer']
