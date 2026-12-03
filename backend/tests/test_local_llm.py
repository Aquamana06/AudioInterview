"""Run without downloading model weights: python3 -m unittest discover -s backend/tests."""

import asyncio
import importlib.util
import os
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class LocalLLMTests(unittest.TestCase):
    def setUp(self):
        self.settings = types.ModuleType('api.settings')
        self.settings.setting = lambda name, default='': os.getenv(name, default)
        self.modules = patch.dict(sys.modules, {
            'api.settings': self.settings,
        })
        self.modules.start()
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.modules.stop)
        self.addCleanup(self.env.stop)

    def test_local_configuration(self):
        client = load('client_under_test', 'llm/client.py')
        self.assertEqual(client.status()['provider'], 'local')
        self.assertTrue(client.configured())
        self.assertEqual(client.status()['textModel'], 'google/gemma-4-31B-it')
        self.assertFalse(client.status()['ready'])
        os.environ['LOCAL_LLM_MODEL'] = ''
        self.assertFalse(client.configured())

    def test_json_prompt_and_async_dispatch(self):
        client = load('client_under_test', 'llm/client.py')
        generate = MagicMock(return_value='{"answer": "ok"}')
        schema = {'type': 'object', 'properties': {'answer': {'type': 'string'}}}
        with patch.dict(sys.modules, {'llm.local_transformers': types.SimpleNamespace(generate=generate)}):
            result = asyncio.run(client.complete_json('質問', schema))
        self.assertEqual(result, {'answer': 'ok'})
        self.assertIn('"type": "object"', generate.call_args.args[0])
        self.assertEqual(generate.call_args.args[1], 'google/gemma-4-31B-it')
        self.assertTrue(generate.call_args.kwargs['json_output'])

    def test_json_allows_a_complete_markdown_fence_but_does_not_repair_truncated_data(self):
        client = load('client_under_test', 'llm/client.py')
        schema = {'type': 'object'}
        with patch.object(client, 'complete', new_callable=AsyncMock) as complete:
            complete.return_value = '```json\n{"summary":"保存できます"}\n```'
            self.assertEqual(asyncio.run(client.complete_json('質問', schema)), {'summary': '保存できます'})
            complete.return_value = '{"summary": "途中'
            with self.assertRaisesRegex(RuntimeError, r'line=1, column=\d+, position=\d+, output_chars='):
                asyncio.run(client.complete_json('質問', schema))

    def test_json_generation_has_a_separate_output_limit_and_no_sampling(self):
        local = load('local_under_test', 'llm/local_transformers.py')
        local._model = MagicMock()
        local._model_id = 'test/model'
        local._processor = MagicMock()
        local._processor.apply_chat_template.return_value.to.return_value.__getitem__.return_value.shape = (1, 3)
        local._model.generate.return_value = [[1, 2, 3, 4]]
        local._processor.decode.return_value = '{}'
        with patch.dict(sys.modules, {'torch': MagicMock(), 'transformers': MagicMock()}):
            self.assertEqual(local.generate('要約', 'test/model', json_output=True), '{}')
            generation = local._model.generate.call_args.kwargs
            self.assertEqual(generation['max_new_tokens'], 4096)
            self.assertFalse(generation['do_sample'])
            self.assertNotIn('temperature', generation)
            local.generate('質問', 'test/model')
            self.assertEqual(local._model.generate.call_args.kwargs['max_new_tokens'], 2048)
            self.assertTrue(local._model.generate.call_args.kwargs['do_sample'])

    def test_generation_reports_a_reached_output_limit(self):
        local = load('local_under_test', 'llm/local_transformers.py')
        local._model = MagicMock()
        local._model_id = 'test/model'
        local._processor = MagicMock()
        local._processor.apply_chat_template.return_value.to.return_value.__getitem__.return_value.shape = (1, 3)
        local._model.generate.return_value = [[1, 2, 3, 4, 5]]
        local._processor.decode.return_value = '{'
        with patch.dict(sys.modules, {'torch': MagicMock(), 'transformers': MagicMock()}), \
             patch.dict(os.environ, {'LOCAL_LLM_JSON_MAX_NEW_TOKENS': '2'}), \
             self.assertLogs('audiointerview', level='WARNING') as logs:
            local.generate('要約', 'test/model', json_output=True)
        self.assertIn('max_new_tokens=2', logs.output[0])
        self.assertIn('json_output=True', logs.output[0])

    def test_muse_returns_only_the_user_response_for_text_and_json(self):
        local = load('local_under_test', 'llm/local_transformers.py')
        local._model = MagicMock()
        local._model.config.model_type = 'muse_glimmer'
        local._model_id = 'meta-models/Muse-Glimmer-30B'
        local._processor = MagicMock()
        local._processor.apply_chat_template.return_value.to.return_value.__getitem__.return_value.shape = (1, 3)
        local._model.generate.return_value = [[1, 2, 3, 4]]
        for output, expected, json_output in (
            (' to=user<|message|>担当業務を教えてください。<|eot|>', '担当業務を教えてください。', False),
            (' to=self<|message|>private reasoning<|eom|><|start|>assistant to=user<|message|>{"role":"設備担当"}<|eot|>', '{"role":"設備担当"}', True),
        ):
            with self.subTest(json_output=json_output), \
                 patch.dict(sys.modules, {'torch': MagicMock(), 'transformers': MagicMock()}), \
                 patch.dict(local.CONFIG, {'chat_template_kwargs': {'reasoning_strength': 'low'}}):
                local._processor.decode.return_value = output
                self.assertEqual(local.generate('質問', local._model_id, json_output=json_output), expected)
                local._processor.decode.assert_called_with([4], skip_special_tokens=False)
        self.assertEqual(local._processor.apply_chat_template.call_args.kwargs['reasoning_strength'], 'low')

    def test_gemma_returns_parsed_content_for_text_and_json(self):
        local = load('local_under_test', 'llm/local_transformers.py')
        local._model = MagicMock()
        local._model.config.model_type = 'gemma4'
        local._model_id = 'google/gemma-4-31B-it'
        local._processor = MagicMock()
        inputs = local._processor.apply_chat_template.return_value.to.return_value
        inputs.__getitem__.return_value.shape = (1, 3)
        local._model.generate.return_value = [[1, 2, 3, 4]]
        for content, json_output in (('担当業務を教えてください。', False), ('{"role":"設備担当"}', True)):
            with self.subTest(json_output=json_output), \
                 patch.dict(sys.modules, {'torch': MagicMock(), 'transformers': MagicMock()}):
                local._processor.parse_response.return_value = {'content': content, 'thinking': 'private reasoning'}
                self.assertEqual(local.generate('質問', local._model_id, json_output=json_output), content)
                local._processor.parse_response.assert_called_with([4], prefix=inputs['input_ids'][0])
        self.assertFalse(local._processor.apply_chat_template.call_args.kwargs['enable_thinking'])
        self.assertNotIn('reasoning_strength', local._processor.apply_chat_template.call_args.kwargs)

    def test_gemma_rejects_reasoning_without_content_but_can_warm_up(self):
        local = load('local_under_test', 'llm/local_transformers.py')
        local._model = MagicMock()
        local._model.device = 'cpu'
        local._model.config.model_type = 'gemma4'
        local._model_id = 'google/gemma-4-31B-it'
        local._processor = MagicMock()
        local._processor.apply_chat_template.return_value.to.return_value.__getitem__.return_value.shape = (1, 3)
        local._model.generate.return_value = [[1, 2, 3, 4]]
        local._processor.parse_response.return_value = {'content': None, 'thinking': 'private reasoning'}
        with patch.dict(sys.modules, {'torch': MagicMock(), 'transformers': MagicMock()}):
            with self.assertRaisesRegex(RuntimeError, 'Gemma 4 did not generate a response'):
                local.generate('質問', local._model_id)
            local.warmup(local._model_id)
            self.assertTrue(local.is_ready(local._model_id))

    def test_muse_rejects_reasoning_without_a_user_response_but_can_warm_up(self):
        local = load('local_under_test', 'llm/local_transformers.py')
        local._model = MagicMock()
        local._model.device = 'cpu'
        local._model.config.model_type = 'muse_glimmer'
        local._model_id = 'meta-models/Muse-Glimmer-30B'
        local._processor = MagicMock()
        local._processor.apply_chat_template.return_value.to.return_value.__getitem__.return_value.shape = (1, 3)
        local._model.generate.return_value = [[1, 2, 3, 4]]
        local._processor.decode.return_value = ' to=self<|message|>private reasoning'
        with patch.dict(sys.modules, {'torch': MagicMock(), 'transformers': MagicMock()}):
            with self.assertRaisesRegex(RuntimeError, 'did not generate a response to the user'):
                local.generate('質問', local._model_id)
            local.warmup(local._model_id)
            self.assertTrue(local.is_ready(local._model_id))

    def test_cuda_is_required_for_gpu_configuration(self):
        local = load('local_under_test', 'llm/local_transformers.py')
        torch = MagicMock()
        torch.cuda.is_available.return_value = False
        with patch.dict(sys.modules, {'torch': torch, 'transformers': MagicMock()}):
            with self.assertRaisesRegex(RuntimeError, 'CUDA is required'):
                local.generate('質問', 'meta-models/Muse-Glimmer-30B')

    def test_input_token_limit_prevents_unbounded_gpu_memory_use(self):
        local = load('local_under_test', 'llm/local_transformers.py')
        local._model = MagicMock()
        local._model_id = 'meta-models/Muse-Glimmer-30B'
        local._processor = MagicMock()
        inputs = local._processor.apply_chat_template.return_value.to.return_value
        inputs.__getitem__.return_value.shape = (1, local.CONFIG['max_input_tokens'] + 1)
        with patch.dict(sys.modules, {'torch': MagicMock(), 'transformers': MagicMock()}):
            with self.assertRaisesRegex(ValueError, 'max_input_tokens'):
                local.generate('長い質問', local._model_id)
        local._model.generate.assert_not_called()

    def test_generation_caches_model_and_decodes_only_new_tokens(self):
        local = load('local_under_test', 'llm/local_transformers.py')
        processor = MagicMock()
        model = MagicMock()
        inputs = MagicMock()
        inputs.__getitem__.return_value.shape = (1, 3)
        processor.apply_chat_template.return_value.to.return_value = inputs
        model.generate.return_value = [[1, 2, 3, 4, 5]]
        processor.decode.return_value = ' 応答 '
        transformers = types.SimpleNamespace(
            AutoProcessor=MagicMock(), AutoModelForMultimodalLM=MagicMock(),
            BitsAndBytesConfig=MagicMock(),
        )
        transformers.AutoProcessor.from_pretrained.return_value = processor
        transformers.AutoModelForMultimodalLM.from_pretrained.return_value = model
        with patch.dict(sys.modules, {'torch': MagicMock(), 'transformers': transformers}):
            self.assertEqual(local.generate('質問', 'google/gemma-4-31B-it'), '応答')
            local.generate('次の質問', 'google/gemma-4-31B-it')
            with self.assertRaises(RuntimeError):
                local.generate('質問', 'another-model')
        transformers.AutoModelForMultimodalLM.from_pretrained.assert_called_once_with(
            'google/gemma-4-31B-it', device_map='cuda:0', dtype='bfloat16',
            quantization_config=transformers.BitsAndBytesConfig.return_value,
        )
        self.assertTrue(transformers.BitsAndBytesConfig.call_args.kwargs['load_in_4bit'])
        self.assertEqual(transformers.BitsAndBytesConfig.call_args.kwargs['bnb_4bit_quant_type'], 'nf4')
        processor.decode.assert_called_with([4, 5], skip_special_tokens=True)
        self.assertFalse(processor.apply_chat_template.call_args.kwargs['enable_thinking'])
        self.assertNotIn('reasoning_strength', processor.apply_chat_template.call_args.kwargs)
        self.assertEqual(model.generate.call_args.kwargs['max_new_tokens'], 2048)

    def test_warmup_is_idempotent_and_requests_reuse_the_warmed_model(self):
        local = load('local_under_test', 'llm/local_transformers.py')
        local._model = MagicMock()
        local._model.device = 'cuda:0'
        local._model_id = 'test/model'
        local._processor = MagicMock()
        local._processor.apply_chat_template.return_value.to.return_value.__getitem__.return_value.shape = (1, 3)
        local._model.generate.return_value = [[1, 2, 3, 4]]
        local._processor.decode.return_value = 'ok'
        torch = MagicMock()
        self.assertFalse(local.is_ready('test/model'))
        with patch.dict(sys.modules, {'torch': torch, 'transformers': MagicMock()}):
            local.warmup('test/model')
            self.assertTrue(local.is_ready('test/model'))
            self.assertFalse(local.is_ready('another-model'))
            local.warmup('test/model')
            self.assertEqual(local._model.generate.call_count, 1)
            self.assertEqual(local._model.generate.call_args.kwargs['max_new_tokens'], 2)
            self.assertEqual(local._model.generate.call_args.kwargs['min_new_tokens'], 2)
            self.assertFalse(local._model.generate.call_args.kwargs['do_sample'])
            torch.cuda.synchronize.assert_called_once_with('cuda:0')
            self.assertEqual(local.generate('質問', 'test/model'), 'ok')
        self.assertEqual(local._model.generate.call_count, 2)

    def test_failed_warmup_remains_retryable(self):
        local = load('local_under_test', 'llm/local_transformers.py')
        with patch.object(local, '_generate', side_effect=[RuntimeError('out of memory'), 'ok']) as generate, \
             patch.dict(sys.modules, {'torch': MagicMock()}):
            with self.assertRaisesRegex(RuntimeError, 'out of memory'):
                local.warmup('test/model')
            self.assertFalse(local._warmed_up)
            local._model = MagicMock(device='cpu')
            local.warmup('test/model')
        self.assertEqual(generate.call_count, 2)
        self.assertTrue(local._warmed_up)


if __name__ == '__main__':
    unittest.main()
