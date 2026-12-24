package ai.galaxy.autopilot

import ai.galaxy.autopilot.core.CampaignForm
import ai.galaxy.autopilot.core.StepForm
import androidx.compose.foundation.layout.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import org.json.JSONObject

@Composable
fun LoginScreen(model: AppViewModel, state: UiState) {
    var server by remember { mutableStateOf(model.store.server.ifEmpty { if (BuildConfig.DEBUG) "http://10.0.2.2:8080" else "" }) }
    var email by remember { mutableStateOf("") }
    var password by remember { mutableStateOf("") }
    val ready = !state.busy && email.isNotBlank() && password.length >= 12
    Page("Galaxy Autopilot AI") {
        Field("Server address", server, { server = it }, keyboard = KeyboardType.Uri)
        Field("Email", email, { email = it }, keyboard = KeyboardType.Email)
        Field("Password (12+ characters)", password, { password = it }, keyboard = KeyboardType.Password, secret = true)
        Button({ model.signIn(server, email, password, false) }, enabled = ready) { Text("Sign in") }
        TextButton({ model.signIn(server, email, password, true) }, enabled = ready) { Text("Create the first account") }
    }
}

@Composable
fun CampaignsScreen(model: AppViewModel, state: UiState) {
    Page("Campaigns") {
        Button(onClick = model::newCampaign) { Text("New campaign") }
        Resource(model, state, "/v1/campaigns", pollMillis = 15_000) { json ->
            val items = json.optJSONArray("items").objects()
            if (items.isEmpty()) Text("No campaigns yet. Create one, review it, then start Autopilot.")
            items.forEach { c ->
                Card(onClick = { model.open(Screen.Dashboard(c.text("id"))) }, modifier = androidx.compose.ui.Modifier.fillMaxWidth()) {
                    Column(androidx.compose.ui.Modifier.padding(16.dp)) {
                        Text(c.text("name"), style = MaterialTheme.typography.titleMedium)
                        Text(c.text("state"))
                    }
                }
            }
        }
    }
}

@Composable
fun EditorScreen(model: AppViewModel, id: String?) {
    var form by remember { mutableStateOf(model.form) }
    fun set(next: CampaignForm) { form = next; model.form = next }
    val errors = form.errors()

    Page(if (id == null) "New campaign" else "Edit campaign") {
        if (id != null) Text("Saving removes the approval. You will need to review and approve again.")
        Field("Campaign name", form.name, { set(form.copy(name = it)) })
        Field("Objective", form.objective, { set(form.copy(objective = it)) }, lines = 2)
        Field("Audience", form.audience, { set(form.copy(audience = it)) }, lines = 2)
        Field("Target (leads contacted)", form.target, { set(form.copy(target = it)) }, keyboard = KeyboardType.Number)

        Text("Permitted data sources", style = MaterialTheme.typography.titleMedium)
        Toggle("CSV I am authorised to use", form.useCsv) { set(form.copy(useCsv = it)) }
        Toggle("Demo data (test mode only)", form.useDemo) { set(form.copy(useDemo = it)) }
        Field("Industries, comma separated (optional)", form.industries, { set(form.copy(industries = it)) })
        Field("Regions, comma separated (optional)", form.regions, { set(form.copy(regions = it)) })

        Text("Sender", style = MaterialTheme.typography.titleMedium)
        Field("Sender name", form.senderName, { set(form.copy(senderName = it)) })
        Field("Sender email", form.senderEmail, { set(form.copy(senderEmail = it)) }, keyboard = KeyboardType.Email)
        Field("Postal address (shown in every email)", form.postalAddress, { set(form.copy(postalAddress = it)) }, lines = 2)

        Text("Tone and approval", style = MaterialTheme.typography.titleMedium)
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            listOf("friendly", "formal", "direct").forEach { tone ->
                FilterChip(form.tone == tone, { set(form.copy(tone = tone)) }, label = { Text(tone) })
            }
        }
        Toggle("AI-written opening line (forces review of each email)", form.useLlm) { set(form.copy(useLlm = it)) }
        Toggle("Review every email before it is sent", form.reviewEach || form.useLlm) { set(form.copy(reviewEach = it)) }

        Text("Email sequence", style = MaterialTheme.typography.titleMedium)
        Text("Placeholders: {first_name} {company} {opening_line} {sender_name}")
        form.steps.forEachIndexed { i, step ->
            fun update(s: StepForm) = set(form.copy(steps = form.steps.toMutableList().also { it[i] = s }))
            Panel {
                Text("Email ${i + 1}")
                if (i > 0) Field("Days after the previous email", step.delayDays, { update(step.copy(delayDays = it)) }, keyboard = KeyboardType.Decimal)
                Field("Subject", step.subject, { update(step.copy(subject = it)) })
                Field("Message", step.body, { update(step.copy(body = it)) }, lines = 5)
                if (i > 0) TextButton({ set(form.copy(steps = form.steps.filterIndexed { n, _ -> n != i })) }) { Text("Remove email ${i + 1}") }
            }
        }
        if (form.steps.size < 5) OutlinedButton({ set(form.copy(steps = form.steps + StepForm(delayDays = "3"))) }) { Text("Add follow-up") }

        Text("Timing and safety limits", style = MaterialTheme.typography.titleMedium)
        Field("Time zone (for example Asia/Kolkata)", form.timezone, { set(form.copy(timezone = it)) })
        Field("Send from hour (0-23)", form.startHour, { set(form.copy(startHour = it)) }, keyboard = KeyboardType.Number)
        Field("Send until hour (1-24)", form.endHour, { set(form.copy(endHour = it)) }, keyboard = KeyboardType.Number)
        listOf("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday").forEachIndexed { d, name ->
            Toggle("Send on $name", d in form.weekdays) { set(form.copy(weekdays = if (it) form.weekdays + d else form.weekdays - d)) }
        }
        Field("Daily send cap", form.dailyCap, { set(form.copy(dailyCap = it)) }, keyboard = KeyboardType.Number)
        Field("Daily cap per recipient domain", form.domainCap, { set(form.copy(domainCap = it)) }, keyboard = KeyboardType.Number)
        Field("Minutes between discovery runs", form.discoveryMinutes, { set(form.copy(discoveryMinutes = it)) }, keyboard = KeyboardType.Number)

        errors.take(5).forEach { Text(it, color = MaterialTheme.colorScheme.error) }
        Button({ model.saveCampaign(id) }, enabled = errors.isEmpty()) { Text("Save and review") }
    }
}

@Composable
fun ReviewScreen(model: AppViewModel, state: UiState, id: String) {
    var agreed by remember { mutableStateOf(false) }
    Page("Review before launch") {
        Resource(model, state, "/v1/campaigns/$id") { campaign ->
            val c = campaign.getJSONObject("config")
            Panel {
                Text(c.text("name"), style = MaterialTheme.typography.titleMedium)
                listOf(
                    "Objective" to "objective", "Audience" to "audience", "Target" to "target_count",
                    "Sources" to "sources", "Industries" to "industries", "Regions" to "regions",
                    "Sender" to "sender_email", "Time zone" to "timezone", "From hour" to "window_start_hour",
                    "Until hour" to "window_end_hour", "Send days (0 = Monday)" to "weekdays",
                    "Daily cap" to "daily_cap", "Per-domain cap" to "per_domain_daily_cap",
                ).forEach { (label, key) -> Text("$label: ${c.text(key)}") }
            }
        }
        Resource(model, state, "/v1/campaigns/$id/preview") { p ->
            p.optJSONArray("warnings")?.let { w -> repeat(w.length()) { Text(w.getString(it), color = MaterialTheme.colorScheme.error) } }
            Panel {
                Text("Approval policy", style = MaterialTheme.typography.titleMedium)
                Text(p.text("policy"))
                Text(p.text("target_definition"))
            }
            p.getJSONArray("messages").objects().forEach { m ->
                Panel {
                    Text("Email ${m.text("step")}, after ${m.text("delay_days")} days")
                    Text(m.text("subject"), style = MaterialTheme.typography.titleSmall)
                    Text(m.text("body"))
                }
            }
            Toggle("I have reviewed this and I am allowed to email these people", agreed) { agreed = it }
            Button({ model.approve(id, p.text("hash")) }, enabled = agreed && !state.busy && !state.offline) { Text("Approve campaign") }
        }
    }
}

@Composable
fun ImportScreen(model: AppViewModel, id: String) {
    var csv by remember { mutableStateOf("email,first_name,last_name,company,domain,industry,region,company_focus,source_url\n") }
    var note by remember { mutableStateOf("") }
    var authorized by remember { mutableStateOf(false) }
    Page("Import leads") {
        Text("Paste CSV text with a header row. Only import data you have the right to use.")
        Field("CSV", csv, { csv = it }, lines = 8)
        Field("Where this data came from", note, { note = it })
        Toggle("I am authorised to use this data for outreach", authorized) { authorized = it }
        Button(
            { model.act("/v1/campaigns/$id/import", JSONObject().put("csv", csv).put("source_note", note).put("authorized", true)) { model.back() } },
            enabled = authorized && note.trim().length >= 5,
        ) { Text("Import") }
    }
}

@Composable
fun SuppressionScreen(model: AppViewModel, state: UiState) {
    var value by remember { mutableStateOf("") }
    Page("Opt-outs and suppression") {
        Text("Nobody on this list is emailed by any campaign.")
        Field("Email address or domain", value, { value = it })
        Button(
            { model.act("/v1/suppressions", JSONObject().put("value", value.trim()), listOf("/v1/suppressions")) { value = "" } },
            enabled = value.isNotBlank(),
        ) { Text("Suppress") }
        Resource(model, state, "/v1/suppressions") { json ->
            val items = json.optJSONArray("items").objects()
            if (items.isEmpty()) Text("The list is empty.")
            items.forEach { Panel { Text(if (it.text("kind") == "hash") "Deleted contact" else it.text("value")); Text(it.text("reason")) } }
        }
    }
}

@Composable
fun IntegrationsScreen(model: AppViewModel, state: UiState) {
    Page("Integrations") {
        Text("Providers are set up on the server with environment variables. API keys are never stored on this device.")
        Resource(model, state, "/v1/integrations") { json ->
            Text("Server mode: ${json.text("mode")}")
            json.optJSONArray("items").objects().forEach {
                Panel {
                    Text(it.text("name"), style = MaterialTheme.typography.titleSmall)
                    Text("${it.text("status")}. ${it.text("note")}")
                }
            }
            Text(json.text("note"))
        }
    }
}

@Composable
fun SettingsScreen(model: AppViewModel) {
    Page("Settings") {
        Text("Server: ${model.store.server}")
        Text("Campaigns run on the server and continue after you sign out. Pause or stop them from their dashboard.")
        Button(onClick = model::signOut) { Text("Sign out") }
    }
}
