# Drisa Windows voice gateway

The Windows voice gateway that connects the Iku Android app to Drisa is tracked here. Runtime configuration, recordings, tokens, API keys, and local model state stay outside Git in `%USERPROFILE%\workspace\drisa` by default.

## Install or update

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r deploy\windows\requirements-drisa-gateway.txt
$env:DRISA_HOME = "$env:USERPROFILE\workspace\drisa"
Copy-Item -Force deploy\windows\drisa_voice_gateway.py "$env:DRISA_HOME\drisa_voice_gateway.py"
& "$env:DRISA_HOME\venv\Scripts\python.exe" "$env:DRISA_HOME\drisa_voice_gateway.py"
```

The existing startup launcher may run the gateway instead of the final command. Do not start a second instance while port 8765 is in use.

## Paths and network

- `DRISA_HOME` selects the runtime folder. It contains `gateway_config.json` and local credentials such as `gateway_token.txt`, `iku_lfm3.key`, and `unsloth.key`; never commit these files.
- `DRISA_VAULT_PATH` overrides the Obsidian voice-log folder.
- `DRISA_WHISPER_EXE` and `DRISA_WHISPER_MODEL` override the optional local Whisper fallback.
- The gateway listens on `127.0.0.1:8765`; Tailscale Serve forwards the tailnet-only HTTPS name to loopback. It is not exposed on LAN interfaces.
- WebSocket messages are capped at 8 MiB and decoded audio at 6 MiB. Audio must be valid base64 containing a RIFF/WAVE file with a matching declared length. Synchronous STT, LLM, and TTS calls run in worker threads so long inference does not block WebSocket keepalives.
- When STT is selected on the laptop and the model is Unsloth audio.cpp MOSS or Parakeet, the gateway reads the downloaded/loaded catalog and loads the selected model through Unsloth's native audio STT API, then transcribes through `/api/inference/audio/transcriptions` with `device=auto`. Short `moss` and `parakeet` fallback aliases are normalized to the native package IDs and loaded on demand. This keeps laptop MOSS/Parakeet selection independent of Unsloth MCP. The homelab audio.cpp service continues to use its OpenAI-compatible `/v1/audio/transcriptions` route; Kokoro continues to use `/v1/audio/speech`.
- The laptop microphone loop honors `DRISA_LLM_HOST` and `DRISA_LLM_URL`: it tries the selected private VPS or PC model first, then the other configured host, retrying once with a larger output budget per host. If both fail or return an empty/echoed answer, it speaks a short retry prompt; exact model echoes are suppressed before TTS.
- The Iku app authenticates before model management or replies. Add trusted `device_id` values to the runtime `allowlist` and configure their policies before enabling voice replies; the tracked defaults trust no devices.
- Desktop speech from `drisa_main.py` keeps its existing PostgreSQL-backed LLM turn, then publishes that transcript and exact reply through the authenticated local gateway. The gateway synthesizes one Kokoro WAV and broadcasts transcript, reply, and audio to connected Iku clients; it does not call the LLM a second time. Each recipient's `transcribe` policy gates transcript delivery; `reply` gates response text, processing status, and TTS audio. Gaming-mode desktop speech sends its transcript to the same gateway, so it uses the shared conversation memory and returns the same Kokoro audio. The local gateway client uses the existing `kiko-pc` allowlist entry and reads its token from `gateway_token.txt` without exposing it in logs.

The gateway records voice content in the configured Obsidian vault and recordings folder, matching the existing Drisa policy. Use the Iku app to inspect model catalogs and load models; do not place model API keys in Git.

## Gaming mode

Run `powershell -ExecutionPolicy Bypass -File deploy\windows\install_drisa.ps1` from the repository root to install the tracked gateway, both microphone listeners, the local status panel, and mode/watchdog scripts into `%USERPROFILE%\workspace\drisa`. The installer leaves runtime credentials and configuration files in place. Install the pinned listener dependencies from `deploy\windows\requirements-drisa-listener.txt` into the existing venv, then run `powershell -ExecutionPolicy Bypass -File $env:USERPROFILE\workspace\drisa\register_drisa_watchdog.ps1` once. The watchdog starts the gateway and selected microphone listener at logon, then checks them every minute while signed in. The registration disables the obsolete `Drisa Voice Gateway` task so only the watchdog launches and monitors the gateway. In gaming mode, the local status panel is available at `http://127.0.0.1:8111/`; it listens only on loopback, does not enable cross-origin access, and renders transcript text as text.

The normal laptop listener gates microphone segments locally with the small Portuguese Vosk model. The VAD emits bounded 15-second chunks if ambient audio never reaches confirmed silence; a chunk reaches remote STT only when Vosk recognizes a Drisa alias anywhere in it. The first launch downloads the official 31 MB Portuguese model if it is not already cached. If the model cannot load, the listener fails closed and does not send ambient speech to STT. The Android client remains push-to-talk and does not use this wake-word gate.

Normal mode starts Unsloth with a loopback bind request for `127.0.0.1:8888` and disables its Cloudflare auto-tunnel. The microphone loop uses the selected `llm_host` from `gateway_config.json`, then tries the other configured private host if needed. Run `drisa_mode.ps1 gaming` to stop the laptop's Unsloth process tree and 3D world while leaving the gateway and microphone listener available. Gaming sends text to the private VPS LFM3 endpoint. STT tries VPS Parakeet, VPS MOSS, homelab Parakeet, then homelab MOSS. Laptop STT is disabled while gaming. In normal mode, laptop Parakeet remains the last fallback after remote models fail. Kokoro speech is generated on the VPS with the homelab as its fallback. The watchdog keeps loopback-only SSH forwards for the VPS (`127.0.0.1:8767`) and homelab (`127.0.0.1:8766`) alive. `drisa_mode.ps1 normal` returns serving to the laptop and restarts the 3D world. The VPS and homelab MOSS, Parakeet, and Kokoro catalogs are confirmed; real microphone and Redmi playback remain unverified while the phone is offline.

Long-running listener logs are size-rotated: Normal mode keeps `drisa_v2.log` at 8 MiB plus four backups, and Gaming mode keeps `drisa_local.log` at 5 MiB plus three backups. The one-minute watchdog's small startup log is separate.

## Restrict Unsloth to local Drisa

Unsloth Studio is launched with a loopback bind request, but the current Windows process also listened on LAN and Tailscale interface addresses. Requests without an API key were rejected remotely, but those routes are not needed: the local Drisa gateway uses `http://127.0.0.1:8888/v1`, and remote app control goes through the authenticated gateway. Run `deploy\windows\restrict_unsloth_network.ps1` from an elevated PowerShell session to install an idempotent Windows Firewall block for TCP/8888 from RFC1918, IPv4 link-local, IPv6 ULA/link-local, and Tailscale ranges while preserving loopback access. Recheck the port after Unsloth updates or when attaching the laptop to a network with non-private addressing.
