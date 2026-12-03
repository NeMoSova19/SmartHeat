use std::{collections::BTreeMap, path::Path, time::Duration};

use rusqlite::{Connection, OpenFlags, Result};

#[derive(Clone, Copy)]
pub struct Point {
    pub time: i64,
    pub value: f32,
}

pub struct Sensor {
    pub id: String,
    pub series: [Vec<Point>; 2],
}

pub struct Relay {
    pub start: i64,
    pub end: Option<i64>,
    pub estimate: Option<i64>,
    pub on: bool,
    pub reason: String,
}

#[derive(Default)]
pub struct Archive {
    pub sensors: Vec<Sensor>,
    pub relays: Vec<Relay>,
    pub bounds: Option<(i64, i64)>,
}

impl Archive {
    pub fn load(path: &Path) -> Result<Self> {
        let mut connection = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
        connection.busy_timeout(Duration::from_millis(750))?;
        let snapshot = connection.transaction()?;
        Self::read(&snapshot)
    }

    fn read(connection: &Connection) -> Result<Self> {
        let latest: Option<i64> =
            connection.query_row("SELECT MAX(received_ms) FROM temperatures", [], |row| {
                row.get(0)
            })?;
        let has_humidity: bool = connection.query_row(
            "SELECT EXISTS(SELECT 1 FROM pragma_table_info('temperatures') WHERE name = 'humidity_centi_pct')",
            [],
            |row| row.get(0),
        )?;
        let humidity = if has_humidity {
            "humidity_centi_pct"
        } else {
            "NULL"
        };
        let mut query = connection.prepare(&format!(
            "SELECT node_id, received_ms, temperature_centi_c, {humidity} FROM temperatures
             ORDER BY node_id, received_ms"
        ))?;
        let mut rows = query.query([])?;
        let mut sensors = BTreeMap::<String, [Vec<Point>; 2]>::new();
        let mut earliest = i64::MAX;
        while let Some(row) = rows.next()? {
            let time = row.get(1)?;
            earliest = earliest.min(time);
            let values = sensors.entry(row.get(0)?).or_default();
            for (index, series) in values.iter_mut().enumerate() {
                if let Some(value) = row.get::<_, Option<i32>>(index + 2)? {
                    series.push(Point {
                        time,
                        value: value as f32 / 100.0,
                    });
                }
            }
        }
        let sensors = sensors
            .into_iter()
            .map(|(id, series)| Sensor { id, series })
            .collect();
        let relays = load_relays(connection)?;
        let first = relays
            .first()
            .map_or(earliest, |relay| earliest.min(relay.start));
        let last_relay = relays
            .iter()
            .map(|relay| relay.end.unwrap_or(relay.start))
            .max();
        let last = latest.into_iter().chain(last_relay).max();
        Ok(Self {
            sensors,
            relays,
            bounds: last.map(|last| (first, last)),
        })
    }
}

fn load_relays(connection: &Connection) -> Result<Vec<Relay>> {
    let has_table = |name| {
        connection.query_row(
            "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?1)",
            [name],
            |row| row.get::<_, bool>(0),
        )
    };
    let confirmed = has_table("relay_events")?;
    let mut relays = Vec::new();
    if confirmed {
        let mut query = connection.prepare(
            "SELECT MIN(occurred_ms), code = 'RELAY_ON', reason FROM relay_events
             WHERE code IN ('RELAY_ON', 'RELAY_OFF') GROUP BY boot_id, sequence, code",
        )?;
        for row in query.query_map([], |row| {
            Ok(Relay {
                start: row.get(0)?,
                end: None,
                estimate: None,
                on: row.get(1)?,
                reason: row.get(2)?,
            })
        })? {
            relays.push(row?);
        }
    }
    if has_table("relay_estimates")? {
        let exclude_exact = if confirmed {
            " AND NOT EXISTS (SELECT 1 FROM relay_events event WHERE event.controller = estimate.controller
                AND event.code = estimate.code AND event.occurred_ms BETWEEN estimate.earliest_ms AND estimate.latest_ms)"
        } else {
            ""
        };
        let mut query = connection.prepare(&format!(
            "SELECT earliest_ms, latest_ms, estimate_ms, code = 'RELAY_ON' FROM relay_estimates estimate
             WHERE 1{exclude_exact}"
        ))?;
        for row in query.query_map([], |row| {
            Ok(Relay {
                start: row.get(0)?,
                end: row.get(1)?,
                estimate: row.get(2)?,
                on: row.get(3)?,
                reason: String::new(),
            })
        })? {
            relays.push(row?);
        }
    }
    relays.sort_by_key(|event| event.start);
    Ok(relays)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn loads_old_rows_and_does_not_repeat_confirmed_estimates() -> Result<()> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(
            "CREATE TABLE temperatures(node_id, received_ms, temperature_centi_c);
             INSERT INTO temperatures VALUES ('sensor', 1000, 2125), ('sensor', 1100, 2150);
             CREATE TABLE relay_events(controller, boot_id, sequence, occurred_ms, code, reason);
             INSERT INTO relay_events VALUES ('remote', 7, 0, 1020, 'RELAY_ON', 'below_setpoint'), ('lan', 7, 0, 1020, 'RELAY_ON', 'below_setpoint');
             CREATE TABLE relay_estimates(controller, earliest_ms, latest_ms, estimate_ms, code);
             INSERT INTO relay_estimates VALUES ('remote', 1010, 1030, NULL, 'RELAY_ON'), ('remote', 1040, 1080, NULL, 'RELAY_OFF');",
        )?;
        let archive = Archive::read(&db)?;
        assert_eq!(archive.bounds, Some((1000, 1100)));
        assert_eq!(archive.sensors[0].series[0][0].value, 21.25);
        assert!(archive.sensors[0].series[1].is_empty());
        assert_eq!(archive.relays.len(), 2);
        assert_eq!(archive.relays[1].end, Some(1080));
        Ok(())
    }
}
