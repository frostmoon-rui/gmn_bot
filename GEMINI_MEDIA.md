# Gemini media and social decisions

Configure GEMINI_RESEARCH_PAID_API_KEY and a positive GEMINI_PAID_DAILY_POINTS in private settings. Keep GEMINI_PAID_DAILY_CALL_LIMIT positive to enable paid calls. Points are local attempt weights, not a currency limit. The ledger uses Shanghai calendar days and caps reservations at 2,250 points per billing month (resetting on day 13 of each Shanghai month by default; configurable 1-28 via GEMINI_PAID_BILLING_DAY). At 450 points per USD this targets a monthly spend of USD 5. Other projects and keys are outside this ledger.

- Reply to an audio or video attachment with `transcribe` (up to ten minutes). Audio is normalized locally and sent to Gemini Transcribe 1. Each started minute costs 2.5 points.
- Send `generate video 5s a drifting cloud` with optional image reply. Omni 1.2 Flash costs 16 points per second at 360p. The default is five seconds, with a range of three to six seconds.
- These two commands require an allowlisted user or administrator. Mention the bot in groups. Model output goes to the requesting conversation.
- Drawing uses Hydrogen for prompt refinement (metered by token) and Nano Banana 3 for images (25 points at 1K).
- When autonomy is active, Decision 1 can veto an eligible unsolicited comment and flag missed requests for deeper group reflection. It receives bounded message excerpts, never grants tool permission and falls back to the existing policy on error. Each decision costs 0.15 points. Deep review remains limited to one paid Neon attempt daily.

Use media you have permission to share. The bot sends selected media to Google for processing. Local temporary files are removed after processing.

Paid text reserves points based on input bytes and the output limit. When token counts are available, Hydrogen settles at 0.99 points per thousand input tokens and 4.95 per thousand output tokens including reasoning. Neon costs twice those rates. Missing metadata or failed attempts retain the reservation.

## Hourly pacing

In points mode, GEMINI_PAID_HOURLY_POINTS defaults to "auto" (40% of the daily
allowance per Beijing clock hour). A positive number selects a fixed cap.
Set it to 0 to disable only this check. Attempt-only configurations are unchanged.
The last 10% is reserved for structured replies, self-review and research.
With 100 daily points, ordinary calls can use 36 and priority work can use the
remaining 4. A single 2K drawing costs 36, so smaller caps may prevent it.
Pending calls count at their reserved cost. Settlement adjusts the original hour.
Daily, monthly, vision and review limits still apply.
