# Compaction flow — end-to-end stocktaking

Last updated: 2026-12-29

This doc says what the code does today to keep a session's context inside the model's window. It covers how the runtime measures the context, how it handles images, every path to an LLM summary, what code carries over a summary, what each path writes, and the telemetry fields. `COMPACTION-DECISION-DRAFT.md` is the old design log. Where the two disagree, this doc follows the code.

Use it when:

- A session compacted and you do not know why.
- You add a compaction trigger and want it to write the same signals as the others.
- You build a dashboard surface and need to know which JSONL field to read.
- You onboard to the compaction subsystem.

Sections 1–9 cover compaction. Section 10 covers `session_memory`, the agent's notes file, which compaction never touches. Section 11 is the history.

## 1 — How the runtime measures the context

- The usable window is the model's context window minus `max_tokens_per_turn`, the output reserved for the reply. A provider rejects a request whose input plus `max_tokens` is larger than the window. Every threshold in this doc is a fraction of the usable window.
- The measured size is the last call's input, cache-read, cache-write and output tokens (`UsageAccumulator.effective_context_tokens` in `engine/usage.py`).
- The pre-request check reads `_current_context_tokens`: the larger of the measured size and the tokenizer's count. The tokenizer's count (`Session.estimate_tokens`) adds up the system prompt, the transcript and the tool definitions (estimated, times 2.5). For each message it counts the text, the name and arguments of each tool call, and the thinking text (`estimate_message_tokens`). It counts each image by its size: one token per 28 x 28 pixels, at most 4,784, or the provider's own fixed number per image (`MediaLimits.image_tokens`). On Claude it reads about three quarters of the measured size; on GPT about the same as the measured size.
- The pressure readers read the measured size only: the Channel 1 tag, the Channel 2 note, the Channel 3 crossing check and the bridge's `pressure_signal` telemetry.
- A call's usage goes into the accumulator before the call is reported to `on_llm_call`. So each `pressure_signal` row shows the call that wrote it.
- A new turn keeps the last call's measure while the transcript still starts with what that call sent (`_continues_sent_prompt`), or with what a manual compaction or a restore left (`_continues_compacted`). After an edit or a delete the turn starts from zero, and the tokenizer's count stands until the first call reports. Between turns `context_outlook`, which the restore check and the Slack notice read, applies the same rule.
- After a compaction the measure is the tokenizer's count of the compacted request (`_mark_context_compacted`). A manual compaction calls `mark_context_compacted`, which also records the transcript it left, so the next turn keeps that measure. A compaction the runner did not run, such as the agent's `summarize_context` in a tool call, is found before the next request: each request records the transcript's newest compaction entry, and when a new one appears the runner calls `mark_context_compacted` (`_remeasure_after_compaction`). A restore does the same with the tokenizer's count of what it restored, so its first turn does not read 0%.

Thresholds:

| Constant | Value | What happens past it |
|---|---|---|
| `CONTEXT_AWARENESS_THRESHOLD` | 0.25 | The Channel 1 tag starts. |
| `CONTEXT_COMPACTION_THRESHOLD` | 0.70 | The runtime starts a summary in the background, after a reply (section 3.1). |
| `SUMMARY_WAIT_FRACTION` | 0.85 | The next request waits for that summary. |
| `SUMMARY_RETRY_FRACTION` | 0.03 | Not a level. After a summary failed, the context grows by this much of the window before the next one starts. |
| `MEDIA_COMPACTION_FRACTION` | 0.90 of the limit | Not a share of the window. The runtime starts a summary when the history holds more than this share of the images, or of the image bytes, the provider takes in one request. A request waits only when the history is past the limit itself. Only bytes inside the request count. An image that Claude takes by file ID does not (`sends_inline` on the provider). |
| `PRICE_STEP_COMPACTION_FRACTION` | 0.90 of the step | Not a share of the window. For a model that bills a whole call at a higher card past a prompt size (`MODEL_LONG_PROMPT_PRICING_PER_M`: GPT-6.x at 272k, Haiku 5.5 at 100k, Gemini 3.1 Pro at 200k), the runtime starts a summary past 90% of that size. No request waits for it: a few calls at the higher card cost less than minutes of waiting. A compaction at the step that leaves the context still past it turns this off for the rest of the run. |

## 2 — Between summaries, history is not edited

A message that was sent stays as it was sent until a summary removes it. A provider reads its prompt cache only up to the first changed message, and Claude drops the thinking after a changed message. Until 2026-12-28 the runtime removed old screenshots, halved old tool results, cut old appshots and took out old skill text between summaries. Each of these took away something the agent could still need, and each cost a cache write.

`_ensure_context_room` in `engine/runner.py` runs before every provider call. In order:

1. `_fit_media` makes a new image fit the provider's largest side (`MediaLimits.image_px`: 3,000 px on Claude, 8,000 by default) before it is first sent. An image that was sent already fits.
2. It puts a waiting note in place (section 4).
3. It puts in the summary that was written meanwhile, if there is one. Past 85% of the usable window, or past the provider's image limit, it waits for the one that is being written, or writes one now (path A).
4. `_drop_media_over_limit` takes out the oldest images only when the newest steps alone hold more than the provider takes. Without this the request would be refused. It emits `media_pruning`.

The agent can still ask for a cheap scope of `summarize_context` (section 3), which does edit history.

## 3 — Paths to an LLM summary

| Path | Trigger label | Code | Fires when |
|---|---|---|---|
| **A** Runtime | `pre_request` | `engine/runner.py:_start_summary_if_due`, `_ensure_context_room` | After a reply, when the context is past 70%, past 90% of the model's price step (the events then carry `price_step_tokens`), or near the provider's image limits (`reason` then says which one). It is written in the background. When a request may not fit and none is being written, `_ensure_context_room` writes one and waits. |
| **B** Overflow | `overflow_cascade` | `engine/runner.py:_handle_overflow_cascade` | The provider rejected a request as too long. It first waits for a summary that is being written. Else it removes the oldest images when they hold the bytes (trigger `overflow_cascade_image_elision`), then summarizes, then moves down the fallback chain. Removing images runs no summary, so it reports `media_pruning` (strategy `cumulative_image_prune`), as the other image recoveries do. |
| **C** Agent | `agent_summarize_context` | `bridge/tools/summarize_context_tool.py` | The agent calls `summarize_context` with scope `since_last_compaction`, `all` or `early`. The call returns at once and the summary is written in the background. When one is being written already, that one also keeps the call's `preserve_facts`. |
| **D** Manual | `manual` | `bridge/freyja_bridge.py:force_compact` | The user runs `/compact`. It is skipped while a turn runs. When a summary is being written already, it waits for that one. |
| **E** Restore | `restore` | `bridge/freyja_bridge.py:try_restore_transcript` | A transcript is loaded from disk and its first request would wait for a summary anyway (`context_outlook().will_compact`, past 85%; reason `pressure`). Below that the first reply comes first. A Slack session that was idle 6 hours or more and has more than 50 messages gets its summary right after that reply (`summarize_after_reply`, trigger `pre_request`, reason `slack_idle_revisit`). |

The agent's cheap scopes, `tool_results_only` and `exploration_only`, make no model call, but they rewrite history like the others, so the next request writes the whole prompt to the cache again. While the prompt is cached and pressure is under 50%, a cheap scope that would free less than 20% of the prompt is declined and nothing changes (`PRUNE_MIN_FREED_SHARE`). They replace each matching tool result with a one-line preview and end with `context_pruning`. They first save each result whole through the truncator to `~/.freyja/truncated`, and the preview names that file and says to read it with grep or sed. A result that could not be saved, that the preview would not make shorter, or that was condensed before stays as it is. The file holds only a result's text: when the result also held images (or documents, videos), they leave the context with it, and the preview says how many and that the raw message log keeps them.

Paths B, D and E, and path A when it cannot wait, run `SummaryCompaction.compact()` in a worker thread through `run_off_loop` (`engine/runner.py`), so the event loop keeps serving while the summary call blocks. A stop waits for that worker, because it rewrites the transcript when the summary returns.

Between turns the runner keeps the cached prompt alive: it re-reads it 60 s before it expires (`CACHE_KEEPALIVE_LEAD_S`), at most twice (`CACHE_KEEPALIVE_PINGS`). A turn start, a reset and a manual compaction stop this keep-alive. During a manual compaction a ping would read the transcript while the worker rewrites it.

### 3.1 In the background

Until 2026-12-29 the agent stood still while its summary was written. In one session that day 25 summaries took 103 of about 251 active minutes. Now the agent goes on, and the runner puts the summary in when it is there.

```mermaid
sequenceDiagram
  participant Agent as Agent loop
  participant Runner
  participant Worker as Summary thread
  Agent->>Runner: reply 1 (context past 70%)
  Runner->>Worker: plan: messages 1..n, cut at k
  Agent->>Agent: tools, replies 2, 3, 4 with the full history
  Worker-->>Runner: summary of messages 1..k
  Agent->>Runner: before request 5
  Runner->>Runner: apply: summary + messages k+1 and later
  Agent->>Agent: request 5 with the summary
```

`compact()` is three steps, and the runner can run them apart:

1. `plan` reads the transcript once: the cut, the messages before it, and the ids of the entries it covers. It makes no model call.
2. `write` makes the model calls in a thread of its own (`run_in_background`, a daemon thread, so the process can exit). It reads only the plan.
3. `apply` puts the summary in the place of what it covers. It makes no model call, so nothing can run in between. Everything after the cut stays word for word, also what came after the plan.

Rules:

- A summary starts after a reply (`_start_summary_if_due`), also after the last reply of a turn. The provider then has the whole conversation in its cache, so the summary reads it cheaply.
- One is written at a time.
- `apply` first checks that the transcript still starts with the entries of the plan (`still_applies`). After an edit, a delete or a pin in that part the summary is thrown away (`compaction_skipped`).
- When the summary comes back between turns, it goes in at once and the transcript is saved.
- A stop ends the wait for a summary, not the summary.
- `reset()` drops it (`drop_summary`). So does the end of a sub-agent's run.
- Working memory from Call B is applied in `apply`, not in the thread: the running turn writes it too.

### 3.2 What differs between providers

Only Claude writes a signed summary (`_provider_summary`). On every other provider the model writes it as the next reply of the session's prompt (`_continue_for_summary`). The background steps in 3.1 are the same for all.

| Provider | What a background summary needed |
|---|---|
| OpenAI | Time: a reply that is not streamed gets up to 900 s, by its `max_tokens` (`whole_reply_timeout_s`). Its own compaction is not used: the result is encrypted, so the user cannot read it and no other model can take it over. |
| Fireworks | The same time rule (its limit was 120 s). Cached tokens are counted apart from the input (`chat_completions_usage`). MiniMax keeps the reasoning of a turn when a note is added inside it (`reasoning_history: preserved`). |
| Gemini | `prompt_cache_ttl_s`, so that the working memory reads the whole conversation at the same time as the summary. |
| Z.ai | The same as Fireworks, with `clear_thinking: False`. Tested without the live API only. |

Two rules hold for every provider that is not Claude:

- **Busy provider.** The session's requests use the same rate limits as the summary. A summary call that meets a busy provider is tried again after 5 s and after 20 s. Only then does the digest, which holds much less, take over.
- **Price step.** When only the kept steps put the request past the model's long-prompt price, the summary and its second reading leave them out (`PromptPrefix.affords`).

Gemini forgets the shorter prompt when the session's own requests have grown past it (measured 2026-12-29: 5 of 5 second readings beside a running agent read nothing from the cache, 3 of 3 beside an idle one did). The second reading is then billed at the full input rate, about $1 on a full context. It stays, because it finds facts that the summary left out.

## 4 — Inside `SummaryCompaction.compact()`

```mermaid
flowchart LR
  subgraph before[Before]
    A[Earlier summary and note] --> B[Older steps] --> C[Newest steps]
  end
  subgraph after[After]
    S[Summary] --> D[Newest steps, unchanged] --> N[Note: what code carried]
  end
  before --> after
```

1. **The cut** (`_choose_cut`). The newest steps stay as they are: 80,000 tokens of them (`KEEP_RECENT_TOKENS`), at most 20% of the window and 25% of the transcript, and always the last step. The cut goes between two steps, also inside a long turn. It never parts a tool call from its results, and pinned entries stay. Before 2026-12-28 everything from the newest user message on was kept, so in a turn of many hours a summary freed nothing: 32 of 412 compactions freed under 5%.
2. It stops when there is no place to cut, or when the part before the cut holds under 2,000 tokens (`MIN_TOKENS_TO_SUMMARIZE`).
3. If the transcript already has a summary, the new summary extends it (`resumed_from_previous`).
4. It asks the runner for the session's prompt (`prompt_source`, bound to `AsyncAgentRunner.summary_prompt`). `PromptPrefix.cached` says whether the provider still has it. There is none after an overflow, or when the summary request would not fit.
5. **Call A** writes the summary. It tries these in order:
   - On Claude models with `compact-2026-09-04`, the API writes it (`AnthropicProvider.compact_messages`). The request is the messages before the cut with the session's own tools, system prompt and effort, so it reads the prompt cache. The API returns a signed block, which leads every later request byte for byte. With it, the steps after the summary keep their thinking; with a summary of our own they lose it. If the API refuses a block later, the provider sends its text from then on (`compaction_block_refused`).
   - On other models, the session's prompt with the instruction (`CONTINUATION_SUMMARY_PROMPT`) as a new user turn, at the session's own effort. A reply that calls a tool is asked for once more with tools off.
   - Both get the same instruction (`_summary_body`). It asks for at most 7,000 words (`SUMMARY_TARGET_WORDS`, 3% of the window on a small model), about 12,000 tokens, however many summaries came before. Within that, every fact that can still matter is kept, also of finished work. Only when the facts do not fit, the steps in between go first, then the oldest finished work is shortened to what came out of it, why, and where it is recorded. Open work and the user's rules are never shortened. A long text is named, not copied: `recall` finds it by its first words. Until 2026-12-29 the instruction said that length is no problem and to keep every fact of the last summary, and over 25 summaries they grew from 12,000 to 63,000 tokens and from 100 to 390 seconds. How strict the limit reads matters: an instruction that gave finished work "a few lines" made summaries of 2,000 words, and after ten in a row the agent answered 21.5 of 32 questions about one session from memory. The present one answers 26, the unlimited one 28. With `recall` the three get 28.5, 30 and 29.
   - Without a prompt, or when both fail, a digest of the older messages (`_format_conversation`) with `SUMMARY_PROMPT` or `SUMMARY_UPDATE_PROMPT`. A message over 2,000 characters keeps its first 1,200 and last 600. A digest over 400,000 characters keeps its start and its end.
6. **Call B** extracts working memory (a summary, the actions completed, the entities), when the caller passes a sink (`on_working_memory_upserts`). It runs at the same time as Call A, or after it when the cache is cold, because Call A then writes the cache that Call B reads. It is best effort and has 90 s (`WORKING_MEMORY_CALL_TIMEOUT_S`).
7. Call A has `summary_call_timeout_s(tokens)`: 300 s plus 1 s per 1,000 tokens, at most 900 s. Any error fails the compaction and leaves the history as it was, except one: when no model can read the conversation because it is too long, a plain list of what was removed is used, behind the previous summary. Until 2026-12-29 a timeout and a reply that ran out of room counted as "too long" (the check looked for the word "token"), and the list replaced the previous summary. One session lost a summary of 23,000 words that way.
8. **The check** (`_missing_from`). When the removed part holds 20,000 tokens or more (`SUMMARY_CHECK_MIN_TOKENS`), a second call reads it again next to the summary and lists what the summary left out. The list goes at the top of the note. It is best effort and has 180 s. On 96 questions about removed details of six real sessions, answered without tools, the agent got 82% before 2026-12-28, 93% after that day's other changes and 96% with the check. It costs about $0.14 and 40 s per compaction.
9. **The note** (`engine/carry.py`). Code, not a model, carries these over the cut, and over every later one:
   - the user's messages, word for word, oldest first. A message over 8,000 tokens keeps its start and end. Over 24,000 tokens in all, the older ones become excerpts; the first and the newest five stay whole;
   - the facts the agent passed as `preserve_facts`;
   - the confirmed actions from the ledger: up to 150 changed files and the newest 40 other effects (`effects_to_carry`);
   - the names of the skills the agent loaded, so it can load them again;
   - the file of each picture, so it can open one again with `view_image`;
   - how to look up the rest with `recall`. It searches the messages and the earlier summaries (`compactions.jsonl`), because a conclusion can have stood in a summary only.
10. `transcript.append_compaction` deletes the entries before the cut from the live transcript and puts one compaction entry in front of the kept steps. `place_note` puts the note after the agent's last step, as a user message with `is_note`. It waits while a tool call has no result. If the user goes back to a message before the note, it is put in again. The app does not show the note as a message; the compaction card shows it below the summary (`CompactionResult.record`).
11. It returns a `CompactionResult` (section 5).

Each summary and working-memory call goes to `on_summarizer_call`, with `call_kind` `summarizer`, `summary_check` or `working_memory_extraction`. Every path forwards it to the session's `on_llm_call`, so it lands in `llm_call_metric` and in the session's spend. A report from a worker thread moves to the event loop first: the parent session's since 795a5ad, a sub-agent's since 2026-11-06. A sub-agent's own `summarize_context` forwards its calls to `_on_sub_llm_call` since 2026-11-06; before, they were not costed.

## 5 — Canonical fields

### `CompactionResult`

```python
success: bool
summary: str | None
tokens_before: int                  # transcript.estimate_tokens() before append_compaction
tokens_after: int                   # transcript.estimate_tokens() after it
error: str | None
entries_removed: int                # entries before the split, now deleted
messages_before: int                # entry count before
messages_after: int                 # entry count after
images_before: int
images_after: int
resumed_from_previous: bool         # the summary extends the previous one
summary_tokens: int                 # len(summary) // 4
summarizer_input_tokens: int
summarizer_output_tokens: int
summarizer_duration_ms: int
summarizer_model: str | None
summarizer_cost_usd: float | None   # None when the model has no price
summarizer_cache_read_tokens: int   # what the summary call read from the cache
summary_continued_prompt: bool      # Call A read the session's prompt
summary_signed: bool                # Claude's API wrote and signed it
note: str | None                    # what code carried (section 4)
record: str                         # the summary, then the note
```

### The details dict (`AsyncAgentRunner._compaction_event_details`)

Paths A and B build their events with it. Their `tokens_before` and `tokens_after` are both the tokenizer's count of the request, taken just before and just after the summary, so the saving is like for like. The reading that set the compaction off (`_current_context_tokens`) is `trigger_tokens`, with `trigger_pressure_pct`: it says why the compaction ran. Before 2026-11-06 `tokens_before` was that reading, set against the tokenizer's count after, so on Claude the gap between the two measures showed as saved (90.2% recorded where the next call's measured size gives 88.1%). Path C builds its own in the tool. Its `tokens_before` and `tokens_after` are the tokenizer's count of the request too: the system prompt, the transcript and the tools. Before 2026-11-06 they counted the transcript only, which left out what every request carries and no compaction removes, so the share saved read too high (one Opus 5.5 row read 86.8% where the measured sizes of the calls just before and after it give 79.7%). Its start and outcome events carry `effective_window` (the bridge's `_effective_window`, the window less the reply's reserve) with the pressure before and after; a sub-agent's tool reads its runner's window the same way (`_sub_effective_window` in `bridge/tools/sub_agent_tool.py`), and before 2026-11-06 its rows had none. Path D builds an equivalent dict in `force_compact`, with extra fields: `request_tokens_before/after` (the tokenizer's count of the request), `last_provider_context_tokens` (the measured size), `transcript_tokens_before/after` and the snapshot paths. Its `tokens_before` and `tokens_after` are both the tokenizer's count of the request: no call has measured the compacted transcript, and the measured size set against the count after it would show the gap between the two measures as saved. Path E builds a short one: `trigger`, `reason`, `tokens_before`, `tokens_after` (the tokenizer's count of the request), their `context_tokens_*` aliases, `effective_window` (the outlook's usable window) with both pressure percentages, `entries_removed`, the summary text and the summarizer fields. Before 2026-11-06 it had no aliases, window or pressure, so its card in the chat showed no size change and its rows had no pressure.

```jsonc
{
  "tokens_before": <int>,              // the caller's measure, else the transcript's
  "tokens_after": <int>,               // the same measure as tokens_before
  "trigger_tokens": <int> | null,      // the reading that set the compaction off (A, B)
  "trigger_pressure_pct": <float> | null,
  "transcript_tokens_before": <int>,   // transcript.estimate_tokens()
  "transcript_tokens_after": <int>,
  "context_tokens_before": <int>,      // alias the renderer's inline marker reads
  "context_tokens_after": <int>,
  "effective_window": <int> | null,    // context_window - max_tokens_per_turn
  "pressure_pct_before": <float> | null,
  "pressure_pct_after": <float> | null,
  "entries_removed": <int>,
  "messages_before": <int>,
  "messages_after": <int>,
  "images_before": <int>,
  "images_after": <int>,
  "summary_chars": <int>,
  "summary_preview": "<first 700 chars>",
  "summary_text": "<the summary, then the note>",
  "summary_signed": <bool>,
  "summary_tokens": <int>,
  "summarizer_input_tokens": <int>,
  "summarizer_output_tokens": <int>,
  "summarizer_duration_ms": <int>,
  "summarizer_model": "<model id>" | null,
  "summarizer_cost_usd": <float> | null,
  "summarizer_cache_read_tokens": <int>,
  "summary_continued_prompt": <bool>,
  "resumed_from_previous": <bool>,
  "trigger": "pre_request" | "overflow_cascade",
  "strategy": "llm_summary"
}
```

## 6 — What each path writes

| Signal | A | B | C | D | E |
|---|---|---|---|---|---|
| `compaction_start` event to the renderer | yes | yes | yes | yes | no (the gateway posts its own notice) |
| `background: true` in its events | yes, unless it had to wait | no | yes | no | no |
| `compaction_complete` event to the renderer | yes | yes | yes | yes | yes |
| Event on failure | `compaction_skipped` | `compaction_skipped` | `compaction_skipped` | `compaction_skipped` | `compaction_failed` |
| `compaction_event` rows in telemetry | yes | yes | yes | yes | yes |
| `compactions.jsonl` row with the full summary | yes | yes | yes | yes | yes |
| Snapshot pair (`.md` and `.json`, before and after) | yes | yes | yes | yes | yes |
| `llm_call_metric` rows for the summary calls | yes | yes | yes | yes | yes |
| `summarize_context_call` row | no | no | yes | no | no |
| `usage_snapshot` event at once | no | no | no | yes | no |
| Transcript saved at once | yes | yes | yes | yes | yes |

Paths A and B reach the telemetry through the runner's `on_system_event`: `_BridgeSession._on_system_event` calls `_mirror_compaction_event`, writes the snapshot pair and saves the transcript on `compaction_complete`. Path C reaches it through `_emit_summarize_event`, which writes the snapshot pair and saves the transcript the same way. Paths D and E call `_mirror_compaction_event` themselves, and write the pair and save the transcript themselves.

`_mirror_compaction_event` also mirrors `context_pruning` and `media_pruning`, so the cheap scopes and image pruning have telemetry rows.

## 7 — Where things land

| Path | Written by | What it holds |
|---|---|---|
| `~/.freyja/sessions/<sid>.transcript.json` | `_save_transcript` | The live transcript: the compaction entry with its signed block and what it carried, the kept steps, the note. A resume reads it. |
| `~/.freyja/projects/<sid>/raw_messages.jsonl` | `_append_raw_message_log`, on every append | Every message as it was appended. Compaction never touches it. A restored session keeps appending to it; before 2026-11-06 a restore stopped the log, so older logs end at the session's first restart. A fork that copies the project dir copies this log and its recovered rows, cut at the anchor (`clone_project_dir`). A fork of a session that works in another session's dir copies its own logs from beside its sidecars, and none of these. |
| `~/.freyja/sessions/<sub_id>.raw_messages.jsonl` | `append_subagent_raw_message` (`bridge/transcript_persistence.py`), on every append | The same log for a sub-agent, beside its other sidecars. Sub-agents run before 2026-11-06 have none. A branch that copies the sub-agent copies this log, its compaction log and its recovered rows, cut at the anchor (`clone_session_sidecars`). A session whose project dir is another session's (a sub-agent saved without a `.subagent.json`, opened as a root) writes its raw log and its compaction log here too (`_own_log_path`). |
| `~/.freyja/projects/<sid>/raw_messages.recovered.jsonl`, `~/.freyja/sessions/<sub_id>.raw_messages.recovered.jsonl` | `scripts/backfill_raw_messages.py --apply` (run by hand) | The messages a raw log is missing (a restore stopped the log, or a sub-agent had none), read from the transcript and the compaction snapshots. Each row has `recovered: true`, `recovered_from` and `whole`. A halved or condensed result is put back whole from `~/.freyja/truncated` when its marker names a file that matches it (`restored_from`); otherwise the row keeps the compacted text and has `whole: false`. The raw logs themselves are never rewritten. Exports, `recall` and the recall drawer read these rows among the live ones by time; a live row with the same call or result wins. |
| `~/.freyja/projects/<sid>/compactions.jsonl` | `_append_compaction_log` | One row per compaction event, with the full summary. |
| `~/.freyja/sessions/<sub_id>.compactions.jsonl` | `append_subagent_compaction` (`bridge/transcript_persistence.py`) | The same rows for a sub-agent (and a computer_use child): its runner's compactions and the ones it asks for with `summarize_context`. Not under `projects/`, which the briefing scans. Sub-agents run before 2026-11-06 have none, and wrote no `compaction_event` telemetry. |
| `~/.freyja/sessions/compactions/<sid>-<ms>-{before,after}.{md,json}` | `_write_compaction_snapshot` | The transcript before and after a compaction (every path). A fork at a message a summary folded in is cut from the newest `-before.json` that still holds it. |
| `~/.freyja/telemetry/compaction.jsonl` | `bridge/compaction_telemetry.append_telemetry` | The cross-session rows the metrics dashboard reads (section 8). |
| `~/.freyja/truncated/*.txt` | `ToolResultTruncator.write_full_content` | The whole text of each result the truncator cut to fit, each result a cheap `summarize_context` scope condensed. The cut text names its file. |

An export (`exportSessionToFile` in `src/main/persistence.ts`) writes three files. `<dest>.json` is the saved session with each tool result whole. `<dest>.bundle.json` holds `raw_transcript` (the raw log), `full_tool_results`, `live_transcript` (the renderer's messages), `telemetry` (the session's rows by type) and `compactions`. `<dest>.trace.txt` is the session as text. A result the truncator cut is read back from its file (`src/main/sessionRecord.ts`). A sub-agent's export reads its raw log and its compaction log from beside its sidecars; without a raw log, each result is the app's 2,000-character preview. The export reads recovered rows among the live ones, by time; a live row always wins, and a recovered result with only its compacted text is marked incomplete.

## 8 — Telemetry rows

### `compaction_event`

```
type                       "compaction_event"
session_id                 <sid>
agent_type                 <profile name, or null for a root session>
parent_session_id          <parent sid or null>
turn_id                    <the bridge's turn id, a sub-agent's "<sub id>-t<n>", or null>
subtype                    "compaction_start" | "compaction_complete" | "compaction_skipped"
                           | "compaction_failed" | "context_pruning" | "media_pruning"
                           | "thrash_skip"
model                      <model id>
tokens_before              <int>
tokens_after               <int>
effective_window           <int | null>
pressure_pct_before        <float | null>
pressure_pct_after         <float | null>
trigger_tokens             <int | null>     the reading that set a path A or B compaction off
trigger_pressure_pct       <float | null>
omitted_images             <int | null>     an image prune's count of the images that left the context
summary_tokens             <int>
mechanism                  the details' "strategy" ("llm_summary", "recent_computer_screenshots", ...)
                           or, without one, "summary" | "summary_iterative" | "tool_halve"
                           | "image_prune" | "tool_results_only" | "exploration_only"
                           | "thrash_skip" | the subtype
trigger                    "pre_request" | "overflow_cascade" | "overflow_cascade_image_elision"
                           | "agent_summarize_context" | "manual" | "restore"
                           | "provider_error" | "thrash_detector"
scope                      the agent's scope (path C)
reason                     the agent's rationale (path C), the restore reason (path E),
                           or the error of a skipped compaction
resumed_from_previous      <bool>
summarizer_input_tokens    <int>
summarizer_output_tokens   <int>
summarizer_duration_ms     <int>
summarizer_cost_usd        <float | null>
summary_excerpt            <first 240 chars>
summary_text               <full text, or null>
ts                         <unix epoch float>
```

A root session's rows carry its current turn id, as its `llm_call_metric` rows and its compaction log do. A sub-agent's carry the step they ran in, as its `llm_call_metric` rows name it; a computer-use child's have none. The thrash detector's rows name the model, and the agent type and parent from the session's metadata (a sub-agent's session has them; a root session's and a computer-use child's have neither), but no turn id, which the runner does not know. Before 2026-11-06 no row had a turn id, and thrash rows had no model, agent type or parent.

Path C writes a shorter row from `_emit_summarize_event`, without `trigger_tokens`, `trigger_pressure_pct` and `omitted_images`. Before 2026-11-06 it had no window or pressure fields, and no `summary_tokens`, `resumed_from_previous` or `summarizer_duration_ms`: the agent's event carried neither the summary's size nor the summary call's duration.

### `pressure_signal`

Written from the bridge's `on_llm_call` when the band changes. Fields: `session_id`, `agent_type`, `parent_session_id`, `band`, `pressure_pct`, `used_tokens`, `effective_window`, `model`, `ts`. The bands are `clean` (under 15%), `pruning` (under 25%), `awareness` (under 40%), `soft` (under 55%), `strong` (under 70%) and `fallback`.

### `llm_call_metric`

One row per model call. Fields: `session_id`, `turn_id`, `agent_type`, `parent_session_id`, `model`, `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`, `cost_usd`, `duration_ms`, `call_kind`, `iterative_summarizer`, `ts`. `call_kind` is `main`, `summarizer`, `working_memory_extraction` or `cache_keepalive`. `iterative_summarizer` is set on summarizer rows only. A sub-agent's rows come from `_on_sub_llm_call` and carry the same two fields. Their `turn_id` is `<sub id>-t<n>`, where n counts the sub-agent's own calls, its steps. A summary or working-memory call is not a step: it carries the n of the step it ran in, as the parent's carry their turn, and it does not count toward the record's `iterations`. Before 2026-11-06 each one counted as a step with a turn id of its own.

### `summarize_context_call`

Only path C writes these. The dashboard's "Agent compaction decisions" panel reads them.

```
type                       "summarize_context_call"
session_id                 <sid>
turn_id                    <turn id>
agent_type                 <profile or null>
parent_session_id          <parent or null>
scope                      "since_last_compaction" | "all" | "early"
                           | "tool_results_only" | "exploration_only"
level_requested            "auto" | "episode" | "chapter"
level_used                 "episode" | "chapter"
preserve_facts_count       <int>
preserve_facts_missing     [<string>, ...]
pinned_ordinals            [<int>, ...]
reason                     <agent rationale>
pressure_pct_at_call       <float>
tokens_before              <int>
tokens_after               <int>
resumed_from_previous      <bool>
entries_removed            <int>
success                    <bool>
error                      <string | null>
elapsed_ms                 <int>
model                      <model id>
ts                         <unix epoch float>
```

## 9 — Dashboard, channels and caveats

### Dashboard (`src/renderer/components/MetricsDashboard.tsx`)

| Element | Source rows | Aggregation |
|---|---|---|
| Total spend tile | `llm_call_metric` | Sum of `cost_usd`. |
| Compactions tile | `compaction_event` outcome rows | Each compaction counts once, by its outcome: a `compaction_complete` row ("llm" in the subline) or a `context_pruning` or `media_pruning` row ("prune"). Start, skipped and failed rows are attempts and do not count. The subline also counts `thrash_skip` rows. Before 2026-11-06 an overflow recovery that only removed images wrote a `compaction_complete` row with trigger `overflow_cascade_image_elision`; the dashboard reads such a row as `media_pruning`, so it is a prune and not one of the runtime's summaries. |
| Tokens saved tile | `compaction_event` outcome rows | Sum of `tokens_before - tokens_after` over rows where it is positive. Halving rows count, since they carry both sizes. A start row has no `tokens_after`, so counting it counted its whole size as saved. |
| Cooperation | `compaction_event` complete rows | The agent's share of every summary. Agent-driven is `agent_summarize_context`; manual is `manual`; every other trigger is the runtime's (`pre_request`, `overflow_cascade`, `restore`, the old `context_pressure`). |
| Trigger source bars | `compaction_event` outcome rows | Grouped by `trigger`. |
| Savings trend | `compaction_event` outcome rows with `tokens_before > 0` | `(tokens_before - tokens_after) / tokens_before` over time. |
| Per-session compaction log | `compaction_event` rows for the session | Every row, sorted by `ts`. Only summary and halving rows show a size after and a saving. An image prune's event carries no sizes, so its row shows the images it removed (`omitted_images`, or a dash without one); before 2026-11-06 it showed "0 → 0" and a red 0%. A click shows `summary_text`. |
| Agent compaction decisions | `summarize_context_call` | Newest first, with the scope mix. |

### The three channels

They tell the agent how full the context is, and that the runtime summarizes in the background, so that it goes on with its work. None of them compacts anything. Until 2026-12-29 they urged it to call `summarize_context` from 40% on.

- **Channel 1** is a tag on each tool result, `[ctx: NN% (used/usable) · advisory]`, from `_build_pressure_tag` in `bridge/freyja_bridge.py`. It starts at 25%. Past 70%, or while a summary is written, the advisory says that the older part is summarized in the background.
- **Channel 2** is a `<system-reminder>` at the end of the last user message, from `_augment_messages_with_pressure_note` in `engine/runner.py`. It starts at 40% and names the 10-point band. It sits after every cache breakpoint, so it does not break the cache.
- **Channel 3** is a one-shot advisory, `[!CTX PRESSURE: window crossed X-Y% during this turn ...]`, put in front of the next tool result. `mark_channel3_crossing` sets it when the band rises into 55% or more during a turn; the bridge's tool-result wrapper takes it with `consume_channel3_advisory`. It says from which size on the runtime summarizes in the background. Nothing counts or rejects tool calls.

### Caveats

- One turn can compact more than once. Path B can fire after an overflow, and path A can fire on the next iteration. Each writes its own rows.
- Compaction deletes entries from the live transcript. They survive in `raw_messages.jsonl`, in the summary in `compactions.jsonl`, in the renderer's own message list and in the snapshot pair.
- Only the newest compaction entry stays in the live transcript. A later compaction deletes the earlier entry with the rest of the old history. The earlier summaries stay in `compactions.jsonl`.
- When the summary extends a previous one from a digest, the previous summary's message is left out of the digest, so the summarizer does not read it twice.
- The thrash detector in `_attempt_compaction` skips a compaction when the last two each saved under 10%. It writes a `thrash_skip` row.
- Summary rows written before 2026-11-06 by paths A, B and D set a measured reading before against the tokenizer's count after. They overstate the saving by the gap between the two measures, a few points each. They carry no size to correct it with, so the dashboard reads them as recorded. A row with `trigger_tokens` is like for like. Path C rows from before then count the transcript only: the tokens they saved are right, the share is too high.
- A sub-agent's runner gets its own `summarize_context`, `session_memory` and `recall` tools, bound to the sub-agent's session. Otherwise a sub-agent would compact the parent's transcript. Its `summarize_context` events go to the sub-agent's pane, and they and the runner's write its compaction log and `compaction_event` rows (`append_subagent_compaction`), as a root session's do.
- `force_compact` does not go through the runner. It runs the compactor through `run_off_loop`, forwards the summary calls to the runner's `on_llm_call`, and calls `_mirror_compaction_event` itself.
- The sync `AgentRunner` is legacy. The bridge always uses `AsyncAgentRunner`. The sync runner takes `on_llm_call`, so its compactions report their summary calls, but nothing in the app runs it.

## 10 — The `session_memory` tool

`session_memory` lets the agent carry notes across compactions. It works with `summarize_context`: together they are how the agent takes part in its own memory management.

### 10.1 What it is

It is a markdown file per session at `~/.freyja/projects/<safe_sid>/memory.md`. The agent reaches it through a tool with four actions:

| Action | Behavior |
|---|---|
| `read` | Returns the contents, or an empty string if the file does not exist. |
| `write` | Replaces the file with `content`. |
| `append` | Adds `content` under a `## <timestamp>` header. Preferred for notes. |
| `clear` | Deletes the file. |

The code is in `bridge/tools/session_memory_tool.py`. The path comes from `bridge/project_paths.py:project_output_dir(session_id) / "memory.md"`.

The file is capped at 64 KB (`_MAX_BYTES`). A write or an append past the cap cuts the file from the head: the oldest notes go and the newest stay.

### 10.2 Expected workflow

The system prompt's `_CONTEXT_DISCIPLINE_BLOCK` tells the agent:

> Before compacting:
> - Stash anything you'll need to remember into `session_memory` — the file lives outside the transcript and survives every future compaction.

The tool's description says the same:

> Anything you write here SURVIVES compaction by construction — the file is never summarized. Use it to stash facts, plans, or notes that you need to keep retrievable even after the conversation history is condensed.

The intended workflow:

1. During a task, the agent appends notes: `session_memory(action="append", content="<finding / decision / file path>")`.
2. Before it calls `summarize_context`, it appends what it just did and what is still pending.
3. After a compaction (it sees the `[Previous conversation summary]` message), it should read `session_memory` to get back what the summary may have paraphrased away.
4. For literal strings that matter (exact file paths, error messages, identifiers), it can write them to `session_memory`, or pass them as `preserve_facts` to `summarize_context`, which keeps them word for word in the note.

### 10.3 What the code does

**Registration.** `bridge/tools/registry.py` registers one `SessionMemoryTool(session_id=_mem_session, on_mutation=...)`. `on_mutation` fires after a successful `write`, `append` or `clear`. The bridge uses it as the signal for a mid-session working-memory extraction.

**Sub-agents.** The child registry starts with the parent's tool instances. `_run_child` in `bridge/tools/sub_agent_tool.py` replaces two of them:

```python
if fork_context is None:
    if "summarize_context" in child_registry._tools:
        child_registry._tools["summarize_context"] = sub_summarize_tool
    if "session_memory" in child_registry._tools:
        child_registry._tools["session_memory"] = SessionMemoryTool(
            session_id=record.id,
        )
```

Without this, a sub-agent would write to the parent's `memory.md`. With it, each sub-agent has its own file. A fork keeps the stubs it was given, which refuse both calls.

**Concurrency.** `execute()` runs each call with `run_in_executor(None, ...)`, so two parallel calls race in the thread pool. `append` reads, then writes, so it is the most exposed. The cap is applied at write time too, so in a race one side's content can be lost. Agents rarely make parallel `session_memory` calls, but the race exists.

**Persistence.** Each successful write or append goes to disk at once. Reads go to disk too. The file survives a bridge restart, an app restart and every compaction.

**Restore.** On resume, the rebuilt tool points at the same file, since the session id does not change. Nothing injects it: the agent has to read it.

### 10.4 Telemetry

Each `session_memory` call writes a `tool_call_metric` row through the runner's `on_tool_metric` hook:

```jsonc
{
  "type": "tool_call_metric",
  "session_id": "<sid>",
  "turn_id": "<turn>",
  "agent_type": "<profile or null>",
  "tool_name": "session_memory",
  "duration_ms": <int>,
  "ok": <bool>,
  "result_bytes": <int>,    // size of the JSON response, not of the file
  "ts": <unix epoch>
}
```

The row does not carry the action, so read, write, append and clear count together.

The tool returns a JSON body (`{action, path, bytes, content, ...}`). The agent sees it as a normal tool result, and the user sees it in the conversation.

### 10.5 Surfaces

| Surface | Behavior |
|---|---|
| Conversation | Shows `session_memory` calls and results like any other tool. A `read` shows the whole file. |
| Activity panel | The same. No category of its own. |
| Metrics dashboard | `tool_call_metric` rows in the top-tools histogram. No action breakdown and no file size. |
| Export bundle | `memory.md` is not included. |
| `~/.freyja/sessions/<sid>.transcript.json` | Does not contain `memory.md`. |
| Session deletion (`delete_session`) | Removes the transcript file only. The `~/.freyja/projects/<sid>/` directory, with `memory.md`, `raw_messages.jsonl`, `compactions.jsonl` and the artifacts, stays on disk. |

### 10.6 Gaps

**G1 — Calls do not carry the action.** The dashboard cannot split memory use by action. A fix: put the action from the arguments on the `tool_call_metric` row, or have the tool write its own row.

**G2 — No reminder after a compaction or a restore.** The agent must call `read` to get its notes back. The `[Previous conversation summary]` message does not mention the file, and a restored session's prompt does not either. Options: add a line to the summary message when the file is not empty; put the file's size in the pressure note; or note the file in the prompt of a restored session.

**G3 — No view in the UI.** The user sees the notes only in the agent's tool calls. A panel next to the compaction log would help.

**G4 — Not in the export bundle.** The agent's notes are part of what happened in a session. A fix: add a `session_memory` field (`exists`, `bytes`, `content`) to the bundle, read from `~/.freyja/projects/<sid>/memory.md`.

**G5 — Parallel writes race.** A lock keyed on the file path would close it. The practical impact is low.

**G6 — Deletion keeps the project directory.** `delete_session` removes only the transcript file. This keeps the data, which matches the rule to never lose data, but nothing tells the user the files are still there.

**G7 — The file's size is not tracked over time.** A growth trend would show an agent that writes too much.

**G8 — One cap for the whole session.** Old notes from finished phases are cut first, and the agent cannot rotate the file. A `rotate` action could move it to `memory.<timestamp>.md` and start a new one.

**G9 — No cross-session import.** A user who branches a session for a related task has to copy the file by hand. This is a feature gap, not a correctness gap.

### 10.7 Related tools

| Tool | What it is for | When to use it instead of session_memory |
|---|---|---|
| `memory` | Cross-session user and project preferences | For anything that must outlive this session. |
| `record_user_preference` | Short form of the above | For a preference the user stated clearly. |
| `task_board` / `kanban` | Multi-agent task ledger | To track work items and assign them to sub-agents. |
| `write_file` to the project output directory | Long artifacts | When the content is a deliverable the user wants on disk. |
| `summarize_context(preserve_facts=...)` | Literal strings the summary must keep | When the summary should carry a fact verbatim. |
| `pin_entries` on `summarize_context` | Messages kept word for word across compactions | When a tool result is the source of truth. |

### 10.8 In one line

`session_memory` is the agent's notes file for one session: markdown on disk, outside the transcript, capped at 64 KB, with read, write, append and clear. It survives every compaction, each sub-agent has its own, and it is not in the UI or the export bundle.

## 11 — Implementation history

`COMPACTION-DECISION-DRAFT.md` has the early log. The changes that shaped the current flow:

- Phase 1 (2026-04-30): telemetry, Channel 1, cheap pruning at 25%.
- Metrics dashboard v2 (2026-05-07).
- Cooperative phase 2 (2026-05-12): `summarize_context`, the three channels, the iterative summary.
- Raw transcript log and the three-view export (2026-05-12).
- Channel 2 moved to the last user message as a `<system-reminder>` (2026-05-14).
- Compaction flow audit (2026-05-14): one set of events for every trigger, summarizer tagging, snapshots on every runtime path, immediate save, one token measure.
- Phase 2.5 (May 2026): the runtime threshold dropped from 0.80 to 0.70, and the strong band from 0.60 to 0.55.
- 2026-10-06 (9e0472b): restore compaction runs off the event loop.
- 2026-10-13 (20c9371, 0820478): the summary continues the session's cached prompt; old tool results are halved once, and only while the cache is cold; Anthropic sessions keep their cache warm between turns.
- 2026-10-27 (fdc1f00, 04d5bed): pre-request, overflow and agent compactions run off the event loop (`run_off_loop`); the summary deadline grows with the transcript.
- 2026-11-06 (ca37eee to 8c4e96d): a turn keeps the last call's measure; summary costs count from every path; the advisories stop saying tool calls may be rejected.
- 2026-11-06 (this round): a halved result is saved whole under `~/.freyja/truncated` and its marker names the file; halving rows carry the size before and after, and the 70% check after halving uses the smaller size; a manual compaction stops the keep-alive; restore compactions write telemetry and `compactions.jsonl`; a sub-agent's call reports move to the event loop; the accumulator takes a call's usage before the call is reported; the turn after a manual compaction keeps the size it left; the sync runner takes `on_llm_call`.
- 2026-11-06 (pruning round): a cheap `summarize_context` scope saves each result whole before it condenses it, and the preview names the file; a restored session keeps writing `raw_messages.jsonl`; a sub-agent writes the same log beside its sidecars, and its export reads each result whole from it; halving starts at 40% measured, keeps the newest 10 results whole and leaves results under 2,000 characters alone.
- 2026-12-28: a compaction can cut inside a long turn and keeps the newest 80k tokens of steps; images count as tokens; nothing edits history between summaries (halving, screenshot, appshot and skill pruning are gone); code carries the user's messages, facts, actions, skills and picture files over every summary; Claude's API writes and signs the summary; `recall` reads messages in full; Gemini receives the summary (its provider left out every system message in the history before).
- 2026-12-29: summaries are written in the background while the agent goes on (section 3.1), a request waits only past 85%, and they have a size target instead of growing with every summary (section 4). Images that Claude takes by file ID no longer count towards the request's size.
