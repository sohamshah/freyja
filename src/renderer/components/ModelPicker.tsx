import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useHarness } from '../state/store'
import type { ModelChoice } from '../state/store'
import type { HarnessChoice, SessionRuntime } from '@shared/events'
import { formatTokens } from '../lib/format'
import { scrollToReveal, stepSelection } from '../lib/listNavigation'

// Renderer-side hardcoded catalog used by the picker when the bridge's
// AVAILABLE_MODELS hasn't loaded yet (first paint, gateway disconnect,
// etc.). Same shape as bridge/freyja_bridge.py:AVAILABLE_MODELS — see
// docs/ADDING-A-MODEL.md for the full per-model checklist.
export const FALLBACK_MODELS: ModelChoice[] = [
  // Anthropic
  { id: 'claude-fable-5-2', family: 'anthropic', label: 'Claude Fable 5.2', tier: 'max', contextWindow: 1_000_000, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'high', envVar: 'ANTHROPIC_API_KEY', description: "Newest Fable (Nov 9, 2026): Anthropic's most capable widely released model at $8/$40 per MTok, 20% under Fable 5.1. Thinking always on, 1M ctx, 128k output." },
  { id: 'claude-fable-5-2-fast', family: 'anthropic', label: 'Claude Fable 5.2 (Fast)', tier: 'max', contextWindow: 1_000_000, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'high', envVar: 'ANTHROPIC_API_KEY', description: 'Fable 5.2 with fast mode: same weights, up to 2.5x output tokens/sec, at 2x pricing ($16/$80 per MTok). Needs fast-mode quota on the org.' },
  { id: 'claude-fable-5-1', family: 'anthropic', label: 'Claude Fable 5.1', tier: 'max', contextWindow: 1_000_000, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'high', envVar: 'ANTHROPIC_API_KEY', description: 'Mythos-class Claude (Sep 2026), succeeded by Fable 5.2. Capable model for demanding reasoning and long-horizon agentic work. Adaptive thinking (always on), 128k output. $10/$50 per MTok, cache reads 4x cheaper than Fable 5.' },
  { id: 'claude-fable-5', family: 'anthropic', label: 'Claude Fable 5', tier: 'max', contextWindow: 1_000_000, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'high', envVar: 'ANTHROPIC_API_KEY', description: 'Mythos-class model made safe for general use. Most capable widely-released Claude. Adaptive thinking (always on), 128k output. Premium $10/$50 per MTok.' },
  { id: 'claude-opus-5-6', family: 'anthropic', label: 'Claude Opus 5.6', tier: 'max', contextWindow: 1_000_000, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'medium', envVar: 'ANTHROPIC_API_KEY', description: "Newest Opus (Dec 21, 2026) for long-running agentic coding and knowledge work at $4/$20 per MTok. Artificial Analysis index 65 at max. Thinking always on, 1M ctx, 128k output. Blocks LLM-pretraining research (`frontier_llm`) and declines more cryptography, math and biology than 5.5, so Freyja's defaults stay on Opus 5.5. No fast mode; needs 30-day data retention." },
  { id: 'claude-opus-5-5', family: 'anthropic', label: 'Claude Opus 5.5', tier: 'max', contextWindow: 1_000_000, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'medium', envVar: 'ANTHROPIC_API_KEY', description: 'Previous Opus (Sep 2026), succeeded by Opus 5.6. Long-running agentic coding and knowledge work at $4/$20 per MTok. Adaptive thinking always on (cannot be disabled), 1M ctx, 128k output.' },
  { id: 'claude-opus-5-5-fast', family: 'anthropic', label: 'Claude Opus 5.5 (Fast)', tier: 'max', contextWindow: 1_000_000, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'medium', envVar: 'ANTHROPIC_API_KEY', description: 'Opus 5.5 with fast mode (research preview): same weights, ~2.5x output tokens/sec at 2x pricing ($8/$40 per MTok).' },
  { id: 'claude-opus-4-8', family: 'anthropic', label: 'Claude Opus 4.8', tier: 'max', contextWindow: 1_000_000, thinking: true, reasoningMode: 'effort', reasoningLevels: ['none', 'low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'high', envVar: 'ANTHROPIC_API_KEY', description: 'Opus from before 5.5. Long-horizon coding, mid-conversation system messages, ~4x fewer code flaws than 4.7. Adaptive thinking, 128k output.' },
  { id: 'claude-opus-4-7', family: 'anthropic', label: 'Claude Opus 4.7', tier: 'max', contextWindow: 1_000_000, thinking: false, reasoningMode: 'adaptive', reasoningLevels: ['auto'], reasoningDefault: 'auto', envVar: 'ANTHROPIC_API_KEY', description: 'Previous-gen frontier Opus. Adaptive thinking, 128k output.' },
  { id: 'claude-opus-4-6', family: 'anthropic', label: 'Claude Opus 4.6', tier: 'max', contextWindow: 1_000_000, thinking: true, reasoningMode: 'effort', reasoningLevels: ['none', 'low', 'medium', 'high', 'max'], reasoningDefault: 'max', envVar: 'ANTHROPIC_API_KEY', description: 'Previous-gen Opus. Deep reasoning with extended thinking.' },
  { id: 'claude-sonnet-5', family: 'anthropic', label: 'Claude Sonnet 5', tier: 'balanced', contextWindow: 1_000_000, thinking: true, reasoningMode: 'effort', reasoningLevels: ['none', 'low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'high', envVar: 'ANTHROPIC_API_KEY', description: "Anthropic's most agentic Sonnet. 1M ctx, adaptive extended thinking, vision." },
  { id: 'claude-sonnet-5-6', family: 'anthropic', label: 'Claude Sonnet 5.6', tier: 'balanced', contextWindow: 1_000_000, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'medium', envVar: 'ANTHROPIC_API_KEY', description: "Newest Sonnet (Dec 21, 2026) for well-scoped coding, agent and office work at $2/$10 per MTok. Artificial Analysis index 59 at max. Thinking always on (no none rung), 1M ctx, 128k output. Declines more biology and math research than Sonnet 5.5, which stays the sub-agent default." },
  { id: 'claude-sonnet-5-5', family: 'anthropic', label: 'Claude Sonnet 5.5', tier: 'balanced', contextWindow: 1_000_000, thinking: true, reasoningMode: 'effort', reasoningLevels: ['none', 'low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'high', envVar: 'ANTHROPIC_API_KEY', description: 'Previous Sonnet (Sep 2026), succeeded by Sonnet 5.6. 30%+ faster than Sonnet 5 at the same $2/$10. Default sub-agent model. 1M ctx, 128k output.' },
  { id: 'claude-sonnet-4-6', family: 'anthropic', label: 'Claude Sonnet 4.6', tier: 'balanced', contextWindow: 1_000_000, thinking: true, reasoningMode: 'effort', reasoningLevels: ['none', 'low', 'medium', 'high'], reasoningDefault: 'high', envVar: 'ANTHROPIC_API_KEY', description: 'Balanced default. Strong quality, sane latency.' },
  { id: 'claude-haiku-5-5', family: 'anthropic', label: 'Claude Haiku 5.5', tier: 'fast', contextWindow: 1_000_000, thinking: true, reasoningMode: 'effort', reasoningLevels: ['none', 'low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'medium', envVar: 'ANTHROPIC_API_KEY', description: 'Fastest and cheapest Claude (Oct 7, 2026): $0.10/$0.50 per MTok up to a 100k-token prompt, $0.50/$2.50 above. 1M ctx, effort low..max.' },
  { id: 'claude-haiku-4-5', family: 'anthropic', label: 'Claude Haiku 4.5', tier: 'fast', contextWindow: 200_000, thinking: true, reasoningMode: 'budget', reasoningLevels: ['none', 'low', 'medium', 'high'], reasoningDefault: 'high', envVar: 'ANTHROPIC_API_KEY', description: 'Previous Haiku ($1/$5 per MTok, 200k ctx). Haiku 5.5 is cheaper and stronger.' },
  { id: 'claude-opus-4-5', family: 'anthropic', label: 'Claude Opus 4.5', tier: 'max', contextWindow: 200_000, thinking: true, reasoningMode: 'budget', reasoningLevels: ['none', 'low', 'medium', 'high'], reasoningDefault: 'high', envVar: 'ANTHROPIC_API_KEY', description: 'Previous-gen Opus.' },
  // OpenAI
  { id: 'gpt-6.3-astra', family: 'openai', label: 'GPT-6.3 Astra', tier: 'max', contextWindow: 1_050_000, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'high', envVar: 'OPENAI_API_KEY', description: "OpenAI's newest flagship (Dec 11, 2026) for complex coding, visual design and research at $8/$40 per MTok. Artificial Analysis index 61 at max; slow, ~50 tok/s. 1.05M ctx, effort low..max." },
  { id: 'gpt-6.2-astra', family: 'openai', label: 'GPT-6.2 Astra', tier: 'max', contextWindow: 1_050_000, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'high', envVar: 'OPENAI_API_KEY', description: "GPT-6.2 flagship (Nov 17, 2026), succeeded by GPT-6.3 Astra: $8/$40 per MTok, 1.05M ctx, effort low..max." },
  { id: 'gpt-6.2-sol', family: 'openai', label: 'GPT-6.2 Sol', tier: 'balanced', contextWindow: 1_050_000, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'medium', envVar: 'OPENAI_API_KEY', description: 'Everyday GPT-6.2 tier (Nov 17, 2026), successor to 6.1 Sol at $2/$10 per MTok. Effort low..max.' },
  { id: 'gpt-6.2-astra-ultrafast', family: 'openai', label: 'GPT-6.2 Astra (Ultrafast)', tier: 'max', contextWindow: 1_050_000, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'high', envVar: 'OPENAI_API_KEY', description: "GPT-6.2 Astra on OpenAI's ultrafast service tier: same model, several times faster, at 3x Standard prices through Feb 28, 2027 ($24/$120 per MTok), then 6x." },
  { id: 'gpt-6.2-sol-ultrafast', family: 'openai', label: 'GPT-6.2 Sol (Ultrafast)', tier: 'balanced', contextWindow: 1_050_000, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'medium', envVar: 'OPENAI_API_KEY', description: "GPT-6.2 Sol on OpenAI's ultrafast service tier: same model, several times faster, at 3x Standard prices through Feb 28, 2027 ($6/$30 per MTok), then 6x." },
  { id: 'gpt-6.1-terra', family: 'openai', label: 'GPT-6.1 Terra', tier: 'fast', contextWindow: 1_050_000, thinking: true, reasoningMode: 'effort', reasoningLevels: ['none', 'low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'medium', envVar: 'OPENAI_API_KEY', description: 'Mid-tier GPT-6 model (Oct 26, 2026) for computer use and writing: $1/$5 per MTok, $0.05 cached. 1.05M ctx. Keeps an off rung.' },
  { id: 'gpt-6-astra', family: 'openai', label: 'GPT-6 Astra', tier: 'max', contextWindow: 1_050_000, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'high', envVar: 'OPENAI_API_KEY', description: "GPT-6 flagship (Sep 2026), succeeded by GPT-6.2 Astra. Complex reasoning, coding, computer use, research. 1.05M ctx, $10/$50 per MTok." },
  { id: 'gpt-6-astra-ultrafast', family: 'openai', label: 'GPT-6 Astra (Ultrafast)', tier: 'max', contextWindow: 1_050_000, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'high', envVar: 'OPENAI_API_KEY', description: "GPT-6 Astra on OpenAI's ultrafast service tier: same model, several times faster, at 6x Standard prices ($60/$300 per MTok)." },
  { id: 'gpt-6.1-sol', family: 'openai', label: 'GPT-6.1 Sol', tier: 'balanced', contextWindow: 1_050_000, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'medium', envVar: 'OPENAI_API_KEY', description: 'Cost-optimised GPT-6 tier. Astra-family reasoning at $2/$10, cached input $0.10. 1.05M ctx, computer use.' },
  { id: 'gpt-6.1-sol-ultrafast', family: 'openai', label: 'GPT-6.1 Sol (Ultrafast)', tier: 'balanced', contextWindow: 1_050_000, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'medium', envVar: 'OPENAI_API_KEY', description: "GPT-6.1 Sol on OpenAI's ultrafast service tier: same model, several times faster, at 6x Standard prices ($12/$60 per MTok)." },
  { id: 'gpt-6-luna', family: 'openai', label: 'GPT-6 Luna', tier: 'fast', contextWindow: 1_050_000, thinking: true, reasoningMode: 'effort', reasoningLevels: ['none', 'low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'medium', envVar: 'OPENAI_API_KEY', description: 'Cheapest GPT-6 tier: $0.10/$0.50, cached $0.01. Keeps an off rung. Best OpenAI fanout slot.' },
  { id: 'gpt-5.6-sol', family: 'openai', label: 'GPT-5.6 Sol', tier: 'max', contextWindow: 1_050_000, thinking: true, reasoningMode: 'effort', reasoningLevels: ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'high', envVar: 'OPENAI_API_KEY', description: 'GPT-5.6 flagship, succeeded by the GPT-6 models. Coding, reasoning, and computer use.' },
  { id: 'gpt-5.6-terra', family: 'openai', label: 'GPT-5.6 Terra', tier: 'balanced', contextWindow: 1_050_000, thinking: true, reasoningMode: 'effort', reasoningLevels: ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'medium', envVar: 'OPENAI_API_KEY', description: 'Balanced GPT-5.6. Matches GPT-5.5 quality at roughly half the cost.' },
  { id: 'gpt-5.6-luna', family: 'openai', label: 'GPT-5.6 Luna', tier: 'fast', contextWindow: 1_050_000, thinking: true, reasoningMode: 'effort', reasoningLevels: ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'], reasoningDefault: 'low', envVar: 'OPENAI_API_KEY', description: 'Fastest, cheapest GPT-5.6. Great for fanout and high-volume subagents.' },
  { id: 'gpt-5.5', family: 'openai', label: 'GPT-5.5', tier: 'max', contextWindow: 1_050_000, thinking: true, reasoningMode: 'effort', reasoningLevels: ['none', 'minimal', 'low', 'medium', 'high', 'xhigh'], reasoningDefault: 'high', envVar: 'OPENAI_API_KEY', description: 'Previous OpenAI flagship. Strong coding, reasoning, vision, and computer use.' },
  { id: 'gpt-5.4', family: 'openai', label: 'GPT-5.4', tier: 'max', contextWindow: 1_050_000, thinking: true, reasoningMode: 'effort', reasoningLevels: ['none', 'minimal', 'low', 'medium', 'high', 'xhigh'], reasoningDefault: 'high', envVar: 'OPENAI_API_KEY', description: 'Previous OpenAI flagship. Strong reasoning, vision, tool use.' },
  { id: 'gpt-5.4-pro', family: 'openai', label: 'GPT-5.4 Pro', tier: 'max', contextWindow: 1_050_000, thinking: true, reasoningMode: 'effort', reasoningLevels: ['none', 'minimal', 'low', 'medium', 'high', 'xhigh'], reasoningDefault: 'high', envVar: 'OPENAI_API_KEY', description: 'Higher-compute GPT-5.4 tier. Same family as GPT-5.4 with more reasoning headroom; $30/$180 per MTok, no cached rate.' },
  { id: 'gpt-5.4-mini', family: 'openai', label: 'GPT-5.4 Mini', tier: 'balanced', contextWindow: 400_000, thinking: true, reasoningMode: 'effort', reasoningLevels: ['none', 'minimal', 'low', 'medium', 'high', 'xhigh'], reasoningDefault: 'medium', envVar: 'OPENAI_API_KEY', description: 'Balanced OpenAI tier. Cheap per-turn, still reasons.' },
  // Cerebras
  // Fireworks
  { id: 'deepseek-v4p1-flash', family: 'fireworks', label: 'DeepSeek V4.1 Flash', tier: 'balanced', contextWindow: 1_048_576, thinking: true, reasoningMode: 'effort', reasoningLevels: ['none', 'low', 'medium', 'high', 'max'], reasoningDefault: 'high', envVar: 'FIREWORKS_API_KEY', description: "DeepSeek V4.1 Flash via Fireworks (Oct 17, 2026 snapshot) — replaces the retired V4 Pro line. 552B MoE, image input, 1M ctx, $0.30/$1.20." },
  { id: 'kimi-k3.1-pro', family: 'fireworks', label: 'Kimi K3.1 Pro', tier: 'max', contextWindow: 1_048_576, thinking: true, reasoningMode: 'effort', reasoningLevels: ['none', 'low', 'medium', 'high', 'max'], reasoningDefault: 'high', reasoningHistory: ['preserved'], envVar: 'FIREWORKS_API_KEY', description: "Moonshot's Kimi K3.1 Pro via Fireworks (Nov 4, 2026): stronger than K3 at $2/$10 per MTok. Native vision + 1M ctx." },
  { id: 'kimi-k3', family: 'fireworks', label: 'Kimi K3', tier: 'max', contextWindow: 1_048_576, thinking: true, reasoningMode: 'effort', reasoningLevels: ['none', 'low', 'medium', 'high', 'max'], reasoningDefault: 'high', reasoningHistory: ['preserved'], envVar: 'FIREWORKS_API_KEY', description: "Moonshot's Kimi K3 flagship (2.8T MoE) via Fireworks. Native vision + 1M ctx." },
  { id: 'kimi-k3-fast', family: 'fireworks', label: 'Kimi K3 Fast', tier: 'max', contextWindow: 1_048_576, thinking: true, reasoningMode: 'effort', reasoningLevels: ['none', 'low', 'medium', 'high', 'max'], reasoningDefault: 'high', reasoningHistory: ['preserved'], envVar: 'FIREWORKS_API_KEY', description: "Kimi K3 on Fireworks' Fast tier (~+50% cost, lower latency). Native vision + 1M ctx." },
  { id: 'minimax-m3', family: 'fireworks', label: 'MiniMax M3', tier: 'max', contextWindow: 524_288, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'medium', 'high'], reasoningDefault: 'medium', reasoningHistory: ['interleaved'], envVar: 'FIREWORKS_API_KEY', description: 'MiniMax M3 via Fireworks. Native multimodal (text/image/video), 512k ctx, MiniMax Sparse Attention, frontier agentic coding.' },
  { id: 'minimax-m3.1-flash', family: 'fireworks', label: 'MiniMax M3.1 Flash', tier: 'fast', contextWindow: 1_040_000, thinking: true, reasoningMode: 'effort', reasoningLevels: ['none', 'low', 'medium', 'high', 'max'], reasoningDefault: 'medium', reasoningHistory: ['interleaved'], envVar: 'FIREWORKS_API_KEY', description: 'MiniMax M3.1 Flash via Fireworks: image input, 1M ctx, $0.15/$0.60 per MTok. Reasoning none..max. Cheap fanout slot.' },
  // Z.ai first-party
  { id: 'glm-5.3', family: 'zai', label: 'GLM 5.3 (Z.ai)', tier: 'max', contextWindow: 1_048_576, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'high', 'max'], reasoningDefault: 'high', envVar: 'ZAI_API_KEY', description: "Z.ai's flagship (Aug 2026) first-party. Reasoning always on (low/high/max). 1M ctx, text-only." },
  { id: 'glm-5.3-flash', family: 'zai', label: 'GLM 5.3 Flash (Z.ai)', tier: 'balanced', contextWindow: 1_048_576, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'high', 'max'], reasoningDefault: 'high', envVar: 'ZAI_API_KEY', description: '320B/18B MoE, first natively multimodal GLM (image in). Near-flagship coding at ~1/9 the price ($0.15/$0.50). Reasoning always on. Great fanout slot.' },
  { id: 'glm-5.3-fireworks', family: 'fireworks', label: 'GLM 5.3 (Fireworks)', tier: 'max', contextWindow: 1_048_576, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'high', 'max'], reasoningDefault: 'high', envVar: 'FIREWORKS_API_KEY', description: 'GLM 5.3 via Fireworks — same model as the Z.ai entry, separate key and quota pool. Reasoning always on (low/high/max). 1M ctx, text-only.' },
  { id: 'glm-5.3-flash-fireworks', family: 'fireworks', label: 'GLM 5.3 Flash (Fireworks)', tier: 'balanced', contextWindow: 1_048_576, thinking: true, reasoningMode: 'required', reasoningLevels: ['low', 'high', 'max'], reasoningDefault: 'high', envVar: 'FIREWORKS_API_KEY', description: 'GLM 5.3 Flash via Fireworks. Multimodal (image in), $0.15/$0.50, reasoning always on. Cheap fanout with a Fireworks quota pool.' },
  // Google Gemini (keep in sync with bridge/freyja_bridge.py:AVAILABLE_MODELS)
  { id: 'gemini-4-neon', family: 'google', label: 'Gemini 4 Neon', tier: 'max', contextWindow: 1_048_576, thinking: true, reasoningMode: 'effort', reasoningLevels: ['low', 'medium', 'high', 'xhigh'], reasoningDefault: 'high', envVar: 'GEMINI_API_KEY', description: "Google's newest frontier Gemini (Nov 18, 2026), between Carbon's depth and Hydrogen's speed. The highest-scoring Gemini: Artificial Analysis index 62 at xhigh, 60 at its default high (GPT-6.2 Astra 62, Opus 5.5 59, Fable 5.2 65), and first on the coding-agent index. $3/$15 per MTok ($0.15 cached); Google puts its cost per task 32% under Carbon. ~100 tok/s. Thinking low to xhigh, never off. 1M ctx, 64k out; text, image, video, audio and PDF in." },
  { id: 'gemini-4-carbon', family: 'google', label: 'Gemini 4 Carbon', tier: 'max', contextWindow: 1_048_576, thinking: true, reasoningMode: 'effort', reasoningLevels: ['low', 'medium', 'high'], reasoningDefault: 'medium', envVar: 'GEMINI_API_KEY', description: "Google's deepest reasoner, for the hardest long projects (GA Nov 10, 2026). Artificial Analysis index 60 at high, 58 at its default medium: level with Neon at high, but slower (~60 tok/s) and pricier. $4/$20 per MTok ($0.20 cached) from Dec 1, 2026 (intro $2/$10 through Nov 30). Thinking low, medium or high; no xhigh. 1M ctx, 32k out; text, image, video, audio and PDF in." },
  { id: 'gemini-4-hydrogen', family: 'google', label: 'Gemini 4 Hydrogen', tier: 'balanced', contextWindow: 1_048_576, thinking: true, reasoningMode: 'effort', reasoningLevels: ['low', 'medium', 'high', 'xhigh'], reasoningDefault: 'high', envVar: 'GEMINI_API_KEY', description: "Fast Gemini 4 for everyday coding and agentic work (Nov 12, 2026). Artificial Analysis index 54 at xhigh, 51 at its default high: Argon's score for well under half Argon's price, near Sonnet 5.5 (55). $1.50/$7.50 per MTok ($0.075 cached). Fastest Gemini 4 at ~170 tok/s; Google says it makes 5x fewer fabricated claims than 3.8 Flash. Thinking low to xhigh, never off. 1M ctx, 64k out." },
  { id: 'gemini-4-argon', family: 'google', label: 'Gemini 4 Argon', tier: 'max', contextWindow: 1_048_576, thinking: true, reasoningMode: 'effort', reasoningLevels: ['low', 'medium', 'high'], reasoningDefault: 'medium', envVar: 'GEMINI_API_KEY', description: "First Gemini 4 (GA Oct 13, 2026), now outclassed. Artificial Analysis index 51 at high, 48 at its default medium. From Dec 1, 2026 it costs Carbon's $4/$20 per MTok ($0.20 cached; intro $2/$10 through Nov 30), while Hydrogen scores the same for $1.50/$7.50. Keep it to match earlier runs. ~78 tok/s. Thinking low, medium or high. 1M ctx, 32k out." },
  { id: 'gemini-3.1-pro-preview', family: 'google', label: 'Gemini 3.1 Pro', tier: 'max', contextWindow: 1_048_576, thinking: true, reasoningMode: 'effort', reasoningLevels: ['low', 'medium', 'high'], reasoningDefault: 'high', envVar: 'GEMINI_API_KEY', description: "Previous Google flagship (preview, Feb 2026). $2/$12 per MTok up to 200k prompt tokens, $4/$18 above ($0.20/$0.40 cached). No current Artificial Analysis index score. Gemini 4 replaces it: Hydrogen is cheaper and faster (~170 vs ~120 tok/s). Keep it to match earlier runs. Thinking low, medium or high; no minimal, never off. 1M ctx, 64k out." },
  { id: 'gemini-3.8-flash', family: 'google', label: 'Gemini 3.8 Flash', tier: 'balanced', contextWindow: 1_048_576, thinking: true, reasoningMode: 'effort', reasoningLevels: ['low', 'medium', 'high'], reasoningDefault: 'medium', envVar: 'GEMINI_API_KEY', description: "Workhorse Flash (Sep 2, 2026) for long-horizon coding and agents. Artificial Analysis index 31 at high, 30 at its default medium; ~104 tok/s. $0.75/$3.75 per MTok ($0.075 cached) through Dec 31, 2026, then $1.50/$7.50, which is Hydrogen's price (Hydrogen scores 51). Thinking low, medium or high; no minimal. 1M ctx, 64k out." },
  { id: 'gemini-3.6-flash', family: 'google', label: 'Gemini 3.6 Flash', tier: 'balanced', contextWindow: 1_048_576, thinking: true, reasoningMode: 'effort', reasoningLevels: ['minimal', 'low', 'medium', 'high'], reasoningDefault: 'medium', envVar: 'GEMINI_API_KEY', description: "Token-efficient Flash (Jul 21, 2026), ~160 tok/s. No current Artificial Analysis index score. Same prices as 3.8 Flash: $0.75/$3.75 per MTok ($0.075 cached) through Dec 31, 2026, then $1.50/$7.50. The one Flash that keeps a minimal thinking rung. Prefer 3.8 Flash or Hydrogen unless matching earlier runs. 1M ctx, 64k out." },
  { id: 'gemini-3.5-flash-lite', family: 'google', label: 'Gemini 3.5 Flash Lite', tier: 'fast', contextWindow: 1_048_576, thinking: true, reasoningMode: 'effort', reasoningLevels: ['minimal', 'low', 'medium', 'high'], reasoningDefault: 'low', envVar: 'GEMINI_API_KEY', description: "Low-latency Lite (Jul 21, 2026) for high-volume sub-agents and quick lookups. Artificial Analysis index 12 at minimal; ~330 tok/s, the fastest Gemini. $0.30/$2.50 per MTok ($0.03 cached). Thinking minimal to high. 1M ctx, 64k out." },
  { id: 'gemini-3.1-flash-lite', family: 'google', label: 'Gemini 3.1 Flash Lite', tier: 'fast', contextWindow: 1_048_576, thinking: true, reasoningMode: 'effort', reasoningLevels: ['minimal', 'low', 'medium', 'high'], reasoningDefault: 'low', envVar: 'GEMINI_API_KEY', description: "Cheapest Gemini (GA May 7, 2026): $0.25/$1.50 per MTok ($0.025 cached; audio in $0.50). Artificial Analysis index 6; ~310 tok/s. For bulk simple work; 3.5 Flash Lite scores twice as high for a little more. Thinking minimal to high. 1M ctx, 64k out." },
]

const TIER_LABEL: Record<string, string> = {
  max: 'MAX',
  balanced: 'BALANCED',
  fast: 'FAST',
  other: 'EXT',
}

const TIER_COLOR: Record<string, string> = {
  max: 'text-accent',
  balanced: 'text-fg-0',
  fast: 'text-ok',
  other: 'text-fg-2',
}

function normalizeLevel(model: ModelChoice, level?: string): string {
  const levels = model.reasoningLevels ?? []
  if (levels.length === 0) return 'none'
  const normalized = (level || model.reasoningDefault || levels[0]).toLowerCase()
  if (normalized === 'off' && levels.includes('none')) return 'none'
  return levels.includes(normalized) ? normalized : levels[0]
}

function shortReasoningLabel(level: string): string {
  if (level === 'minimal') return 'min'
  if (level === 'medium') return 'med'
  if (level === 'xhigh') return 'x-high'
  return level
}

function reasoningLabel(model: ModelChoice, selectedLevel?: string): string {
  const mode = model.reasoningMode ?? (model.thinking ? 'effort' : 'none')
  const level = normalizeLevel(model, selectedLevel)
  if (mode === 'adaptive') return 'adaptive reasoning'
  if (mode === 'budget') return `thinking ${level}`
  if (mode === 'required') return `reasoning required/${level}`
  if (mode === 'binary') return level === 'none' ? 'reasoning off' : 'reasoning on'
  if (mode === 'effort') return `reasoning ${level}`
  return 'no reasoning'
}

function reasoningTitle(model: ModelChoice, selectedLevel?: string): string {
  const levels = model.reasoningLevels?.length
    ? ` Levels: ${model.reasoningLevels.join(', ')}.`
    : ''
  const history = model.reasoningHistory?.length
    ? ` History: ${model.reasoningHistory.join(', ')}.`
    : ''
  return `${reasoningLabel(model, selectedLevel)}.${levels}${history}`
}

interface ModelPickerProps {
  /** Called when user selects a model. Fires after the store is updated. */
  onSelect?: (id: string) => void
  /** If true, renders inline (no modal chrome). */
  inline?: boolean
  /** If true, each row has a compact description. */
  dense?: boolean
}

/**
 * Model picker — used both inline on the hero welcome and as a modal
 * popped from the title bar model pill. Renders every model advertised by
 * the bridge's `ready` capabilities (falling back to a hard-coded list when
 * the bridge is offline).
 */
export function ModelPicker({ onSelect, inline = false, dense = false }: ModelPickerProps) {
  const available = useHarness((s) => s.availableModels)
  const harnesses = useHarness((s) => s.availableHarnesses)
  const activeModel = useHarness((s) => s.model)
  const activeRuntime = useHarness((s) => s.runtime)
  const activeReasoningLevel = useHarness((s) => s.reasoningLevel)
  const setModel = useHarness((s) => s.setModel)
  const setReasoningLevel = useHarness((s) => s.setReasoningLevel)
  const newSession = useHarness((s) => s.newSession)
  const toggle = useHarness((s) => s.toggleModelPicker)
  const focusComposer = useHarness((s) => s.focusComposer)

  // The modal picker hands the caret back to the composer when it closes.
  // Focus used to fall to <body>, so typing went nowhere.
  const closePicker = () => {
    toggle(false)
    focusComposer()
  }

  const models = useMemo(
    () => (available.length > 0 ? available : FALLBACK_MODELS),
    [available],
  )

  // Search — same mechanics as the ⌘K palette: query filters the list,
  // arrows/PageUp/PageDown move a highlight, Enter activates, Escape
  // clears the query first and closes on a second press.
  const [query, setQuery] = useState('')
  const [selected, setSelected] = useState(0)
  const inputRef = useRef<HTMLInputElement>(null)
  const listRef = useRef<HTMLDivElement>(null)
  const suppressHover = useRef(false)

  // Harnesses surface the non-native runtimes. Native isn't shown here —
  // picking a raw model in the list below already lands you in native.
  //
  // Bridge advertises real availability + reason in capabilities.harnesses
  // on the ready event. We fall back to a hardcoded list when the bridge
  // hasn't connected yet (or is running an older build that doesn't know
  // about harnesses) so the operator sees the option exists — picking it
  // before the bridge is ready will fail at session-spawn, but the
  // visibility itself is the right call. Same pattern as FALLBACK_MODELS.
  const harnessChoices = useMemo<HarnessChoice[]>(() => {
    const fromBridge = harnesses.filter((h) => h.id !== 'native')
    if (fromBridge.length > 0) return fromBridge
    return [
      {
        id: 'claude_code',
        label: 'Claude Code',
        command: 'claude',
        description:
          "Anthropic's terminal coding agent (`claude` CLI) driven via its native stream-json protocol.",
        available: true,
      },
      {
        id: 'codex_app_server',
        label: 'Codex',
        command: 'codex',
        description:
          "OpenAI's terminal coding agent (`codex` CLI) driven via its app-server JSON-RPC protocol. Requires Codex 0.125+.",
        available: true,
      },
    ]
  }, [harnesses])

  const filteredHarnesses = useMemo(() => {
    const q = query.trim().toLowerCase()
    if (!q) return harnessChoices
    return harnessChoices.filter((h) =>
      `${h.label} ${h.command} ${h.description ?? ''} harness`.toLowerCase().includes(q),
    )
  }, [harnessChoices, query])

  const filteredModels = useMemo(() => {
    const q = query.trim().toLowerCase()
    if (!q) return models
    return models.filter((m) =>
      `${m.label} ${m.id} ${m.family} ${m.tier} ${m.description ?? ''}`.toLowerCase().includes(q),
    )
  }, [models, query])

  // One flat index space over harness rows then model rows, so the
  // keyboard highlight walks the whole visible list.
  const rowCount = filteredHarnesses.length + filteredModels.length

  useEffect(() => {
    if (!inline) inputRef.current?.focus()
  }, [inline])

  // A new query starts over at the top; a list that merely changed size
  // keeps the selection, clamped.
  useEffect(() => {
    setSelected(0)
    if (listRef.current) listRef.current.scrollTop = 0
  }, [query])

  useEffect(() => {
    setSelected((i) => Math.min(i, Math.max(0, rowCount - 1)))
  }, [rowCount])

  // Keep the highlighted row inside the scroll viewport (palette pattern).
  useLayoutEffect(() => {
    const container = listRef.current
    if (!container) return
    const row = container.querySelector<HTMLElement>(`[data-picker-row="${selected}"]`)
    if (!row) return
    const next = scrollToReveal({
      scrollTop: container.scrollTop,
      viewportHeight: container.clientHeight,
      rowTop: row.offsetTop,
      rowHeight: row.offsetHeight,
      pad: 8,
      contentHeight: container.scrollHeight,
    })
    if (next != null) container.scrollTop = next
  }, [selected, filteredHarnesses, filteredModels])

  const onPick = (id: string, reasoningLevel?: string, close = true) => {
    const picked = models.find((m) => m.id === id)
    setModel(id, picked ? normalizeLevel(picked, reasoningLevel) : reasoningLevel)
    onSelect?.(id)
    if (close && !inline) closePicker()
  }

  const onPickHarness = (harness: HarnessChoice) => {
    if (!harness.available) {
      useHarness
        .getState()
        .showToast(harness.unavailableReason || `${harness.label} not available`, 'warn')
      return
    }
    // Harness sessions don't carry a Freyja-side model — the harness CLI
    // owns model selection. We still pass an undefined model/reasoning so
    // newSession defaults to the bridge's, but the runtime arg is what
    // matters: the bridge will spawn `claude --acp --stdio` etc.
    void newSession(undefined, undefined, harness.id as SessionRuntime)
    onSelect?.(harness.id)
    if (!inline) closePicker()
  }

  /** A click on a model with effort levels picks it and leaves the picker
   *  open for an effort button. From the keyboard (Enter, or Space on a
   *  row) it picks and closes; Enter used to leave the picker open. Either
   *  way the model keeps the effort it has now when it is the active one,
   *  and gets its default otherwise. */
  const activateModel = (m: ModelChoice, fromKeyboard = false) => {
    if (m.available === false) {
      useHarness
        .getState()
        .showToast(m.unavailableReason || `${m.envVar || 'API key'} is not set`, 'warn')
      return
    }
    const levels = m.reasoningLevels ?? []
    const needsReasoningChoice =
      levels.length > 1 && (m.reasoningMode ?? 'none') !== 'none'
    const level = m.id === activeModel ? activeReasoningLevel : undefined
    onPick(m.id, level, fromKeyboard || !needsReasoningChoice)
  }

  const activateRow = (index: number) => {
    if (index < filteredHarnesses.length) {
      onPickHarness(filteredHarnesses[index])
      return
    }
    const model = filteredModels[index - filteredHarnesses.length]
    if (model) activateModel(model, true)
  }

  const onSearchKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    const next = stepSelection(e, { selected, count: rowCount, pageStep: 8 })
    if (next != null) {
      e.preventDefault()
      suppressHover.current = true
      setSelected(next)
      return
    }
    if (e.key === 'Enter') {
      e.preventDefault()
      activateRow(selected)
    } else if (e.key === 'Escape' && query) {
      // First Escape clears the filter; keep the picker open. The second
      // reaches the modal, which closes (onModalKeyDown).
      e.stopPropagation()
      setQuery('')
    }
  }

  // Esc anywhere in the modal closes it, also from a row or an effort
  // button that took focus from a click.
  const onModalKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    if (e.key !== 'Escape') return
    e.preventDefault()
    closePicker()
  }

  const onHoverRow = (index: number) => {
    if (suppressHover.current) return
    setSelected(index)
  }

  const content = (
    <div className={inline ? '' : 'p-2'}>
      <div className="px-3 pb-2 pt-1 label flex items-center justify-between">
        <span>choose model</span>
        {!inline && (
          <button
            onClick={closePicker}
            className="text-[10px] text-fg-2 hover:text-fg-0"
          >
            esc
          </button>
        )}
      </div>
      <div className="mx-1 mb-1 flex items-center gap-3 rounded-lg border border-white/10 bg-white/[0.03] px-3 py-2">
        <svg width="14" height="14" viewBox="0 0 14 14">
          <circle cx="6" cy="6" r="4" stroke="var(--accent)" strokeWidth="1.2" fill="none" />
          <line x1="9" y1="9" x2="12" y2="12" stroke="var(--accent)" strokeWidth="1.2" strokeLinecap="round" />
        </svg>
        <input
          ref={inputRef}
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          onKeyDown={onSearchKeyDown}
          placeholder="Search models — name, provider, tier…"
          className="flex-1 bg-transparent text-[12.5px] text-fg-0 placeholder:text-fg-3 focus:outline-none"
        />
        {query && (
          <button
            onClick={() => {
              setQuery('')
              inputRef.current?.focus()
            }}
            className="font-mono text-[10px] text-fg-3 hover:text-fg-0"
            title="Clear filter"
          >
            ✕
          </button>
        )}
      </div>
      <div
        ref={listRef}
        onMouseMove={() => {
          suppressHover.current = false
        }}
        className={`relative space-y-1 ${
          inline ? '' : 'max-h-[min(60vh,520px)] overflow-y-auto pr-1'
        }`}
      >
        {rowCount === 0 && (
          <div className="py-8 text-center text-[12px] italic text-fg-3">
            No models match “{query}”
          </div>
        )}
        {filteredHarnesses.length > 0 && (
          <>
            <div className="px-3 pb-1 pt-2 label text-fg-3">harnesses</div>
            {filteredHarnesses.map((h, index) => {
              const isActive = activeRuntime === h.id
              const unavailable = !h.available
              const highlighted = selected === index
              return (
                <div
                  key={h.id}
                  role="button"
                  tabIndex={0}
                  data-picker-row={index}
                  onMouseEnter={() => onHoverRow(index)}
                  onClick={() => onPickHarness(h)}
                  onKeyDown={(e) => {
                    if (e.key !== 'Enter' && e.key !== ' ') return
                    e.preventDefault()
                    onPickHarness(h)
                  }}
                  className={`group flex w-full items-start gap-3 rounded-lg border px-3 py-2.5 text-left transition-colors ${
                    isActive
                      ? 'border-accent/25 bg-accent/12 text-fg-0 shadow-[inset_0_0_0_1px_rgb(var(--accent-rgb)/0.08)]'
                      : unavailable
                        ? 'border-transparent text-fg-3 hover:bg-white/[0.02]'
                        : 'border-transparent text-fg-1 hover:border-white/10 hover:bg-white/[0.04]'
                  }${highlighted ? ' ring-1 ring-inset ring-accent/35 bg-white/[0.04]' : ''}`}
                  title={unavailable ? h.unavailableReason : undefined}
                >
                  <div className="mt-[3px] flex h-4 w-4 shrink-0 items-center justify-center">
                    {isActive ? (
                      <span className="text-accent">▸</span>
                    ) : unavailable ? (
                      <span className="text-danger">✕</span>
                    ) : (
                      <span className="text-fg-3">·</span>
                    )}
                  </div>
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-baseline gap-2">
                      <span
                        className={`font-mono text-[12px] ${unavailable ? 'text-fg-3' : 'text-fg-0'}`}
                      >
                        {h.label}
                      </span>
                      <span className="font-mono text-[9px] uppercase tracking-[0.08em] text-accent/70">
                        HARNESS
                      </span>
                      <span className="font-mono text-[9px] text-fg-3">
                        {h.command}
                      </span>
                    </div>
                    {!dense && (
                      <div className="mt-1.5 text-[11px] leading-[1.5] text-fg-2">
                        {h.description}
                      </div>
                    )}
                    {unavailable && h.unavailableReason && (
                      <div className="mt-1 font-mono text-[10px] text-danger/80">
                        {h.unavailableReason}
                      </div>
                    )}
                  </div>
                </div>
              )
            })}
            <div className="px-3 pb-1 pt-3 label text-fg-3">models</div>
          </>
        )}
        {filteredModels.map((m, modelIndex) => {
          const index = filteredHarnesses.length + modelIndex
          const isActive = m.id === activeModel
          const tierColor = TIER_COLOR[m.tier] ?? 'text-fg-2'
          const unavailable = m.available === false
          const highlighted = selected === index
          const levels = m.reasoningLevels ?? []
          const activeLevel = normalizeLevel(m, isActive ? activeReasoningLevel : undefined)
          const hasReasoningControls =
            !unavailable &&
            levels.length > 0 &&
            (m.reasoningMode ?? 'none') !== 'none'
          return (
            <div
              key={m.id}
              role="button"
              tabIndex={0}
              data-picker-row={index}
              onMouseEnter={() => onHoverRow(index)}
              onClick={() => activateModel(m)}
              onKeyDown={(e) => {
                // A key on an effort button inside the row is the button's:
                // taking it here stopped Enter and Space from pressing it.
                if (e.target !== e.currentTarget) return
                if (e.key !== 'Enter' && e.key !== ' ') return
                e.preventDefault()
                activateModel(m, true)
              }}
              className={`group flex w-full items-start gap-3 rounded-lg border px-3 py-2.5 text-left transition-colors ${
                isActive
                  ? 'border-accent/25 bg-accent/12 text-fg-0 shadow-[inset_0_0_0_1px_rgb(var(--accent-rgb)/0.08)]'
                  : unavailable
                    ? 'border-transparent text-fg-3 hover:bg-white/[0.02]'
                    : 'border-transparent text-fg-1 hover:border-white/10 hover:bg-white/[0.04]'
              }${highlighted ? ' ring-1 ring-inset ring-accent/35 bg-white/[0.04]' : ''}`}
            >
              <div className="mt-[3px] flex h-4 w-4 shrink-0 items-center justify-center">
                {isActive ? (
                  <span className="text-accent">▸</span>
                ) : unavailable ? (
                  <span className="text-danger">✕</span>
                ) : (
                  <span className="text-fg-3">·</span>
                )}
              </div>
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-baseline gap-2">
                  <span
                    className={`font-mono text-[12px] ${unavailable ? 'text-fg-3' : 'text-fg-0'}`}
                  >
                    {m.label}
                  </span>
                  <span
                    className={`font-mono text-[9.5px] uppercase tracking-[0.08em] ${
                      unavailable ? 'text-fg-3' : tierColor
                    }`}
                  >
                    {TIER_LABEL[m.tier] ?? m.tier}
                  </span>
                  <span className="font-mono text-[9px] uppercase tracking-[0.08em] text-fg-3">
                    {m.family}
                  </span>
                  {m.thinking && (
                    <span
                      className="font-mono text-[9px] uppercase tracking-[0.08em] text-accent/70"
                      title={reasoningTitle(m, activeLevel)}
                    >
                      ◐
                    </span>
                  )}
                </div>
                <div className="mt-[2px] flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[10px] text-fg-2">
                  <span className="font-mono">{m.id}</span>
                  <span>·</span>
                  <span className="font-mono">{formatTokens(m.contextWindow)} ctx</span>
                  {m.reasoningMode && m.reasoningMode !== 'none' && (
                    <>
                      <span>·</span>
                      <span className="font-mono text-accent/75">
                        {reasoningLabel(m, activeLevel)}
                      </span>
                    </>
                  )}
                  {unavailable && (
                    <>
                      <span>·</span>
                      <span className="font-mono text-danger/80">{m.envVar} unset</span>
                    </>
                  )}
                </div>
                {!dense && (
                  <div className="mt-1.5 text-[11px] leading-[1.5] text-fg-2">{m.description}</div>
                )}
                {hasReasoningControls && (
                  <div
                    className="mt-2 flex flex-wrap items-center gap-1.5"
                    onClick={(e) => e.stopPropagation()}
                  >
                    <span className="label mr-1 text-[8.5px] text-fg-3">
                      {isActive ? 'reasoning' : 'choose effort'}
                    </span>
                    {levels.map((level) => {
                      const selected = isActive && activeLevel === level
                      const suggested = !isActive && activeLevel === level
                      return (
                        <button
                          key={level}
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation()
                            if (isActive) {
                              setReasoningLevel(level)
                              onSelect?.(m.id)
                              if (!inline) closePicker()
                            } else {
                              onPick(m.id, level)
                            }
                          }}
                          className={`rounded-md border px-2 py-1 font-mono text-[9px] uppercase tracking-[0.04em] transition-colors ${
                            selected
                              ? 'border-accent/50 bg-accent/20 text-accent shadow-[0_0_14px_rgb(var(--accent-rgb)/0.08)]'
                              : suggested
                                ? 'border-white/14 bg-white/[0.045] text-fg-1'
                                : 'border-white/10 bg-white/[0.025] text-fg-2 hover:border-accent/30 hover:bg-accent/10 hover:text-accent'
                          }`}
                          title={
                            isActive
                              ? `Set ${m.label} reasoning to ${level}`
                              : `Switch to ${m.label} with ${level} reasoning`
                          }
                        >
                          {shortReasoningLabel(level)}
                        </button>
                      )
                    })}
                  </div>
                )}
              </div>
            </div>
          )
        })}
      </div>
      {!inline && (
        <div className="hairline-t mt-2 px-3 pb-1 pt-2 text-[10px] text-fg-3">
          type to filter · <span className="font-mono">↑↓</span> navigate ·{' '}
          <span className="font-mono">⏎</span> select · effort chip selects ·{' '}
          <span className="font-mono">esc</span> clear / close
        </div>
      )}
    </div>
  )

  if (inline) {
    return (
      <div className="glass-raised rounded-xl p-1">{content}</div>
    )
  }

  return (
    <div className="fixed inset-0 z-40 flex items-start justify-center pt-[14vh]">
      <div
        className="absolute inset-0 bg-black/56 backdrop-blur-[2px]"
        onClick={closePicker}
      />
      <div
        className="relative w-[560px] overflow-hidden rounded-2xl menu-opaque shadow-2xl ring-hairline-strong"
        onKeyDown={onModalKeyDown}
      >
        {content}
      </div>
    </div>
  )
}
