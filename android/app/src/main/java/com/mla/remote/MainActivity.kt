package com.mla.remote

import android.app.Activity
import android.app.AlertDialog
import android.content.Context
import android.content.SharedPreferences
import android.os.Bundle
import android.util.Patterns
import android.view.View
import android.view.WindowManager
import android.webkit.WebView
import android.webkit.WebViewClient
import android.webkit.WebChromeClient
import android.widget.Button
import android.widget.EditText
import android.widget.Toast

class MainActivity : Activity() {

    companion object {
        private const val PREFS_NAME = "mla"
        private const val PREF_URL = "url"
        private const val EXTRA_UA_SUFFIX = " MLARemoteApp"
    }

    private var webView: WebView? = null
    private var isWebViewShown = false
    private lateinit var prefs: SharedPreferences

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

        // Keep the screen on for the whole lifetime of this activity.
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)

        applyImmersiveMode()

        val savedUrl = prefs.getString(PREF_URL, null)
        if (savedUrl.isNullOrBlank()) {
            showUrlEntry(null)
        } else {
            showWebView(savedUrl)
        }
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus) {
            applyImmersiveMode()
        }
    }

    private fun applyImmersiveMode() {
        @Suppress("DEPRECATION")
        window.decorView.systemUiVisibility = (
            View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                or View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                or View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                or View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                or View.SYSTEM_UI_FLAG_FULLSCREEN
                or View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
            )
    }

    // ---------------------------------------------------------------------
    // URL entry screen
    // ---------------------------------------------------------------------

    private fun showUrlEntry(prefillUrl: String?) {
        webView?.let {
            (it.parent as? android.view.ViewGroup)?.removeView(it)
            it.destroy()
        }
        webView = null
        isWebViewShown = false
        setContentView(R.layout.activity_url)

        val urlEditText = findViewById<EditText>(R.id.urlEditText)
        val connectButton = findViewById<Button>(R.id.connectButton)

        urlEditText.setText(prefillUrl ?: "http://")
        urlEditText.setSelection(urlEditText.text.length)

        connectButton.setOnClickListener {
            val normalized = normalizeUrl(urlEditText.text.toString())
            if (normalized == null) {
                Toast.makeText(this, "Enter a valid server address", Toast.LENGTH_SHORT).show()
            } else {
                prefs.edit().putString(PREF_URL, normalized).apply()
                showWebView(normalized)
            }
        }
    }

    private fun normalizeUrl(raw: String): String? {
        var candidate = raw.trim()
        if (candidate.isEmpty()) return null

        if (!candidate.startsWith("http://") && !candidate.startsWith("https://")) {
            candidate = "http://$candidate"
        }

        return if (Patterns.WEB_URL.matcher(candidate).matches()) {
            candidate
        } else {
            null
        }
    }

    // ---------------------------------------------------------------------
    // WebView screen
    // ---------------------------------------------------------------------

    private fun showWebView(url: String) {
        val wv = WebView(this)
        webView = wv

        wv.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            mediaPlaybackRequiresUserGesture = false
            setSupportZoom(false)
            builtInZoomControls = false
            displayZoomControls = false
            useWideViewPort = true
            loadWithOverviewMode = false
            cacheMode = android.webkit.WebSettings.LOAD_DEFAULT
            userAgentString = "$userAgentString$EXTRA_UA_SUFFIX"
        }

        wv.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView?, url: String?): Boolean {
                if (url == null) return false
                return if (url.startsWith("http://") || url.startsWith("https://")) {
                    // Keep http(s) navigation inside this WebView.
                    false
                } else {
                    // Let the system handle non-http(s) schemes (mailto:, tel:, intent:, etc.)
                    true
                }
            }
        }

        wv.webChromeClient = WebChromeClient()

        isWebViewShown = true
        setContentView(wv)
        wv.loadUrl(url)
    }

    // ---------------------------------------------------------------------
    // Back button handling
    // ---------------------------------------------------------------------

    @Suppress("DEPRECATION")
    override fun onBackPressed() {
        if (isWebViewShown && webView?.canGoBack() == true) {
            webView!!.goBack()
        } else if (isWebViewShown) {
            showExitDialog()
        } else {
            super.onBackPressed()
        }
    }

    private fun showExitDialog() {
        val currentUrl = webView?.url ?: prefs.getString(PREF_URL, "") ?: ""

        AlertDialog.Builder(this)
            .setTitle("Laptop Remote")
            .setItems(arrayOf("Reload", "Change server", "Exit")) { dialog, which ->
                when (which) {
                    0 -> webView?.reload()
                    1 -> {
                        prefs.edit().remove(PREF_URL).apply()
                        showUrlEntry(currentUrl)
                    }
                    2 -> finish()
                }
                dialog.dismiss()
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    // ---------------------------------------------------------------------
    // Lifecycle forwarding
    // ---------------------------------------------------------------------

    override fun onPause() {
        webView?.onPause()
        super.onPause()
    }

    override fun onResume() {
        super.onResume()
        webView?.onResume()
        applyImmersiveMode()
    }

    override fun onDestroy() {
        webView?.let {
            (it.parent as? android.view.ViewGroup)?.removeView(it)
            it.destroy()
        }
        webView = null
        super.onDestroy()
    }
}
