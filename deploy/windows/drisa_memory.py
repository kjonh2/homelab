"""Encrypted PostgreSQL conversation memory and exact LFM context budgeting."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

import requests
from cryptography.fernet import Fernet

logger = logging.getLogger("drisa.memory")
CONTEXT_TARGET = 0.30
CONTEXT_TRIGGER = 0.50
IMAGE_CONTEXT_TOKEN_RESERVE = 1024
DEFAULT_CONVERSATION_ID = "kiko-main"


def _paths() -> tuple[Path, Path]:
    root = Path(os.environ.get("DRISA_HOME", Path.home() / "workspace" / "drisa"))
    return root / "drisa_memory_config.json", root / "drisa_memory_fernet.key"


def _settings() -> tuple[dict[str, Any], Fernet]:
    config_path, key_path = _paths()
    config = json.loads(config_path.read_text(encoding="utf-8"))
    cipher = Fernet(key_path.read_bytes().strip())
    return config, cipher


def _connect(config):
    import psycopg
    return psycopg.connect(config["dsn"], connect_timeout=3, autocommit=False)


def _ensure_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS drisa_conversations (
          conversation_id TEXT PRIMARY KEY,
          summary_ciphertext BYTEA NOT NULL DEFAULT ''::bytea,
          summarized_through BIGINT NOT NULL DEFAULT 0,
          updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS drisa_messages (
          id BIGSERIAL PRIMARY KEY,
          conversation_id TEXT NOT NULL REFERENCES drisa_conversations(conversation_id),
          turn_id UUID NOT NULL,
          role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
          content_ciphertext BYTEA NOT NULL,
          token_count INTEGER NOT NULL DEFAULT 0,
          created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
          UNIQUE (conversation_id, turn_id, role)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS drisa_messages_recent ON drisa_messages(conversation_id, id DESC)")


def _api_headers(key):
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


def _render_chat_template(template: str, props: dict[str, Any], messages: list[dict[str, Any]]) -> str:
    """Render the model's own template when an OpenAI server lacks /apply-template."""
    from jinja2 import nodes
    from jinja2.ext import Extension, loopcontrols
    from jinja2.sandbox import SandboxedEnvironment

    class GenerationBlock(Extension):
        tags = {"generation"}

        def parse(self, parser):
            token = next(parser.stream)
            body = parser.parse_statements(["name:endgeneration"], drop_needle=True)
            return nodes.CallBlock(self.call_method("_render"), [], [], body).set_lineno(token.lineno)

        @staticmethod
        def _render(caller):
            return caller()

    def raise_template_error(message):
        raise ValueError(str(message))

    environment = SandboxedEnvironment(extensions=[loopcontrols, GenerationBlock])
    environment.globals["raise_exception"] = raise_template_error
    rendered = environment.from_string(template).render(
        messages=messages,
        add_generation_prompt=True,
        enable_thinking=False,
        bos_token=props.get("bos_token") or "",
        eos_token=props.get("eos_token") or "",
        tools=None,
    )
    if not rendered:
        raise ValueError("O template do modelo produziu um prompt vazio")
    return rendered


def _render_and_count(base_url, key, model, messages):
    headers = _api_headers(key)
    # OpenAI-compatible chat routes live below /v1, but llama.cpp's
    # tokenizer/template/context inspection routes are mounted at the server root.
    control_url = base_url[:-3] if base_url.endswith("/v1") else base_url
    props = None
    try:
        rendered = requests.post(control_url + "/apply-template", json={"model": model, "messages": messages}, headers=headers, timeout=15)
        rendered.raise_for_status()
        prompt = rendered.json()["prompt"]
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        if status not in (404, 405):
            raise
        props = requests.get(control_url + "/props", params={"model": model}, headers=headers, timeout=10)
        props.raise_for_status()
        props_body = props.json()
        template = props_body.get("chat_template")
        if isinstance(template, dict):
            template = template.get("default") or next(iter(template.values()), None)
        if not isinstance(template, str) or not template:
            raise ValueError("O endpoint do modelo não disponibiliza um chat template")
        prompt = _render_chat_template(template, props_body, messages)

    # The rendered chat template already contains model special tokens.
    tokenized = requests.post(control_url + "/tokenize", json={"model": model, "content": prompt, "add_special": props is None}, headers=headers, timeout=15)
    tokenized.raise_for_status()
    body = tokenized.json()
    token_count = len(body.get("tokens", []))
    image_count = sum(
        1 for message in messages if isinstance(message.get("content"), list)
        for part in message["content"] if isinstance(part, dict) and part.get("type") == "image_url"
    )
    token_count += image_count * IMAGE_CONTEXT_TOKEN_RESERVE
    if props is None:
        props = requests.get(control_url + "/props", params={"model": model}, headers=headers, timeout=10)
        props.raise_for_status()
        props_body = props.json()
    context_size = int(props_body.get("n_ctx") or props_body.get("default_generation_settings", {}).get("n_ctx", 0))
    if not token_count or not context_size:
        raise ValueError("LFM não devolveu contagem de tokens ou limite de contexto")
    return token_count, context_size


def _summarize(messages, base_url, key, model, n_ctx, request_timeout=90, pending_count=1):
    """Summarize archived turns in bounded chunks, preserving recent complete turns."""
    if pending_count < 1 or pending_count >= len(messages):
        raise ValueError("Número inválido de mensagens pendentes para compactação")
    system = messages[0]
    summary = next((m["content"] for m in messages[1:] if m.get("name") == "drisa_memory_summary"), "")
    pending = messages[-pending_count:]
    turns = [m for m in messages[1:-pending_count] if m.get("name") != "drisa_memory_summary"]
    if len(turns) % 2:
        raise ValueError("O histórico a compactar não contém pares completos de turnos")

    keep = []
    # Find the newest complete turns that fit the 30% post-compaction target.
    low, high = 0, len(turns) // 2
    while low < high:
        pairs = (low + high + 1) // 2
        candidate = turns[len(turns) - pairs * 2:] + keep
        trial = [system]
        if summary:
            trial.append({"role": "system", "name": "drisa_memory_summary", "content": summary})
        trial.extend(candidate)
        trial.extend(pending)
        try:
            count, _ = _render_and_count(base_url, key, model, trial)
        except Exception:
            high = pairs - 1
            continue
        if count + 256 <= int(n_ctx * CONTEXT_TARGET):
            low = pairs
        else:
            high = pairs - 1
    if low:
        keep = turns[-low * 2:]
    old = turns[:len(turns) - len(keep)] if keep else turns
    if not old:
        return messages, summary, False, 0

    instruction = {
        "role": "system",
        "content": "Resume fielmente em português de Portugal. Preserva preferências duradouras, factos do projeto, decisões e pedidos pendentes. Exclui credenciais, chaves, códigos e detalhes transitórios. Máximo 250 tokens.",
    }
    compacted = summary
    offset = 0
    threshold = int(n_ctx * CONTEXT_TRIGGER)
    output_reserve = 256

    # Exponential search followed by binary search bounds the number of remote
    # tokenizer calls per chunk; measuring every growing prefix is O(n²) work.
    while offset < len(old):
        remaining = len(old) - offset

        def count_prefix(size):
            probe = [system]
            if compacted:
                probe.append({"role": "system", "content": "Resumo anterior (atualiza sem perder factos duradouros): " + compacted})
            probe.append(instruction)
            probe.extend(old[offset:offset + size])
            count, _ = _render_and_count(base_url, key, model, probe)
            return count

        fitting = 0
        probe_size = 1
        first_over = None
        while probe_size <= remaining:
            count = count_prefix(probe_size)
            if count + output_reserve <= threshold:
                fitting = probe_size
                if probe_size == remaining:
                    break
                probe_size = min(probe_size * 2, remaining)
            else:
                first_over = probe_size
                break

        if first_over is not None and fitting:
            low, high = fitting + 1, first_over - 1
            while low <= high:
                middle = (low + high) // 2
                count = count_prefix(middle)
                if count + output_reserve <= threshold:
                    fitting = middle
                    low = middle + 1
                else:
                    high = middle - 1

        if fitting:
            chunk_size = fitting
        else:
            # A single unusually large message may exceed the 50% chunk target,
            # but must still leave room for the summary completion in the model.
            count = count_prefix(1) if first_over is not None else count_prefix(remaining)
            if count + output_reserve >= n_ctx:
                raise ValueError("Uma mensagem excede o contexto disponível para resumo")
            chunk_size = 1

        part = old[offset:offset + chunk_size]
        prompt_messages = [system]
        if compacted:
            prompt_messages.append({"role": "system", "content": "Resumo anterior (atualiza sem perder factos duradouros): " + compacted})
        prompt_messages.append(instruction)
        prompt_messages.extend(part)
        response = requests.post(
            base_url + "/chat/completions",
            json={"model": model, "messages": prompt_messages, "max_tokens": output_reserve,
                  "temperature": 0.2, "reasoning": {"effort": "none"}, "enable_thinking": False},
            headers=_api_headers(key), timeout=request_timeout,
        )
        response.raise_for_status()
        compacted = response.json()["choices"][0]["message"]["content"].strip()
        if not compacted:
            raise ValueError("O modelo devolveu um resumo vazio")
        offset += chunk_size

    out = [system]
    if compacted:
        out.append({"role": "system", "name": "drisa_memory_summary", "content": compacted})
    out.extend(keep)
    out.extend(pending)
    return out, compacted, True, len(old)


def _summary_cursor(rows, summarized_count: int, current_cursor: int) -> int:
    """Return the last persisted message included in the new summary."""
    if summarized_count < 0 or summarized_count > len(rows):
        raise ValueError("Resumo excede as mensagens persistidas")
    return rows[summarized_count - 1][0] if summarized_count else current_cursor


def store_turn(user_text: str, assistant_text: str, *, conversation_id: str = DEFAULT_CONVERSATION_ID) -> bool:
    """Persist an externally delegated turn using the same encrypted PostgreSQL history."""
    from uuid import uuid4

    conn = None
    try:
        config, cipher = _settings()
        conn = _connect(config)
        _ensure_schema(conn)
        conn.execute("INSERT INTO drisa_conversations(conversation_id) VALUES (%s) ON CONFLICT DO NOTHING", (conversation_id,))
        conn.execute("SET LOCAL lock_timeout = '45s'")
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (conversation_id,))
        turn_id = uuid4()
        conn.execute(
            "INSERT INTO drisa_messages(conversation_id,turn_id,role,content_ciphertext,token_count) "
            "VALUES (%s,%s,'user',%s,0),(%s,%s,'assistant',%s,0)",
            (conversation_id, turn_id, cipher.encrypt(user_text.encode()),
             conversation_id, turn_id, cipher.encrypt(assistant_text.encode())),
        )
        conn.commit()
        return True
    except Exception as exc:
        if conn:
            conn.rollback()
        logger.warning("Could not save delegated conversation turn (%s)", type(exc).__name__)
        return False
    finally:
        if conn:
            conn.close()


def chat(user_text: str, *, system_prompt: str, base_url: str, key: str, model: str,
         max_tokens: int, temperature: float, conversation_id: str = DEFAULT_CONVERSATION_ID,
         spoken_cleaner=lambda value: value, request_timeout: int = 90,
         user_content: Any | None = None) -> str | None:
    """Generate a reply with shared encrypted PG history. Returns None if PG is unavailable."""
    from uuid import uuid4
    try:
        config, cipher = _settings()
        conn = _connect(config)
    except Exception as exc:
        logger.warning("PostgreSQL conversation memory unavailable (%s)", type(exc).__name__)
        return None
    try:
        _ensure_schema(conn)
        # Serialize both laptop and Android turns for this shared conversation.
        conn.execute("SET LOCAL lock_timeout = '45s'")
        # A session lock remains held across commits while network calls happen
        # outside a transaction. Closing the connection always releases it.
        conn.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (conversation_id,))
        conn.execute("INSERT INTO drisa_conversations(conversation_id) VALUES (%s) ON CONFLICT DO NOTHING", (conversation_id,))
        row = conn.execute("SELECT summary_ciphertext, summarized_through FROM drisa_conversations WHERE conversation_id=%s", (conversation_id,)).fetchone()
        summarized_through = row[1] if row else 0
        summary = cipher.decrypt(bytes(row[0])).decode("utf-8") if row and row[0] else ""
        rows = conn.execute("SELECT id, role, content_ciphertext FROM drisa_messages WHERE conversation_id=%s AND id>%s ORDER BY id", (conversation_id, row[1] if row else 0)).fetchall()
        history = [{"role": "system", "content": system_prompt}]
        if summary:
            history.append({"role": "system", "name": "drisa_memory_summary", "content": summary})
        history.extend({"role": role, "content": cipher.decrypt(bytes(content)).decode("utf-8")} for _, role, content in rows)
        user_message = {"role": "user", "content": user_content if user_content is not None else user_text}
        messages = history + [user_message]
        # Finish the read transaction before remote tokenization/summarization.
        # The session advisory lock still serializes the shared conversation.
        conn.commit()
        n_ctx = 4096
        try:
            tokens, n_ctx = _render_and_count(base_url, key, model, messages)
            if tokens + max_tokens >= n_ctx * CONTEXT_TRIGGER:
                messages, summary, changed, summarized_count = _summarize(
                    messages, base_url, key, model, n_ctx, request_timeout=request_timeout
                )
                tokens, _ = _render_and_count(base_url, key, model, messages)
                logger.info("context compacted: %s/%s tokens (%.1f%%)", tokens + max_tokens, n_ctx, 100 * (tokens + max_tokens) / n_ctx)
                if changed:
                    # Only advance across the archived prefix included in the summary.
                    # Newer complete turns retained in the prompt must be loaded again
                    # on the next request instead of silently disappearing from context.
                    last_id = _summary_cursor(rows, summarized_count, summarized_through)
                    conn.execute("SET LOCAL lock_timeout = '45s'")
                    conn.execute("UPDATE drisa_conversations SET summary_ciphertext=%s, summarized_through=%s, updated_at=now() WHERE conversation_id=%s", (cipher.encrypt(summary.encode()), last_id, conversation_id))
                    # Keep a successful compaction even if answer generation later
                    # times out; the encrypted message archive remains untouched.
                    conn.commit()
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status not in (404, 405):
                raise
            logger.warning("context measurement endpoint unavailable (HTTP %s); using saved summary only", status)
            summary_messages = [message for message in history[1:] if message.get("name") == "drisa_memory_summary"]
            messages = [history[0], *summary_messages, user_message]
        except requests.RequestException as exc:
            raise
        except Exception as exc:
            # Without a trustworthy token count, preserve only the bounded summary.
            logger.warning("context measurement/compaction failed (%s); using saved summary only", type(exc).__name__)
            summary_messages = [message for message in history[1:] if message.get("name") == "drisa_memory_summary"]
            messages = [history[0], *summary_messages, user_message]
        logger.info("context usage before generation: %s/%s tokens including %s completion reserve", tokens if 'tokens' in locals() else -1, n_ctx, max_tokens)
        response = requests.post(
            base_url + "/chat/completions",
            json={"model": model, "messages": messages, "max_tokens": max_tokens,
                  "temperature": temperature, "enable_thinking": False},
            headers=_api_headers(key), timeout=request_timeout,
        )
        response.raise_for_status()
        reply = spoken_cleaner(response.json()["choices"][0]["message"]["content"])
        if reply:
            turn_id = uuid4()
            conn.execute("SET LOCAL lock_timeout = '45s'")
            conn.execute("INSERT INTO drisa_messages(conversation_id,turn_id,role,content_ciphertext,token_count) VALUES (%s,%s,'user',%s,%s),(%s,%s,'assistant',%s,%s)", (
                conversation_id, turn_id, cipher.encrypt(user_text.encode()), 0,
                conversation_id, turn_id, cipher.encrypt(reply.encode()), 0,
            ))
        conn.commit()
        return reply
    except requests.RequestException as exc:
        conn.rollback()
        logger.warning("LLM request failed (%s)", type(exc).__name__)
        raise
    except Exception as exc:
        conn.rollback()
        logger.warning("PostgreSQL conversation memory unavailable (%s)", type(exc).__name__)
        return None
    finally:
        conn.close()

