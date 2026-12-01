"""Model providers for the agent. The conversation is kept in the Claude
Messages format (content blocks); the OpenAI-compatible provider converts it
on every request, so the user can switch provider mid-conversation."""

import json
import re
import uuid

import aiohttp

# Claude models that take the server-side refusal fallback ("default" mode)
_FALLBACK_MODELS = {"claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}
MAX_TOKENS = 16000
OPENAI_TIMEOUT_S = 300


class LlmError(Exception):
    pass


class Reply:
    def __init__(self, content, stop, note=None):
        self.content = content         # list of Claude-format block dicts
        self.stop = stop               # "tool_use", "end_turn", "max_tokens", "refusal", ...
        self.note = note               # shown to the user (refusal, truncation)


def tool_id(raw):
    """Tool-use ids must match ^[A-Za-z0-9_-]+$ for Claude."""
    s = re.sub(r"[^A-Za-z0-9_-]", "_", raw or "")
    return s or "call_" + uuid.uuid4().hex[:16]

# ---------- Claude (official SDK) ----------


async def _claude(p, system, tools, history):
    try:
        import anthropic
    except ImportError:
        raise LlmError("the anthropic package is not installed on the Pi (see README, Agent)")
    client = anthropic.AsyncAnthropic(api_key=p["api_key"], base_url=p.get("base_url") or None)
    kw = dict(model=p["model"], max_tokens=MAX_TOKENS, system=system, tools=tools, messages=history,
              cache_control={"type": "ephemeral"})  # system + tools + history prefix is reused every round
    if p.get("effort"):
        kw["output_config"] = {"effort": p["effort"]}
    try:
        async with client:
            if p["model"] in _FALLBACK_MODELS and not p.get("base_url"):
                # a safety decline is retried on a fallback model inside the same call
                r = await client.beta.messages.create(
                    betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kw)
            else:
                r = await client.messages.create(**kw)
    except anthropic.AuthenticationError:
        raise LlmError("API key rejected (401)")
    except anthropic.PermissionDeniedError:
        raise LlmError("API key lacks permission for this model (403)")
    except anthropic.NotFoundError:
        raise LlmError(f"model or endpoint not found: {p['model']}")
    except anthropic.RateLimitError:
        raise LlmError("rate limited (429), try again in a minute")
    except anthropic.BadRequestError as e:
        raise LlmError(f"request rejected: {e.message}")
    except anthropic.APIStatusError as e:
        raise LlmError(f"API error {e.status_code}: {e.message}")
    except anthropic.APIConnectionError:
        raise LlmError("cannot reach the API (network)")
    # stored and sent back unchanged (thinking blocks must be replayed as they came)
    content = [b.to_dict(mode="json", exclude_none=True) for b in r.content]
    note = None
    if r.stop_reason == "refusal":
        cat = r.stop_details.category if r.stop_details else None
        note = f"the model declined this request ({cat or 'no category'})"
    elif r.stop_reason == "max_tokens":
        note = "reply cut off at the output limit"
    return Reply(content, r.stop_reason, note)

# ---------- OpenAI-compatible (Chat Completions) ----------


# Gemini (OpenAI-compatible mode) puts a "thought signature" on each tool call and wants it
# back; calls made by another model carry none, and get Google's documented placeholder.
_GEMINI_SKIP = {"google": {"thought_signature": "skip_thought_signature_validator"}}


def _oa_messages(system, history, gemini=False):
    out = [{"role": "system", "content": system}]
    for m in history:
        blocks = m["content"] if isinstance(m["content"], list) else [{"type": "text", "text": m["content"]}]
        if m["role"] == "assistant":
            text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
            calls = []
            for b in blocks:
                if b.get("type") != "tool_use":
                    continue
                c = {"id": b["id"], "type": "function",
                     "function": {"name": b["name"], "arguments": json.dumps(b.get("input") or {})}}
                extra = b.get("extra_content") or (_GEMINI_SKIP if gemini and not calls else None)
                if extra and (gemini or "google" not in extra):
                    c["extra_content"] = extra
                calls.append(c)
            msg = {"role": "assistant", "content": text}
            if calls:
                msg["tool_calls"] = calls
            out.append(msg)
            continue
        # user turn: tool results become "tool" messages, images follow as a user message
        parts, images = [], []
        for b in blocks:
            t = b.get("type")
            if t == "text":
                parts.append({"type": "text", "text": b["text"]})
            elif t == "image":
                images.append(b)
            elif t == "tool_result":
                c = b.get("content")
                if isinstance(c, list):
                    images += [x for x in c if x.get("type") == "image"]
                    c = "\n".join(x.get("text", "") for x in c if x.get("type") == "text")
                out.append({"role": "tool", "tool_call_id": b["tool_use_id"],
                            "content": ("ERROR: " if b.get("is_error") else "") + (c or "")})
        parts += [{"type": "image_url", "image_url": {
            "url": f"data:{i['source']['media_type']};base64,{i['source']['data']}"}} for i in images]
        if parts:
            out.append({"role": "user", "content": parts if images else "\n".join(x["text"] for x in parts)})
    return out


async def _openai(p, system, tools, history):
    url = (p.get("base_url") or "https://api.openai.com/v1").rstrip("/") + "/chat/completions"
    gemini = "generativelanguage.googleapis.com" in (p.get("base_url") or "") or p["model"].startswith("gemini")
    body = {"model": p["model"], "messages": _oa_messages(system, history, gemini),
            "tools": [{"type": "function", "function": {
                "name": t["name"], "description": t["description"], "parameters": t["input_schema"]}}
                for t in tools]}
    if p.get("effort"):
        body["reasoning_effort"] = p["effort"]
    headers = {"Authorization": f"Bearer {p['api_key']}"} if p.get("api_key") else {}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=OPENAI_TIMEOUT_S)) as s:
            async with s.post(url, json=body, headers=headers) as r:
                text = await r.text()
                if r.status >= 400:
                    raise LlmError(f"HTTP {r.status}: {_short(text)}")
    except aiohttp.ClientError as e:
        raise LlmError(f"cannot reach {url}: {e}")
    except TimeoutError:
        raise LlmError(f"no answer from {url} in {OPENAI_TIMEOUT_S} s")
    try:
        ch = json.loads(text)["choices"][0]
        msg = ch["message"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise LlmError(f"unexpected reply: {text[:300]}")
    content = []
    if msg.get("content"):
        content.append({"type": "text", "text": msg["content"]})
    for c in msg.get("tool_calls") or []:
        try:
            args = json.loads(c["function"].get("arguments") or "{}")
        except ValueError:
            args = {"_unparsed": c["function"].get("arguments")}
        b = {"type": "tool_use", "id": tool_id(c.get("id")), "name": c["function"]["name"],
             "input": args if isinstance(args, dict) else {}}
        if c.get("extra_content"):     # Gemini's thought signature: kept and sent back (see _oa_messages)
            b["extra_content"] = c["extra_content"]
        content.append(b)
    fin = ch.get("finish_reason")
    stop = "tool_use" if any(b["type"] == "tool_use" for b in content) else \
        "max_tokens" if fin == "length" else "end_turn"
    if not content:
        content = [{"type": "text", "text": "(empty reply)"}]
    return Reply(content, stop, "reply cut off at the output limit" if fin == "length" else None)


PROVIDERS = {"anthropic": _claude, "openai": _openai}


def _short(text):
    """An error body made readable: HTML pages (gateways, Cloudflare) become their title."""
    t = text.strip()
    if t[:1] == "<" or "<html" in t[:300].lower():
        m = re.search(r"<title[^>]*>(.*?)</title>", t, re.I | re.S)
        title = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
        return f"the server sent an error page{': ' + title[:120] if title else ''} (often: the request is too big or the gateway timed out)"
    return t[:300]


MAX_MSGS = 40                          # recent messages sent to the model
KEEP_IMAGES = 2                        # newest messages that keep their pictures


def _no_images(content):
    if not isinstance(content, list):
        return content
    out = []
    for b in content:
        if isinstance(b, dict) and b.get("type") == "image":
            out.append({"type": "text", "text": "[older picture left out]"})
        elif isinstance(b, dict) and b.get("type") == "tool_result" and isinstance(b.get("content"), list):
            out.append({**b, "content": _no_images(b["content"])})
        else:
            out.append(b)
    return out


def _has_image(content):
    return isinstance(content, list) and any(
        isinstance(b, dict) and (b.get("type") == "image" or (b.get("type") == "tool_result" and _has_image(b.get("content"))))
        for b in content)


def window(history):
    """The part of the conversation sent to the model: the last MAX_MSGS messages, cut at
    a user text message so no tool result loses its call, pictures only in the newest
    KEEP_IMAGES messages that have one. The stored history (shown on /agent) is unchanged."""
    start = max(0, len(history) - MAX_MSGS)
    while start > 0 and not (history[start]["role"] == "user" and any(
            isinstance(b, dict) and b.get("type") == "text" for b in history[start]["content"])):
        start -= 1                     # walk back to the start of a turn
    msgs = history[start:]
    if len(msgs) > MAX_MSGS * 3:       # one huge turn: its request, then its last steps from an assistant message
        tail = len(history) - MAX_MSGS
        while tail < len(history) and history[tail]["role"] != "assistant":
            tail += 1
        if tail < len(history):
            msgs = [history[start]] + history[tail:]
            start = tail - 1
    keep, out = KEEP_IMAGES, []
    for m in reversed(msgs):
        c = m["content"]
        if _has_image(c):
            if keep > 0:
                keep -= 1
            else:
                c = _no_images(c)
        out.append({"role": m["role"], "content": c})
    out.reverse()
    if start > 0 and out and out[0]["role"] == "user" and isinstance(out[0]["content"], list):
        out[0] = {"role": "user", "content": [{"type": "text", "text": f"[{start} earlier messages of this conversation are left out]"}] + out[0]["content"]}
    return out


async def complete(profile, system, tools, history):
    fn = PROVIDERS.get(profile.get("provider"))
    if not fn:
        raise LlmError(f"unknown provider {profile.get('provider')!r}")
    if not profile.get("model"):
        raise LlmError("no model set in the profile")
    # stored messages carry page-only fields (which model answered); send role + content only,
    # and only the recent part (the whole history can be megabytes of pictures)
    msgs = window(history)
    if fn is _claude:                  # Claude rejects fields it doesn't know (Gemini's signatures)
        msgs = [{"role": m["role"], "content": [
            {k: v for k, v in b.items() if k != "extra_content"} if isinstance(b, dict) and b.get("type") == "tool_use" else b
            for b in m["content"]] if isinstance(m["content"], list) else m["content"]} for m in msgs]
    return await fn(profile, system, tools, msgs)
