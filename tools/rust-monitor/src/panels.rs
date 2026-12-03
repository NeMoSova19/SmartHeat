use eframe::egui;
use serde_json::{Value, json};

use crate::{
    Monitor, color,
    live::{
        MODES, Panel, REGULATION_FIELDS, STRATEGIES, SensorForm, TEMPERATURE_FIELDS, TIMING_FIELDS,
        format_fixed, rows, text, yes,
    },
    local_time,
};

impl Panel {
    fn title(self) -> &'static str {
        match self {
            Self::Access => "Подключение",
            Self::Heat => "Отопление",
            Self::Regulation => "Регулятор и расписание",
            Self::Sensors => "Спутники",
            Self::Journal => "Журнал переходов",
            Self::Day => "История за сутки",
            Self::Ota => "Обновление ESP32",
            Self::Export => "Экспорт архива",
            Self::Smoothing => "Сглаживание",
        }
    }
}

impl Monitor {
    pub fn toolbar(&mut self, ui: &mut egui::Ui) {
        let online = self.live.online();
        let full = online && self.live.full();
        let heating = self.live.heating();
        let can_heat = online
            && heating["enabled"].is_boolean()
            && (self.live.remote() || heating["setpoint_centi_c"].is_number());
        let panels = [
            (Panel::Access, true),
            (Panel::Heat, can_heat),
            (Panel::Regulation, full),
            (Panel::Sensors, full),
            (Panel::Journal, true),
            (
                Panel::Ota,
                self.live.remote() && !self.live.target.is_empty(),
            ),
            (Panel::Export, true),
        ];
        ui.horizontal_wrapped(|ui| {
            for (panel, available) in panels {
                if ui
                    .add_enabled(
                        available && !self.live.uploading(),
                        egui::Button::new(panel.title()),
                    )
                    .clicked()
                {
                    self.open_panel(panel);
                }
            }
        });
        let heating = self.live.heating();
        if online && heating.is_object() {
            egui::Frame::new()
                .fill(color(0x1b222e))
                .corner_radius(8)
                .inner_margin(8)
                .show(ui, |ui| {
                    ui.horizontal_wrapped(|ui| {
                        let enabled = yes(heating, "enabled");
                        ui.colored_label(
                            color(if enabled { 0xa6f6e5 } else { 0xffd18e }),
                            if enabled {
                                "Автоматика включена"
                            } else {
                                "Автоматика выключена"
                            },
                        );
                        if let Some(setpoint) = heating["effective_setpoint_centi_c"]
                            .as_i64()
                            .or_else(|| heating["setpoint_centi_c"].as_i64())
                        {
                            ui.label(format!("Уставка {} °C", format_fixed(setpoint, 100)));
                        }
                        for (field, label) in [("requested", "Запрос"), ("relay_commanded", "Реле")]
                        {
                            if (field != "relay_commanded" || text(heating, "mode") == "relay_auto")
                                && let Some(on) = heating[field].as_bool()
                            {
                                ui.label(format!("{label} {}", on_off(on)));
                            }
                        }
                        let code = text(heating, "reason");
                        if !code.is_empty() {
                            ui.label(reason(code));
                            for (key, caption, show) in [
                                (
                                    "startup_delay_remaining_ms",
                                    "Пауза запуска",
                                    code != "startup_delay",
                                ),
                                (
                                    "minimum_off_remaining_ms",
                                    "Мин. ВЫКЛ",
                                    code == "minimum_off",
                                ),
                                (
                                    "minimum_on_remaining_ms",
                                    "До выключения",
                                    code == "minimum_on",
                                ),
                                ("maximum_on_remaining_ms", "До лимита ВКЛ", true),
                                (
                                    "startup_delay_remaining_ms",
                                    "Осталось",
                                    code == "startup_delay",
                                ),
                            ] {
                                if show && let Some(ms) = heating[key].as_i64().filter(|ms| *ms > 0)
                                {
                                    ui.small(format!("{caption} {} с", (ms + 999) / 1000));
                                }
                            }
                        }
                    });
                });
        }
    }

    pub fn show_panels(&mut self, context: &egui::Context) {
        if let Some(panel) = self.live.panel {
            let mut open = true;
            egui::Window::new(panel.title())
                .id(egui::Id::new("monitor-panel"))
                .default_width(if panel == Panel::Journal {
                    625.0
                } else {
                    490.0
                })
                .default_pos(egui::pos2(32.0, 115.0))
                .open(&mut open)
                .collapsible(false)
                .vscroll(true)
                .show(context, |ui| {
                    match panel {
                        Panel::Access => self.access(ui),
                        Panel::Heat => self.heat(ui),
                        Panel::Regulation => self.regulation(ui),
                        Panel::Sensors => self.sensors(ui),
                        Panel::Journal => self.journal(ui),
                        Panel::Day => self.day(ui),
                        Panel::Ota => self.ota(ui),
                        Panel::Export => self.export(ui),
                        Panel::Smoothing => self.smoothing.panel(ui, &self.archive, &self.names),
                    }
                    if let Some(action) = self.live.active() {
                        ui.horizontal(|ui| {
                            ui.spinner();
                            ui.label(match action {
                                "login" => "Завершите вход в браузере.",
                                "ota_start" => "Передаём образ и ждём подтверждения сервера.",
                                "export" => "Подготавливаем Excel.",
                                _ => "Ожидаем ответ.",
                            });
                        });
                    }
                    if let Some((message, error)) = &self.live.feedback {
                        ui.colored_label(color(if *error { 0xff9a91 } else { 0xa6f6e5 }), message);
                    }
                });
            if !open && !self.live.uploading() {
                self.live.panel = None;
            }
        }
        if let Some(confirmation) = self.live.confirmation.as_ref() {
            let mut accept = false;
            let mut cancel = false;
            let modal =
                egui::Modal::new(egui::Id::new("monitor-confirmation")).show(context, |ui| {
                    ui.set_width(390.0);
                    ui.heading(confirmation.title);
                    ui.label(&confirmation.detail);
                    ui.horizontal(|ui| {
                        accept = ui.button("Подтвердить").clicked();
                        cancel = ui.button("Отмена").clicked();
                    });
                });
            if accept {
                if let Some(confirmation) = self.live.confirmation.take() {
                    self.live.request(confirmation.action, confirmation.args);
                }
            } else if cancel || modal.should_close() {
                self.live.confirmation = None;
            }
        }
    }

    fn access(&mut self, ui: &mut egui::Ui) {
        if let Some((notice, error)) = &self.live.notice {
            ui.colored_label(color(if *error { 0xff9a91 } else { 0xa6f6e5 }), notice);
        }
        ui.add_enabled_ui(self.live.interactive(), |ui| {
            ui.horizontal(|ui| {
                ui.label("Сервер");
                ui.add(egui::TextEdit::singleline(&mut self.live.server_input)
                    .hint_text("HTTPS-адрес SmartHeat").desired_width(225.0));
                if ui.button("Подключить").clicked() {
                    self.live.request("configure", json!({
                        "archive": self.path, "server": self.live.server_input.trim(), "auto": true
                    }));
                }
            });
            ui.horizontal(|ui| {
                ui.label("IPv4 ESP32");
                ui.add(egui::TextEdit::singleline(&mut self.live.local_input).desired_width(140.0));
                if ui.add_enabled(!self.live.local_input.trim().is_empty(), egui::Button::new("Подключить по LAN")).clicked() {
                    self.live.request("configure", json!({
                        "archive": self.path, "local": self.live.local_input.trim()
                    }));
                }
            });
            if !self.live.remote() { return; }
            ui.separator();
            if !self.live.signed_in {
                if ui.button("Войти через Sova ID").clicked() { self.live.request("login", json!({})); }
                return;
            }
            let mut target = self.live.target.clone();
            ui.horizontal(|ui| {
                ui.label("Контроллер");
                let selected = self.live.choices.iter().find(|row| text(row, "id") == target)
                    .map_or("Выберите контроллер", |row| text(row, "name"));
                egui::ComboBox::from_id_salt("controller").selected_text(selected).show_ui(ui, |ui| {
                    for controller in &self.live.choices {
                        let label = format!("{} · {}", text(controller, "name"), if yes(controller, "online") { "в сети" } else { "не в сети" });
                        ui.selectable_value(&mut target, text(controller, "id").into(), label);
                    }
                });
                if ui.button("Обновить список").clicked() { self.live.request("controllers", json!({})); }
            });
            self.live.select(target);
            if ui.add_enabled(!self.live.target.is_empty(), egui::Button::new("История за сутки")).clicked() {
                self.open_panel(Panel::Day);
            }
            ui.horizontal_wrapped(|ui| {
                ui.add(egui::TextEdit::singleline(&mut self.live.claim).password(true).hint_text("Код привязки").desired_width(120.0));
                if ui.add_enabled(!self.live.claim.trim().is_empty(), egui::Button::new("Привязать")).clicked() {
                    let code = std::mem::take(&mut self.live.claim);
                    self.live.request("claim", json!({"code": code}));
                }
                if ui.button("Файл регистрации…").clicked()
                    && let Some(path) = rfd::FileDialog::new().add_filter("Профиль SmartHeat", &["json"]).pick_file() {
                    self.live.request("claim", json!({"path": path}));
                }
            });
            ui.separator();
            if ui.button("Обновить список клиентов").clicked() { self.live.request("clients", json!({})); }
            let mut revoke = None;
            for client in &self.live.clients {
                ui.horizontal_wrapped(|ui| {
                    let name = text(client, "name");
                    let current = yes(client, "current");
                    ui.label(name);
                    if current { ui.small("Текущий"); }
                    if let Some(seen) = client["seen_ms"].as_i64() {
                        ui.small(local_time(seen, "%d.%m.%Y %H:%M"));
                    }
                    if ui.button("Отозвать").clicked() {
                        let detail = if current {
                            format!("Доступ клиента «{name}» будет отозван. Для следующего подключения войдите через Sova ID.")
                        } else { format!("Клиент «{name}» потеряет доступ к контроллерам.") };
                        revoke = Some((detail, text(client, "id").to_owned()));
                    }
                });
            }
            if let Some((message, id)) = revoke {
                self.live.confirm("Отозвать доступ", message, "revoke", json!({"id": id}));
            }
        });
    }

    fn heat(&mut self, ui: &mut egui::Ui) {
        let available = self.live.interactive() && self.live.online();
        let current = self.live.heating();
        let enabled = current["enabled"].as_bool();
        let can_change_mode =
            self.live.full() && yes(current, "mode_selectable") && enabled == Some(false);
        let current_mode = text(current, "mode").to_owned();
        let can_configure = self.live.full()
            && current["setpoint_centi_c"].is_number()
            && current["hysteresis_centi_c"].is_number();
        ui.add_enabled_ui(available && enabled.is_some(), |ui| {
            if ui.button(if enabled == Some(true) { "Выключить автоматику" } else { "Включить автоматику…" }).clicked() {
                if enabled == Some(true) {
                    self.live.request("heat_toggle", json!({"enabled": false}));
                } else {
                    self.live.confirm("Включить автоматику", enable_message(&current_mode), "heat_toggle",
                        json!({"enabled": true, "confirmed": true}));
                }
            }
            if can_configure && let Some(form) = self.live.heat.as_mut() {
                ui.separator();
                ui.horizontal(|ui| {
                    ui.label("Режим");
                    ui.add_enabled_ui(can_change_mode, |ui| select_code(ui, "heat-mode", &mut form.mode, &MODES));
                });
                egui::Grid::new("heat-fields").show(ui, |ui| {
                    for (key, label) in TEMPERATURE_FIELDS.into_iter().chain(TIMING_FIELDS) {
                        if let Some(value) = form.fields.get_mut(key) { line(ui, label, value); }
                    }
                });
                ui.checkbox(&mut form.enabled, "Автоматика включена");
                if ui.button("Применить").clicked() {
                    let enable = form.enabled && enabled == Some(false);
                    let args = json!({"enabled": form.enabled, "fields": form.fields, "mode": form.mode, "confirmed": enable});
                    if enable {
                        self.live.confirm("Применить настройки и включить автоматику", enable_message(&current_mode), "heat_save", args);
                    } else { self.live.request("heat_save", args); }
                }
            }
            ui.separator();
            ui.horizontal_wrapped(|ui| {
                ui.label("Временная уставка, °C");
                ui.add(egui::TextEdit::singleline(&mut self.live.override_text).desired_width(65.0));
                if ui.button("Задать").clicked() {
                    self.live.request("override", json!({"text": self.live.override_text}));
                }
                if ui.button("Сбросить").clicked() {
                    self.live.request("override", json!({"clear": true}));
                }
            });
        });
    }

    fn regulation(&mut self, ui: &mut egui::Ui) {
        let available = self.live.interactive() && self.live.online();
        let rooms: Vec<_> = self
            .live
            .satellites()
            .iter()
            .filter(|row| yes(row, "room"))
            .map(|row| {
                let id = text(row, "node_id");
                (
                    id.to_owned(),
                    self.names.get(id).map_or(id, String::as_str).to_owned(),
                )
            })
            .collect();
        let Some(form) = self.live.regulation.as_mut() else {
            ui.label("Ожидаем настройки контроллера.");
            return;
        };
        let mut save = None;
        ui.add_enabled_ui(available, |ui| {
            ui.checkbox(&mut form.pid, "Регулятор PID");
            ui.checkbox(&mut form.schedule, "Дневное и ночное расписание");
            egui::Grid::new("regulation-fields").show(ui, |ui| {
                ui.label("Выбор температуры");
                select_code(ui, "strategy", &mut form.strategy, &STRATEGIES);
                ui.end_row();
                ui.label("Главный датчик");
                let name = rooms.iter().find(|(id, _)| id == &form.primary).map_or("Автоматически", |(_, name)| name);
                egui::ComboBox::from_id_salt("primary").selected_text(name).show_ui(ui, |ui| {
                    ui.selectable_value(&mut form.primary, String::new(), "Автоматически");
                    for (id, name) in rooms { ui.selectable_value(&mut form.primary, id, name); }
                });
                ui.end_row();
                for (key, label, _) in REGULATION_FIELDS {
                    if let Some(value) = form.fields.get_mut(key) { line(ui, label, value); }
                }
            });
            if ui.button("Применить…").clicked() {
                save = Some(json!({"pid": form.pid, "strategy": form.strategy, "primary_node_id": form.primary,
                                   "schedule": form.schedule, "fields": form.fields, "confirmed": true}));
            }
        });
        if let Some(args) = save {
            self.live.confirm(
                "Сохранить настройки регулятора",
                "Новые параметры будут применены к управлению отоплением.".into(),
                "regulation_save",
                args,
            );
        }
    }

    fn sensors(&mut self, ui: &mut egui::Ui) {
        let available = self.live.online() && self.live.interactive();
        let mut id = self
            .live
            .sensor
            .as_ref()
            .map_or_else(String::new, |form| form.id.clone());
        let mut save = None;
        ui.add_enabled_ui(available, |ui| {
            let sensors = self.live.satellites();
            if sensors.is_empty() { ui.label("На контроллере пока нет зарегистрированных спутников."); }
            let selected = self.names.get(&id).map_or(if id.is_empty() { "Выберите спутник" } else { &id }, String::as_str);
            egui::ComboBox::from_id_salt("satellite").selected_text(selected).show_ui(ui, |ui| {
                for sensor in sensors {
                    let node = text(sensor, "node_id");
                    ui.selectable_value(&mut id, node.to_owned(), self.names.get(node).map_or(node, String::as_str));
                }
            });
            if self.live.sensor.as_ref().is_none_or(|form| form.id != id) {
                self.live.sensor = self.live.satellites().iter().find(|row| text(row, "node_id") == id).map(SensorForm::from_snapshot);
            }
            if let Some(form) = self.live.sensor.as_mut() {
                egui::Grid::new("sensor-fields").show(ui, |ui| {
                    line(ui, "Имя", &mut form.name);
                    line(ui, "Вес", &mut form.weight);
                });
                ui.checkbox(&mut form.room, "Участвует в регулировании");
                if ui.button("Сохранить").clicked() {
                    save = Some(json!({"node_id": form.id, "name": form.name, "weight": form.weight, "room": form.room}));
                }
            }
        });
        if let Some(args) = save {
            self.live.request("sensor_save", args);
        }
    }

    fn journal(&mut self, ui: &mut egui::Ui) {
        if !self.live.online() || !self.live.full() {
            ui.label("Журнал контроллера доступен при подключении к полной прошивке.");
        }
        let live_rows = rows(&self.live.journal["rows"]);
        if !live_rows.is_empty() {
            ui.label(text(&self.live.journal, "mode"));
            egui::ScrollArea::vertical()
                .id_salt("transitions")
                .max_height(240.0)
                .show(ui, |ui| {
                    egui::Grid::new("journal-rows")
                        .striped(true)
                        .show(ui, |ui| {
                            for label in ["Время", "Запрос", "Температура", "Причина"]
                            {
                                ui.strong(label);
                            }
                            ui.end_row();
                            for row in live_rows {
                                ui.label(stamp(row, "occurred_ms"));
                                let on = yes(row, "requested");
                                ui.colored_label(relay_color(on), on_off(on));
                                let temperature = row["temperature_centi_c"]
                                    .as_i64()
                                    .map_or("—".into(), |value| {
                                        format!("{} °C", format_fixed(value, 100))
                                    });
                                ui.label(if text(row, "temperature_status") == "stale" {
                                    format!("{temperature} (устар.)")
                                } else {
                                    temperature
                                });
                                ui.label(reason(text(row, "reason")));
                                ui.end_row();
                            }
                        });
                });
        }
        ui.separator();
        ui.strong("Запросы реле в архиве");
        if self.archive.relays.is_empty() {
            ui.label("В архиве пока нет событий.");
        }
        egui::ScrollArea::vertical()
            .id_salt("archive-relays")
            .max_height(230.0)
            .show_rows(ui, 23.0, self.archive.relays.len(), |ui, range| {
                for i in range {
                    let relay = &self.archive.relays[self.archive.relays.len() - 1 - i];
                    ui.horizontal(|ui| {
                        let start = local_time(relay.start, "%d.%m.%Y %H:%M:%S");
                        ui.monospace(if let Some(end) = relay.end {
                            format!("{start} — {}", local_time(end, "%H:%M:%S"))
                        } else {
                            start
                        });
                        ui.colored_label(relay_color(relay.on), on_off(relay.on));
                        if relay.end.is_some() {
                            ui.small(relay.estimate.map_or("Оценка".into(), |time| {
                                format!("Оценка около {}", local_time(time, "%H:%M:%S"))
                            }));
                        }
                    });
                }
            });
    }

    fn ota(&mut self, ui: &mut egui::Ui) {
        let status = &self.live.ota_status;
        let device = &status["device"];
        let job = &status["job"];
        let phase = text(job, "phase");
        let busy = matches!(
            phase,
            "staging" | "starting" | "downloading" | "installing" | "restarting"
        );
        if !device.is_null() {
            ui.label(format!(
                "Прошивка {} · {}",
                text(device, "version"),
                text(device, "slot")
            ));
        }
        let description = match (text(job, "error"), phase) {
            ("ota_invalid_signature", _) => "Подпись не подходит этому контроллеру.",
            ("ota_hash_mismatch", _) => "Хеш загруженного образа не совпал.",
            ("ota_download_failed", _) => "ESP32 не удалось получить образ по HTTPS.",
            ("ota_write_failed", _) => "ESP32 не удалось записать образ.",
            (_, "staging") => "Образ загружается на сервер.",
            (_, "starting") => "Ожидаем ответ ESP32.",
            (_, "downloading") => "ESP32 загружает образ.",
            (_, "installing") => "ESP32 устанавливает образ.",
            (_, "restarting") => "Ожидаем перезапуск и самопроверку.",
            (_, "installed") => "ESP32 подтвердила новый образ.",
            (_, "failed") => "Обновление завершилось ошибкой.",
            (_, "expired") => "Время загрузки истекло.",
            (_, "unconfirmed") => "Образ не подтверждён. Проверьте текущую версию.",
            _ if status.is_null() => "Получаем состояние обновления.",
            _ if !yes(status, "online") => "Контроллер не на связи.",
            _ if device.is_null() => "Прошивка не сообщает о поддержке удалённого OTA.",
            _ => "Выберите подписанный образ ESP32.",
        };
        ui.label(description);
        if let Some((sent, total)) = self
            .live
            .ota_progress
            .or_else(|| job["uploaded"].as_u64().zip(job["size"].as_u64()))
        {
            ui.add(
                egui::ProgressBar::new((sent as f32 / total.max(1) as f32).min(1.0))
                    .text(format!("{sent} / {total} Б")),
            );
        }
        let ready = self.live.interactive()
            && self.live.online()
            && yes(status, "online")
            && yes(device, "ready")
            && !busy;
        if ui
            .add_enabled(ready, egui::Button::new("Выбрать образ .bin…"))
            .clicked()
            && let Some(path) = rfd::FileDialog::new()
                .add_filter("Подписанный образ ESP32", &["bin"])
                .pick_file()
        {
            self.live.ota_image = Value::Null;
            self.live.request("ota_prepare", json!({"path": path}));
        }
        if !self.live.ota_image.is_null() {
            ui.label(format!(
                "{} · {} Б",
                text(&self.live.ota_image, "file"),
                self.live.ota_image["size"]
            ));
            ui.small(format!("SHA-256 {}", text(&self.live.ota_image, "sha256")));
            if ui
                .add_enabled(ready, egui::Button::new("Установить…"))
                .clicked()
            {
                self.live.confirm("Обновить ESP32",
                    "Реле будет выключено на время обновления. После перезапуска автоматику нужно включить вручную.".into(),
                    "ota_start", json!({"confirmed": true}));
            }
        }
    }

    fn day(&mut self, ui: &mut egui::Ui) {
        ui.horizontal(|ui| {
            if ui
                .add_enabled(
                    self.live.day_cursor.is_none(),
                    egui::Button::new("Обновить"),
                )
                .clicked()
            {
                self.live.day_rows.clear();
                self.live.day_cursor = Some(0);
                self.live.feedback = None;
            }
            if self.live.day_cursor.is_some() {
                ui.spinner();
                ui.label("Читаем снимки сервера.");
            } else if self.live.day_rows.is_empty() {
                ui.label("За последние сутки снимков нет.");
            }
        });
        egui::Grid::new("day-header")
            .min_col_width(105.0)
            .show(ui, |ui| {
                for label in ["Получено", "Спутник", "Темп., °C", "Влажность, %"]
                {
                    ui.strong(label);
                }
                ui.end_row();
            });
        egui::ScrollArea::vertical()
            .id_salt("day-records")
            .max_height(380.0)
            .show_rows(ui, 21.0, self.live.day_rows.len(), |ui, range| {
                egui::Grid::new("day-rows")
                    .striped(true)
                    .min_col_width(105.0)
                    .start_row(range.start)
                    .show(ui, |ui| {
                        for index in range {
                            let row = &self.live.day_rows[self.live.day_rows.len() - 1 - index];
                            let id = row[1].as_str().unwrap_or_default();
                            let name = row[2].as_str().filter(|name| *name != id);
                            ui.monospace(
                                row[0]
                                    .as_i64()
                                    .map_or("—".into(), |ms| local_time(ms, "%d.%m %H:%M:%S")),
                            );
                            ui.label(
                                name.or_else(|| self.names.get(id).map(String::as_str))
                                    .unwrap_or(id),
                            );
                            for item in [&row[3], &row[4]] {
                                ui.label(
                                    item.as_i64()
                                        .map_or("—".into(), |value| format_fixed(value, 100)),
                                );
                            }
                            ui.end_row();
                        }
                    });
            });
    }

    fn export(&mut self, ui: &mut egui::Ui) {
        ui.add_enabled_ui(self.live.interactive(), |ui| {
            ui.checkbox(&mut self.live.export_range, "Только выбранный период");
            if self.live.export_range {
                egui::Grid::new("export-fields").show(ui, |ui| {
                    line(ui, "Начало", &mut self.live.export_first);
                    line(ui, "Окончание", &mut self.live.export_last);
                });
                ui.small("ДД.ММ.ГГГГ ЧЧ:ММ:СС");
            }
            if ui.button("Сохранить Excel…").clicked() && let Some(path) = rfd::FileDialog::new()
                .add_filter("Книга Excel", &["xlsx"]).set_file_name("SmartHeat.xlsx").save_file() {
                let path = if path.extension().is_none() { path.with_extension("xlsx") } else { path };
                self.live.request("export", json!({"archive": self.path, "path": path, "names": self.names,
                    "range": self.live.export_range, "first": self.live.export_first, "last": self.live.export_last}));
            }
        });
    }
}

fn line(ui: &mut egui::Ui, label: &str, value: &mut String) {
    ui.label(label);
    ui.add(egui::TextEdit::singleline(value).desired_width(170.0));
    ui.end_row();
}

fn select_code(ui: &mut egui::Ui, id: &str, value: &mut String, options: &[(&str, &str)]) {
    let selected = options
        .iter()
        .find(|(code, _)| *code == value)
        .map_or("—", |(_, name)| name);
    egui::ComboBox::from_id_salt(id)
        .selected_text(selected)
        .show_ui(ui, |ui| {
            for &(code, name) in options {
                ui.selectable_value(value, code.into(), name);
            }
        });
}

fn enable_message(mode: &str) -> String {
    if mode == "simulation" {
        "Автоматика запустится в режиме симуляции.".into()
    } else {
        "Контроллер сможет включить реле котла по сигналу автоматики.".into()
    }
}

fn stamp(data: &Value, key: &str) -> String {
    data[key]
        .as_i64()
        .map_or("—".into(), |ms| local_time(ms, "%d.%m.%Y %H:%M:%S"))
}

fn on_off(on: bool) -> &'static str {
    if on { "ВКЛ" } else { "ВЫКЛ" }
}

fn relay_color(on: bool) -> egui::Color32 {
    color(if on { 0x84ddba } else { 0xff9a91 })
}

pub(crate) fn reason(code: &str) -> &str {
    match code {
        "unconfigured" => "Комнатный датчик не настроен",
        "disabled" => "Автоматика выключена",
        "waiting_for_sample" => "Ожидание комнатного датчика",
        "sensor_error" => "Ошибка комнатного датчика",
        "stale" => "Данные комнатного датчика устарели",
        "setpoint_met" => "Уставка достигнута",
        "hysteresis" => "Температура в пределах гистерезиса",
        "startup_delay" => "Пауза после запуска",
        "minimum_off" => "Минимальная пауза",
        "minimum_on" => "Уставка достигнута",
        "maximum_on" => "Достигнут лимит времени ВКЛ",
        "below_setpoint" => "Температура ниже уставки",
        "pid_pulse" => "Импульс PID",
        "pid_idle" => "Пауза между импульсами PID",
        "maintenance" => "Обслуживание контроллера",
        _ => code,
    }
}
