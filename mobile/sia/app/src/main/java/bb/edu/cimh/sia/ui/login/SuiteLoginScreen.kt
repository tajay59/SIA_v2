package bb.edu.cimh.sia.ui.login

import android.app.Activity
import android.content.ActivityNotFoundException
import android.content.Intent
import android.os.Bundle
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawingPadding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import androidx.core.net.toUri
import bb.edu.cimh.sia.data.SuiteSession
import kotlinx.coroutines.launch

/** M-01 in suite mode: one button; the person signs in with their CIMH account in the browser. */
@Composable
fun SuiteLoginScreen(session: SuiteSession, message: String?, openPage: (String) -> Boolean) {
    val scope = rememberCoroutineScope()
    var busy by remember { mutableStateOf(false) }
    var noBrowser by remember { mutableStateOf(false) }
    val shown = if (noBrowser) "No web browser was found on this phone. Install or enable one to sign in." else message
    Surface(Modifier.fillMaxSize(), color = MaterialTheme.colorScheme.background) {
        Column(
            Modifier.fillMaxSize().safeDrawingPadding().verticalScroll(rememberScrollState()).padding(24.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.Center,
        ) {
            Column(Modifier.widthIn(max = 420.dp).fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(16.dp)) {
                Text("SIA Mobile", style = MaterialTheme.typography.headlineMedium)
                Text(
                    "Sign in with your CIMH account. Your browser opens, and brings you back here.",
                    style = MaterialTheme.typography.bodyMedium,
                )
                if (shown != null) {
                    Text(
                        shown,
                        color = MaterialTheme.colorScheme.error,
                        style = MaterialTheme.typography.bodyMedium,
                        modifier = Modifier.semantics { contentDescription = "Error: $shown" },
                    )
                }
                Button(
                    onClick = {
                        busy = true
                        scope.launch {
                            try {
                                noBrowser = session.begin()?.let { !openPage(it) } ?: false
                            } finally {
                                busy = false
                            }
                        }
                    },
                    enabled = !busy,
                    modifier = Modifier.fillMaxWidth().heightIn(min = 48.dp),
                ) {
                    if (busy) {
                        CircularProgressIndicator(
                            Modifier.size(20.dp).semantics { contentDescription = "Signing in" },
                            strokeWidth = 2.dp,
                        )
                    } else {
                        Text("Sign in")
                    }
                }
            }
        }
    }
}

/**
 * Opens [url] in the system browser, as a Custom Tab where the browser has them: the (null) session extra is what
 * asks for one, and a browser without them ignores it. Never a WebView: the app must not see the password.
 * False when the phone has no browser.
 */
fun Activity.openInBrowser(url: String): Boolean {
    val extras = Bundle().apply { putBinder("android.support.customtabs.extra.SESSION", null) }
    val intent = Intent(Intent.ACTION_VIEW, url.toUri()).addCategory(Intent.CATEGORY_BROWSABLE).putExtras(extras)
    return try {
        startActivity(intent)
        true
    } catch (_: ActivityNotFoundException) {
        false
    }
}
