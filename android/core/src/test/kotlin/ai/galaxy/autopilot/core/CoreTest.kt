package ai.galaxy.autopilot.core

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class CoreTest {
    private val valid = CampaignForm(
        name = "n", objective = "intro", audience = "ops", senderName = "S", senderEmail = "s@acme.com",
        postalAddress = "1 Example Street, Town",
    )

    @Test fun controlsFollowState() {
        assertEquals(listOf(Control.STOP), controlsFor(CampaignState.DRAFT))
        assertEquals(listOf(Control.PAUSE, Control.STOP), controlsFor(CampaignState.RUNNING))
        assertTrue(controlsFor(CampaignState.STOPPED).isEmpty())
        assertEquals(CampaignState.UNKNOWN, CampaignState.parse("new-state"))
    }

    @Test fun serverUrlsRequireTls() {
        assertNull(serverUrlError("https://a.example.com", false))
        assertNull(serverUrlError("http://10.0.2.2:8080", true))
        assertNotNull(serverUrlError("http://10.0.2.2:8080", false))
        assertNotNull(serverUrlError("http://a.example.com", true))
        assertNotNull(serverUrlError("https://user@evil.com", false))
    }

    @Test fun staleness() {
        assertTrue(isStale(0, 31_000))
        assertEquals("2m ago", ageLabel(0, 125_000))
    }

    @Test fun progressIsBounded() {
        assertEquals(1f, progress(9, 3))
        assertEquals(0f, progress(1, 0))
    }

    @Test fun formValidationAndPayload() {
        assertTrue(valid.errors().toString(), valid.errors().isEmpty())
        assertEquals("approved_template", valid.toPayload()["approval_policy"])
        assertEquals("review_each", valid.copy(useLlm = true).toPayload()["approval_policy"])
        assertTrue(valid.copy(steps = valid.steps + StepForm("Again", "A follow up message body here", "0")).errors().isNotEmpty())
        assertTrue(CampaignForm().errors().isNotEmpty())
    }
}
