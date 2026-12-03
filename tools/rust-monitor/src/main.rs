#![cfg_attr(all(windows, not(debug_assertions)), windows_subsystem = "windows")]

mod archive;
mod chart;

use std::{collections::BTreeMap, env, path::PathBuf};

use archive::Archive;
use chrono::{Local, TimeZone};
use eframe::egui::{self, Color32, RichText};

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
                _ => return Err(format!("Неизвестный параметр {argument:?}")),
            }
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
    let mut monitor = Monitor::new(path, options.names);
    monitor.reload();
    let native = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_inner_size([1160.0, 710.0])
            .with_min_inner_size([820.0, 570.0]),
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
}

impl Monitor {
    fn new(path: PathBuf, names: BTreeMap<String, String>) -> Self {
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
        }
    }

    fn reload(&mut self) {
        match Archive::load(&self.path) {
            Ok(archive) => {
                self.archive = archive;
                self.latest();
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
            ui.label(RichText::new("Локальный архив").color(color(0xa6f6e5)));
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                if ui
                    .button("Обновить архив")
                    .on_hover_text(self.path.display().to_string())
                    .clicked()
                {
                    self.reload();
                }
            });
        });
        ui.add_space(7.0);
        ui.horizontal_wrapped(|ui| {
            for (index, sensor) in self.archive.sensors.iter().enumerate() {
                egui::Frame::new()
                    .fill(color(0x1b222e))
                    .corner_radius(10)
                    .inner_margin(10)
                    .show(ui, |ui| {
                        ui.vertical(|ui| {
                            ui.label(
                                RichText::new(self.names.get(&sensor.id).unwrap_or(&sensor.id))
                                    .strong(),
                            )
                            .on_hover_text(&sensor.id);
                            ui.horizontal(|ui| {
                                for (metric, points) in sensor.series.iter().enumerate() {
                                    let value = points.last().map_or_else(
                                        || "—".to_owned(),
                                        |point| format!("{:.1} {}", point.value, UNITS[metric]),
                                    );
                                    ui.label(
                                        RichText::new(value)
                                            .size(20.0)
                                            .color(series_color(index, metric)),
                                    );
                                }
                            });
                        });
                    });
            }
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
        egui::CentralPanel::default()
            .frame(egui::Frame::central_panel(&context.style()).inner_margin(20))
            .show(context, |ui| {
                self.header(ui);
                if let Some(error) = &self.error {
                    ui.colored_label(color(0xff9a91), error);
                }
                ui.add_space(12.0);
                ui.label(RichText::new("История датчиков").size(21.0).strong());
                self.controls(ui);
                self.show_chart(ui);
            });
    }
}
