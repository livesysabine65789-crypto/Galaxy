package ai.galaxy.autopilot

import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.BackHandler
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.viewModels
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.collectAsStateWithLifecycle

class MainActivity : ComponentActivity() {
    private val model: AppViewModel by viewModels()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        setContent {
            val colors = if (isSystemInDarkTheme()) darkColorScheme(primary = Color(0xFFB7C4FF))
            else lightColorScheme(primary = Color(0xFF3346A8))
            MaterialTheme(colorScheme = colors) { App(model) }
        }
    }
}

private val tabs = listOf(
    Screen.Campaigns to "Campaigns", Screen.Suppressions to "Opt-outs",
    Screen.Integrations to "Integrations", Screen.Settings to "Settings",
)

@Composable
fun App(model: AppViewModel) {
    val state by model.state.collectAsStateWithLifecycle()
    BackHandler(enabled = state.stack.size > 1) { model.back() }
    val signedIn = state.screen != Screen.Login
    BoxWithConstraints {
        val wide = maxWidth >= 600.dp
        Scaffold(bottomBar = {
            if (signedIn && !wide) NavigationBar {
                tabs.forEach { (screen, label) ->
                    NavigationBarItem(state.stack.first() == screen, { model.root(screen) },
                        icon = { Text(label.take(1)) }, label = { Text(label) })
                }
            }
        }) { padding ->
            Row(Modifier.padding(padding).fillMaxSize().imePadding()) {
                if (signedIn && wide) NavigationRail {
                    tabs.forEach { (screen, label) ->
                        NavigationRailItem(state.stack.first() == screen, { model.root(screen) },
                            icon = { Text(label.take(1)) }, label = { Text(label) })
                    }
                }
                Box(Modifier.weight(1f).fillMaxHeight(), contentAlignment = Alignment.TopCenter) {
                    Column(Modifier.widthIn(max = 840.dp).fillMaxSize()) {
                        if (state.busy) LinearProgressIndicator(Modifier.fillMaxWidth())
                        if (state.stack.size > 1) TextButton(onClick = model::back) { Text("Back") }
                        state.error?.let {
                            Surface(color = MaterialTheme.colorScheme.errorContainer, modifier = Modifier.fillMaxWidth()) {
                                Text(it, Modifier.padding(12.dp).semantics { liveRegion = LiveRegionMode.Polite })
                            }
                        }
                        key(state.screen) { Content(model, state) }
                    }
                }
            }
        }
    }
}

@Composable
private fun Content(model: AppViewModel, state: UiState) {
    when (val s = state.screen) {
        Screen.Login -> LoginScreen(model, state)
        Screen.Campaigns -> CampaignsScreen(model, state)
        Screen.Suppressions -> SuppressionScreen(model, state)
        Screen.Integrations -> IntegrationsScreen(model, state)
        Screen.Settings -> SettingsScreen(model)
        is Screen.Editor -> EditorScreen(model, s.id)
        is Screen.Review -> ReviewScreen(model, state, s.id)
        is Screen.Dashboard -> DashboardScreen(model, state, s.id)
        is Screen.Drafts -> DraftsScreen(model, state, s.id)
        is Screen.Leads -> LeadsScreen(model, state, s.id)
        is Screen.Lead -> LeadScreen(model, state, s.id)
        is Screen.Activity -> ActivityScreen(model, state, s.id)
        is Screen.Import -> ImportScreen(model, s.id)
    }
}
