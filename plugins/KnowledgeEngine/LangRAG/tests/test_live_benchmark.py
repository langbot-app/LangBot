from benchmarks.compare_live import grade


def test_grounded_answer_requires_a_matching_passage_in_the_cited_document():
    question = {
        "facts": [
            {
                "document": "commands",
                "evidence": ["删除最后一轮问答", "删除最后一轮完整问答"],
                "aliases": ["/undo"],
            }
        ]
    }
    passages = [
        {"document": "slack", "text": "删除最后一轮问答"},
        {"document": "commands", "text": "使用 `/undo` 删除最后一轮完整问答。"},
    ]
    prediction = {"answer": "使用 /undo。", "insufficient": False, "sources": [1]}
    assert grade(question, passages, prediction)["answer_correct"]
    assert not grade(question, passages, prediction)["grounded_correct"]
    prediction["sources"] = [2]
    assert grade(question, passages, prediction)["grounded_correct"]


def test_unanswerable_is_scored_separately_from_recall():
    prediction = {"answer": "资料未说明。", "insufficient": True, "sources": []}
    assert grade({"facts": []}, [], prediction) == {"abstained": True}
    prediction["insufficient"] = False
    assert grade({"facts": []}, [], prediction) == {"abstained": False}
