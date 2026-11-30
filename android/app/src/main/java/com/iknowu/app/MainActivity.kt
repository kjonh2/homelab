package com.iknowu.app

import android.content.Intent
import android.os.Build
import android.os.Bundle
import android.view.Menu
import androidx.appcompat.app.AppCompatActivity
import androidx.fragment.app.Fragment
import com.google.android.material.bottomnavigation.BottomNavigationView
import com.google.firebase.auth.FirebaseAuth
import com.iknowu.app.databinding.ActivityMainBinding
import com.iknowu.app.homestatus.HomeStatusFragment
import org.json.JSONObject

class MainActivity : AppCompatActivity() {

    private lateinit var binding: ActivityMainBinding
    private lateinit var auth: FirebaseAuth
    private val navigationDestinations = mutableMapOf<Int, String>()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        // Check if user is logged in
        auth = FirebaseAuth.getInstance()
        if (auth.currentUser == null) {
            startActivity(Intent(this, LoginActivity::class.java))
            finish()
            return
        }

        binding = ActivityMainBinding.inflate(layoutInflater)
        setContentView(binding.root)
        populateBottomNavigation()

        // Display user info in the header
        val user = auth.currentUser
        binding.sampleText.text =
            "Bem-vindo, ${user?.displayName ?: user?.email ?: "Utilizador"}!"

        binding.bottomNav.setOnItemSelectedListener { item ->
            when (navigationDestinations[item.itemId]) {
                "home_status" -> switchTo(HomeStatusFragment())
                "printer" -> switchTo(PrinterControlFragment())
                "services" -> switchTo(ServicesShortcutFragment())
                "files" -> switchTo(FilesCategoryFragment())
                "profile" -> switchTo(ProfileFragment())
                else -> false
            }
        }

        if (savedInstanceState == null) {
            binding.bottomNav.selectedItemId = R.id.nav_inicio
        }
    }

    private fun populateBottomNavigation() {
        val catalog = assets.open("navigation.json").bufferedReader().use { reader ->
            JSONObject(reader.readText())
        }
        val items = catalog.getJSONObject("items")
        val order = catalog.getJSONArray("androidOrder")
        val menu = binding.bottomNav.menu
        menu.clear()
        navigationDestinations.clear()

        for (position in 0 until order.length()) {
            val key = order.getString(position)
            val item = items.getJSONObject(key)
            val android = item.getJSONObject("android")
            val menuId = when (android.getString("menuId")) {
                "nav_inicio" -> R.id.nav_inicio
                "nav_impressora" -> R.id.nav_impressora
                "nav_servicos" -> R.id.nav_servicos
                "nav_ficheiros" -> R.id.nav_ficheiros
                "nav_perfil" -> R.id.nav_perfil
                else -> throw IllegalStateException("Unknown Android navigation id for $key")
            }
            val iconId = resources.getIdentifier(
                android.getString("iconResource"), "drawable", packageName
            )
            check(iconId != 0) { "Missing Android navigation icon for $key" }
            menu.add(Menu.NONE, menuId, position, item.getString("label")).setIcon(iconId)
            navigationDestinations[menuId] = android.getString("destination")
        }
    }

    private fun switchTo(fragment: Fragment): Boolean {
        supportFragmentManager.beginTransaction()
            .replace(R.id.nav_container, fragment)
            .commit()
        return true
    }

    /**
     * Returns a greeting string. Uses the native library on API 21+,
     * and a pure Kotlin fallback on older devices.
     */
    private fun stringFromJNI(): String {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.LOLLIPOP) {
            try {
                nativeStringFromJNI()
            } catch (e: UnsatisfiedLinkError) {
                getString(R.string.app_name)
            }
        } else {
            getString(R.string.app_name)
        }
    }

    private external fun nativeStringFromJNI(): String

    companion object {
        init {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.LOLLIPOP) {
                try {
                    System.loadLibrary("iknowu")
                } catch (e: UnsatisfiedLinkError) {
                    // Native library not available on this device
                }
            }
        }
    }
}
