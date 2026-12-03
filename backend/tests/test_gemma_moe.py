"""Verify expert routing matches Gemma before applying lossy quantization."""

import unittest
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import torch
    from transformers import Gemma4Config, Gemma4ForConditionalGeneration
    from transformers.models.gemma4.configuration_gemma4 import Gemma4TextConfig
    from transformers.models.gemma4.modeling_gemma4 import Gemma4TextExperts
    from llm.gemma_moe import SequentialGemma4Experts, Gemma4NF4ForConditionalGeneration
except ImportError:
    torch = None


@unittest.skipIf(torch is None, 'Optional local ML dependencies are not installed')
class GemmaExpertTests(unittest.TestCase):
    def test_expert_conversion_preserves_routing_and_weights(self):
        config = Gemma4TextConfig(
            hidden_size=16, moe_intermediate_size=8, num_experts=4, top_k_experts=2,
        )
        packed = Gemma4TextExperts(config)
        linear = SequentialGemma4Experts(config)
        generator = torch.Generator().manual_seed(19)
        with torch.no_grad():
            packed.gate_up_proj.normal_(std=0.1, generator=generator)
            packed.down_proj.normal_(std=0.1, generator=generator)
            for expert in range(config.num_experts):
                linear.gate_up_proj[expert].weight.copy_(packed.gate_up_proj[expert])
                linear.down_proj[expert].weight.copy_(packed.down_proj[expert])
        inputs = torch.randn(5, config.hidden_size, generator=generator)
        # Include repeated experts, unused experts and the padding expert sentinel.
        routes = torch.tensor([[0, 1], [1, 2], [2, 0], [0, 4], [1, 2]])
        weights = torch.rand(5, 2, generator=generator).softmax(dim=-1)
        with torch.inference_mode():
            torch.testing.assert_close(linear(inputs, routes, weights), packed(inputs, routes, weights))

    def test_checkpoint_conversion_loads_every_expert_and_preserves_logits(self):
        config = Gemma4Config(text_config=Gemma4TextConfig(
            hidden_size=128, intermediate_size=128, moe_intermediate_size=64,
            num_hidden_layers=1, num_attention_heads=4, num_key_value_heads=2,
            head_dim=32, global_head_dim=32, num_global_key_value_heads=2,
            num_experts=4, top_k_experts=2, enable_moe_block=True,
            vocab_size=256, vocab_size_per_layer_input=256, hidden_size_per_layer_input=0,
            layer_types=['full_attention'],
        ))
        original = Gemma4ForConditionalGeneration(config).eval()
        with tempfile.TemporaryDirectory() as directory:
            original.save_pretrained(directory)
            converted, loading = Gemma4NF4ForConditionalGeneration.from_pretrained(
                directory, output_loading_info=True,
            )
            for field in ('missing_keys', 'unexpected_keys', 'mismatched_keys', 'error_msgs'):
                self.assertFalse(loading[field], loading)
            inputs = torch.tensor([[2, 4, 5, 9]])
            with torch.inference_mode():
                torch.testing.assert_close(original(inputs).logits, converted(inputs).logits)
            # The compatibility class must also save back to the original format.
            converted.save_pretrained(directory)
            restored, loading = Gemma4ForConditionalGeneration.from_pretrained(
                directory, output_loading_info=True,
            )
            for field in ('missing_keys', 'unexpected_keys', 'mismatched_keys', 'error_msgs'):
                self.assertFalse(loading[field], loading)
            with torch.inference_mode():
                torch.testing.assert_close(original(inputs).logits, restored(inputs).logits)
