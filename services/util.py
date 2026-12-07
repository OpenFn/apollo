import json
import logging
import os
import sys
from dataclasses import dataclass
from typing import Any

import psycopg2
import requests
import sentry_sdk
from langfuse_util import mask_secrets

APOLLO_VERSION = os.getenv("APOLLO_VERSION", "unknown")

# Adaptor parsing constants
SCOPED_ADAPTOR_MIN_PARTS = 3
SHORTHAND_ADAPTOR_PARTS = 2

class DictObj:
    """
    A utility class that wraps a dictionary for dot-accessible attributes.
    Thanks Joel! https://joelmccune.com/python-dictionary-as-object/
    """
    def __init__(self, in_dict: dict):
        self._dict = in_dict
        assert isinstance(in_dict, dict)
        for key, val in in_dict.items():
            if isinstance(val, (list, tuple)):
                setattr(self, key, [DictObj(x) if isinstance(x, dict) else x for x in val])
            else:
                setattr(self, key, DictObj(val) if isinstance(val, dict) else val)

    def get(self, key: str) -> Any:  # noqa: ANN401
        return self._dict.get(key)

    def has(self, key: str) -> bool:
        return key in self._dict

    def to_dict(self) -> dict:
        return self._dict


@dataclass
class ApolloError(Exception):
    """Standard error class for Apollo services"""
    code: int
    message: str
    type: str = "APOLLO_ERROR"
    details: dict[str, Any] | None = None

    def to_dict(self) -> dict:
        """Serialize the error to a dictionary format"""
        error_dict = {
            "code": self.code,
            "type": self.type,
            "message": self.message,
        }
        if self.details:
            error_dict["details"] = self.details
        return error_dict


loggers: dict[str, logging.Logger] = {}
apollo_port = 3000


class _MaskingFilter(logging.Filter):
    """Masks key-shaped values on their way out to the log stream.

    This output does not stay on the server: the bridge matches the log prefix
    on stdout and forwards the line to the caller as an SSE event. A service
    that logs its own payload would therefore hand the caller the key the
    server put there.

    Attached to the stdout handler rather than to each logger, because a
    filter on a logger only runs for records emitted through it - a plain
    `logging.getLogger(__name__)`, or a third-party logger like httpx, writes
    to the same handler and would sail past.

    Note the two levels are not equally strong. A dict is masked by field name
    and by value shape; anything already rendered to text, including a payload
    interpolated into an f-string, has only the shape to go on.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        # A container is worth masking structurally, so field names apply.
        if isinstance(record.msg, (dict, list, tuple)) and not record.args:
            record.msg = mask_secrets(record.msg)
            return True

        # Otherwise mask the text that will actually be emitted. Rendering
        # normally happens inside the handler, where a bad format string is
        # caught and reported; here it would escape into the caller's own
        # logging call, so a cosmetic typo must not fail their request.
        try:
            rendered = record.getMessage()
        except Exception:
            return True

        record.msg = mask_secrets(rendered)
        record.args = ()
        return True


_masking_filter = _MaskingFilter()


def install_log_masking() -> None:
    """Put the mask on every handler that exists right now.

    Called at import and again from create_logger, because handlers appear at
    two different times: some libraries install their own before any service
    module is imported (langfuse attaches one to the httpx logger, and it
    writes to stderr, which the bridge forwards to the caller line for line),
    and the root handler only exists once basicConfig has run.

    A filter on a handler covers every record reaching that stream whatever
    logger produced it - which a filter on a logger does not.

    loggerDict is copied rather than walked live: a thread creating a logger
    resizes it mid-walk, which raises RuntimeError.
    """
    root = logging.getLogger()
    known = [root, *(
        logger
        for logger in list(root.manager.loggerDict.values())
        if isinstance(logger, logging.Logger)
    )]

    for logger in known:
        for handler in logger.handlers:
            if _masking_filter not in handler.filters:
                handler.addFilter(_masking_filter)


def create_logger(name: str) -> logging.Logger:
    """
    Create or retrieve a logger with the given name.
    Logs to stdout by default.
    """
    logging.basicConfig(level=logging.INFO, stream=sys.stdout)
    install_log_masking()

    if name not in loggers:
        loggers[name] = logging.getLogger(name)
    return loggers[name]


install_log_masking()


def set_apollo_port(p: int) -> None:
    """Set the port for Apollo services."""
    global apollo_port  # noqa: PLW0603
    apollo_port = p


def apollo(name: str, payload: dict) -> dict:
    """
    Call out to an Apollo service through HTTP.
    :param name: Name of the service.
    :param payload: Payload to send in the POST request.
    :return: JSON response.
    """
    url = f"http://127.0.0.1:{apollo_port}/services/{name}"
    # Mark internal Apollo-to-Apollo calls so they bypass instance auth (see
    # platform/src/auth/). The bridge injects the token into this child's env when
    # spawning it; absent (e.g. run standalone) the header is omitted.
    headers = {}
    internal_token = os.environ.get("APOLLO_INTERNAL_TOKEN")
    if internal_token:
        headers["X-Apollo-Internal"] = internal_token
    r = requests.post(url, json=payload, headers=headers)
    return r.json()


def get_db_connection() -> "psycopg2.extensions.connection":
    """Get database connection from POSTGRES_URL environment variable.

    Returns:
        psycopg2.connection: Database connection

    Raises:
        ApolloError: If POSTGRES_URL environment variable is not set
    """
    db_url = os.environ.get("POSTGRES_URL")
    if not db_url:
        raise ApolloError(500, "Missing POSTGRES_URL environment variable", type="DATABASE_ERROR")
    return psycopg2.connect(db_url)


def sum_usage(*usage_objects):
    """
    Sum multiple usage object token counts and return an aggregated count dictionary.

    Aggregates token counts from multiple LLM API calls (e.g., main calls, RAG pipeline calls,
    subagent calls) into a single usage dictionary.

    Args:
        *usage_objects: Variable number of usage dictionaries, each containing token count fields

    Returns:
        dict: Aggregated usage dictionary with summed token counts for:
            - cache_creation_input_tokens
            - cache_read_input_tokens
            - input_tokens
            - output_tokens

    Example:
        usage1 = {"input_tokens": 100, "output_tokens": 50}
        usage2 = {"input_tokens": 200, "output_tokens": 75}
        total = sum_usage(usage1, usage2)
        # Returns: {"input_tokens": 300, "output_tokens": 125}
    """
    result = {}

    for usage in usage_objects:
        for field in ["cache_creation_input_tokens", "cache_read_input_tokens", "input_tokens", "output_tokens"]:
            value = usage.get(field)
            if value is not None:
                result[field] = result.get(field, 0) + value

    return result


class AdaptorSpecifier:
    """
    Represents a parsed adaptor identifier.

    Accepts:
    - "@openfn/language-http@3.1.11"
    - "http@3.1.11" (shorthand)

    Provides properties:
    - name: "@openfn/language-http"
    - version: "3.1.11"
    - specifier: "@openfn/language-http@3.1.11"
    - short_name: "http"
    """

    def __init__(self, adaptor_input: str):
        """
        Parse adaptor string.

        Raises ApolloError if version is not provided.
        """
        adaptor_parts = adaptor_input.split("@")

        # Handle format: "@openfn/language-http@3.1.11"
        if adaptor_input.startswith("@"):
            if len(adaptor_parts) >= SCOPED_ADAPTOR_MIN_PARTS:
                self.name = "@" + adaptor_parts[1]
                self.version = adaptor_parts[2]
            else:
                raise ApolloError(
                    400,
                    f"Version must be specified in adaptor string. Expected format: '@openfn/language-http@3.1.11', got: '{adaptor_input}'",
                    type="BAD_REQUEST",
                )
        # Handle format: "http@3.1.11"
        elif len(adaptor_parts) == SHORTHAND_ADAPTOR_PARTS:
            self.name = f"@openfn/language-{adaptor_parts[0]}"
            self.version = adaptor_parts[1]
        else:
            raise ApolloError(
                400,
                f"Version must be specified in adaptor string. Expected format: 'http@3.1.11' or '@openfn/language-http@3.1.11', got: '{adaptor_input}'",
                type="BAD_REQUEST",
            )

    @property
    def specifier(self) -> str:
        """Full adaptor specifier: '@openfn/language-http@3.1.11'"""
        return f"{self.name}@{self.version}"

    @property
    def short_name(self) -> str:
        """Short name without @openfn/language- prefix: 'http'"""
        return self.name.split("/")[-1].replace("language-", "")


def add_page_prefix(content: str, page: dict | None) -> str:
    """
    Add [pg:...] prefix to message for page navigation tracking.

    Args:
        content: The message content to prefix
        page: Dictionary containing page metadata with optional 'type', 'name', and 'adaptor' keys

    Returns:
        The content with a [pg:type/name/adaptor] prefix if page data is present,
        otherwise returns the original content unchanged.

    Example:
        >>> add_page_prefix("Hello", {"type": "job_code", "name": "Transform", "adaptor": "http@6.5.4"})
        "[pg:job_code/Transform/http@6.5.4] Hello"
    """
    if not page:
        return content

    prefix_parts = []
    if page.get('type'):
        prefix_parts.append(str(page['type']))
    if page.get('name'):
        prefix_parts.append(str(page['name']))
    if page.get('adaptor'):
        prefix_parts.append(str(page['adaptor']))

    if not prefix_parts:
        return content

    prefix = f"[pg:{'/'.join(prefix_parts)}]"
    return f"{prefix} {content}"


def job_code_page(name: str | None, adaptor: str | None) -> dict:
    """The page dict for a step's code page, shared so every route records it alike."""
    page = {"type": "job_code", "name": name}
    if adaptor:
        try:
            spec = AdaptorSpecifier(adaptor)
            page["adaptor"] = f"{spec.short_name}@{spec.version}"
        except Exception as e:
            create_logger("util").warning(f"Failed to parse adaptor string '{adaptor}': {e}")
    return page


def is_docsite_collection(name: str) -> bool:
    """
    True for docsite collection (namespace) names created by embed_docsite:
    'docsite-' followed by a date (YYYYMMDD) or date+time (YYYYMMDDHHMM).

    Both formats exist in real indexes, and both the searcher and the cleanup
    must accept both — filtering on one format made freshly embedded
    collections invisible to search. Lexicographic order on the full name
    sorts these chronologically (the first 8 digits are the date; a
    date+time name sorts after a date-only name for the same day).
    """
    suffix = name.removeprefix("docsite-")
    return name != suffix and suffix.isdigit() and len(suffix) in (8, 12)

# Total characters allowed across ALL of one turn's attachments — the prompt
# carries them together, so the sum is what matters, not any single one.
#
# Derived rather than guessed. A job_chat subagent prompt leaves ~155k tokens
# once you subtract the 200k window's max_tokens reserve (24.5k), the measured
# static prompt (~2.7k), adaptor docs at their own cap (~9.3k) and a generous
# allowance for RAG results, workflow structure, code and history (~8k). Run
# logs measure ~2.1 chars/token — far denser than prose, because of timestamps,
# hex ids and stack traces — so 250k chars is ~118k tokens in the worst case,
# leaving room for a long conversation underneath it.
#
# Re-derive this if the model, the window, or max_tokens changes; do not tune it
# by feel. `messages.count_tokens` is free, so measure instead of estimating.
ATTACHMENT_TOTAL_CHAR_LIMIT = 250_000


def attachment_text(content: Any) -> str:  # noqa: ANN401
    """Render an attachment's content as the text an agent will read.

    Content may arrive typed rather than as a string — a list of lines for a
    log, an object for a dataclip. A plain str() would show Python repr, which
    puts a whole log on one line and a dataclip in single quotes with True and
    None. Rendering by shape keeps both readable.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        return json.dumps(content, indent=2, default=str)
    if isinstance(content, (list, tuple)):
        return "\n".join(attachment_text(item) for item in content)
    return "" if content is None else str(content)


def check_attachment_size(attachments: list[dict] | None) -> None:
    """Reject a turn whose attachments cannot fit, before any model is called.

    Deliberately loud rather than lossy. Attachments are content the user chose
    to send — usually the most relevant thing in the request — so silently
    dropping part of a log to make it fit would answer from evidence the user
    thinks we read in full. (Contrast adaptor docs, which we inject on spec and
    may fairly truncate.) The caller gets a typed error naming the offender so
    the client can say something useful and offer a shorter selection.
    """
    if not attachments:
        return

    sizes = [
        (str(attachment.get("type") or "unknown"), len(attachment_text(attachment.get("content"))))
        for attachment in attachments
    ]
    total = sum(size for _, size in sizes)
    if total <= ATTACHMENT_TOTAL_CHAR_LIMIT:
        return

    largest_type, largest_size = max(sizes, key=lambda entry: entry[1])
    raise ApolloError(
        400,
        f"Attachments are too large to analyse: {total:,} characters against a "
        f"{ATTACHMENT_TOTAL_CHAR_LIMIT:,} limit. The biggest is the '{largest_type}' "
        f"attachment at {largest_size:,} characters. Attach a shorter section — for a "
        "run log, the part around the failure is usually enough.",
        type="ATTACHMENT_TOO_LARGE",
        details={
            "total_characters": total,
            "limit_characters": ATTACHMENT_TOTAL_CHAR_LIMIT,
            "largest_attachment": {"type": largest_type, "characters": largest_size},
        },
    )


def refusal_error(message: Any) -> ApolloError | None:  # noqa: ANN401
    """The typed error for a safety decline, or None if the model answered.

    A decline is an HTTP 200 with stop_reason "refusal", so nothing upstream
    raises; left alone it reads as an empty or unparseable answer and gets
    retried or reported as our failure.
    """
    if getattr(message, "stop_reason", None) != "refusal":
        return None
    category = getattr(getattr(message, "stop_details", None), "category", None)
    return ApolloError(
        422,
        "The AI service declined to answer this request. Try rephrasing it.",
        type="MODEL_REFUSAL",
        details={"category": category},
    )


def truncation_error() -> ApolloError:
    """A reply cut off at max_tokens. Lightning shows the message verbatim, so no internals."""
    return ApolloError(
        502,
        "The reply got too long and was cut off. Try asking for one thing at a time.",
        type="OUTPUT_TRUNCATED",
    )


# The API's stand-in note when a round runs out of tokens just after a tool
# call. Counted as text, it would hide the truncation from the empty-text check.
_INTERRUPTED_NOTE = "This part of the response was interrupted before it finished."


def visible_text(block: Any) -> str:  # noqa: ANN401
    """A block's user-facing text; under THINKING_UPDATES only progress notes carry thinking text."""
    if block.type == "text":
        return block.text
    if block.type == "thinking" and block.thinking.strip() != _INTERRUPTED_NOTE:
        return block.thinking
    return ""


def visible_delta(delta: Any) -> str:  # noqa: ANN401
    """A streamed chunk's user-facing text; unlike visible_text it can't skip the interrupted note."""
    if delta.type == "text_delta":
        return delta.text
    if delta.type == "thinking_delta":
        return delta.thinking
    return ""


# Payload attachment type -> the job_chat context field that already renders it.
# job_chat has had typed <run_logs>/<input>/<output> blocks all along; attachments
# arriving from global_chat reuse them rather than adding a second channel.
# A new attachment type needs a line here, which is the cost of the reuse.
_ATTACHMENT_CONTEXT_FIELDS = {
    "log": "log",
    "input_dataclip": "input",
    "run_input": "input",
    "output_dataclip": "output",
    "run_output": "output",
}


def _report_unmapped_attachment(att_type: str) -> None:
    """A type with no field is content the user sent and we did not pass on.

    Worth seeing rather than only logging: it means the client is sending a type
    this mapping does not know, which no one finds out about otherwise. Warning
    level, so it is countable without paging.
    """
    create_logger(__name__).warning(
        "attachment type %r has no job_chat context field — not passed on", att_type,
    )
    sentry_sdk.capture_message(
        f"Attachment type {att_type!r} has no job_chat context field",
        level="warning",
        tags={"unmapped_attachment_type": att_type},
    )


def attachments_to_context(attachments: list[dict] | None) -> dict:
    """Map input attachments onto job_chat's existing context fields.

    Returns the fields to merge into a job_chat `context`. Nothing lands in the
    conversation history this way, because job_chat builds history from the raw
    `content` — so an attachment can't be re-read as the current run on a later
    turn.

    Two attachments can want the same field: input_dataclip is a step's input
    and run_input is the whole run's, and both describe input. They are kept
    and labelled rather than one overwriting the other.
    """
    if not attachments:
        return {}

    check_attachment_size(attachments)

    grouped: dict[str, list[tuple[str, str]]] = {}
    for attachment in attachments:
        body = attachment_text(attachment.get("content"))
        if not body.strip():
            continue

        att_type = str(attachment.get("type") or "")
        field = _ATTACHMENT_CONTEXT_FIELDS.get(att_type)
        if not field:
            _report_unmapped_attachment(att_type)
            continue

        grouped.setdefault(field, []).append((att_type, body))

    context: dict[str, str] = {}
    for field, items in grouped.items():
        # Labelled only where a field has two sources, since unlabelled there
        # would tell the model a run's input is the step's.
        if len(items) == 1:
            context[field] = items[0][1]
        else:
            context[field] = "\n\n".join(f"[{att_type}]\n{body}" for att_type, body in items)

    return context


def select_attachments(attachments: list[dict] | None, types: list[str] | None) -> list[dict]:
    """Keep the attachments whose type the caller named.

    A subagent sees only what it is handed, so nothing travels unless it is
    named — there is no implicit default either way.
    """
    if not attachments or not types:
        return []

    # A model that returns "log" for an array field would otherwise match
    # nothing, which is the silent drop this whole path exists to avoid.
    wanted = {types} if isinstance(types, str) else set(types)
    return [a for a in attachments if str(a.get("type") or "") in wanted]


def format_attachments(attachments: list[dict] | None) -> str:
    """Render attachments for an agent with no typed context fields of its own.

    Used by the planner and workflow_chat. Returns "" when there is nothing to
    show, so callers can append it unconditionally. Callers add their own
    one-line introduction and put it where their other context goes; nothing
    here goes into history.
    """
    if not attachments:
        return ""

    check_attachment_size(attachments)

    rendered = ((a.get("type") or "unknown", attachment_text(a.get("content"))) for a in attachments)
    blocks = [
        f'<attachment type="{att_type}">\n{body}\n</attachment>'
        for att_type, body in rendered
        if body.strip()
    ]
    if not blocks:
        return ""

    return "<attachments>\n" + "\n".join(blocks) + "\n</attachments>"
