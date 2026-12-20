from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.evaluation import team_memory
from tools.evaluation.locomo import digest


class TeamMemoryTests(unittest.TestCase):
    def test_fixed_plan_and_project_boundary(self) -> None:
        plan = team_memory.plan()
        self.assertEqual(plan, team_memory.plan())
        self.assertEqual(plan['schema'], 'langbot.team-memory.v1')
        self.assertEqual(plan['seed'], 42)
        self.assertEqual(plan['history_project'], 'Alpha')
        questions = plan['questions']
        self.assertEqual(plan['question_set_sha256'], digest(questions))
        self.assertEqual([q['id'] for q in questions], ['alpha-spring', 'alpha-winter', 'beta-spring'])
        self.assertEqual([q['project'] for q in questions], ['Alpha', 'Alpha', 'Beta'])
        spring, winter, other = questions
        self.assertEqual(other['question'], spring['question'])
        self.assertEqual(other['reference_answer'], 'UNKNOWN')
        self.assertNotEqual(spring['reference_answer'], winter['reference_answer'])
        self.assertEqual(len(plan['history']), 2)
        for fact, row in zip(plan['history'], [spring, winter]):
            self.assertTrue(fact.startswith('Writer reports'))
            self.assertTrue(fact.endswith(row['reference_answer']))
            for q in questions:
                self.assertNotIn(row['reference_answer'], q['question'])

    def test_only_surrounding_whitespace_is_ignored(self) -> None:
        spring, winter, other = team_memory.plan()['questions']
        code = spring['reference_answer']
        self.assertTrue(team_memory.score(spring, f'  {code}\n'))
        self.assertTrue(team_memory.score(other, 'UNKNOWN'))
        self.assertFalse(team_memory.score(other, code))
        self.assertFalse(team_memory.score(winter, code))
        for answer in ('', 'UNKNOWN', code.lower(), code.replace('-', ''), code + '.', 'It is ' + code):
            with self.subTest(answer=answer):
                self.assertFalse(team_memory.score(spring, answer))

    def test_changed_history_questions_or_gold_are_rejected(self) -> None:
        raw = team_memory.DATASET.read_text(encoding='utf-8')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'dataset.json'
            for key in ('history', 'questions', 'references'):
                with self.subTest(key=key), patch.object(team_memory, 'DATASET', path):
                    data = json.loads(raw)
                    data[key].clear()
                    path.write_text(json.dumps(data), encoding='utf-8')
                    with self.assertRaisesRegex(ValueError, 'pinned v1'):
                        team_memory.plan()
