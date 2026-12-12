//! PyO3/asyncio boundary. Execution and lifecycle remain in the shared Rust SDK.
use acp_rs::{Agent, AgentKind, InteractionResponse, Session, Turn, TurnControl};
use acp_rs_bindings as common;
use pyo3::{
    IntoPyObjectExt,
    prelude::*,
    types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple},
};
use pyo3_async_runtimes::{TaskLocals, tokio::future_into_py};
use serde_json::{Value, json};
use std::sync::Arc;
use tokio::sync::{Mutex, Notify};

pyo3::create_exception!(_native, NativeError, pyo3::exceptions::PyException);
fn error(error: acp_rs::Error) -> PyErr {
    NativeError::new_err(common::error(&error).to_string())
}
fn from_py(input: &Bound<'_, PyAny>) -> PyResult<Value> {
    from_py_depth(input, 0)
}
fn from_py_depth(input: &Bound<'_, PyAny>, depth: usize) -> PyResult<Value> {
    // Python containers can contain themselves; never recurse until Rust's stack
    // overflows when an application passes cyclic or excessively deep input.
    if depth > 64 {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "SDK input is cyclic or exceeds 64 nested containers",
        ));
    }
    if input.is_none() {
        return Ok(Value::Null);
    }
    if input.is_instance_of::<PyBool>() {
        return Ok(json!(input.extract::<bool>()?));
    }
    if input.is_instance_of::<PyInt>() {
        if let Ok(n) = input.extract::<i64>() {
            return Ok(json!(n));
        }
        return Ok(json!(input.extract::<u64>()?));
    }
    if input.is_instance_of::<PyFloat>() {
        let n = input.extract::<f64>()?;
        return serde_json::Number::from_f64(n)
            .map(Value::Number)
            .ok_or_else(|| {
                pyo3::exceptions::PyValueError::new_err("SDK numeric input must be finite")
            });
    }
    if input.is_instance_of::<PyString>() {
        return Ok(json!(input.extract::<String>()?));
    }
    if let Ok(dict) = input.cast::<PyDict>() {
        let mut result = serde_json::Map::new();
        for (key, val) in dict {
            result.insert(key.extract::<String>()?, from_py_depth(&val, depth + 1)?);
        }
        return Ok(Value::Object(result));
    }
    if input.is_instance_of::<PyList>() || input.is_instance_of::<PyTuple>() {
        return input
            .try_iter()?
            .map(|v| from_py_depth(&v?, depth + 1))
            .collect::<PyResult<Vec<_>>>()
            .map(Value::Array);
    }
    Err(pyo3::exceptions::PyTypeError::new_err(
        "SDK native input must contain only JSON-compatible values",
    ))
}
fn to_py(py: Python<'_>, input: Value) -> PyResult<Py<PyAny>> {
    match input {
        Value::Null => Ok(py.None()),
        Value::Bool(v) => v.into_py_any(py),
        Value::String(v) => v.into_py_any(py),
        Value::Number(v) => {
            if let Some(n) = v.as_i64() {
                n.into_py_any(py)
            } else if let Some(n) = v.as_u64() {
                n.into_py_any(py)
            } else {
                v.as_f64().unwrap().into_py_any(py)
            }
        }
        Value::Array(v) => Ok(PyList::new(
            py,
            v.into_iter()
                .map(|v| to_py(py, v))
                .collect::<PyResult<Vec<_>>>()?,
        )?
        .unbind()
        .into_any()),
        Value::Object(v) => {
            let d = PyDict::new(py);
            for (k, v) in v {
                d.set_item(k, to_py(py, v)?)?;
            }
            Ok(d.unbind().into_any())
        }
    }
}
fn output(input: Value) -> PyResult<Py<PyAny>> {
    Python::attach(|py| to_py(py, input))
}
fn callback_future(
    locals: &TaskLocals,
    callback: &Py<PyAny>,
    input: Value,
) -> PyResult<impl std::future::Future<Output = PyResult<Py<PyAny>>> + Send> {
    Python::attach(|py| {
        let awaitable = callback.bind(py).call1((to_py(py, input)?,))?;
        pyo3_async_runtimes::into_future_with_locals(locals, awaitable)
    })
}
#[pyfunction]
#[pyo3(signature=(options, callback=None, tool_callback=None, prompt_callback=None, before_callback=None, after_callback=None))]
fn spawn_agent<'py>(
    py: Python<'py>,
    options: Bound<'py, PyAny>,
    callback: Option<Py<PyAny>>,
    tool_callback: Option<Py<PyAny>>,
    prompt_callback: Option<Py<PyAny>>,
    before_callback: Option<Py<PyAny>>,
    after_callback: Option<Py<PyAny>>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut builder = common::builder(from_py(&options)?).map_err(error)?;
    let decision = |callback: Py<PyAny>| -> PyResult<_> {
        let callback = Arc::new(callback);
        let locals = Arc::new(pyo3_async_runtimes::tokio::get_current_locals(py)?);
        Ok(move |request: acp_rs::ToolRequest| {
            let callback = callback.clone();
            let locals = locals.clone();
            async move {
                let failed = |_| acp_rs::Error::Io("tool callback failed".into());
                let answer = callback_future(&locals, &callback, common::value(request)?)
                    .map_err(failed)?
                    .await
                    .map_err(failed)?;
                Python::attach(|py| from_py(answer.bind(py))).map_err(failed)
            }
        })
    };
    if let Some(callback) = before_callback {
        let run = decision(callback)?;
        builder = builder.before_tool(move |request| {
            let result = run(request);
            async move { common::tool_decision(result.await?) }
        });
    }
    if let Some(callback) = after_callback {
        let run = decision(callback)?;
        builder = builder.after_tool(move |request| {
            let result = run(request);
            async move { common::tool_decision(result.await?) }
        });
    }
    if let Some(callback) = prompt_callback {
        let callback = Arc::new(callback);
        let locals = Arc::new(pyo3_async_runtimes::tokio::get_current_locals(py)?);
        builder = builder.before_prompt(move |blocks| {
            let callback = callback.clone();
            let locals = locals.clone();
            async move {
                let answer = callback_future(&locals, &callback, common::value(blocks)?)
                    .map_err(|_| acp_rs::Error::PromptRejected)?
                    .await
                    .map_err(|_| acp_rs::Error::PromptRejected)?;
                let value = Python::attach(|py| from_py(answer.bind(py)))
                    .map_err(|_| acp_rs::Error::PromptRejected)?;
                common::filter_result(value)
            }
        });
    }
    if let Some(callback) = tool_callback {
        let callback = Arc::new(callback);
        let locals = Arc::new(pyo3_async_runtimes::tokio::get_current_locals(py)?);
        builder = builder.on_tool_fallible(move |event| {
            let locals = locals.clone();
            let callback = callback.clone();
            async move {
                let result = async {
                    let data = common::value(event).map_err(error)?;
                    callback_future(&locals, &callback, data)?.await
                }
                .await;
                if let Err(e) = result {
                    Python::attach(|py| e.write_unraisable(py, Some(callback.bind(py))));
                    return Err(());
                }
                Ok(())
            }
        });
    }
    if let Some(callback) = callback {
        let callback = Arc::new(callback);
        let locals = Arc::new(pyo3_async_runtimes::tokio::get_current_locals(py)?);
        builder = builder.on_interaction(move |request| {
            let callback = callback.clone();
            let locals = locals.clone();
            async move {
                let result = async {
                    let answer =
                        callback_future(&locals, &callback, common::interaction(&request))?.await?;
                    Python::attach(|py| from_py(answer.bind(py)))
                }
                .await;
                match result {
                    Ok(answer) => common::interaction_response(&request, answer),
                    Err(e) => InteractionResponse::Error(acp_rs::Error::Io(format!(
                        "Python interaction callback failed: {e}"
                    ))),
                }
            }
        });
    }
    future_into_py(py, async move {
        Ok(NativeAgent {
            inner: builder.spawn().await.map_err(error)?,
        })
    })
}
#[pyfunction]
fn agents(py: Python<'_>) -> PyResult<Py<PyAny>> {
    to_py(
        py,
        json!(
            AgentKind::ALL
                .iter()
                .map(|kind| json!({"id":kind.id(),"name":kind.name()}))
                .collect::<Vec<_>>()
        ),
    )
}
#[pyfunction]
fn install_agent(py: Python<'_>, name: String, offline: bool) -> PyResult<Bound<'_, PyAny>> {
    let kind: AgentKind = name.parse().map_err(error)?;
    future_into_py(py, async move {
        let info = if offline {
            kind.install_offline().await
        } else {
            kind.install().await
        }
        .map_err(error)?;
        output(
            json!({"agent":info.agent.id(),"version":info.version,"launcher":info.launcher,"cached":info.cached}),
        )
    })
}
#[pyclass]
struct NativeLifecycle {
    events: Arc<Mutex<acp_rs::LifecycleEvents>>,
}
#[pymethods]
impl NativeLifecycle {
    fn next<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let events = self.events.clone();
        future_into_py(py, async move {
            let event = events.lock().await.next().await.map_err(error)?;
            output(common::value(event).map_err(error)?)
        })
    }
}

#[pyclass]
struct NativeAgent {
    inner: Agent,
}
#[pymethods]
impl NativeAgent {
    fn lifecycle(&self) -> NativeLifecycle {
        NativeLifecycle {
            events: Arc::new(Mutex::new(self.inner.lifecycle())),
        }
    }
    fn get(&self, py: Python<'_>, field: &str) -> PyResult<Py<PyAny>> {
        to_py(py, common::agent_field(&self.inner, field).map_err(error)?)
    }
    fn snapshot(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        to_py(py, common::agent_snapshot(&self.inner))
    }
    fn stderr(&self) -> String {
        self.inner.stderr()
    }
    fn session<'py>(
        &self,
        py: Python<'py>,
        options: Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let options = common::session_options(from_py(&options)?).map_err(error)?;
        let agent = self.inner.clone();
        future_into_py(py, async move {
            Ok(NativeSession {
                inner: agent.session_with(options).await.map_err(error)?,
            })
        })
    }
    fn resume<'py>(
        &self,
        py: Python<'py>,
        id: String,
        options: Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let options = common::session_options(from_py(&options)?).map_err(error)?;
        let agent = self.inner.clone();
        future_into_py(py, async move {
            Ok(NativeSession {
                inner: agent
                    .resume_with_options(id, options)
                    .await
                    .map_err(error)?,
            })
        })
    }
    #[pyo3(signature=(cwd=None,cursor=None))]
    fn list_sessions<'py>(
        &self,
        py: Python<'py>,
        cwd: Option<String>,
        cursor: Option<String>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let agent = self.inner.clone();
        future_into_py(py, async move {
            output(
                common::value(
                    agent
                        .list_sessions(cwd.map(Into::into), cursor)
                        .await
                        .map_err(error)?,
                )
                .map_err(error)?,
            )
        })
    }
    fn authenticate<'py>(&self, py: Python<'py>, method: String) -> PyResult<Bound<'py, PyAny>> {
        let agent = self.inner.clone();
        future_into_py(py, async move {
            output(common::value(agent.authenticate(method).await.map_err(error)?).map_err(error)?)
        })
    }
    // Called by asyncio.to_thread so Python joins the final worker before
    // interpreter teardown. A detached Tokio callback can race finalization.
    fn shutdown_blocking(&self, py: Python<'_>) -> PyResult<()> {
        py.detach(|| pyo3_async_runtimes::tokio::get_runtime().block_on(self.inner.shutdown()))
            .map_err(error)
    }
}
// Python shields delivery of a newly created handle so it can always clean it
// up. Give each factory a separate way to stop while the filter is pending.
#[pyclass]
struct PendingTurn {
    cancelled: Arc<Notify>,
}
#[pymethods]
impl PendingTurn {
    #[new]
    fn new() -> Self {
        Self {
            cancelled: Arc::new(Notify::new()),
        }
    }
    fn cancel(&self) {
        self.cancelled.notify_one();
    }
}
impl PendingTurn {
    fn open<'py>(
        &self,
        py: Python<'py>,
        start: impl Future<Output = acp_rs::Result<Turn>> + Send + 'static,
    ) -> PyResult<Bound<'py, PyAny>> {
        let cancelled = self.cancelled.clone();
        future_into_py(py, async move {
            tokio::select! {
                biased;
                _ = cancelled.notified() => Err(error(acp_rs::Error::PromptRejected)),
                result = start => result.map(NativeTurn::new).map_err(error),
            }
        })
    }
}

#[pyclass]
struct NativeSession {
    inner: Session,
}
#[pymethods]
impl NativeSession {
    fn get(&self, py: Python<'_>, field: &str) -> PyResult<Py<PyAny>> {
        to_py(
            py,
            common::session_field(&self.inner, field).map_err(error)?,
        )
    }
    fn id(&self) -> String {
        self.inner.id().to_string()
    }
    fn snapshot(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        to_py(py, common::session_snapshot(&self.inner))
    }
    fn models(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        to_py(
            py,
            common::value(self.inner.models().map_err(error)?).map_err(error)?,
        )
    }
    fn start<'py>(
        &self,
        py: Python<'py>,
        input: Bound<'py, PyAny>,
        queue: bool,
        collect_tools: bool,
        pending: &PendingTurn,
    ) -> PyResult<Bound<'py, PyAny>> {
        let value = from_py(&input)?;
        let blocks: Vec<acp_rs::schema::ContentBlock> = match value {
            Value::String(text) => vec![acp_rs::schema::ContentBlock::Text(
                acp_rs::schema::TextContent::new(text),
            )],
            value => serde_json::from_value(value)
                .map_err(|e| error(acp_rs::Error::InvalidConfig(e.to_string())))?,
        };
        let session = self.inner.clone();
        pending.open(py, async move {
            if queue && collect_tools {
                session.enqueue_blocks_with_tools(blocks).await
            } else if queue {
                session.enqueue_blocks(blocks).await
            } else if collect_tools {
                session.start_blocks_with_tools(blocks).await
            } else {
                session.start_blocks(blocks).await
            }
        })
    }
    fn compact<'py>(&self, py: Python<'py>, pending: &PendingTurn) -> PyResult<Bound<'py, PyAny>> {
        let session = self.inner.clone();
        pending.open(py, async move { session.compact().await })
    }
    fn command<'py>(
        &self,
        py: Python<'py>,
        name: String,
        args: String,
        pending: &PendingTurn,
    ) -> PyResult<Bound<'py, PyAny>> {
        let session = self.inner.clone();
        pending.open(py, async move { session.command(&name, &args).await })
    }
    fn configure<'py>(
        &self,
        py: Python<'py>,
        kind: String,
        id: String,
        value: String,
    ) -> PyResult<Bound<'py, PyAny>> {
        let session = self.inner.clone();
        future_into_py(py, async move {
            match kind.as_str() {
                "model" => {
                    session.set_model(value).await.map_err(error)?;
                    output(Value::Null)
                }
                "thinking_effort" => {
                    session.set_thinking_effort(value).await.map_err(error)?;
                    output(Value::Null)
                }
                "approval_mode" => {
                    session.set_approval_mode(value).await.map_err(error)?;
                    output(Value::Null)
                }
                "mode" => output(session.set_mode(value).await.map_err(error)?),
                "config" => output(session.set_config(id, value).await.map_err(error)?),
                _ => Err(pyo3::exceptions::PyValueError::new_err("unknown setting")),
            }
        })
    }
    fn control<'py>(&self, py: Python<'py>, operation: String) -> PyResult<Bound<'py, PyAny>> {
        let session = self.inner.clone();
        future_into_py(py, async move {
            match operation.as_str() {
                "cancel" => session.cancel().await.map_err(error),
                "cancel_all" => session.cancel_all().await.map_err(error),
                "clear_queue" => {
                    session.clear_queue().await;
                    Ok(())
                }
                "close" => session.close().await.map_err(error),
                _ => Err(pyo3::exceptions::PyValueError::new_err("unknown operation")),
            }
        })
    }
}
#[pyclass]
struct NativeTurn {
    control: TurnControl,
    reader: Arc<Mutex<common::EventReader>>,
}
impl NativeTurn {
    fn new(turn: Turn) -> Self {
        Self {
            control: turn.control(),
            reader: Arc::new(Mutex::new(common::EventReader::new(turn))),
        }
    }
}
#[pymethods]
impl NativeTurn {
    fn id(&self) -> String {
        self.control.id().to_string()
    }
    fn state(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        to_py(py, common::value(self.control.state()).map_err(error)?)
    }
    fn hook_stats(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        to_py(py, common::value(self.control.hook_stats()).map_err(error)?)
    }
    fn tool_calls(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        to_py(py, common::value(self.control.tool_calls()).map_err(error)?)
    }
    fn result<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let turn = self.control.clone();
        future_into_py(py, async move {
            output(common::outcome(turn.result().await.map_err(error)?))
        })
    }
    fn cancel<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let turn = self.control.clone();
        future_into_py(py, async move { turn.cancel().await.map_err(error) })
    }
    fn steer<'py>(&self, py: Python<'py>, text: String) -> PyResult<Bound<'py, PyAny>> {
        let turn = self.control.clone();
        future_into_py(
            py,
            async move { output(turn.steer(text).await.map_err(error)?) },
        )
    }
    fn next_event<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let reader = self.reader.clone();
        future_into_py(py, async move {
            let mut reader = reader.try_lock().map_err(|_| error(acp_rs::Error::Busy))?;
            output(
                reader
                    .next_event()
                    .await
                    .map_err(error)?
                    .unwrap_or(Value::Null),
            )
        })
    }
    fn next_events<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let reader = self.reader.clone();
        future_into_py(py, async move {
            let mut reader = reader.try_lock().map_err(|_| error(acp_rs::Error::Busy))?;
            output(Value::Array(reader.next_events().await.map_err(error)?))
        })
    }
}
#[pymodule]
fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("NativeError", m.py().get_type::<NativeError>())?;
    m.add_function(wrap_pyfunction!(spawn_agent, m)?)?;
    m.add_function(wrap_pyfunction!(agents, m)?)?;
    m.add_function(wrap_pyfunction!(install_agent, m)?)?;
    m.add_class::<NativeLifecycle>()?;
    m.add_class::<NativeAgent>()?;
    m.add_class::<PendingTurn>()?;
    m.add_class::<NativeSession>()?;
    m.add_class::<NativeTurn>()?;
    Ok(())
}
