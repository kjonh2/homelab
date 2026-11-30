package com.iknowu.app

import android.content.Context
import android.net.Uri
import org.json.JSONObject

/** Private service links. The user supplies the VPS MagicDNS HTTPS name once. */
object ServiceCatalog {
    private const val PREFS = "iku_private_services"
    private const val SERVER_URL_KEY = "server_base_url"
    private const val DEFAULT_SERVER_URL = "https://vps-4e5174e4.tail2931da.ts.net"

    fun serverBaseUrl(context: Context): String = context
        .getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        .getString(SERVER_URL_KEY, DEFAULT_SERVER_URL)
        .orEmpty()

    fun saveServerBaseUrl(context: Context, baseUrl: String) {
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            .edit()
            .putString(SERVER_URL_KEY, baseUrl.trim().trimEnd('/'))
            .apply()
    }

    fun serviceUrl(context: Context, port: Int): String {
        val baseUrl = serverBaseUrl(context)
        if (baseUrl.isBlank()) return ""
        val parsed = Uri.parse(baseUrl)
        val host = parsed.host ?: return ""
        val authority = if (port == 443) host else "$host:$port"
        return parsed.buildUpon()
            .scheme("https")
            .encodedAuthority(authority)
            .path("")
            .clearQuery()
            .fragment(null)
            .build()
            .toString()
            .trimEnd('/')
    }

    fun servicos(context: Context): List<ServiceItem> {
        val configured = serverBaseUrl(context).isNotBlank()
        val pendingLabel = if (configured) "Ligação por verificar" else "Configurar acesso"
        val catalog = context.assets.open("services.json").bufferedReader().use { reader ->
            JSONObject(reader.readText()).getJSONArray("services")
        }
        return (0 until catalog.length()).map { index -> catalog.getJSONObject(index) }
            .filter { it.optBoolean("androidVisible", false) }
            .map { service ->
                val id = service.getString("id")
                ServiceItem(
                    id = id,
                    nome = service.getString("name"),
                    url = serviceUrl(context, service.getInt("port")),
                    descricao = service.getString("description"),
                    estado = pendingLabel,
                    estadoOk = false,
                    icon = service.getString("icon")
                )
            }
    }
}
