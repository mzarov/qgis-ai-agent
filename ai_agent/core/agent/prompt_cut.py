import json
from typing import Any

from ai_agent.core.agent.compaction import CHARS_PER_TOKEN, estimated_tokens
from ai_agent.core.llm.client import is_local
from ai_agent.core.llm.failure_kinds import PROMPT_CUT, TurnFailure
from ai_agent.i18n import tr

# The estimate is rough: only a server that read less than half of it has dropped something.
READ_SHARE = 0.5


def sent_tokens(messages: list[dict[str, Any]], schemas: list[dict[str, Any]]) -> int:
    return estimated_tokens(messages, image_tokens=0) + len(json.dumps(schemas)) // CHARS_PER_TOKEN


def prompt_cut(url: str, sent: int, read: int) -> TurnFailure | None:
    # Only a local server drops text silently; a cloud one refuses, and a gateway may count cached tokens apart.
    if not is_local(url) or not 0 < read < sent * READ_SHARE:
        return None
    return TurnFailure(tr("The server read {0} tokens of about {1} it was sent.").format(read, sent), PROMPT_CUT)
