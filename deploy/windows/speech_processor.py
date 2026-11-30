import os
import logging
import time
import numpy as np
import sounddevice as sd
import soundfile as sf
import threading
from typing import Dict, Any
from pathlib import Path

logger = logging.getLogger(__name__)

_AUDIO_CPP_MODEL_IDS = {
    "audio-cpp/audio.cpp-gguf/moss-transcribe-diarize-gguf": "moss",
    "audio-cpp/audio.cpp-gguf/parakeet-tdt-0.6b-v3-gguf": "parakeet",
}


def _normalize_api_model_id(model: str, host: str) -> str:
    """Use the short model IDs exposed by the homelab audio.cpp server."""
    selected = (model or "").strip()
    if host.strip().lower() in {"homelab", "cluster", "vps"}:
        return _AUDIO_CPP_MODEL_IDS.get(selected.casefold(), selected)
    return selected


def _audio_request_may_still_be_running(error: Exception) -> bool:
    """Do not issue a fallback request after an uncertain remote inference."""
    try:
        import requests
    except ImportError:
        return False
    if isinstance(error, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
        return True
    response = getattr(error, "response", None)
    return (
        isinstance(error, requests.exceptions.HTTPError)
        and getattr(response, "status_code", None) == 503
    )


class SpeechProcessor:
    _whisper_lock = threading.Lock()  # Only 1 transcription at a time
    _whisper_model = None
    
    def __init__(self, model_size="base", 
                 temp_dir=None,
                 sample_rate=16000,
                 device="cpu",
                 compute_type="int8"):
        self.model_size = model_size
        self.temp_dir = temp_dir or os.path.join(
            os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "Drisa", "temp"
        )
        self.sample_rate = sample_rate
        self.device = device
        self.compute_type = compute_type
        
        # Ensure temp dir exists
        if not os.path.exists(self.temp_dir):
            os.makedirs(self.temp_dir, exist_ok=True)
        
        # Kokoro TTS
        try:
            from kokoro_tts import speak as kokoro_speak
            self.kokoro_speak = kokoro_speak
        except ImportError:
            logger.warning("KokoroTTS module not found, using placeholder")
            self.kokoro_speak = None

    def _get_model(self):
        """Lazy-load the Whisper model"""
        if SpeechProcessor._whisper_model is None:
            logger.info(f"Loading faster-whisper {self.model_size} model (device={self.device}, compute={self.compute_type})...")
            from faster_whisper import WhisperModel
            SpeechProcessor._whisper_model = WhisperModel(
                self.model_size,
                device=self.device,
                compute_type=self.compute_type,
                cpu_threads=4,
                num_workers=1
            )
            logger.info("Model loaded successfully")
        return SpeechProcessor._whisper_model

    def transcribe(self, audio_data: np.ndarray, language: str = "pt", engine: str = None) -> Dict[str, Any]:
        """Transcribe audio with a selectable engine.
        Supported engines:
        - local: faster-whisper local
        - api: unsloth/OpenAI-compatible server
        - deepgram: direct Deepgram API
        Falls back to local when the selected engine fails."""
        import os
        engine = (engine or os.environ.get("DRISA_STT_ENGINE", "api")).strip().lower()
        if engine == "deepgram":
            try:
                result = self._transcribe_deepgram(audio_data, language)
                if result.get("text"):
                    return result
                logger.warning("Deepgram sem texto, fallback local")
            except Exception as e:
                logger.warning(f"Deepgram failed ({e}), fallback local")
        elif engine == "api":
            primary_model = os.environ.get(
                "DRISA_STT_MODEL", "audio-cpp/audio.cpp-gguf/Parakeet-TDT-0.6B-v3-GGUF"
            ).strip()
            fallback_model = os.environ.get(
                "DRISA_STT_FALLBACK_MODEL", "audio-cpp/audio.cpp-gguf/MOSS-Transcribe-Diarize-GGUF"
            ).strip()
            primary_host = os.environ.get("DRISA_STT_HOST", "pc").strip().lower()
            primary_url = os.environ.get("DRISA_STT_URL", "").strip() or os.environ.get(
                "DRISA_UNSLOTH_URL", "http://127.0.0.1:8888/v1"
            ).strip()
            try:
                result = self._transcribe_api(audio_data, language, primary_model, primary_host, primary_url)
                if result.get("text"):
                    return result
                logger.warning("STT principal %s sem texto", primary_model)
            except Exception as e:
                logger.warning("STT principal %s falhou (%s)", primary_model, e)
            fallback_host = os.environ.get("DRISA_STT_FALLBACK_HOST", primary_host).strip().lower()
            fallback_url = os.environ.get("DRISA_STT_FALLBACK_URL", "").strip() or os.environ.get(
                "DRISA_UNSLOTH_URL", "http://127.0.0.1:8888/v1"
            ).strip()
            if fallback_model != primary_model or fallback_host != primary_host or fallback_url != primary_url:
                try:
                    logger.info("A tentar STT de fallback %s em %s", fallback_model, fallback_host)
                    result = self._transcribe_api(audio_data, language, fallback_model, fallback_host, fallback_url)
                    if result.get("text"):
                        return result
                    logger.warning("STT fallback %s sem texto", fallback_model)
                except Exception as e:
                    logger.warning("STT fallback %s falhou (%s)", fallback_model, e)
            if primary_host == "vps" and fallback_host == "vps":
                homelab_url = os.environ.get("DRISA_HOMELAB_AUDIO_URL", "").strip()
                if homelab_url:
                    for remote_fallback_model in dict.fromkeys((primary_model, fallback_model)):
                        try:
                            logger.info("VPS sem resposta; a tentar STT %s no homelab", remote_fallback_model)
                            result = self._transcribe_api(
                                audio_data, language, remote_fallback_model, "homelab", homelab_url
                            )
                            if result.get("text"):
                                return result
                            logger.warning("STT homelab %s sem texto", remote_fallback_model)
                        except Exception as e:
                            logger.warning("STT homelab %s falhou (%s)", remote_fallback_model, e)
                if os.environ.get("DRISA_STT_LOCAL_FALLBACK_MODEL") and os.environ.get(
                    "DRISA_STT_LAPTOP_FALLBACK", "true"
                ).strip().lower() not in ("0", "false", "no", "off"):
                    try:
                        local_url = os.environ.get("DRISA_UNSLOTH_URL", "http://127.0.0.1:8888/v1")
                        local_fallback_model = os.environ["DRISA_STT_LOCAL_FALLBACK_MODEL"].strip()
                        logger.info("VPS e homelab sem resposta; a tentar STT %s no portátil", local_fallback_model)
                        result = self._transcribe_api(
                            audio_data, language, local_fallback_model, "pc", local_url
                        )
                        if result.get("text"):
                            return result
                    except Exception as e:
                        logger.warning("STT local do portátil falhou (%s)", e)
        fallback = os.environ.get("DRISA_STT_FALLBACK", "").strip().lower()
        laptop_fallback_allowed = os.environ.get("DRISA_STT_LAPTOP_FALLBACK", "true").strip().lower() not in (
            "0", "false", "no", "off"
        )
        if laptop_fallback_allowed and fallback in ("1", "true", "yes", "local", "whisper"):
            return self._transcribe_local(audio_data, language)
        return {"text": "", "confidence": 0.0, "success": False, "error": f"{engine} stt failed"}

    def _transcribe_api(self, audio_data: np.ndarray, language: str, model: str = None,
                        host: str = None, base_url: str = None) -> Dict[str, Any]:
        """STT via servidor unsloth (/v1/audio/transcriptions)."""
        import requests, io, os, time
        import soundfile as sf
        base = (base_url or os.environ.get("DRISA_STT_URL", "").strip()
                or os.environ.get("DRISA_UNSLOTH_URL", "http://localhost:8888/v1")).rstrip("/")
        if "[IP_ADDRESS]" in base or not base.strip():
            base = "http://localhost:8888/v1"
        key = os.environ.get("DRISA_STT_KEY", "").strip()
        if not key:
            key = os.environ.get("DRISA_UNSLOTH_KEY", "").strip()
        model = model or os.environ.get(
            "DRISA_STT_MODEL", "audio-cpp/audio.cpp-gguf/Parakeet-TDT-0.6B-v3-GGUF"
        )
        stt_host = (host or os.environ.get("DRISA_STT_HOST", "pc")).strip().lower()
        model = _normalize_api_model_id(model, stt_host)
        root = base.removesuffix("/v1")
        if stt_host == "pc":
            self._ensure_pc_stt_model_loaded(model, root)
        elif stt_host in {"vps", "homelab"}:
            self._ensure_remote_audio_model_loaded(base, model)
        buf = io.BytesIO()
        sf.write(buf, audio_data.astype(np.float32), self.sample_rate, format="WAV", subtype="PCM_16")
        t0 = time.time()
        headers = {}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        if not key and stt_host in {"vps", "homelab"}:
            key = os.environ.get("DRISA_AUDIO_KEY", "").strip() or os.environ.get("DRISA_UNSLOTH_KEY", "").strip()
            if key:
                headers = {"Authorization": f"Bearer {key}"}
        endpoint = (
            f"{root}/api/inference/audio/transcriptions" if stt_host == "pc"
            else f"{base}/audio/transcriptions"
        )
        r = requests.post(
            endpoint,
            headers=headers,
            files={"file": ("chunk.wav", buf.getvalue(), "audio/wav")},
            data={"model": model, "language": language},
            timeout=180,
        )
        if not r.ok:
            logger.warning("STT endpoint HTTP %s for model %s: %s", r.status_code, model, r.text[:400])
        r.raise_for_status()
        text = (r.json().get("text") or "").strip()
        logger.info(f"STT API ({model}): '{text}' ({time.time()-t0:.1f}s)")
        if text:
            return {"text": text, "confidence": 1.0, "success": True}
        return {"text": "", "confidence": 0.0, "success": False, "error": "no speech detected"}

    def _ensure_pc_stt_model_loaded(self, model: str, root: str) -> None:
        """Load a downloaded local audio.cpp STT model through Unsloth Studio."""
        import requests

        status_url = f"{root}/api/inference/audio/stt/status"

        def read_status():
            response = requests.get(status_url, timeout=(5, 15))
            response.raise_for_status()
            state = response.json().get("audiocpp")
            if not isinstance(state, dict):
                raise RuntimeError("Unsloth não devolveu o estado do audio.cpp local")
            return state

        state = read_status()
        if (state.get("loaded_model") or state.get("loaded_variant")) == model and not state.get("loading"):
            return
        response = requests.post(
            f"{root}/api/inference/audio/stt/load",
            json={"model": model, "engine": "audiocpp", "device": "auto"}, timeout=(5, 260),
        )
        response.raise_for_status()
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            state = read_status()
            if (state.get("loaded_model") or state.get("loaded_variant")) == model and not state.get("loading"):
                return
            if state.get("error"):
                raise RuntimeError(str(state["error"]))
            time.sleep(2)
        raise TimeoutError(f"O modelo STT local {model} não ficou pronto dentro do prazo")

    def _ensure_stt_model_loaded(self, model: str) -> None:
        """Load the requested local Unsloth STT model only when it is not resident."""
        import json
        import requests

        base = os.environ.get("DRISA_UNSLOTH_URL", "http://127.0.0.1:8888/v1").rstrip("/")
        mcp_url = base.removesuffix("/v1") + "/mcp/"
        key = os.environ.get("DRISA_UNSLOTH_KEY", "").strip()
        if not key:
            key_path = Path(os.environ.get("DRISA_HOME", Path.home() / "workspace" / "drisa")) / "unsloth.key"
            try:
                key = key_path.read_text(encoding="utf-8").strip()
            except OSError:
                key = ""
        headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"

        def call_tool(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
            response = requests.post(
                mcp_url,
                headers=headers,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": name, "arguments": arguments}},
                timeout=(5, 260),
            )
            response.raise_for_status()
            envelope = None
            for line in response.text.splitlines():
                if line.startswith("data: "):
                    try:
                        envelope = json.loads(line[6:])
                    except json.JSONDecodeError:
                        continue
            if envelope is None:
                envelope = response.json()
            if envelope.get("error"):
                raise RuntimeError(str(envelope["error"].get("message", "Unsloth MCP error")))
            result = envelope.get("result", {})
            if result.get("isError"):
                detail = next((item.get("text", "") for item in result.get("content", [])
                               if item.get("type") == "text"), "Unsloth model operation failed")
                raise RuntimeError(detail[:400])
            structured = result.get("structuredContent")
            if isinstance(structured, dict):
                return structured
            for item in result.get("content", []):
                if item.get("type") == "text":
                    try:
                        parsed = json.loads(item.get("text", ""))
                        if isinstance(parsed, dict):
                            return parsed
                    except json.JSONDecodeError:
                        return {"message": item.get("text", "")}
            return {}

        catalog = call_tool("list_models", {"kind": "stt", "source": "local", "loaded_only": False})
        current = next((item for item in catalog.get("models", []) if item.get("id") == model), None)
        if current and current.get("loaded") is True:
            return
        logger.info("Loading local STT model %s", model)
        result = call_tool("load_model", {"kind": "stt", "model": model, "wait_s": 240})
        logger.info("Local STT model load finished: %s", result.get("message", "ready"))

    def _ensure_remote_audio_model_loaded(self, base: str, model: str) -> None:
        """Load a configured remote audio.cpp model when it is not resident."""
        import requests

        headers = {}
        key = os.environ.get("DRISA_UNSLOTH_KEY", "").strip()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        response = requests.get(f"{base}/models", headers=headers, timeout=(5, 15))
        response.raise_for_status()
        current = next((item for item in response.json().get("data", []) if item.get("id") == model), None)
        if current and current.get("loaded") is True:
            return
        if not current or not current.get("path"):
            raise RuntimeError(f"Remote audio model {model} has no configured model path")
        response = requests.post(
            f"{base}/models/load", headers={**headers, "Content-Type": "application/json"},
            json={key: current.get(key) for key in ("id", "path", "family", "task", "mode", "device")},
            timeout=(5, 260),
        )
        if not response.ok:
            raise RuntimeError(f"Remote model load HTTP {response.status_code}: {response.text[:400]}")
        response.raise_for_status()
        if response.json().get("success") is False:
            raise RuntimeError(f"Remote audio model {model} could not be loaded")
        logger.info("Remote audio model loaded: %s", model)

    def _transcribe_deepgram(self, audio_data: np.ndarray, language: str = "pt") -> Dict[str, Any]:
        """STT via Deepgram direto, usando deepgram.key ou env DEEPGRAM_API_KEY."""
        import io, os, time, requests
        import soundfile as sf
        key = os.environ.get("DEEPGRAM_API_KEY", "").strip()
        if not key:
            key_file = os.path.join(os.path.dirname(__file__), "deepgram.key")
            if os.path.exists(key_file):
                with open(key_file, "r", encoding="utf-8") as f:
                    key = f.read().strip()
        if not key:
            return {"text": "", "confidence": 0.0, "success": False, "error": "missing deepgram key"}
        model = os.environ.get("DRISA_DEEPGRAM_MODEL", "nova-3")
        lang = os.environ.get("DRISA_DEEPGRAM_LANGUAGE", language or "pt")
        if lang in ("pt", "pt-pt", "portuguese", "português"):
            lang = "pt"
        elif lang in ("en", "english"):
            lang = "en"
        elif lang not in ("multi", "auto"):
            lang = "multi"
        buf = io.BytesIO()
        sf.write(buf, audio_data.astype(np.float32), self.sample_rate, format="WAV", subtype="PCM_16")
        t0 = time.time()
        url = f"https://api.deepgram.com/v1/listen?model={model}&language={lang}&smart_format=true&punctuate=true"
        r = requests.post(
            url,
            headers={"Authorization": f"Token {key}", "Content-Type": "audio/wav"},
            data=buf.getvalue(),
            timeout=180,
        )
        r.raise_for_status()
        payload = r.json()
        text = ""
        try:
            text = (payload["results"]["channels"][0]["alternatives"][0]["transcript"] or "").strip()
        except Exception:
            text = (payload.get("results", {}).get("channels", [{}])[0].get("alternatives", [{}])[0].get("transcript") or "").strip()
        logger.info(f"Deepgram ({model}/{lang}): '{text}' ({time.time()-t0:.1f}s)")
        if text:
            return {"text": text, "confidence": 1.0, "success": True}
        return {"text": "", "confidence": 0.0, "success": False, "error": "no speech detected"}

    def _transcribe_local(self, audio_data: np.ndarray, language: str = "pt") -> Dict[str, Any]:
        """Transcribe audio using faster-whisper (local, CPU int8)"""
        with self._whisper_lock:
            try:
                model = self._get_model()

                # Accept either ndarray or a WAV file path
                if isinstance(audio_data, (str, bytes, os.PathLike)):
                    import soundfile as sf
                    audio_data, _sr = sf.read(str(audio_data), dtype="float32")
                    if _sr != self.sample_rate:
                        logger.warning(f"Loaded WAV sample_rate={_sr}, expected {self.sample_rate}")
                # Ensure audio is float32 mono
                if len(audio_data.shape) > 1:
                    audio_data = audio_data.flatten()
                audio_data = audio_data.astype(np.float32)

                logger.info(f"Transcribing {len(audio_data)} samples...")

                # Transcribe
                segments, info = model.transcribe(
                    audio_data,
                    language=language if language != "auto" else None,
                    beam_size=5,
                    vad_filter=False,  # Disable internal VAD, we use our own
                )

                # Collect all segments
                text = ""
                for segment in segments:
                    text += segment.text + " "

                text = text.strip()
                logger.info(f"Transcription: '{text}' (lang: {info.language}, prob: {info.language_probability:.2f})")

                if text:
                    return {"text": text, "confidence": info.language_probability, "success": True}
                else:
                    logger.warning("faster-whisper returned empty text, trying whisper.cpp fallback")
                    return self._transcribe_whisper_cpp(audio_data, language)

            except Exception as e:
                logger.error(f"STT Error: {e}")
                return self._transcribe_whisper_cpp(audio_data, language, error=str(e))


    def _transcribe_whisper_cpp(self, audio_data: np.ndarray, language: str = "pt", error: str = "") -> Dict[str, Any]:
        """Transcribe with whisper.cpp CLI as a reliable local fallback."""
        import subprocess, tempfile, os, time
        from pathlib import Path

        try:
            if isinstance(audio_data, (str, bytes, os.PathLike)):
                wav_path = Path(str(audio_data))
            else:
                if len(audio_data.shape) > 1:
                    audio_data = audio_data.flatten()
                audio_data = audio_data.astype(np.float32)
                tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False, dir=self.temp_dir)
                tmp.close()
                wav_path = Path(tmp.name)
                import soundfile as sf
                sf.write(str(wav_path), audio_data, self.sample_rate)

            exe = r"C:\Whisper.Cpp\whisper-cli.exe"
            model = r"C:\Whisper.Cpp\models\ggml-base.bin"
            out_prefix = wav_path.with_suffix("")
            cmd = [
                exe,
                "-m", model,
                "-f", str(wav_path),
                "-l", language if language else "pt",
                "-otxt",
                "-of", str(out_prefix),
            ]
            t0 = time.time()
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            txt_path = Path(str(out_prefix) + ".txt")
            text = txt_path.read_text(encoding="utf-8", errors="ignore").strip() if txt_path.exists() else ""
            logger.info(f"whisper.cpp rc={r.returncode} text='{text}'")
            if text:
                return {"text": text, "confidence": 1.0, "success": True, "provider": "whisper.cpp"}
            return {"text": "", "confidence": 0.0, "success": False, "error": error or "whisper.cpp returned empty"}
        except Exception as e:
            logger.error(f"whisper.cpp fallback failed: {e}")
            return {"text": "", "confidence": 0.0, "success": False, "error": str(e)}

    def synthesize_speech(self, text: str, language: str = "pt") -> Dict[str, Any]:
        """Synthesize speech — API Kokoro (rápida, default) ou Kokoro local torch (lento).
        DRISA_TTS_ENGINE=api (default) | local."""
        import os
        logger.info(f"Synthesizing: {text}")

        engine = os.environ.get("DRISA_TTS_ENGINE", "api").strip().lower()
        if engine == "api":
            try:
                return self._tts_api(text)
            except Exception as e:
                logger.warning(f"TTS API failed ({e}), fallback kokoro local")

        fallback = os.environ.get("DRISA_TTS_FALLBACK", "").strip().lower()
        if fallback in ("1", "true", "yes", "local", "kokoro") and self.kokoro_speak:
            try:
                # Kokoro speak generates and plays audio via sounddevice
                self.kokoro_speak(text)
                return {"success": True, "audio_file_path": "", "provider": "kokoro"}
            except Exception as e:
                logger.error(f"TTS Error: {e}")
                return {"success": False, "error": str(e), "provider": "kokoro"}
        logger.warning("No TTS fallback enabled")
        return {"success": False, "error": "TTS API failed", "provider": "api"}

    def _tts_api(self, text: str) -> Dict[str, Any]:
        """TTS via servidor unsloth (Kokoro GGUF, /v1/audio/speech) — toca via sounddevice."""
        import requests, io, os, time
        import sounddevice as sd
        import soundfile as sf
        voice = os.environ.get("DRISA_TTS_VOICE", "pf_dora")
        primary_url = os.environ.get("DRISA_TTS_URL", "").strip() or os.environ.get(
            "DRISA_UNSLOTH_URL", "http://localhost:8888/v1"
        )
        if "[IP_ADDRESS]" in primary_url or not primary_url.strip():
            primary_url = "http://localhost:8888/v1"
        primary_host = os.environ.get("DRISA_TTS_HOST", "pc").strip().lower()
        primary_model = os.environ.get("DRISA_TTS_MODEL", "kokoro")
        primary_key = os.environ.get("DRISA_TTS_KEY", "").strip()
        if not primary_key:
            primary_key = os.environ.get("DRISA_AUDIO_KEY", "").strip() if primary_host in {"vps", "homelab"} else os.environ.get("DRISA_UNSLOTH_KEY", "").strip()

        def request_audio(base: str, model: str, host: str, key: str):
            base = base.rstrip("/")
            if host != "pc":
                self._ensure_remote_audio_model_loaded(base, model)
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            response = requests.post(
                f"{base}/audio/speech", headers=headers,
                json={"model": model, "input": text, "voice": voice, "response_format": "wav"},
                timeout=120,
            )
            response.raise_for_status()
            return response

        t0 = time.time()
        try:
            r = request_audio(primary_url, primary_model, primary_host, primary_key)
            model = primary_model
        except Exception as primary_error:
            if primary_host != "vps":
                raise
            fallback_url = os.environ.get("DRISA_TTS_FALLBACK_URL", "").strip() or os.environ.get(
                "DRISA_UNSLOTH_URL", "http://127.0.0.1:8888/v1"
            ).strip()
            fallback_model = os.environ.get(
                "DRISA_TTS_FALLBACK_MODEL", "audio-cpp/audio.cpp-gguf/Kokoro-82M-GGUF"
            ).strip()
            fallback_host = os.environ.get("DRISA_TTS_FALLBACK_HOST", "pc").strip().lower()
            fallback_key = os.environ.get("DRISA_TTS_KEY", "").strip()
            if fallback_host in {"vps", "homelab"} and not fallback_key:
                fallback_key = os.environ.get("DRISA_AUDIO_KEY", "").strip()
            if fallback_host not in {"pc", "vps", "homelab"}:
                raise ValueError(f"Host TTS de fallback inválido: {fallback_host}")
            try:
                logger.warning("TTS VPS failed (%s); trying %s Kokoro fallback", primary_error, fallback_host)
                r = request_audio(fallback_url, fallback_model, fallback_host, fallback_key)
                model = fallback_model
            except Exception as fallback_error:
                laptop_fallback = os.environ.get("DRISA_TTS_LAPTOP_FALLBACK", "true").strip().lower() not in (
                    "0", "false", "no", "off"
                )
                if fallback_host == "pc" or not laptop_fallback:
                    raise
                local_url = os.environ.get("DRISA_UNSLOTH_URL", "http://127.0.0.1:8888/v1").strip()
                local_model = os.environ.get(
                    "DRISA_TTS_LOCAL_FALLBACK_MODEL", "audio-cpp/audio.cpp-gguf/Kokoro-82M-GGUF"
                ).strip()
                local_key = os.environ.get("DRISA_UNSLOTH_KEY", "").strip()
                logger.warning("TTS %s failed (%s); trying laptop Kokoro fallback", fallback_host, fallback_error)
                r = request_audio(local_url, local_model, "pc", local_key)
                model = local_model
        data, sr = sf.read(io.BytesIO(r.content), dtype="float32")
        sd.play(data, sr)
        sd.wait()
        logger.info(f"TTS API ({model}): {len(data)/sr:.1f}s de áudio em {time.time()-t0:.1f}s")
        return {"success": True, "audio_file_path": "", "provider": "api-kokoro"}
