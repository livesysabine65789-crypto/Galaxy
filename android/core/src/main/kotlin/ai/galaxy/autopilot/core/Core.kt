package ai.galaxy.autopilot.core

/** Pure Kotlin rules shared by the UI. The server remains the authority on every one of them. */

enum class CampaignState { DRAFT, APPROVED, RUNNING, PAUSED, STOPPED, COMPLETED, UNKNOWN;
    companion object {
        fun parse(s: String?) = entries.firstOrNull { it.name == s } ?: UNKNOWN
    }
}

enum class Control(val path: String, val label: String) {
    START("start", "Start Autopilot"), PAUSE("pause", "Pause"), RESUME("resume", "Resume"), STOP("stop", "Stop")
}

fun controlsFor(state: CampaignState): List<Control> = when (state) {
    CampaignState.DRAFT -> listOf(Control.STOP)
    CampaignState.APPROVED -> listOf(Control.START, Control.STOP)
    CampaignState.RUNNING -> listOf(Control.PAUSE, Control.STOP)
    CampaignState.PAUSED -> listOf(Control.RESUME, Control.STOP)
    else -> emptyList()
}

fun isStale(asOfMillis: Long, nowMillis: Long, limitMillis: Long = 30_000) = nowMillis - asOfMillis > limitMillis

fun ageLabel(asOfMillis: Long, nowMillis: Long): String {
    val s = ((nowMillis - asOfMillis) / 1000).coerceAtLeast(0)
    return when {
        s < 60 -> "${s}s ago"
        s < 3600 -> "${s / 60}m ago"
        else -> "${s / 3600}h ago"
    }
}

/** HTTPS only; plain HTTP is accepted for loopback/emulator hosts in debug builds. */
fun serverUrlError(url: String, debug: Boolean): String? {
    val m = Regex("^(https?)://([A-Za-z0-9.\\-]+)(:\\d{1,5})?/?$").matchEntire(url.trim())
        ?: return "Enter a server address such as https://autopilot.yourcompany.com"
    val (scheme, host) = m.destructured
    if (scheme == "https") return null
    return if (debug && host in setOf("10.0.2.2", "localhost", "127.0.0.1")) null else "The server must use HTTPS"
}

fun progress(contacted: Int, target: Int): Float =
    if (target <= 0) 0f else (contacted.toFloat() / target).coerceIn(0f, 1f)

fun progressDescription(contacted: Int, target: Int) =
    "$contacted of $target leads contacted, ${(progress(contacted, target) * 100).toInt()} percent"

fun splitList(text: String): List<String> = text.split(',').map { it.trim() }.filter { it.isNotEmpty() }

data class StepForm(val subject: String = "", val body: String = "", val delayDays: String = "0")

data class CampaignForm(
    val name: String = "",
    val objective: String = "",
    val audience: String = "",
    val target: String = "50",
    val useCsv: Boolean = true,
    val useDemo: Boolean = false,
    val industries: String = "",
    val regions: String = "",
    val senderName: String = "",
    val senderEmail: String = "",
    val postalAddress: String = "",
    val tone: String = "friendly",
    val useLlm: Boolean = false,
    val reviewEach: Boolean = false,
    val timezone: String = "UTC",
    val startHour: String = "9",
    val endHour: String = "17",
    val weekdays: Set<Int> = setOf(0, 1, 2, 3, 4),
    val dailyCap: String = "25",
    val domainCap: String = "3",
    val discoveryMinutes: String = "60",
    val steps: List<StepForm> = listOf(
        StepForm("Quick question for {company}", "Hi {first_name},\n\n{opening_line}\n\nWould a short call be useful?\n\n{sender_name}")
    ),
) {
    val sources get() = listOfNotNull("csv".takeIf { useCsv }, "demo".takeIf { useDemo })
    val approvalPolicy get() = if (reviewEach || useLlm) "review_each" else "approved_template"

    fun errors(): List<String> = buildList {
        if (name.isBlank()) add("Give the campaign a name")
        if (objective.trim().length < 3) add("Describe the objective")
        if (audience.trim().length < 3) add("Describe the audience")
        if (target.toIntOrNull() !in 1..10000) add("Target must be 1 to 10000")
        if (sources.isEmpty()) add("Choose at least one data source")
        if (senderName.isBlank()) add("Enter the sender name")
        if (!Regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$").matches(senderEmail.trim())) add("Enter a valid sender email")
        if (postalAddress.trim().length < 10) add("Enter the sender's postal address")
        val from = startHour.toIntOrNull()
        val to = endHour.toIntOrNull()
        if (from == null || to == null || from !in 0..23 || to !in 1..24 || to <= from) add("Check the sending hours")
        if (weekdays.isEmpty()) add("Choose at least one sending day")
        if (dailyCap.toIntOrNull() !in 1..2000) add("Daily cap must be 1 to 2000")
        if (domainCap.toIntOrNull() !in 1..100) add("Per-domain cap must be 1 to 100")
        if (discoveryMinutes.toIntOrNull() !in 1..10080) add("Discovery interval must be 1 to 10080 minutes")
        if (steps.size !in 1..5) add("Use 1 to 5 emails")
        steps.forEachIndexed { i, s ->
            if (s.subject.trim().length < 3) add("Email ${i + 1}: add a subject")
            if (s.body.trim().length < 20) add("Email ${i + 1}: the message is too short")
            val delay = s.delayDays.toDoubleOrNull()
            if (i > 0 && (delay == null || delay <= 0 || delay > 60)) add("Email ${i + 1}: set a delay of up to 60 days")
        }
    }

    /** Only call when errors() is empty. Keys match the server's CampaignConfig. */
    fun toPayload(): Map<String, Any> = mapOf(
        "name" to name.trim(), "objective" to objective.trim(), "audience" to audience.trim(),
        "target_count" to target.toInt(), "sources" to sources,
        "industries" to splitList(industries), "regions" to splitList(regions),
        "sender_name" to senderName.trim(), "sender_email" to senderEmail.trim(),
        "postal_address" to postalAddress.trim(), "tone" to tone,
        "personalizer" to if (useLlm) "llm" else "template", "approval_policy" to approvalPolicy,
        "timezone" to timezone.trim(), "window_start_hour" to startHour.toInt(), "window_end_hour" to endHour.toInt(),
        "weekdays" to weekdays.sorted(), "daily_cap" to dailyCap.toInt(), "per_domain_daily_cap" to domainCap.toInt(),
        "discovery_interval_minutes" to discoveryMinutes.toInt(),
        "steps" to steps.mapIndexed { i, s ->
            mapOf("subject" to s.subject, "body" to s.body, "delay_days" to if (i == 0) 0.0 else s.delayDays.toDouble())
        },
    )
}
