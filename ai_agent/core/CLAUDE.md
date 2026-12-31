# core/ — the agent's brain

The agent loop, orchestration, LLM transport and state live here.
PyQGIS execution logic does not move in — it belongs to `qgis_tools/`.

## Control flow

```
UI signal → CoreOrchestrator → AgentLoop.start()
              ↓
        request.py assembles messages + tool schemas
              ↓
        ModelTurnThread (background thread, HTTP only)
              ↓  signal
        AgentLoop._on_turn (MAIN thread)
              ├─ no calls            → final answer, run over
              ├─ local safety=read   → execute now, result into the transcript
              ├─ write/network read  → prepare, then into the confirmation batch
              └─ load_skill          → load the domain, return its tool list
              ↓
        _request_step() — the next iteration
```

## Rules

1. **Main thread.** `_on_turn` and `ToolExecutor.run` must run on the main
   thread — they touch PyQGIS there. The HTTP call goes to the background, and
   so does the heavy part of a long apply step: `ToolExecutor.start` hands it to
   a QGIS task and `ApplyRun` goes on when its result arrives, so the window and
   Stop stay alive; Stop cancels the task, the steps after it are cancelled as
   usual. Do not rewrite the loop as a background `while` or as `asyncio`.
2. **Writes are validated before the queue.** `BaseTool.prepare` is called in
   `_queue_write` while the loop is alive. Execution itself happens after the
   loop ends, and there is nobody left to return an error to — so everything
   checkable from the arguments is checked here.
3. **A tool error does not kill the run.** `ToolExecutor` catches the exception
   and returns it to the model as a result, so the model corrects itself.
   Never propagate it out.
4. **`prompts.py` holds domain-independent behaviour only.** Any rule about a
   specific domain or specific tools goes to `skills/<domain>/SKILL.md`.
   The urge to add a rule to the system prompt is a signal that a skill is
   needed.
5. **Transport is vendor-neutral.** Two dialects: `openai`
   (`/chat/completions`, Bearer) and `anthropic` (`/messages`, `x-api-key`,
   system prompt outside the message list). Picked from the address, with a
   manual override in the settings. Inside the openai dialect the transport
   tries native `tool_calls`, falls back to the JSON protocol on refusal and
   remembers the choice in `QgsSettings` under a hash of the URL. A model that
   refuses functions beside reasoning moves to `/responses`
   (`llm/responses.py`, always `store: false`) first; JSON is for a server
   without that path. All paths normalise into `ModelTurn` — the loop does not
   know which one worked.
   Never add provider SDKs: a dialect is a shape of HTTP, not a library.
   The user's extra headers (`llm/extra_headers.py`, Settings → Advanced) ride
   on every model request through `build_request`; the transport's own headers
   always win, and names that would carry a key are refused on save.
   Model calls go through `qgis_tools/common/network.py::send`: a blocking one on
   `QgsBlockingNetworkRequest`, a streamed one on `QgsNetworkAccessManager` with
   a nested `QEventLoop` (docs/core_architecture.md, "Network calls off the main
   thread"). Streaming needs a body as it arrives. The web runner resolves
   with Qt, requires every DNS answer to be public, tries pinned addresses while
   TLS verifies the approved host, and follows only manually checked same-origin
   redirects. Explicit QGIS proxies receive the hostname; direct-route mismatches
   are blocked. Streaming remains
   blocking for the caller and on the background thread. Parsing lives apart in
   `llm/stream.py`, pure Python and therefore testable. A refusing endpoint is
   remembered as `supports_streaming = false` and falls back to one request —
   but only a genuine refusal counts. `llm/refusals.py` requires the feature
   named next to a refusal phrase, or a structured error pointing at the
   feature's parameter; a context overflow, a quota error or a thinking
   signature error never counts, and bare fragments like "stream" or
   "function" are not enough. A 401 or a 429 says nothing about streaming and
   is raised as itself. A stream that yields no SSE events at all is a refusal
   — a server ignoring `stream`; its plain JSON body is read as the answer. An
   error event inside a 200 stream is raised as an API error (overloaded →
   529), and a stream that closes without `[DONE]` / a finish reason /
   `message_stop` is incomplete, never a short answer. A successful connection
   test in Settings forgets everything detected about that endpoint.
   Live deltas stop reaching the UI at the first tool-call delta, but the
   preamble is not lost: once the turn arrives, the loop emits it whole and the
   orchestrator saves it like any answer — so the chat keeps the text and still
   matches the saved conversation. The view-level draft drop remains only as a
   safety net for text that was never finalised.
   Both dialects stream, each with its own fold: openai has one delta shape,
   anthropic a typed event per step ending in `message_stop`, not `[DONE]`.
   `refusals.py` keeps the three refusals apart — mixing them up disables the
   wrong feature, so a thinking complaint must be raised, not swallowed as a
   streaming one.
6. **Reasoning is separated, echoed back only where an API demands it.**
   Three shapes arrive: `<think>` inside `content` (local servers), a `reasoning_content` field
   (DeepSeek, OpenRouter) and Anthropic `thinking` blocks. `llm/thinking.py`
   cuts the tags out — across chunk boundaries, and before the JSON protocol
   parses, or the parser may pick a candidate object out of the reasoning.
   A chat template that opens the reasoning in the prompt (R1, QwQ) streams it
   as plain text up to a bare `</think>`. Once a model has done that, its later
   streams hold the draft until that tag (`transport._OPENED_IN_PROMPT`, for
   the session); holding every model's draft would cost all of them the live
   answer. The reasoning **text** goes to the UI and never back to the model; the saved
   conversation keeps it only as a display-only trace entry (`state/trace.py`)
   that the model's window skips — a reopened chat shows it again (the user's
   call). Anthropic blocks are the exception: with tools
   in the run the API demands them back verbatim with their `signature`, so
   `ModelTurn` carries them, the transcript keeps them and `_assistant_message`
   re-emits them first. DeepSeek with the Reasoning switch on is the second:
   thinking mode with tools 400s without `reasoning_content` on every earlier
   assistant message. The transcript hands the text over under
   `reasoning.REASONING_KEY`; `wire_messages` renames it for DeepSeek and strips
   it everywhere else. Responses items travel in a field of their own
   (`ModelTurn.response_items`), never in `thinking_blocks`: a chat may switch
   models, and each API refuses the other's blocks.
   The Reasoning switch picks the request parameter from the host
   (`llm/reasoning.py`); a refusal is retried once without it and remembered
   as `supports_thinking = false`, checked before the streaming and tools
   refusals. `gpt-6-luna` reasons by default and calls functions in Chat
   Completions only with `reasoning_effort: "none"`, so it gets that value with
   tools or with the switch off. Rationale: docs/core_architecture.md.
7. **A step limit** (`config/limits.max_steps`, Settings → Advanced, read when
   a run starts) guards against endless loops, and a token budget from the
   settings guards the user's wallet. Both end the run through `_complete`
   with a plain explanation — never by silently stopping. A Processing
   algorithm in the background is stopped past the tool timeout
   (`config/limits`) by a timer; one flagged NoThreading runs on the main
   thread with a `DeadlineFeedback` that cancels it at its next progress
   report. Downloads keep the network's own timeout. A failed run
   (`_fail`) keeps its prepared batch and offers it after the error: a transport
   error at turn thirty must not throw away validated work. Only Stop clears it.
   A run that ends — completed or failed — is never left staged.
   A final reply cut off by the output limit, or an empty one, gets exactly one
   more turn with a plugin note (`notices.CONTINUE_TRUNCATED` / `EMPTY_REPLY`);
   the cut-off text is kept as a preamble first so the chat does not lose it.
   A cut JSON-protocol reply is raw JSON and a continued tail would not parse:
   it is not kept, and the note is `CALLS_CUT_OFF`, to send it again.
   The queued steps the model sees are `WriteBatch.pending_lines()` — tool name
   and public arguments, never the translated UI summaries — and an identical
   second call is answered `duplicate: true` instead of a silent success.
8. **A run can pause and resume.** `apply_now` marks the run staged: the loop
   emits `confirm_needed` but does **not** end. On confirm, the batch executes,
   its real results go into the same transcript and `_request_step` continues;
   on cancel the run ends with a stated reason. Writes still only run after the
   user's button; the run outlives the first batch, which is what lets one
   request finish a multi-stage task.
   A read with `network_access = True` auto-stages the run for exact per-call
   confirmation. A batch containing only network reads skips the project
   snapshot because it cannot mutate QGIS.
9. **The run can also pause on a question.** `ask_user` is the second use of
   the same pause mechanic as `apply_now`: the loop emits `question_asked`,
   releases the thread, and the user's next message resumes the SAME run via
   `answer()` instead of starting a new one. Up to `MAX_QUESTION_OPTIONS`
   offered answers (`question_options`) become a card with a fourth row for a
   typed reply; a pick travels like a typed message. The prompt forbids using it for
   plan approval — queueing is the proposal; a question is only for decisions
   that are genuinely the user's.
10. **The user can break in mid-run.** `interject` appends the message to the
   live transcript framed as a correction, so the model sees it on its next
   step instead of the run having to be restarted. The turn that was on its way
   goes before the correction, with its results; a final turn it overtook is
   kept as a preamble and gets one more step. The composer stays editable
   while busy for exactly this; the ■ button is still an abort, not a send.
11. **The transcript compacts itself.** Only the last `KEEP_FULL_RESULTS` tool
   results are rendered in full and only the newest image is carried; older ones
   become short notes. Without this a forty-turn run would not fit the model
   window. Compaction happens at render time — the entries themselves are never
   mutated, so the saved conversation stays complete.
   Across runs the model gets the whole conversation, no message cap; once a
   request took 90 % of the window (`llm/context_window.py`), the next one is
   preceded by a compaction (`agent/compaction.py`, `orchestrator/compacting.py`):
   a handoff summary replaces older messages in the model's window only. The
   chat and the saved session keep every message; the summary is saved with it.
12. **The orchestrator only renders.** Decisions belong to the loop and to
   `agent/verification.py` (when and how the check after Apply starts);
   `CoreOrchestrator` subscribes to signals and draws them into the chat.
   Do not add branching logic there. A run started by the orchestrator itself
   says what it is for (`RUN_CHECK`, `RUN_LOOK_INTO` in `orchestrator/notices.py`,
   through `set_run_kind`): the feed names its trace and status line by it, and
   the trace record keeps it for the replay — no note announces it.
13. **A message is written with one call.** `ConversationState.add` writes the
   session; the model's window is derived from it (summary, then the messages
   after `summary_index`, `user` and `assistant` only, role and content). What
   the chat showed besides messages — a turn's steps and reasoning, a plan card,
   a failed run's card, a chart, a restyled layer's legend (drawn by `PlanMixin._show_visuals` under
   the apply's outcome) — rides in the same list under display-only roles; `add` writes the
   turn's pending trace first, so the replay draws it in place. Never keep a second copy of the conversation for the
   model — the two diverge, and the model would see something other than what
   the chat shows.
14. **Aborting never blocks the main thread.** `abort` does not wait and does not
   kill the thread — it disconnects the signals and lets the HTTP request burn
   out in the background; the result is discarded by the `_aborted` flag.
   Plugin unload cancels and waits for every thread, retired ones included, and
   keeps a thread that is still running alive until it finishes; nothing ever
   calls `terminate`.
15. **Keys live in the QGIS authentication database.** `credentials.py` talks to
    `QgsAuthManager`: the encrypted `qgis-auth.db` inside the profile, the same
    store QGIS uses for layer passwords. It ships with QGIS, so the plugin needs
    no dependency for it, behaves the same on all three platforms, and the
    master password is a dialog the user already knows. Only the identifier of
    the stored entry goes into `QgsSettings`; the secret never does. A refused
    master password reads as an empty key with a stated reason, never as a crash,
    and reads do not ask again until the user opens Settings or saves a key.
16. **Slash commands preload skills; the loop stays skill-agnostic.**
    `orchestrator/slash.py` parses `/name rest`: an unknown name is refused with
    the list before anything is sent; a known one becomes
    `AgentLoop.start(prompt, history, skills=[name])`. The loop extends its
    preloaded skills through `agent/skills.extend_loaded` (a local skill drags
    in the domains of its tools) and names them under `INVOKED_SKILLS_HEADER`
    so the model treats their rules as the user's explicit choice. The chat and
    the saved conversation keep the original `/name …` text; the model gets the
    request without the command. `core/local_skills.py` owns the profile
    directory, the rescan and the example file — the `skills/` layer never
    touches `qgis`.
17. **The transport retries, but only what is worth retrying.** `llm/retry.py`
    wraps every `_dispatch` in `call_model`: three attempts, five for an
    overloaded model (429, 503, 529 — waiting is what cures it), backoff 1.5, 4,
    10, 20 s or the wait the server names in `Retry-After` or in the error body
    (capped at 60 s), on 408/425/429 and every status ≥ 500 (529 is Anthropic's
    overload), never for an exhausted quota or balance (`is_quota`: Gemini words
    a per-minute limit as a quota, and only a short named wait makes it a rate
    limit), never for a request larger than the model's window, and on
    connection failures that came back **fast**
    (under `FAST_FAILURE_SECONDS`) — a fast failure is a reset or a refusal, a
    slow one is a timeout that would only time out again; a `ModelTimeout` is
    never retried. Never after a stream
    has delivered chunks (the draft would be duplicated), never after the user
    cancelled (the pause polls the feedback every quarter second); streamed
    reasoning counts as delivered too. Each pause is logged to the QGIS message
    log and announced as a `RetryNotice` (`on_retry` → `ModelTurnThread.retrying`
    → `AgentLoop.retrying`) to the status line, which counts down until the feed
    moves on; it never becomes a feed message. The stream idle limit is 120 s, and
    600 s for a local address (`client.idle_timeout`): a model on a CPU reads the
    first request for minutes. Blocking calls wait `blocking_timeout` — five
    times the stream idle limit — because a non-streamed answer arrives only
    when the model is done. QGIS aborts any reply quiet for its global network
    timeout (60 s by default), whatever the request asked, and reports success
    with no status: a stream raises that reply's QGIS timer past its own idle
    limit (`network.py`), a blocking call cannot, so every model call with
    `on_chunk` streams, tool-less and JSON-protocol ones too, and a blocking
    answer without a status is a transport failure — a `ModelTimeout` naming the
    QGIS setting when it came at that limit. A failure that survives the retries leaves the
    worker as a `TurnFailure` (`llm/failure_kinds.py`): the message plus its
    kind — connection (with its cause for the statistics, `connection_refused`:
    the Qt error number, never the text), timeout, key, quota, busy, not found,
    context (the request does not fit the window), setup, otherwise
    `http_<status>_<provider code>` or the error's class with the plugin file
    and line, which only the statistics tell apart. The loop
    keeps the kind (`failure_kind`), `explain_run_failure`
    (`agent/run_failure.py`) turns it into a title, one sentence and whether
    sending again can help, for the feed's failure card. Retry
    (`CoreOrchestrator.on_retry`) sends the failed request again over the
    history before it, without adding the user message a second time; a wrong
    path or a refused key is offered Retry only after the settings are saved
    (`on_settings_saved`). Beside steps the failed run prepared, Retry waits:
    it would start over without them, so it comes back once they are cancelled.
18. **The prefix never moves; the state rides at the end.** Everything that
    changes during a run — notes, plan, queued steps, project context — is one
    state message appended after the transcript (`llm/live.py`), never part of
    the system prompt. The system prompt, the tool list and every earlier message
    stay byte-identical from turn to turn, so a prefix-caching provider
    (Anthropic breakpoints, OpenAI, DeepSeek) bills only the new turn. Anthropic
    gets the state as a trailing text block after the message breakpoint;
    other dialects get it folded into the last message by `fold_live`, because
    several chat templates reject two user turns in a row or a user turn right
    after a tool result. Transcript compaction moves in steps of `COMPACT_STEP`
    for the same reason, and the verification run starts with the applying
    run's skills so its tools and system prompt match the prefix just cached.
    New per-turn text goes into the state message, never into the system prompt.
19. **The project context is a real briefing, kept to metadata.** Project CRS,
    the active layer, and per layer geometry, CRS, selection count and — only
    for local providers in `COUNTABLE_PROVIDERS` — the feature count. Remote
    providers are never asked to count: `COUNT(*)` on a big table would stall
    the main thread before the first turn. The rule and the provider list live
    in `qgis_tools/common/layers.py::feature_count_if_cheap`, shared with the
    tools. Each vector layer also lists its fields with their types, the first
    `MAX_CONTEXT_FIELDS` of them (`context_line`): most tasks need them, and a
    `describe_layer` turn for them cost far more than the line. The briefing
    stays metadata; values come from tools.
20. **Anthropic thinking follows the model generation.** `anthropic.thinking_config`:
    Fable, Mythos, Opus and Sonnet 5.5 and 5.6 and Haiku 5.5 always think (no
    `disabled`, no `budget_tokens`);
    the 4.6+ generation takes only `adaptive`; older models keep
    `budget_tokens`. `display: "summarized"` where the default is "omitted".
    A server that refuses the `thinking` field, `disabled` included, is asked
    again without it and remembered as `supports_thinking = false`: the field
    stays out until the Reasoning switch or the thinking budget changes.
    Thinking blocks go back unchanged whenever the model may have produced
    them. Models that bind a thinking block to the exact conversation prefix
    (Fable and Mythos 5.1 and 5.2, Opus and Sonnet 5.5 and 5.6, Haiku 5.5) get
    `block_binding: drop_block` with the
    `thinking-binding-controls` beta on api.anthropic.com: the state message
    and compaction edit history every turn, so a mismatched block is dropped
    instead of failing the request. On any other host they get none of their
    earlier thinking back: all of it or none, a gap is refused. A model missing
    from the list is found by its "bound to a different conversation" 400, asked
    again without the blocks and remembered for the session. A turn cut off by
    `max_tokens` with tool calls runs none of them and tells the model to resend.
21. **The same failure twice gets a note.** `agent/repeats.py` counts failures
    by tool and error within a run; the second identical one carries a note in
    its result telling the model to change course or tell the user: a prompt
    rule alone does not stop a model from resending a refused call.
22. **A final reply gets one nudge at most** when it is cut off, empty, or —
    before any tool was called in the run — only announces its next step
    (`agent/announcements.py`: "I'll load the export tool." with no call;
    English phrasing only, as the source stays English).
    After real work a short reply is an answer or an offer, never nudged.
23. **Imports** — all at the top, absolute. Docstrings and comments follow the root
    CLAUDE.md.

## What lives where

| File                     | Responsibility                                      |
| ------------------------ | --------------------------------------------------- |
| `agent/loop.py`          | the run state machine                               |
| `agent/turn_thread.py`   | background-thread ownership: start, detach, stop    |
| `agent/notices.py`       | the texts the loop hands outwards                   |
| `agent/repeats.py`       | the same failure twice in a run: a note to change course |
| `agent/announcements.py` | a first reply that only announces its next step       |
| `agent/run_journal.py`   | the optional Markdown record of one run, with each model request's tokens and seconds |
| `agent/budget.py`        | run tokens vs the Settings budget, usage split      |
| `agent/verification.py`  | what the check after Apply starts with, and the round cap |
| `agent/task_layers.py`   | the check may not remove the last layer the task made |
| `agent/quick_check.py`   | the check by reading: a batch whose steps all confirm themselves skips the model |
| `agent/auto_apply.py`    | Auto mode: which batches apply without the button   |
| `agent/skills.py` (plan) | plan mode: `tools_for_skills(writes=False)`; `PLAN_MODE_NOTE` in the live state; refusal in `dispatch.py` |
| `agent/compaction.py`    | compacting a conversation: one tool-less summary request |
| `agent/prompt_cut.py`    | a local server that silently read only part of the request |
| `agent/request.py`       | messages, tool schemas and transport settings       |
| `agent/executor.py`      | tool-call execution with error capture; a long step started off the main thread |
| `agent/apply_run.py`     | one batch applied step by step, waiting for a background step without blocking |
| `agent/transcript.py`    | the run transcript and rendering for both protocols |
| `agent/prompts.py`       | the system prompt core, the `load_skill` meta-tool  |
| `llm/transport.py`       | dialect choice, feature detect, the request itself  |
| `llm/turns.py`           | `ModelTurn`, `ToolCall`, usage and response parsing |
| `llm/stream.py`          | SSE framing, openai delta folding, pure Python       |
| `llm/anthropic_stream.py`| anthropic event folding and its streaming exchange   |
| `llm/stream_runner.py`   | the streaming request itself: NAM, nested event loop |
| `llm/refusals.py`        | telling an unsupported feature from a broken request |
| `llm/retry.py`           | bounded retries around a model call, cancellation-aware |
| `llm/failure_kinds.py`   | what kind of failure ended a model call: `TurnFailure` carries it to the loop |
| `agent/run_failure.py`   | a failed run in words: title, sentence, the address it names, whether Retry helps |
| `llm/live.py`            | the per-turn state message and how each dialect receives it |
| `llm/images.py`          | finding and stripping image blocks in messages       |
| `llm/thinking.py`        | cutting `<think>` out of content, across chunks      |
| `llm/reasoning.py`       | the per-provider reasoning parameter and its echo    |
| `llm/dialects.py`        | dialect detection from the address, paths, headers  |
| `llm/anthropic.py`       | messages and tool schemas in the Anthropic format   |
| `llm/client.py`          | the HTTP layer, URL/key/header resolution           |
| `llm/probe.py`           | the connection check and the picture check for the settings dialog |
| `llm/providers.py`       | provider presets for the settings dialog            |
| `llm/context_window.py`  | the model's window: setting, detected, guessed; the 90 % mark |
| `credentials.py`         | API keys in the QGIS authentication database        |
| `usage_stats.py`         | daily usage counts, on by default after a one-time notice; a no stops them, today's counts a minute after a change (the collector keeps a day's latest), the last few missed days sent oldest first |
| `usage_payload.py`       | what a day's ping holds: counters, fixed ranges, the provider family from a fixed list, per tool why its calls failed; conversation keys stay local and leave as a histogram |
| `tool_failures.py`       | why a tool call failed, as one code of a fixed list read off the tool's English error (`AgentLoop.last_tool_error`); only the code is counted, never the text |
| `local_skills.py`        | the profile's skills folder: rescan, validation, example |
| `attachments.py`         | attached files: data added as layers at once (the user's own act, not a queued write), pictures encoded for the request |
| `orchestrator/compacting.py` | the context meter and compaction before a request or by hand |
| `orchestrator/attaching.py` | attachments in the chat: mentions, waiting pictures, a blind model told so |
| `orchestrator/map_pick.py` | a point or area picked on the map, as `@point(…)`/`@area(…)` text for the request |
| `orchestrator/slash.py`  | `/skill` parsing and the skill list for the composer |
| `orchestrator/orchestrator.py` | UI-to-loop wiring: prompts, stop, interjections, the conversation's title, the active layer's chip and its @mention in a new request; the mixins below |
| `orchestrator/sessions.py` | new conversation (and the note that the old one is saved), a past one, rename, delete, what a switch cancels |
| `orchestrator/naming.py` | the model names a conversation once, after its first answer |
| `agent/titling.py`       | the naming request: tool-less, a few words back      |
| `orchestrator/rewind.py` | rewind to before a message: checkpoints tag snapshots by user message; conversation, project or both; a plan card's Undo |
| `orchestrator/plans.py`  | the plan card, Apply and Cancel, apply outcomes, verification |
| `orchestrator/run_events.py` | tool steps, answers, failures and stops drawn into the chat |
| `orchestrator/notices.py` | every chat and message-bar text of the orchestrator |
| `orchestrator/contracts.py` | the DockWidget contract; `OrchestratorHost`, the state the mixins share |
| `state/conversation.py`  | the model window and the current dialogue, one entry point |
| `state/session.py`       | the conversation model: title, messages, serialising |
| `state/trace.py`         | what a turn showed besides its messages — steps, reasoning, plan cards — kept for the replay |
| `state/store.py`         | conversations on disk, filtered by the open project |
