"""Intelligent context lifecycle: adaptive context retrieval (ACR).

Long OpenCode sessions resend their entire history on every generation.
When that history outgrows a single project's per-minute token budget
(Gemini free-tier TPM), no key rotation can fit the request — the fix is
to *shrink the request representation* the gateway sends upstream, while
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
        # All messages are in the head (system + first user). Nothing to
        # drop — compaction cannot help a single oversized message.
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


# ═════════════════════════════════════════════════════════════════════
# ADAPTIVE CONTEXT RETRIEVAL (ACR) — New Context Management System
# ═════════════════════════════════════════════════════════════════════

# Default: send the most recent 20% of conversation history by default.
DEFAULT_RECENT_PERCENT = 20.0


def percentile_range_to_indices(
    total_units: int, from_percent: float, to_percent: float
) -> tuple[int, int]:
    """Convert percentage range (0-100) to unit index range [start, end).

    Percentages are clamped to [0, 100]. Boundaries map to complete
    logical units (tool pairs are never split).
    """
    from_pct = max(0.0, min(100.0, from_percent))
    to_pct = max(0.0, min(100.0, to_percent))
    if to_pct < from_pct:
        to_pct = from_pct
    start = int(total_units * from_pct / 100.0)
    end = int(total_units * to_pct / 100.0)
    if end <= start and to_pct > from_pct:
        end = start + 1
    return max(0, start), min(total_units, end)


def build_context_from_history(
    messages: list[dict[str, Any]],
    tools: Any,
    *,
    target_tokens: int,
    recent_percent: float = DEFAULT_RECENT_PERCENT,
) -> tuple[list[dict[str, Any]], int, dict[str, Any]]:
    """Build an admission-constrained context from persistent history.

    Instead of compacting (summarizing) history, we select the most recent
    portion of the conversation that fits within the token budget, starting
    from the most recent turns and working backward.

    Returns (new_messages, est_after, stats) where new_messages contains
    the system prompt + selected recent history within the token budget.
    """

    messages = [m for m in (messages or []) if isinstance(m, dict)]
    est_before = limits.estimate_tokens({"messages": messages, "tools": tools})
    stats: dict[str, Any] = {
        "before": est_before,
        "after": est_before,
        "dropped": 0,
        "retrieved_percent": recent_percent,
        "retrieved_units": 0,
        "total_units": 0,
        "digest": "",
    }
    if est_before <= target_tokens or not messages:
        stats["after"] = est_before
        return messages, est_before, stats

    # Separate protected head (system + first user) from the rest.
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

    # Non-head units (tool pairs are atomic units).
    units = [u for u in _units(messages) if not set(u).issubset(head_idx)]
    if not units:
        # Everything is in the head — nothing to drop, compaction refused.
        return None, est_before, stats

    total_units = len(units)
    stats["total_units"] = total_units

    # Select the most recent units that fit within the target budget.
    # Start from the newest unit and work backward.
    tail_budget = max(0, target_tokens - head_tokens)
    selected_units: list[list[int]] = []
    selected_tokens = 0
    for unit in reversed(units):
        unit_tokens = sum(_msg_tokens(messages[i]) for i in unit)
        if selected_units and selected_tokens + unit_tokens > tail_budget:
            break
        selected_units.append(unit)
        selected_tokens += unit_tokens
    selected_units.reverse()

    tail_idx = [i for u in selected_units for i in u]
    dropped_idx = [i for i in range(len(messages)) if i not in head_idx and i not in set(tail_idx)]
    dropped = [messages[i] for i in dropped_idx]
    stats["retrieved_units"] = len(selected_units)

    new_messages = head + [messages[i] for i in tail_idx]
    est_after = limits.estimate_tokens({"messages": new_messages, "tools": tools})

    if not dropped:
        # Everything fits in head + tail; nothing was dropped.
        stats["after"] = est_after
        return new_messages, est_after, stats

    # If still over budget after truncating dropped content, reduce tail.
    if est_after > target_tokens:
        # Try truncating oversized retained tool results first.
        truncated = False
        for msg in new_messages:
            if msg in head:
                continue
            content = msg.get("content")
            if isinstance(content, str) and len(content) > 1200:
                msg["content"] = content[:800] + "\n…[truncated by gateway context lifecycle to fit provider limits]…\n" + content[-400:]
                est_after = limits.estimate_tokens({"messages": new_messages, "tools": tools})
                truncated = True
                if est_after <= target_tokens:
                    break
        if est_after > target_tokens:
            # Still too big — drop tail units one by one until it fits
            # or nothing remains.
            while selected_units and est_after > target_tokens:
                removed_unit = selected_units.pop()
                removed_idx = set(removed_unit)
                tail_idx = [i for u in selected_units for i in u]
                new_messages = head + [messages[i] for i in tail_idx]
                est_after = limits.estimate_tokens({"messages": new_messages, "tools": tools})
            if est_after > target_tokens:
                # Even with no tail, head alone is too big — refuse compaction.
                return None, est_before, stats

    # Build stats.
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
            if msg in head or msg is digest_msg:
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
    stats = {
        "before": est_before,
        "after": est_after,
        "dropped": len(dropped),
        "retrieved_units": len(selected_units),
        "total_units": total_units,
        "digest": digest[:400],
        "retrieved_percent": recent_percent,
    }
    return new_messages, est_after, stats


def _truncate_head_to_fit(
    messages: list[dict[str, Any]],
    head: list[dict[str, Any]],
    head_tokens: int,
    target_tokens: int,
    est_before: int,
    tools: Any,
) -> tuple[list[dict[str, Any]], int, dict[str, Any]]:
    """Last resort: truncate head message content to fit the target budget."""

    new_messages = list(messages)
    for msg in sorted(head, key=lambda m: -len(str(m.get("content") or ""))):
        content = msg.get("content")
        if isinstance(content, str) and len(content) > 1200:
            msg["content"] = content[:800] + "\n…[truncated by gateway context lifecycle to fit provider limits]…\n" + content[-400:]
            est_after = limits.estimate_tokens({"messages": new_messages, "tools": tools})
            if est_after <= target_tokens:
                stats = {"before": est_before, "after": est_after, "dropped": 0, "digest": "", "retrieved_units": 0, "total_units": 0, "retrieved_percent": DEFAULT_RECENT_PERCENT}
                return new_messages, est_after, stats
    # Cannot fit even after truncation — refuse.
    stats = {"before": est_before, "after": est_before, "dropped": 0, "digest": "", "retrieved_units": 0, "total_units": 0, "retrieved_percent": DEFAULT_RECENT_PERCENT}
    return None, est_before, stats


def retrieve_history_segment(
    messages: list[dict[str, Any]],
    from_percent: float,
    to_percent: float,
    max_tokens: int | None = None,
) -> tuple[list[dict[str, Any]], int, dict[str, Any]]:
    """Retrieve a percentage range of conversation history.

    Returns (selected_messages, est_tokens, stats).  The returned messages
    are a contiguous slice of the original history covering [from_percent,
    to_percent] of the conversation, bounded by max_tokens if provided.

    Tool-call/tool-result pairs are never split — if a percentage boundary
    falls inside a pair, the entire pair is included.
    """

    messages = [m for m in (messages or []) if isinstance(m, dict)]
    units = _units(messages)
    if not units:
        return [], 0, {"units": 0, "from_percent": from_percent, "to_percent": to_percent}

    start_idx, end_idx = percentile_range_to_indices(len(units), from_percent, to_percent)
    selected_units = units[start_idx:end_idx]
    selected_idx = [i for u in selected_units for i in u]
    selected_messages = [messages[i] for i in selected_idx]

    est_tokens = limits.estimate_tokens({"messages": selected_messages, "tools": None})

    # Truncate oversized content if max_tokens is set and exceeded.
    if max_tokens is not None and est_tokens > max_tokens:
        truncated = []
        for msg in selected_messages:
            content = msg.get("content")
            if isinstance(content, str) and len(content) > 1200:
                truncated.append({
                    **msg,
                    "content": content[:600] + "\n…[truncated]…\n" + content[-300:],
                })
            else:
                truncated.append(dict(msg))
            est_tokens = limits.estimate_tokens({"messages": truncated, "tools": None})
            if est_tokens <= max_tokens:
                selected_messages = truncated
                break
        else:
            selected_messages = truncated

    stats = {
        "units": len(selected_units),
        "from_percent": from_percent,
        "to_percent": to_percent,
        "start_unit": start_idx,
        "end_unit": end_idx,
        "total_units": len(units),
    }
    return selected_messages, est_tokens, stats


async def persist_prompt(
    db: Any,
    *,
    project_id: str,
    conversation_id: str,
    turn_id: str | None,
    prompt_text: str,
    sanitized_text: str | None = None,
    prompt_index: int = 0,
) -> None:
    """Persist an exact user prompt for context retrieval and audit.

    Best-effort: failures here never break the gateway path.
    """

    try:
        from app.ai.models import AIPromptHistory

        prompt_hash = hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()
        db.add(AIPromptHistory(
            project_id=project_id,
            conversation_id=conversation_id,
            turn_id=turn_id,
            prompt_text=prompt_text,
            sanitized_text=sanitized_text or prompt_text,
            prompt_index=prompt_index,
            prompt_hash=prompt_hash,
        ))
        await db.commit()
    except Exception:
        try:
            await db.rollback()
        except Exception:
            pass


async def persist_activity(
    db: Any,
    *,
    project_id: str,
    conversation_id: str,
    turn_id: str | None,
    activity_type: str,
    activity_name: str,
    detail: str = "",
    metadata_json: str = "{}",
    outcome: str = "unknown",
) -> None:
    """Persist an activity record (no LLM needed).

    Best-effort: failures here never break the gateway path.
    """

    try:
        from app.ai.models import AIActivityHistory

        db.add(AIActivityHistory(
            project_id=project_id,
            conversation_id=conversation_id,
            turn_id=turn_id,
            activity_type=activity_type,
            activity_name=activity_name,
            detail=detail,
            metadata_json=metadata_json,
            outcome=outcome,
        ))
        await db.commit()
    except Exception:
        try:
            await db.rollback()
        except Exception:
            pass

async def get_prompt_history(
    db: Any,
    *,
    project_id: str,
    conversation_id: str,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Retrieve persisted prompts for a conversation, in chronological order.

    Returns a list of dicts with keys: prompt_index, prompt_text, sanitized_text,
    prompt_hash, created_at.
    """
    try:
        from app.ai.models import AIPromptHistory
        from sqlalchemy import select

        stmt = (
            select(AIPromptHistory)
            .where(
                AIPromptHistory.project_id == project_id,
                AIPromptHistory.conversation_id == conversation_id,
            )
            .order_by(AIPromptHistory.prompt_index)
        )
        if limit is not None:
            stmt = stmt.limit(limit)
        rows = await db.scalars(stmt)
        return [
            {
                "prompt_index": row.prompt_index,
                "prompt_text": row.prompt_text,
                "sanitized_text": row.sanitized_text,
                "prompt_hash": row.prompt_hash,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in rows
        ]
    except Exception:
        return []


async def get_activity_history(
    db: Any,
    *,
    project_id: str,
    conversation_id: str,
    activity_type: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Retrieve activity records for a conversation, in chronological order.

    Returns a list of dicts with keys: activity_type, activity_name, detail,
    metadata_json, outcome, created_at.
    """
    try:
        from app.ai.models import AIActivityHistory
        from sqlalchemy import select

        stmt = (
            select(AIActivityHistory)
            .where(
                AIActivityHistory.project_id == project_id,
                AIActivityHistory.conversation_id == conversation_id,
            )
            .order_by(AIActivityHistory.created_at)
        )
        if activity_type is not None:
            stmt = stmt.where(AIActivityHistory.activity_type == activity_type)
        if limit is not None:
            stmt = stmt.limit(limit)
        rows = await db.scalars(stmt)
        return [
            {
                "activity_type": row.activity_type,
                "activity_name": row.activity_name,
                "detail": row.detail,
                "metadata_json": row.metadata_json,
                "outcome": row.outcome,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in rows
        ]
    except Exception:
        return []
