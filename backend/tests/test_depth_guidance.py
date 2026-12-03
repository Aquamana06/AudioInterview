import asyncio
import json
from unittest.mock import AsyncMock, patch

from backend_test_support import DatabaseTestCase, database
from db.database import get_state, update_state as save_state
from interview.agent import (CONFIG, DEPTH_FIELDS, _depth_guidance, _depth_progress,
                             empty_extraction, initial_state, run_interview_turn, update_state)


RULE_GUIDANCE = (
    "『決まっているから』『ルールだから』など手順の説明で止まっているなら、"
    "その決まりがなぜ大事なのか、現場でどう守られているか、組織として何を大切にしているのかなど方針レベルの源泉を尋ねる。"
)
BACKGROUND_GUIDANCE = "方針やその必要性まで分かっているなら、それを本人が大切にする背景の経験や価値観、仕事や会社への想いを尋ねる。"


class DepthGuidanceTests(DatabaseTestCase):
    def test_facts_accumulate_in_each_category_without_overwriting_or_duplicates(self):
        state = initial_state()
        for field in DEPTH_FIELDS:
            state = update_state(state, {**empty_extraction(), field: [f"{field}の説明"]})
        state = update_state(state, {**empty_extraction(), "reasons": ["reasonsの説明", "新しく説明した理由"]})
        self.assertEqual(state["reasons"], ["reasonsの説明", "新しく説明した理由"])
        for field in DEPTH_FIELDS[1:]:
            self.assertEqual(state[field], [f"{field}の説明"])
        self.assertEqual(_depth_progress(state)["deepest_extracted"], "personal_meanings")
        self.assertIsNone(_depth_progress(state)["next_focus"])
        self.assertTrue(all(initial_state()[field] == [] for field in DEPTH_FIELDS))

    def test_accumulated_reason_survives_history_truncation_and_database_reload(self):
        session_id = self.add_session()
        reason = "サンプリングの樹脂は危険なものもあるので、手順通りにやる"
        state = initial_state()
        with patch.dict(CONFIG["history"], {"known_facts": 1}):
            state = update_state(state, {**empty_extraction(), "target_work": "樹脂のサンプリング", "reasons": [reason]})
            state = update_state(state, {**empty_extraction(), "practices": ["容器を片付ける"]})
        self.assertNotIn(f"理由: {reason}", state["known_facts"])
        with database() as connection:
            save_state(connection, session_id, state, "running")
        with database() as connection:
            restored = get_state(connection, session_id)["state"]
        restored = update_state(restored, {**empty_extraction(), "sources": ["職場の安全教育で確認手順を教わった"]})
        self.assertEqual(restored["reasons"], [reason])
        self.assertEqual(restored["sources"], ["職場の安全教育で確認手順を教わった"])
        self.assertEqual(_depth_progress(restored)["deepest_extracted"], "sources")

    def test_legacy_state_recovers_categories_from_saved_known_facts(self):
        state = initial_state()
        for field in DEPTH_FIELDS:
            del state[field]
        state["known_facts"] = ["理由: 事故を防ぐため", "源泉: 職場の安全教育で教わった", "価値観: 仲間の安全を優先したい"]
        state = update_state(state, empty_extraction())
        self.assertEqual(state["reasons"], ["事故を防ぐため"])
        self.assertEqual(state["sources"], ["職場の安全教育で教わった"])
        self.assertEqual(state["values"], ["仲間の安全を優先したい"])
        self.assertEqual(state["personal_meanings"], [])

    def test_guidance_selects_the_next_stage_from_the_deepest_accumulated_category(self):
        state = initial_state()
        state["target_work"] = "樹脂のサンプリング"
        for field, expected, excluded, next_field in (
            ("reasons", RULE_GUIDANCE, BACKGROUND_GUIDANCE, "sources"),
            ("sources", BACKGROUND_GUIDANCE, RULE_GUIDANCE, "values"),
            ("values", BACKGROUND_GUIDANCE, RULE_GUIDANCE, "personal_meanings"),
        ):
            state[field] = [f"{field}の説明"]
            with self.subTest(deepest=field):
                guide = _depth_guidance(state)
                self.assertIn("今回の対象業務『樹脂のサンプリング』について", guide)
                self.assertIn(expected, guide)
                self.assertNotIn(excluded, guide)
                self.assertEqual(_depth_progress(state)["deepest_extracted"], field)
                self.assertEqual(_depth_progress(state)["next_focus"], next_field)
        state["personal_meanings"] = ["過去の事故の経験から仲間が帰宅できることを大切にしている"]
        self.assertIn("同じ背景を追及しない", _depth_guidance(state))

    def test_generation_receives_accumulated_categories_and_the_selected_guidance(self):
        state = initial_state()
        state.update(target_work="樹脂のサンプリング", practice_covered=True)
        state["task_coverage_by_fram"] = {key: 0.1 for key in state["task_coverage_by_fram"]}
        state["reasons"] = ["サンプリングの樹脂は危険なものもあるので、手順通りにやる"]
        for new_info, expected, stage in (
            ({}, RULE_GUIDANCE, "reasons"),
            ({"sources": ["職場の安全教育で教わった"]}, BACKGROUND_GUIDANCE, "sources"),
            ({}, BACKGROUND_GUIDANCE, "sources"),
        ):
            info = {**empty_extraction(), **new_info}
            with patch("interview.agent.configured", return_value=True), \
                 patch("interview.agent.complete", AsyncMock(return_value="その手順をどう教わったのですか？")) as generate:
                result = asyncio.run(run_interview_turn(state, "今回の回答", [], "ja", extracted=info))
            state = result["state"]
            self.assertIn(expected, result["guide"]["guidance"])
            progress = json.loads(generate.call_args.args[0].split("【今回のセッションで累積した深さの抽出状況】\n", 1)[1].splitlines()[0])
            self.assertEqual(progress["deepest_extracted"], stage)
            self.assertEqual(progress["reasons"], state["reasons"])
            self.assertEqual(progress["values"], [])
            self.assertEqual(progress["personal_meanings"], [])
            # Current-turn extraction must stay separate from accumulated facts.
            self.assertEqual(result["extracted"]["reasons"], [])

    def test_no_depth_information_starts_with_reasons_instead_of_assuming_a_policy(self):
        progress = _depth_progress(initial_state())
        self.assertIsNone(progress["deepest_extracted"])
        self.assertEqual(progress["next_focus"], "reasons")
        self.assertNotIn(RULE_GUIDANCE, _depth_guidance(initial_state()))
        self.assertNotIn(BACKGROUND_GUIDANCE, _depth_guidance(initial_state()))
