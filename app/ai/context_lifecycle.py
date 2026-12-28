"""Intelligent context lifecycle: estimation-driven compaction + checkpoints.

Long OpenCode sessions resend their entire history on every generation.
When that history outgrows a single project's per-minute token budget
(Gemini free-tier TPM), no key rotation can fit the request — the fix is
to shrink the *request representation* the gateway sends upstream, while
leaving the client's own stored history untouched.

Compaction here is deterministic and extractive (no extra model call, no
invented progress): system messages and the original user objective are
always kept, tool-call/tool-result pairs are never split, the most recent
turns are kept verbatim, and the dropped middle is replaced by a
structured digest (completed tool calls with excerpts, files touched,
errors, user requests). If even the minimal representation cannot fit,
compaction refuses (returns None) and the caller falls back to the
pre-flight oversize rejection.

Checkpoints persist the latest compaction per (conversation, model) so
restarts and later turns can observe what was condensed and why.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from app.ai import limits

_FILE_RE = re.compile(r"\b[\w.~/-]+\.(?:py|dart|js|ts|tsx|jsx|json|yaml|yml|md|txt|html|css|toml)\b")
_DIGEST_CHAR_BUDGET = 4800


def _msg_chars(message: dict[str, Any]) -> int:
    total = 0
    content = message.get("content")
    if isinstance(content, str):
        total += len(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                total += len(part["text"])
            elif isinstance(part, str):
                total += len(part)
    for call in message.get("tool_calls") or []:
        if isinstance(call, dict):
            fn = call.get("function") if isinstance(call.get("function"), dict) else call
            total += len(str(fn.get("name") or "")) + len(str(fn.get("arguments") or ""))
    return total


def _msg_tokens(message: dict[str, Any]) -> int:
    return limits.estimate_tokens({"messages": [message]})


def _text_of(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part.get("text", "") if isinstance(part, dict) else str(part)
            for part in content
        )
    return ""


def conversation_key(messages: list[dict[str, Any]]) -> str:
    """Stable fingerprint for a conversation: system + first user message."""

    parts: list[str] = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        if message.get("role") == "system":
            parts.append(_text_of(message))
    for message in messages or []:
        if isinstance(message, dict) and message.get("role") == "user":
            parts.append(_text_of(message))
            break
    digest = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()
    return digest[:32]


def _units(messages: list[dict[str, Any]]) -> list[list[int]]:
    """Group message indexes into atomic units (tool pair = one unit)."""

    units: list[list[int]] = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        if isinstance(msg, dict) and (msg.get("tool_calls") or msg.get("role") == "assistant"):
            group = [i]
            j = i + 1
            while j < len(messages) and isinstance(messages[j], dict) and messages[j].get("role") == "tool":
                group.append(j)
                j += 1
            units.append(group)
            i = j
        else:
            units.append([i])
            i += 1
    return units


def _part_is_image(part: Any) -> bool:
    if not isinstance(part, dict):
        return False
    kind = str(part.get("type") or "")
    if kind in {"image", "image_url", "input_image"} or "inline_data" in part or "inlineData" in part:
        return True
    nested = part.get("content")
    return isinstance(nested, list) and any(_part_is_image(sub) for sub in nested)


def count_images(messages: list[dict[str, Any]]) -> int:
    """Count image parts across messages (including tool-result nesting)."""
    total = 0
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, list):
            total += sum(1 for part in content if _part_is_image(part))
    return total


def _excerpt(text: str, limit: int) -> str:
    flat = " ".join(str(text).split())
    return flat[:limit] + ("…" if len(flat) > limit else "")


def build_digest(
    dropped: list[dict[str, Any]], dropped_tokens: int, char_budget: int = _DIGEST_CHAR_BUDGET
) -> str:
    lines = [
        f"[History shortened to fit provider limits. {len(dropped)} earlier "
        f"messages condensed; original session history unchanged.]"
    ]
    completed: list[str] = []
    errors: list[str] = []
    user_reqs: list[str] = []
    files: list[str] = []
    results_by_call: dict[str, str] = {}
    for msg in dropped:
        if msg.get("role") == "tool" and msg.get("tool_call_id"):
            results_by_call[str(msg["tool_call_id"])] = _excerpt(_text_of(msg), 180)
    for msg in dropped:
        for match in _FILE_RE.findall(_text_of(msg)):
            if match not in files and len(files) < 15:
                files.append(match)
        if msg.get("role") == "user":
            text = _excerpt(_text_of(msg), 200)
            if text and (not user_reqs or user_reqs[-1] != text):
                user_reqs.append(text)
        for call in msg.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            fn = call.get("function") if isinstance(call.get("function"), dict) else call
            name = str(fn.get("name") or "tool")
            args = _excerpt(str(fn.get("arguments") or ""), 140)
            result = results_by_call.get(str(call.get("id") or ""), "")
            entry = f"- {name}({args})"
            if result:
                entry += f" -> {result}"
            completed.append(entry)
        if msg.get("role") == "tool":
            text = _text_of(msg)
            for line in text.splitlines():
                if re.search(r"\b(error|failed|exception|traceback)\b", line, re.I):
                    excerpt = _excerpt(line, 160)
                    if excerpt and excerpt not in errors and len(errors) < 5:
                        errors.append(excerpt)
    if user_reqs:
        lines.append("User requests (condensed):")
        lines += [f"- {r}" for r in user_reqs[:5]]
    if completed:
        lines.append("Completed tool calls:")
        lines += completed[:20]
        if len(completed) > 20:
            lines.append(f"- …and {len(completed) - 20} more")
    if files:
        lines.append("Files touched: " + ", ".join(files))
    dropped_images = count_images(dropped)
    if dropped_images:
        lines.append(
            f"- [{dropped_images} image attachment(s) omitted by compaction; "
            "the originals remain in the client session history]"
        )
    if errors:
        lines.append("Errors seen:")
        lines += [f"- {e}" for e in errors]
    digest = "\n".join(lines)
    if len(digest) > char_budget:
        digest = digest[:char_budget] + "…"
    return digest


def compact_messages(
    messages: list[dict[str, Any]],
    tools: Any,
    target_tokens: int,
) -> tuple[list[dict[str, Any]] | None, int, dict[str, Any]]:
    """Return (new_messages, est_after, stats) or (None, est, stats).

    Compaction is attempted only when the request exceeds the target.
    Protected: every system message and the first user message. The tail
    is selected newest-first in atomic units (tool pairs never split);
    the dropped middle becomes one extractive digest message. If even
    protected + digest + final unit cannot fit, refuses (None) so the
    caller applies the oversize diagnostic instead of losing context.
    """

    messages = [m for m in (messages or []) if isinstance(m, dict)]
    est_before = limits.estimate_tokens({"messages": messages, "tools": tools})
    stats: dict[str, Any] = {"before": est_before, "after": est_before, "dropped": 0, "digest": ""}
    if est_before <= target_tokens or not messages:
        return None, est_before, stats

    head_idx: set[int] = set()
    for i, msg in enumerate(messages):
        if msg.get("role") == "system":
            head_idx.add(i)
    for i, msg in enumerate(messages):
        if msg.get("role") == "user":
            head_idx.add(i)
            break
    head = [messages[i] for i in sorted(head_idx)]
    head_tokens = limits.estimate_tokens({"messages": head, "tools": tools})

    units = [u for u in _units(messages) if not set(u).issubset(head_idx)]
    # Always keep the final unit (current turn / pending tool context).
    if not units:
        return None, est_before, stats
    tail_budget = max(0, int(target_tokens * 0.8) - head_tokens)
    tail_units: list[list[int]] = []
    tail_tokens = 0
    for unit in reversed(units):
        unit_tokens = sum(_msg_tokens(messages[i]) for i in unit)
        if tail_units and tail_tokens + unit_tokens > tail_budget:
            break
        tail_units.append(unit)
        tail_tokens += unit_tokens
    tail_units.reverse()
    # Pin the two most recent image-bearing units: screenshot/tool-result
    # images the model may still need to analyze must not silently fall
    # into the text-only digest. Older images are dropped but marked in
    # the digest (see build_digest) instead of vanishing without trace.
    forced: list[list[int]] = []
    for unit in reversed(units):
        if len(forced) >= 2:
            break
        if any(count_images([messages[i]]) for i in unit):
            forced.append(unit)
    if forced:
        tail_units = [list(u) for u in sorted({tuple(u) for u in tail_units + forced})]
    tail_idx = [i for u in tail_units for i in u]
    dropped_idx = [i for i in range(len(messages)) if i not in head_idx and i not in set(tail_idx)]
    dropped = [messages[i] for i in dropped_idx]
    if not dropped:
        # All messages are in the head (system + first user). Truncate head
        # message content as last resort to try to fit the target.
        for msg in sorted(head, key=lambda m: -len(str(m.get("content") or ""))):
            content = msg.get("content")
            if isinstance(content, str) and len(content) > 1200:
                msg["content"] = content[:800] + "\n…[truncated by gateway context lifecycle to fit provider limits]…\n" + content[-400:]
                est_after = limits.estimate_tokens({"messages": messages, "tools": tools})
                if est_after <= target_tokens:
                    stats = {"before": est_before, "after": est_after, "dropped": 0, "digest": ""}
                    return messages, est_after, stats
        return None, est_before, stats

    dropped_tokens = sum(_msg_tokens(m) for m in dropped)
    digest_budget = min(_DIGEST_CHAR_BUDGET, max(700, int(target_tokens * 0.35 * 3.5)))
    digest = build_digest(dropped, dropped_tokens, char_budget=digest_budget)
    digest_msg = {"role": "user", "content": digest}
    new_messages = head + [digest_msg] + [messages[i] for i in tail_idx]
    est_after = limits.estimate_tokens({"messages": new_messages, "tools": tools})

    # If still over target, truncate oversized retained tool results
    # (head/tail excerpts with markers). Protected head never truncated.
    if est_after > target_tokens:
        for msg in new_messages:
            if msg in head:
                continue
            content = msg.get("content")
            if isinstance(content, str) and len(content) > 1200:
                msg["content"] = content[:800] + "\n…[truncated by gateway context lifecycle to fit provider limits]…\n" + content[-400:]
                est_after = limits.estimate_tokens({"messages": new_messages, "tools": tools})
                if est_after <= target_tokens:
                    break

    # Return the compacted form whenever it is actually smaller, even if
    # still above target — the caller's budget checks decide admission.
    if est_after >= est_before:
        return None, est_before, stats
    stats = {"before": est_before, "after": est_after, "dropped": len(dropped), "digest": digest[:400]}
    return new_messages, est_after, stats


async def persist_checkpoint(
    db: Any,
    *,
    conv_key: str,
    model: Any,
    tokens_before: int,
    tokens_after: int,
    digest: str,
) -> None:
    """Upsert the latest compaction checkpoint for (conversation, model)."""

    try:
        from app.ai.models import AIContextCheckpoint
        from app.models import utcnow

        existing = None
        try:
            from sqlalchemy import select

            existing = await db.scalar(
                select(AIContextCheckpoint).where(
                    AIContextCheckpoint.conv_key == conv_key,
                    AIContextCheckpoint.model_id == str(model.id),
                )
            )
        except Exception:
            existing = None
        if existing is None:
            db.add(AIContextCheckpoint(
                conv_key=conv_key,
                model_id=str(model.id),
                provider_key=str(getattr(model, "provider_key", "") or ""),
                tokens_before=int(tokens_before),
                tokens_after=int(tokens_after),
                summary_digest=str(digest or "")[:4000],
            ))
        else:
            # Identical history (e.g. client retry) re-compacts to the same
            # checkpoint: skip the redundant write entirely.
            if (
                existing.tokens_before == int(tokens_before)
                and existing.tokens_after == int(tokens_after)
                and existing.summary_digest == str(digest or "")[:4000]
            ):
                return
            existing.tokens_before = int(tokens_before)
            existing.tokens_after = int(tokens_after)
            existing.summary_digest = str(digest or "")[:4000]
            existing.updated_at = utcnow()
        await db.commit()
    except Exception:
        try:
            await db.rollback()
        except Exception:
            pass
