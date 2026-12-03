import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import backend_test_support
from interview.question_review import review_question


class QuestionReviewTests(unittest.TestCase):
    def test_replaces_an_abstract_question_with_the_reviewed_wording(self):
        draft = "そのとき守りたかったものは何ですか？"
        final = "そのとき、何が気になっていましたか？"
        answer = "オイルが流れていたので足を止めました"
        with patch("interview.question_review.configured", return_value=True), \
             patch("interview.question_review.complete", AsyncMock(return_value=final)) as generate:
            self.assertEqual(asyncio.run(review_question(draft, answer)), final)
        prompt = generate.call_args.args[0]
        self.assertIn(answer, prompt)
        self.assertIn(draft, prompt)

    def test_keeps_a_clear_question_unchanged(self):
        question = "その後はどうしましたか？"
        with patch("interview.question_review.configured", return_value=True), \
             patch("interview.question_review.complete", AsyncMock(return_value=question)):
            self.assertEqual(asyncio.run(review_question(question, "漏れを見つけました")), question)

    def test_empty_or_failed_review_keeps_the_generated_question(self):
        question = "その後はどうしましたか？"
        with patch("interview.question_review.configured", return_value=True), \
             patch("interview.question_review.complete", AsyncMock(side_effect=["  ", RuntimeError("failed")])), \
             self.assertLogs("audiointerview", level="WARNING"):
            self.assertEqual(asyncio.run(review_question(question, "回答")), question)
            self.assertEqual(asyncio.run(review_question(question, "回答")), question)

    def test_without_a_model_no_review_is_attempted(self):
        with patch("interview.question_review.configured", return_value=False), \
             patch("interview.question_review.complete", AsyncMock()) as generate:
            self.assertEqual(asyncio.run(review_question("質問", "回答")), "質問")
        generate.assert_not_awaited()
