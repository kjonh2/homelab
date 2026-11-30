package com.iknowu.app

import android.Manifest
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaPlayer
import android.media.MediaRecorder
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.net.Uri
import android.util.Base64
import android.widget.Button
import android.widget.ArrayAdapter
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.Spinner
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.FileOutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/** Push-to-talk link to the laptop Drisa gateway over the private Tailscale network. */
class DrisaVoiceActivity : AppCompatActivity() {
    private val prefs by lazy { getSharedPreferences("drisa_voice", MODE_PRIVATE) }
    private val client by lazy {
        OkHttpClient.Builder().readTimeout(0, TimeUnit.MILLISECONDS).build()
    }
    private var socket: WebSocket? = null
    private var authenticated = false
    @Volatile private var reconnectEnabled = false
    private var reconnectAttempt = 0
    private var recorder: AudioRecord? = null
    private var replyPlayer: MediaPlayer? = null
    private var replyAudioFile: File? = null
    private var recordThread: Thread? = null
    private val recording = AtomicBoolean(false)
    private val mainHandler = Handler(Looper.getMainLooper())
    private val reconnectTask = Runnable {
        if (reconnectEnabled && socket == null && !isFinishing && !isDestroyed) connect()
    }
    private val audioResponseTimeout = Runnable {
        setStatus("A resposta da Drisa demorou demasiado nesta etapa. Tenta novamente.")
    }
    private val audioStageTimeoutMs = 210_000L
    private val recordingLimit = Runnable {
        if (recording.get()) {
            setStatus("Limite de gravação de 2 minutos atingido. A enviar a mensagem.")
            stopRecording()
        }
    }
    private val pcm = ByteArrayOutputStream()
    private lateinit var endpoint: EditText
    private lateinit var deviceId: EditText
    private lateinit var token: EditText
    private lateinit var tokenStatus: TextView
    private lateinit var status: TextView
    private lateinit var transcript: TextView
    private lateinit var connectButton: Button
    private lateinit var talkButton: Button
    private lateinit var attachImageButton: Button
    private lateinit var imageStatus: TextView
    private lateinit var modelHostPicker: Spinner
    private lateinit var modelCategoryPicker: Spinner
    private lateinit var modelPicker: Spinner
    private lateinit var modelStatus: TextView
    private lateinit var refreshModelsButton: Button
    private lateinit var loadModelButton: Button
    private var modelChoices: List<ModelChoice> = emptyList()
    private var pendingCatalogRequest = ""
    private var pendingImageBytes: ByteArray? = null

    private data class ModelChoice(val id: String, val loaded: Boolean)

    private val requestMic = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        if (granted) startRecording() else setStatus("É necessário permitir o microfone para falar com a Drisa.")
    }
    private val pickImage = registerForActivityResult(ActivityResultContracts.GetContent()) { uri ->
        if (uri != null) prepareImage(uri)
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        title = "Drisa"
        buildScreen()
        endpoint.setText(prefs.getString("endpoint", "wss://iknowu.tail2931da.ts.net/"))
        deviceId.setText(prefs.getString("device", "redmi-note-11"))
        token.setText("")
        val savedToken = runCatching { SecureDrisaSettings.load(this) }
        tokenStatus.text = when {
            savedToken.isFailure -> "Não foi possível ler o token guardado. Introduz novamente."
            savedToken.getOrNull().isNullOrBlank() -> "Token não configurado neste telemóvel."
            else -> "Token guardado de forma cifrada neste telemóvel."
        }
        token.addTextChangedListener(object : android.text.TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) = Unit
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) {
                if (!s.isNullOrBlank()) tokenStatus.text = "O token será guardado cifrado ao ligar."
            }
            override fun afterTextChanged(s: android.text.Editable?) = Unit
        })
        connectButton.setOnClickListener { if (socket == null) connect() else disconnect() }
        attachImageButton.setOnClickListener {
            if (pendingImageBytes != null) {
                pendingImageBytes = null
                attachImageButton.text = "Anexar imagem"
                imageStatus.text = "Sem imagem anexada."
            } else pickImage.launch("image/*")
        }
        refreshModelsButton.setOnClickListener { requestModelCatalog() }
        loadModelButton.setOnClickListener { loadSelectedModel() }
        modelHostPicker.onItemSelectedListener = modelSelectionListener
        modelCategoryPicker.onItemSelectedListener = modelSelectionListener
        talkButton.setOnClickListener {
            if (recording.get()) stopRecording()
            else if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) startRecording()
            else requestMic.launch(Manifest.permission.RECORD_AUDIO)
        }
        updateButtons()
    }

    private fun buildScreen() {
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(20), dp(16), dp(20), dp(20))
        }
        fun label(text: String) = TextView(this).apply {
            this.text = text
            textSize = 14f
            setPadding(0, dp(10), 0, dp(4))
        }
        endpoint = EditText(this).apply {
            hint = "wss://iknowu.tail2931da.ts.net/"
            setSingleLine(true)
            inputType = android.text.InputType.TYPE_CLASS_TEXT or android.text.InputType.TYPE_TEXT_VARIATION_URI
        }
        deviceId = EditText(this).apply { hint = "redmi-note-11"; setSingleLine(true) }
        token = EditText(this).apply {
            hint = "Token da gateway Drisa"
            setSingleLine(true)
            inputType = android.text.InputType.TYPE_CLASS_TEXT or android.text.InputType.TYPE_TEXT_VARIATION_PASSWORD
        }
        status = label("Desligada")
        connectButton = Button(this).apply { text = "Ligar à Drisa" }
        talkButton = Button(this).apply { text = "Gravar mensagem de voz"; isEnabled = false }
        attachImageButton = Button(this).apply { text = "Anexar imagem" }
        imageStatus = label("Sem imagem anexada.").apply { textSize = 12f }
        transcript = TextView(this).apply {
            textSize = 16f
            setPadding(0, dp(12), 0, dp(12))
            setTextIsSelectable(true)
        }
        root.addView(label("Endereço privado da gateway"))
        root.addView(endpoint, matchWrap())
        root.addView(label("Identificador deste telemóvel"))
        root.addView(deviceId, matchWrap())
        root.addView(label("Token da gateway"))
        root.addView(token, matchWrap())
        tokenStatus = label("Token não configurado neste telemóvel.")
        tokenStatus.textSize = 12f
        root.addView(tokenStatus, matchWrap())
        root.addView(connectButton, matchWrap())
        root.addView(status, matchWrap())
        root.addView(talkButton, matchWrap())
        root.addView(attachImageButton, matchWrap())
        root.addView(imageStatus, matchWrap())
        root.addView(label("Modelos da Drisa"))
        root.addView(label("Onde carregar"))
        modelHostPicker = Spinner(this).apply {
            adapter = spinnerAdapter(listOf("Portátil", "VPS", "Homelab"))
            // The VPS is the primary LLM host; keep the other locations selectable.
            setSelection(1, false)
        }
        root.addView(modelHostPicker, matchWrap())
        root.addView(label("Categoria"))
        modelCategoryPicker = Spinner(this).apply {
            adapter = spinnerAdapter(listOf("Texto (LLM)", "Transcrição (STT)", "Voz (Kokoro TTS)"))
        }
        root.addView(modelCategoryPicker, matchWrap())
        root.addView(label("Modelo"))
        modelPicker = Spinner(this)
        root.addView(modelPicker, matchWrap())
        modelStatus = label("Liga à Drisa para consultar os modelos.")
        root.addView(modelStatus, matchWrap())
        refreshModelsButton = Button(this).apply { text = "Atualizar modelos" }
        loadModelButton = Button(this).apply { text = "Carregar neste host"; isEnabled = false }
        root.addView(refreshModelsButton, matchWrap())
        root.addView(loadModelButton, matchWrap())
        val scroll = ScrollView(this).apply { addView(transcript) }
        root.addView(scroll, LinearLayout.LayoutParams(-1, 0, 1f))
        setContentView(root)
    }

    private fun connect() {
        reconnectEnabled = true
        mainHandler.removeCallbacks(reconnectTask)
        val url = endpoint.text.toString().trim()
        val id = deviceId.text.toString().trim()
        val secret = token.text.toString().ifBlank {
            runCatching { SecureDrisaSettings.load(this) }.getOrNull().orEmpty()
        }
        if (!url.startsWith("wss://") || id.isBlank()) {
            setStatus("Indica um endereço wss:// e o identificador deste telemóvel.")
            return
        }
        if (secret.isBlank()) {
            tokenStatus.text = "Token não configurado neste telemóvel."
            setStatus("Introduz o token da gateway para ligar à Drisa.")
            return
        }
        if (Build.VERSION.SDK_INT < 23) {
            setStatus("A ligação segura requer Android 6.0 ou posterior.")
            return
        }
        try {
            SecureDrisaSettings.save(this, url, id, secret)
        } catch (error: Exception) {
            setStatus("Não foi possível guardar o token com segurança: ${error.message ?: "erro"}")
            return
        }
        token.setText("")
        tokenStatus.text = "Token guardado de forma cifrada neste telemóvel."
        setStatus("A ligar à gateway privada…")
        val request = Request.Builder().url(url).build()
        socket = client.newWebSocket(request, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                val hello = JSONObject()
                    .put("type", "hello")
                    .put("device_id", id)
                    .put("user", "Kiko")
                    .put("token", secret)
                webSocket.send(hello.toString())
                runOnUiThread { setStatus("Ligada; a autenticar…") }
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                try {
                    val message = JSONObject(text)
                    when (message.optString("type")) {
                        "auth" -> {
                            authenticated = message.optBoolean("ok")
                            runOnUiThread {
                                setStatus(if (authenticated) "Ligada e autenticada. Toca no botão para gravar uma mensagem." else "A gateway não autorizou este dispositivo. Confirma a allowlist.")
                                updateButtons()
                                if (authenticated) {
                                    reconnectAttempt = 0
                                    mainHandler.removeCallbacks(reconnectTask)
                                    requestModelCatalog()
                                }
                            }
                        }
                        "models_catalog" -> runOnUiThread { showModelCatalog(message) }
                        "model_operation" -> runOnUiThread { showModelOperation(message) }
                        "processing" -> runOnUiThread {
                            awaitAudioResponse(message.optString("message", "A Drisa está a responder…"))
                        }
                        "transcript" -> runOnUiThread {
                            appendMessage("Tu", message.optString("text"))
                            awaitAudioResponse("Transcrição recebida; a Drisa está a preparar a resposta…")
                        }
                        "reply" -> runOnUiThread {
                            appendMessage("Drisa", message.optString("text"))
                            awaitAudioResponse("Resposta pronta; a preparar voz da Drisa…")
                        }
                        "audio_error" -> runOnUiThread {
                            clearAudioResponseTimeout()
                            setStatus(message.optString("message", "Áudio inválido."))
                        }
                        "tts" -> playReply(message.optString("audio_b64"))
                    }
                } catch (_: Exception) {
                    runOnUiThread {
                        clearAudioResponseTimeout()
                        setStatus("A gateway enviou uma resposta inválida.")
                    }
                }
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                scheduleReconnect(webSocket, DrisaConnectionError.userMessage(t, response?.code))
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                scheduleReconnect(webSocket, "Ligação terminada.")
            }
        })
        updateButtons()
    }

    private fun scheduleReconnect(webSocket: WebSocket, reason: String) {
        if (socket !== webSocket) return
        socket = null
        authenticated = false
        val delaySeconds = (1 shl reconnectAttempt.coerceAtMost(5)).coerceAtMost(30)
        reconnectAttempt += 1
        mainHandler.post {
            if (isFinishing || isDestroyed) return@post
            clearAudioResponseTimeout()
            updateButtons()
            if (reconnectEnabled && !isFinishing && !isDestroyed) {
                setStatus("$reason A tentar novamente em ${delaySeconds}s.")
                mainHandler.removeCallbacks(reconnectTask)
                mainHandler.postDelayed(reconnectTask, delaySeconds * 1000L)
            } else {
                setStatus(reason)
            }
        }
    }

    private fun disconnect() {
        reconnectEnabled = false
        reconnectAttempt = 0
        mainHandler.removeCallbacks(reconnectTask)
        clearAudioResponseTimeout()
        stopRecording(send = false)
        authenticated = false
        socket?.close(1000, "user disconnected")
        socket = null
        setStatus("Desligada")
        updateButtons()
    }

    private fun startRecording() {
        if (!authenticated) { setStatus("Liga e autentica a Drisa antes de gravar."); return }
        if (recording.get()) return
        var pendingRecorder: AudioRecord? = null
        try {
            val minBuffer = AudioRecord.getMinBufferSize(16000, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
            if (minBuffer <= 0) { setStatus("Este dispositivo não suporta gravação de voz (código $minBuffer)."); return }
            val audioRecord = AudioRecord(
                MediaRecorder.AudioSource.VOICE_RECOGNITION,
                16000,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
                maxOf(minBuffer, 8192)
            )
            pendingRecorder = audioRecord
            if (audioRecord.state != AudioRecord.STATE_INITIALIZED) {
                audioRecord.release()
                setStatus("Não foi possível iniciar o microfone. Verifica a permissão e se outra app o está a usar.")
                return
            }
            audioRecord.startRecording()
            if (audioRecord.recordingState != AudioRecord.RECORDSTATE_RECORDING) {
                audioRecord.release()
                setStatus("O Android não iniciou a captura do microfone.")
                return
            }
            pcm.reset()
            recorder = audioRecord
            recording.set(true)
            talkButton.text = "Parar e enviar voz"
            setStatus("Microfone ativo. Fala agora; toca em “Parar e enviar voz” para enviar.")
            mainHandler.postDelayed(recordingLimit, 120_000)
            recordThread = Thread {
                val buffer = ByteArray(maxOf(minBuffer, 8192))
                while (recording.get()) {
                    try {
                        val count = audioRecord.read(buffer, 0, buffer.size)
                        if (count > 0) synchronized(pcm) { pcm.write(buffer, 0, count) }
                        else if (count < 0) {
                            runOnUiThread { finishFailedCapture(audioRecord, "Erro ao ler o microfone (código $count).") }
                            break
                        }
                    } catch (error: Exception) {
                        runOnUiThread {
                            finishFailedCapture(audioRecord, "A captura foi interrompida: ${error.javaClass.simpleName}.")
                        }
                        break
                    }
                }
            }.apply { name = "DrisaAudioCapture"; start() }
        } catch (_: SecurityException) {
            recording.set(false)
            pendingRecorder?.release()
            recorder = null
            setStatus("Permissão do microfone recusada. Ativa Microfone para a app Iku nas definições Android.")
        } catch (error: Exception) {
            recording.set(false)
            pendingRecorder?.release()
            recorder = null
            setStatus("Falha ao iniciar a captura: ${error.javaClass.simpleName}.")
        }
    }

    private fun finishFailedCapture(failedRecorder: AudioRecord, message: String) {
        if (!recording.compareAndSet(true, false)) return
        mainHandler.removeCallbacks(recordingLimit)
        if (recorder === failedRecorder) {
            try { failedRecorder.stop() } catch (_: Exception) { }
            failedRecorder.release()
            recorder = null
        }
        recordThread = null
        setStatus(message)
        updateButtons()
    }

    private fun stopRecording(send: Boolean = true) {
        if (!recording.compareAndSet(true, false)) return
        mainHandler.removeCallbacks(recordingLimit)
        try { recorder?.stop() } catch (_: Exception) { }
        try { recordThread?.join(1200) } catch (_: InterruptedException) { Thread.currentThread().interrupt() }
        recorder?.release()
        recorder = null
        recordThread = null
        val bytes = synchronized(pcm) { pcm.toByteArray() }
        if (send && authenticated && bytes.size < 16000) {
            setStatus("Não foi captado áudio suficiente. Mantém a gravação enquanto falas e tenta novamente.")
        } else if (send && bytes.isNotEmpty() && authenticated) {
            val wav = makeWav(bytes, 16000, 1, 16)
            val message = JSONObject()
                .put("type", "audio")
                .put("audio_b64", Base64.encodeToString(wav, Base64.NO_WRAP))
            val image = pendingImageBytes
            if (image != null) {
                message.put("image_b64", Base64.encodeToString(image, Base64.NO_WRAP))
                    .put("image_mime", "image/jpeg")
            }
            val sent = socket?.send(message.toString()) == true
            if (sent) awaitAudioResponse("Áudio enviado. A Drisa está a responder…")
            else setStatus("Não foi possível enviar o áudio.")
            if (image != null && sent) {
                pendingImageBytes = null
                attachImageButton.text = "Anexar imagem"
                imageStatus.text = "Imagem enviada com esta mensagem."
            }
        } else if (send && bytes.isEmpty()) {
            setStatus("A gravação ficou vazia. Verifica a permissão e o microfone do telemóvel.")
        }
        updateButtons()
    }

    private fun playReply(encoded: String) {
        clearAudioResponseTimeout()
        val audioFile = try {
            val file = File.createTempFile("drisa-reply-", ".wav", cacheDir)
            FileOutputStream(file).use { it.write(Base64.decode(encoded, Base64.DEFAULT)) }
            file
        } catch (_: Exception) {
            runOnUiThread { setStatus("Recebi a resposta, mas não consegui preparar o áudio.") }
            return
        }

        runOnUiThread {
            replyPlayer?.let { previous ->
                try { if (previous.isPlaying) previous.stop() } catch (_: Exception) { }
                previous.release()
            }
            replyAudioFile?.delete()
            val player = MediaPlayer()
            replyPlayer = player
            replyAudioFile = audioFile
            try {
                player.setAudioAttributes(
                    AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_MEDIA)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                        .build()
                )
                player.setOnPreparedListener {
                    it.start()
                    setStatus("A reproduzir a resposta da Drisa.")
                }
                player.setOnCompletionListener { releaseReplyPlayer(it, audioFile) }
                player.setOnErrorListener { mp, _, _ ->
                    releaseReplyPlayer(mp, audioFile)
                    setStatus("Recebi a resposta, mas não consegui reproduzir o áudio.")
                    true
                }
                player.setDataSource(audioFile.absolutePath)
                player.prepareAsync()
            } catch (_: Exception) {
                releaseReplyPlayer(player, audioFile)
                setStatus("Recebi a resposta, mas não consegui reproduzir o áudio.")
            }
        }
    }

    private fun prepareImage(uri: Uri) {
        runCatching {
            val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
            contentResolver.openInputStream(uri).use { input ->
                requireNotNull(input) { "Não foi possível abrir a imagem." }
                BitmapFactory.decodeStream(input, null, bounds)
            }
            require(bounds.outWidth > 0 && bounds.outHeight > 0) { "Formato de imagem inválido." }
            var sample = 1
            while (maxOf(bounds.outWidth, bounds.outHeight) / sample > 1280) sample *= 2
            val options = BitmapFactory.Options().apply { inSampleSize = sample }
            val bitmap = contentResolver.openInputStream(uri).use { input ->
                requireNotNull(input) { "Não foi possível abrir a imagem." }
                requireNotNull(BitmapFactory.decodeStream(input, null, options)) { "Não foi possível descodificar a imagem." }
            }
            val maxSide = maxOf(bitmap.width, bitmap.height)
            val scaled = if (maxSide > 1280) {
                val scale = 1280f / maxSide
                Bitmap.createScaledBitmap(bitmap, (bitmap.width * scale).toInt(), (bitmap.height * scale).toInt(), true)
            } else bitmap
            var jpeg: ByteArray? = null
            for (quality in listOf(82, 72, 62, 52)) {
                val output = ByteArrayOutputStream()
                scaled.compress(Bitmap.CompressFormat.JPEG, quality, output)
                jpeg = output.toByteArray()
                if (jpeg.size <= 1024 * 1024) break
            }
            if (scaled !== bitmap) scaled.recycle()
            bitmap.recycle()
            requireNotNull(jpeg).also { require(it.size <= 1024 * 1024) { "A imagem excede 1 MB depois da compressão." } }
        }.onSuccess { jpeg ->
            pendingImageBytes = jpeg
            attachImageButton.text = "Remover imagem"
            imageStatus.text = "Imagem pronta (${jpeg.size / 1024} KB); requer VPS LFM3 Omni e será enviada com a próxima mensagem de voz."
        }.onFailure { error ->
            pendingImageBytes = null
            attachImageButton.text = "Anexar imagem"
            imageStatus.text = "Não foi possível anexar a imagem: ${error.message ?: "formato inválido"}"
        }
    }

    private fun releaseReplyPlayer(player: MediaPlayer, audioFile: File) {
        try { player.release() } catch (_: Exception) { }
        audioFile.delete()
        if (replyPlayer === player) {
            replyPlayer = null
            replyAudioFile = null
        }
    }

    private fun appendMessage(speaker: String, text: String) {
        transcript.append("$speaker: $text\n\n")
    }

    private fun awaitAudioResponse(message: String) {
        mainHandler.removeCallbacks(audioResponseTimeout)
        setStatus(message)
        mainHandler.postDelayed(audioResponseTimeout, audioStageTimeoutMs)
    }

    private fun clearAudioResponseTimeout() {
        mainHandler.removeCallbacks(audioResponseTimeout)
    }

    private val modelSelectionListener = object : android.widget.AdapterView.OnItemSelectedListener {
        override fun onNothingSelected(parent: android.widget.AdapterView<*>?) = Unit
        override fun onItemSelected(parent: android.widget.AdapterView<*>?, view: android.view.View?, position: Int, id: Long) {
            requestModelCatalog()
        }
    }

    private fun spinnerAdapter(items: List<String>) = ArrayAdapter(
        this,
        android.R.layout.simple_spinner_item,
        items
    ).also { it.setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item) }

    private fun currentModelHost() = when (modelHostPicker.selectedItemPosition) {
        1 -> "vps"
        2 -> "homelab"
        else -> "pc"
    }
    private fun currentModelCategory() = when (modelCategoryPicker.selectedItemPosition) {
        1 -> "stt"
        2 -> "tts"
        else -> "llm"
    }

    private fun requestModelCatalog() {
        if (!::modelPicker.isInitialized || !authenticated) return
        val requestId = System.currentTimeMillis().toString()
        pendingCatalogRequest = requestId
        val message = JSONObject()
            .put("type", "models_list")
            .put("request_id", requestId)
            .put("host", currentModelHost())
            .put("category", currentModelCategory())
        if (socket?.send(message.toString()) != true) {
            modelStatus.text = "Não foi possível pedir a lista de modelos."
        } else {
            modelStatus.text = "A consultar modelos carregados e disponíveis…"
        }
        loadModelButton.isEnabled = false
    }

    private fun showModelCatalog(message: JSONObject) {
        if (message.optString("request_id") != pendingCatalogRequest) return
        val array = message.optJSONArray("models") ?: org.json.JSONArray()
        modelChoices = (0 until array.length()).mapNotNull { index ->
            val item = array.optJSONObject(index) ?: return@mapNotNull null
            item.optString("id").takeIf { it.isNotBlank() }?.let { ModelChoice(it, item.optBoolean("loaded")) }
        }
        val selected = message.optString("selected")
        val labels = modelChoices.map { choice ->
            choice.id + if (choice.loaded) "  ·  carregado" else ""
        }
        modelPicker.adapter = spinnerAdapter(labels.ifEmpty { listOf("Sem modelos disponíveis") })
        val selectedIndex = modelChoices.indexOfFirst { it.id == selected }
        if (selectedIndex >= 0) modelPicker.setSelection(selectedIndex)
        val loaded = modelChoices.filter { it.loaded }.joinToString { it.id }.ifBlank { "nenhum" }
        val note = message.optString("message")
        modelStatus.text = buildString {
            append("Carregados neste host: ").append(loaded)
            if (selected.isNotBlank()) append("\nAtivo para a Drisa: ").append(selected)
            if (note.isNotBlank()) append("\n").append(note)
        }
        loadModelButton.isEnabled = authenticated && modelChoices.isNotEmpty()
    }

    private fun loadSelectedModel() {
        if (!authenticated || modelChoices.isEmpty()) return
        val index = modelPicker.selectedItemPosition.coerceIn(0, modelChoices.lastIndex)
        val choice = modelChoices[index]
        val requestId = System.currentTimeMillis().toString()
        pendingCatalogRequest = requestId
        val message = JSONObject()
            .put("type", "models_load")
            .put("request_id", requestId)
            .put("host", currentModelHost())
            .put("category", currentModelCategory())
            .put("model", choice.id)
        loadModelButton.isEnabled = false
        modelStatus.text = "A carregar ${choice.id}…"
        if (socket?.send(message.toString()) != true) {
            loadModelButton.isEnabled = true
            modelStatus.text = "Não foi possível iniciar o carregamento."
        }
    }

    private fun showModelOperation(message: JSONObject) {
        if (message.optString("request_id") != pendingCatalogRequest) return
        modelStatus.text = message.optString("message", "Operação de modelos concluída.")
        if (message.isNull("ok") || message.optBoolean("ok")) {
            if (message.optBoolean("ok")) requestModelCatalog()
        } else {
            loadModelButton.isEnabled = authenticated && modelChoices.isNotEmpty()
        }
    }

    private fun setStatus(message: String) { status.text = message }

    private fun updateButtons() {
        connectButton.text = if (socket == null) "Ligar à Drisa" else "Desligar"
        talkButton.isEnabled = authenticated || recording.get()
        talkButton.text = if (recording.get()) "Parar e enviar voz" else "Gravar mensagem de voz"
        refreshModelsButton.isEnabled = authenticated
        if (!authenticated) loadModelButton.isEnabled = false
    }

    private fun makeWav(pcmData: ByteArray, sampleRate: Int, channels: Int, bits: Int): ByteArray {
        val byteRate = sampleRate * channels * bits / 8
        val out = ByteBuffer.allocate(44 + pcmData.size).order(ByteOrder.LITTLE_ENDIAN)
        out.put("RIFF".toByteArray(Charsets.US_ASCII)); out.putInt(36 + pcmData.size)
        out.put("WAVE".toByteArray(Charsets.US_ASCII)); out.put("fmt ".toByteArray(Charsets.US_ASCII))
        out.putInt(16); out.putShort(1); out.putShort(channels.toShort()); out.putInt(sampleRate)
        out.putInt(byteRate); out.putShort((channels * bits / 8).toShort()); out.putShort(bits.toShort())
        out.put("data".toByteArray(Charsets.US_ASCII)); out.putInt(pcmData.size); out.put(pcmData)
        return out.array()
    }

    private fun matchWrap() = LinearLayout.LayoutParams(-1, -2)
    private fun dp(value: Int) = (value * resources.displayMetrics.density).toInt()

    override fun onDestroy() {
        disconnect()
        replyPlayer?.let { player ->
            try { if (player.isPlaying) player.stop() } catch (_: Exception) { }
            player.release()
        }
        replyPlayer = null
        replyAudioFile?.delete()
        replyAudioFile = null
        client.dispatcher.executorService.shutdown()
        super.onDestroy()
    }
}

/** Stores the gateway token encrypted with an Android Keystore AES key. */
private object SecureDrisaSettings {
    fun save(activity: AppCompatActivity, url: String, device: String, token: String) {
        val keyStore = java.security.KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        val alias = "iku.drisa.gateway.token"
        val key = (keyStore.getKey(alias, null) as? java.security.Key) ?: run {
            val generator = javax.crypto.KeyGenerator.getInstance(android.security.keystore.KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
            val spec = android.security.keystore.KeyGenParameterSpec.Builder(
                alias,
                android.security.keystore.KeyProperties.PURPOSE_ENCRYPT or android.security.keystore.KeyProperties.PURPOSE_DECRYPT
            ).setBlockModes(android.security.keystore.KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(android.security.keystore.KeyProperties.ENCRYPTION_PADDING_NONE)
                .setRandomizedEncryptionRequired(true)
                .build()
            generator.init(spec)
            generator.generateKey()
        }
        val cipher = javax.crypto.Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(javax.crypto.Cipher.ENCRYPT_MODE, key)
        val encrypted = cipher.iv + cipher.doFinal(token.toByteArray(Charsets.UTF_8))
        activity.getSharedPreferences("drisa_voice", AppCompatActivity.MODE_PRIVATE).edit()
            .putString("endpoint", url).putString("device", device)
            .putString("token_encrypted", Base64.encodeToString(encrypted, Base64.NO_WRAP)).apply()
    }

    fun load(activity: AppCompatActivity): String {
        val encoded = activity.getSharedPreferences("drisa_voice", AppCompatActivity.MODE_PRIVATE)
            .getString("token_encrypted", null) ?: return ""
        val packed = Base64.decode(encoded, Base64.NO_WRAP)
        require(packed.size > 12) { "Token guardado inválido" }
        val keyStore = java.security.KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        val key = keyStore.getKey("iku.drisa.gateway.token", null)
            ?: throw IllegalStateException("Chave segura indisponível")
        val cipher = javax.crypto.Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(javax.crypto.Cipher.DECRYPT_MODE, key, javax.crypto.spec.GCMParameterSpec(128, packed, 0, 12))
        return String(cipher.doFinal(packed, 12, packed.size - 12), Charsets.UTF_8)
    }
}
