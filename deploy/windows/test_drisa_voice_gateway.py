import asyncio
import base64
import json
import os
import struct
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

_TEST_ROOT = tempfile.TemporaryDirectory(prefix="drisa-gateway-test-")
os.environ["DRISA_HOME"] = _TEST_ROOT.name
os.environ["DRISA_VAULT_PATH"] = str(Path(_TEST_ROOT.name) / "vault")

import drisa_voice_gateway as gateway
import drisa_model_loader as model_loader
from drisa_voice_gateway import MAX_AUDIO_BYTES, decode_audio_payload, decode_image_payload


class Lfm3OmniTests(unittest.TestCase):
    def test_image_decoder_accepts_small_jpeg_and_rejects_mime_mismatch(self):
        encoded = base64.b64encode(b"\xff\xd8\xffjpeg-data").decode("ascii")
        self.assertEqual(decode_image_payload(encoded, "image/jpeg"), (b"\xff\xd8\xffjpeg-data", "image/jpeg"))
        with self.assertRaises(ValueError):
            decode_image_payload(encoded, "image/png")

    def test_omni_transcription_posts_typed_audio_to_selected_vps_model(self):
        import requests

        class FakeResponse:
            content = b""

            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return {"choices": [{"message": {"content": "Abre a porta, por favor."}}]}

        config = {"llm_host": "vps", "llm_model": "lfm3-omni", "llm_key": "test-key", "llm_url": "https://vps.test/v1"}
        with tempfile.TemporaryDirectory() as directory:
            wav = Path(directory) / "speech.wav"
            wav.write_bytes(b"RIFF-test")
            with (
                patch.object(gateway, "_unsloth_cfg", return_value=config),
                patch.object(gateway, "ensure_vps_llm_model_loaded") as ensure,
                patch.object(requests, "post", return_value=FakeResponse()) as post,
            ):
                result = gateway.transcribe_lfm3_omni(wav)

        self.assertEqual(result, "Abre a porta, por favor.")
        ensure.assert_called_once_with("lfm3-omni", "test-key", models_url=gateway._VPS_MODELS_URL)
        self.assertEqual(post.call_args.args[0], "https://vps.test/v1/chat/completions")
        user_content = post.call_args.kwargs["json"]["messages"][1]["content"]
        self.assertEqual(user_content[0]["type"], "input_audio")
        self.assertEqual(base64.b64decode(user_content[0]["input_audio"]["data"]), b"RIFF-test")

    def test_omni_tts_accepts_wav_and_uses_female_voice(self):
        import requests

        class FakeResponse:
            content = b"RIFF" + b"\x00" * 12

            @staticmethod
            def raise_for_status():
                return None

        config = {"llm_host": "vps", "llm_model": "lfm3-omni", "llm_key": "test-key", "llm_url": "https://vps.test/v1"}
        with (
            patch.object(gateway, "_unsloth_cfg", return_value=config),
            patch.object(gateway, "ensure_vps_llm_model_loaded") as ensure,
            patch.object(requests, "post", return_value=FakeResponse()) as post,
        ):
            result = gateway.tts_lfm3_omni("Olá, sou a Drisa.")

        self.assertTrue(result.startswith(b"RIFF"))
        ensure.assert_called_once_with("lfm3-omni", "test-key", models_url=gateway._VPS_MODELS_URL)
        self.assertEqual(post.call_args.args[0], "https://vps.test/v1/audio/speech")
        self.assertEqual(post.call_args.kwargs["json"]["voice"], "female")
        self.assertEqual(post.call_args.kwargs["json"]["input"], "Olá, sou a Drisa.")


class ModelCatalogTests(unittest.TestCase):
    def test_default_stt_order_is_vps_parakeet_then_vps_moss(self):
        self.assertEqual(gateway.DEFAULT_CONFIG["stt_model"], "parakeet")
        self.assertEqual(gateway.DEFAULT_CONFIG["fallback_stt_model"], "moss")
        self.assertEqual(gateway.DEFAULT_CONFIG["stt_host"], "vps")
        self.assertEqual(gateway.DEFAULT_CONFIG["fallback_stt_host"], "vps")

    def test_pc_catalog_filters_image_models_and_reports_loaded_state(self):
        import requests

        model_id = "AtomicChat/LFM3-1.7B-Uncensored-GGUF"

        class FakeResponse:
            def __init__(self, payload):
                self.payload = payload

            @staticmethod
            def raise_for_status():
                return None

            def json(self):
                return self.payload

        with (
            patch.object(gateway, "_unsloth_cfg", return_value={"base_url": "http://127.0.0.1:8888/v1", "key": ""}),
            patch.object(gateway, "load_config", return_value={
                "llm_host": "pc", "llm_model": model_id,
            }),
            patch.object(requests, "get", side_effect=[
                FakeResponse({"models": [
                    {"id": model_id, "task": "text-generation"},
                    {"id": "flux-3-image", "task": "text-generation"},
                ]}),
                FakeResponse({"data": [{"id": model_id, "loaded": True}]}),
            ]) as get,
        ):
            result = gateway.model_catalog("pc", "llm")

        self.assertEqual([call.args[0] for call in get.call_args_list], [
            "http://127.0.0.1:8888/api/models/local",
            "http://127.0.0.1:8888/api/inference/loaded-models",
        ])
        self.assertEqual(result["selected"], model_id)
        self.assertEqual(result["models"], [{"id": model_id, "loaded": True}])
        self.assertEqual(result["message"], "")

    def test_pc_tts_catalog_lists_downloaded_audio_models_and_load_state(self):
        import requests

        kokoro = "audio-cpp/audio.cpp-gguf/Kokoro-82M-GGUF"

        class FakeResponse:
            def __init__(self, payload):
                self.payload = payload

            @staticmethod
            def raise_for_status():
                return None

            def json(self):
                return self.payload

        with (
            patch.object(gateway, "_unsloth_cfg", return_value={"base_url": "http://127.0.0.1:8888/v1", "key": ""}),
            patch.object(gateway, "load_config", return_value={"tts_host": "pc", "tts_model": kokoro}),
            patch.object(requests, "get", side_effect=[
                FakeResponse({"models": [
                    {"id": kokoro, "task": "tts", "downloaded": True},
                    {"id": "audio-cpp/audio.cpp-gguf/Not-Downloaded-TTS", "task": "tts", "downloaded": False},
                    {"id": "audio-cpp/audio.cpp-gguf/MOSS-Transcribe-Diarize-GGUF", "task": "asr", "downloaded": True},
                ]}),
                FakeResponse({"data": [{"id": kokoro, "loaded": True}]}),
            ]) as get,
        ):
            result = gateway.model_catalog("pc", "tts")

        self.assertEqual(get.call_args_list[0].args[0], "http://127.0.0.1:8888/api/inference/audio/catalog")
        self.assertEqual(get.call_args_list[0].kwargs["params"], {"source": "cache"})
        self.assertEqual(result["selected"], kokoro)
        self.assertEqual(result["models"], [{"id": kokoro, "loaded": True}])


class VpsModelLoaderTests(unittest.TestCase):
    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        @staticmethod
        def raise_for_status():
            return None

        def json(self):
            return self.payload

    def test_already_loaded_vps_model_skips_load(self):
        import requests

        with patch.object(requests, "get", return_value=self.FakeResponse({
            "data": [{"id": "lfm3-text", "loaded": True}],
        })) as get, patch.object(requests, "post") as post:
            model_loader.ensure_vps_llm_model_loaded("lfm3-text", "key", models_url="https://vps.test/models")

        get.assert_called_once()
        post.assert_not_called()

    def test_unloaded_vps_model_is_loaded_and_polled_until_ready(self):
        import requests

        with patch.object(requests, "get", side_effect=[
            self.FakeResponse({"data": [{"id": "lfm3-text", "loaded": False}]}),
            self.FakeResponse({"data": [{"id": "lfm3-text", "status": {"value": "loading"}}]}),
            self.FakeResponse({"data": [{"id": "lfm3-text", "status": {"value": "loaded"}}]}),
        ]) as get, patch.object(requests, "post", return_value=self.FakeResponse({"success": True})) as post, \
                patch.object(model_loader.time, "sleep") as sleep:
            model_loader.ensure_vps_llm_model_loaded(
                "lfm3-text", "test-key", models_url="https://vps.test/models", poll_interval=1,
            )

        post.assert_called_once_with(
            "https://vps.test/models/load", json={"model": "lfm3-text"},
            headers={"Authorization": "Bearer test-key"}, timeout=(5, 260),
        )
        self.assertEqual(get.call_count, 3)
        sleep.assert_called_once()


class PcNativeModelManagementTests(unittest.TestCase):
    class FakeResponse:
        def __init__(self, payload=None, content=b"wav"):
            self.payload = payload or {}
            self.content = content

        @staticmethod
        def raise_for_status():
            return None

        def json(self):
            return self.payload

    def test_pc_llm_load_uses_native_studio_api(self):
        import requests

        model_id = "LiquidAI/LFM3-1.7B-GGUF"
        with (
            patch.object(gateway, "_unsloth_cfg", return_value={"base_url": "http://127.0.0.1:8888/v1", "key": ""}),
            patch.object(gateway, "load_config", return_value={"llm_host": "pc", "llm_model": model_id}),
            patch.object(requests, "get", side_effect=[
                self.FakeResponse({"models": [{"id": model_id, "task": "text-generation"}]}),
                self.FakeResponse({"data": []}),
                self.FakeResponse({"data": []}),
                self.FakeResponse({"data": [{"id": model_id, "loaded": True}]}),
            ]) as get,
            patch.object(requests, "post", return_value=self.FakeResponse({"status": "loading", "model": model_id})) as post,
            patch.object(gateway, "_save_model_selection") as save_selection,
        ):
            result = gateway.load_model_for_app("pc", "llm", model_id)

        self.assertEqual(result, "Modelo carregado no portátil.")
        self.assertEqual(post.call_args.args[0], "http://127.0.0.1:8888/api/inference/load")
        self.assertEqual(post.call_args.kwargs["json"], {"model_path": model_id, "engine": "auto"})
        self.assertEqual(get.call_count, 4)
        save_selection.assert_called_once_with("pc", "llm", model_id)

    def test_pc_tts_load_uses_native_speech_api_and_confirms_loaded_state(self):
        import requests

        model_id = "audio-cpp/audio.cpp-gguf/Kokoro-82M-GGUF"
        with (
            patch.object(gateway, "_unsloth_cfg", return_value={"base_url": "http://127.0.0.1:8888/v1", "key": ""}),
            patch.object(gateway, "load_config", return_value={"tts_host": "pc", "tts_model": model_id}),
            patch.object(requests, "get", side_effect=[
                self.FakeResponse({"models": [{"id": model_id, "task": "tts", "downloaded": True}]}),
                self.FakeResponse({"data": []}),
                self.FakeResponse({"data": []}),
                self.FakeResponse({"data": [{"id": model_id, "loaded": True}]}),
            ]) as get,
            patch.object(requests, "post", return_value=self.FakeResponse()) as post,
            patch.object(gateway, "_save_model_selection") as save_selection,
        ):
            result = gateway.load_model_for_app("pc", "tts", model_id)

        self.assertEqual(result, "Modelo carregado no portátil.")
        self.assertEqual(post.call_args.args[0], "http://127.0.0.1:8888/v1/audio/speech")
        self.assertEqual(post.call_args.kwargs["json"], {"model": model_id, "input": "Pronto.", "response_format": "wav"})
        self.assertEqual(get.call_count, 4)
        save_selection.assert_called_once_with("pc", "tts", model_id)

    def test_vps_catalog_reports_available_and_loaded_models(self):
        import requests

        class FakeResponse:
            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return {"data": [
                    {"id": "lfm3-omni", "loaded": False},
                    {"id": "lfm3-uncensored", "status": {"value": "loaded"}},
                ]}

        with tempfile.TemporaryDirectory(prefix="drisa-vps-catalog-test-") as directory:
            key_file = Path(directory) / "iku_lfm3.key"
            key_file.write_text("test-vps-key", encoding="utf-8")
            with (
                patch.object(gateway, "BASE", Path(directory)),
                patch.object(gateway, "load_config", return_value={"llm_host": "vps", "llm_model": "lfm3-uncensored"}),
                patch.object(requests, "get", return_value=FakeResponse()) as get,
            ):
                result = gateway.model_catalog("vps", "llm")

        self.assertEqual(get.call_args.args[0], gateway._VPS_MODELS_URL)
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer test-vps-key")
        self.assertEqual(result["selected"], "lfm3-uncensored")
        self.assertEqual(result["models"], [
            {"id": "lfm3-omni", "loaded": False},
            {"id": "lfm3-uncensored", "loaded": True},
        ])

    def test_vps_model_load_uses_private_api_and_saves_selection(self):
        import requests

        class CatalogResponse:
            def __init__(self, loaded):
                self.loaded = loaded

            @staticmethod
            def raise_for_status():
                return None

            def json(self):
                return {"data": [{"id": "lfm3-text", "loaded": self.loaded}]}

        class LoadResponse:
            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return {"success": True}

        with tempfile.TemporaryDirectory(prefix="drisa-vps-load-test-") as directory:
            (Path(directory) / "iku_lfm3.key").write_text("test-vps-key", encoding="utf-8")
            with (
                patch.object(gateway, "BASE", Path(directory)),
                patch.object(gateway, "load_config", return_value={"llm_host": "vps", "llm_model": "lfm3-text"}),
                patch.object(requests, "get", return_value=CatalogResponse(False)),
                patch.object(gateway, "ensure_vps_llm_model_loaded") as ensure_loaded,
                patch.object(gateway, "_save_model_selection") as save_selection,
            ):
                result = gateway.load_model_for_app("vps", "llm", "lfm3-text")

        self.assertEqual(result, "Modelo carregado na VPS.")
        ensure_loaded.assert_called_once_with("lfm3-text", "test-vps-key", models_url=gateway._VPS_MODELS_URL)
        save_selection.assert_called_once_with("vps", "llm", "lfm3-text")


class PcAudioCppRouteTests(unittest.TestCase):
    def test_pc_stt_catalog_uses_native_audio_cpp_status(self):
        import requests

        moss = "audio-cpp/audio.cpp-gguf/MOSS-Transcribe-Diarize-GGUF"
        parakeet = "audio-cpp/audio.cpp-gguf/Parakeet-TDT-0.6B-v3-GGUF"

        class StatusResponse:
            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return {"audiocpp": {"downloaded_models": [moss, parakeet, "audiocpp-parakeet-tdt-0.6b-v3"], "loaded_model": parakeet}}

        with (
            patch.object(gateway, "_unsloth_cfg", return_value={"base_url": "http://127.0.0.1:8888/v1"}),
            patch.object(gateway, "load_config", return_value={"stt_host": "pc", "stt_model": moss}),
            patch.object(requests, "get", return_value=StatusResponse()) as get,
        ):
            result = gateway.model_catalog("pc", "stt")

        get.assert_called_once_with("http://127.0.0.1:8888/api/inference/audio/stt/status", timeout=(5, 15))
        self.assertEqual(result["selected"], moss)
        self.assertEqual(result["models"], [{"id": moss, "loaded": False}, {"id": parakeet, "loaded": True}])

    def test_pc_stt_load_uses_native_audio_cpp_api(self):
        import requests

        moss = "audio-cpp/audio.cpp-gguf/MOSS-Transcribe-Diarize-GGUF"
        parakeet = "audio-cpp/audio.cpp-gguf/Parakeet-TDT-0.6B-v3-GGUF"

        class StatusResponse:
            def __init__(self, loaded_model):
                self.loaded_model = loaded_model

            @staticmethod
            def raise_for_status():
                return None

            def json(self):
                return {"audiocpp": {"downloaded_models": [moss, parakeet], "loaded_model": self.loaded_model, "loading": False}}

        class LoadResponse:
            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return {"success": True}

        with (
            patch.object(gateway, "_unsloth_cfg", return_value={"base_url": "http://127.0.0.1:8888/v1"}),
            patch.object(gateway, "load_config", return_value={"stt_host": "pc", "stt_model": parakeet}),
            patch.object(requests, "get", side_effect=[StatusResponse(parakeet), StatusResponse(parakeet), StatusResponse(moss)]) as get,
            patch.object(requests, "post", return_value=LoadResponse()) as post,
            patch.object(gateway, "_save_model_selection") as save_selection,
            patch.object(gateway.time, "sleep") as sleep,
        ):
            message = gateway.load_model_for_app("pc", "stt", moss)

        self.assertEqual(message, "Modelo carregado no portátil.")
        self.assertEqual(post.call_args.args[0], "http://127.0.0.1:8888/api/inference/audio/stt/load")
        self.assertEqual(post.call_args.kwargs["json"], {"model": moss, "engine": "audiocpp", "device": "auto"})
        self.assertEqual(get.call_count, 3)
        sleep.assert_not_called()
        save_selection.assert_called_once_with("pc", "stt", moss)

    def test_pc_moss_and_parakeet_use_native_audio_cpp_endpoint(self):
        import requests

        class FakeResponse:
            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return {"text": "Texto reconhecido."}

        cfg = {
            "base_url": "http://127.0.0.1:8888/v1", "key": "pc-key",
            "audio_url": "http://127.0.0.1:8766/v1", "audio_key": "",
            "stt_url": "http://127.0.0.1:8888/v1", "stt_key": "",
            "tts_url": "http://127.0.0.1:8888/v1", "tts_key": "",
            "stt_model": "audio-cpp/audio.cpp-gguf/MOSS-Transcribe-Diarize-GGUF",
            "fallback_stt_model": "audio-cpp/audio.cpp-gguf/Parakeet-TDT-0.6B-v3-GGUF",
        }
        with tempfile.TemporaryDirectory(prefix="drisa-pc-audio-cpp-test-") as directory:
            wav = Path(directory) / "input.wav"
            wav.write_bytes(b"RIFF-test")
            cases = (
                (cfg["stt_model"], cfg["stt_model"]),
                (cfg["fallback_stt_model"], cfg["fallback_stt_model"]),
                ("parakeet", cfg["fallback_stt_model"]),
                ("moss", cfg["stt_model"]),
            )
            for model, expected_model in cases:
                with (
                    patch.object(gateway, "_unsloth_cfg", return_value=cfg),
                    patch.object(requests, "post", return_value=FakeResponse()) as post,
                    patch.object(gateway, "_ensure_pc_audio_cpp_model") as ensure_model,
                ):
                    self.assertEqual(gateway.unsloth_transcribe(wav, model), "Texto reconhecido.")
                self.assertEqual(post.call_args.args[0], "http://127.0.0.1:8888/api/inference/audio/transcriptions")
                self.assertEqual(post.call_args.kwargs["data"], {"model": expected_model, "device": "auto"})
                self.assertEqual(post.call_args.kwargs["headers"], {"Authorization": "Bearer pc-key"})
                ensure_model.assert_called_once_with(requests, expected_model)


class AudioPayloadTests(unittest.TestCase):
    @staticmethod
    def make_wav(payload: bytes) -> bytes:
        return b"RIFF" + struct.pack("<I", len(payload) + 36) + b"WAVE" + b"\0" * 32 + payload

    def test_decodes_bounded_wave(self):
        wav = self.make_wav(b"\0\0" * 160)
        self.assertEqual(decode_audio_payload(base64.b64encode(wav).decode("ascii")), wav)

    def test_rejects_malformed_base64(self):
        with self.assertRaises(ValueError):
            decode_audio_payload("%%%not-base64%%")

    def test_rejects_non_wave_payload(self):
        with self.assertRaises(ValueError):
            decode_audio_payload(base64.b64encode(b"not a wav file").decode("ascii"))

    def test_rejects_inconsistent_riff_length(self):
        wav = bytearray(self.make_wav(b"\0\0" * 4))
        wav[4:8] = struct.pack("<I", 1)
        with self.assertRaises(ValueError):
            decode_audio_payload(base64.b64encode(wav).decode("ascii"))

    def test_rejects_payload_above_limit_before_decoding(self):
        encoded = "A" * (((MAX_AUDIO_BYTES + 2) // 3) * 4 + 4)
        with self.assertRaises(ValueError):
            decode_audio_payload(encoded)

    def test_world_bridge_writes_plain_user_text_and_drisa_reply(self):
        with tempfile.TemporaryDirectory() as directory:
            text_path = Path(directory) / "drisa_text.tmp"
            reply_path = Path(directory) / "drisa_response.tmp"
            with (
                patch.object(gateway, "BRIDGE_TEXT", text_path),
                patch.object(gateway, "BRIDGE_RESP", reply_path),
            ):
                gateway.send_to_drisa("  Olá, Drisa.  ", "redmi-note-11")
                gateway.send_reply_to_world("  Estou a ouvir.  ")

            self.assertEqual(text_path.read_text(encoding="utf-8"), "Olá, Drisa.\n")
            self.assertEqual(reply_path.read_text(encoding="utf-8"), "Estou a ouvir.\n")

    def test_llm_echo_is_not_returned_for_tts(self):
        import requests

        utterance = "Qual é o estado dos meus serviços agora?"

        class FakeResponse:
            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return {"choices": [{"message": {"content": utterance}}]}

        with (
            patch.object(gateway, "_unsloth_cfg", return_value={
                "llm_model": "test-model",
                "llm_url": "http://127.0.0.1:1/v1",
                "llm_key": "",
            }),
            patch.object(requests, "post", return_value=FakeResponse()),
        ):
            self.assertEqual(gateway.llm_reply(utterance), "")

    def test_transcript_is_posted_to_selected_lfm_chat_endpoint(self):
        import requests

        transcript = "Explica o estado do servidor."
        reply = "O servidor está ligado e a funcionar."

        class FakeResponse:
            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return {"choices": [{"message": {"content": reply}}]}

        with (
            patch.object(gateway, "_unsloth_cfg", return_value={
                "llm_model": "lfm3-uncensored",
                "llm_host": "vps",
                "llm_url": "https://vps.example/v1",
                "llm_key": "test-key",
            }),
            patch.object(gateway, "ensure_vps_llm_model_loaded") as ensure_loaded,
            patch.object(requests, "post", return_value=FakeResponse()) as post,
        ):
            self.assertEqual(gateway.llm_reply(transcript), reply)

        ensure_loaded.assert_called_once_with(
            "lfm3-uncensored", "test-key", models_url=gateway._VPS_MODELS_URL,
        )
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://vps.example/v1/chat/completions")
        self.assertEqual(kwargs["json"]["model"], "lfm3-uncensored")
        self.assertEqual(kwargs["json"]["messages"][-1], {"role": "user", "content": transcript})

    def test_explicit_codex_reply_is_persisted_without_loading_llm_configuration(self):
        transcript = "Codex, lê o estado do repositório."
        answer = "O repositório contém o módulo da gateway."
        with (
            patch.object(gateway, "codex_request", return_value=answer) as delegate,
            patch.object(gateway, "_unsloth_cfg") as llm_config,
            patch.object(gateway, "store_memory_turn") as store_turn,
        ):
            reply = gateway.llm_reply(transcript)

        self.assertEqual(reply, answer)
        delegate.assert_called_once_with(transcript)
        llm_config.assert_not_called()
        store_turn.assert_called_once_with(transcript, answer)

    def test_homelab_catalog_reports_audio_models_and_active_model(self):
        import requests

        class FakeResponse:
            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return {"data": [{"id": "moss"}, {"id": "parakeet"}, {"id": "kokoro"}]}

        old_active = gateway._HOMELAB_ACTIVE_MODEL
        try:
            gateway._HOMELAB_ACTIVE_MODEL = "moss"
            with (
                patch.object(gateway, "_unsloth_cfg", return_value={"audio_url": "http://127.0.0.1:8766/v1", "stt_url": "", "tts_url": "", "audio_key": ""}),
                patch.object(gateway, "load_config", return_value={"stt_host": "homelab", "stt_model": "moss"}),
                patch.object(requests, "get", return_value=FakeResponse()) as get,
            ):
                result = gateway.model_catalog("homelab", "stt")
            self.assertEqual(get.call_args.args[0], "http://127.0.0.1:8766/v1/models")
            self.assertEqual(result["selected"], "moss")
            self.assertEqual(result["models"], [{"id": "moss", "loaded": True}, {"id": "parakeet", "loaded": False}])
        finally:
            gateway._HOMELAB_ACTIVE_MODEL = old_active

    def test_homelab_model_load_uses_installed_package(self):
        import requests

        class ModelsResponse:
            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return {"data": [{"id": "moss"}, {"id": "parakeet"}, {"id": "kokoro"}]}

        class LoadResponse(ModelsResponse):
            @staticmethod
            def json():
                return {"id": "moss", "loaded": True}

        with (
            patch.object(gateway, "_unsloth_cfg", return_value={"audio_url": "http://127.0.0.1:8766/v1", "stt_url": "", "tts_url": "", "audio_key": ""}),
            patch.object(requests, "get", return_value=ModelsResponse()),
            patch.object(requests, "post", return_value=LoadResponse()) as post,
        ):
            message = gateway.load_model_for_app("homelab", "stt", "moss")
        self.assertEqual(post.call_args.args[0], "http://127.0.0.1:8766/v1/models/load")
        self.assertEqual(post.call_args.kwargs["json"], {"id": "moss", "package_id": "moss_transcribe_diarize_q4_k", "task": "asr"})
        self.assertEqual(gateway._HOMELAB_ACTIVE_MODEL, "moss")
        self.assertEqual(gateway.load_config()["stt_host"], "homelab")

    def test_audio_inference_uses_audio_url_separate_from_llm_url(self):
        import requests

        class FakeResponse:
            content = b"RIFF-wave"

            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return {"text": "Olá Kiko."}

        class ModelsResponse:
            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return {"data": [
                    {"id": "moss", "loaded": True},
                    {"id": "parakeet", "loaded": True},
                    {"id": "kokoro", "loaded": True},
                ]}

        cfg = {
            "base_url": "http://127.0.0.1:8888/v1", "key": "unsloth-key",
            "audio_url": "http://127.0.0.1:8766/v1", "audio_key": "",
            "stt_url": "http://127.0.0.1:8766/v1", "tts_url": "http://127.0.0.1:8766/v1",
            "stt_key": "", "tts_key": "", "stt_model": "moss", "fallback_stt_model": "parakeet",
            "tts_model": "kokoro", "tts_voice": "pf_dora",
        }
        with tempfile.TemporaryDirectory(prefix="drisa-audio-api-test-") as directory:
            wav = Path(directory) / "input.wav"
            wav.write_bytes(b"RIFF-test")
            with (
                patch.object(gateway, "_unsloth_cfg", return_value=cfg),
                patch.object(requests, "get", return_value=ModelsResponse()),
                patch.object(requests, "post", side_effect=[FakeResponse(), FakeResponse()]) as post,
            ):
                self.assertEqual(gateway.unsloth_transcribe(wav, "moss"), "Olá Kiko.")
                self.assertEqual(gateway.tts_kokoro("Olá."), b"RIFF-wave")
        self.assertEqual(post.call_args_list[0].args[0], "http://127.0.0.1:8766/v1/audio/transcriptions")
        self.assertEqual(post.call_args_list[0].kwargs["data"]["model"], "moss")
        self.assertEqual(post.call_args_list[1].args[0], "http://127.0.0.1:8766/v1/audio/speech")
        self.assertEqual(post.call_args_list[1].kwargs["json"]["model"], "kokoro")

    def test_vps_tts_failure_uses_configured_homelab_fallback(self):
        import requests

        class ModelsResponse:
            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return {"data": [{"id": "kokoro", "loaded": True}]}

        class SpeechResponse:
            content = b"RIFF-homelab"

            @staticmethod
            def raise_for_status():
                return None

        class FailedSpeechResponse:
            @staticmethod
            def raise_for_status():
                raise requests.HTTPError("VPS unavailable")

        cfg = {
            "base_url": "http://127.0.0.1:8888/v1", "key": "",
            "audio_url": "https://vps.example/v1", "audio_key": "",
            "tts_url": "https://vps.example/v1", "tts_key": "", "tts_host": "vps",
            "tts_model": "kokoro", "tts_voice": "pf_dora",
            "tts_fallback_url": "http://homelab:8766/v1", "tts_fallback_host": "homelab",
            "tts_fallback_model": "kokoro",
        }
        with (
            patch.object(gateway, "_unsloth_cfg", return_value=cfg),
            patch.object(requests, "get", return_value=ModelsResponse()),
            patch.object(gateway, "_ensure_audio_service_model"),
            patch.object(requests, "post", side_effect=[FailedSpeechResponse(), SpeechResponse()]) as post,
        ):
            self.assertEqual(gateway.tts_kokoro("Olá."), b"RIFF-homelab")

        self.assertEqual(post.call_args_list[0].args[0], "https://vps.example/v1/audio/speech")
        self.assertEqual(post.call_args_list[1].args[0], "http://homelab:8766/v1/audio/speech")
        self.assertEqual(post.call_args_list[1].kwargs["json"]["model"], "kokoro")

    def test_vps_and_homelab_tts_failure_uses_laptop_fallback(self):
        import requests

        class ModelsResponse:
            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return {"data": [{"id": "kokoro", "loaded": True}, {"id": "audio-cpp/audio.cpp-gguf/Kokoro-82M-GGUF", "loaded": True}]}

        class FailedSpeechResponse:
            @staticmethod
            def raise_for_status():
                raise requests.ConnectionError("audio host unavailable")

        class LaptopSpeechResponse:
            content = b"RIFF-laptop"

            @staticmethod
            def raise_for_status():
                return None

        cfg = {
            "base_url": "http://127.0.0.1:8888/v1", "key": "",
            "audio_url": "https://vps.example/v1", "audio_key": "",
            "tts_url": "https://vps.example/v1", "tts_key": "", "tts_host": "vps",
            "tts_model": "kokoro", "tts_voice": "pf_dora",
            "tts_fallback_url": "http://127.0.0.1:8766/v1", "tts_fallback_host": "homelab",
            "tts_fallback_model": "kokoro", "tts_laptop_fallback": True,
            "tts_laptop_fallback_model": "audio-cpp/audio.cpp-gguf/Kokoro-82M-GGUF",
        }
        with (
            patch.object(gateway, "_unsloth_cfg", return_value=cfg),
            patch.object(requests, "get", return_value=ModelsResponse()),
            patch.object(gateway, "_ensure_audio_service_model"),
            patch.object(
                requests, "post",
                side_effect=[FailedSpeechResponse(), FailedSpeechResponse(), LaptopSpeechResponse()],
            ) as post,
            patch.object(gateway, "_AUDIO_REQUEST_LOCKS", {host: __import__("threading").Lock() for host in ("pc", "homelab", "vps")}),
        ):
            self.assertEqual(gateway.tts_kokoro("Olá."), b"RIFF-laptop")

        self.assertEqual(post.call_args_list[0].args[0], "https://vps.example/v1/audio/speech")
        self.assertEqual(post.call_args_list[1].args[0], "http://127.0.0.1:8766/v1/audio/speech")
        self.assertEqual(post.call_args_list[2].args[0], "http://127.0.0.1:8888/v1/audio/speech")
        self.assertEqual(
            post.call_args_list[2].kwargs["json"]["model"],
            "audio-cpp/audio.cpp-gguf/Kokoro-82M-GGUF",
        )

    def test_gaming_tts_does_not_use_laptop_after_remote_fallback_fails(self):
        import requests

        class ModelsResponse:
            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return {"data": [{"id": "kokoro", "loaded": True}, {"id": "audio-cpp/audio.cpp-gguf/Kokoro-82M-GGUF", "loaded": True}]}

        class FailedSpeechResponse:
            @staticmethod
            def raise_for_status():
                raise requests.ConnectionError("audio host unavailable")

        cfg = {
            "base_url": "http://127.0.0.1:8888/v1", "key": "",
            "audio_url": "https://vps.example/v1", "audio_key": "",
            "tts_url": "https://vps.example/v1", "tts_key": "", "tts_host": "vps",
            "tts_model": "kokoro", "tts_voice": "pf_dora",
            "tts_fallback_url": "http://127.0.0.1:8766/v1", "tts_fallback_host": "homelab",
            "tts_fallback_model": "kokoro", "tts_laptop_fallback": False,
        }
        with (
            patch.object(gateway, "_unsloth_cfg", return_value=cfg),
            patch.object(requests, "get", side_effect=[
                ModelsResponse(),
                type("Loaded", (), {
                    "raise_for_status": staticmethod(lambda: None),
                    "json": staticmethod(lambda: {"data": [{"id": "audio-cpp/audio.cpp-gguf/Kokoro-82M-GGUF", "loaded": True}]}),
                })(),
            ]),
            patch.object(gateway, "_ensure_audio_service_model"),
            patch.object(requests, "post", side_effect=[FailedSpeechResponse(), FailedSpeechResponse()]) as post,
            patch.object(gateway, "_AUDIO_REQUEST_LOCKS", {host: __import__("threading").Lock() for host in ("pc", "homelab", "vps")}),
        ):
            self.assertIsNone(gateway.tts_kokoro("Olá."))

        self.assertEqual(post.call_count, 2)

    def test_homelab_stt_loads_model_before_transcription(self):
        import requests

        class ModelsResponse:
            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return {"data": [{"id": "parakeet", "loaded": False}]}

        class LoadResponse:
            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return {"id": "parakeet", "loaded": True}

        class TranscriptionResponse(LoadResponse):
            @staticmethod
            def json():
                return {"text": "Teste de fallback."}

        cfg = {
            "base_url": "http://127.0.0.1:8888/v1", "key": "",
            "audio_url": "http://127.0.0.1:8766/v1", "audio_key": "",
            "stt_url": "http://127.0.0.1:8766/v1", "tts_url": "",
            "stt_key": "", "tts_key": "", "stt_model": "moss",
            "fallback_stt_model": "parakeet", "tts_model": "kokoro", "tts_voice": "pf_dora",
        }
        with tempfile.TemporaryDirectory(prefix="drisa-audio-api-test-") as directory:
            wav = Path(directory) / "input.wav"
            wav.write_bytes(b"RIFF-test")
            with (
                patch.object(gateway, "_unsloth_cfg", return_value=cfg),
                patch.object(requests, "get", return_value=ModelsResponse()),
                patch.object(requests, "post", side_effect=[LoadResponse(), TranscriptionResponse()]) as post,
            ):
                self.assertEqual(gateway.unsloth_transcribe(wav, "parakeet"), "Teste de fallback.")
        self.assertEqual(post.call_args_list[0].args[0], "http://127.0.0.1:8766/v1/models/load")
        self.assertEqual(post.call_args_list[0].kwargs["json"], {
            "id": "parakeet", "package_id": "parakeet_tdt_q8_0", "task": "asr",
        })
        self.assertEqual(post.call_args_list[1].args[0], "http://127.0.0.1:8766/v1/audio/transcriptions")

    def test_stt_falls_back_from_moss_to_parakeet(self):
        cfg = {"stt_model": "moss", "fallback_stt_model": "parakeet"}
        with (
            patch.object(gateway, "load_config", return_value={"stt_engine": "api", "fallback_local_stt": False}),
            patch.object(gateway, "_unsloth_cfg", return_value=cfg),
            patch.object(gateway, "unsloth_transcribe", side_effect=["", "Texto reconhecido."]) as transcribe,
        ):
            self.assertEqual(gateway.transcribe(Path("unused.wav")), "Texto reconhecido.")
        self.assertEqual([call.args[1] for call in transcribe.call_args_list], ["moss", "parakeet"])

    def test_stt_uses_configured_fallback_host_and_url(self):
        cfg = {
            "stt_model": "moss", "stt_host": "pc", "stt_url": "http://pc/v1",
            "fallback_stt_model": "parakeet", "fallback_stt_host": "homelab",
            "fallback_stt_url": "http://homelab/v1",
        }
        with (
            patch.object(gateway, "load_config", return_value={"stt_engine": "api", "fallback_local_stt": False}),
            patch.object(gateway, "_unsloth_cfg", return_value=cfg),
            patch.object(gateway, "unsloth_transcribe", side_effect=["", "Texto do homelab."]) as transcribe,
        ):
            self.assertEqual(gateway.transcribe(Path("unused.wav")), "Texto do homelab.")
        self.assertEqual(transcribe.call_args_list[1].args[1], "parakeet")
        self.assertEqual(transcribe.call_args_list[1].kwargs,
                         {"host": "homelab", "base_url": "http://homelab/v1"})

    def test_stt_routes_vps_homelab_then_laptop(self):
        cfg = {
            "stt_model": "moss", "stt_host": "vps", "stt_url": "http://vps/v1",
            "fallback_stt_model": "parakeet", "fallback_stt_host": "homelab",
            "fallback_stt_url": "http://homelab/v1", "laptop_stt_fallback": True,
            "laptop_stt_fallback_model": "parakeet", "laptop_stt_fallback_url": "http://pc/v1",
        }
        with (
            patch.object(gateway, "load_config", return_value={"stt_engine": "api", "fallback_local_stt": False}),
            patch.object(gateway, "_unsloth_cfg", return_value=cfg),
            patch.object(gateway, "unsloth_transcribe", side_effect=["", "", "Texto do portátil."]) as transcribe,
        ):
            self.assertEqual(gateway.transcribe(Path("unused.wav")), "Texto do portátil.")
        self.assertEqual([(call.kwargs["host"], call.kwargs["base_url"]) for call in transcribe.call_args_list], [
            ("vps", "http://vps/v1"), ("homelab", "http://homelab/v1"), ("pc", "http://pc/v1"),
        ])

    def test_stt_falls_back_to_laptop_when_homelab_is_busy(self):
        with (
            patch.object(gateway, "load_config", return_value={"stt_engine": "api", "fallback_local_stt": False}),
            patch.object(gateway, "_unsloth_cfg", return_value={
                "stt_model": "moss", "stt_host": "homelab", "stt_url": "http://homelab/v1",
                "fallback_stt_model": "moss", "fallback_stt_host": "homelab",
                "fallback_stt_url": "http://homelab/v1", "laptop_stt_fallback": True,
                "laptop_stt_fallback_model": "parakeet", "laptop_stt_fallback_url": "http://pc/v1",
            }),
            patch.object(gateway, "unsloth_transcribe", side_effect=[
                gateway.AudioBackendBusyError("busy"), "Texto do portátil.",
            ]) as transcribe,
        ):
            self.assertEqual(gateway.transcribe(Path("unused.wav")), "Texto do portátil.")
        self.assertEqual(transcribe.call_args_list[0].kwargs,
                         {"host": "homelab", "base_url": "http://homelab/v1"})
        self.assertEqual(transcribe.call_args_list[1].args[1], "parakeet")
        self.assertEqual(transcribe.call_args_list[1].kwargs,
                         {"host": "pc", "base_url": "http://pc/v1"})

    def test_stt_falls_back_to_pc_when_vps_is_busy(self):
        cfg = {
            "stt_model": "moss", "stt_host": "vps", "stt_url": "http://vps/v1",
            "fallback_stt_model": "parakeet", "fallback_stt_host": "pc",
            "fallback_stt_url": "http://127.0.0.1:8888/v1", "base_url": "http://127.0.0.1:8888/v1",
        }
        with (
            patch.object(gateway, "load_config", return_value={"stt_engine": "api", "fallback_local_stt": False}),
            patch.object(gateway, "_unsloth_cfg", return_value=cfg),
            patch.object(gateway, "unsloth_transcribe", side_effect=[gateway.AudioBackendBusyError("busy"), "Texto do portátil."]) as transcribe,
        ):
            self.assertEqual(gateway.transcribe(Path("unused.wav")), "Texto do portátil.")
        self.assertEqual(transcribe.call_args_list[1].kwargs, {"host": "pc", "base_url": "http://127.0.0.1:8888/v1"})

    def test_vps_audio_lock_contention_uses_independent_pc_fallback(self):
        import requests

        class FakeResponse:
            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return {"text": "Resposta do fallback local."}

        cfg = {
            "base_url": "http://127.0.0.1:8888/v1", "key": "pc-key",
            "audio_url": "https://vps.example/v1", "audio_key": "",
            "stt_url": "https://vps.example/v1", "stt_key": "",
            "stt_host": "vps", "stt_model": "moss", "fallback_stt_model": "parakeet",
            "fallback_stt_host": "pc", "fallback_stt_url": "http://127.0.0.1:8888/v1",
        }
        vps_lock = gateway._AUDIO_REQUEST_LOCKS["vps"]
        self.assertTrue(vps_lock.acquire(blocking=False))
        try:
            with tempfile.TemporaryDirectory(prefix="drisa-vps-busy-fallback-") as directory:
                wav = Path(directory) / "input.wav"
                wav.write_bytes(b"RIFF-test")
                with (
                    patch.object(gateway, "load_config", return_value={"stt_engine": "api", "fallback_local_stt": False}),
                    patch.object(gateway, "_unsloth_cfg", return_value=cfg),
                    patch.object(gateway, "_ensure_pc_audio_cpp_model") as ensure_model,
                    patch.object(requests, "post", return_value=FakeResponse()) as post,
                ):
                    self.assertEqual(gateway.transcribe(wav), "Resposta do fallback local.")
        finally:
            vps_lock.release()

        ensure_model.assert_called_once_with(requests, "audio-cpp/audio.cpp-gguf/Parakeet-TDT-0.6B-v3-GGUF")
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.args[0], "http://127.0.0.1:8888/api/inference/audio/transcriptions")

    def test_unsloth_keeps_full_stt_package_ids(self):
        moss = "audio-cpp/audio.cpp-gguf/MOSS-Transcribe-Diarize-GGUF"
        parakeet = "audio-cpp/audio.cpp-gguf/Parakeet-TDT-0.6B-v3-GGUF"
        audio_url = "http://127.0.0.1:8766/v1"
        unsloth_url = "http://127.0.0.1:8888/v1"
        config = {
            "unsloth_url": unsloth_url, "llm_host": "pc", "llm_url": unsloth_url,
            "audio_url": audio_url, "stt_url": unsloth_url, "stt_host": "pc",
            "stt_model": moss, "fallback_stt_model": parakeet,
            "tts_url": audio_url, "tts_host": "homelab", "tts_model": "kokoro",
        }
        with (
            patch.object(gateway, "load_config", return_value=config),
            patch.dict(os.environ, {
                "DRISA_AUDIO_URL": audio_url, "DRISA_STT_URL": unsloth_url,
                "DRISA_TTS_URL": audio_url, "DRISA_STT_MODEL": moss,
                "DRISA_STT_FALLBACK_MODEL": parakeet, "DRISA_TTS_MODEL": "kokoro",
            }),
        ):
            resolved = gateway._unsloth_cfg()

        self.assertEqual(resolved["stt_model"], moss)
        self.assertEqual(resolved["fallback_stt_model"], parakeet)
        self.assertEqual(resolved["tts_model"], "kokoro")

    def test_audio_cpp_uses_short_stt_ids(self):
        audio_url = "http://127.0.0.1:8766/v1"
        config = {
            "unsloth_url": "http://127.0.0.1:8888/v1", "llm_host": "pc",
            "llm_url": "http://127.0.0.1:8888/v1", "audio_url": audio_url,
            "stt_url": audio_url, "stt_host": "homelab",
            "stt_model": "audio-cpp/audio.cpp-gguf/MOSS-Transcribe-Diarize-GGUF",
            "fallback_stt_model": "audio-cpp/audio.cpp-gguf/Parakeet-TDT-0.6B-v3-GGUF",
            "fallback_stt_host": "homelab", "fallback_stt_url": audio_url,
            "tts_url": audio_url, "tts_host": "homelab", "tts_model": "kokoro",
        }
        with (
            patch.object(gateway, "load_config", return_value=config),
            patch.dict(os.environ, {"DRISA_AUDIO_URL": audio_url, "DRISA_STT_URL": audio_url,
                                    "DRISA_TTS_URL": audio_url}),
        ):
            resolved = gateway._unsloth_cfg()

        self.assertEqual(resolved["stt_model"], "moss")
        self.assertEqual(resolved["fallback_stt_model"], "parakeet")

    def test_pc_audio_endpoint_defaults_stay_local_when_llm_is_remote(self):
        local_url = "http://127.0.0.1:8888/v1"
        config = {
            "unsloth_url": local_url, "llm_host": "vps",
            "llm_url": "https://vps.example/v1", "audio_url": "http://127.0.0.1:8766/v1",
            "stt_host": "pc", "tts_host": "pc",
            "stt_model": "audio-cpp/audio.cpp-gguf/MOSS-Transcribe-Diarize-GGUF",
            "fallback_stt_model": "audio-cpp/audio.cpp-gguf/Parakeet-TDT-0.6B-v3-GGUF",
            "tts_model": "audio-cpp/audio.cpp-gguf/Kokoro-82M-GGUF",
        }
        with (
            patch.object(gateway, "load_config", return_value=config),
            patch.dict(os.environ, {
                "DRISA_UNSLOTH_URL": local_url,
                "DRISA_AUDIO_URL": config["audio_url"],
                "DRISA_LLM_URL": "",
                "DRISA_STT_URL": "",
                "DRISA_TTS_URL": "",
                "DRISA_STT_MODEL": config["stt_model"],
                "DRISA_STT_FALLBACK_MODEL": config["fallback_stt_model"],
                "DRISA_TTS_MODEL": config["tts_model"],
                "DRISA_LLM_KEY": "",
            }),
        ):
            resolved = gateway._unsloth_cfg()

        self.assertEqual(resolved["llm_url"], "https://vps.example/v1")
        self.assertEqual(resolved["stt_url"], local_url)
        self.assertEqual(resolved["tts_url"], local_url)
        self.assertEqual(resolved["stt_model"], config["stt_model"])
        self.assertEqual(resolved["fallback_stt_model"], config["fallback_stt_model"])

    def test_default_stt_route_keeps_both_models_on_vps_before_laptop_fallback(self):
        config = dict(gateway.DEFAULT_CONFIG)
        config.pop("fallback_stt_url", None)
        with (
            patch.object(gateway, "load_config", return_value=config),
            patch.dict(os.environ, {
                "DRISA_AUDIO_URL": "https://vps.example/v1",
                "DRISA_HOMELAB_AUDIO_URL": "https://homelab.example/v1",
                "DRISA_STT_URL": "", "DRISA_STT_FALLBACK_URL": "",
                "DRISA_STT_HOST": "vps", "DRISA_STT_FALLBACK_HOST": "vps",
                "DRISA_STT_MODEL": "audio-cpp/audio.cpp-gguf/Parakeet-TDT-0.6B-v3-GGUF",
                "DRISA_STT_FALLBACK_MODEL": "audio-cpp/audio.cpp-gguf/MOSS-Transcribe-Diarize-GGUF",
            }),
        ):
            resolved = gateway._unsloth_cfg()

        self.assertEqual((resolved["stt_host"], resolved["stt_url"], resolved["stt_model"]),
                         ("vps", "https://vps.example/v1", "parakeet"))
        self.assertEqual((resolved["fallback_stt_host"], resolved["fallback_stt_url"], resolved["fallback_stt_model"]),
                         ("vps", "https://vps.example/v1", "moss"))

    def test_gaming_local_fallback_model_is_configurable_without_changing_vps_route(self):
        config = dict(gateway.DEFAULT_CONFIG)
        with (
            patch.object(gateway, "load_config", return_value=config),
            patch.dict(os.environ, {
                "DRISA_AUDIO_URL": "https://vps.example/v1",
                "DRISA_HOMELAB_AUDIO_URL": "https://homelab.example/v1",
                "DRISA_STT_URL": "https://vps.example/v1",
                "DRISA_STT_FALLBACK_URL": "https://vps.example/v1",
                "DRISA_STT_HOST": "vps", "DRISA_STT_FALLBACK_HOST": "vps",
                "DRISA_STT_MODEL": "moss", "DRISA_STT_FALLBACK_MODEL": "parakeet",
                "DRISA_STT_LOCAL_FALLBACK_MODEL": "local-parakeet",
            }),
        ):
            resolved = gateway._unsloth_cfg()
        self.assertEqual((resolved["stt_host"], resolved["stt_model"]), ("vps", "moss"))
        self.assertEqual((resolved["fallback_stt_host"], resolved["fallback_stt_model"]), ("vps", "parakeet"))
        self.assertEqual(resolved["laptop_stt_fallback_model"], "local-parakeet")

    def test_stt_tries_vps_models_then_homelab_models_before_laptop(self):
        config = dict(gateway.DEFAULT_CONFIG)
        config.update({
            "audio_url": "https://vps.example/v1",
            "homelab_audio_url": "https://homelab.example/v1",
            "stt_url": "https://vps.example/v1",
            "fallback_stt_url": "https://vps.example/v1",
            "stt_host": "vps", "stt_model": "moss",
            "fallback_stt_host": "vps", "fallback_stt_model": "parakeet",
            "laptop_stt_fallback": True,
        })
        with (
            patch.object(gateway, "load_config", return_value=config),
            patch.object(gateway, "unsloth_transcribe", side_effect=["", "", "", "", "laptop result"]) as transcribe,
            patch.dict(os.environ, {
                "DRISA_STT_ENGINE": "api", "DRISA_STT_HOST": "vps",
                "DRISA_STT_FALLBACK_HOST": "vps", "DRISA_STT_URL": "https://vps.example/v1",
                "DRISA_STT_FALLBACK_URL": "https://vps.example/v1",
                "DRISA_STT_MODEL": "moss", "DRISA_STT_FALLBACK_MODEL": "parakeet",
                "DRISA_AUDIO_URL": "https://vps.example/v1",
                "DRISA_HOMELAB_AUDIO_URL": "https://homelab.example/v1",
                "DRISA_STT_LAPTOP_FALLBACK": "true",
            }),
        ):
            result = gateway.transcribe(Path("unused.wav"))
        self.assertEqual(result, "laptop result")
        self.assertEqual(
            [(call.kwargs["host"], call.args[1]) for call in transcribe.call_args_list],
            [("vps", "moss"), ("vps", "parakeet"), ("homelab", "moss"), ("homelab", "parakeet"), ("pc", "audio-cpp/audio.cpp-gguf/Parakeet-TDT-0.6B-v3-GGUF")],
        )

    def test_gaming_route_never_uses_laptop_stt_when_local_fallback_is_disabled(self):
        config = dict(gateway.DEFAULT_CONFIG)
        config.update({
            "audio_url": "https://vps.example/v1", "homelab_audio_url": "https://homelab.example/v1",
            "stt_url": "https://vps.example/v1", "fallback_stt_url": "https://vps.example/v1",
            "stt_host": "vps", "stt_model": "moss", "fallback_stt_host": "vps",
            "fallback_stt_model": "parakeet", "laptop_stt_fallback": False,
        })
        with (
            patch.object(gateway, "load_config", return_value=config),
            patch.object(gateway, "unsloth_transcribe", return_value="") as transcribe,
            patch.dict(os.environ, {
                "DRISA_STT_ENGINE": "api", "DRISA_STT_HOST": "vps", "DRISA_STT_FALLBACK_HOST": "vps",
                "DRISA_STT_URL": "https://vps.example/v1", "DRISA_STT_FALLBACK_URL": "https://vps.example/v1",
                "DRISA_STT_MODEL": "moss", "DRISA_STT_FALLBACK_MODEL": "parakeet",
                "DRISA_AUDIO_URL": "https://vps.example/v1", "DRISA_HOMELAB_AUDIO_URL": "https://homelab.example/v1",
                "DRISA_STT_LAPTOP_FALLBACK": "false",
            }),
        ):
            result = gateway.transcribe(Path("unused.wav"))
        self.assertEqual(result, "")
        self.assertEqual(transcribe.call_count, 4)
        self.assertTrue(all(call.kwargs["host"] != "pc" for call in transcribe.call_args_list))


class GatewayAsyncAudioTests(unittest.IsolatedAsyncioTestCase):
    async def test_text_turn_requires_transcription_policy(self):
        config = {
            "allowlist": ["kiko-pc"],
            "policies": {"kiko-pc": {"transcribe": False, "reply": True}},
            "unknown": {"transcribe": False, "reply": False},
        }

        class FakeWebSocket:
            remote_address = "test"

            def __init__(self):
                self.messages = iter([
                    json.dumps({"type": "hello", "device_id": "kiko-pc", "token": "test-token"}),
                    json.dumps({"type": "text", "text": "Não autorizado."}),
                ])
                self.sent = []

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self.messages)
                except StopIteration:
                    raise StopAsyncIteration

            async def send(self, message):
                self.sent.append(json.loads(message))

        socket = FakeWebSocket()
        with (
            patch.object(gateway, "load_config", return_value=config),
            patch.object(gateway, "load_token", return_value="test-token"),
            patch.object(gateway, "llm_reply") as llm,
        ):
            await asyncio.wait_for(gateway.handle_client(socket), timeout=2)

        self.assertEqual([message["type"] for message in socket.sent], ["auth", "audio_error"])
        self.assertIn("não está autorizada", socket.sent[-1]["message"])
        llm.assert_not_called()

    async def test_publish_completed_turn_broadcasts_without_recalling_llm(self):
        config = {
            "allowlist": ["kiko-pc"],
            "policies": {"kiko-pc": {"transcribe": True, "reply": True}},
            "unknown": {"transcribe": False, "reply": False},
        }

        class FakeWebSocket:
            remote_address = "test"

            def __init__(self, messages=()):
                self.messages = iter(messages)
                self.sent = []

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self.messages)
                except StopIteration:
                    raise StopAsyncIteration

            async def send(self, message):
                self.sent.append(json.loads(message))

        source = FakeWebSocket([
            json.dumps({"type": "hello", "device_id": "kiko-pc", "user": "Kiko", "token": "test-token"}),
            json.dumps({"type": "publish", "text": "Qual é o estado da VPS?", "reply": "A VPS está operacional."}),
        ])
        android = FakeWebSocket()
        gateway.ACTIVE_CLIENTS.add(android)
        gateway.ACTIVE_CLIENT_POLICIES[android] = {"transcribe": True, "reply": True}
        try:
            with (
                patch.object(gateway, "load_config", return_value=config),
                patch.object(gateway, "load_token", return_value="test-token"),
                patch.object(gateway, "log_to_obsidian"),
                patch.object(gateway, "tts_kokoro", return_value=b"RIFF-audio"),
                patch.object(gateway, "llm_reply") as llm,
                patch.object(gateway, "send_to_drisa") as bridge,
            ):
                await asyncio.wait_for(gateway.handle_client(source), timeout=2)
        finally:
            gateway.ACTIVE_CLIENTS.discard(android)
            gateway.ACTIVE_CLIENT_POLICIES.pop(android, None)

        llm.assert_not_called()
        bridge.assert_not_called()
        self.assertEqual([m["type"] for m in android.sent], ["transcript", "reply", "processing", "tts"])
        self.assertEqual(android.sent[0]["text"], "Qual é o estado da VPS?")
        self.assertEqual(android.sent[1]["text"], "A VPS está operacional.")

    async def test_android_codex_turn_reaches_desktop_and_kokoro_after_memory_persist(self):
        transcript = "Codex, lê o estado do repositório."
        reply = "O repositório contém o módulo da gateway."

        class FakeWebSocket:
            remote_address = "test"

            def __init__(self):
                self.sent = []

            async def send(self, message):
                self.sent.append(json.loads(message))

        phone = FakeWebSocket()
        desktop = FakeWebSocket()
        original_clients = set(gateway.ACTIVE_CLIENTS)
        original_policies = dict(gateway.ACTIVE_CLIENT_POLICIES)
        gateway.ACTIVE_CLIENTS.update((phone, desktop))
        gateway.ACTIVE_CLIENT_POLICIES[phone] = {"transcribe": True, "reply": True}
        gateway.ACTIVE_CLIENT_POLICIES[desktop] = {"transcribe": True, "reply": True}
        try:
            with (
                patch.object(gateway, "codex_request", return_value=reply) as delegate,
                patch.object(gateway, "_unsloth_cfg") as llm_config,
                patch.object(gateway, "store_memory_turn") as store_turn,
                patch.object(gateway, "log_to_obsidian"),
                patch.object(gateway, "send_to_drisa"),
                patch.object(gateway, "send_reply_to_world"),
                patch.object(gateway, "tts_for_selected_model", return_value=b"RIFF-kokoro"),
            ):
                await gateway.process_text_turn(
                    phone, "redmi-note-11", "Kiko", transcript,
                    {"transcribe": True, "reply": True},
                )
        finally:
            gateway.ACTIVE_CLIENTS.clear()
            gateway.ACTIVE_CLIENTS.update(original_clients)
            gateway.ACTIVE_CLIENT_POLICIES.clear()
            gateway.ACTIVE_CLIENT_POLICIES.update(original_policies)

        delegate.assert_called_once_with(transcript)
        llm_config.assert_not_called()
        store_turn.assert_called_once_with(transcript, reply)
        for client in (phone, desktop):
            self.assertEqual([message["type"] for message in client.sent], [
                "transcript", "processing", "reply", "processing", "tts",
            ])
            self.assertEqual(client.sent[0]["text"], transcript)
            self.assertEqual(client.sent[2]["text"], reply)
            self.assertEqual(client.sent[4]["audio_b64"], base64.b64encode(b"RIFF-kokoro").decode())

    async def test_text_turn_uses_shared_pipeline_and_broadcasts_to_android_clients(self):
        config = {
            "allowlist": ["kiko-pc"],
            "policies": {"kiko-pc": {"transcribe": True, "reply": True}},
            "unknown": {"transcribe": False, "reply": False},
        }

        class FakeWebSocket:
            remote_address = "test"

            def __init__(self, messages=()):
                self.messages = iter(messages)
                self.sent = []

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self.messages)
                except StopIteration:
                    raise StopAsyncIteration

            async def send(self, message):
                self.sent.append(json.loads(message))

        source = FakeWebSocket([
            json.dumps({"type": "hello", "device_id": "kiko-pc", "user": "Kiko", "token": "test-token"}),
            json.dumps({"type": "text", "text": "Qual é o estado da VPS?"}),
        ])
        android = FakeWebSocket()
        transcript_only = FakeWebSocket()
        reply_only = FakeWebSocket()
        gateway.ACTIVE_CLIENTS.add(android)
        gateway.ACTIVE_CLIENTS.add(transcript_only)
        gateway.ACTIVE_CLIENTS.add(reply_only)
        gateway.ACTIVE_CLIENT_POLICIES[android] = {"transcribe": True, "reply": True}
        gateway.ACTIVE_CLIENT_POLICIES[transcript_only] = {"transcribe": True, "reply": False}
        gateway.ACTIVE_CLIENT_POLICIES[reply_only] = {"transcribe": False, "reply": True}
        try:
            with (
                patch.object(gateway, "load_config", return_value=config),
                patch.object(gateway, "load_token", return_value="test-token"),
                patch.object(gateway, "log_to_obsidian"),
                patch.object(gateway, "send_to_drisa") as bridge_input,
                patch.object(gateway, "llm_reply", return_value="A VPS está operacional.") as llm,
                patch.object(gateway, "send_reply_to_world") as bridge_reply,
                patch.object(gateway, "tts_kokoro", return_value=b"RIFF-audio"),
            ):
                await asyncio.wait_for(gateway.handle_client(source), timeout=2)
        finally:
            gateway.ACTIVE_CLIENTS.discard(android)
            gateway.ACTIVE_CLIENTS.discard(transcript_only)
            gateway.ACTIVE_CLIENTS.discard(reply_only)
            gateway.ACTIVE_CLIENT_POLICIES.pop(android, None)
            gateway.ACTIVE_CLIENT_POLICIES.pop(transcript_only, None)
            gateway.ACTIVE_CLIENT_POLICIES.pop(reply_only, None)

        self.assertEqual(source.sent[0]["type"], "auth")
        self.assertEqual(bridge_input.call_args.args[0], "Qual é o estado da VPS?")
        self.assertEqual(bridge_reply.call_args.args[0], "A VPS está operacional.")
        llm.assert_called_once_with("Qual é o estado da VPS?")
        self.assertEqual([m["type"] for m in android.sent], ["transcript", "processing", "reply", "processing", "tts"])
        self.assertEqual(android.sent[-1]["audio_b64"], base64.b64encode(b"RIFF-audio").decode())
        self.assertEqual([m["type"] for m in transcript_only.sent], ["transcript"])
        self.assertEqual([m["type"] for m in reply_only.sent], ["processing", "reply", "processing", "tts"])

    async def test_invalid_reauthentication_revokes_model_access(self):
        config = {
            "allowlist": ["trusted-device", "other-device"],
            "policies": {
                "trusted-device": {"transcribe": True, "reply": True},
                "other-device": {"transcribe": True, "reply": True},
            },
            "unknown": {"transcribe": False, "reply": False},
        }

        class FakeWebSocket:
            remote_address = "test"

            def __init__(self):
                self.messages = iter([
                    json.dumps({"type": "hello", "device_id": "trusted-device", "token": "test-token"}),
                    json.dumps({"type": "hello", "device_id": "other-device", "token": "wrong-token"}),
                    json.dumps({"type": "models_list", "request_id": "catalog", "host": "vps", "category": "llm"}),
                ])
                self.sent = []

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self.messages)
                except StopIteration:
                    raise StopAsyncIteration

            async def send(self, message):
                self.sent.append(json.loads(message))

        socket = FakeWebSocket()
        with (
            patch.object(gateway, "load_config", return_value=config),
            patch.object(gateway, "load_token", return_value="test-token"),
            patch.object(gateway, "model_catalog") as catalog,
            patch.object(gateway, "log_to_obsidian"),
        ):
            await asyncio.wait_for(gateway.handle_client(socket), timeout=2)

        self.assertEqual([message["type"] for message in socket.sent], ["auth", "auth", "model_operation"])
        self.assertEqual(socket.sent[1]["ok"], False)
        self.assertEqual(socket.sent[2]["ok"], False)
        catalog.assert_not_called()

    async def test_slow_inference_does_not_block_websocket_event_loop(self):
        wav = b"RIFF" + struct.pack("<I", 4) + b"WAVE"
        config = {
            "allowlist": ["test-device"],
            "policies": {"test-device": {"transcribe": True, "reply": True}},
            "unknown": {"transcribe": False, "reply": False},
        }

        class FakeWebSocket:
            remote_address = "test"

            def __init__(self):
                self.messages = iter([
                    json.dumps({"type": "hello", "device_id": "test-device", "token": "test-token"}),
                    json.dumps({"type": "audio", "audio_b64": base64.b64encode(wav).decode("ascii")}),
                ])
                self.sent = []

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self.messages)
                except StopIteration:
                    raise StopAsyncIteration

            async def send(self, message):
                self.sent.append(json.loads(message))

        def slow(value):
            time.sleep(0.08)
            return value

        socket = FakeWebSocket()
        ticks = 0
        finished = asyncio.Event()

        async def heartbeat():
            nonlocal ticks
            while not finished.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        with (
            patch.object(gateway, "load_config", return_value=config),
            patch.object(gateway, "load_token", return_value="test-token"),
            patch.object(gateway, "transcribe", side_effect=lambda _: slow("hello")),
            patch.object(gateway, "llm_reply", side_effect=lambda _: slow("reply")) as llm,
            patch.object(gateway, "tts_kokoro", side_effect=lambda _: slow(b"wav")) as tts,
            patch.object(gateway, "log_to_obsidian"),
            patch.object(gateway, "send_to_drisa"),
        ):
            heartbeat_task = asyncio.create_task(heartbeat())
            await asyncio.wait_for(gateway.handle_client(socket), timeout=2)
            finished.set()
            await heartbeat_task

        self.assertGreaterEqual(ticks, 5)
        self.assertEqual(
            [message["type"] for message in socket.sent],
            ["auth", "processing", "transcript", "processing", "reply", "processing", "tts"],
        )
        llm.assert_called_once_with("hello")
        tts.assert_called_once_with("reply")

    async def test_definitive_omni_transcription_error_falls_back_to_configured_stt(self):
        import requests

        wav = b"RIFF" + struct.pack("<I", 4) + b"WAVE"
        config = {
            "allowlist": ["test-device"],
            "policies": {"test-device": {"transcribe": True, "reply": True}},
            "unknown": {"transcribe": False, "reply": False},
        }

        class FakeWebSocket:
            remote_address = "test"

            def __init__(self):
                self.messages = iter([
                    json.dumps({"type": "hello", "device_id": "test-device", "token": "test-token"}),
                    json.dumps({"type": "audio", "audio_b64": base64.b64encode(wav).decode("ascii")}),
                ])
                self.sent = []

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self.messages)
                except StopIteration:
                    raise StopAsyncIteration

            async def send(self, message):
                self.sent.append(json.loads(message))

        socket = FakeWebSocket()
        with (
            patch.object(gateway, "load_config", return_value=config),
            patch.object(gateway, "load_token", return_value="test-token"),
            patch.object(gateway, "_omni_selected", return_value=True),
            patch.object(gateway, "transcribe_lfm3_omni", side_effect=requests.HTTPError("Omni unavailable")),
            patch.object(gateway, "transcribe", return_value="Qual é o estado da VPS?") as fallback,
            patch.object(gateway, "llm_reply", return_value="A VPS está operacional."),
            patch.object(gateway, "tts_kokoro", return_value=b"RIFF-audio"),
            patch.object(gateway, "log_to_obsidian"),
            patch.object(gateway, "send_to_drisa"),
            patch.object(gateway, "send_reply_to_world"),
        ):
            await asyncio.wait_for(gateway.handle_client(socket), timeout=2)

        fallback.assert_called_once()
        self.assertEqual(fallback.call_args.args[0].read_bytes(), wav)
        self.assertTrue(any("a tentar Parakeet e MOSS" in item.get("message", "") for item in socket.sent))
        self.assertEqual(socket.sent[-1]["type"], "tts")

    async def test_empty_transcript_returns_terminal_audio_error(self):
        wav = b"RIFF" + struct.pack("<I", 4) + b"WAVE"
        config = {
            "allowlist": ["test-device"],
            "policies": {"test-device": {"transcribe": True, "reply": True}},
            "unknown": {"transcribe": False, "reply": False},
        }

        class FakeWebSocket:
            remote_address = "test"

            def __init__(self):
                self.messages = iter([
                    json.dumps({"type": "hello", "device_id": "test-device", "token": "test-token"}),
                    json.dumps({"type": "audio", "audio_b64": base64.b64encode(wav).decode("ascii")}),
                ])
                self.sent = []

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self.messages)
                except StopIteration:
                    raise StopAsyncIteration

            async def send(self, message):
                self.sent.append(json.loads(message))

        socket = FakeWebSocket()
        with (
            patch.object(gateway, "load_config", return_value=config),
            patch.object(gateway, "load_token", return_value="test-token"),
            patch.object(gateway, "transcribe", return_value=""),
            patch.object(gateway, "log_to_obsidian"),
        ):
            await asyncio.wait_for(gateway.handle_client(socket), timeout=2)

        self.assertEqual([message["type"] for message in socket.sent], ["auth", "processing", "audio_error"])
        self.assertIn("não conseguiram transcrever", socket.sent[-1]["message"])


def tearDownModule():
    _TEST_ROOT.cleanup()


if __name__ == "__main__":
    unittest.main()
