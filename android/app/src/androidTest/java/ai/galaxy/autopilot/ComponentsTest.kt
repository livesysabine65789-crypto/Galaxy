package ai.galaxy.autopilot

import androidx.compose.runtime.*
import androidx.compose.ui.test.assertIsOff
import androidx.compose.ui.test.assertIsOn
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test

class ComponentsTest {
    @get:Rule val rule = createComposeRule()

    @Test fun toggleIsOneAccessibleControl() {
        rule.setContent {
            var on by remember { mutableStateOf(false) }
            Toggle("Send on Monday", on) { on = it }
        }
        rule.onNodeWithText("Send on Monday").assertIsOff().performClick().assertIsOn()
    }

    @Test fun destructiveActionNeedsConfirmation() {
        var ran = false
        rule.setContent { ConfirmButton("Stop", "Really?") { ran = true } }
        rule.onNodeWithText("Stop").performClick()
        assertFalse(ran)
        rule.onNodeWithText("Confirm").performClick()
        assertTrue(ran)
    }
}
