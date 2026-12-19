"""JSON-RPC tool layer for provider-based and universal MCP instances.

Each instance advertises only the capabilities that have a healthy, enabled
implementation. Tools are executed through the shared routing engine, so a
provider instance can never leave its provider and a universal instance
follows its configured routing policy.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import catalog
from app.ai.capabilities import CAPABILITIES
from app.ai.models import MCPInstance
from app.ai.routing import RoutingError, execute, resolve_candidates
from app.routers.mcp_public import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    JsonRpcRequest,
    _error_response,
    _mcp_content,
    _protocol_shortcut,
    _result_response,
)

logger = logging.getLogger(__name__)

INSTANCE_DISABLED = -32010
CAPABILITY_UNAVAILABLE = -32011

SERVER_INFO = {
    "name": "AgentMesh AI MCP",
    "version": "1.0.0",
    "protocolVersion": "2024-11-05",
    "capabilities": {"tools": {}},
}


def _schema(
    properties: dict[str, Any] | None = None, required: list[str] | None = None
) -> dict[str, Any]:
    properties = properties or {}
    return {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
        "required": required or [],
    }


MODEL_PROP = {"type": "string", "description": "Physical model id or universal logical alias."}
OPTIONS_PROP = {"type": "object", "description": "Provider-neutral generation options."}
VARIANT_PROP = {
    "type": "string",
    "description": (
        "Optional named variety of the selected model (for example a "
        "reasoning-effort tier or a thinking mode). Use ai_list_models to see "
        "the variants each model captures."
    ),
}

TOOLS: dict[str, dict[str, Any]] = {
    "ai_list_models": {
        "description": "List the models enabled for this MCP instance.",
        "operation": "list",
        "capability": "",
        "inputSchema": _schema({"capability": {"type": "string", "description": "Optional capability filter."}}),
    },
    "ai_health": {
        "description": "Report instance health, routing policy and provider availability.",
        "operation": "health",
        "capability": "",
        "inputSchema": _schema(),
    },
    "ai_chat": {
        "description": "Chat completion using the best available model implementation.",
        "operation": "chat",
        "capability": "text.chat",
        "inputSchema": _schema(
            {
                "messages": {"type": "array", "items": {"type": "object"}},
                "prompt": {"type": "string"},
                "model": MODEL_PROP,
                "variant": VARIANT_PROP,
                "stream": {"type": "boolean"},
                "options": OPTIONS_PROP,
            }
        ),
    },
    "ai_complete": {
        "description": "Complete a text prompt.",
        "operation": "complete",
        "capability": "text.completion",
        "inputSchema": _schema(
            {
                "prompt": {"type": "string"},
                "model": MODEL_PROP,
                "variant": VARIANT_PROP,
                "options": OPTIONS_PROP,
            },
            ["prompt"],
        ),
    },
    "ai_reason": {
        "description": "Run a request that requires extended reasoning support.",
        "operation": "chat",
        "capability": "text.reasoning",
        "inputSchema": _schema(
            {
                "messages": {"type": "array", "items": {"type": "object"}},
                "prompt": {"type": "string"},
                "model": MODEL_PROP,
                "variant": VARIANT_PROP,
                "options": OPTIONS_PROP,
            }
        ),
    },
    "ai_vision": {
        "description": "Analyse an image and answer a question about it.",
        "operation": "vision",
        "capability": "vision.understanding",
        "inputSchema": _schema(
            {
                "prompt": {"type": "string"},
                "image_base64": {"type": "string"},
                "mime_type": {"type": "string"},
                "model": MODEL_PROP,
            },
            ["prompt", "image_base64"],
        ),
    },
    "ai_tool_call": {
        "description": "Run a chat completion with tool/function calling.",
        "operation": "tool_call",
        "capability": "tool_calling.function",
        "inputSchema": _schema(
            {
                "messages": {"type": "array", "items": {"type": "object"}},
                "prompt": {"type": "string"},
                "tools": {"type": "array", "items": {"type": "object"}},
                "model": MODEL_PROP,
                "variant": VARIANT_PROP,
            }
        ),
    },
    "ai_embed": {
        "description": "Create text embeddings.",
        "operation": "embed",
        "capability": "embedding.text",
        "inputSchema": _schema(
            {"input": {"type": "string"}, "model": MODEL_PROP}, ["input"]
        ),
    },
    "ai_rerank": {
        "description": "Rerank documents by relevance to a query.",
        "operation": "rerank",
        "capability": "reranking.document",
        "inputSchema": _schema(
            {
                "query": {"type": "string"},
                "documents": {"type": "array", "items": {"type": "string"}},
                "model": MODEL_PROP,
            },
            ["query", "documents"],
        ),
    },
    "ai_transcribe": {
        "description": "Transcribe base64-encoded audio to text.",
        "operation": "transcribe",
        "capability": "audio.transcription",
        "inputSchema": _schema(
            {
                "audio_base64": {"type": "string"},
                "model": MODEL_PROP,
            },
            ["audio_base64"],
        ),
    },
    "ai_speech": {
        "description": "Generate speech audio from text.",
        "operation": "speech",
        "capability": "audio.generation",
        "inputSchema": _schema(
            {
                "input": {"type": "string"},
                "voice": {"type": "string"},
                "model": MODEL_PROP,
            },
            ["input"],
        ),
    },
    "ai_analyze_audio": {
        "description": "Analyse audio input with an audio-understanding model.",
        "operation": "audio_understanding",
        "capability": "audio.understanding",
        "inputSchema": _schema(
            {
                "prompt": {"type": "string"},
                "audio_base64": {"type": "string"},
                "mime_type": {"type": "string"},
                "model": MODEL_PROP,
            },
            ["prompt", "audio_base64"],
        ),
    },
    "ai_generate_image": {
        "description": "Generate an image from a text prompt.",
        "operation": "image",
        "capability": "image.generation",
        "inputSchema": _schema(
            {
                "prompt": {"type": "string"},
                "size": {"type": "string"},
                "n": {"type": "integer"},
                "model": MODEL_PROP,
            },
            ["prompt"],
        ),
    },
    "ai_analyze_video": {
        "description": "Analyse video input with a video-understanding model.",
        "operation": "video",
        "capability": "video.understanding",
        "inputSchema": _schema(
            {
                "prompt": {"type": "string"},
                "video_base64": {"type": "string"},
                "mime_type": {"type": "string"},
                "model": MODEL_PROP,
            },
            ["prompt", "video_base64"],
        ),
    },
    "ai_generate_video": {
        "description": "Generate a video from a text prompt.",
        "operation": "video",
        "capability": "video.generation",
        "inputSchema": _schema(
            {"prompt": {"type": "string"}, "model": MODEL_PROP}, ["prompt"]
        ),
    },
}


async def _tool_available(db: AsyncSession, instance: MCPInstance, tool: dict[str, Any]) -> bool:
    capability = tool["capability"]
    if not capability:
        return True
    operation = tool["operation"]
    try:
        candidates = await resolve_candidates(db, instance, "", capability)
    except RoutingError:
        return False
    for candidate in candidates:
        spec = await catalog.resolve_provider(db, candidate.provider_key)
        if spec and operation in spec.operations:
            return True
    return False


async def tool_catalog(db: AsyncSession, instance: MCPInstance) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for name, tool in TOOLS.items():
        if not await _tool_available(db, instance, tool):
            continue
        result.append(
            {
                "name": name,
                "description": tool["description"],
                "inputSchema": tool["inputSchema"],
            }
        )
    return result


def _payload(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    prompt = str(arguments.get("prompt") or "")
    if name == "ai_chat":
        return {
            "messages": arguments.get("messages") or [],
            "prompt": prompt,
            "options": arguments.get("options") or {},
            "stream": bool(arguments.get("stream")),
            "tools": arguments.get("tools") or [],
        }
    if name == "ai_reason":
        options = dict(arguments.get("options") or {})
        options.setdefault("reasoning_effort", "high")
        return {"messages": arguments.get("messages") or [], "prompt": prompt, "options": options}
    if name == "ai_complete":
        return {"prompt": prompt, "options": arguments.get("options") or {}}
    if name == "ai_tool_call":
        return {
            "messages": arguments.get("messages") or [],
            "prompt": prompt,
            "tools": arguments.get("tools") or [],
        }
    if name == "ai_vision":
        return {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image",
                            "mime": str(arguments.get("mime_type") or "image/png"),
                            "data": str(arguments.get("image_base64") or ""),
                        },
                    ],
                }
            ]
        }
    if name == "ai_analyze_audio":
        return {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "audio",
                            "mime": str(arguments.get("mime_type") or "audio/wav"),
                            "data": str(arguments.get("audio_base64") or ""),
                        },
                    ],
                }
            ]
        }
    if name == "ai_analyze_video":
        return {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "video",
                            "mime": str(arguments.get("mime_type") or "video/mp4"),
                            "data": str(arguments.get("video_base64") or ""),
                        },
                    ],
                }
            ]
        }
    if name == "ai_embed":
        return {"input": str(arguments.get("input") or "")}
    if name == "ai_rerank":
        return {
            "query": str(arguments.get("query") or ""),
            "documents": arguments.get("documents") or [],
        }
    if name == "ai_transcribe":
        return {"audio_base64": str(arguments.get("audio_base64") or "")}
    if name == "ai_speech":
        return {
            "input": str(arguments.get("input") or ""),
            "voice": str(arguments.get("voice") or "alloy"),
        }
    if name == "ai_generate_image":
        return {
            "prompt": prompt,
            "size": arguments.get("size"),
            "n": arguments.get("n") or 1,
        }
    if name == "ai_generate_video":
        return {"prompt": prompt}
    return {}


async def _list_models_result(db: AsyncSession, instance: MCPInstance, arguments: dict[str, Any]) -> dict[str, Any]:
    capability = str(arguments.get("capability") or "")
    if capability and capability not in CAPABILITIES:
        raise RoutingError(f"Unknown capability: {capability}", "invalid_capability")
    try:
        candidates = await resolve_candidates(db, instance, "", capability)
    except RoutingError:
        candidates = []
    models: list[dict[str, Any]] = []
    for candidate in candidates:
        model = await catalog.get_model(db, candidate.model_id)
        models.append(
            {
                "id": candidate.alias or candidate.provider_model_id,
                "model": candidate.provider_model_id,
                "provider": candidate.provider_key,
                "priority": candidate.priority,
                "variants": catalog.loads(model.variants_json, []) if model else [],
            }
        )
    return {
        "instance": instance.slug,
        "type": instance.instance_type,
        "provider": instance.provider_key,
        "providers": catalog.loads(instance.provider_keys_json, []),
        "routing_policy": instance.routing_policy,
        "capability_filter": capability,
        "models": models,
    }


async def _health_result(db: AsyncSession, instance: MCPInstance) -> dict[str, Any]:
    credentials = []
    for key in ([instance.provider_key] if instance.instance_type == "provider" else catalog.loads(instance.provider_keys_json, [])):
        for row in await catalog.list_credentials(db, key):
            credentials.append(catalog.public_credential(row))
    return {
        "instance": instance.slug,
        "enabled": bool(instance.enabled),
        "type": instance.instance_type,
        "provider": instance.provider_key,
        "providers": catalog.loads(instance.provider_keys_json, []),
        "routing_policy": instance.routing_policy,
        "health_status": instance.health_status,
        "credentials": credentials,
    }


async def dispatch(
    body: JsonRpcRequest, db: AsyncSession, instance: MCPInstance
) -> dict[str, Any]:
    rpc_id = body.id
    if body.jsonrpc != "2.0":
        return _error_response(rpc_id, INVALID_REQUEST, "jsonrpc must be '2.0'.")
    if body.method == "initialize":
        return _result_response(
            rpc_id,
            {
                **SERVER_INFO,
                "name": f"{SERVER_INFO['name']}: {instance.name}",
                "instance": instance.slug,
                "instance_type": instance.instance_type,
            },
        )
    shortcut = _protocol_shortcut(body)
    if shortcut is not None:
        return shortcut
    if not instance.enabled:
        return _error_response(rpc_id, INSTANCE_DISABLED, "This MCP instance is disabled.")
    if body.method == "tools/list":
        return _result_response(rpc_id, {"tools": await tool_catalog(db, instance)})
    if body.method != "tools/call":
        return _error_response(rpc_id, METHOD_NOT_FOUND, f"Unsupported method: {body.method}")

    params = body.params or {}
    name = params.get("name")
    arguments = params.get("arguments") or {}
    if not isinstance(name, str) or not name:
        return _error_response(rpc_id, INVALID_PARAMS, "'name' is required in params.")
    if not isinstance(arguments, dict):
        return _error_response(rpc_id, INVALID_PARAMS, "'arguments' must be an object.")
    tool = TOOLS.get(name)
    if tool is None:
        return _error_response(rpc_id, METHOD_NOT_FOUND, f"Unknown tool: {name}")

    try:
        if name == "ai_list_models":
            result = await _list_models_result(db, instance, arguments)
        elif name == "ai_health":
            result = await _health_result(db, instance)
        else:
            if not await _tool_available(db, instance, tool):
                return _error_response(
                    rpc_id,
                    CAPABILITY_UNAVAILABLE,
                    f"This instance has no enabled model that supports '{tool['capability']}'.",
                    {"capability": tool["capability"]},
                )
            routed = await execute(
                db,
                instance,
                tool["operation"],
                _payload(name, arguments),
                requested_model=str(arguments.get("model") or ""),
                capability=tool["capability"],
                variant=str(arguments.get("variant") or ""),
            )
            result = {
                "ok": True,
                "instance": instance.slug,
                "instance_type": instance.instance_type,
                "provider": routed.provider_key,
                "model": routed.model_id,
                "requested_model": routed.requested_model,
                "alias": routed.alias,
                "variant": str(arguments.get("variant") or ""),
                "operation": tool["operation"],
                "capability": tool["capability"],
                "text": routed.response.text,
                "content": routed.response.content,
                "tool_calls": routed.response.tool_calls,
                "usage": routed.response.usage,
                "method": routed.response.method,
                "streamed_chunks": routed.response.streamed_chunks,
                "attempts": routed.attempts,
            }
    except RoutingError as exc:
        return _error_response(rpc_id, CAPABILITY_UNAVAILABLE, exc.message, {"code": exc.code})
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.exception("AI MCP tool %s failed", name)
        return _error_response(rpc_id, INTERNAL_ERROR, "Tool execution failed.", {"type": type(exc).__name__})
    return _result_response(rpc_id, _mcp_content(result))
