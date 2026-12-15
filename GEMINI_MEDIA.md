# Gemini media and social decisions

Configure GEMINI_RESEARCH_PAID_API_KEY and a positive GEMINI_PAID_DAILY_POINTS in private settings. Keep GEMINI_PAID_DAILY_CALL_LIMIT positive to enable paid calls. Points are local attempt weights, not a currency limit. The ledger resets at midnight in Shanghai.

- Reply to an audio or video attachment with `transcribe` (up to ten minutes). Audio is normalized locally and sent to Gemini Transcribe 1. Each started minute costs 0.5 points.
- Send `generate video 5s a drifting cloud` with optional image reply. Omni 1.2 Flash costs 10 points per second. The default is five seconds, with a range of three to ten seconds.
- These two commands require an allowlisted user or administrator. Mention the bot in groups. Model output goes to the requesting conversation.
- Drawing uses Hydrogen for prompt refinement (1 point) and Nano Banana 3 for images (5 points).
- When autonomy is active, Decision 1 can veto an eligible unsolicited comment and flag missed requests for deeper group reflection. It receives bounded message excerpts, never grants tool permission and falls back to the existing policy on error. Each decision costs 0.01 points. Deep review remains limited to one paid Neon attempt daily.

Use media you have permission to share. The bot sends selected media to Google for processing. Local temporary files are removed after processing.
