# comment-replier

Replies to comments on our own Facebook Pages and their Instagram accounts, every 15 minutes.
Only our own Pages, only comments on our own posts and reels. Never comments anywhere else.

- pages.json: the Pages, their voice, and the limits (reply_share 0.8, 5 per run, 50 a day per account).
- mode in pages.json: dry = write replies to DRYRUN.md only, live = really reply. check = test tokens (CHECK via the Run button).
- state/: which comments were handled (IDs only) and how many replies today.
- REPLIES.md: rolling log of what was answered. No names or tokens are saved.

Secrets: META_TOKEN (Boldsciety: StoicRise, HerDesire), META_TOKEN_LIMITLESS (MoneyRefined),
META_TOKEN_RAZERITE (ClassyLegacy), GROQ_API_KEY, GEMINI_API_KEY. A Page whose secret is missing is skipped.
Tokens need: pages_manage_engagement, pages_read_user_content, pages_read_engagement, instagram_manage_comments.
