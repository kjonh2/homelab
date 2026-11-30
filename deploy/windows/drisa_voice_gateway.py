"""
Drisa Voice Gateway — Homeland PC
WebSocket server: app Android (ou qualquer cliente) liga-se, envia áudio,
recebe transcrição, resposta LLM e TTS do backend Unsloth (via bridge
Drisa para o mundo 3D) .

Política (decidida pelo Kiko):
  - TUDO é gravado em disco (recordings/) e transcrito para o vault Obsidian.
  - Só dispositivos com token válido + device_id na allowlist têm resposta.
  - Dispositivos desconhecidos: áudio gravado + registado em Obsidian, sem resposta.

Config: gateway_config.json (port, allowlist, policies por dispositivo)
"""
import asyncio
import base64
import binascii
from contextlib import contextmanager
import json
import os
import secrets
import subprocess
import tempfile
import threading
import time
import wave
from datetime import datetime, timezone
from pathlib import Path

import websockets
from drisa_speech_text import is_utterance_echo, prepare_spoken_text
from drisa_memory import chat as memory_chat
from drisa_memory import store_turn as store_memory_turn
from drisa_model_loader import VPS_MODELS_URL, ensure_vps_llm_model_loaded
from drisa_prompt import system_prompt as build_system_prompt
from drisa_tools import codex_request

BASE = Path(os.environ.get("DRISA_HOME", str(Path.home() / "workspace" / "drisa")))
WHISPER_EXE = Path(os.environ.get("DRISA_WHISPER_EXE", r"C:\Whisper.Cpp\whisper-cli.exe"))
WHISPER_MODEL = Path(os.environ.get("DRISA_WHISPER_MODEL", r"C:\Whisper.Cpp\models\ggml-base.bin"))
VAULT = Path(os.environ.get("DRISA_VAULT_PATH", str(Path.home() / "Documents" / "Obsidian Vault" / "Drisa" / "Voice Gateway")))
RECORDINGS = BASE / "recordings"
CONFIG_PATH = BASE / "gateway_config.json"
TOKEN_PATH = BASE / "gateway_token.txt"
BRIDGE_TEXT = BASE / "drisa_text.tmp"
BRIDGE_RESP = BASE / "drisa_response.tmp"
MAX_AUDIO_BYTES = 6 * 1024 * 1024
MAX_AUDIO_BASE64_CHARS = ((MAX_AUDIO_BYTES + 2) // 3) * 4
MAX_IMAGE_BYTES = 1024 * 1024
MAX_IMAGE_BASE64_CHARS = ((MAX_IMAGE_BYTES + 2) // 3) * 4
MAX_WEBSOCKET_MESSAGE_BYTES = 8 * 1024 * 1024
STT_TIMEOUT_SECONDS = 210
LLM_TIMEOUT_SECONDS = 150
TTS_TIMEOUT_SECONDS = 150
ACTIVE_CLIENTS = set()
ACTIVE_CLIENT_POLICIES = {}


class AudioBackendBusyError(RuntimeError):
    """The audio server may still be processing the previous inference."""


async def broadcast_event(source, message):
    """Broadcast turn events only to connected clients allowed to receive them."""
    encoded = json.dumps(message, ensure_ascii=False)
    recipients = set(ACTIVE_CLIENTS)
    recipients.add(source)
    event_type = message.get("type")
    required_permission = {
        "transcript": "transcribe",
        "reply": "reply",
        "tts": "reply",
    }.get(event_type)
    if event_type == "processing":
        required_permission = {
            "llm": "reply",
            "tts": "reply",
        }.get(message.get("stage"))
    for client in recipients:
        if client is not source and required_permission:
            if not ACTIVE_CLIENT_POLICIES.get(client, {}).get(required_permission, False):
                continue
        try:
            await client.send(encoded)
        except Exception:
            ACTIVE_CLIENTS.discard(client)
            ACTIVE_CLIENT_POLICIES.pop(client, None)


async def process_text_turn(ws, device_id, user, text, policy, user_content=None):
    text = text.strip()[:4000]
    if not text:
        await ws.send(json.dumps({"type": "audio_error", "message": "A transcrição ficou vazia."}, ensure_ascii=False))
        return
    if not policy.get("transcribe"):
        await ws.send(json.dumps({"type": "audio_error", "message": "A transcrição não está autorizada para este dispositivo."}, ensure_ascii=False))
        return
    await asyncio.to_thread(log_to_obsidian, device_id, user, text)
    await broadcast_event(ws, {"type": "transcript", "text": text})
    if not policy.get("reply"):
        await ws.send(json.dumps({"type": "audio_error", "message": "A resposta da Drisa não está autorizada para este dispositivo."}, ensure_ascii=False))
        return
    await broadcast_event(ws, {
        "type": "processing", "stage": "llm",
        "message": "Transcrição recebida; a Drisa está a preparar a resposta."
    })
    await asyncio.to_thread(send_to_drisa, text, user)
    try:
        reply_call = asyncio.to_thread(llm_reply, text, user_content) if user_content is not None else asyncio.to_thread(llm_reply, text)
        reply = await asyncio.wait_for(
            reply_call, timeout=LLM_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        await broadcast_event(ws, {"type": "audio_error", "message": "A resposta do modelo demorou demasiado. Tenta novamente."})
        return
    except Exception:
        await broadcast_event(ws, {"type": "audio_error", "message": "Não consegui preparar a resposta agora."})
        return
    reply = reply.strip() if isinstance(reply, str) else ""
    if not reply:
        await broadcast_event(ws, {"type": "audio_error", "message": "Não consegui preparar a resposta agora."})
        return

    await asyncio.to_thread(send_reply_to_world, reply)
    await asyncio.to_thread(log_to_obsidian, device_id, user, reply, "drisa")
    await broadcast_event(ws, {"type": "reply", "text": reply})
    await broadcast_event(ws, {
        "type": "processing", "stage": "tts", "message": "Resposta pronta; a preparar voz da Drisa."
    })
    try:
        audio = await asyncio.wait_for(asyncio.to_thread(tts_for_selected_model, reply), timeout=TTS_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        await broadcast_event(ws, {"type": "audio_error", "message": "A geração de voz demorou demasiado."})
        return
    except Exception:
        await broadcast_event(ws, {"type": "audio_error", "message": "A Drisa respondeu, mas não conseguiu gerar o áudio."})
        return
    if not audio:
        await broadcast_event(ws, {"type": "audio_error", "message": "A Drisa respondeu, mas não conseguiu gerar o áudio."})
        return
    await broadcast_event(ws, {
        "type": "tts", "audio_b64": base64.b64encode(audio).decode(), "format": "wav_24000"
    })


async def publish_completed_turn(ws, device_id, user, text, reply, policy):
    """Relay a desktop turn that already passed through shared PostgreSQL memory."""
    text = text.strip()[:4000]
    reply = reply.strip()[:4000]
    if not text or not reply:
        await ws.send(json.dumps({"type": "audio_error", "message": "Transcrição ou resposta vazia."}, ensure_ascii=False))
        return
    if not policy.get("transcribe"):
        await ws.send(json.dumps({"type": "audio_error", "message": "A transcrição não está autorizada para este dispositivo."}, ensure_ascii=False))
        return
    if not policy.get("reply"):
        await ws.send(json.dumps({"type": "audio_error", "message": "A resposta da Drisa não está autorizada para este dispositivo."}, ensure_ascii=False))
        return

    await asyncio.to_thread(log_to_obsidian, device_id, user, text)
    await asyncio.to_thread(log_to_obsidian, device_id, user, reply, "drisa")
    await broadcast_event(ws, {"type": "transcript", "text": text})
    await broadcast_event(ws, {"type": "reply", "text": reply})
    await broadcast_event(ws, {
        "type": "processing", "stage": "tts", "message": "Resposta pronta; a preparar voz da Drisa."
    })
    try:
        audio = await asyncio.wait_for(asyncio.to_thread(tts_for_selected_model, reply), timeout=TTS_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        await broadcast_event(ws, {"type": "audio_error", "message": "A geração de voz demorou demasiado."})
        return
    except Exception:
        await broadcast_event(ws, {"type": "audio_error", "message": "A Drisa respondeu, mas não conseguiu gerar o áudio."})
        return
    if not audio:
        await broadcast_event(ws, {"type": "audio_error", "message": "A Drisa respondeu, mas não conseguiu gerar o áudio."})
        return
    await broadcast_event(ws, {
        "type": "tts", "audio_b64": base64.b64encode(audio).decode(), "format": "wav_24000"
    })

RECORDINGS.mkdir(exist_ok=True)
VAULT.mkdir(parents=True, exist_ok=True)

DEFAULT_CONFIG = {
    "port": 8765,
    "stt_engine": "api",                # "api" | "whisper" | "deepgram"
    "unsloth_url": "http://127.0.0.1:8888/v1",
    "audio_url": "http://127.0.0.1:8767/v1",
    "stt_url": "http://127.0.0.1:8767/v1",
    "stt_host": "vps",
    "stt_model": "moss",
    "fallback_stt_model": "parakeet",
    "fallback_stt_host": "vps",
    "fallback_stt_url": "http://127.0.0.1:8767/v1",
    "laptop_stt_fallback": True,
    "laptop_stt_fallback_model": "audio-cpp/audio.cpp-gguf/Parakeet-TDT-0.6B-v3-GGUF",
    "llm_host": "vps",
    "llm_model": "AtomicChat/LFM3-1.7B-Uncensored-GGUF",
    "llm_fallback_model": "AtomicChat/LFM3-1.7B-Uncensored-GGUF",
    "tts_host": "vps",
    "tts_url": "http://127.0.0.1:8767/v1",
    "tts_model": "kokoro",
    "tts_voice": "pf_dora",
    "allowlist": [],
    "policies": {},
    "unknown": {"transcribe": True, "reply": False, "priority": False}
}

_AUDIO_MODEL_ALIASES = {
    "moss": "moss",
    "moss-transcribe-diarize-gguf": "moss",
    "audio-cpp/audio.cpp-gguf/moss-transcribe-diarize-gguf": "moss",
    "moss_transcribe_diarize_q4_k": "moss",
    "parakeet": "parakeet",
    "parakeet-tdt-0.6b-v3-gguf": "parakeet",
    "audio-cpp/audio.cpp-gguf/parakeet-tdt-0.6b-v3-gguf": "parakeet",
    "parakeet_tdt_q8_0": "parakeet",
    "kokoro": "kokoro",
    "kokoro-82m-gguf": "kokoro",
    "audio-cpp/audio.cpp-gguf/kokoro-82m-gguf": "kokoro",
    "kokoro_82m_q8_0": "kokoro",
}


def _normalize_audio_model(value: str, default: str) -> str:
    key = str(value or default).strip().lower()
    return _AUDIO_MODEL_ALIASES.get(key, key)


def load_config():
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, indent=2))
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    # Keep the selected model IDs intact here: Unsloth expects full package IDs,
    # while audio.cpp on the homelab expects short IDs (moss/parakeet/kokoro).
    if cfg.get("unsloth_url") == "http://127.0.0.1:8888/v1":
        cfg["unsloth_url"] = "http://127.0.0.1:8888/v1"
    return cfg


def load_token():
    if not TOKEN_PATH.exists():
        import secrets
        TOKEN_PATH.write_text(secrets.token_hex(24))
    return TOKEN_PATH.read_text().strip()


def _unsloth_cfg():
    cfg = load_config()
    llm_host = os.environ.get("DRISA_LLM_HOST", cfg.get("llm_host", "pc")).strip().lower()
    llm_url = os.environ.get("DRISA_LLM_URL", "").strip()
    if not llm_url:
        llm_url = cfg.get("llm_url", "").strip()
    if not llm_url:
        llm_url = os.environ.get("DRISA_UNSLOTH_URL", cfg.get("unsloth_url", "http://127.0.0.1:8888/v1")).strip()
    llm_url = llm_url.rstrip("/")

    llm_key = os.environ.get("DRISA_LLM_KEY", "").strip()
    if not llm_key and llm_host == "vps":
        try:
            llm_key = (BASE / "iku_lfm3.key").read_text(encoding="utf-8").strip()
        except OSError:
            llm_key = ""
    if not llm_key and llm_host != "vps":
        llm_key = os.environ.get("DRISA_UNSLOTH_KEY", cfg.get("unsloth_key", "")).strip()

    local_url = os.environ.get("DRISA_UNSLOTH_URL", cfg.get("unsloth_url", "http://127.0.0.1:8888/v1")).strip().rstrip("/")
    audio_url = os.environ.get("DRISA_AUDIO_URL", cfg.get("audio_url", "")).strip().rstrip("/")
    homelab_audio_url = os.environ.get("DRISA_HOMELAB_AUDIO_URL", cfg.get("homelab_audio_url", "http://127.0.0.1:8766/v1")).strip().rstrip("/")
    stt_host = os.environ.get("DRISA_STT_HOST", cfg.get("stt_host", "pc")).strip().lower()
    fallback_stt_host = os.environ.get(
        "DRISA_STT_FALLBACK_HOST", cfg.get("fallback_stt_host", "pc")
    ).strip().lower()
    configured_fallback_url = os.environ.get("DRISA_STT_FALLBACK_URL", "").strip()
    if not configured_fallback_url:
        configured_fallback_url = str(cfg.get("fallback_stt_url", "")).strip()
    if not configured_fallback_url:
        configured_fallback_url = (
            audio_url if fallback_stt_host == "vps"
            else homelab_audio_url if fallback_stt_host == "homelab"
            else local_url
        )
    fallback_stt_url = configured_fallback_url.rstrip("/")
    laptop_stt_fallback_raw = os.environ.get(
        "DRISA_STT_LAPTOP_FALLBACK", cfg.get("laptop_stt_fallback", True)
    )
    laptop_stt_fallback = (
        laptop_stt_fallback_raw if isinstance(laptop_stt_fallback_raw, bool)
        else str(laptop_stt_fallback_raw).strip().lower() in ("1", "true", "yes", "on")
    )
    tts_host = os.environ.get("DRISA_TTS_HOST", cfg.get("tts_host", "pc")).strip().lower()
    stt_url = os.environ.get("DRISA_STT_URL", cfg.get("stt_url", "")).strip().rstrip("/")
    if not stt_url:
        stt_url = audio_url if stt_host in ("homelab", "vps") else local_url
    tts_url = os.environ.get("DRISA_TTS_URL", cfg.get("tts_url", "")).strip().rstrip("/")
    if not tts_url:
        tts_url = audio_url if tts_host in ("homelab", "vps") else local_url
    tts_fallback_url = os.environ.get("DRISA_TTS_FALLBACK_URL", cfg.get("tts_fallback_url", "")).strip().rstrip("/")
    if not tts_fallback_url:
        tts_fallback_url = local_url
    tts_fallback_host = os.environ.get("DRISA_TTS_FALLBACK_HOST", cfg.get("tts_fallback_host", "")).strip().lower()
    if tts_fallback_host not in ("pc", "homelab", "vps"):
        tts_fallback_host = next((host for host, url in (
            ("vps", audio_url), ("homelab", homelab_audio_url), ("pc", local_url),
        ) if url and tts_fallback_url == url.rstrip("/")), "pc")

    def model_id(value, default, host):
        selected = str(value or default).strip()
        return _normalize_audio_model(selected, default) if host in ("vps", "homelab") else selected

    return {
        "base_url": local_url,
        "key": os.environ.get("DRISA_UNSLOTH_KEY", cfg.get("unsloth_key", "")).strip(),
        "audio_url": os.environ.get("DRISA_AUDIO_URL", cfg.get("audio_url", "")).strip().rstrip("/"),
        "homelab_audio_url": homelab_audio_url,
        "audio_key": os.environ.get("DRISA_AUDIO_KEY", cfg.get("audio_key", "")).strip(),
        "stt_url": stt_url,
        "tts_url": tts_url,
        "stt_host": stt_host,
        "tts_host": tts_host,
        "tts_fallback_url": tts_fallback_url,
        "tts_fallback_host": tts_fallback_host,
        "tts_fallback_model": os.environ.get(
            "DRISA_TTS_FALLBACK_MODEL", cfg.get("tts_fallback_model", "audio-cpp/audio.cpp-gguf/Kokoro-82M-GGUF")
        ).strip(),
        "fallback_stt_host": fallback_stt_host,
        "fallback_stt_url": fallback_stt_url,
        "laptop_stt_fallback": laptop_stt_fallback,
        "laptop_stt_fallback_model": os.environ.get(
            "DRISA_STT_LOCAL_FALLBACK_MODEL",
            os.environ.get(
                "DRISA_STT_LAPTOP_FALLBACK_MODEL",
                cfg.get("laptop_stt_fallback_model", "audio-cpp/audio.cpp-gguf/Parakeet-TDT-0.6B-v3-GGUF"),
            ),
        ).strip(),
        "laptop_stt_fallback_url": local_url,
        "llm_fallback_model": os.environ.get("DRISA_LLM_FALLBACK_MODEL", cfg.get("llm_fallback_model", "AtomicChat/LFM3-1.7B-Uncensored-GGUF")),
        "tts_fallback_model": os.environ.get("DRISA_TTS_FALLBACK_MODEL", cfg.get("tts_fallback_model", "audio-cpp/audio.cpp-gguf/Kokoro-82M-GGUF")),
        "tts_laptop_fallback": str(os.environ.get(
            "DRISA_TTS_LAPTOP_FALLBACK", cfg.get("laptop_tts_fallback", True)
        )).strip().lower() in ("1", "true", "yes", "on"),
        "tts_laptop_fallback_model": os.environ.get(
            "DRISA_TTS_LOCAL_FALLBACK_MODEL",
            cfg.get("laptop_tts_fallback_model", "audio-cpp/audio.cpp-gguf/Kokoro-82M-GGUF"),
        ).strip(),
        "stt_key": os.environ.get("DRISA_STT_KEY", cfg.get("stt_key", "")).strip(),
        "tts_key": os.environ.get("DRISA_TTS_KEY", cfg.get("tts_key", "")).strip(),
        "llm_host": llm_host,
        "llm_url": llm_url,
        "llm_key": llm_key,
        "llm_fallback_url": os.environ.get("DRISA_LLM_FALLBACK_URL", cfg.get("llm_fallback_url", local_url)).strip().rstrip("/"),
        "stt_model": model_id(os.environ.get("DRISA_STT_MODEL", cfg.get("stt_model")), "moss", stt_host),
        "fallback_stt_model": model_id(os.environ.get("DRISA_STT_FALLBACK_MODEL", cfg.get("fallback_stt_model")), "parakeet", fallback_stt_host),
        "llm_model": os.environ.get("DRISA_LLM_MODEL", cfg.get("llm_model", "AtomicChat/LFM3-1.7B-Uncensored-GGUF")),
        "tts_model": model_id(os.environ.get("DRISA_TTS_MODEL", cfg.get("tts_model")), "kokoro", tts_host),
        "tts_voice": os.environ.get("DRISA_TTS_VOICE", cfg.get("tts_voice", "pf_dora")),
    }


_MODEL_CONFIG_LOCK = threading.Lock()
_AUDIO_STATE_LOCK = threading.Lock()
_AUDIO_REQUEST_LOCKS = {host: threading.Lock() for host in ("pc", "homelab", "vps")}
_AUDIO_LOCK_WAIT_SECONDS = 0.05
_HOMELAB_ACTIVE_MODEL: str | None = None
_HOMELAB_MODEL_PACKAGES = {
    "moss": {"package_id": "moss_transcribe_diarize_q4_k", "task": "asr"},
    "parakeet": {"package_id": "parakeet_tdt_q8_0", "task": "asr"},
    "kokoro": {"package_id": "kokoro_82m_q8_0", "task": "tts"},
}


@contextmanager
def _audio_request(host: str):
    """Serialize one audio backend without blocking fallback on another host."""
    lock = _AUDIO_REQUEST_LOCKS.get(host)
    if lock is None:
        raise ValueError(f"Host de áudio inválido: {host}")
    if not lock.acquire(timeout=_AUDIO_LOCK_WAIT_SECONDS):
        raise AudioBackendBusyError(f"O serviço de áudio {host} já está a processar outro pedido.")
    try:
        yield
    finally:
        lock.release()
_PC_AUDIO_CPP_MODELS = {
    "audio-cpp/audio.cpp-gguf/moss-transcribe-diarize-gguf": "audio-cpp/audio.cpp-gguf/MOSS-Transcribe-Diarize-GGUF",
    "moss": "audio-cpp/audio.cpp-gguf/MOSS-Transcribe-Diarize-GGUF",
    "moss-transcribe-diarize-gguf": "audio-cpp/audio.cpp-gguf/MOSS-Transcribe-Diarize-GGUF",
    "moss_transcribe_diarize_q4_k": "audio-cpp/audio.cpp-gguf/MOSS-Transcribe-Diarize-GGUF",
    "audio-cpp/audio.cpp-gguf/parakeet-tdt-0.6b-v3-gguf": "audio-cpp/audio.cpp-gguf/Parakeet-TDT-0.6B-v3-GGUF",
    "audiocpp-parakeet-tdt-0.6b-v3": "audio-cpp/audio.cpp-gguf/Parakeet-TDT-0.6B-v3-GGUF",
    "parakeet": "audio-cpp/audio.cpp-gguf/Parakeet-TDT-0.6B-v3-GGUF",
    "parakeet-tdt-0.6b-v3-gguf": "audio-cpp/audio.cpp-gguf/Parakeet-TDT-0.6B-v3-GGUF",
    "parakeet_tdt_q8_0": "audio-cpp/audio.cpp-gguf/Parakeet-TDT-0.6B-v3-GGUF",
}
_VPS_LLM_URL = "https://vps-4e5174e4.tail2931da.ts.net:8445/v1"
_VPS_MODELS_URL = VPS_MODELS_URL


def _is_image_generation_model(item: dict) -> bool:
    """Hide image-generation entries misclassified by the MCP catalog as LLMs."""
    identity = " ".join(str(item.get(field, "")) for field in ("id", "display_name")).lower()
    markers = ("flux-3-image", "stable-diffusion", "dall-e", "dalle", "text-to-image", "image-generation")
    return any(marker in identity for marker in markers)


def _pc_model_catalog(category: str) -> dict:
    if category not in ("llm", "stt", "tts"):
        raise ValueError("Categoria de modelo inválida.")
    import requests

    if category == "stt":
        state = _pc_audio_cpp_status(requests)
        downloaded = state.get("downloaded_models", [])
        if not isinstance(downloaded, list):
            raise RuntimeError("O Unsloth não devolveu o catálogo de modelos STT descarregados.")
        loaded_id = state.get("loaded_model") or state.get("loaded_variant")
        models = [{"id": model_id, "loaded": model_id == loaded_id}
                  for model_id in downloaded if isinstance(model_id, str)
                  and model_id.startswith("audio-cpp/audio.cpp-gguf/")]
        return {"models": models, "selected": _selected_model(load_config(), "pc", category), "message": ""}

    cfg = _unsloth_cfg()
    root = cfg["base_url"].rstrip("/").removesuffix("/v1")
    headers = {"Authorization": f"Bearer {cfg['key']}"} if cfg.get("key") else {}
    if category == "llm":
        response = requests.get(f"{root}/api/models/local", headers=headers, timeout=(5, 15))
        response.raise_for_status()
        entries = response.json().get("models", [])
        entries = [item for item in entries if isinstance(item, dict)
                   and str(item.get("task", "")).lower() == "text-generation"]
    else:
        response = requests.get(
            f"{root}/api/inference/audio/catalog", params={"source": "cache"},
            headers=headers, timeout=(5, 15),
        )
        response.raise_for_status()
        entries = response.json().get("models", [])
        entries = [item for item in entries if isinstance(item, dict)
                   and item.get("downloaded") is True
                   and str(item.get("task", "")).lower() == "tts"]

    if category == "llm":
        entries = [item for item in entries if not _is_image_generation_model(item)]
    try:
        loaded_ids = _pc_loaded_model_ids(requests, cfg)
        message = ""
    except Exception:
        # Keep the installed catalog useful during a transient status failure,
        # but tell the app that the loaded markers could not be confirmed.
        loaded_ids = set()
        message = "Não foi possível confirmar quais modelos estão carregados no portátil."
    models = [{"id": item.get("id", ""), "loaded": item.get("id") in loaded_ids}
              for item in entries if item.get("id")]
    return {"models": models, "selected": _selected_model(load_config(), "pc", category), "message": message}


_PC_SERVER_START_LOCK = threading.Lock()

def _ensure_pc_unsloth_server(requests, cfg: dict, timeout: int = 120) -> None:
    """Start the laptop inference server only when a VPS fallback needs it."""
    root = cfg["base_url"].rstrip("/").removesuffix("/v1")

    headers = {"Authorization": f"Bearer {cfg['key']}"} if cfg.get("key") else {}

    def available() -> bool:
        try:
            response = requests.get(f"{root}/api/inference/loaded-models", headers=headers, timeout=(2, 4))
            response.raise_for_status()
            return True
        except Exception:
            return False

    if available():
        return
    if os.name != "nt":
        raise RuntimeError("O servidor local de fallback não está disponível.")
    with _PC_SERVER_START_LOCK:
        if available():
            return
        executable = Path.home() / ".unsloth" / "studio" / "bin" / "unsloth.exe"
        if not executable.is_file():
            raise RuntimeError("O Unsloth Studio local não está instalado para fallback.")
        subprocess.Popen(
            [str(executable), "studio", "-H", "127.0.0.1", "-p", "8888", "--no-cloudflare"],
            cwd=str(BASE), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if available():
                return
            time.sleep(1)
    raise RuntimeError("O Unsloth Studio local não abriu a API de fallback dentro do prazo.")


def _pc_loaded_model_ids(requests, cfg: dict) -> set[str]:
    root = cfg["base_url"].rstrip("/").removesuffix("/v1")
    headers = {"Authorization": f"Bearer {cfg['key']}"} if cfg.get("key") else {}
    response = requests.get(f"{root}/api/inference/loaded-models", headers=headers, timeout=(5, 15))
    response.raise_for_status()
    payload = response.json()
    entries = payload.get("data", payload.get("models", []))
    if not isinstance(entries, list):
        raise RuntimeError("O Unsloth não devolveu a lista de modelos carregados.")
    return {str(item.get("id") or item.get("model") or item.get("model_id"))
            for item in entries if isinstance(item, dict)
            and (item.get("loaded") is not False)
            and (item.get("id") or item.get("model") or item.get("model_id"))}


def _wait_for_pc_model(requests, cfg: dict, model_id: str, timeout: int = 240) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if model_id in _pc_loaded_model_ids(requests, cfg):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(f"O modelo {model_id} não ficou pronto no portátil dentro do prazo.")
        time.sleep(min(2, remaining))


def _load_pc_llm_model(requests, model_id: str) -> str:
    cfg = _unsloth_cfg()
    _ensure_pc_unsloth_server(requests, cfg)
    root = cfg["base_url"].rstrip("/").removesuffix("/v1")
    headers = {"Authorization": f"Bearer {cfg['key']}"} if cfg.get("key") else {}
    if model_id not in _pc_loaded_model_ids(requests, cfg):
        response = requests.post(
            f"{root}/api/inference/load", json={"model_path": model_id, "engine": "auto"},
            headers=headers, timeout=(5, 260),
        )
        response.raise_for_status()
        result = response.json()
        if result.get("error") or str(result.get("status", "")).lower() in {"error", "failed", "cancelled"}:
            raise RuntimeError(str(result.get("error") or result.get("message") or "O Unsloth recusou o carregamento do modelo."))
        _wait_for_pc_model(requests, cfg, model_id)
    _save_model_selection("pc", "llm", model_id)
    return "Modelo carregado no portátil."


def _ensure_pc_llm_fallback_loaded(requests, model_id: str) -> None:
    """Load the laptop fallback without changing the VPS-first user selection."""
    cfg = _unsloth_cfg()
    _ensure_pc_unsloth_server(requests, cfg)
    if model_id in _pc_loaded_model_ids(requests, cfg):
        return
    root = cfg["base_url"].rstrip("/").removesuffix("/v1")
    headers = {"Authorization": f"Bearer {cfg['key']}"} if cfg.get("key") else {}
    response = requests.post(
        f"{root}/api/inference/load", json={"model_path": model_id, "engine": "auto"},
        headers=headers, timeout=(5, 260),
    )
    response.raise_for_status()
    result = response.json()
    if result.get("error") or str(result.get("status", "")).lower() in {"error", "failed", "cancelled"}:
        raise RuntimeError(str(result.get("error") or result.get("message") or "O Unsloth recusou o fallback local."))
    _wait_for_pc_model(requests, cfg, model_id)


def _ensure_pc_tts_fallback_loaded(requests, model_id: str) -> None:
    """Load laptop Kokoro on demand without changing the VPS-first selection."""
    cfg = _unsloth_cfg()
    _ensure_pc_unsloth_server(requests, cfg)
    if model_id in _pc_loaded_model_ids(requests, cfg):
        return
    response = requests.post(
        f"{cfg['base_url'].rstrip('/')}/audio/speech",
        json={"model": model_id, "input": "Pronto.", "response_format": "wav"},
        headers={"Authorization": f"Bearer {cfg['key']}"} if cfg.get("key") else {},
        timeout=(5, 260),
    )
    response.raise_for_status()
    _wait_for_pc_model(requests, cfg, model_id)


def _load_pc_tts_model(requests, model_id: str) -> str:
    cfg = _unsloth_cfg()
    _ensure_pc_unsloth_server(requests, cfg)
    if model_id not in _pc_loaded_model_ids(requests, cfg):
        # Studio has no standalone TTS load route. A short discarded speech
        # request uses its public OpenAI-compatible API to load and verify it.
        response = requests.post(
            f"{cfg['base_url'].rstrip('/')}/audio/speech",
            json={"model": model_id, "input": "Pronto.", "response_format": "wav"},
            headers={"Authorization": f"Bearer {cfg['key']}"} if cfg.get("key") else {},
            timeout=(5, 260),
        )
        response.raise_for_status()
        _wait_for_pc_model(requests, cfg, model_id)
    _save_model_selection("pc", "tts", model_id)
    return "Modelo carregado no portátil."


def _pc_audio_cpp_status(requests=None) -> dict:
    if requests is None:
        import requests
    cfg = _unsloth_cfg()
    _ensure_pc_unsloth_server(requests, cfg)
    root = cfg["base_url"].removesuffix("/v1")
    response = requests.get(f"{root}/api/inference/audio/stt/status", timeout=(5, 15))
    response.raise_for_status()
    state = response.json().get("audiocpp")
    if not isinstance(state, dict):
        raise RuntimeError("O audio.cpp do Unsloth não devolveu o estado STT.")
    return state


def _pc_audio_cpp_model_id(model_id: str) -> str | None:
    identity = str(model_id or "").strip().lower()
    return _PC_AUDIO_CPP_MODELS.get(identity)


def _ensure_pc_audio_cpp_model(requests, model_id: str) -> None:
    state = _pc_audio_cpp_status(requests)
    if (state.get("loaded_model") or state.get("loaded_variant")) == model_id and not state.get("loading"):
        return
    if model_id not in state.get("downloaded_models", []):
        raise RuntimeError(f"O modelo {model_id} não está descarregado no portátil.")
    cfg = _unsloth_cfg()
    root = cfg["base_url"].removesuffix("/v1")
    response = requests.post(
        f"{root}/api/inference/audio/stt/load",
        json={"model": model_id, "engine": "audiocpp", "device": "auto"},
        timeout=(5, 260),
    )
    response.raise_for_status()
    result = response.json()
    if result.get("success") is False or result.get("error"):
        raise RuntimeError(str(result.get("error") or f"Não foi possível carregar {model_id} no portátil."))
    deadline = time.monotonic() + 240
    while True:
        state = _pc_audio_cpp_status(requests)
        if (state.get("loaded_model") or state.get("loaded_variant")) == model_id and not state.get("loading"):
            return
        if state.get("error"):
            raise RuntimeError(str(state["error"]))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(f"O modelo {model_id} não ficou pronto no portátil dentro do prazo.")
        time.sleep(min(2, remaining))


def _vps_model_catalog(category: str) -> dict:
    if category != "llm":
        return _audio_service_model_catalog("vps", category)
    import requests
    key_path = BASE / "iku_lfm3.key"
    if not key_path.exists():
        raise RuntimeError("A chave privada da API da VPS não está configurada no portátil.")
    response = requests.get(_VPS_MODELS_URL, headers={"Authorization": f"Bearer {key_path.read_text(encoding='utf-8').strip()}"}, timeout=(5, 15))
    response.raise_for_status()
    body = response.json()
    models = []
    for item in body.get("data", body.get("models", [])):
        model_id = item.get("id") or item.get("model") or item.get("name")
        if not model_id:
            continue
        raw_status = item.get("status", item.get("state", ""))
        if isinstance(raw_status, dict):
            raw_status = raw_status.get("value", raw_status.get("state", ""))
        status = str(raw_status).lower()
        models.append({"id": model_id, "loaded": item.get("loaded") is True or status == "loaded"})
    return {"models": models, "selected": _selected_model(load_config(), "vps", category), "message": ""}


def _audio_service_model_catalog(host: str, category: str) -> dict:
    global _HOMELAB_ACTIVE_MODEL
    allowed = {"stt": {"moss", "parakeet"}, "tts": {"kokoro"}}
    if category not in allowed:
        raise ValueError("Categoria de modelo inválida.")
    import requests
    cfg = _unsloth_cfg()
    base_url = cfg.get("audio_url", "") if host == "vps" else (cfg.get("homelab_audio_url") or cfg.get("audio_url", ""))
    if not base_url:
        raise RuntimeError(f"O endereço do serviço de áudio de {host} não está configurado.")
    headers = {"Authorization": f"Bearer {cfg['audio_key']}"} if cfg["audio_key"] else {}
    response = requests.get(f"{base_url}/models", headers=headers, timeout=(5, 15))
    response.raise_for_status()
    payload = response.json()
    entries = payload.get("data", payload.get("models", []))
    entry_by_id = {str(item.get("id", "")): item for item in entries if isinstance(item, dict)}
    available = set(entry_by_id)
    configured = sorted(allowed[category] & available)
    with _AUDIO_STATE_LOCK:
        loaded_model = _HOMELAB_ACTIVE_MODEL
    models = [{"id": model_id, "loaded": (
        bool(entry_by_id[model_id]["loaded"]) if isinstance(entry_by_id[model_id].get("loaded"), bool)
        else model_id == loaded_model
    )} for model_id in configured]
    return {"models": models, "selected": _selected_model(load_config(), host, category), "message": ""}


def _homelab_model_catalog(category: str) -> dict:
    return _audio_service_model_catalog("homelab", category)


def _selected_model(cfg: dict, host: str, category: str) -> str:
    if category == "llm":
        if cfg.get("llm_host", "pc") != host:
            return ""
        return str(cfg.get("llm_model", ""))
    if host not in ("pc", "homelab", "vps"):
        return ""
    if cfg.get(f"{category}_host", "pc") != host:
        return ""
    selected = str(cfg.get({"stt": "stt_model", "tts": "tts_model"}.get(category, ""), ""))
    return _normalize_audio_model(selected, selected) if host in ("homelab", "vps") else selected


def model_catalog(host: str, category: str) -> dict:
    host = str(host).lower()
    category = str(category).lower()
    if host == "pc":
        return _pc_model_catalog(category)
    if host == "vps":
        return _vps_model_catalog(category)
    if host == "homelab":
        return _homelab_model_catalog(category)
    raise ValueError("Host desconhecido.")


def _save_model_selection(host: str, category: str, model_id: str) -> None:
    with _MODEL_CONFIG_LOCK:
        cfg = load_config()
        if category == "llm":
            cfg["llm_model"] = model_id
            cfg["llm_host"] = host
            cfg["llm_url"] = _VPS_LLM_URL if host == "vps" else os.environ.get("DRISA_UNSLOTH_URL", cfg.get("unsloth_url", "http://127.0.0.1:8888/v1")).rstrip("/")
            os.environ["DRISA_LLM_HOST"] = host
            os.environ["DRISA_LLM_MODEL"] = model_id
            os.environ["DRISA_LLM_URL"] = cfg["llm_url"]
        elif category == "stt" and host == "pc":
            cfg["stt_model"] = model_id
            cfg["stt_host"] = "pc"
            cfg["stt_url"] = os.environ.get("DRISA_UNSLOTH_URL", cfg.get("unsloth_url", "http://127.0.0.1:8888/v1")).rstrip("/")
            os.environ["DRISA_STT_MODEL"] = model_id
            os.environ["DRISA_STT_URL"] = cfg["stt_url"]
        elif category == "tts" and host == "pc":
            cfg["tts_model"] = model_id
            cfg["tts_host"] = "pc"
            cfg["tts_url"] = os.environ.get("DRISA_UNSLOTH_URL", cfg.get("unsloth_url", "http://127.0.0.1:8888/v1")).rstrip("/")
            os.environ["DRISA_TTS_MODEL"] = model_id
            os.environ["DRISA_TTS_URL"] = cfg["tts_url"]
        elif category == "stt" and host == "homelab":
            previous_model = _normalize_audio_model(cfg.get("stt_model"), "moss")
            fallback_model = _normalize_audio_model(cfg.get("fallback_stt_model"), "parakeet")
            if model_id != previous_model and fallback_model == model_id:
                cfg["fallback_stt_model"] = previous_model
                os.environ["DRISA_STT_FALLBACK_MODEL"] = previous_model
            cfg["stt_model"] = model_id
            cfg["stt_host"] = "homelab"
            cfg["stt_url"] = os.environ.get("DRISA_HOMELAB_AUDIO_URL", cfg.get("homelab_audio_url", "http://127.0.0.1:8766/v1")).rstrip("/")
            os.environ["DRISA_STT_MODEL"] = model_id
            os.environ["DRISA_STT_URL"] = cfg["stt_url"]
        elif category == "tts" and host == "homelab":
            cfg["tts_model"] = model_id
            cfg["tts_host"] = "homelab"
            cfg["tts_url"] = os.environ.get("DRISA_HOMELAB_AUDIO_URL", cfg.get("homelab_audio_url", "http://127.0.0.1:8766/v1")).rstrip("/")
            os.environ["DRISA_TTS_MODEL"] = model_id
            os.environ["DRISA_TTS_URL"] = cfg["tts_url"]
        elif category in ("stt", "tts") and host == "vps":
            if category == "stt":
                previous_model = _normalize_audio_model(cfg.get("stt_model"), "moss")
                fallback_model = _normalize_audio_model(cfg.get("fallback_stt_model"), "parakeet")
                if model_id != previous_model and fallback_model == model_id:
                    cfg["fallback_stt_model"] = previous_model
                    os.environ["DRISA_STT_FALLBACK_MODEL"] = previous_model
            cfg[f"{category}_model"] = model_id
            cfg[f"{category}_host"] = "vps"
            cfg[f"{category}_url"] = os.environ.get("DRISA_AUDIO_URL", cfg.get("audio_url", "http://127.0.0.1:8767/v1")).rstrip("/")
            os.environ[f"DRISA_{category.upper()}_MODEL"] = model_id
            os.environ[f"DRISA_{category.upper()}_HOST"] = "vps"
            os.environ[f"DRISA_{category.upper()}_URL"] = cfg[f"{category}_url"]
        else:
            raise ValueError("Esta categoria não pode ser carregada nesse host.")
        temp_path = CONFIG_PATH.with_suffix(".json.tmp")
        temp_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temp_path.replace(CONFIG_PATH)


def load_model_for_app(host: str, category: str, model_id: str) -> str:
    host = str(host).lower()
    category = str(category).lower()
    model_id = str(model_id).strip()
    if not model_id or len(model_id) > 300:
        raise ValueError("Seleciona um modelo válido.")
    catalog = model_catalog(host, category)
    if model_id not in {item["id"] for item in catalog["models"]}:
        raise ValueError("Esse modelo não aparece no catálogo deste host.")
    if host == "pc" and category == "stt":
        import requests
        _ensure_pc_audio_cpp_model(requests, model_id)
        _save_model_selection(host, category, model_id)
        return "Modelo carregado no portátil."
    if host == "pc":
        import requests
        if category == "llm":
            return _load_pc_llm_model(requests, model_id)
        if category == "tts":
            return _load_pc_tts_model(requests, model_id)
    if host == "vps" and category == "llm":
        key_path = BASE / "iku_lfm3.key"
        key = key_path.read_text(encoding="utf-8").strip()
        ensure_vps_llm_model_loaded(model_id, key, models_url=_VPS_MODELS_URL)
        _save_model_selection(host, category, model_id)
        return "Modelo carregado na VPS."
    if host in ("homelab", "vps") and category in ("stt", "tts"):
        package = _HOMELAB_MODEL_PACKAGES.get(model_id)
        if not package or model_id not in {item["id"] for item in catalog["models"]}:
            raise ValueError(f"Este modelo não está instalado em {host}.")
        import requests
        cfg = _unsloth_cfg()
        base_url = (cfg.get("audio_url", "") if host == "vps" else cfg.get("homelab_audio_url", cfg.get("audio_url", ""))) or cfg.get("stt_url", "") or cfg.get("tts_url", "")
        headers = {"Content-Type": "application/json"}
        if cfg["audio_key"]:
            headers["Authorization"] = f"Bearer {cfg['audio_key']}"
        with _audio_request(host):
            response = requests.post(f"{base_url}/models/load",
                                     json={"id": model_id, **package},
                                     headers=headers, timeout=(5, 260))
            response.raise_for_status()
            result = response.json()
            if result.get("success") is False or result.get("error"):
                raise RuntimeError(str(result.get("error") or "O servidor de áudio recusou o modelo."))
            _save_model_selection(host, category, model_id)
            with _AUDIO_STATE_LOCK:
                global _HOMELAB_ACTIVE_MODEL
                _HOMELAB_ACTIVE_MODEL = model_id
        return f"Modelo {model_id} carregado em {host}."
    raise ValueError("Esta categoria não pode ser carregada nesse host.")


def _recording_device_slug(device_id: str) -> str:
    """Restrict untrusted device IDs to a safe filename component."""
    safe = "".join(char if char.isascii() and (char.isalnum() or char in "_-") else "_"
                    for char in str(device_id)[:64]).strip("_")
    return safe or "unknown"


def decode_audio_payload(encoded: object) -> bytes:
    """Decode one bounded base64 RIFF/WAVE payload from the Android client."""
    if not isinstance(encoded, str) or len(encoded) > MAX_AUDIO_BASE64_CHARS:
        raise ValueError("audio payload too large or invalid")
    try:
        audio = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("audio payload is not valid base64") from exc
    if (
        len(audio) > MAX_AUDIO_BYTES
        or len(audio) < 12
        or audio[:4] != b"RIFF"
        or audio[8:12] != b"WAVE"
        or int.from_bytes(audio[4:8], "little") != len(audio) - 8
    ):
        raise ValueError("audio payload is not a bounded RIFF/WAVE file")
    return audio


def decode_image_payload(encoded: object, mime: object) -> tuple[bytes, str]:
    """Decode one small JPEG/PNG/WebP image without writing it to disk."""
    if not isinstance(encoded, str) or len(encoded) > MAX_IMAGE_BASE64_CHARS:
        raise ValueError("image payload too large or invalid")
    normalized = str(mime or "").strip().lower()
    signatures = {
        "image/jpeg": lambda data: data.startswith(b"\xff\xd8\xff"),
        "image/png": lambda data: data.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/webp": lambda data: len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP",
    }
    if normalized not in signatures:
        raise ValueError("image type not supported")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("image payload is not valid base64") from exc
    if not data or len(data) > MAX_IMAGE_BYTES or not signatures[normalized](data):
        raise ValueError("image signature invalid or payload too large")
    return data, normalized


def _auth_headers():
    cfg = _unsloth_cfg()
    headers = {"Content-Type": "application/json"}
    if cfg["key"]:
        headers["Authorization"] = f"Bearer {cfg['key']}"
    return headers


def _ensure_audio_service_model(requests, base_url: str, headers: dict, model_id: str, host: str) -> None:
    """Load a configured model before sending inference to the VPS or homelab audio service."""
    package = _HOMELAB_MODEL_PACKAGES.get(model_id)
    if not package:
        raise ValueError(f"Modelo de áudio de {host} desconhecido: {model_id}")
    response = requests.get(f"{base_url}/models", headers=headers, timeout=(5, 15))
    response.raise_for_status()
    payload = response.json()
    entries = payload.get("data", payload.get("models", []))
    model = next((item for item in entries if isinstance(item, dict) and item.get("id") == model_id), None)
    if not model:
        raise RuntimeError(f"O modelo {model_id} não está configurado em {host}.")
    if model.get("loaded") is True:
        return
    load_response = requests.post(
        f"{base_url}/models/load",
        json={"id": model_id, **package},
        headers={**headers, "Content-Type": "application/json"},
        timeout=(5, 120),
    )
    load_response.raise_for_status()
    loaded = load_response.json()
    if loaded.get("success") is False or loaded.get("error"):
        raise RuntimeError(str(loaded.get("error") or f"Não foi possível carregar {model_id}."))


def unsloth_transcribe(
    wav_path: Path,
    model: str | None = None,
    *,
    host: str | None = None,
    base_url: str | None = None,
) -> str:
    """Transcribe on the selected host, using native Unsloth APIs on the PC."""
    is_audio_service = False
    try:
        import requests
        cfg = _unsloth_cfg()
        host = (host or cfg.get("stt_host") or ("homelab" if cfg.get("audio_url") and cfg.get("stt_url") == cfg.get("audio_url") else "pc")).strip().lower()
        base_url = (base_url or cfg["stt_url"] or cfg["audio_url"] or cfg["base_url"]).rstrip("/")
        key = cfg["stt_key"] or (cfg["audio_key"] if host in ("homelab", "vps") else cfg["key"])
        files = {"file": (wav_path.name, wav_path.read_bytes(), "audio/wav")}
        data = {"model": _normalize_audio_model(model or cfg["stt_model"], model or cfg["stt_model"])}
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        is_audio_service = host in ("homelab", "vps")
        with _audio_request(host):
            if is_audio_service:
                _ensure_audio_service_model(requests, base_url, headers, data["model"], host)
            pc_model_id = _pc_audio_cpp_model_id(data["model"]) if host == "pc" else None
            if pc_model_id:
                data["model"] = pc_model_id
                _ensure_pc_audio_cpp_model(requests, pc_model_id)
                # Unsloth's audio.cpp sidecar exposes its own route; its /v1
                # OpenAI transcription route does not serve these loaded models.
                endpoint = f"{base_url.removesuffix('/v1')}/api/inference/audio/transcriptions"
                data["device"] = "auto"
            else:
                endpoint = f"{base_url}/audio/transcriptions"
            inference_timeout = 180 if is_audio_service and data["model"] == "moss" else 120
            r = requests.post(endpoint, headers=headers, files=files, data=data,
                              timeout=(5, inference_timeout))
            r.raise_for_status()
            if is_audio_service:
                with _AUDIO_STATE_LOCK:
                    global _HOMELAB_ACTIVE_MODEL
                    _HOMELAB_ACTIVE_MODEL = data["model"]
        payload = r.json()
        return (payload.get("text") or "").strip()
    except AudioBackendBusyError:
        raise
    except Exception as e:
        if is_audio_service and "requests" in locals():
            response = getattr(e, "response", None)
            is_busy = isinstance(
                e,
                (requests.exceptions.Timeout, requests.exceptions.ConnectionError),
            ) or (
                isinstance(e, requests.exceptions.HTTPError)
                and getattr(response, "status_code", None) == 503
            )
            if is_busy:
                raise AudioBackendBusyError(
                    f"{host} audio inference is busy or its outcome is unknown."
                ) from e
        print(f"[unsloth/stt] erro: {e}")
        return ""


def whisper_transcribe(wav_path: Path) -> str:
    """Fallback STT local, convertido para 16k mono se preciso."""
    try:
        prepared = wav_path.with_suffix(".16k.wav")
        try:
            import soundfile as sf
            import numpy as np
            data, sr = sf.read(str(wav_path), dtype="float32", always_2d=True)
            mono = data.mean(axis=1)
            target = 16000
            if sr != target:
                n_out = int(len(mono) * target / sr)
                x_old = np.linspace(0.0, 1.0, len(mono), endpoint=False)
                x_new = np.linspace(0.0, 1.0, n_out, endpoint=False)
                mono = np.interp(x_new, x_old, mono)
            sf.write(str(prepared), mono, target, format="WAV")
        except Exception as e:
            print(f"[prep] conversão falhou, uso original: {e}")
            prepared = wav_path
        out = subprocess.run(
            [str(WHISPER_EXE), "-m", str(WHISPER_MODEL), "-f", str(prepared),
             "-l", "auto", "-nt", "--no-prints"],
            capture_output=True, text=True, timeout=120
        )
        text = out.stdout.strip()
        return text
    except Exception as e:
        print(f"[whisper] erro: {e}")
        return ""


def log_to_obsidian(device_id: str, user: str, text: str, kind: str = "transcript"):
    """Append diário no vault. Tudo fica registado no Homeland."""
    day = datetime.now().strftime("%Y-%m-%d")
    note = VAULT / f"{day}.md"
    ts = datetime.now().strftime("%H:%M:%S")
    with open(note, "a", encoding="utf-8") as f:
        f.write(f"- **{ts}** `{device_id}` ({kind}): {text}\n")


def _omni_selected(cfg: dict | None = None) -> bool:
    cfg = cfg or _unsloth_cfg()
    return cfg.get("llm_host") == "vps" and str(cfg.get("llm_model", "")).strip() == "lfm3-omni"


def transcribe_lfm3_omni(wav_path: Path) -> str:
    """Transcribe Portuguese speech through the selected VPS Omni model."""
    import requests

    cfg = _unsloth_cfg()
    if not _omni_selected(cfg):
        return ""
    ensure_vps_llm_model_loaded("lfm3-omni", cfg["llm_key"], models_url=_VPS_MODELS_URL)
    audio = wav_path.read_bytes()
    payload = {
        "model": "lfm3-omni",
        "messages": [
            {"role": "system", "content": "Transcreve em português europeu as palavras audíveis. Devolve apenas a transcrição, sem comentários."},
            {"role": "user", "content": [{
                "type": "input_audio",
                "input_audio": {"data": base64.b64encode(audio).decode("ascii")},
            }]},
        ],
        "max_tokens": 512,
        "temperature": 0,
        "enable_thinking": False,
        "reasoning_effort": "none",
    }
    response = requests.post(
        f"{cfg['llm_url'].rstrip('/')}/chat/completions", json=payload,
        headers={"Authorization": f"Bearer {cfg['llm_key']}"}, timeout=(5, STT_TIMEOUT_SECONDS),
    )
    response.raise_for_status()
    content = response.json()["choices"][0]["message"].get("content", "")
    if isinstance(content, list):
        content = " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return str(content).strip()[:4000]


def tts_lfm3_omni(text: str) -> bytes | None:
    """Generate Drisa speech with the active VPS LFM3 Omni model."""
    import requests

    cfg = _unsloth_cfg()
    if not _omni_selected(cfg):
        return None
    ensure_vps_llm_model_loaded("lfm3-omni", cfg["llm_key"], models_url=_VPS_MODELS_URL)
    response = requests.post(
        f"{cfg['llm_url'].rstrip('/')}/audio/speech",
        json={"model": "lfm3-omni", "input": text, "voice": "female", "response_format": "wav"},
        headers={"Authorization": f"Bearer {cfg['llm_key']}"}, timeout=(5, TTS_TIMEOUT_SECONDS),
    )
    response.raise_for_status()
    audio = response.content
    if not audio.startswith(b"RIFF") or len(audio) > 6 * 1024 * 1024:
        raise ValueError("A VPS Omni não devolveu um WAV válido dentro do limite.")
    return audio


def tts_for_selected_model(text: str) -> bytes | None:
    """Use native Omni speech when selected; otherwise, or on failure, use Kokoro."""
    try:
        audio = tts_lfm3_omni(text)
        if audio:
            return audio
    except Exception as exc:
        print(f"[tts] LFM3 Omni falhou; a usar Kokoro: {type(exc).__name__}")
    return tts_kokoro(text)


def llm_reply(text: str, user_content=None) -> str:
    """Resposta da Drisa via Unsloth chat/completions."""
    try:
        import requests
        delegated = codex_request(text) if user_content is None else None
        if delegated is not None:
            spoken = prepare_spoken_text(delegated)
            if spoken:
                store_memory_turn(text, spoken)
            return spoken
        cfg = _unsloth_cfg()
        owner = os.environ.get("DRISA_OWNER_NAME", cfg.get("assistant_owner", "utilizador")).strip() or "utilizador"
        system_prompt = build_system_prompt(owner)
        primary_url, primary_model, primary_key = cfg["llm_url"], cfg["llm_model"], cfg.get("llm_key", "")
        primary_request_timeout = 45 if cfg.get("llm_host") == "vps" else 90
        reply = None
        primary_error = None
        if cfg.get("llm_host") == "vps":
            try:
                ensure_vps_llm_model_loaded(primary_model, primary_key, models_url=_VPS_MODELS_URL)
            except Exception as e:
                primary_error = e
                print(f"[llm] modelo LFM3 da VPS indisponível; a tentar fallback: {e}")
        if primary_error is None:
            try:
                reply = memory_chat(
                    text, system_prompt=system_prompt, base_url=primary_url, key=primary_key,
                    model=primary_model, max_tokens=256, temperature=0.5,
                    spoken_cleaner=prepare_spoken_text,
                    request_timeout=primary_request_timeout, user_content=user_content,
                )
            except requests.RequestException as e:
                primary_error = e
                print(f"[llm] VPS sem resposta no prazo; a tentar fallback: {type(e).__name__}")
            except Exception as e:
                print(f"[llm] memória PostgreSQL indisponível; vou tentar a API diretamente: {e}")

        def direct_reply(base_url: str, model: str, key: str, timeout_seconds: int = 90, content=None) -> str:
            headers = {"Content-Type": "application/json"}
            if key:
                headers["Authorization"] = f"Bearer {key}"
            payload = {"model": model, "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": content if content is not None else text}],
                "max_tokens": 256, "temperature": 0.5, "enable_thinking": False}
            response = requests.post(f"{base_url}/chat/completions", json=payload, headers=headers, timeout=(5, timeout_seconds))
            response.raise_for_status()
            return prepare_spoken_text(response.json()["choices"][0]["message"]["content"])

        if not reply:
            try:
                if primary_error is not None:
                    raise primary_error
                reply = direct_reply(primary_url, primary_model, primary_key, primary_request_timeout, user_content)
                if reply:
                    print("[llm] resposta gerada diretamente pela API principal")
            except Exception as primary_error:
                if cfg.get("llm_host", "vps") != "vps" or user_content is not None:
                    raise
                print(f"[llm] VPS indisponível; a tentar fallback no portátil: {primary_error}")
                fallback_url = cfg.get("llm_fallback_url", cfg.get("base_url", "http://127.0.0.1:8888/v1"))
                fallback_model = cfg.get("llm_fallback_model", primary_model)
                fallback_key = cfg.get("key", "")
                try:
                    _ensure_pc_llm_fallback_loaded(requests, fallback_model)
                    reply = memory_chat(
                        text, system_prompt=system_prompt, base_url=fallback_url, key=fallback_key,
                        model=fallback_model, max_tokens=256, temperature=0.5,
                        spoken_cleaner=prepare_spoken_text,
                        request_timeout=90, user_content=user_content,
                    )
                except Exception as e:
                    print(f"[llm] memória no fallback do portátil indisponível: {e}")
                if not reply:
                    _ensure_pc_llm_fallback_loaded(requests, fallback_model)
                    reply = direct_reply(fallback_url, fallback_model, fallback_key, 90)
                if reply:
                    print("[llm] resposta gerada pelo fallback do portátil")
        if is_utterance_echo(text, reply):
            print("[llm] resposta igual à transcrição ignorada")
            return ""
        return reply
    except Exception as e:
        print(f"[llm] erro: {e}")
        return ""


def send_to_drisa(text: str, user: str):
    """Escreve a transcrição no bridge de chat que o mundo 3D consome."""
    try:
        # The world adds its own [Tu] label and consumes/clears the first line.
        BRIDGE_TEXT.write_text(text.strip() + "\n", encoding="utf-8")
    except Exception as e:
        print(f"[bridge] erro: {e}")


def send_reply_to_world(text: str):
    """Expose the assistant reply to the Drisa world chat bridge."""
    try:
        # The world adds [Drisa] and consumes/clears this file itself.
        BRIDGE_RESP.write_text(text.strip() + "\n", encoding="utf-8")
    except Exception as e:
        print(f"[bridge] erro ao enviar resposta para o mundo: {e}")


def read_drisa_reply():
    """Lê a última resposta da Drisa no bridge (se houver)."""
    try:
        lines = BRIDGE_RESP.read_text(encoding="utf-8").strip().splitlines()
        return lines[-1] if lines else ""
    except Exception:
        return ""


def tts_kokoro(text: str) -> bytes | None:
    """Gera WAV via Unsloth Kokoro e devolve bytes (para o telemóvel reproduzir)."""
    try:
        if os.environ.get("DRISA_TTS_ENGINE", "api").strip().lower() in ("sapi", "system", "windows"):
            text_path = wave_path = None
            try:
                with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt", delete=False) as f:
                    f.write(text)
                    text_path = f.name
                with tempfile.NamedTemporaryFile("wb", suffix=".wav", delete=False) as f:
                    wave_path = f.name
                subprocess.run([
                    "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                    "-File", str(BASE / "drisa_tts_sapi.ps1"), "-TextFile", text_path, "-WaveFile", wave_path,
                ], capture_output=True, text=True, timeout=120, check=True)
                return Path(wave_path).read_bytes()
            finally:
                for path in (text_path, wave_path):
                    if path:
                        try:
                            os.remove(path)
                        except OSError:
                            pass
        import requests
        cfg = _unsloth_cfg()
        base_url = cfg.get("tts_url") or cfg.get("audio_url") or cfg["base_url"]
        tts_host = cfg.get("tts_host") or ("homelab" if base_url == cfg.get("audio_url") else "pc")

        def request_speech(url: str, model: str, host: str) -> bytes:
            remote_audio = host in ("homelab", "vps")
            key = cfg["tts_key"] or (cfg["audio_key"] if remote_audio else cfg["key"])
            payload = {"model": model, "input": text, "voice": cfg["tts_voice"], "response_format": "wav"}
            headers = {"Content-Type": "application/json"}
            if key:
                headers["Authorization"] = f"Bearer {key}"
            with _audio_request(host):
                if remote_audio:
                    _ensure_audio_service_model(requests, url, headers, model, host)
                else:
                    _ensure_pc_tts_fallback_loaded(requests, model)
                response = requests.post(f"{url}/audio/speech", json=payload, headers=headers, timeout=(5, 120))
                response.raise_for_status()
                if remote_audio:
                    with _AUDIO_STATE_LOCK:
                        global _HOMELAB_ACTIVE_MODEL
                        _HOMELAB_ACTIVE_MODEL = model
            return response.content

        try:
            return request_speech(base_url, cfg["tts_model"], tts_host)
        except Exception as primary_error:
            if tts_host != "vps":
                raise
            fallback_host = cfg.get("tts_fallback_host", "pc")
            fallback_url = cfg.get("tts_fallback_url") or cfg["base_url"]
            fallback_model = cfg["tts_fallback_model"]
            if fallback_host in ("homelab", "vps"):
                fallback_model = _normalize_audio_model(fallback_model, "kokoro")
            try:
                print(f"[tts] VPS falhou; a tentar Kokoro em {fallback_host}: {primary_error}")
                return request_speech(fallback_url, fallback_model, fallback_host)
            except Exception as fallback_error:
                if fallback_host == "pc" or not cfg.get("tts_laptop_fallback", True):
                    raise
                local_model = cfg.get("tts_laptop_fallback_model") or cfg["tts_fallback_model"]
                print(f"[tts] {fallback_host} falhou ({fallback_error}); a tentar Kokoro no portátil")
                return request_speech(cfg["base_url"], local_model, "pc")
    except Exception as e:
        print(f"[tts] erro: {e}")
        return None


def deepgram_transcribe(wav_path: Path) -> str:
    """STT via Deepgram nova-3 (multi-idioma). Key: env DEEPGRAM_API_KEY ou deepgram.key."""
    try:
        import urllib.request
        key = os.environ.get("DEEPGRAM_API_KEY", "").strip()
        if not key:
            kf = BASE / "deepgram.key"
            if kf.exists():
                key = kf.read_text().strip()
        if not key:
            return ""
        cfg = load_config()
        lang = cfg.get("deepgram_language", "multi")
        url = f"https://api.deepgram.com/v1/listen?model=nova-3&language={lang}&smart_format=true&punctuate=true"
        data = wav_path.read_bytes()
        req = urllib.request.Request(url, data=data, method="POST", headers={
            "Authorization": f"Token {key}",
            "Content-Type": "audio/wav",
        })
        with urllib.request.urlopen(req, timeout=60) as r:
            d = json.loads(r.read())
        alts = d.get("results", {}).get("channels", [{}])[0].get("alternatives", [])
        text = alts[0].get("transcript", "").strip() if alts else ""
        return text
    except Exception as e:
        print(f"[deepgram] erro: {e}")
        return ""


def transcribe(wav_path: Path) -> str:
    """Motor principal de STT (Unsloth API por defeito)."""
    cfg = load_config()
    api_cfg = _unsloth_cfg()
    stt_host = api_cfg.get("stt_host", "pc")
    stt_url = api_cfg.get("stt_url", api_cfg.get("base_url", ""))
    engine = os.environ.get("DRISA_STT_ENGINE", cfg.get("stt_engine", "api")).strip().lower()
    text = ""
    if engine in ("api", "unsloth"):
        primary = (stt_host, stt_url, api_cfg.get("stt_model", "moss"))
        fallback = (
            api_cfg.get("fallback_stt_host", stt_host),
            api_cfg.get("fallback_stt_url", stt_url),
            api_cfg.get("fallback_stt_model", "parakeet"),
        )
        attempts = [primary]
        if fallback != primary:
            attempts.append(fallback)
        if stt_host == "vps" and fallback[0] == "vps":
            homelab_url = api_cfg.get("homelab_audio_url", "").rstrip("/")
            homelab_candidates = [
                ("homelab", homelab_url, primary[2]),
                ("homelab", homelab_url, fallback[2]),
            ]
            for candidate in homelab_candidates:
                if candidate[1] and candidate not in attempts:
                    attempts.append(candidate)
        for host, url, model in attempts:
            try:
                text = unsloth_transcribe(wav_path, model, host=host, base_url=url)
            except Exception as exc:
                print(f"[stt] {host}/{model} falhou ({type(exc).__name__})")
                text = ""
            if text:
                break
        attempted_hosts = {host for host, _, _ in attempts}
        if (
            not text
            and api_cfg.get("laptop_stt_fallback", True)
            and "pc" not in attempted_hosts
            and any(host in ("vps", "homelab") for host in attempted_hosts)
        ):
            laptop_model = api_cfg.get(
                "laptop_stt_fallback_model",
                "audio-cpp/audio.cpp-gguf/Parakeet-TDT-0.6B-v3-GGUF",
            )
            # Gaming mode defers all local inference until the remote hosts fail.
            if os.environ.get("DRISA_STT_LOCAL_FALLBACK_MODEL"):
                laptop_model = os.environ["DRISA_STT_LOCAL_FALLBACK_MODEL"].strip()
            laptop_url = api_cfg.get("laptop_stt_fallback_url", api_cfg.get("base_url", ""))
            try:
                print(f"[stt] servidores remotos sem resposta; a tentar {laptop_model} no portátil")
                text = unsloth_transcribe(wav_path, laptop_model, host="pc", base_url=laptop_url)
            except Exception as exc:
                print(f"[stt] fallback do portátil falhou ({type(exc).__name__})")
                text = ""
        if not text and cfg.get("fallback_local_stt", False):
            text = whisper_transcribe(wav_path)
    elif engine == "deepgram":
        text = deepgram_transcribe(wav_path)
        if not text and cfg.get("fallback_local_stt", False):
            text = whisper_transcribe(wav_path)
    else:
        text = whisper_transcribe(wav_path)
        if not text and cfg.get("fallback_local_stt", False):
            text = unsloth_transcribe(wav_path)
    return text


async def handle_client(ws):
    cfg = load_config()
    token = load_token()
    peer = ws.remote_address
    device_id, user = "unknown", "unknown"
    authed = False
    print(f"[gateway] ligação de {peer}")

    async for raw in ws:
        try:
            msg = json.loads(raw)
        except Exception:
            continue
        if not isinstance(msg, dict):
            continue

        mtype = msg.get("type")

        if mtype == "hello":
            # A new handshake must never inherit an earlier authenticated state.
            ACTIVE_CLIENTS.discard(ws)
            ACTIVE_CLIENT_POLICIES.pop(ws, None)
            authed = False
            device_id = str(msg.get("device_id", "unknown"))[:64]
            user = str(msg.get("user", device_id))[:64]
            candidate = msg.get("token")
            if not isinstance(candidate, str) or not secrets.compare_digest(candidate, token):
                log_to_obsidian(device_id, user, "TENTATIVA COM TOKEN INVÁLIDO", "SECURITY")
                await ws.send(json.dumps({"type": "auth", "ok": False, "reason": "token"}))
                continue
            in_list = device_id in cfg["allowlist"]
            pol = cfg["policies"].get(device_id, cfg["unknown"]) if in_list else cfg["unknown"]
            authed = in_list
            if authed:
                ACTIVE_CLIENTS.add(ws)
                ACTIVE_CLIENT_POLICIES[ws] = {
                    "transcribe": bool(pol.get("transcribe")),
                    "reply": bool(pol.get("reply")),
                }
            log_to_obsidian(device_id, user,
                            f"ligado (allowlist={in_list})", "session")
            await ws.send(json.dumps({"type": "auth", "ok": in_list, "policy": pol}))
            continue

        if mtype == "text":
            if not authed:
                await ws.send(json.dumps({"type": "audio_error", "message": "Autentica o dispositivo antes de enviar texto."}, ensure_ascii=False))
                continue
            text = msg.get("text")
            if not isinstance(text, str):
                await ws.send(json.dumps({"type": "audio_error", "message": "Texto inválido."}, ensure_ascii=False))
                continue
            await process_text_turn(ws, device_id, user, text, cfg["policies"].get(device_id, cfg["unknown"]))
            continue

        if mtype == "publish":
            if not authed:
                await ws.send(json.dumps({"type": "audio_error", "message": "Autentica o dispositivo antes de publicar a conversa."}, ensure_ascii=False))
                continue
            text, reply = msg.get("text"), msg.get("reply")
            if not isinstance(text, str) or not isinstance(reply, str):
                await ws.send(json.dumps({"type": "audio_error", "message": "Transcrição ou resposta inválida."}, ensure_ascii=False))
                continue
            await publish_completed_turn(
                ws, device_id, user, text, reply,
                cfg["policies"].get(device_id, cfg["unknown"]),
            )
            continue

        if mtype in ("models_list", "models_load"):
            request_id = str(msg.get("request_id", ""))[:64]
            host = str(msg.get("host", "pc"))[:16].lower()
            category = str(msg.get("category", "llm"))[:16].lower()
            if not authed:
                await ws.send(json.dumps({"type": "model_operation", "ok": False, "request_id": request_id,
                                          "host": host, "category": category, "message": "Autentica a app antes de gerir modelos."}))
                continue
            try:
                if mtype == "models_list":
                    catalog = await asyncio.to_thread(model_catalog, host, category)
                    await ws.send(json.dumps({"type": "models_catalog", "request_id": request_id,
                                              "host": host, "category": category, **catalog}, ensure_ascii=False))
                else:
                    model_id = str(msg.get("model", ""))[:300]
                    await ws.send(json.dumps({"type": "model_operation", "ok": None, "request_id": request_id,
                                              "host": host, "category": category, "model": model_id,
                                              "message": "A carregar o modelo…"}, ensure_ascii=False))
                    message = await asyncio.to_thread(load_model_for_app, host, category, model_id)
                    await ws.send(json.dumps({"type": "model_operation", "ok": True, "request_id": request_id,
                                              "host": host, "category": category, "model": model_id,
                                              "message": message}, ensure_ascii=False))
            except Exception as e:
                await ws.send(json.dumps({"type": "model_operation", "ok": False, "request_id": request_id,
                                          "host": host, "category": category,
                                          "message": str(e)[:400]}, ensure_ascii=False))
            continue

        if mtype == "audio" and msg.get("audio_b64"):
            ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            try:
                audio = decode_audio_payload(msg["audio_b64"])
            except ValueError:
                await ws.send(json.dumps({"type": "audio_error", "message": "Áudio inválido ou demasiado grande."}, ensure_ascii=False))
                continue
            image = None
            if msg.get("image_b64") is not None:
                try:
                    image = decode_image_payload(msg["image_b64"], msg.get("image_mime"))
                except ValueError:
                    await ws.send(json.dumps({"type": "audio_error", "message": "Imagem inválida ou demasiado grande. Usa JPEG, PNG ou WebP até 1 MB."}, ensure_ascii=False))
                    continue
                if not _omni_selected():
                    await ws.send(json.dumps({"type": "audio_error", "message": "Para analisar imagens, seleciona LFM3 Omni na VPS em Modelos da Drisa."}, ensure_ascii=False))
                    continue
            wav_path = RECORDINGS / f"{ts}_{_recording_device_slug(device_id)}_{secrets.token_hex(4)}.wav"
            await asyncio.to_thread(wav_path.write_bytes, audio)

            pol = cfg["policies"].get(device_id, cfg["unknown"]) if authed else cfg["unknown"]
            async def report_error(message: str) -> None:
                await ws.send(json.dumps({"type": "audio_error", "message": message}, ensure_ascii=False))

            if not pol.get("transcribe"):
                await report_error("A transcrição não está autorizada para este dispositivo.")
                continue

            omni_audio = _omni_selected()
            transcription_message = (
                "A analisar o áudio no LFM3 Omni…" if omni_audio
                else "A transcrever com MOSS; Parakeet será usado se necessário."
            )
            await ws.send(json.dumps({
                "type": "processing", "stage": "transcription", "message": transcription_message
            }, ensure_ascii=False))
            try:
                # Keep websocket ping/pong responsive and bound each inference stage.
                if omni_audio:
                    try:
                        text = await asyncio.wait_for(
                            asyncio.to_thread(transcribe_lfm3_omni, wav_path), timeout=STT_TIMEOUT_SECONDS
                        )
                    except asyncio.TimeoutError:
                        raise
                    except Exception as exc:
                        import requests
                        if isinstance(exc, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
                            raise
                        print(f"[stt] LFM3 Omni falhou ({type(exc).__name__}); a tentar MOSS/Parakeet")
                        text = ""
                    if not text:
                        await ws.send(json.dumps({
                            "type": "processing", "stage": "transcription",
                            "message": "O LFM3 Omni não transcreveu; a tentar MOSS e Parakeet."
                        }, ensure_ascii=False))
                        text = await asyncio.wait_for(
                            asyncio.to_thread(transcribe, wav_path), timeout=STT_TIMEOUT_SECONDS
                        )
                else:
                    text = await asyncio.wait_for(
                        asyncio.to_thread(transcribe, wav_path), timeout=STT_TIMEOUT_SECONDS
                    )
            except asyncio.TimeoutError:
                await report_error("A transcrição demorou demasiado. Tenta novamente daqui a pouco.")
                continue
            except Exception:
                await report_error("Não consegui transcrever o áudio. Verifica MOSS e Parakeet.")
                continue
            text = text.strip() if isinstance(text, str) else ""
            if not text:
                await report_error("MOSS e Parakeet não conseguiram transcrever o áudio.")
                continue

            user_content = None
            if image:
                image_bytes, image_mime = image
                encoded_image = base64.b64encode(image_bytes).decode("ascii")
                user_content = [
                    {"type": "text", "text": text + "\n\nAnalisa a imagem anexada e responde ao pedido falado."},
                    {"type": "image_url", "image_url": {"url": f"data:{image_mime};base64,{encoded_image}"}},
                ]
            await process_text_turn(ws, device_id, user, text, pol, user_content=user_content)
        # type "ping" → pong
        if mtype == "ping":
            await ws.send(json.dumps({"type": "pong"}))

    print(f"[gateway] {peer} desligou ({device_id})")
    ACTIVE_CLIENTS.discard(ws)
    ACTIVE_CLIENT_POLICIES.pop(ws, None)


async def main():
    cfg = load_config()
    token = load_token()
    port = cfg.get("port", 8765)
    # Tailscale Serve forwards to loopback; keep the gateway off LAN interfaces.
    print(f"[gateway] Drisa Voice Gateway a ouvir em 127.0.0.1:{port}")
    print(f"[gateway] vault: {VAULT}")
    async with websockets.serve(
        handle_client,
        "127.0.0.1",
        port,
        max_size=MAX_WEBSOCKET_MESSAGE_BYTES,
        ping_interval=20,
        ping_timeout=20,
    ):
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
