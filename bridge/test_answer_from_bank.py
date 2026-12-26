"""Checks bridge.answer_from_bank: a bank-backed essay is answered, and a question with
options, an already-answered one, or one without a bank row is left alone.
Run: python bridge/test_answer_from_bank.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bridge as B  # noqa: E402

rows = {"anything_else": {"id": "anything_else", "answer": "Saved text."}}
B.bank_mod.resolve = lambda key, company=None: rows.get(key)
touched = []
B.bank_mod.touch = lambda _id: touched.append(_id) or True

rec = {"company": "Acme", "questions": [
    {"id": "a", "answer_key": "anything_else", "answer": None},
    {"id": "b", "answer_key": "anything_else", "answer": None, "options": ["Yes", "No"]},
    {"id": "c", "answer_key": "anything_else", "answer": "mine"},
    {"id": "d", "answer_key": "why_company", "answer": None},
    {"id": "e", "answer": None},
]}
n = B.answer_from_bank(rec)
got = {q["id"]: q["answer"] for q in rec["questions"]}
checks = [
    n == 1,
    got == {"a": "Saved text.", "b": None, "c": "mine", "d": None, "e": None},
    rec["questions"][0]["answer_source"] == "bank:anything_else",
    touched == ["anything_else"],
]
print(f"answer_from_bank: {sum(checks)}/{len(checks)} checks passed")
sys.exit(0 if all(checks) else 1)
