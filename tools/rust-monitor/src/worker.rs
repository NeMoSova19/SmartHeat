use std::{
    ffi::OsString,
    io::{BufRead, BufReader, Write},
    path::{Path, PathBuf},
    process::{Child, ChildStdin, ChildStdout, Command, Stdio},
    sync::mpsc::{self, Receiver, Sender},
    thread,
};

use serde_json::{Value, json};

use crate::archive::Archive;

pub struct Request {
    pub action: &'static str,
    pub args: Value,
}

pub enum Event {
    Reply(Request, Result<Value, String>),
    Archive(Result<Archive, String>),
    Progress(u64, u64),
}

pub struct Worker {
    pub tx: Sender<Request>,
    pub rx: Receiver<Event>,
}

impl Worker {
    pub fn spawn(path: PathBuf, python: OsString) -> Self {
        let (tx, requests) = mpsc::channel::<Request>();
        let (events, rx) = mpsc::channel();
        thread::spawn(move || {
            let script = Path::new(env!("CARGO_MANIFEST_DIR")).join("../rust_monitor_bridge.py");
            let mut connection = None::<Bridge>;
            let mut configuration = None::<Value>;
            while let Ok(request) = requests.recv() {
                if request.action == "archive" {
                    let result = Archive::load(&path).map_err(|error| error.to_string());
                    if events.send(Event::Archive(result)).is_err() {
                        break;
                    }
                    continue;
                }
                let result = (|| {
                    if connection.is_none() {
                        let mut bridge = Bridge::spawn(&python, &script)?;
                        if request.action != "configure"
                            && let Some(args) = &configuration
                        {
                            let response = bridge.call("configure", args, &events)?;
                            if response["error"].is_string() {
                                return Ok(response);
                            }
                        }
                        connection = Some(bridge);
                    }
                    let bridge = connection.as_mut().expect("bridge started");
                    let response = bridge.call(request.action, &request.args, &events)?;
                    if request.action == "configure" && response["error"].is_null() {
                        configuration = Some(request.args.clone());
                    }
                    Ok(response)
                })();
                if result.is_err() {
                    connection = None;
                }
                if events.send(Event::Reply(request, result)).is_err() {
                    break;
                }
            }
        });
        Self { tx, rx }
    }
}

struct Bridge {
    child: Child,
    input: ChildStdin,
    output: BufReader<ChildStdout>,
}

impl Bridge {
    fn spawn(python: &OsString, script: &Path) -> Result<Self, String> {
        let mut command = Command::new(python);
        command
            .arg("-B")
            .arg(script)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped());
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            command.creation_flags(0x0800_0000);
        }
        let mut child = command
            .spawn()
            .map_err(|error| format!("Не удалось запустить Python для подключения. {error}"))?;
        let input = child.stdin.take().expect("stdin piped");
        let output = BufReader::new(child.stdout.take().expect("stdout piped"));
        Ok(Self {
            child,
            input,
            output,
        })
    }

    fn call(
        &mut self,
        action: &str,
        args: &Value,
        events: &Sender<Event>,
    ) -> Result<Value, String> {
        let request = json!({"action": action, "args": args});
        writeln!(self.input, "{request}")
            .and_then(|_| self.input.flush())
            .map_err(|_| "Процесс связи завершился. Проверьте состояние перед повтором.")?;
        let mut line = String::new();
        loop {
            line.clear();
            let size = self
                .output
                .read_line(&mut line)
                .map_err(|error| error.to_string())?;
            if size == 0 {
                return Err(
                    "Процесс связи завершился. Проверьте Python и зависимости монитора.".to_owned(),
                );
            }
            let response: Value =
                serde_json::from_str(&line).map_err(|_| "Неверный ответ процесса связи.")?;
            if let Some(bytes) = response["progress"].as_u64() {
                let total = response["total"].as_u64().unwrap_or(1);
                events
                    .send(Event::Progress(bytes, total))
                    .map_err(|_| "Окно монитора закрыто.")?;
            } else {
                return Ok(response);
            }
        }
    }
}

impl Drop for Bridge {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}
