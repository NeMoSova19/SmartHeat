use std::collections::BTreeMap;

use eframe::egui;

use crate::{Archive, METRICS, MINUTE, archive::Point, chart::SAMPLE_GAP_MS, color, series_color};

const METHODS: [(&str, f64, u32); 5] = [
    ("Среднее", 5.0, 0x9fe5dc),
    ("Медиана", 5.0, 0xfff69e),
    ("Гаусс", 5.0, 0xb9c6ff),
    ("Линейная регрессия", 5.0, 0xffb5e3),
    ("Хэмпел", 5.0, 0xeaebf2),
];

type Settings = [[Option<i64>; 5]; 2];
type Curves = [[Vec<Point>; 5]; 2];

#[derive(Default)]
pub struct Smoothing {
    settings: BTreeMap<String, Settings>,
    cached: BTreeMap<String, Curves>,
    range: Option<(i64, i64)>,
}

impl Smoothing {
    pub fn clear_cache(&mut self) {
        self.range = None;
    }

    pub fn panel(
        &mut self,
        ui: &mut egui::Ui,
        archive: &Archive,
        names: &BTreeMap<String, String>,
    ) {
        if archive.sensors.is_empty() {
            ui.label("Сглаживание станет доступно после получения замеров.");
        }
        let mut changed = false;
        for (sensor_index, sensor) in archive.sensors.iter().enumerate() {
            let settings = self.settings.entry(sensor.id.clone()).or_default();
            let name = names.get(&sensor.id).unwrap_or(&sensor.id);
            ui.collapsing(name, |ui| {
                for (metric, _) in sensor
                    .series
                    .iter()
                    .enumerate()
                    .filter(|(_, series)| !series.is_empty())
                {
                    ui.colored_label(series_color(sensor_index, metric), METRICS[metric]);
                    egui::Grid::new(("smoothing", &sensor.id, metric)).show(ui, |ui| {
                        for (method, (name, default, ink)) in METHODS.into_iter().enumerate() {
                            let setting = &mut settings[metric][method];
                            let mut enabled = setting.is_some();
                            let mut minutes =
                                setting.map_or(default, |ms| ms as f64 / MINUTE as f64);
                            ui.colored_label(color(ink), name);
                            changed |= ui.checkbox(&mut enabled, "").changed();
                            changed |= ui
                                .add_enabled(
                                    enabled,
                                    egui::DragValue::new(&mut minutes)
                                        .range(0.5..=120.0)
                                        .speed(0.5)
                                        .suffix(" мин"),
                                )
                                .changed();
                            *setting = enabled.then(|| (minutes * MINUTE as f64).round() as i64);
                            ui.end_row();
                        }
                    });
                }
            });
        }
        if changed {
            self.clear_cache();
        }
    }

    pub fn update(&mut self, archive: &Archive, start: i64, end: i64) {
        if self.range == Some((start, end)) {
            return;
        }
        self.cached.clear();
        self.range = Some((start, end));
        for sensor in &archive.sensors {
            let Some(settings) = self.settings.get(&sensor.id) else {
                continue;
            };
            if settings.iter().flatten().all(Option::is_none) {
                continue;
            }
            let curves = std::array::from_fn(|metric| {
                std::array::from_fn(|method| {
                    let Some(window) = settings[metric][method] else {
                        return Vec::new();
                    };
                    let points = &sensor.series[metric];
                    let first = points.partition_point(|point| point.time < start - window);
                    let last = points.partition_point(|point| point.time <= end);
                    smooth(&points[first..last], start, window, method)
                })
            });
            self.cached.insert(sensor.id.clone(), curves);
        }
    }

    pub fn curves(&self, id: &str, metric: usize) -> impl Iterator<Item = (u32, &[Point])> {
        self.cached.get(id).into_iter().flat_map(move |curves| {
            METHODS
                .iter()
                .zip(&curves[metric])
                .filter_map(|(&(_, _, ink), points)| {
                    (!points.is_empty()).then_some((ink, points.as_slice()))
                })
        })
    }
}

fn smooth(points: &[Point], start: i64, window: i64, method: usize) -> Vec<Point> {
    let mut output = Vec::new();
    let mut scratch = Vec::new();
    for run in points.chunk_by(|a, b| b.time - a.time <= SAMPLE_GAP_MS) {
        let mut first = 0;
        let mut sum = 0.0;
        for (index, point) in run.iter().enumerate() {
            sum += f64::from(point.value);
            while run[first].time < point.time - window {
                sum -= f64::from(run[first].value);
                first += 1;
            }
            if point.time < start {
                continue;
            }
            let samples = &run[first..=index];
            let value = match method {
                0 => (sum / samples.len() as f64) as f32,
                1 => {
                    scratch.clear();
                    scratch.extend(samples.iter().map(|sample| sample.value));
                    median(&mut scratch)
                }
                2 => {
                    let (num, den) = samples.iter().fold((0.0, 0.0), |(num, den), sample| {
                        let age = (point.time - sample.time) as f64 * 3.0 / window as f64;
                        let weight = (-0.5 * age * age).exp();
                        (num + f64::from(sample.value) * weight, den + weight)
                    });
                    (num / den) as f32
                }
                3 => intercept(samples, point.time),
                4 if samples.len() >= 5 => {
                    scratch.clear();
                    scratch.extend(samples.iter().map(|sample| sample.value));
                    let center = median(&mut scratch);
                    for value in &mut scratch {
                        *value = (*value - center).abs();
                    }
                    if (point.value - center).abs() > 3.0 * 1.4826 * median(&mut scratch) {
                        center
                    } else {
                        point.value
                    }
                }
                _ => point.value,
            };
            output.push(Point {
                time: point.time,
                value,
            });
        }
    }
    output
}

fn median(values: &mut [f32]) -> f32 {
    let count = values.len();
    let (left, center, _) = values.select_nth_unstable_by(count / 2, f32::total_cmp);
    if count.is_multiple_of(2) {
        (*center + left.iter().copied().fold(f32::NEG_INFINITY, f32::max)) / 2.0
    } else {
        *center
    }
}

fn intercept(points: &[Point], time: i64) -> f32 {
    let (x, y, xx, xy) = points
        .iter()
        .fold((0.0, 0.0, 0.0, 0.0), |(x, y, xx, xy), point| {
            let offset = (point.time - time) as f64 / MINUTE as f64;
            let value = f64::from(point.value);
            (
                x + offset,
                y + value,
                xx + offset * offset,
                xy + offset * value,
            )
        });
    let count = points.len() as f64;
    let variance = count * xx - x * x;
    if variance <= f64::EPSILON {
        return (y / count) as f32;
    }
    let slope = (count * xy - x * y) / variance;
    ((y - slope * x) / count) as f32
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn uses_preceding_samples_and_resets_after_gap() {
        let points = [
            Point {
                time: 0,
                value: 10.0,
            },
            Point {
                time: MINUTE,
                value: 14.0,
            },
            Point {
                time: 4 * MINUTE,
                value: 27.0,
            },
        ];
        let values = smooth(&points, MINUTE, 5 * MINUTE, 0);
        assert_eq!(
            values.iter().map(|point| point.value).collect::<Vec<_>>(),
            vec![12.0, 27.0]
        );
    }
}
