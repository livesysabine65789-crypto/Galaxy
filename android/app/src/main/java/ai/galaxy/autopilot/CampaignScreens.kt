package ai.galaxy.autopilot

import ai.galaxy.autopilot.core.*
import androidx.compose.foundation.layout.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import java.text.DateFormat
import java.util.Date

private fun time(seconds: Double) =
    DateFormat.getDateTimeInstance(DateFormat.MEDIUM, DateFormat.SHORT).format(Date((seconds * 1000).toLong()))

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun DashboardScreen(model: AppViewModel, state: UiState, id: String) {
    val base = "/v1/campaigns/$id"
    val paths = listOf(base, "$base/stats")
    Page("Campaign") {
        Resource(model, state, base, pollMillis = 10_000) { campaign ->
            val status = CampaignState.parse(campaign.text("state"))
            Text(campaign.text("name"), style = MaterialTheme.typography.titleLarge)
            Text("Status: ${status.name}")
            if (status == CampaignState.DRAFT) {
                Button({ model.open(Screen.Review(id)) }) { Text("Review and approve") }
            }
            FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                controlsFor(status).forEach { control ->
                    val run = { model.act("$base/control/${control.path}", refresh = paths) }
                    when (control) {
                        Control.STOP -> ConfirmButton(control.label, "Stopping is permanent. A message already handed to the mail provider cannot be recalled.") { run() }
                        else -> Button(onClick = { run() }) { Text(control.label) }
                    }
                }
                if (status in setOf(CampaignState.DRAFT, CampaignState.APPROVED, CampaignState.PAUSED)) {
                    OutlinedButton({ model.editCampaign(id, campaign.getJSONObject("config")) }) { Text("Edit") }
                }
            }
        }
        Resource(model, state, "$base/stats", pollMillis = 5_000) { s ->
            val counts = s.getJSONObject("counts")
            val contacted = counts.optInt("contacted")
            val target = s.optInt("target")
            val description = progressDescription(contacted, target)
            Panel {
                Text("$contacted of $target contacted", style = MaterialTheme.typography.titleMedium)
                LinearProgressIndicator(
                    progress = { progress(contacted, target) },
                    modifier = Modifier.fillMaxWidth().semantics { contentDescription = description },
                )
                Text("Target counts leads whose first email was accepted and has not hard-bounced.")
            }
            if (!s.optBoolean("worker_online")) {
                Text("No worker has reported in the last 30 seconds. Nothing is being processed.", color = MaterialTheme.colorScheme.error)
            }
            Panel {
                listOf(
                    "discovered", "qualified", "verified", "awaiting_review", "ready", "contacted",
                    "sent_messages", "replied", "bounced", "suppressed", "excluded", "needs_review_sends",
                ).forEach { Text("${it.replace('_', ' ').replaceFirstChar(Char::uppercase)}: ${counts.optInt(it)}") }
            }
            val queues = s.getJSONObject("queues")
            Panel {
                Text("Queues", style = MaterialTheme.typography.titleMedium)
                if (queues.length() == 0) Text("All queues are empty.")
                queues.keys().asSequence().toList().forEach { name ->
                    val q = queues.getJSONObject(name)
                    Text("$name: ${q.optInt("queued")} waiting, ${q.optInt("leased")} running, ${q.optInt("dead")} failed")
                }
            }
            val errors = s.optJSONArray("errors").objects()
            if (errors.isNotEmpty()) Panel {
                Text("Needs attention", style = MaterialTheme.typography.titleMedium)
                errors.forEach { Text("${it.text("queue")}: ${it.text("error")} (${it.text("status")})") }
                if (errors.any { it.text("status") == "dead" }) {
                    OutlinedButton({ model.act("$base/retry-dead", refresh = paths) }) { Text("Retry failed jobs") }
                }
            }
        }
        FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            OutlinedButton({ model.open(Screen.Leads(id)) }) { Text("Leads") }
            OutlinedButton({ model.open(Screen.Drafts(id)) }) { Text("Messages to review") }
            OutlinedButton({ model.open(Screen.Activity(id)) }) { Text("Activity") }
            OutlinedButton({ model.open(Screen.Import(id)) }) { Text("Import CSV") }
        }
    }
}

@Composable
fun DraftsScreen(model: AppViewModel, state: UiState, id: String) {
    val path = "/v1/campaigns/$id/drafts"
    Page("Messages to review") {
        Resource(model, state, path) { json ->
            val items = json.optJSONArray("items").objects()
            if (items.isEmpty()) Text("Nothing is waiting for review.")
            items.forEach { d ->
                Panel {
                    Text("To ${d.text("email")}, email ${d.optInt("step") + 1}, written by ${d.text("generator")}")
                    Text(d.text("subject"), style = MaterialTheme.typography.titleSmall)
                    Text(d.text("body"))
                    Text("A postal address and unsubscribe link are added when sent.")
                    TextButton({ model.open(Screen.Lead(d.text("lead_id"))) }) { Text("Check the source facts") }
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        Button({ model.act("/v1/drafts/${d.text("id")}/approve", refresh = listOf(path)) }, enabled = !state.busy) { Text("Approve") }
                        OutlinedButton({ model.act("/v1/drafts/${d.text("id")}/reject", refresh = listOf(path)) }, enabled = !state.busy) { Text("Reject") }
                    }
                }
            }
        }
    }
}

@Composable
fun LeadsScreen(model: AppViewModel, state: UiState, id: String) {
    var offset by remember { mutableIntStateOf(0) }
    Page("Leads") {
        Resource(model, state, "/v1/campaigns/$id/leads?offset=$offset") { json ->
            val items = json.optJSONArray("items").objects()
            if (items.isEmpty()) Text("No leads here yet.")
            items.forEach { l ->
                Card(onClick = { model.open(Screen.Lead(l.text("id"))) }, modifier = Modifier.fillMaxWidth()) {
                    Column(Modifier.padding(12.dp)) {
                        Text("${l.text("first_name")} ${l.text("last_name")}, ${l.text("company")}".trim(' ', ','))
                        Text(l.text("email"))
                        Text("${l.text("state")} ${l.text("reason")}")
                    }
                }
            }
            Row {
                if (offset > 0) TextButton({ offset -= 100 }) { Text("Previous page") }
                if (items.size == 100) TextButton({ offset += 100 }) { Text("Next page") }
            }
        }
    }
}

@Composable
fun LeadScreen(model: AppViewModel, state: UiState, id: String) {
    val path = "/v1/leads/$id"
    Page("Lead") {
        Resource(model, state, path) { json ->
            val l = json.getJSONObject("lead")
            Panel {
                Text("${l.text("first_name")} ${l.text("last_name")}", style = MaterialTheme.typography.titleMedium)
                Text("${l.text("title")} at ${l.text("company")}")
                Text(l.text("email"))
                Text("Status: ${l.text("state")} ${l.text("reason")}")
                Text("Source: ${l.text("source")} ${l.text("source_url")}")
                Text("Collected: ${time(l.optDouble("collected_at"))}")
            }
            json.getJSONArray("facts").objects().forEach {
                Panel { Text("${it.text("kind")}: ${it.text("value")}"); Text("From ${it.text("source")} ${it.text("source_url")}") }
            }
            json.getJSONArray("drafts").objects().forEach {
                Panel {
                    Text("Email ${it.optInt("step") + 1} (${it.text("status")}, ${it.getJSONArray("fact_ids").length()} facts used)")
                    Text(it.text("subject"), style = MaterialTheme.typography.titleSmall)
                    Text(it.text("body"))
                }
            }
            val sends = json.getJSONArray("sends").objects()
            sends.forEach { Text("Email ${it.optInt("step") + 1}: ${it.text("status")}") }
            if (sends.any { it.text("status") == "unknown" }) Panel {
                Text("A send may or may not have gone out. Check your mail provider's log, then choose.")
                ConfirmButton("It was delivered", "Mark as sent and continue the sequence?") { model.act("$path/send/delivered", refresh = listOf(path)) }
                ConfirmButton("It was not delivered", "Send this email again?") { model.act("$path/send/not_delivered", refresh = listOf(path)) }
            }
            ConfirmButton("Mark as replied", "This cancels all follow-ups to this person.") { model.act("$path/replied", refresh = listOf(path)) }
            ConfirmButton("Suppress address", "Never email this address again?") {
                model.act("/v1/suppressions", org.json.JSONObject().put("value", l.text("email")), listOf(path))
            }
            ConfirmButton("Delete lead data", "Delete this person's stored data? Opt-outs are kept.") { model.deleteLead(id) }
            Text("Timeline", style = MaterialTheme.typography.titleMedium)
            json.getJSONArray("timeline").objects().forEach { Text("${time(it.optDouble("at"))}: ${it.text("action")} ${it.text("detail")}") }
        }
    }
}

@Composable
fun ActivityScreen(model: AppViewModel, state: UiState, id: String) {
    Page("Activity") {
        Resource(model, state, "/v1/campaigns/$id/activity", pollMillis = 10_000) { json ->
            val items = json.optJSONArray("items").objects()
            if (items.isEmpty()) Text("No activity yet.")
            items.forEach { Panel { Text("${it.text("action")} ${it.text("detail")}"); Text(time(it.optDouble("at"))) } }
        }
    }
}
