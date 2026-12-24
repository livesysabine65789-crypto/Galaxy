package ai.galaxy.autopilot

import ai.galaxy.autopilot.core.CampaignForm
import ai.galaxy.autopilot.core.StepForm
import ai.galaxy.autopilot.core.serverUrlError
import android.app.Application
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import org.json.JSONObject

sealed interface Screen {
    data object Login : Screen
    data object Campaigns : Screen
    data object Suppressions : Screen
    data object Integrations : Screen
    data object Settings : Screen
    data class Editor(val id: String?) : Screen
    data class Review(val id: String) : Screen
    data class Dashboard(val id: String) : Screen
    data class Drafts(val id: String) : Screen
    data class Leads(val id: String) : Screen
    data class Lead(val id: String) : Screen
    data class Activity(val id: String) : Screen
    data class Import(val id: String) : Screen
}

/** A server response plus when it was fetched, so the UI can flag stale data. */
data class Loaded(val json: JSONObject, val at: Long)

data class UiState(
    val stack: List<Screen> = listOf(Screen.Login),
    val data: Map<String, Loaded> = emptyMap(),
    val busy: Boolean = false,
    val error: String? = null,
    val offline: Boolean = false,
) {
    val screen get() = stack.last()
}

class AppViewModel(app: Application) : AndroidViewModel(app) {
    val store = TokenStore(app)
    private val api = ApiClient(store)
    private val mutable = MutableStateFlow(
        UiState(stack = listOf(if (store.load() == null) Screen.Login else Screen.Campaigns))
    )
    val state = mutable.asStateFlow()
    var form = CampaignForm()

    fun open(screen: Screen) = mutable.update { it.copy(stack = it.stack + screen, error = null) }
    fun root(screen: Screen) = mutable.update { it.copy(stack = listOf(screen), error = null) }
    fun back() = mutable.update { if (it.stack.size > 1) it.copy(stack = it.stack.dropLast(1), error = null) else it }

    private fun launch(showBusy: Boolean = true, block: suspend () -> Unit) {
        viewModelScope.launch {
            if (showBusy) mutable.update { it.copy(busy = true, error = null) }
            try {
                block()
                mutable.update { it.copy(offline = false) }
            } catch (e: ApiException) {
                if (e.status == 401 && state.value.screen != Screen.Login) {
                    signOutLocal()
                }
                mutable.update { it.copy(error = e.message) }
            } catch (e: Exception) {
                mutable.update {
                    it.copy(offline = true, error = "Can't reach the server. Campaigns keep running there.")
                }
            } finally {
                if (showBusy) mutable.update { it.copy(busy = false) }
            }
        }
    }

    fun load(path: String, quiet: Boolean = false) = launch(!quiet) { fetch(path) }

    private suspend fun fetch(path: String) {
        val json = api.get(path)
        mutable.update { it.copy(data = it.data + (path to Loaded(json, System.currentTimeMillis()))) }
    }

    fun signIn(server: String, email: String, password: String, create: Boolean) {
        serverUrlError(server, BuildConfig.DEBUG)?.let { msg -> mutable.update { it.copy(error = msg) }; return }
        store.server = server.trim()
        store.clear()
        launch {
            val path = if (create) "/v1/auth/register" else "/v1/auth/login"
            val result = api.post(path, JSONObject().put("email", email).put("password", password))
            store.save(result.getString("token"))
            root(Screen.Campaigns)
        }
    }

    private fun signOutLocal() {
        store.clear()
        mutable.update { UiState(stack = listOf(Screen.Login)) }
    }

    fun signOut() = launch {
        runCatching { api.post("/v1/auth/logout") }
        signOutLocal()
    }

    /** POST an action, then refresh whatever the screen shows. */
    fun act(path: String, body: JSONObject = JSONObject(), refresh: List<String> = emptyList(), then: () -> Unit = {}) =
        launch {
            api.post(path, body)
            refresh.forEach { fetch(it) }
            then()
        }

    fun deleteLead(id: String) = launch {
        api.delete("/v1/leads/$id")
        back()
    }

    fun newCampaign() {
        form = CampaignForm(timezone = java.util.TimeZone.getDefault().id)
        open(Screen.Editor(null))
    }

    fun editCampaign(id: String, config: JSONObject) {
        form = formFrom(config)
        open(Screen.Editor(id))
    }

    fun saveCampaign(id: String?) = launch {
        val body = form.toPayload().toJson()
        val saved = if (id == null) api.post("/v1/campaigns", body) else api.put("/v1/campaigns/$id", body)
        back()
        open(Screen.Review(saved.getString("id")))
    }

    fun approve(id: String, hash: String) = act("/v1/campaigns/$id/approve",
        JSONObject().put("hash", hash).put("confirm", true)) {
        back()
        if (state.value.screen != Screen.Dashboard(id)) open(Screen.Dashboard(id))
    }

    private fun formFrom(c: JSONObject): CampaignForm {
        fun list(name: String) = c.getJSONArray(name).let { a -> (0 until a.length()).map { a.getString(it) } }
        val days = c.getJSONArray("weekdays").let { a -> (0 until a.length()).map { a.getInt(it) }.toSet() }
        return CampaignForm(
            name = c.text("name"), objective = c.text("objective"), audience = c.text("audience"),
            target = c.text("target_count"), useCsv = "csv" in list("sources"), useDemo = "demo" in list("sources"),
            industries = list("industries").joinToString(), regions = list("regions").joinToString(),
            senderName = c.text("sender_name"), senderEmail = c.text("sender_email"),
            postalAddress = c.text("postal_address"), tone = c.text("tone"),
            useLlm = c.text("personalizer") == "llm", reviewEach = c.text("approval_policy") == "review_each",
            timezone = c.text("timezone"), startHour = c.text("window_start_hour"), endHour = c.text("window_end_hour"),
            weekdays = days, dailyCap = c.text("daily_cap"), domainCap = c.text("per_domain_daily_cap"),
            discoveryMinutes = c.text("discovery_interval_minutes"),
            steps = c.getJSONArray("steps").objects().map {
                StepForm(it.text("subject"), it.text("body"), it.text("delay_days"))
            },
        )
    }
}
