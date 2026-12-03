use eframe::egui::{self, Align2, FontId, Painter, Pos2, Rect, Sense, Shape, Stroke, pos2, vec2};

use crate::{MINUTE, Monitor, UNITS, archive::Point, color, local_time, series_color};

pub(crate) const SAMPLE_GAP_MS: i64 = 90_000;

struct Curve<'a> {
    sensor: usize,
    metric: usize,
    name: &'a str,
    id: &'a str,
    points: &'a [Point],
    low: f32,
    high: f32,
}

impl Curve<'_> {
    fn y(&self, rect: Rect, value: f32) -> f32 {
        rect.bottom() - rect.height() * (value - self.low) / (self.high - self.low)
    }
}

impl Monitor {
    pub fn show_chart(&mut self, ui: &mut egui::Ui) {
        let size = vec2(ui.available_width(), ui.available_height().max(220.0));
        let (response, painter) = ui.allocate_painter(size, Sense::drag());
        let panel = response.rect;
        painter.rect_filled(panel, 12, color(0x171d27));

        if response.drag_started() {
            self.drag_end = self.end;
        }
        let margins = self.margins();
        let scales = margins[0].max(margins[1]).max(1);
        let step = (panel.width() * 0.24 / scales as f32).min(62.0);
        let plot = Rect::from_min_max(
            panel.left_top() + vec2(15.0 + step * margins[0] as f32, 24.0),
            panel.right_bottom() - vec2(15.0 + step * margins[1] as f32, 43.0),
        );
        if let Some(delta) = response.total_drag_delta() {
            self.end =
                self.drag_end - (f64::from(delta.x / plot.width()) * self.period as f64) as i64;
            self.clamp_end();
        }

        let start = self.end - self.period;
        let x =
            |time| plot.left() + plot.width() * ((time - start) as f64 / self.period as f64) as f32;
        let graph = painter.with_clip_rect(plot);
        self.smoothing.update(&self.archive, start, self.end);
        draw_time_grid(&painter, plot, start, self.end, x);
        for relay in &self.archive.relays {
            if relay.end.unwrap_or(relay.start) < start || relay.start > self.end {
                continue;
            }
            let ink = color(if relay.on { 0x84ddba } else { 0xff9a91 });
            let left = x(relay.start);
            if let Some(end) = relay.end {
                graph.rect_filled(
                    Rect::from_min_max(pos2(left, plot.top()), pos2(x(end), plot.bottom())),
                    0,
                    ink.gamma_multiply(0.17),
                );
                if let Some(estimate) = relay.estimate {
                    graph.circle_stroke(
                        pos2(x(estimate), plot.bottom() - 7.0),
                        3.5,
                        Stroke::new(1.5_f32, ink),
                    );
                }
            } else {
                graph.vline(
                    left,
                    plot.y_range(),
                    Stroke::new(1.0_f32, ink.gamma_multiply(0.55)),
                );
                graph.circle_filled(pos2(left, plot.bottom() - 7.0), 3.0, ink);
            }
        }

        let mut counts = [0; 2];
        let curves = self.curves(start);
        for curve in &curves {
            let axis = counts[curve.metric];
            counts[curve.metric] += 1;
            draw_scale(&painter, plot, curve, step, axis);
            draw_curve(&graph, plot, curve, x);
            for (ink, points) in self.smoothing.curves(curve.id, curve.metric) {
                let stroke = Stroke::new(1.7_f32, color(ink));
                for run in points.chunk_by(|a, b| b.time - a.time <= SAMPLE_GAP_MS) {
                    let positions: Vec<_> = run
                        .iter()
                        .map(|point| pos2(x(point.time), curve.y(plot, point.value)))
                        .collect();
                    graph.extend(Shape::dashed_line(&positions, stroke, 3.0, 4.0));
                }
            }
        }
        if curves.is_empty() {
            painter.text(
                plot.center(),
                Align2::CENTER_CENTER,
                "Нет видимых замеров за этот период",
                FontId::proportional(14.0),
                color(0xa6b3c5),
            );
        }
        if let Some(pointer) = response.hover_pos().filter(|point| plot.contains(*point)) {
            let time = start
                + (f64::from((pointer.x - plot.left()) / plot.width()) * self.period as f64) as i64;
            let relay = self
                .archive
                .relays
                .iter()
                .filter(|relay| {
                    if let Some(end) = relay.end {
                        (x(relay.start)..=x(end)).contains(&pointer.x)
                            && pointer.y >= plot.bottom() - 24.0
                    } else {
                        (x(relay.start) - pointer.x).abs() < 5.0
                    }
                })
                .min_by_key(|relay| relay.estimate.unwrap_or(relay.start).abs_diff(time));
            if let Some(relay) = relay {
                let direction = if relay.on { "ВКЛ" } else { "ВЫКЛ" };
                response.clone().on_hover_ui(|ui| {
                    if let Some(end) = relay.end {
                        ui.strong(format!("Оценка {direction}"));
                        ui.label(format!(
                            "{} — {}",
                            local_time(relay.start, "%d.%m %H:%M:%S"),
                            local_time(end, "%d.%m %H:%M:%S")
                        ));
                        if let Some(estimate) = relay.estimate {
                            ui.label(format!("Около {}", local_time(estimate, "%H:%M:%S")));
                        }
                    } else {
                        ui.strong(format!("Запрос {direction}"));
                        ui.label(local_time(relay.start, "%d.%m.%Y %H:%M:%S"));
                        if !relay.reason.is_empty() {
                            ui.label(crate::panels::reason(&relay.reason));
                        }
                    }
                });
            } else {
                draw_cursor(&painter, plot, pointer, time, &curves);
            }
        }
    }

    fn margins(&self) -> [usize; 2] {
        let mut counts = [0; 2];
        for sensor in &self.archive.sensors {
            for (metric, points) in sensor.series.iter().enumerate() {
                if self.series_visible(&sensor.id, metric) && !points.is_empty() {
                    counts[metric] += 1;
                }
            }
        }
        counts
    }

    fn series_visible(&self, id: &str, metric: usize) -> bool {
        self.visible[metric] && !self.hidden.get(id).is_some_and(|hidden| hidden[metric])
    }

    fn curves(&self, start: i64) -> Vec<Curve<'_>> {
        let mut curves = Vec::new();
        for (sensor, node) in self.archive.sensors.iter().enumerate() {
            for (metric, points) in node.series.iter().enumerate() {
                if !self.series_visible(&node.id, metric) {
                    continue;
                }
                let first = points.partition_point(|point| point.time < start);
                let last = points.partition_point(|point| point.time <= self.end);
                let visible = &points[first..last];
                if visible.is_empty() {
                    continue;
                }
                let (low, high) = visible
                    .iter()
                    .chain(
                        self.smoothing
                            .curves(&node.id, metric)
                            .flat_map(|(_, points)| points),
                    )
                    .fold((f32::INFINITY, f32::NEG_INFINITY), |(low, high), point| {
                        (low.min(point.value), high.max(point.value))
                    });
                let margin = ((high - low) * 0.12).max(0.15);
                curves.push(Curve {
                    sensor,
                    metric,
                    name: self.names.get(&node.id).unwrap_or(&node.id),
                    id: &node.id,
                    points: visible,
                    low: low - margin,
                    high: high + margin,
                });
            }
        }
        curves
    }
}

fn draw_time_grid(painter: &Painter, plot: Rect, start: i64, end: i64, x: impl Fn(i64) -> f32) {
    let ink = color(0x9caabe);
    let width = i64::from((plot.width() / 120.0).clamp(3.0, 9.0) as u8);
    let minutes = [5, 10, 15, 30, 60, 120, 240, 480]
        .into_iter()
        .find(|value| *value * MINUTE >= (end - start) / width)
        .unwrap_or(480);
    let step = minutes * MINUTE;
    let first = start + (-start).rem_euclid(step);
    let mut stamp = first;
    while stamp <= end {
        let position = x(stamp);
        painter.vline(
            position,
            plot.y_range(),
            Stroke::new(1.0_f32, color(0x293345)),
        );
        painter.text(
            pos2(position, plot.bottom() + 8.0),
            Align2::CENTER_TOP,
            local_time(stamp, "%H:%M"),
            FontId::monospace(11.0),
            ink,
        );
        stamp += step;
    }
    painter.text(
        plot.right_bottom() + vec2(0.0, 25.0),
        Align2::RIGHT_TOP,
        local_time(end, "%d.%m.%Y"),
        FontId::proportional(11.0),
        ink,
    );
}

fn draw_scale(painter: &Painter, plot: Rect, curve: &Curve<'_>, step: f32, index: usize) {
    let ink = series_color(curve.sensor, curve.metric);
    let left = curve.metric == 0;
    let direction = if left { -1.0 } else { 1.0 };
    let edge = if left { plot.left() } else { plot.right() };
    let x = edge + direction * index as f32 * step;
    let align = if left {
        Align2::RIGHT_CENTER
    } else {
        Align2::LEFT_CENTER
    };
    painter.vline(
        x,
        plot.y_range(),
        Stroke::new(1.0_f32, ink.gamma_multiply(0.6)),
    );
    for i in 0..5 {
        let t = i as f32 * 0.22 + 0.06;
        let value = curve.low + (curve.high - curve.low) * t;
        let y = curve.y(plot, value);
        painter.hline(
            x.min(x + direction * 4.0)..=x.max(x + direction * 4.0),
            y,
            Stroke::new(1.0_f32, ink),
        );
        let label = format!("{value:.1} {}", UNITS[curve.metric]).replace('.', ",");
        painter.text(
            pos2(x + direction * 6.0, y),
            align,
            label,
            FontId::proportional(11.0),
            ink,
        );
    }
}

fn draw_curve(painter: &Painter, plot: Rect, curve: &Curve<'_>, x: impl Fn(i64) -> f32) {
    let ink = series_color(curve.sensor, curve.metric);
    let stroke = Stroke::new(1.65_f32, ink);
    for run in curve
        .points
        .chunk_by(|a, b| b.time - a.time <= SAMPLE_GAP_MS)
    {
        let positions: Vec<_> = run
            .iter()
            .map(|point| pos2(x(point.time), curve.y(plot, point.value)))
            .collect();
        if positions.len() == 1 {
            painter.circle_filled(positions[0], 2.0, ink);
        } else if curve.metric == 0 {
            painter.add(Shape::line(positions, stroke));
        } else {
            painter.extend(Shape::dashed_line(&positions, stroke, 5.0, 3.0));
        }
    }
    for pair in curve
        .points
        .windows(2)
        .filter(|pair| pair[1].time - pair[0].time > SAMPLE_GAP_MS)
    {
        let positions =
            [pair[0], pair[1]].map(|point| pos2(x(point.time), curve.y(plot, point.value)));
        painter.extend(Shape::dashed_line(
            &positions,
            Stroke::new(1.0_f32, ink.gamma_multiply(0.5)),
            2.0,
            3.0,
        ));
    }
}

fn draw_cursor(painter: &Painter, plot: Rect, pointer: Pos2, time: i64, curves: &[Curve<'_>]) {
    painter.vline(
        pointer.x,
        plot.y_range(),
        Stroke::new(1.0_f32, color(0x8798ad)),
    );
    let mut lines = vec![(local_time(time, "%d.%m.%Y %H:%M:%S"), color(0xe9f3ff))];
    for curve in curves {
        let index = curve.points.partition_point(|point| point.time < time);
        let nearest = [index.checked_sub(1), Some(index)]
            .into_iter()
            .flatten()
            .filter_map(|index| curve.points.get(index))
            .min_by_key(|point| point.time.abs_diff(time));
        if let Some(point) = nearest.filter(|point| point.time.abs_diff(time) <= 35_000) {
            let value = format!("{:.2}", point.value).replace('.', ",");
            lines.push((
                format!("{} · {value} {}", curve.name, UNITS[curve.metric]),
                series_color(curve.sensor, curve.metric),
            ));
        }
    }
    let labels: Vec<_> = lines
        .into_iter()
        .map(|(text, ink)| painter.layout_no_wrap(text, FontId::proportional(12.0), ink))
        .collect();
    let width = labels.iter().map(|text| text.size().x).fold(0.0, f32::max) + 18.0;
    let height = labels.len() as f32 * 18.0 + 8.0;
    let position = pos2(
        (pointer.x + 12.0).min(plot.right() - width),
        (pointer.y + 12.0).min(plot.bottom().max(plot.top() + height) - height),
    );
    painter.rect_filled(
        Rect::from_min_size(position, vec2(width, height)),
        7,
        color(0x222e40),
    );
    for (index, label) in labels.into_iter().enumerate() {
        painter.galley(
            position + vec2(9.0, 4.0 + index as f32 * 18.0),
            label,
            color(0xe9f3ff),
        );
    }
}
