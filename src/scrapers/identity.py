"""How the project introduces itself to the sites it reads.

One signature for every request that identifies itself as a bot (Wikipedia,
UFCStats, YouTube, the og:image of the news). The owner's rule, docs/CLAUDE.md
§6: this exact string and nothing else, never a personal mailbox.

No side effects on import (unlike config.py, which loads .env), so any module
or script can use it.
"""

BOT_USER_AGENT = "MMAStatusBot/1.0 (+https://mmastatus.app)"
