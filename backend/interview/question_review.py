"""Final wording check after interview question generation."""

from llm.client import complete, configured
from interview.diagnostics import logger


async def review_question(question: str, user_input: str) -> str:
    if not configured():
        return question
    prompt = f"""質問の最終確認です。意味が不明・複雑・「守りたかったものは何ですか」のように抽象的で答えにくい場合だけ、質問の狙いを保ち、言い回しをわかりやすくした表現に直してください。問題なければ変更せず、元の言語で本文だけ返してください。
直前の回答: {user_input}
確認する文: {question}"""
    try:
        reviewed = (await complete(prompt)).strip()
        if reviewed:
            return reviewed
    except Exception:
        logger.warning("[question_review] 最終確認に失敗したため生成済みの質問を使用します", exc_info=True)
    return question
