package ai.galaxy.autopilot

import ai.galaxy.autopilot.core.ageLabel
import ai.galaxy.autopilot.core.isStale
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.delay

@Composable
fun Page(title: String, content: @Composable ColumnScope.() -> Unit) {
    Column(
        Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        Text(title, style = MaterialTheme.typography.headlineSmall, modifier = Modifier.semantics { heading() })
        content()
    }
}

@Composable
fun Panel(content: @Composable ColumnScope.() -> Unit) {
    OutlinedCard(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(6.dp), content = content)
    }
}

@Composable
fun Field(
    label: String, value: String, onChange: (String) -> Unit, lines: Int = 1,
    keyboard: KeyboardType = KeyboardType.Text, secret: Boolean = false,
) {
    OutlinedTextField(
        value, onChange, label = { Text(label) }, modifier = Modifier.fillMaxWidth(),
        singleLine = lines == 1, minLines = lines,
        keyboardOptions = KeyboardOptions(keyboardType = keyboard),
        visualTransformation = if (secret) PasswordVisualTransformation() else VisualTransformation.None,
    )
}

/** Whole row is the touch target and is announced as one switch. */
@Composable
fun Toggle(label: String, checked: Boolean, onChange: (Boolean) -> Unit) {
    Row(
        Modifier.fillMaxWidth().heightIn(min = 48.dp).toggleable(checked, role = Role.Switch, onValueChange = onChange),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Text(label, Modifier.weight(1f))
        Switch(checked, onCheckedChange = null)
    }
}

/** Loading, empty-cache and stale handling for one server resource, with optional polling. */
@Composable
fun Resource(
    model: AppViewModel, state: UiState, path: String, pollMillis: Long = 0,
    content: @Composable (org.json.JSONObject) -> Unit,
) {
    var now by remember { mutableLongStateOf(System.currentTimeMillis()) }
    LaunchedEffect(path) {
        model.load(path)
        var last = System.currentTimeMillis()
        while (true) {
            delay(1000)
            now = System.currentTimeMillis()
            if (pollMillis > 0 && now - last >= pollMillis) {
                last = now
                model.load(path, quiet = true)
            }
        }
    }
    val loaded = state.data[path]
    if (loaded == null) {
        if (!state.busy) {
            Text("Nothing to show yet.")
            OutlinedButton(onClick = { model.load(path) }) { Text("Retry") }
        }
        return
    }
    if (state.offline || isStale(loaded.at, now)) {
        Text("Data may be out of date (updated ${ageLabel(loaded.at, now)}).", color = MaterialTheme.colorScheme.error)
        OutlinedButton(onClick = { model.load(path) }) { Text("Refresh") }
    }
    content(loaded.json)
}

@Composable
fun ConfirmButton(label: String, question: String, onConfirm: () -> Unit) {
    var asking by remember { mutableStateOf(false) }
    OutlinedButton(onClick = { asking = true }) { Text(label) }
    if (asking) AlertDialog(
        onDismissRequest = { asking = false },
        title = { Text(label) }, text = { Text(question) },
        confirmButton = { TextButton(onClick = { asking = false; onConfirm() }) { Text("Confirm") } },
        dismissButton = { TextButton(onClick = { asking = false }) { Text("Cancel") } },
    )
}
