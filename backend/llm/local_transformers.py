"""Resident, serialized local inference, warmed before the API accepts requests."""

import logging
import re
from threading import Lock
from typing import Any

from api.settings import setting
from config import load_config


CONFIG = load_config("llm")


_lock = Lock()
_processor: Any = None
_model: Any = None
_model_id: str | None = None
_warmed_up = False


def _load_model(model_id: str) -> None:
    """Called with _lock held, including during startup."""
    global _processor, _model, _model_id

    import torch
    from transformers import AutoProcessor, AutoModelForMultimodalLM, BitsAndBytesConfig

    if str(CONFIG["device_map"]).startswith("cuda") and not torch.cuda.is_available():
        raise RuntimeError("CUDA is required by llm/config.yaml but is unavailable")

    if _model is None:
        options = {"device_map": CONFIG["device_map"], "dtype": CONFIG["dtype"]}
        if quantization := CONFIG.get("quantization"):
            options["quantization_config"] = BitsAndBytesConfig(
                **quantization, bnb_4bit_compute_dtype=getattr(torch, CONFIG["dtype"]),
            )
        processor = AutoProcessor.from_pretrained(model_id)
        model = AutoModelForMultimodalLM.from_pretrained(model_id, **options)
        model.eval()
        _processor, _model, _model_id = processor, model, model_id
    elif _model_id != model_id:
        raise RuntimeError("Restart the backend after changing the local LLM model")


def _generate(prompt: str, model_id: str, *, warming: bool = False, json_output: bool = False) -> str:
    import torch

    _load_model(model_id)
    messages = [{"role": "user", "content": [{"type": "text", "text": prompt}]}]
    inputs = _processor.apply_chat_template(
        messages,
        add_generation_prompt=True,
        tokenize=True,
        return_dict=True,
        return_tensors="pt",
        **CONFIG.get("chat_template_kwargs", {}),
    ).to(_model.device)
    if inputs["input_ids"].shape[-1] > CONFIG["max_input_tokens"]:
        raise ValueError("Prompt exceeds max_input_tokens in llm/config.yaml")
    generation = {**CONFIG["generation"], **(CONFIG.get("json_generation", {}) if json_output else {})}
    max_tokens = setting("LOCAL_LLM_MAX_NEW_TOKENS", str(generation["max_new_tokens"]))
    if json_output:
        max_tokens = setting("LOCAL_LLM_JSON_MAX_NEW_TOKENS", max_tokens)
    generation["max_new_tokens"] = int(max_tokens)
    if not generation.get("do_sample", False):
        for key in ("temperature", "top_p", "top_k"):
            generation.pop(key, None)
    if warming:
        # Two tokens exercise both prefill and cached autoregressive decoding.
        generation = {"max_new_tokens": 2, "min_new_tokens": 2, "do_sample": False}
    with torch.inference_mode():
        outputs = _model.generate(**inputs, **generation)
    generated_ids = outputs[0][inputs["input_ids"].shape[-1]:]
    if not warming and len(generated_ids) >= generation["max_new_tokens"]:
        logging.getLogger("audiointerview").warning(
            "[llm] Output reached max_new_tokens=%s (json_output=%s); the response may be truncated",
            generation["max_new_tokens"], json_output,
        )
    if not warming and _model.config.model_type == "gemma4":
        # Preserve channel markers while parsing so thinking cannot enter text/JSON.
        parsed = _processor.parse_response(generated_ids, prefix=inputs["input_ids"][0])
        content = parsed.get("content")
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("Gemma 4 did not generate a response within the output limit")
        return content.strip()
    if not warming and _model.config.model_type == "muse_glimmer":
        # Muse emits ATEM recipients, including private reasoning to=self.
        # Keep the protocol tokens until we have selected the user response.
        raw = _processor.decode(generated_ids, skip_special_tokens=False)
        response = re.search(
            r"(?:\A\s*|<\|start\|>assistant\s+)to=user<\|message\|>"
            r"(.*?)(?:<\|eot\|>|<\|eom\|>|<\|start\|>|<\|end_of_text\|>|\Z)",
            raw, re.DOTALL,
        )
        if response is None or not response[1].strip():
            raise RuntimeError("Muse Glimmer did not generate a response to the user within the output limit")
        return response[1].strip()
    return _processor.decode(generated_ids, skip_special_tokens=True).strip()


def warmup(model_id: str) -> None:
    global _warmed_up
    with _lock:
        if _warmed_up and _model_id == model_id:
            return
        _generate("こんにちは", model_id, warming=True)
        import torch

        if str(_model.device).startswith("cuda"):
            torch.cuda.synchronize(_model.device)
        _warmed_up = True


def generate(prompt: str, model_id: str, *, json_output: bool = False) -> str:
    # Startup and requests share the same model and lock across event loops.
    with _lock:
        return _generate(prompt, model_id, json_output=json_output)


def is_ready(model_id: str) -> bool:
    return _warmed_up and _model_id == model_id
