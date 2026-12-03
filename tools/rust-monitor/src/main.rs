#![cfg_attr(all(windows, not(debug_assertions)), windows_subsystem = "windows")]

mod archive;
mod chart;
mod live;
mod panels;
mod smoothing;
mod worker;

use std::{collections::BTreeMap, env, ffi::OsString, path::PathBuf, time::Duration};

use archive::Archive;
use chrono::{Local, TimeZone};
use eframe::egui::{self, Color32, RichText};
use live::{Live, Panel, text};
use serde_json::json;

const MINUTE: i64 = 60_000;
const PERIODS: [(i64, &str); 7] = [
    (30, "30 мин"),
    (60, "1 ч"),
    (120, "2 ч"),
    (180, "3 ч"),
    (360, "6 ч"),
    (720, "12 ч"),
    (1440, "24 ч"),
];
const PALETTE: [[u32; 6]; 2] = [
    [0xffe119, 0xff568f, 0xff8b20, 0xee7bff, 0xffe2ba, 0xff9b8a],
    [0x40bcff, 0x59f36a, 0xa783ff, 0x22e7d2, 0x9baeff, 0xc7f87a],
];
const UNITS: [&str; 2] = ["°C", "%"];
const METRICS: [&str; 2] = ["Температура", "Влажность"];

fn color(hex: u32) -> Color32 {
    Color32::from_rgb((hex >> 16) as u8, (hex >> 8) as u8, hex as u8)
}

fn series_color(sensor: usize, metric: usize) -> Color32 {
    color(PALETTE[metric][sensor % PALETTE[metric].len()])
}

fn local_time(time: i64, format: &str) -> String {
    Local
        .timestamp_millis_opt(time)
        .single()
        .map_or_else(|| "—".to_owned(), |value| value.format(format).to_string())
}

#[derive(Default)]
struct Options {
    archive: Option<PathBuf>,
    names: BTreeMap<String, String>,
    check: bool,
    offline: bool,
    local: Option<String>,
    remote: Option<String>,
    python: Option<OsString>,
}

impl Options {
    fn parse() -> Result<Self, String> {
        let mut options = Self::default();
        let mut args = env::args_os().skip(1);
        while let Some(argument) = args.next() {
            let mut value = || {
                args.next()
                    .ok_or_else(|| format!("Не задано значение для {argument:?}"))
            };
            match argument.to_str() {
                Some("--archive") => options.archive = Some(PathBuf::from(value()?)),
                Some("--name") => {
                    let id = value()?.to_string_lossy().to_uppercase();
                    let name = value()?.to_string_lossy().into_owned();
                    options.names.insert(id, name);
                }
                Some("--check-archive") => options.check = true,
                Some("--archive-only") => options.offline = true,
                Some("--local") => {
                    options.local = Some(
                        value()?
                            .to_string_lossy()
                            .parse::<std::net::Ipv4Addr>()
                            .map_err(|_| "Укажите IPv4 для --local")?
                            .to_string(),
                    )
                }
                Some("--remote") => options.remote = Some(value()?.to_string_lossy().into_owned()),
                Some("--python") => options.python = Some(value()?),
                _ => return Err(format!("Неизвестный параметр {argument:?}")),
            }
        }
        if options.local.is_some() && options.remote.is_some() {
            return Err("Выберите только один способ подключения".into());
        }
        Ok(options)
    }
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let options = Options::parse()?;
    let path = options
        .archive
        .or_else(default_path)
        .ok_or("Укажите --archive с путём к SQLite")?;
    if options.check {
        let archive = Archive::load(&path)?;
        let points: usize = archive
            .sensors
            .iter()
            .flat_map(|sensor| &sensor.series)
            .map(Vec::len)
            .sum();
        println!(
            "{} спутников · {} значений · {} меток реле",
            archive.sensors.len(),
            points,
            archive.relays.len()
        );
        return Ok(());
    }
    let path = std::path::absolute(path)?;
    let worker = worker::Worker::spawn(
        path.clone(),
        options.python.unwrap_or_else(|| "python".into()),
    );
    let live = Live::new(
        worker,
        options.offline,
        json!({
            "archive": path, "local": options.local, "server": options.remote, "auto": true
        }),
    );
    let monitor = Monitor::new(path, options.names, live);
    let native = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_inner_size([1160.0, 710.0])
            .with_min_inner_size([820.0, 570.0])
            .with_maximized(true),
        ..Default::default()
    };
    eframe::run_native(
        "SmartHeat · Rust",
        native,
        Box::new(|context| {
            apply_theme(&context.egui_ctx);
            Ok(Box::new(monitor))
        }),
    )?;
    Ok(())
}

fn default_path() -> Option<PathBuf> {
    env::var_os("LOCALAPPDATA")
        .map(|directory| PathBuf::from(directory).join("SmartHeat/temperature-history.sqlite3"))
}

fn apply_theme(context: &egui::Context) {
    let mut visuals = egui::Visuals::dark();
    visuals.panel_fill = color(0x12161d);
    visuals.extreme_bg_color = color(0x11151c);
    visuals.window_fill = color(0x1b212c);
    visuals.widgets.inactive.weak_bg_fill = color(0x252e3d);
    visuals.widgets.hovered.weak_bg_fill = color(0x344256);
    visuals.selection.bg_fill = color(0x214e52);
    visuals.selection.stroke.color = color(0xa6f6e5);
    context.set_visuals(visuals);
    let mut style = (*context.style()).clone();
    style.spacing.item_spacing = egui::vec2(9.0, 8.0);
    style.spacing.button_padding = egui::vec2(10.0, 5.0);
    context.set_style(style);
}

struct Monitor {
    path: PathBuf,
    names: BTreeMap<String, String>,
    archive: Archive,
    visible: [bool; 2],
    hidden: BTreeMap<String, [bool; 2]>,
    period: i64,
    end: i64,
    drag_end: i64,
    error: Option<String>,
    live: Live,
    smoothing: smoothing::Smoothing,
}

impl Monitor {
    fn new(path: PathBuf, names: BTreeMap<String, String>, live: Live) -> Self {
        Self {
            path,
            names,
            archive: Archive::default(),
            visible: [true; 2],
            hidden: BTreeMap::new(),
            period: 180 * MINUTE,
            end: 0,
            drag_end: 0,
            error: None,
            live,
            smoothing: smoothing::Smoothing::default(),
        }
    }

    fn replace_archive(&mut self, result: Result<Archive, String>) {
        let latest = self
            .archive
            .bounds
            .is_none_or(|(_, latest)| self.end == latest);
        match result {
            Ok(archive) => {
                self.archive = archive;
                if latest {
                    self.latest();
                } else {
                    self.clamp_end();
                }
                self.smoothing.clear_cache();
                self.error = None;
            }
            Err(error) => self.error = Some(format!("Не удалось прочитать архив. {error}")),
        }
    }

    fn latest(&mut self) {
        self.end = self
            .archive
            .bounds
            .map_or_else(|| Local::now().timestamp_millis(), |(_, latest)| latest);
    }

    fn clamp_end(&mut self) {
        if let Some((first, last)) = self.archive.bounds {
            self.end = self.end.clamp((first + self.period).min(last), last);
        }
    }

    fn header(&mut self, ui: &mut egui::Ui) {
        ui.horizontal(|ui| {
            ui.label(
                RichText::new("SmartHeat")
                    .size(30.0)
                    .strong()
                    .color(color(0xe9f3ff)),
            );
            ui.separator();
            let (source, ink) = if self.live.online() {
                (
                    if self.live.remote() {
                        "В сети · Sova ID"
                    } else {
                        "В сети · локально"
                    },
                    0xa6f6e5,
                )
            } else if self.live.offline {
                ("Локальный архив", 0xa6b3c5)
            } else if self.live.remote() && !self.live.signed_in {
                ("Требуется вход", 0xffd18e)
            } else if self.live.target.is_empty() && self.live.configured {
                ("Выберите подключение", 0xffd18e)
            } else if !self.live.snapshot.is_null() || self.live.link_error.is_some() {
                ("Не в сети", 0xff9a91)
            } else {
                ("Подключение…", 0xa6b3c5)
            };
            ui.label(RichText::new(source).color(color(ink)));
            let controller = text(&self.live.snapshot, "name");
            if !controller.is_empty() {
                ui.label(controller);
            }
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                if ui
                    .button("Обновить архив")
                    .on_hover_text(self.path.display().to_string())
                    .clicked()
                {
                    self.live.refresh_archive();
                }
            });
        });
        self.toolbar(ui);
        ui.add_space(7.0);
        egui::ScrollArea::vertical()
            .id_salt("sensor-cards")
            .max_height(145.0)
            .show(ui, |ui| {
                ui.horizontal_wrapped(|ui| {
                    let satellites = self.live.satellites();
                    if !satellites.is_empty() {
                        let observed = self.live.snapshot["observed_ms"]
                            .as_i64()
                            .unwrap_or_default();
                        for (fallback, sensor) in satellites.iter().enumerate() {
                            let id = text(sensor, "node_id");
                            let index = self
                                .archive
                                .sensors
                                .iter()
                                .position(|node| node.id == id)
                                .unwrap_or(fallback);
                            let indicators = [
                                sensor["temperature_centi_c"].as_f64(),
                                sensor["humidity_centi_pct"].as_f64(),
                            ];
                            let age = sensor["age_ms"].as_i64().map(|age| {
                                age + (Local::now().timestamp_millis() - observed).max(0)
                            });
                            let sensor_state = match (self.live.online(), text(sensor, "status")) {
                                (false, _) => "Последние данные",
                                (_, "fresh") => "Замер",
                                (_, "stale") => "Данные устарели",
                                (_, "sensor_error") => "Ошибка датчика",
                                (_, "waiting") => "Ожидаем замер",
                                (_, status) => status,
                            };
                            let detail = age.map_or_else(
                                || sensor_state.to_owned(),
                                |age| format!("{sensor_state} · {} с назад", age / 1000),
                            );
                            self.card(
                                ui,
                                index,
                                id,
                                indicators.map(|value| value.map(|scaled| scaled / 100.0)),
                                &detail,
                            );
                        }
                    } else {
                        for (index, sensor) in self.archive.sensors.iter().enumerate() {
                            let values = std::array::from_fn(|metric| {
                                sensor.series[metric]
                                    .last()
                                    .map(|point| f64::from(point.value))
                            });
                            self.card(ui, index, &sensor.id, values, "Из архива");
                        }
                    }
                })
            });
    }

    fn card(
        &self,
        ui: &mut egui::Ui,
        index: usize,
        id: &str,
        values: [Option<f64>; 2],
        detail: &str,
    ) {
        egui::Frame::new()
            .fill(color(0x1b222e))
            .corner_radius(10)
            .inner_margin(10)
            .show(ui, |ui| {
                ui.vertical(|ui| {
                    ui.label(RichText::new(self.names.get(id).map_or(id, String::as_str)).strong())
                        .on_hover_text(id);
                    ui.horizontal(|ui| {
                        for (metric, point) in values.iter().enumerate() {
                            let value = point.map_or_else(
                                || "—".to_owned(),
                                |point| format!("{:.1} {}", point, UNITS[metric]),
                            );
                            ui.label(
                                RichText::new(value)
                                    .size(20.0)
                                    .color(series_color(index, metric)),
                            );
                        }
                    });
                    ui.small(RichText::new(detail).color(color(0xa6b3c5)));
                });
            });
    }

    fn controls(&mut self, ui: &mut egui::Ui) {
        ui.horizontal_wrapped(|ui| {
            for (metric, visible) in self.visible.iter_mut().enumerate() {
                ui.checkbox(visible, METRICS[metric]);
            }
            ui.separator();
            for (minutes, name) in PERIODS {
                if ui
                    .selectable_label(self.period == minutes * MINUTE, name)
                    .clicked()
                {
                    self.period = minutes * MINUTE;
                }
            }
            ui.separator();
            if ui
                .button("‹")
                .on_hover_text("На полпериода назад")
                .clicked()
            {
                self.end -= self.period / 2;
            }
            if ui
                .button("›")
                .on_hover_text("На полпериода вперёд")
                .clicked()
            {
                self.end += self.period / 2;
            }
            if ui.button("К последним").clicked() {
                self.latest();
            }
            if ui.button("Сглаживание…").clicked() {
                self.open_panel(Panel::Smoothing);
            }
        });
        self.clamp_end();
        ui.horizontal_wrapped(|ui| {
            for (index, sensor) in self.archive.sensors.iter().enumerate() {
                let name = self.names.get(&sensor.id).unwrap_or(&sensor.id);
                let hidden = self.hidden.entry(sensor.id.clone()).or_default();
                for metric in 0..2 {
                    if self.visible[metric] && !sensor.series[metric].is_empty() {
                        let label = RichText::new(format!("{name} · {}", UNITS[metric]))
                            .color(series_color(index, metric));
                        if ui.selectable_label(!hidden[metric], label).clicked() {
                            hidden[metric] = !hidden[metric];
                        }
                    }
                }
            }
            if !self.archive.relays.is_empty() {
                ui.label(RichText::new("● Запрос ВКЛ").color(color(0x84ddba)));
                ui.label(RichText::new("● Запрос ВЫКЛ").color(color(0xff9a91)));
                ui.label(RichText::new("▧ Оценка").color(color(0xa6b3c5)));
            }
        });
    }
}

impl eframe::App for Monitor {
    fn update(&mut self, context: &egui::Context, _frame: &mut eframe::Frame) {
        self.service();
        context.request_repaint_after(Duration::from_millis(200));
        if self.live.uploading() && context.input(|input| input.viewport().close_requested()) {
            context.send_viewport_cmd(egui::ViewportCommand::CancelClose);
        }
        egui::CentralPanel::default()
            .frame(egui::Frame::central_panel(&context.style()).inner_margin(20))
            .show(context, |ui| {
                self.header(ui);
                if let Some(error) = &self.error {
                    ui.colored_label(color(0xff9a91), error);
                }
                if let Some(error) = self
                    .live
                    .link_error
                    .as_ref()
                    .or(self.live.history_error.as_ref())
                {
                    ui.colored_label(color(0xffbc8e), error);
                }
                ui.add_space(12.0);
                ui.label(RichText::new("История датчиков").size(21.0).strong());
                self.controls(ui);
                self.show_chart(ui);
            });
        self.show_panels(context);
    }
}
