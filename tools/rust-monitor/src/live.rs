use std::{
    collections::BTreeMap,
    sync::mpsc::TryRecvError,
    time::{Duration, Instant},
};

use chrono::Local;
use serde_json::{Value, json};

use crate::{
    Monitor,
    worker::{Event, Request, Worker},
};

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Panel {
    Access,
    Heat,
    Regulation,
    Sensors,
    Journal,
    Day,
    Ota,
    Export,
    Smoothing,
}

pub struct Confirmation {
    pub title: &'static str,
    pub detail: String,
    pub action: &'static str,
    pub args: Value,
}

pub struct Live {
    pub worker: Worker,
    pub offline: bool,
    pub server: String,
    pub local: String,
    pub server_input: String,
    pub local_input: String,
    pub configured: bool,
    pub signed_in: bool,
    pub target: String,
    pub choices: Vec<Value>,
    pub snapshot: Value,
    pub panel: Option<Panel>,
    pub confirmation: Option<Confirmation>,
    pub notice: Option<(String, bool)>,
    pub link_error: Option<String>,
    pub history_error: Option<String>,
    pub feedback: Option<(String, bool)>,
    pub claim: String,
    pub clients: Vec<Value>,
    pub heat: Option<HeatForm>,
    pub regulation: Option<RegulationForm>,
    pub sensor: Option<SensorForm>,
    pub override_text: String,
    pub journal: Value,
    pub day_rows: Vec<Value>,
    pub day_cursor: Option<i64>,
    pub export_range: bool,
    pub export_first: String,
    pub export_last: String,
    pub ota_status: Value,
    pub ota_image: Value,
    pub ota_progress: Option<(u64, u64)>,
    pending: Option<Request>,
    active: Option<&'static str>,
    next_poll: Instant,
    next_archive: Instant,
    next_panel: Instant,
    next_sync: [Instant; 3],
    sync_index: usize,
    needs_choices: bool,
    archive_dirty: bool,
}

pub const TEMPERATURE_FIELDS: [(&str, &str); 2] = [
    ("setpoint_centi_c", "Уставка, °C"),
    ("hysteresis_centi_c", "Гистерезис, °C"),
];
pub const TIMING_FIELDS: [(&str, &str); 5] = [
    ("startup_delay_s", "Пауза после запуска, с"),
    ("minimum_off_s", "Мин. время ВЫКЛ, с"),
    ("minimum_on_s", "Мин. время ВКЛ, с"),
    ("maximum_on_s", "Макс. время ВКЛ, с"),
    ("freshness_s", "Свежесть данных, с"),
];
pub const REGULATION_FIELDS: [(&str, &str, i64); 9] = [
    ("kp_milli", "Kp", 1000),
    ("ki_micro", "Ki", 1_000_000),
    ("kd_milli", "Kd", 1000),
    ("window_s", "Окно, с", 1),
    ("day_start_min", "Начало дня", 0),
    ("night_start_min", "Начало ночи", 0),
    ("day_centi_c", "День, °C", 100),
    ("night_centi_c", "Ночь, °C", 100),
    ("utc_offset_min", "Смещение UTC, мин", 1),
];
pub const MODES: [(&str, &str); 2] = [
    ("relay_auto", "Управление котлом"),
    ("simulation", "Симуляция"),
];
pub const STRATEGIES: [(&str, &str); 3] = [
    ("single_room", "Одна комната"),
    ("coldest_room", "Самая холодная"),
    ("weighted_average", "Средневзвешенная"),
];

pub struct HeatForm {
    pub enabled: bool,
    pub mode: String,
    pub fields: BTreeMap<String, String>,
}

impl HeatForm {
    pub fn from_snapshot(heat: &Value) -> Self {
        let fields = TEMPERATURE_FIELDS
            .into_iter()
            .chain(TIMING_FIELDS)
            .filter_map(|(key, _)| {
                let value = heat[key].as_i64()?;
                let display = if TEMPERATURE_FIELDS.iter().any(|(field, _)| field == &key) {
                    format_fixed(value, 100)
                } else {
                    value.to_string()
                };
                Some((key.to_owned(), display))
            })
            .collect();
        Self {
            mode: text(heat, "mode").to_owned(),
            enabled: yes(heat, "enabled"),
            fields,
        }
    }
}

pub struct RegulationForm {
    pub pid: bool,
    pub schedule: bool,
    pub strategy: String,
    pub primary: String,
    pub fields: BTreeMap<String, String>,
}

impl RegulationForm {
    pub fn from_response(data: &Value) -> Self {
        Self {
            pid: yes(data, "pid"),
            schedule: yes(data, "schedule"),
            strategy: text(data, "strategy").to_owned(),
            primary: text(data, "primary_node_id").to_owned(),
            fields: REGULATION_FIELDS
                .into_iter()
                .map(|(key, _, scale)| {
                    (
                        key.to_owned(),
                        data[key]
                            .as_i64()
                            .map_or_else(String::new, |value| format_fixed(value, scale)),
                    )
                })
                .collect(),
        }
    }
}

pub struct SensorForm {
    pub id: String,
    pub name: String,
    pub room: bool,
    pub weight: String,
}

impl SensorForm {
    pub fn from_snapshot(sensor: &Value) -> Self {
        let id = text(sensor, "node_id");
        let name = text(sensor, "name");
        Self {
            id: id.into(),
            name: if name == id {
                String::new()
            } else {
                name.into()
            },
            room: yes(sensor, "room"),
            weight: sensor["weight"].as_i64().unwrap_or(1).to_string(),
        }
    }
}

pub fn text<'a>(value: &'a Value, key: &str) -> &'a str {
    value[key].as_str().unwrap_or_default()
}
pub fn yes(value: &Value, key: &str) -> bool {
    value[key].as_bool() == Some(true)
}
pub fn rows(value: &Value) -> &[Value] {
    value.as_array().map(Vec::as_slice).unwrap_or_default()
}
pub fn format_fixed(value: i64, scale: i64) -> String {
    if scale == 0 {
        return format!("{:02}:{:02}", value / 60, value % 60);
    }
    format!("{:.6}", value as f64 / scale as f64)
        .trim_end_matches('0')
        .trim_end_matches('.')
        .replace('.', ",")
}

impl Live {
    pub fn new(worker: Worker, offline: bool, configure: Value) -> Self {
        let now = Instant::now();
        let server_input = text(&configure, "server").to_owned();
        let local_input = text(&configure, "local").to_owned();
        Self {
            worker,
            offline,
            server: String::new(),
            local: String::new(),
            configured: false,
            server_input,
            local_input,
            signed_in: false,
            target: String::new(),
            choices: Vec::new(),
            snapshot: Value::Null,
            panel: None,
            confirmation: None,
            notice: None,
            feedback: None,
            link_error: None,
            history_error: None,
            claim: String::new(),
            clients: Vec::new(),
            heat: None,
            regulation: None,
            sensor: None,
            override_text: String::new(),
            journal: Value::Null,
            day_rows: Vec::new(),
            day_cursor: None,
            export_range: false,
            export_first: String::new(),
            export_last: String::new(),
            ota_status: Value::Null,
            ota_image: Value::Null,
            ota_progress: None,
            pending: (!offline).then_some(Request {
                action: "configure",
                args: configure,
            }),
            active: None,
            next_poll: now,
            next_panel: now,
            next_archive: now,
            next_sync: [now; 3],
            sync_index: 0,
            needs_choices: false,
            archive_dirty: true,
        }
    }

    pub fn online(&self) -> bool {
        yes(&self.snapshot, "online") && self.link_error.is_none()
    }
    pub fn full(&self) -> bool {
        yes(&self.snapshot, "full_api")
    }
    pub fn remote(&self) -> bool {
        self.configured && self.local.is_empty() && !self.server.is_empty()
    }
    pub fn heating(&self) -> &Value {
        &self.snapshot["telemetry"]["heating"]
    }
    pub fn satellites(&self) -> &[Value] {
        rows(&self.snapshot["telemetry"]["satellites"])
    }
    pub fn uploading(&self) -> bool {
        self.active == Some("ota_start")
    }
    pub fn active(&self) -> Option<&'static str> {
        self.active.filter(|action| !automatic(action))
    }

    pub fn refresh_archive(&mut self) {
        self.archive_dirty = true;
        self.next_archive = Instant::now();
    }

    pub fn interactive(&self) -> bool {
        self.pending.is_none()
            && !self.active.is_some_and(|action| !automatic(action))
            && self.confirmation.is_none()
    }

    pub fn request(&mut self, action: &'static str, mut args: Value) {
        if self.interactive() {
            if scoped(action) {
                args["controller"] = json!(self.target);
            }
            self.pending = Some(Request { action, args });
            self.feedback = None;
        }
    }

    pub fn confirm(
        &mut self,
        title: &'static str,
        detail: String,
        action: &'static str,
        args: Value,
    ) {
        if self.interactive() {
            self.confirmation = Some(Confirmation {
                title,
                detail,
                action,
                args,
            });
        }
    }

    pub fn select(&mut self, target: String) {
        if target == self.target {
            return;
        }
        self.target = target;
        self.snapshot = Value::Null;
        self.link_error = None;
        self.heat = None;
        self.regulation = None;
        self.sensor = None;
        self.journal = Value::Null;
        self.day_rows.clear();
        self.day_cursor = None;
        self.ota_status = Value::Null;
        self.ota_image = Value::Null;
        self.ota_progress = None;
        self.next_poll = Instant::now();
        self.next_sync = [self.next_poll; 3];
        self.next_panel = self.next_poll;
    }

    fn set_choices(&mut self, data: &Value) {
        self.choices = rows(data).to_vec();
        if self.choices.len() == 1 {
            let target = text(&self.choices[0], "id").to_owned();
            self.select(target);
        } else if !self
            .choices
            .iter()
            .any(|row| text(row, "id") == self.target)
        {
            self.select(String::new());
        }
    }

    fn send(&mut self, request: Request) {
        let action = request.action;
        if self.worker.tx.send(request).is_ok() {
            self.active = Some(action);
        }
    }

    fn background(&mut self) {
        if self.active.is_some() || self.confirmation.is_some() {
            return;
        }
        if let Some(request) = self.pending.take() {
            self.send(request);
            return;
        }
        let now = Instant::now();
        let args = json!({"controller": self.target});
        if self.needs_choices {
            self.needs_choices = false;
            self.send(Request {
                action: "controllers",
                args: json!({}),
            });
        } else if self.archive_dirty && now >= self.next_archive {
            self.next_archive = now + Duration::from_secs(8);
            self.archive_dirty = false;
            self.send(Request {
                action: "archive",
                args: json!({}),
            });
        } else if !self.target.is_empty() && now >= self.next_poll {
            self.send(Request {
                action: "poll",
                args,
            });
        } else if self.panel == Some(Panel::Day)
            && self.remote()
            && !self.target.is_empty()
            && let Some(cursor) = self.day_cursor
        {
            self.send(Request {
                action: "day",
                args: json!({"controller": self.target, "cursor": cursor}),
            });
        } else if now >= self.next_panel
            && self.panel == Some(Panel::Ota)
            && self.remote()
            && !self.target.is_empty()
        {
            self.next_panel = now + Duration::from_secs(2);
            self.send(Request {
                action: "ota_status",
                args,
            });
        } else if now >= self.next_panel
            && self.panel == Some(Panel::Journal)
            && self.online()
            && self.full()
        {
            self.next_panel = now + Duration::from_secs(2);
            self.send(Request {
                action: "transitions",
                args,
            });
        } else if now >= self.next_panel
            && self.panel == Some(Panel::Regulation)
            && self.online()
            && self.full()
            && self.regulation.is_none()
        {
            self.next_panel = now + Duration::from_secs(8);
            self.send(Request {
                action: "regulation",
                args,
            });
        } else if self.online() {
            for _ in 0..3 {
                self.sync_index = (self.sync_index + 1) % 3;
                let i = self.sync_index;
                if now >= self.next_sync[i] && (if i == 2 { self.remote() } else { self.full() }) {
                    self.next_sync[i] = now + Duration::from_secs(if i == 2 { 30 } else { 5 });
                    let resource = ["history", "events", "snapshots"][i];
                    self.send(Request {
                        action: "sync",
                        args: json!({"controller": self.target, "resource": resource, "index": i}),
                    });
                    break;
                }
            }
        }
    }
}

fn scoped(action: &str) -> bool {
    matches!(
        action,
        "poll"
            | "sync"
            | "day"
            | "heat_toggle"
            | "heat_save"
            | "regulation"
            | "regulation_save"
            | "sensor_save"
            | "override"
            | "transitions"
            | "ota_status"
            | "ota_prepare"
            | "ota_start"
    )
}

fn automatic(action: &str) -> bool {
    matches!(
        action,
        "archive" | "poll" | "sync" | "day" | "ota_status" | "transitions" | "regulation"
    )
}

impl Monitor {
    pub fn service(&mut self) {
        loop {
            match self.live.worker.rx.try_recv() {
                Ok(Event::Progress(sent, total)) => self.live.ota_progress = Some((sent, total)),
                Ok(Event::Archive(result)) => {
                    self.live.active = None;
                    self.replace_archive(result);
                }
                Ok(Event::Reply(request, result)) => {
                    self.live.active = None;
                    self.receive(request, result);
                }
                Err(TryRecvError::Disconnected) => {
                    self.live.active = None;
                    self.live.link_error = Some("Фоновая связь недоступна.".into());
                    return;
                }
                Err(TryRecvError::Empty) => break,
            }
        }
        self.live.background();
    }

    fn receive(&mut self, request: Request, result: Result<Value, String>) {
        let action = request.action;
        if scoped(action) && text(&request.args, "controller") != self.live.target {
            return;
        }
        if action == "poll" {
            self.live.next_poll =
                Instant::now() + Duration::from_secs(if self.live.remote() { 4 } else { 2 });
        }
        if action == "day" && request.args["cursor"].as_i64() != self.live.day_cursor {
            return;
        }
        let response = match result {
            Ok(value) => value,
            Err(error) => json!({"error": error}),
        };
        if let Some(error) = response["error"].as_str() {
            self.failed(action, error, text(&response, "code"));
            return;
        }
        let data = &response["data"];
        match action {
            "configure" => {
                self.live.configured = true;
                self.live.offline = false;
                self.live.server = text(data, "server").into();
                self.live.local = text(data, "local").into();
                if !self.live.server.is_empty() {
                    self.live.server_input.clone_from(&self.live.server);
                }
                if !self.live.local.is_empty() {
                    self.live.local_input.clone_from(&self.live.local);
                }
                self.live.signed_in = yes(data, "signed_in");
                self.live.notice = None;
                self.live.clients.clear();
                self.live.choices.clear();
                self.live.select(String::new());
                self.live.snapshot = Value::Null;
                self.live.select(self.live.local.clone());
                self.live.needs_choices = self.live.signed_in;
                self.live.archive_dirty = true;
                self.live.history_error = data["history_error"].as_str().map(str::to_owned);
            }
            "controllers" | "login" | "claim" => {
                self.live.notice = None;
                self.live.set_choices(data);
                self.live.signed_in = true;
                self.live.claim.clear();
            }
            "poll" => {
                self.update_sensor_names(rows(&data["telemetry"]["satellites"]));
                self.live.snapshot = data.clone();
                self.live.link_error = None;
                self.live.archive_dirty |= yes(data, "archive_changed");
                self.live.history_error = data["history_error"].as_str().map(str::to_owned);
                if yes(data, "online")
                    && self.live.heat.is_none()
                    && self.live.panel == Some(Panel::Heat)
                {
                    self.live.heat = Some(HeatForm::from_snapshot(self.live.heating()));
                }
            }
            "sync" => {
                self.live.archive_dirty |= yes(data, "changed");
                if yes(data, "more")
                    && let Some(index) = request.args["index"].as_u64()
                    && let Some(next) = self.live.next_sync.get_mut(index as usize)
                {
                    *next = Instant::now();
                }
            }
            "day" => {
                self.live
                    .day_rows
                    .extend(rows(&data["rows"]).iter().cloned());
                self.live.day_cursor = data["cursor"].as_i64().filter(|_| yes(data, "more"));
            }
            "clients" | "revoke" => {
                self.live.clients = rows(if action == "clients" {
                    data
                } else {
                    &data["clients"]
                })
                .to_vec();
                if action == "revoke" && !yes(data, "signed_in") {
                    self.live.signed_in = false;
                    self.live.choices.clear();
                    self.live.select(String::new());
                }
            }
            "heat_toggle" | "heat_save" | "override" => {
                if action != "override" {
                    self.live.heat = None;
                } else if data.get("override_centi_c").is_some() {
                    self.live.override_text = data["override_centi_c"]
                        .as_i64()
                        .map_or_else(String::new, |value| format_fixed(value, 100));
                } else if yes(&request.args, "clear") {
                    self.live.override_text.clear();
                }
                self.live.next_poll = Instant::now();
                self.live.feedback = Some(("Контроллер подтвердил команду.".into(), false));
            }
            "regulation" | "regulation_save" => {
                self.live.regulation = Some(RegulationForm::from_response(data));
                if action == "regulation_save" {
                    self.live.feedback = Some(("Настройки регулятора сохранены.".into(), false));
                }
            }
            "sensor_save" => {
                let sensors = rows(&data["satellites"]);
                self.update_sensor_names(sensors);
                self.live.snapshot["telemetry"]["satellites"] = data["satellites"].clone();
                let id = text(&request.args, "node_id");
                self.live.sensor = sensors
                    .iter()
                    .find(|row| text(row, "node_id") == id)
                    .map(SensorForm::from_snapshot);
                self.live.feedback = Some(("Спутник сохранён.".into(), false));
                self.live.next_poll = Instant::now();
            }
            "transitions" => self.live.journal = data.clone(),
            "ota_status" => self.live.ota_status = data.clone(),
            "ota_prepare" => self.live.ota_image = data.clone(),
            "ota_start" => {
                self.live.ota_status["job"] = data.clone();
                self.live.ota_progress = None;
                self.live.ota_image = Value::Null;
                self.live.next_panel = Instant::now();
            }
            "export" => {
                self.live.feedback = Some((
                    format!(
                        "Сохранено замеров {}, переключений {}.",
                        data["samples"], data["events"]
                    ),
                    false,
                ))
            }
            _ => {}
        }
    }

    fn failed(&mut self, action: &str, error: &str, code: &str) {
        if code == "invalid_client" {
            self.live.signed_in = false;
            self.live.choices.clear();
            self.live.select(String::new());
        }
        match action {
            "poll" => self.live.link_error = Some(error.into()),
            "sync" => self.live.history_error = Some(error.into()),
            "configure" | "controllers" => self.live.notice = Some((error.into(), true)),
            _ => {
                if action == "day" {
                    self.live.day_cursor = None;
                }
                if action.starts_with("ota_") && action != "ota_status" {
                    self.live.ota_progress = None;
                    self.live.ota_image = Value::Null;
                }
                self.live.feedback = Some((error.into(), true));
            }
        }
    }

    fn update_sensor_names(&mut self, sensors: &[Value]) {
        for sensor in sensors {
            let id = text(sensor, "node_id");
            let name = text(sensor, "name");
            if !id.is_empty() && !name.is_empty() && id != name {
                self.names.insert(id.to_uppercase(), name.into());
            }
        }
    }

    pub fn open_panel(&mut self, panel: Panel) {
        self.live.panel = Some(panel);
        self.live.feedback = None;
        self.live.next_panel = Instant::now();
        if panel == Panel::Heat {
            self.live.heat = Some(HeatForm::from_snapshot(self.live.heating()));
        }
        if panel == Panel::Regulation {
            self.live.regulation = None;
        }
        if panel == Panel::Day && self.live.day_rows.is_empty() {
            self.live.day_cursor = Some(0);
        }
        if panel == Panel::Export {
            let last = Local::now().timestamp_millis();
            let first = self.archive.bounds.map_or(last, |bounds| bounds.0);
            self.live.export_first = crate::local_time(first, "%d.%m.%Y %H:%M:%S");
            self.live.export_last = crate::local_time(last, "%d.%m.%Y %H:%M:%S");
        }
    }
}
