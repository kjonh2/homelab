function Set-DrisaGamingEnvironment {
    $env:DRISA_STT_ENGINE = 'api'
    $env:DRISA_STT_MODEL = 'parakeet'
    $env:DRISA_STT_FALLBACK_MODEL = 'moss'
    $env:DRISA_STT_URL = $env:DRISA_AUDIO_URL
    $env:DRISA_STT_FALLBACK_URL = $env:DRISA_AUDIO_URL
    $env:DRISA_STT_FALLBACK_HOST = 'vps'
    $env:DRISA_STT_LAPTOP_FALLBACK = 'false'
    # Route priority is VPS Parakeet -> VPS MOSS -> homelab -> laptop.
    $env:DRISA_STT_LOCAL_FALLBACK_MODEL = 'audio-cpp/audio.cpp-gguf/Parakeet-TDT-0.6B-v3-GGUF'
    $env:DRISA_TTS_ENGINE = 'api'
    $env:DRISA_TTS_MODEL = 'kokoro'
    $env:DRISA_TTS_URL = $env:DRISA_AUDIO_URL
    $env:DRISA_TTS_FALLBACK_URL = $env:DRISA_HOMELAB_AUDIO_URL
    $env:DRISA_TTS_FALLBACK_HOST = 'homelab'
    $env:DRISA_TTS_VOICE = 'pf_dora'
    $env:DRISA_LLM_URL = 'https://vps-4e5174e4.tail2931da.ts.net:8445/v1'
    $env:DRISA_LLM_HOST = 'vps'
    # Gaming mode changes where inference runs, not which text model is selected.
    # Preserve DRISA_LLM_MODEL loaded from gateway_config.json by the watchdog.
}

function Get-DrisaGamingModelServerProcesses {
    $unslothRoot = Join-Path $env:USERPROFILE '.unsloth'
    $processes = @(Get-CimInstance Win32_Process)
    $serverIds = New-Object 'System.Collections.Generic.HashSet[int]'
    foreach ($process in $processes) {
        $path = [string]$process.ExecutablePath
        $insideUnsloth = $path.StartsWith($unslothRoot + '\', [StringComparison]::OrdinalIgnoreCase)
        if ($insideUnsloth -and ([string]$process.Name) -match '^(?i:unsloth|llama-server|python)\.exe$') {
            [void]$serverIds.Add([int]$process.ProcessId)
        }
    }
    $changed = $true
    while ($changed) {
        $changed = $false
        foreach ($process in $processes) {
            if ($serverIds.Contains([int]$process.ParentProcessId) -and
                $serverIds.Add([int]$process.ProcessId)) {
                $changed = $true
            }
        }
    }
    $processes | Where-Object { $serverIds.Contains([int]$_.ProcessId) }
}

function Stop-DrisaGamingModelServer {
    Get-DrisaGamingModelServerProcesses | ForEach-Object {
        try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop } catch {}
    }
    Start-Sleep -Milliseconds 500
    Get-DrisaGamingModelServerProcesses | ForEach-Object {
        try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop } catch {}
    }
}

function Stop-DrisaGamingWorld {
    Get-CimInstance Win32_Process | Where-Object {
        $_.CommandLine -match '(?i)drisa_main\.py|drisa_world\.exe'
    } | ForEach-Object {
        try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop } catch {}
    }
}
