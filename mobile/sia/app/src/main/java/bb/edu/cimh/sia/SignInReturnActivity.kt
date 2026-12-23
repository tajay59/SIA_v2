package bb.edu.cimh.sia

import android.app.Activity
import android.content.Intent
import android.os.Bundle

/**
 * Where the browser comes back to after a sign-in (the App Link in the manifest; enabled in suite builds only).
 * It shows nothing: it hands the address to the session and brings the app back in front of the browser.
 */
class SignInReturnActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // After a restart of this activity the address has been handed over already.
        if (savedInstanceState == null) (application as SiaApplication).container.completeSignIn(intent.dataString)
        startActivity(
            Intent(this, MainActivity::class.java)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP),
        )
        finish()
    }
}
