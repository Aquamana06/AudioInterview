"""Expose packed Gemma 4 experts as Linear layers for bitsandbytes NF4.

Transformers 5.22's bitsandbytes integration only quantizes Linear modules.
Gemma's native experts are 3D Parameters, which would otherwise stay in BF16.
Use Transformers' quantization and checkpoint conversion hooks so the standard
loader quantizes each expert without ever placing all BF16 experts on the GPU.
"""

import torch
from torch import nn
from transformers import Gemma4ForConditionalGeneration
from transformers.activations import ACT2FN
from transformers.conversion_mapping import register_checkpoint_conversion_mapping
from transformers.core_model_loading import SplitModulelist, WeightConverter
from transformers.models.gemma4.modeling_gemma4 import Gemma4TextExperts


class SequentialGemma4Experts(nn.Module):
    def __init__(self, config):
        super().__init__()
        self.num_experts = config.num_experts
        self.act_fn = ACT2FN[config.hidden_activation]
        self.gate_up_proj = nn.ModuleList([
            nn.Linear(config.hidden_size, 2 * config.moe_intermediate_size, bias=False)
            for _ in range(config.num_experts)
        ])
        self.down_proj = nn.ModuleList([
            nn.Linear(config.moe_intermediate_size, config.hidden_size, bias=False)
            for _ in range(config.num_experts)
        ])

    def forward(self, hidden_states, top_k_index, top_k_weights):
        result = torch.zeros_like(hidden_states)
        with torch.no_grad():
            mask = torch.nn.functional.one_hot(top_k_index, num_classes=self.num_experts + 1)
            mask = mask.permute(2, 1, 0)
            active = (mask.sum(dim=(-1, -2)) > 0).nonzero().flatten().tolist()
        for expert in active:
            if expert == self.num_experts:
                continue
            slot, token = torch.where(mask[expert])
            gate, up = self.gate_up_proj[expert](hidden_states[token]).chunk(2, dim=-1)
            output = self.down_proj[expert](self.act_fn(gate) * up)
            output = output * top_k_weights[token, slot, None]
            result.index_add_(0, token, output.to(result.dtype))
        return result


class Gemma4NF4ForConditionalGeneration(Gemma4ForConditionalGeneration):
    def __init__(self, config):
        super().__init__(config)
        # from_pretrained constructs this entire class under the meta-device
        # context, before bitsandbytes replaces Linear modules with Linear4bit.
        for layer in self.model.language_model.layers:
            if isinstance(getattr(layer, 'experts', None), Gemma4TextExperts):
                layer.experts = SequentialGemma4Experts(config.text_config)


class UnpackExpertWeights(WeightConverter):
    def rename_source_key(self, source_key):
        renamed, matched = super().rename_source_key(source_key)
        # The loader checks a concrete destination parameter before running
        # one-to-many conversion. Expert zero represents that destination;
        # SplitModulelist subsequently emits every expert's actual key.
        return (renamed.replace('*.', '0.') if matched else renamed), matched


register_checkpoint_conversion_mapping(
    'Gemma4NF4ForConditionalGeneration',
    [
        UnpackExpertWeights(
            source_patterns=f'experts.{projection}',
            target_patterns=f'experts.{projection}.*.weight',
            operations=[SplitModulelist(dim=0)],
        )
        for projection in ('gate_up_proj', 'down_proj')
    ],
)
